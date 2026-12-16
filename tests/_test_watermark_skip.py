import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

import unittest
from backend.translator.base import WatermarkOptions


class TestWatermarkOptions(unittest.TestCase):
    def test_matches_keyword_contains_case_insensitive(self):
        opts = WatermarkOptions(auto_detect=True, keywords=("Draft", "机密"))
        self.assertTrue(opts.matches_keyword("This is a DRAFT page"))
        self.assertTrue(opts.matches_keyword("内部机密文件"))
        self.assertFalse(opts.matches_keyword("Headlamp assembly"))

    def test_empty_keywords_never_match(self):
        opts = WatermarkOptions(auto_detect=True, keywords=())
        self.assertFalse(opts.matches_keyword("Draft"))
        self.assertFalse(opts.matches_keyword(""))

    def test_defaults(self):
        opts = WatermarkOptions()
        self.assertTrue(opts.auto_detect)
        self.assertEqual(opts.keywords, ())
        self.assertFalse(opts.matches_keyword("anything"))


from backend.translator.base import (
    BaseDocumentTranslator, TranslationSegment, WatermarkOptions,
)


class _FakeEngine:
    batch_size = 25
    max_workers = 1
    timeout = 90
    llm = None  # 短文档不触发上下文分析，无需真实模型

    class glossary:
        is_loaded = False

    def _translate_batch_with_retry(self, texts, s, t, context=None):
        return [f"[译]{x}" for x in texts]


class _DummyTranslator(BaseDocumentTranslator):
    def translate(self, *a, **k):
        raise NotImplementedError


class TestKeywordFiltering(unittest.TestCase):
    def _run(self, watermark):
        called = []

        def make_setter(tag):
            return lambda translated: called.append((tag, translated))

        segs = [
            TranslationSegment("Headlamp requirement", make_setter("body")),
            TranslationSegment("Draft copy", make_setter("wm")),
        ]
        t = _DummyTranslator(_FakeEngine())
        t._collect_and_translate(segs, "en", "zh", None, "翻译", watermark=watermark)
        return called

    def test_keyword_segment_skipped(self):
        called = self._run(WatermarkOptions(auto_detect=False, keywords=("Draft",)))
        tags = [tag for tag, _ in called]
        self.assertIn("body", tags)
        self.assertNotIn("wm", tags)

    def test_none_watermark_translates_all(self):
        called = self._run(None)
        tags = [tag for tag, _ in called]
        self.assertEqual(sorted(tags), ["body", "wm"])


from backend.translator.pdf_translator import (
    _span_is_light, _line_is_rotated, _is_watermark, _extract_block_features,
)


class TestDetectionRules(unittest.TestCase):
    def test_span_is_light(self):
        self.assertTrue(_span_is_light(0xC0C0C0))
        self.assertFalse(_span_is_light(0x000000))
        self.assertFalse(_span_is_light(0x323232))

    def test_line_is_rotated(self):
        self.assertTrue(_line_is_rotated((0.7071, 0.7071)))
        self.assertTrue(_line_is_rotated((0.7071, -0.7071)))
        self.assertFalse(_line_is_rotated((1.0, 0.0)))
        self.assertFalse(_line_is_rotated(None))

    def test_rule_a_rotated_light(self):
        self.assertTrue(_is_watermark(100.0, 1.0, 1.0, 10.0))

    def test_rule_b_oversized_light(self):
        self.assertTrue(_is_watermark(100.0, 1.0, 0.0, 10.0))
        self.assertFalse(_is_watermark(12.0, 1.0, 0.0, 10.0))

    def test_dark_never_watermark(self):
        self.assertFalse(_is_watermark(100.0, 0.0, 1.0, 10.0))
        self.assertFalse(_is_watermark(100.0, 0.0, 0.0, 10.0))

    def test_extract_features_from_block_dict(self):
        block = {"type": 0, "lines": [{
            "dir": (0.7071, 0.7071),
            "spans": [{"text": "Draft", "size": 100.0, "color": 0xC0C0C0}]}]}
        f = _extract_block_features(block)
        self.assertEqual(f["text"], "Draft")
        self.assertEqual(f["max_size"], 100.0)
        self.assertEqual(f["light_ratio"], 1.0)
        self.assertEqual(f["rotated_ratio"], 1.0)
        self.assertEqual(f["first_span_info"], {"size": 100.0, "color": 0xC0C0C0})

    def test_extract_features_empty_block(self):
        self.assertIsNone(_extract_block_features({"type": 0, "lines": []}))


