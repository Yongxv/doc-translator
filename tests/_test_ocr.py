"""扫描件 OCR 翻译测试（TDD）。

覆盖：
- pdf_has_text_layer：文字型PDF=True，无文字层(扫描/空白)=False
- ocr_pdf_to_docx：识别文本重建为DOCX段落；识别为空时抛 OcrError（不静默成功）
- pipeline.translate_file：无文字层PDF自动走OCR→DOCX→DocxTranslator，输出含译文

不依赖本机安装 Tesseract：OCR 调用点 _ocr_image_file 被 monkeypatch。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf
import docx as docx_lib

from backend.converter import ocr as ocr_mod
from backend.converter.ocr import (
    pdf_has_text_layer, ocr_pdf_to_docx, OcrError,
    docx_has_text, ocr_docx_to_docx,
)
from backend.config import load_config
from backend.pipeline import TranslationPipeline
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine, EmptyDocumentError
from backend.translator.docx_translator import DocxTranslator


def _make_text_pdf(path, text="Hello world this is a text PDF"):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()


def _make_blank_pdf(path, pages=1):
    """无文字层PDF（模拟扫描件）：只有空白页，get_text 为空。"""
    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page()
    doc.save(str(path))
    doc.close()


def _png_file(path):
    """生成一张 PNG（渲染空白页）供 docx 内嵌。"""
    doc = pymupdf.open()
    pix = doc.new_page().get_pixmap(dpi=72)
    pix.save(str(path))
    doc.close()


def _make_image_only_docx(path):
    """图片型 Word：1 张内嵌图、0 文字（模拟扫描件贴入 Word）。"""
    png = Path(str(path) + ".img.png")
    _png_file(png)
    d = docx_lib.Document()
    d.add_picture(str(png))
    d.save(str(path))
    png.unlink(missing_ok=True)


def _make_text_docx(path, text="Hello world from a real Word document"):
    d = docx_lib.Document()
    d.add_paragraph(text)
    d.save(str(path))


class MockLLM:
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


class HasTextLayerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_text_pdf_true(self):
        p = self.root / "text.pdf"
        _make_text_pdf(p)
        self.assertTrue(pdf_has_text_layer(p))

    def test_blank_pdf_false(self):
        p = self.root / "scan.pdf"
        _make_blank_pdf(p)
        self.assertFalse(pdf_has_text_layer(p))


class OcrToDocxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.scan = self.root / "scan.pdf"
        _make_blank_pdf(self.scan, pages=2)

    def test_builds_paragraphs_from_ocr_text(self):
        fake = mock.Mock(return_value="First line\nSecond line\n")
        with mock.patch.object(ocr_mod, "_ocr_image_file", fake):
            out = ocr_pdf_to_docx(str(self.scan), output_dir=str(self.root),
                                  source_lang="en")
        self.assertTrue(os.path.exists(out))
        d = docx_lib.Document(out)
        texts = [p.text for p in d.paragraphs if p.text.strip()]
        # 两页各识别出两行 → 共4段（顺序保留）
        self.assertEqual(texts, ["First line", "Second line",
                                 "First line", "Second line"])
        # 每页渲染并调用一次OCR
        self.assertEqual(fake.call_count, 2)

    def test_empty_ocr_raises(self):
        with mock.patch.object(ocr_mod, "_ocr_image_file", mock.Mock(return_value="   \n ")):
            with self.assertRaises(OcrError):
                ocr_pdf_to_docx(str(self.scan), output_dir=str(self.root),
                                source_lang="en")


class PipelineScannedPdfTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_scanned_pdf_routes_through_ocr_and_translates(self):
        src = self.root / "scan.pdf"
        _make_blank_pdf(src, pages=1)
        out = self.root / "result.docx"

        pipeline = TranslationPipeline(load_config())
        pipeline._engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                                             batch_size=25, max_workers=1)
        # 模拟OCR识别出英文文本；无需真实 tesseract
        with mock.patch.object(ocr_mod, "_ocr_image_file",
                               mock.Mock(return_value="Hello\nWorld")):
            result = pipeline.translate_file(
                str(src), "en", "zh", str(out),
                output_mode="mono")

        self.assertTrue(result["success"], result)
        d = docx_lib.Document(result["output_path"])
        texts = [p.text for p in d.paragraphs if p.text.strip()]
        # OCR原文2段被MockLLM译为“译文内容1/2”
        self.assertTrue(any("译文内容" in t for t in texts), texts)

    def test_scanned_pdf_empty_ocr_fails_clearly(self):
        src = self.root / "scan.pdf"
        _make_blank_pdf(src, pages=1)
        out = self.root / "result.docx"
        pipeline = TranslationPipeline(load_config())
        pipeline._engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                                             batch_size=25, max_workers=1)
        with mock.patch.object(ocr_mod, "_ocr_image_file", mock.Mock(return_value="")):
            result = pipeline.translate_file(
                str(src), "en", "zh", str(out),
                output_mode="mono")
        self.assertFalse(result["success"])
        self.assertEqual(result.get("error_code"), "scan_unreadable")
        self.assertIn("识别", result.get("error", ""))


class DocxHasTextTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_text_docx_true(self):
        p = self.root / "t.docx"
        _make_text_docx(p)
        self.assertTrue(docx_has_text(p))

    def test_image_only_docx_false(self):
        p = self.root / "img.docx"
        _make_image_only_docx(p)
        self.assertFalse(docx_has_text(p))


class OcrDocxToDocxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.img_docx = self.root / "scan.docx"
        _make_image_only_docx(self.img_docx)

    def test_builds_paragraphs_from_embedded_image(self):
        fake = mock.Mock(return_value="Scanned line one\nScanned line two")
        with mock.patch.object(ocr_mod, "_ocr_image_file", fake):
            out = ocr_docx_to_docx(str(self.img_docx), output_dir=str(self.root),
                                   source_lang="en")
        self.assertTrue(os.path.exists(out))
        texts = [p.text for p in docx_lib.Document(out).paragraphs if p.text.strip()]
        self.assertEqual(texts, ["Scanned line one", "Scanned line two"])
        self.assertEqual(fake.call_count, 1)

    def test_no_image_no_text_raises(self):
        blank = self.root / "blank.docx"
        docx_lib.Document().save(str(blank))  # 0文字 0图
        with self.assertRaises(OcrError):
            ocr_docx_to_docx(str(blank), output_dir=str(self.root), source_lang="en")


class PipelineImageDocxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_image_only_docx_routes_through_ocr_and_translates(self):
        src = self.root / "scan.docx"
        _make_image_only_docx(src)
        out = self.root / "result.docx"
        pipeline = TranslationPipeline(load_config())
        pipeline._engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                                             batch_size=25, max_workers=1)
        with mock.patch.object(ocr_mod, "_ocr_image_file",
                               mock.Mock(return_value="Hello\nWorld")):
            result = pipeline.translate_file(
                str(src), "en", "zh", str(out),
                output_mode="mono")
        self.assertTrue(result["success"], result)
        texts = [p.text for p in docx_lib.Document(result["output_path"]).paragraphs
                 if p.text.strip()]
        self.assertTrue(any("译文内容" in t for t in texts), texts)


class DocxEmptyGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_zero_segment_docx_raises_empty_document_error(self):
        src = self.root / "empty.docx"
        docx_lib.Document().save(str(src))  # 无任何段落
        out = self.root / "o.docx"
        engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                                   batch_size=25, max_workers=1)
        tr = DocxTranslator(engine)
        with self.assertRaises(EmptyDocumentError):
            tr.translate(str(src), "en", "zh", str(out), output_mode="mono")


if __name__ == "__main__":
    unittest.main()
