# -*- coding: utf-8 -*-
"""PDF 目录「同 y 拆分行 + 折行条目」翻译对齐测试（TDD）。

复现真实文档（OEM-A SAMPLE-CODE 规格书 224 页）目录页结构：
  - 目录为单 block 多行，PyMuPDF 在点线空隙/制表位处把同一视觉行拆成
    多条 line（条目文本 + 右侧页码同 y），如 73 lines → 54 视觉行；
  - 个别长条目折行为 2 行（第 2 行无编号前缀，为续行）；
  - 上一版修复要求相邻行 y0 严格递增 >1.0，同 y 拆分行直接判失败
    → line_rects=None → 整块重排写入 → 目录译文依旧堆积（用户反馈
    “翻译后并没有改善”）。

期望行为：
  1. 同 y 的相邻 line 合并为视觉行（行文本空格连接、矩形取并集）；
  2. 目录形态（编号行 >=3 且占比 >=1/2）下，折行续行并入上一条目，
     条目级文本送翻、译文按编号前缀对齐写回（源/译文编号序列一致）；
  3. 普通多行段落、同 y 双列表格不受影响（仍降级整体写入）。

运行: python _test_pdf_toc_split_rows.py
"""
import re
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf

from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager

PAGE_W, PAGE_H = 595, 842
N_ENTRIES = 6          # 带点线拆分的条目数
WRAPPED_IDX = 6        # 折行条目序号（0-based 条目下标）
N_FRAG_LINES = 14      # 构造 PDF 的 line 总数（6*2 + 2）


def make_split_toc_pdf(path):
    """模拟真实目录块：6 个同 y 点线拆分条目 + 1 个折行条目。

    提取形态：单 block 14 lines → 8 视觉行 → 7 逻辑条目。
    """
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    y = 60.0
    for i in range(N_ENTRIES):
        page.insert_text((43, y),
                         f"{i + 1} Entry Title Section (STM-00000{i}) ........")
        page.insert_text((545, y), f"{15 + i}")
        y += 12.5
    page.insert_text((43, y),
                     "2.5 Wrapped Entry Long Title That Is Too Long To Fit (STM-1)")
    page.insert_text((43, y + 11.5), "MBC (STM-99999) ..... 26")
    doc.save(path)
    doc.close()


