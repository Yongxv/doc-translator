"""PPT 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pptx
from lxml import etree
from pptx.dml.color import RGBColor
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pptx_translator import PptxTranslator


class MockLLM:
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


def build_pptx(path):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # 空白版式
    box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(5), Inches(1.5))
    tf = box.text_frame
    tf.text = "Hello headlamp world"
    p2 = tf.add_paragraph()
    p2.text = "Second line signal"
    shape = slide.shapes.add_table(2, 2, Inches(0.5), Inches(3), Inches(5), Inches(1.5))
    table = shape.table
    table.cell(0, 0).text = "Header A"
    table.cell(0, 1).text = "Header B"
    table.cell(1, 0).text = "Data one"
    table.cell(1, 1).text = "Data two"
    prs.save(path)


def make_translator():
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    return PptxTranslator(engine)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.pptx"), os.path.join(tmpdir, "out.pptx")

    # ---- 场景 1: 双语对照 ----
    build_pptx(src)
    make_translator().translate(src, "en", "zh", out, output_mode="bilingual")

    prs = pptx.Presentation(out)
    slide = prs.slides[0]
    texts = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            texts = [p.text for p in shape.text_frame.paragraphs]
    assert texts == ["Hello headlamp world", "译文内容1",
                     "Second line signal", "译文内容2"], texts
    # 表格单元格成对
    table = [s for s in slide.shapes if s.has_table][0].table
    cell_paras = table.cell(0, 0).text_frame.paragraphs
    assert [p.text for p in cell_paras] == ["Header A", "译文内容3"], \
        [p.text for p in cell_paras]
    # 译文灰色 + 段前间距（M1/M4）
    tf_paras = None
    for shape in slide.shapes:
        if shape.has_text_frame:
            tf_paras = shape.text_frame.paragraphs
    assert tf_paras[1].runs[0].font.color.rgb == RGBColor(0x66, 0x66, 0x66)
    assert tf_paras[1].space_before == Pt(2)
    print("场景 1 PASS: 双语对照（段落成对、原文保留、译文灰色、段前间距）")

    # ---- 场景 2: 默认 mono 回归 ----
    src2, out2 = os.path.join(tmpdir, "in2.pptx"), os.path.join(tmpdir, "out2.pptx")
    build_pptx(src2)
    make_translator().translate(src2, "en", "zh", out2)
    prs2 = pptx.Presentation(out2)
    tb_texts = []
    for shape in prs2.slides[0].shapes:
        if shape.has_text_frame:
            tb_texts = [p.text for p in shape.text_frame.paragraphs]
    assert tb_texts == ["译文内容1", "译文内容2"], tb_texts
    print("场景 2 PASS: 默认 mono 行为不变")

    # ---- 场景 3: 项目符号不复制到译文段落（H2） ----
    src3, out3 = os.path.join(tmpdir, "in3.pptx"), os.path.join(tmpdir, "out3.pptx")
    prs3 = pptx.Presentation()
    slide3 = prs3.slides.add_slide(prs3.slide_layouts[6])  # 空白版式
    box3 = slide3.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(5), Inches(1.5))
    p = box3.text_frame.paragraphs[0]
    p.text = "Bulleted item text"
    # 手工添加项目符号（buChar）
    pPr = p._p.get_or_add_pPr()
    bu = etree.SubElement(pPr, qn("a:buChar"))
    bu.set("char", "\u2022")
    prs3.save(src3)
    make_translator().translate(src3, "en", "zh", out3, output_mode="bilingual")
    prs_out = pptx.Presentation(out3)
    paras3 = [s for s in prs_out.slides[0].shapes if s.has_text_frame][0] \
        .text_frame.paragraphs
    assert [pp.text for pp in paras3] == ["Bulleted item text", "译文内容1"], \
        [pp.text for pp in paras3]
    assert paras3[1]._p.findall(f".//{qn('a:buChar')}") == [], \
        "译文段落不应复制项目符号"
    print("场景 3 PASS: 项目符号不复制到译文段落（H2）")

    print("ALL PPTX BILINGUAL TESTS PASSED")
