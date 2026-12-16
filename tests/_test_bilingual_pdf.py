"""PDF 双语对照输出测试"""
import sys
import tempfile
import os
from types import SimpleNamespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class MockLLM:
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 第{n}段中文译文验证内容" for n, _ in nums)


def build_pdf(path):
    """4 个文本块：2 个宽间隙段落 + 2 个 25pt 紧凑间距表格行"""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 545, 72),
                        "First paragraph about headlamp system",
                        fontsize=12, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 100, 545, 122),
                        "Second paragraph about signal module",
                        fontsize=12, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 150, 545, 166),
                        "Table row one with function data",
                        fontsize=9, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 175, 545, 191),
                        "Table row two with signal data",
                        fontsize=9, fontname="helv")
    doc.save(path)
    doc.close()


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.pdf"), os.path.join(tmpdir, "out.pdf")

    build_pdf(src)
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    stats = PdfTranslator(engine).translate(src, "en", "zh", out, output_mode="bilingual")
    print(f"stats: written={stats['written_blocks']}, overflow={stats['overflow_blocks']}")

    d = pymupdf.open(out)
    page = d[0]
    full_text = page.get_text("text")

    # 1. 原文全部保留（双语模式不擦除）
    for en in ["First paragraph about headlamp system",
               "Second paragraph about signal module",
               "Table row one with function data",
               "Table row two with signal data"]:
        assert en in full_text, f"原文丢失: {en}"

    # 2. 译文全部写入（含紧凑表格行的缩小字号场景）
    for n in [1, 2, 3, 4]:
        zh = f"第{n}段中文译文验证内容"
        assert zh in full_text, f"译文丢失: {zh}"

    # 3. 译文与原文不重叠（span bbox 无交集）
    en_rects, zh_rects = [], []
    for b in page.get_text("dict")["blocks"]:
        if b["type"] != 0:
            continue
        for l in b.get("lines", []):
            for s in l.get("spans", []):
                if not s["text"].strip():
                    continue
                if any('\u4e00' <= ch <= '\u9fff' for ch in s["text"]):
                    zh_rects.append(pymupdf.Rect(s["bbox"]))
                else:
                    en_rects.append(pymupdf.Rect(s["bbox"]))
    assert zh_rects, "未找到中文译文 span"
    for zb in zh_rects:
        for eb in en_rects:
            inter = zb & eb
            assert inter.is_empty, f"译文与原文重叠: {zb} ∩ {eb}"
    d.close()
    print("PASS: PDF 双语对照（原文保留、译文完整写入下方间隙、无重叠）")

    # ---- 场景 2: 无间隙密集行退化为替换模式（M3） ----
    def build_dense_pdf(path):
        """1 个宽间隙段落 + 2 个互相侵入的密集行（无下方间隙 → fallback）。

        布局要点（实测 MuPDF 块合并行为）：
        - 两行水平错开 50pt 才能被提取为两个独立块（同列近距离文本
          会被合并为一个块，合并块下方有间隙走不到 fallback 路径）；
        - 行 2 (y=804) 垂直侵入行 1 (y1=805.37) 的下方间隙 → 行 1 fallback；
        - 行 2 紧贴页底（页底预留边距 36pt，无足够间隙）→ 行 2 fallback。
        """
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 545, 72),
                            "Spaced paragraph with room below",
                            fontsize=12, fontname="helv")
        page.insert_textbox(pymupdf.Rect(50, 793, 545, 809),
                            "Dense row one data", fontsize=9, fontname="helv")
        page.insert_textbox(pymupdf.Rect(100, 804, 545, 820),
                            "Dense row two data", fontsize=9, fontname="helv")
        doc.save(path)
        doc.close()

    src2, out2 = os.path.join(tmpdir, "dense.pdf"), os.path.join(tmpdir, "dense_out.pdf")
    build_dense_pdf(src2)
    stats2 = PdfTranslator(engine).translate(src2, "en", "zh", out2,
                                             output_mode="bilingual")
    d2 = pymupdf.open(out2)
    text2 = d2[0].get_text("text")
    d2.close()
    # 宽间隙块：原文保留 + 译文写入下方间隙
    assert "Spaced paragraph with room below" in text2, "宽间隙块原文应保留"
    assert "第1段中文译文验证内容" in text2, "宽间隙块译文应写入下方间隙"
    # 密集块：退化为替换模式（原文擦除、译文原位写入，不再静默跳过）
    assert "Dense row one data" not in text2, "无间隙块原文应被替换擦除"
    assert "Dense row two data" not in text2, "无间隙块原文应被替换擦除"
    assert "第2段中文译文验证内容" in text2, "替换译文应写入"
    assert "第3段中文译文验证内容" in text2, "替换译文应写入"
    # 统计：两个密集块计入 fallback
    assert stats2["bilingual_fallback_blocks"] == 2, stats2
    assert stats2["written_blocks"] >= 1, "宽间隙块应正常写入"
    print("PASS: 密集行退化为替换模式（M3：原文擦除+译文写入+统计计数）")
