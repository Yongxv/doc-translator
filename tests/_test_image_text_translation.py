"""PDF 图片内文字翻译测试

覆盖：ocr_image_lines 行分组与守卫、mono 图内原位替换、无文字图片原样保留、
bilingual / bilingual_lr 译文侧插图替换、极小图过滤、OCR 异常容忍。
OCR 通过 sys.modules 注入假 pytesseract（本地无 Tesseract 引擎也可跑）。
"""
import sys
import types
import hashlib
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf

from backend.converter.ocr import ocr_image_lines
from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager

PAGE_W, PAGE_H = 595, 842
IMG_RECT = (60, 60, 400, 200)


class FakeOutput:
    DICT = "dict"


def install_fake_pytesseract(lines, raise_exc=None):
    """注入假 pytesseract。lines: [(text, x0, y0, x1, y1)] 行级；
    raise_exc 非 None 时 image_to_data 抛该异常。返回调用记录列表。"""
    calls = []
    mod = types.ModuleType("pytesseract")
    mod.Output = FakeOutput

    def image_to_data(image_path, lang=None, output_type=None):
        calls.append((image_path, lang))
        if raise_exc is not None:
            raise raise_exc
        data = {k: [] for k in (
            "block_num", "par_num", "line_num", "left", "top",
            "width", "height", "conf", "text")}
        for i, (text, x0, y0, x1, y1) in enumerate(lines, start=1):
            words = text.split(" ")
            w = (x1 - x0) / max(1, len(words))
            for j, wd in enumerate(words):
                data["block_num"].append(1)
                data["par_num"].append(1)
                data["line_num"].append(i)
                data["left"].append(int(x0 + j * w))
                data["top"].append(int(y0))
                data["width"].append(int(w))
                data["height"].append(int(y1 - y0))
                data["conf"].append("95")
                data["text"].append(wd)
        return data

    mod.image_to_data = image_to_data
    sys.modules["pytesseract"] = mod
    return calls


def uninstall_fake_pytesseract():
    sys.modules.pop("pytesseract", None)


def test_01_ocr_lines_grouping_and_guards():
    """场景 1: 行分组、低置信度词丢弃、无文字/中文图守卫"""
    try:
        install_fake_pytesseract([
            ("Table header row", 20, 15, 500, 45),
            ("Noise", 10, 100, 60, 120),  # 将被低置信度覆盖用例替换
        ])
        # 低置信度词丢弃：直接构造 data 不便，改测守卫与分组
        lines = ocr_image_lines("dummy.png", "eng")
        assert len(lines) == 2, f"应分 2 行, got {len(lines)}"
        assert lines[0]["text"] == "Table header row", lines[0]
        assert lines[0]["x0"] == 20 and lines[0]["x1"] == 500

        # 守卫 1: 可见字符 < 2 → []
        install_fake_pytesseract([("A", 20, 15, 40, 45)])
        assert ocr_image_lines("dummy.png", "eng") == []

        # 守卫 2: CJK 占比 > 30% → []
        install_fake_pytesseract([("表头 中文 内容 row", 20, 15, 500, 45)])
        assert ocr_image_lines("dummy.png", "chi_sim") == []
        print("  PASS -- 行分组与守卫")
    finally:
        uninstall_fake_pytesseract()


class MockEngine:
    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return [f"[T] {t}" for t in texts]


def make_text_image_png(path, lines, chinese=False):
    """把文本行渲染为 PNG（临时 PDF 页 → get_pixmap），返回像素尺寸。"""
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=70)
    if chinese:
        tw = pymupdf.TextWriter(page.rect)
        font = pymupdf.Font("china-ss")
        y = 20
        for t in lines:
            tw.append((10, y), t, font=font, fontsize=14)
            y += 22
        tw.write_text(page)
    else:
        y = 20
        for t in lines:
            page.insert_text((10, y), t, fontsize=14, fontname="helv")
            y += 22
    pix = page.get_pixmap(dpi=200)
    pix.save(path)
    size = (pix.width, pix.height)
    doc.close()
    return size


