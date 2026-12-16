# -*- coding: utf-8 -*-
"""PDF 目录型多行块译文逐行对齐测试（TDD）。

复现用户反馈：目录页翻译后文字全部堆积在一块。
根因：目录被提取为单 block 多行，整段译文重新排入块 bbox，
     行距按译文重算（缩小），与原文行位置完全错位。

期望行为：
  1. bilingual_lr：译文逐行写回各行原位置（行距与原文一致）；
  2. bilingual 页内：译文页同样保持原行位置；
  3. mono：原位替换同样保持原行位置；
  4. 译文行数与原文不一致时降级整体写入（不 crash）；
  5. 既有单行块行为不受影响。

运行: python _test_pdf_toc_lines.py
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
N_LINES = 40


def make_toc_pdf(path):
    """整个目录写进一个大 textbox：单 block 多行（用户文档形态）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    lines = []
    for i in range(N_LINES):
        major = 2 + i // 20
        minor = (i % 20) + 1
        lines.append(
            f"2.{major}.22.{minor} Performance Test Section {minor} "
            f"(3183{minor:02d}) ..... {138 + i}")
    rv = page.insert_textbox(
        pymupdf.Rect(60, 60, 560, 800), "\n".join(lines),
        fontsize=9, fontname="helv", lineheight=1.2)
    assert rv >= 0, rv
    doc.save(path)
    doc.close()


def src_line_ys():
    """源目录页各行的 y0（版式基准）。"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "y_src.pdf")
    make_toc_pdf(src)
    doc = pymupdf.open(src)
    td = doc[0].get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    ys = []
    for b in td.get("blocks", []):
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            ys.append(ln["bbox"][1])
    doc.close()
    assert len(ys) == N_LINES, f"源目录应有 {N_LINES} 行, got {len(ys)}"
    return sorted(ys)


class LinePreservingEngine:
    """逐行翻译：保持行数与行结构（模拟 LLM 对目录的返回）。"""

    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return ["\n".join(f"[译] {ln}" for ln in t.split("\n"))
                for t in texts]


class FlatteningEngine:
    """模拟行数不一致：多行输入返回合并的少行译文（降级场景）。"""

    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return ["[译] " + " ".join(t.split("\n")) for t in texts]


def translate(mode, engine_cls=LinePreservingEngine):
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "toc_src.pdf")
    out = str(Path(tmpdir) / f"toc_{mode}.pdf")
    make_toc_pdf(src)
    stats = PdfTranslator(engine_cls()).translate(
        src, "en", "zh", out, output_mode=mode)
    return out, stats


def translated_row_ys(path, pno=0):
    """提取含 [译] 的译文行 y0（排序后）。"""
    doc = pymupdf.open(path)
    ys = []
    for b in doc[pno].get_text("dict")["blocks"]:
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            text = "".join(sp.get("text", "")
                           for sp in ln.get("spans", []))
            if "[译]" in text:
                ys.append(ln["bbox"][1])
    doc.close()
    return sorted(ys)


def assert_rows_aligned(actual_ys, expect_ys, label):
    assert len(actual_ys) == N_LINES, (
        f"{label}: 译文行数应={N_LINES}, got {len(actual_ys)}")
    worst = max(abs(a - e) for a, e in zip(actual_ys, expect_ys))
    print(f"  {label}: {len(actual_ys)} 行, 最大行位偏差 {worst:.1f}pt")
    assert worst <= 2.0, (
        f"{label}: 译文行位置与原文错位（堆积）, 最大偏差 {worst:.1f}pt")


def test_01_lr_rows_aligned():
    """场景 1: 左右分栏译文逐行对齐原行位置（用户反馈场景）"""
    out, stats = translate("bilingual_lr")
    assert_rows_aligned(translated_row_ys(out, 0), src_line_ys(), "lr")
    print("  PASS -- lr 译文行位置保持")


def test_02_bilingual_rows_aligned():
    """场景 2: 页内双语译文页行位置保持"""
    out, stats = translate("bilingual")
    assert_rows_aligned(translated_row_ys(out, 1), src_line_ys(), "bilingual")
    print("  PASS -- 页内双语译文行位置保持")


def test_03_mono_rows_aligned():
    """场景 3: mono 原位替换行位置保持"""
    out, stats = translate("mono")
    assert_rows_aligned(translated_row_ys(out, 0), src_line_ys(), "mono")
    print("  PASS -- mono 译文行位置保持")


def test_04_line_count_mismatch_falls_back():
    """场景 4: 译文行数不一致时降级整体写入，不 crash"""
    out, stats = translate("bilingual_lr", FlatteningEngine)
    text = ""
    doc = pymupdf.open(out)
    text = doc[0].get_text()
    doc.close()
    assert "[译]" in text, "降级路径译文缺失"
    print("  PASS -- 行数不一致降级整体写入")


def test_05_single_line_block_unaffected():
    """场景 5: 单行块（普通标题）不受按行逻辑影响"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "single.pdf")
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    rv = page.insert_textbox(pymupdf.Rect(60, 60, 560, 90),
                             "Single block title",
                             fontsize=12, fontname="helv")
    assert rv >= 0, rv
    doc.save(src)
    doc.close()
    out = str(Path(tmpdir) / "single_out.pdf")
    stats = PdfTranslator(LinePreservingEngine()).translate(
        src, "en", "zh", out, output_mode="bilingual_lr")
    doc = pymupdf.open(out)
    text = doc[0].get_text()
    doc.close()
    assert "[译]" in text, "单行块译文缺失"
    print("  PASS -- 单行块不受影响")


def test_06_two_column_same_y_not_split():
    """场景 6: 同 y 双列布局（表格单元格）不得按行拆，降级整体写入"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "twocol.pdf")
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    # 同一视觉行的两个单元格（模拟表头），提取时为同 y 两条 line
    rv = page.insert_textbox(pymupdf.Rect(55, 105, 145, 135),
                             "CRS Version", fontsize=10, fontname="helv")
    assert rv >= 0, rv
    rv = page.insert_textbox(pymupdf.Rect(155, 105, 545, 135),
                             "Description of the revision",
                             fontsize=10, fontname="helv")
    assert rv >= 0, rv
    doc.save(src)
    doc.close()
    out = str(Path(tmpdir) / "twocol_out.pdf")
    stats = PdfTranslator(LinePreservingEngine()).translate(
        src, "en", "zh", out, output_mode="mono")
    assert stats.get("written_blocks", 0) == 1, (
        f"同 y 双列块应整体写入且无截断, got {stats}")
    doc = pymupdf.open(out)
    text = doc[0].get_text()
    doc.close()
    assert "[译] CRS Version" in text, f"译文缺失: {text[:200]!r}"
    print("  PASS -- 同 y 双列布局降级整体写入")


if __name__ == "__main__":
    tests = [test_01_lr_rows_aligned,
             test_02_bilingual_rows_aligned,
             test_03_mono_rows_aligned,
             test_04_line_count_mismatch_falls_back,
             test_05_single_line_block_unaffected,
             test_06_two_column_same_y_not_split]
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
