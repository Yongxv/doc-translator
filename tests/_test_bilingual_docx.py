"""Word 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.docx_translator import DocxTranslator


class MockLLM:
    """确定性 Mock：每段返回 译文内容N"""
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


def build_docx(path):
    doc = docx.Document()
    doc.add_paragraph("First paragraph about headlamp")
    p2 = doc.add_paragraph()
    run = p2.add_run("Bold red paragraph")
    run.bold = True
    run.font.color.rgb = RGBColor(0xFF, 0x00, 0x00)
    doc.add_paragraph("Third paragraph about signal")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Cell one"
    table.cell(0, 1).text = "Cell two"
    doc.save(path)


def make_translator():
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    return DocxTranslator(engine)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.docx"), os.path.join(tmpdir, "out.docx")

    # ---- 场景 1: 双语对照 ----
    build_docx(src)
    make_translator().translate(src, "en", "zh", out, output_mode="bilingual")

    d = docx.Document(out)
    texts = [p.text for p in d.paragraphs]
    # 原文保留 + 译文紧跟其后（原文在上、译文在下）
    assert texts[0] == "First paragraph about headlamp", texts[:6]
    assert texts[1] == "译文内容1", texts[:6]
    assert texts[2] == "Bold red paragraph", texts[:6]
    assert texts[3] == "译文内容2", texts[:6]
    assert len(texts) == 6, f"段落数应为 3×2=6, 实际 {len(texts)}: {texts}"
    # 样式保留：译文段落继承原段的加粗；颜色统一灰色与原文区分（M1）
    assert d.paragraphs[3].runs[0].bold is True
    assert d.paragraphs[3].runs[0].font.color.rgb == RGBColor(0x66, 0x66, 0x66)
    # 译文段落与原文留最小间距（M4）
    assert d.paragraphs[1].paragraph_format.space_before == Pt(2)
    # 表格单元格同样成对
    cell_paras = d.tables[0].cell(0, 0).paragraphs
    assert [p.text for p in cell_paras] == ["Cell one", "译文内容4"], \
        [p.text for p in cell_paras]
    print("场景 1 PASS: 双语对照（段落成对、原文保留、样式一致、表格覆盖）")

    # ---- 场景 2: 默认 mono 回归 ----
    src2, out2 = os.path.join(tmpdir, "in2.docx"), os.path.join(tmpdir, "out2.docx")
    build_docx(src2)
    make_translator().translate(src2, "en", "zh", out2)  # 不传 output_mode
    d2 = docx.Document(out2)
    texts2 = [p.text for p in d2.paragraphs]
    assert texts2 == ["译文内容1", "译文内容2", "译文内容3"], texts2
    print("场景 2 PASS: 默认 mono 行为不变")

    # ---- 场景 3: 合并单元格译文不重复插入（H1） ----
    src3, out3 = os.path.join(tmpdir, "in3.docx"), os.path.join(tmpdir, "out3.docx")
    doc3 = docx.Document()
    doc3.add_paragraph("Intro paragraph")
    t = doc3.add_table(rows=2, cols=3)
    t.cell(0, 0).text = "Col A"
    t.cell(0, 1).text = "Col B"
    t.cell(0, 2).text = "Col C"
    t.cell(1, 0).merge(t.cell(1, 2)).text = "Merged wide cell"
    doc3.save(src3)
    make_translator().translate(src3, "en", "zh", out3, output_mode="bilingual")
    d3 = docx.Document(out3)
    # 合并单元格被 row.cells 重复返回 3 次，译文段落只应插入一次
    merged_paras = [p.text for p in d3.tables[0].cell(1, 0).paragraphs]
    assert merged_paras == ["Merged wide cell", "译文内容5"], merged_paras
    print("场景 3 PASS: 合并单元格译文只插入一次（H1）")

    # ---- 场景 4: 编号列表/书签不复制到译文段落（H2） ----
    src4, out4 = os.path.join(tmpdir, "in4.docx"), os.path.join(tmpdir, "out4.docx")
    doc4 = docx.Document()
    p1 = doc4.add_paragraph("Numbered item one", style="List Number")
    # 手工插入书签（python-docx 无书签 API）
    bm = OxmlElement("w:bookmarkStart")
    bm.set(qn("w:id"), "1")
    bm.set(qn("w:name"), "test_mark")
    p1._p.insert(0, bm)
    bm_end = OxmlElement("w:bookmarkEnd")
    bm_end.set(qn("w:id"), "1")
    p1._p.append(bm_end)
    doc4.add_paragraph("Numbered item two", style="List Number")
    doc4.save(src4)
    make_translator().translate(src4, "en", "zh", out4, output_mode="bilingual")
    d4 = docx.Document(out4)
    texts4 = [p.text for p in d4.paragraphs]
    assert texts4 == ["Numbered item one", "译文内容1",
                      "Numbered item two", "译文内容2"], texts4
    for idx in (1, 3):  # 两个译文段落
        tp = d4.paragraphs[idx]._p
        assert tp.findall(f".//{qn('w:numPr')}") == [], "译文段落不应复制编号引用"
        assert tp.findall(f".//{qn('w:bookmarkStart')}") == [], "译文段落不应复制书签"
    print("场景 4 PASS: 编号列表与书签不复制到译文段落（H2）")

    print("ALL DOCX BILINGUAL TESTS PASSED")