def visual_row_ys():
    """源目录页视觉行 y0（同 y 合并后，共 8 行）。"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "rows_src.pdf")
    make_split_toc_pdf(src)
    doc = pymupdf.open(src)
    td = doc[0].get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    ys = []
    for b in td.get("blocks", []):
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            lb = ln["bbox"]
            if ys and abs(lb[1] - ys[-1]) < 1.0:
                continue
            ys.append(lb[1])
    doc.close()
    assert len(ys) == 8, f"源目录应有 8 视觉行, got {len(ys)}"
    return ys


class EntryPreservingEngine:
    """逐行翻译：保持行数（模拟 LLM 对条目级输入的返回）。"""

    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        # 后缀式 [译] 标记：不打乱译文行首的编号前缀（写回按编号对齐）
        return ["\n".join(f"{ln} [译]" for ln in t.split("\n") if ln.strip())
                for t in texts]


class CapturingEngine(EntryPreservingEngine):
    """记录收到的段文本（验证送翻文本已合并为条目级）。"""

    received = []

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        CapturingEngine.received.extend(texts)
        return super()._translate_batch_with_retry(
            texts, source_lang, target_lang)


class RenumberingEngine(EntryPreservingEngine):
    """模拟编号序列不一致的译文（防误配：应降级整体写入）。"""

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        outs = []
        for t in texts:
            rows = [ln for ln in t.split("\n") if ln.strip()]
            outs.append("\n".join(
                re.sub(r"^\s*\d+(?:\.\d+)*", "9.9", ln) + " [译]"
                for ln in rows))
        return outs


def translate(mode, engine_cls=EntryPreservingEngine):
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "split_src.pdf")
    out = str(Path(tmpdir) / f"split_{mode}.pdf")
    make_split_toc_pdf(src)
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


def assert_entries_aligned(actual_ys, expect_ys, label):
    """7 个译文条目写在 7 个视觉行位置（折行条目写在其首行）。"""
    assert len(actual_ys) == 7, (
        f"{label}: 译文条目数应=7, got {len(actual_ys)}")
    worst = max(abs(a - e) for a, e in zip(actual_ys, expect_ys[:7]))
    print(f"  {label}: {len(actual_ys)} 条目, 最大行位偏差 {worst:.1f}pt")
    assert worst <= 2.0, (
        f"{label}: 译文条目位置与原文错位（堆积）, 最大偏差 {worst:.1f}pt")


def test_01_lr_split_rows_aligned():
    """场景 1: lr 模式——同 y 拆分目录译文按条目对齐（用户文档场景）"""
    out, stats = translate("bilingual_lr")
    assert_entries_aligned(translated_row_ys(out, 0), visual_row_ys(), "lr")
    print("  PASS -- lr 目录条目位置保持")


def test_02_mono_split_rows_aligned():
    """场景 2: mono 模式——原位替换同样按条目对齐"""
    out, stats = translate("mono")
    assert_entries_aligned(translated_row_ys(out, 0), visual_row_ys(), "mono")
    print("  PASS -- mono 目录条目位置保持")


def test_03_bilingual_page_split_rows_aligned():
    """场景 3: 页内双语——译文页条目位置保持"""
    out, stats = translate("bilingual")
    assert_entries_aligned(translated_row_ys(out, 1), visual_row_ys(),
                           "bilingual")
    print("  PASS -- 页内双语目录条目位置保持")


def test_04_segment_text_entry_level():
    """场景 4: 目录块拆为逐条目独立送翻（每段一条短文本，无碎片行）"""
    CapturingEngine.received = []
    translate("mono", CapturingEngine)
    toc_texts = [t for t in CapturingEngine.received
                 if "STM-00000" in t or "STM-99999" in t]
    # 条目化：7 个条目 = 7 个独立段，每段单条短文本（真实 LLM 对短文本
    # 返回稳定；整块长目录送翻才会触发合并/丢编号/点线折叠等结构崩坏）
    assert len(toc_texts) == 7, (
        f"目录应拆为 7 个条目段, got {len(toc_texts)}: {toc_texts!r}")
    for t in toc_texts:
        assert "\n" not in t.strip(), f"条目段应为单行文本: {t!r}"
        assert not re.fullmatch(r"\s*\d+\s*", t), (
            f"不应存在独立页码碎片段: {t!r}")
    wrapped = [t for t in toc_texts if "MBC (STM-99999)" in t]
    assert len(wrapped) == 1, "折行续行应并入所在条目段"
    assert "Wrapped Entry" in wrapped[0], "折行条目段应含主行文本"
    print("  PASS -- 目录拆为 7 个条目段独立送翻，无碎片")


def test_07_real_llm_unstable_entry_return():
    """场景 7: 单条目返回多行/带噪音（真实 LLM 波动）仍按条目 rect 写回"""

    class NoisyEntryEngine:
        """模拟真实 LLM：多数条目正常返回，个别条目折成 2 行或带首尾噪音。"""

        def __init__(self):
            self.glossary = GlossaryManager()
            self.batch_size = 25
            self.max_workers = 1
            self.skip_numeric = True

        def _translate_batch_with_retry(self, texts, source_lang, target_lang):
            outs = []
            for t in texts:
                if "Wrapped Entry" in t:
                    # 个别条目返回 2 行（主行 + 说明行）
                    outs.append(t + " [译]\n(详见第 26 页)")
                elif t.strip().startswith("1 "):
                    # 首条目返回带前缀噪音
                    outs.append("[目录条目] " + t + " [译]")
                else:
                    outs.append(t + " [译]")
            return outs

    out, stats = translate("bilingual_lr", NoisyEntryEngine)
    ys = translated_row_ys(out, 0)
    expect = visual_row_ys()
    # 7 个条目各自写回各自 rect（首行 y0 对齐）；多行返回折在条目 rect 内
    assert len(ys) >= 7, f"译文条目应≥7, got {len(ys)}"
    # 每个条目 rect 的首行位置必须命中前 7 个视觉行槽位（±2pt）
    entry_tops = [y for y in ys
                  if any(abs(y - e) <= 2.0 for e in expect[:7])]
    assert len(entry_tops) == 7, (
        f"7 个条目首行应对齐视觉行槽位, got {len(entry_tops)}: {sorted(ys)}")
    print("  PASS -- LLM 不稳定条目返回仍按条目 rect 写回")


def test_05_key_mismatch_falls_back():
    """场景 5: 译文编号序列与源不一致时降级整体写入（不 crash、不错位）"""
    out, stats = translate("bilingual_lr", RenumberingEngine)
    doc = pymupdf.open(out)
    text = doc[0].get_text()
    doc.close()
    assert "[译]" in text, "降级路径译文缺失"
    print("  PASS -- 编号不一致降级整体写入")


def test_06_label_value_pairs_aligned():
    """场景 6: 标签-值同 y 对（页眉 Bearb./Auth. 形态）按视觉行对齐"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "kv.pdf")
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    labels = ["Bearb./Auth.:", "Department.:", "Date:",
              "CRS Version:", "Page:"]
    values = ["Philipp Trojan", "RD/KEL", "2025-10-09", "001", "1 von/of 224"]
    y = 700.0
    for lab, val in zip(labels, values):
        page.insert_text((389, y), lab)
        page.insert_text((467, y), val)
        y += 11.5
    doc.save(src)
    doc.close()

    out = str(Path(tmpdir) / "kv_out.pdf")
    PdfTranslator(EntryPreservingEngine()).translate(
        src, "en", "zh", out, output_mode="bilingual_lr")
    ys = translated_row_ys(out, 0)
    expect = [700.0 - 11.5 + 11.5 * i for i in range(5)]  # 以实际为准
    # 以源视觉行为基准
    src_ys = []
    d2 = pymupdf.open(src)
    for b in d2[0].get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)["blocks"]:
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            lb = ln["bbox"]
            if src_ys and abs(lb[1] - src_ys[-1]) < 1.0:
                continue
            src_ys.append(lb[1])
    d2.close()
    assert len(ys) == 5, f"标签-值译文应=5 行, got {len(ys)}"
    worst = max(abs(a - e) for a, e in zip(sorted(ys), src_ys))
    print(f"  标签-值: 5 行, 最大偏差 {worst:.1f}pt")
    assert worst <= 2.0, f"标签-值译文错位 {worst:.1f}pt"
    print("  PASS -- 标签-值同 y 对按视觉行对齐")