import os
import tempfile
import pymupdf
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager


class _RecordingLLM:
    def __init__(self):
        self.seen = []
        self.config = type("C", (), {"enable_thinking": False})()

    def chat(self, messages, **kwargs):
        user = next((m["content"] for m in messages if m["role"] == "user"), "")
        self.seen.append(user)
        out = []
        for line in user.splitlines():
            line = line.strip()
            if line[:1] == "[":
                num = line[1:line.index("]")]
                out.append(f"[{num}] 译文{num}")
        return "\n".join(out) or "[1] 译文"


def _make_watermark_pdf(path):
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Headlamp assembly requirement", fontsize=10, color=(0, 0, 0))
    page.insert_text((72, 130), "Turn signal module function", fontsize=10, color=(0, 0, 0))
    tw = pymupdf.TextWriter(page.rect)
    tw.append((196, 470), "Draft", fontsize=100, font=pymupdf.Font("helv"))
    tw.write_text(page, color=(0.75, 0.75, 0.75), morph=(pymupdf.Point(297, 421), pymupdf.Matrix(45)))
    doc.save(path)
    doc.close()


class TestPdfWatermarkIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "in.pdf")
        _make_watermark_pdf(self.src)

    def _fixture_sanity(self):
        doc = pymupdf.open(self.src)
        found = False
        for page in doc:
            d = page.get_text("dict")
            for b in d["blocks"]:
                if b.get("type", 0) != 0:
                    continue
                for ln in b.get("lines", []):
                    for sp in ln.get("spans", []):
                        if sp.get("text", "").strip() == "Draft":
                            found = True
                            self.assertGreater(abs(ln.get("dir", (1, 0))[1]), 0.5)
                            self.assertGreaterEqual(sp["size"], 99.0)
                            c = sp.get("color", 0)
                            self.assertGreaterEqual(min((c >> 16) & 255, (c >> 8) & 255, c & 255), 128)
        doc.close()
        self.assertTrue(found, "合成 PDF 未产出 Draft 水印 span（夹具无效）")

    def _translate(self, watermark):
        eng = TranslationEngine(llm=_RecordingLLM(), glossary=GlossaryManager(), max_workers=1)
        t = PdfTranslator(eng)
        out = os.path.join(self.tmp, "out.pdf")
        stats = t.translate(self.src, "en", "zh", out, None, "mono", watermark=watermark)
        text = "".join(p.get_text() for p in pymupdf.open(out))
        seen = " ".join(eng.llm.seen)
        return stats, text, seen

    def test_fixture_is_valid(self):
        self._fixture_sanity()

    def test_auto_detect_skips_watermark(self):
        self._fixture_sanity()
        stats, out_text, seen = self._translate(WatermarkOptions(auto_detect=True))
        self.assertGreaterEqual(stats["watermark_skipped_blocks"], 1)
        self.assertIn("Draft", out_text)
        self.assertNotIn("Draft", seen)
        self.assertIn("Headlamp", seen)

    def test_auto_detect_off_translates_watermark(self):
        stats, out_text, seen = self._translate(WatermarkOptions(auto_detect=False))
        self.assertEqual(stats["watermark_skipped_blocks"], 0)
        self.assertIn("Draft", seen)

    def test_default_none_no_watermark_stat(self):
        stats, out_text, seen = self._translate(None)
        self.assertEqual(stats.get("watermark_skipped_blocks", 0), 0)
        self.assertIn("Draft", seen)

    def test_keyword_skip_pdf(self):
        stats, out_text, seen = self._translate(
            WatermarkOptions(auto_detect=False, keywords=("Headlamp",)))
        self.assertGreaterEqual(stats["watermark_skipped_blocks"], 1)
        self.assertNotIn("Headlamp", seen)
        self.assertIn("Headlamp", out_text)


if __name__ == "__main__":
    unittest.main()