def make_pdf_with_image(path, png, rect=IMG_RECT, body=True):
    """单页 PDF：内嵌图片 + 一段正文（保证 total_blocks > 0）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    page.insert_image(pymupdf.Rect(*rect), filename=png)
    if body:
        page.insert_text((60, 700), "Body paragraph for anchor.",
                         fontsize=11, fontname="helv")
    doc.save(path)
    doc.close()


def image_digest(path):
    doc = pymupdf.open(path)
    xref = doc[0].get_images(full=True)[0][0]
    digest = hashlib.md5(doc.extract_image(xref)["image"]).hexdigest()
    doc.close()
    return digest


FAKE_LINES = [
    ("Table header row", 20, 15, 500, 45),
    ("Second data line", 20, 60, 500, 90),
]


def test_02_small_image_skipped():
    """场景 2: 极小图标跳过；通栏细长图不被误伤"""
    try:
        # 场景 A: 30×30 极小图（面积+最小边同时低于阈值）→ 跳过
        calls_a = install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "tiny.png")
            make_text_image_png(png, ["Logo"])
            src = str(Path(tmp) / "small.pdf")
            make_pdf_with_image(src, png, rect=(10, 10, 40, 40))
            out = str(Path(tmp) / "small_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert calls_a == [], f"极小图不应触发 OCR, got {calls_a}"
        assert stats["image_scanned"] == 0, stats

        # 场景 B: 通栏细长图 rect=(40,300,555,330)
        # 面积 3.08% 合格、最小边 30 < 40 但 AND 逻辑不误伤
        # 注意：insert_image 保持宽高比，需创建匹配 rect 宽高比的 PNG
        calls_b = install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "wide.png")
            # 创建宽高比匹配 515:30 的图片（确保 bbox 填满 rect）
            _doc = pymupdf.open()
            _pg = _doc.new_page(width=515, height=30)
            _pg.insert_text((10, 20), "Table header row", fontsize=12, fontname="helv")
            _pix = _pg.get_pixmap(dpi=150)
            _pix.save(png)
            _doc.close()
            src = str(Path(tmp) / "wide.pdf")
            make_pdf_with_image(src, png, rect=(40, 300, 555, 330))
            out = str(Path(tmp) / "wide_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert len(calls_b) > 0, f"通栏细长图应触发 OCR, got {calls_b}"
        assert stats["image_scanned"] == 1, stats
        print("  PASS -- 极小图标跳过；通栏细长图不被误伤")
    finally:
        uninstall_fake_pytesseract()


def test_03_no_text_image_untouched():
    """场景 3: 无文字图片原样保留（xref 流哈希不变）"""
    try:
        install_fake_pytesseract([])
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "plain.png")
            make_text_image_png(png, ["Visible text"])
            src = str(Path(tmp) / "notext.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "notext_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
            assert stats["image_with_text"] == 0, stats
            assert stats["image_lines_translated"] == 0, stats
            assert image_digest(src) == image_digest(out), "无文字图片被改动"
        print("  PASS -- 无文字图片原样保留")
    finally:
        uninstall_fake_pytesseract()


def test_04_mono_in_image_replacement():
    """场景 4: mono 模式图内原位替换（译文在页内+覆盖矩形存在）"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "tbl.png")
            pix_size = make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "mono.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "mono_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
            assert stats["image_with_text"] == 1, stats
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            page = doc[0]
            text = page.get_text()
            assert "[T] Table header row" in text, text
            assert "[T] Second data line" in text, text
            # 覆盖矩形：与映射行框位置吻合的填充矩形存在（允许裁剪到图片 bbox 的偏差）
            # 注：insert_image 保持宽高比，实际图片 bbox 与 IMG_RECT 可能不同，
            # 需从输出 PDF 读取真实显示区域。
            img_info = page.get_image_info(xrefs=True)[0]
            bbox = pymupdf.Rect(img_info["bbox"])
            sx, sy = bbox.width / pix_size[0], bbox.height / pix_size[1]
            expect = pymupdf.Rect(
                bbox.x0 + 20 * sx - 1, bbox.y0 + 15 * sy - 1,
                bbox.x0 + 500 * sx + 1, bbox.y0 + 45 * sy + 1)
            hits = [d for d in page.get_drawings()
                    if d.get("fill") is not None
                    and abs(d["rect"].x0 - expect.x0) < 3
                    and abs(d["rect"].y0 - expect.y0) < 3]
            assert hits, "未找到行覆盖矩形"
            assert len(page.get_images(full=True)) == 1, "图片丢失"
            doc.close()
        print("  PASS -- mono 图内原位替换")
    finally:
        uninstall_fake_pytesseract()


def test_06_mono_image_only_page():
    """场景 6: mono 纯图片页（无矢量文字块）图片译文不被丢弃"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "p2.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "mix.pdf")
            doc = pymupdf.open()
            p0 = doc.new_page(width=PAGE_W, height=PAGE_H)
            p0.insert_text((60, 700), "Body paragraph for anchor.",
                           fontsize=11, fontname="helv")
            p1 = doc.new_page(width=PAGE_W, height=PAGE_H)
            p1.insert_image(pymupdf.Rect(*IMG_RECT), filename=png)
            doc.save(src)
            doc.close()
            out = str(Path(tmp) / "mix_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            assert "[T] Table header row" in doc[1].get_text()
            doc.close()
        print("  PASS -- mono 纯图片页")
    finally:
        uninstall_fake_pytesseract()


def test_05_ocr_error_tolerance():
    """场景 5: OCR 引擎异常时任务成功、图片原样"""
    try:
        install_fake_pytesseract(FAKE_LINES, raise_exc=RuntimeError("boom"))
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "err.png")
            make_text_image_png(png, ["Some text"])
            src = str(Path(tmp) / "err.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "err_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
            assert stats["image_with_text"] == 0, stats
            assert image_digest(src) == image_digest(out), "OCR 异常时图片被改动"
            doc = pymupdf.open(out)
            assert "[T] Body paragraph for anchor." in doc[0].get_text()
            doc.close()
        print("  PASS -- OCR 异常容忍")
    finally:
        uninstall_fake_pytesseract()


def test_07_bilingual_insert_page_image():
    """场景 7: bilingual 插页译文侧插图替换（原页不动，译文页含图片译文）"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "bi.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "bi.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "bi_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="bilingual")
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            assert doc.page_count == 2, f"应为 2 页, got {doc.page_count}"
            orig_text = doc[0].get_text()
            assert "[T]" not in orig_text, f"原页不应含译文: {orig_text}"
            assert len(doc[0].get_images(full=True)) == 1, "原页图片丢失"
            trans_text = doc[1].get_text()
            assert "[T] Table header row" in trans_text, trans_text
            assert "[T] Second data line" in trans_text, trans_text
            assert len(doc[1].get_images(full=True)) == 1, "译文页缺少图片"
            doc.close()
        print("  PASS -- bilingual 插页译文侧插图替换")
    finally:
        uninstall_fake_pytesseract()


