"""
PDF 双语对照模式译文字号一致性测试

复现用户反馈：双语模式下译文中文字体大小不一致。
根因：每个间隙块的字号独立二分自适应（4~10pt 连续乱跳）。

期望行为（页面级统一字号）:
  1. 同一页所有间隙译文使用统一字号（取各块最大可容纳字号的最小值），
     页内视觉一致
  2. 统一字号 ≤ 每块的最大可容纳字号 → 全部完整写入，零截断
  3. 间隙极端紧张（4pt 下限也放不下）的块保持下限部分写入降级
  4. 退化为替换模式的块（无下方间隙）不受影响，仍原位自适应写入
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf

from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager

# A4 竖版
PAGE_W, PAGE_H = 595, 842
# 文本块水平范围（同列，垂直互为遮挡）
X0, X1 = 50, 350
ORIG_SIZE = 10.0


def make_src_pdf(path):
    """构造一页多块 PDF：块 A/D 下方间隙宽裕，块 B 间隙紧张，
    块 C 下方紧贴遮挡块（无间隙 → 退化为替换模式）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)

    def put(y, text):
        # insert_textbox 放不下时完全不写入：矩形需容纳折行后的全部文本
        rect = pymupdf.Rect(X0, y, X1, y + 36)
        rv = page.insert_textbox(rect, text, fontsize=ORIG_SIZE, fontname="helv")
        assert rv >= 0, f"insert_textbox 写入失败 y={y}: rv={rv}"

    # A: y 50~86，下一块 B 在 y=150 → 间隙约 63pt（宽裕，fit = 原字号 10pt）
    put(50, "Block A text. Introduction to the headlamp system and its components.")
    # B: y 150~186 矩形（实际文本 bbox 约 150~172），下一块 D 在 y=190
    # → B 间隙约 173~188 高 15pt（紧张，10pt 译文两行需 ~26pt 放不下，
    #    fit 明显小于 10pt）
    put(150, "Block B text. The LED module provides excellent light output.")
    # D: y 190~226，下方到页底边距 → 间隙巨大（宽裕，fit = 10pt）
    put(190, "Block D text. General requirements for the assembly process.")
    # C: y 300~336 矩形（实际文本 bbox 约到 y≈311），下方 E 在 y=316：
    # E bbox y0≈317 → C 间隙约 3pt < 5.5pt 下限 → 无可用间隙 → fallback
    put(300, "Block C tight block no gap below")
    # E: C 的下方遮挡块（紧贴 C 下方）
    put(316, "Block E obstacle text below block C")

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
    import tempfile
    tmpdir = tempfile.mkdtemp()
    src = str(Path(tmpdir) / "font_src.pdf")
    out = str(Path(tmpdir) / f"font_{mode}.pdf")
    make_src_pdf(src)
    stats = PdfTranslator(MockEngine()).translate(src, "en", "zh", out, output_mode=mode)
    return out, stats


def translation_spans(pdf_path):
    """提取所有译文 span（含 [T] 前缀），返回 [(size, y0, text)]"""
    doc = pymupdf.open(pdf_path)
    spans = []
    for page in doc:
        for block in page.get_text("dict").get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if "[T]" in span.get("text", ""):
                        spans.append((span["size"], span["bbox"][1], span["text"]))
    doc.close()
    return spans


def test_01_bilingual_unified_fontsize():
    """场景 1: 双语模式页内间隙译文字号统一"""
    out, stats = translate("bilingual")
    spans = translation_spans(out)
    print(f"  fallback 块数: {stats['bilingual_fallback_blocks']}")
    assert stats["bilingual_fallback_blocks"] == 1, (
        f"块 C 应退化为替换模式, got {stats['bilingual_fallback_blocks']}"
    )

    # 间隙译文（A/B/D 的译文在各自 gap：y 约 70、166、197）
    gap_spans = [s for s in spans if s[1] < 290]
    fallback_spans = [s for s in spans if 290 <= s[1] <= 320]

    assert len(gap_spans) >= 3, f"应有 3 个间隙译文, got {len(gap_spans)}: {gap_spans}"
    assert fallback_spans, "块 C 的替换模式译文缺失"

    sizes = {round(s[0], 2) for s in gap_spans}
    print(f"  间隙译文字号集合: {sizes}")
    for size, y, text in gap_spans:
        print(f"    size={size:.2f} y={y:.1f} text={text[:45]!r}")
    assert len(sizes) == 1, (
        f"页内间隙译文字号不统一: {sizes}（用户反馈的问题）"
    )
    print("  PASS -- 页内间隙译文统一字号")


def test_02_unified_no_truncation():
    """场景 2: 统一字号下间隙译文完整写入（零截断）"""
    out, stats = translate("bilingual")
    assert stats["overflow_blocks"] == 0, (
        f"统一字号不应产生截断, overflow={stats['overflow_blocks']}"
    )
    # 间隙译文内容完整：三块译文全文可提取
    doc = pymupdf.open(out)
    full_text = ""
    for page in doc:
        full_text += page.get_text()
    doc.close()
    for key in ("Block A", "Block B", "Block D"):
        assert f"[T] {key}" in full_text, f"译文不完整: {key} 段缺失"
    print("  PASS -- 统一字号零截断")


def test_03_mono_unchanged():
    """场景 3: mono 模式不受影响（原位替换，字号逼近原字号）"""
    out, stats = translate("mono")
    spans = translation_spans(out)
    assert spans, "mono 模式译文缺失"
    sizes = {round(s[0], 2) for s in spans}
    print(f"  mono 译文字号: {sizes}")
    # mono 原位替换：字号应等于或接近原字号 10pt（布局宽松时为 10pt）
    assert all(s <= ORIG_SIZE + 0.01 for s in sizes), f"mono 字号超过原字号: {sizes}"
    print("  PASS -- mono 模式行为不变")


if __name__ == "__main__":
    tests = [test_01_bilingual_unified_fontsize, test_02_unified_no_truncation, test_03_mono_unchanged]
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
