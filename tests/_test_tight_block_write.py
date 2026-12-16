import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

# -*- coding: utf-8 -*-
"""紧 bbox 单行块写入回归测试。

复现缺陷：单行文本块 bbox 高度≈字号（Word 导出 PDF 常见），
fill_textbox 因 rect 高度不足一行直接抛 "Text must start in rectangle"，
旧实现异常穿透字号降级链，整块译文丢失（用户看到标题漏译）。
"""
import os
import tempfile
import unittest

import pymupdf

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class _DummyLLM:
    config = None

    def chat(self, messages, **kw):
        return ""


def make_engine():
    return TranslationEngine(
        llm=_DummyLLM(), glossary=GlossaryManager(),
        batch_size=5, max_workers=1,
    )


class TestTightBlockWrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_write_translation_tight_rect_single_line(self):
        """紧 rect（高=字号）单行译文：不抛异常且完整写入。"""
        t = PdfTranslator(make_engine())
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        rect = pymupdf.Rect(50, 72, 400, 84)  # 高度 12 == 字号 12
        fit_size, overflow = t._write_translation(
            page, rect, "1.1.2 通用要求 (STM-867455)", 12.0,
            pymupdf.TEXT_ALIGN_LEFT, (0, 0, 0),
        )
        text = page.get_text("text")
        doc.close()
        self.assertIn("通用要求", text)
        self.assertEqual(overflow, "")

    def test_bilingual_lr_writes_tight_single_line_block(self):
        """左右分栏：紧 bbox 单行块译文写入右半页且保留原字号。"""
        t = PdfTranslator(make_engine())
        doc = pymupdf.open()
        doc.new_page(width=595, height=842)
        meta = {
            "page_idx": 0,
            "bbox": pymupdf.Rect(50, 72, 400, 84),  # 高度 12 == 字号 12
            "font_size": 12.0,
            "color": (0, 0, 0),
            "align": pymupdf.TEXT_ALIGN_LEFT,
            "orig_text": "Common Requirements (STM-867455)",
            "translated_text": "1.1.2 通用要求 (STM-867455)",
        }
        out = os.path.join(self.tmp, "lr.pdf")
        stats = t._apply_bilingual_lr(doc, [meta], out)
        d = pymupdf.open(out)
        right = d[0].get_text("dict", clip=pymupdf.Rect(595, 0, 1190, 842))
        sizes = [
            span["size"]
            for block in right.get("blocks", [])
            for line in block.get("lines", [])
            for span in line.get("spans", [])
        ]
        right_text = d[0].get_text("text", clip=pymupdf.Rect(595, 0, 1190, 842))
        d.close()
        doc.close()
        self.assertEqual(stats["written"], 1)
        self.assertEqual(stats["overflow"], 0)
        self.assertIn("通用要求", right_text)
        # 空白页模式向下扩展一行：保留原字号 12，不被缩小
        self.assertTrue(sizes, "右半页未写入任何 span")
        self.assertGreater(max(sizes), 11.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