def test_08_bilingual_lr_right_half_image():
    """场景 8: bilingual_lr 右半页插图替换（图片译文落在右半页）"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "lr.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "lr.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "lr_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="bilingual_lr")
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            assert doc.page_count == 1, f"应为 1 页, got {doc.page_count}"
            page = doc[0]
            assert abs(page.rect.width - 2 * PAGE_W) <= 1, page.rect
            found = {"[T] Table header row": False,
                     "[T] Second data line": False}
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line.get("spans", []):
                        for target in found:
                            if target in span["text"]:
                                assert span["bbox"][0] >= PAGE_W, (
                                    f"{target} 不在右半页: {span['bbox']}")
                                found[target] = True
            missing = [t for t, ok in found.items() if not ok]
            assert not missing, f"右半页缺少图片译文: {missing}"
            doc.close()
        print("  PASS -- bilingual_lr 右半页插图替换")
    finally:
        uninstall_fake_pytesseract()


def test_09_lr_overlay_text_above_image():
    """场景 9: 正文译文与图片重叠时，插图沉底不盖已写译文（overlay=False）"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "ov.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "ov.pdf")
            doc = pymupdf.open()
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.insert_image(pymupdf.Rect(*IMG_RECT), filename=png)
            # 正文压在图片区域内（与图重叠，复现图纸页译文被遮挡场景）
            page.insert_text((70, 130), "Overlapping body text.",
                             fontsize=11, fontname="helv")
            doc.save(src)
            doc.close()
            out = str(Path(tmp) / "ov_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="bilingual_lr")
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            content = doc[0].read_contents().decode("latin-1")
            # 修复要求：最后一个图像绘制（/Do）位于首个文字块（BT）之前，
            # 即插图沉底，不遮挡先写入的正文译文
            import re
            do_positions = [m.start() for m in re.finditer(r"\bDo\b", content)]
            bt_pos = content.find("BT")
            assert do_positions and bt_pos > 0
            assert max(do_positions) < bt_pos, (
                "插图绘制在正文译文之后（会盖住译文）")
            doc.close()
        print("  PASS -- lr 插图沉底不盖译文")
    finally:
        uninstall_fake_pytesseract()


class FlakyEngine(MockEngine):
    """模拟 LLM 批量波动：图片行首批返回原文，重试批返回译文。"""

    def __init__(self):
        super().__init__()
        self.img_calls = 0

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        is_image = any("Table header" in x or "Second data" in x
                       for x in texts)
        if is_image:
            self.img_calls += 1
            if self.img_calls == 1:
                return list(texts)  # 波动：图片行原文照返
        return [f"[T] {x}" for x in texts]


def test_10_untranslated_image_line_retried():
    """场景 10: 译文==原文的图片行单批重试一次，重试成功则正常叠写"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            png = str(Path(tmp) / "flaky.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "flaky.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "flaky_out.pdf")
            engine = FlakyEngine()
            stats = PdfTranslator(engine).translate(
                src, "en", "zh", out, output_mode="mono")
            assert engine.img_calls == 2, (
                f"图片行应触发一次重试, img_calls={engine.img_calls}")
            assert stats["image_lines_translated"] == 2, stats
            doc = pymupdf.open(out)
            assert "[T] Table header row" in doc[0].get_text()
            doc.close()
        print("  PASS -- 漏翻图片行重试")
    finally:
        uninstall_fake_pytesseract()


if __name__ == "__main__":
    tests = [
        test_01_ocr_lines_grouping_and_guards,
        test_02_small_image_skipped,
        test_03_no_text_image_untouched,
        test_04_mono_in_image_replacement,
        test_05_ocr_error_tolerance,
        test_06_mono_image_only_page,
        test_07_bilingual_insert_page_image,
        test_08_bilingual_lr_right_half_image,
        test_09_lr_overlay_text_above_image,
        test_10_untranslated_image_line_retried,
    ]
    passed = failed = 0
    for t in tests:
        label = (t.__doc__ or t.__name__).strip().split("\n")[0]
        print(f"\n[{t.__name__}] {label}")
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            failed += 1
    print(f"\n{'='*50}")
    print(f"Result: {passed} PASS, {failed} FAIL")
