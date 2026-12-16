"""
图片保留端到端测试 v2 — 模拟真实翻译流程

场景:
  1. Mono 模式 E2E：多种图片布局（内联、图片在前、纯图片段、表格图片）
  2. Bilingual 模式 E2E：译文不含重复图片
  3. 含 mc:AlternateContent 的 run 不被误清
"""
import io
import os
import sys
import struct
import zlib
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from docx import Document
from docx.shared import Inches
from docx.oxml.ns import qn
from lxml import etree

from backend.translator.docx_translator import DocxTranslator
from backend.translator.base import TranslationEngine
from backend.glossary.loader import GlossaryManager


def make_png():
    """最小合法 PNG（4x4 红色）"""
    ihdr_data = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    raw = b""
    for _ in range(4):
        raw += b"\x00" + b"\xff\x00\x00" * 4
    compressed = zlib.compress(raw)
    idat_crc = zlib.crc32(b"IDAT" + compressed) & 0xFFFFFFFF
    idat = struct.pack(">I", len(compressed)) + b"IDAT" + compressed + struct.pack(">I", idat_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


def count_drawings(path):
    """统计文档中所有 w:drawing 数量（正文 + 表格）"""
    d = Document(path)
    n = 0
    for para in d.paragraphs:
        for run in para.runs:
            n += len(run._r.findall(qn("w:drawing")))
    for t in d.tables:
        for row in t.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    for run in para.runs:
                        n += len(run._r.findall(qn("w:drawing")))
    return n


def create_test_doc():
    """创建含多种图片布局的测试文档"""
    png = make_png()
    doc = Document()

    # P1: 纯文本
    doc.add_paragraph("Introduction to the headlamp assembly system.")

    # P2: 文本 + 内联图片 + 文本（最常见布局）
    p2 = doc.add_paragraph("The LED module ")
    r_img = p2.add_run()
    r_img.add_picture(io.BytesIO(png), width=Inches(0.3))
    p2.add_run(" provides excellent light output.")

    # P3: 图片在前 + 文本在后
    p3 = doc.add_paragraph()
    r_img2 = p3.add_run()
    r_img2.add_picture(io.BytesIO(png), width=Inches(0.3))
    p3.add_run(" Figure 1: LED Module Diagram")

    # P4: 纯图片段落（不收集翻译，但不应影响图片）
    p4 = doc.add_paragraph()
    r_img3 = p4.add_run()
    r_img3.add_picture(io.BytesIO(png), width=Inches(0.5))

    # P5: 表格内含图片
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Component"
    cell = table.cell(0, 1)
    cell.text = ""
    r_img4 = cell.paragraphs[0].add_run()
    r_img4.add_picture(io.BytesIO(png), width=Inches(0.3))

    return doc


class MockEngine:
    """模拟翻译引擎 — 不调用 LLM，直接在原文前加 [T] 前缀"""

    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_segment_chars = 2000
        self.skip_numeric = True
        self.max_workers = 1
        self.timeout = 30

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return [f"[T] {t}" for t in texts]


def test_01_mono_e2e():
    """场景 1: Mono 模式端到端 — 所有图片保留"""
    doc = create_test_doc()
    src = tempfile.mktemp(suffix=".docx")
    out = tempfile.mktemp(suffix=".docx")
    doc.save(src)

    src_n = count_drawings(src)
    print(f"  Source drawings: {src_n}")
    assert src_n >= 4, f"Source should have >= 4 images, got {src_n}"

    engine = MockEngine()
    translator = DocxTranslator(engine)
    result = translator.translate(src, "en", "zh", out, output_mode="mono")
    print(f"  Translate result: paragraphs={result['paragraphs']}, tables={result['tables']}")

    out_n = count_drawings(out)
    print(f"  Output drawings: {out_n}")
    assert out_n == src_n, f"MONO image loss! {src_n} -> {out_n}"
    print("  PASS -- all images preserved in mono mode")

    os.unlink(src)
    os.unlink(out)


def test_02_bilingual_e2e():
    """场景 2: Bilingual 模式 E2E — 原文图片保留，译文不重复"""
    doc = create_test_doc()
    src = tempfile.mktemp(suffix=".docx")
    out = tempfile.mktemp(suffix=".docx")
    doc.save(src)

    src_n = count_drawings(src)

    engine = MockEngine()
    translator = DocxTranslator(engine)
    result = translator.translate(src, "en", "zh", out, output_mode="bilingual")

    out_n = count_drawings(out)
    print(f"  Source: {src_n} drawings, Bilingual output: {out_n} drawings")
    assert out_n == src_n, (
        f"BILINGUAL image issue! {src_n} -> {out_n} "
        f"(should be {src_n}: originals kept, translations clean)"
    )
    print("  PASS -- bilingual no image duplication")

    os.unlink(src)
    os.unlink(out)


def test_03_mc_alternate_content():
    """场景 3: mc:AlternateContent 包裹的图片不被误清"""
    png = make_png()
    doc = Document()
    p = doc.add_paragraph("Text before image")

    # 手动构造 mc:AlternateContent 结构（模拟 Word 2010+ 兼容模式）
    r = p.add_run()
    mc_ns = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

    mc_ac = etree.SubElement(r._r, f"{{{mc_ns}}}AlternateContent")
    mc_choice = etree.SubElement(mc_ac, f"{{{mc_ns}}}Choice")
    mc_choice.set("Requires", "wps")
    # 在 Choice 中放一个 w:drawing
    drawing = etree.SubElement(mc_choice, f"{{{w_ns}}}drawing")
    inline = etree.SubElement(drawing, f"{{{w_ns}}}inline")
    etree.SubElement(inline, f"{{{w_ns}}}extent").set("cx", "1000000")
    mc_fallback = etree.SubElement(mc_ac, f"{{{mc_ns}}}Fallback")
    etree.SubElement(mc_fallback, f"{{{w_ns}}}drawing")

    p.add_run(" text after")

    # 检查 _r_has_media
    translator = DocxTranslator.__new__(DocxTranslator)
    runs = p.runs
    # runs[0] = text run, runs[1] = mc:AlternateContent run, runs[2] = text run
    print(f"  Paragraph has {len(runs)} runs")
    for i, run in enumerate(runs):
        has_media = translator._r_has_media(run._r)
        children = [etree.QName(c.tag).localname for c in run._r]
        print(f"    Run {i}: children={children}, has_media={has_media}")

    # mc:AlternateContent run should be detected as having media
    mc_run = runs[1]
    assert translator._r_has_media(mc_run._r), (
        "mc:AlternateContent run not detected as media! "
        "This would cause image loss when clearing text."
    )
    print("  PASS -- mc:AlternateContent correctly detected")


if __name__ == "__main__":
    tests = [
        test_01_mono_e2e,
        test_02_bilingual_e2e,
        test_03_mc_alternate_content,
    ]
    passed = failed = 0
    for t in tests:
        label = t.__doc__ or t.__name__
        print(f"\n[{t.__name__}] {label.strip()}")
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
    print(f"\n{'='*50}")
    print(f"Result: {passed} PASS, {failed} FAIL")
