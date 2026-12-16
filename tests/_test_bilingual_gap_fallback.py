# -*- coding: utf-8 -*-
"""双语模式间隙不足降级替换（TDD）：长段译文在间隙装不下时不得静默截断。

运行: python _test_bilingual_gap_fallback.py

生产证据：215 页 PDF 任务日志出现上百条
"间隙过小，译文在字号 4.0pt 下仅写入部分内容（丢失 N 字符）"（N 最高 409），
用户看到长段英文下方没有（或仅剩一小条）中文。修复：极端块若替换模式
（擦原文原位写译文，既有无间隙块的通道）能容纳更多译文，则降级为替换；
否则保留间隙部分写入（至少保住原文）。
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf  # noqa: E402

from _test_batch_completeness import (  # noqa: E402
    LONG_PARA, LONG_ZH, ScriptedLLM, make_engine,
)
from backend.translator.pdf_translator import PdfTranslator  # noqa: E402

# 60 个中文字符（4pt 下窄块间隙只能容纳约 3 行 ×17 字）
ZH60 = "批次代码与生产日期的详细信息记录说明文字内容测试用字符串数据" * 2


def _first_block_bbox(page):
    return pymupdf.Rect(page.get_text("dict")["blocks"][0]["bbox"])


class TightGapDegradeTest(unittest.TestCase):
    def test_long_paragraph_degrades_to_replacement_when_gap_too_small(self):
        """长段 + 窄间隙（仅容一行 4pt）：应降级替换，完整写出中文、擦除原文。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / "in.pdf"
        out = Path(tmp.name) / "out.pdf"
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 545, 180), LONG_PARA,
                            fontsize=10, fontname="helv")
        para = _first_block_bbox(page)
        # 障碍块（纯数字被 skip_numeric 跳过，仅用于制造 ~8pt 窄间隙）
        ob_y = para.y1 + 11
        page.insert_textbox(pymupdf.Rect(50, ob_y, 545, ob_y + 14), "12345",
                            fontsize=8, fontname="helv")
        doc.save(src)
        doc.close()

        llm = ScriptedLLM(batch_responses=["[1] " + LONG_ZH],
                          single_response=LONG_ZH)
        stats = PdfTranslator(make_engine(llm)).translate(
            str(src), "en", "zh", str(out), output_mode="bilingual")

        text = pymupdf.open(out)[0].get_text("text")
        # 译文尾部存在 = 完整写出（旧行为：仅写入第一行，尾部丢失）
        self.assertIn("式记录要求的履行情况", text)
        # 降级为替换模式：原文被擦除
        self.assertNotIn("The contractor shall ensure", text)
        self.assertEqual(stats["overflow_blocks"], 0)
        self.assertGreaterEqual(stats["bilingual_fallback_blocks"], 1)

    def test_tiny_block_keeps_partial_gap_write_when_replacement_not_better(self):
        """行为保持守卫：替换模式装得更少的小块，保留原文 + 间隙部分写入。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / "in.pdf"
        out = Path(tmp.name) / "out.pdf"
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 100, 120, 112), "Batch",
                            fontsize=6, fontname="helv")  # 6pt helv 行高≈10.04pt，框高需≥12
        blk = _first_block_bbox(page)
        ob_y = blk.y1 + 19  # 间隙高度 ~16pt：4pt 下约 3 行 ×17 字 < 60 字
        page.insert_textbox(pymupdf.Rect(50, ob_y, 120, ob_y + 14), "99999",
                            fontsize=6, fontname="helv")
        doc.save(src)
        doc.close()

        llm = ScriptedLLM(batch_responses=["[1] " + ZH60],
                          single_response=ZH60)
        stats = PdfTranslator(make_engine(llm)).translate(
            str(src), "en", "zh", str(out), output_mode="bilingual")

        text = pymupdf.open(out)[0].get_text("text")
        flat = text.replace("\n", "")
        self.assertIn("Batch", text)               # 原文保留
        self.assertIn(ZH60[:6], flat)              # 间隙写入了部分中文
        self.assertNotIn(ZH60[-6:], flat)          # 但未完整写入（部分写入保留原文）
        self.assertEqual(stats["overflow_blocks"], 1)
        self.assertEqual(stats["bilingual_fallback_blocks"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