def make_unordered_toc_pdf(path):
    """复现真实文档第 8/10/11 页目录块：折行条目的同视觉行碎片

    第二视觉行的两个碎片用不同字号插入（y0 差 >1.0 不会被同 y 合并），
    且按内容流乱序发射（先 y0 大的片段、后 y0 小的点线），提取后行序
    y0 非严格递增 —— 修复前整页目录因此降级整块流式写回。
    """
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    f = 11
    page.insert_text((67, 100), "1 Entry One (STM-00001) ..... 15", fontsize=f)
    page.insert_text((103, 112.5), "1.1 Wrapped Entry (STM-00002)", fontsize=f)
    # 同一视觉行（折行第 2 行）的两个碎片：MBC 用更小字号（y0 差 >1.0 不
    # 会被同 y 合并），且先发射 y0 较大的 MBC、后发射 y0 较小的点线，
    # 与真实文档第 8/10/11 页的乱序发射形态一致
    page.insert_text((141, 125.0), "MBC (STM-00003)", fontsize=9)
    page.insert_text((185, 124.0), "..... 16", fontsize=f)
    page.insert_text((67, 137.5), "2 Entry Two (STM-00005) ..... 17", fontsize=f)
    page.insert_text((79, 150), "2.1 Entry Three (STM-00006) ..... 18", fontsize=f)
    page.insert_text((67, 162.5), "3 Entry Four (STM-00007) ..... 19", fontsize=f)
    doc.save(path)
    doc.close()


