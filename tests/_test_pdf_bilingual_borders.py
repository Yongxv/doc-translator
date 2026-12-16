# -*- coding: utf-8 -*-
"""PDF 双语模式译文页表格框线保留测试（TDD）。

复现用户反馈：PDF 双语对照翻译后，译文侧表格框线丢失。
根因：译文页为新建空白页，仅写入译文文字/图片，原页矢量图形
     （表格框线、背景色块）未随版式一并复制。

期望行为：
  1. bilingual_lr 模式：右半页（译文侧）含原页矢量图形的偏移副本；
  2. bilingual 模式（页内）：插入的译文页含原页矢量图形副本；
  3. mono 模式不受影响（原位替换，本就保留框线）；
  4. 各模式译文文字仍完整写入（既有功能不破坏）。

运行: python _test_pdf_bilingual_borders.py
"""
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf

from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager

PAGE_W, PAGE_H = 595, 842


def make_src_pdf(path):
    """构造一页含表格框线的 PDF：外框矩形 + 2 条横线 + 1 条竖线，
    格子里写入英文文本（模拟用户截图的 CRS 历史表）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    # 表格外框
    page.draw_rect(pymupdf.Rect(50, 100, 550, 260), color=(0, 0, 0), width=1)
    # 行分隔线
    page.draw_line(pymupdf.Point(50, 140), pymupdf.Point(550, 140),
                   color=(0, 0, 0), width=1)
    page.draw_line(pymupdf.Point(50, 180), pymupdf.Point(550, 180),
                   color=(0, 0, 0), width=1)
    page.draw_line(pymupdf.Point(50, 220), pymupdf.Point(550, 220),
                   color=(0, 0, 0), width=1)
    # 列分隔线
    page.draw_line(pymupdf.Point(150, 100), pymupdf.Point(150, 260),
                   color=(0, 0, 0), width=1)
    # 表头文字 + 一行数据
    rv = page.insert_textbox(pymupdf.Rect(55, 105, 145, 135),
                             "CRS Version", fontsize=10, fontname="helv")
    assert rv >= 0, rv
    rv = page.insert_textbox(pymupdf.Rect(155, 105, 545, 135),
                             "Description of the revision",
                             fontsize=10, fontname="helv")
    assert rv >= 0, rv
    rv = page.insert_textbox(pymupdf.Rect(55, 145, 145, 175),
                             "002", fontsize=10, fontname="helv")
    assert rv >= 0, rv
    rv = page.insert_textbox(pymupdf.Rect(155, 145, 545, 175),
                             "The tail lamp requirement is updated",
                             fontsize=10, fontname="helv")
    assert rv >= 0, rv
    doc.save(path)
    doc.close()


class MockEngine:
    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return [f"[T] {t}" for t in texts]


def translate(mode):
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "border_src.pdf")
    out = str(Path(tmpdir) / f"border_{mode}.pdf")
    make_src_pdf(src)
    stats = PdfTranslator(MockEngine()).translate(
        src, "en", "zh", out, output_mode=mode)
    return out, stats


def src_drawing_count():
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "count_src.pdf")
    make_src_pdf(src)
    doc = pymupdf.open(src)
    n = len(doc[0].get_drawings())
    doc.close()
    return n


def right_half_drawing_count(path):
    """lr 输出首页中缝右侧（x0 明显大于页宽）的矢量图形数。"""
    doc = pymupdf.open(path)
    n = sum(1 for d in doc[0].get_drawings() if d["rect"].x0 > PAGE_W + 1)
    doc.close()
    return n


def page_drawing_count(path, pno):
    doc = pymupdf.open(path)
    n = len(doc[pno].get_drawings())
    doc.close()
    return n


def page_text(path, pno):
    doc = pymupdf.open(path)
    t = doc[pno].get_text()
    doc.close()
    return t


def test_01_lr_right_half_keeps_borders():
    """场景 1: 左右分栏译文侧保留表格框线（用户反馈场景）"""
    out, stats = translate("bilingual_lr")
    src_n = src_drawing_count()
    right_n = right_half_drawing_count(out)
    print(f"  源页矢量图形数: {src_n}, 译文右半页: {right_n}")
    assert src_n >= 5, f"源 PDF 构造应含 >=5 个图形, got {src_n}"
    assert right_n >= src_n, (
        f"译文右半页丢失矢量图形: 源页 {src_n} 个, 右半页仅 {right_n} 个"
    )
    print("  PASS -- lr 译文侧框线保留")


def test_02_bilingual_inserted_page_keeps_borders():
    """场景 2: 页内双语模式插入的译文页保留表格框线"""
    out, stats = translate("bilingual")
    src_n = src_drawing_count()
    got_n = page_drawing_count(out, 1)  # 第 2 页为译文页
    print(f"  源页矢量图形数: {src_n}, 译文页: {got_n}")
    assert got_n >= src_n, (
        f"译文页丢失矢量图形: 源页 {src_n} 个, 译文页仅 {got_n} 个"
    )
    print("  PASS -- 页内双语译文页框线保留")


def test_03_lr_translation_text_still_written():
    """场景 3: 修复后译文文字仍完整写入（既有功能不破坏）"""
    out, stats = translate("bilingual_lr")
    text = page_text(out, 0)
    assert "[T]" in text, f"lr 译文缺失: {text[:200]!r}"
    print("  PASS -- lr 译文文字完整")


def test_04_bilingual_translation_text_still_written():
    """场景 4: 页内双语译文文字仍完整写入"""
    out, stats = translate("bilingual")
    text = page_text(out, 1)
    assert "[T]" in text, f"译文页译文缺失: {text[:200]!r}"
    print("  PASS -- 页内双语译文文字完整")


def test_05_mono_unchanged():
    """场景 5: mono 模式页数与结构不变（原位替换，本就保留框线）"""
    out, stats = translate("mono")
    doc = pymupdf.open(out)
    n_pages = len(doc)
    borders = len(doc[0].get_drawings())
    doc.close()
    assert n_pages == 1, f"mono 应输出 1 页, got {n_pages}"
    assert borders >= 5, f"mono 原页框线应保留, got {borders}"
    print("  PASS -- mono 模式不受影响")


if __name__ == "__main__":
    tests = [test_01_lr_right_half_keeps_borders,
             test_02_bilingual_inserted_page_keeps_borders,
             test_03_lr_translation_text_still_written,
             test_04_bilingual_translation_text_still_written,
             test_05_mono_unchanged]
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
    print(f"\n{'=' * 50}")
    print(f"Result: {passed} PASS, {failed} FAIL")