def test_08_out_of_order_fragments_entry_aligned():
    """场景 8: 折行碎片乱序发射（y0 非递增）仍走目录条目化对齐"""
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "unordered_src.pdf")
    out = str(Path(tmpdir) / "unordered_lr.pdf")
    make_unordered_toc_pdf(src)

    # RED 前提：合成件确实复现乱序发射（提取行序 y0 存在倒降）
    doc = pymupdf.open(src)
    ys = [ln["bbox"][1] for b in doc[0].get_text("dict")["blocks"]
          if b.get("type", 0) == 0 for ln in b.get("lines", [])]
    doc.close()
    assert any(ys[i + 1] <= ys[i] for i in range(len(ys) - 1)), (
        f"合成件应复现乱序发射, got {ys}")

    # 条目化：5 个编号条目各成独立段（折行两个碎片并入 1.1 条目）
    CapturingEngine.received = []
    PdfTranslator(CapturingEngine()).translate(
        src, "en", "zh", out, output_mode="bilingual_lr")
    toc_texts = [t for t in CapturingEngine.received
                 if "STM-0000" in t]
    assert len(toc_texts) == 5, (
        f"目录应拆为 5 个条目段, got {len(toc_texts)}: {toc_texts!r}")
    wrapped = [t for t in toc_texts if "Wrapped Entry" in t]
    assert len(wrapped) == 1 and "MBC" in wrapped[0], (
        f"折行碎片应并入所在条目, got {wrapped!r}")

    # 写回：5 条目首行对齐编号行槽位（±2pt）
    actual = translated_row_ys(out, 0)
    expect = []
    doc = pymupdf.open(src)
    for b in doc[0].get_text("dict")["blocks"]:
        if b.get("type", 0) != 0:
            continue
        for ln in b.get("lines", []):
            text = "".join(sp.get("text", "") for sp in ln.get("spans", []))
            if re.match(r"^\s*\d+(?:\.\d+)*", text):
                expect.append(ln["bbox"][1])
    doc.close()
    expect.sort()
    assert len(actual) == 5, f"译文条目应=5, got {len(actual)}"
    worst = max(abs(a - e) for a, e in zip(sorted(actual), expect))
    print(f"  乱序碎片: 5 条目, 最大行位偏差 {worst:.1f}pt")
    assert worst <= 2.0, (
        f"译文条目位置与原文错位（堆积）, 最大偏差 {worst:.1f}pt")
    print("  PASS -- 折行碎片乱序发射仍按条目对齐写回")


def test_09_sorted_visual_rows_unit():
    """场景 9: _sorted_visual_rows 纯函数行为（排序/不可写回判定）"""
    from backend.translator.pdf_translator import _sorted_visual_rows
    R = pymupdf.Rect
    # 乱序输入（先 y0 大的碎片、后 y0 小的点线）→ 排序后通过
    texts = ["frag", "entry-B", "dots", "entry-C"]
    rects = [R(141, 136, 220, 146), R(67, 120, 200, 130),
             R(185, 123, 300, 133), R(67, 158, 200, 168)]
    got = _sorted_visual_rows(texts, rects)
    assert got is not None, "乱序同视觉行碎片应排序通过"
    assert got[0] == ["entry-B", "dots", "frag", "entry-C"], got[0]
    assert [r.y0 for r in got[1]] == [120, 123, 136, 158]
    assert texts[0] == "frag", "入参不应被修改"
    # 已序输入 → 原样通过
    texts2 = ["a", "b", "c"]
    rects2 = [R(0, 10, 5, 20), R(0, 30, 5, 40), R(0, 50, 5, 60)]
    got2 = _sorted_visual_rows(texts2, rects2)
    assert got2 is not None and got2[0] == texts2
    # 排序后仍同 y0（真正重叠布局）→ None
    assert _sorted_visual_rows(["a", "b"],
                               [R(0, 10, 5, 20), R(0, 10, 5, 20)]) is None
    # 矩形无效 / 行数不足 → None
    assert _sorted_visual_rows(["a", "b"], [None, R(0, 10, 5, 20)]) is None
    assert _sorted_visual_rows(["only"], [R(0, 10, 5, 20)]) is None
    print("  PASS -- _sorted_visual_rows 排序/校验行为正确")


if __name__ == "__main__":
    tests = [test_01_lr_split_rows_aligned,
             test_02_mono_split_rows_aligned,
             test_03_bilingual_page_split_rows_aligned,
             test_04_segment_text_entry_level,
             test_05_key_mismatch_falls_back,
             test_06_label_value_pairs_aligned,
             test_07_real_llm_unstable_entry_return,
             test_08_out_of_order_fragments_entry_aligned,
             test_09_sorted_visual_rows_unit]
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
