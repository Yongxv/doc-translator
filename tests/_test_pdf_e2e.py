"""端到端真实场景模拟：多页多块 + 表格 + 长短文本混合，验证整体写入率"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class MockLLM:
    """模拟真实 LLM：英文原文 → 不同长度的中文译文"""
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        lines = []
        for num, text in nums:
            # 按原文长度生成成比例的中文译文（模拟真实翻译的长度变化）
            n_zh = max(4, len(text) // 3)
            zh = '车灯功能要求规范测试验证模块性能信号系统' * 20
            lines.append(f"[{num}] {zh[:n_zh]}")
        return "\n".join(lines)


def build_doc(path):
    doc = pymupdf.open()
    # 页1: 标题 + 多个长短段落
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 545, 80), "Headlamp System Requirement",
                        fontsize=16, fontname="helv")
    for i in range(8):
        y = 100 + i * 40
        page.insert_textbox(pymupdf.Rect(50, y, 545, y + 30),
                            f"Requirement paragraph number {i} with various text length for testing",
                            fontsize=10, fontname="helv")
    # 页2: 表格类（短文本、紧凑布局）
    page2 = doc.new_page()
    labels = ["No", "Item", "Function", "Signal", "Note"]
    for c, lab in enumerate(labels):
        x = 50 + c * 100
        page2.insert_textbox(pymupdf.Rect(x, 50, x + 95, 80), lab,
                             fontsize=9, fontname="helv")
    for r in range(10):
        for c in range(5):
            x = 50 + c * 100
            y = 90 + r * 25
            page2.insert_textbox(pymupdf.Rect(x, y, x + 95, y + 20),
                                 f"Cell {r}-{c} data", fontsize=8, fontname="helv")
    # 页3: 长文本密集页
    page3 = doc.new_page()
    for i in range(20):
        y = 50 + i * 35
        page3.insert_textbox(pymupdf.Rect(50, y, 545, y + 30),
                             f"Long specification line {i} describing headlamp performance and signal requirements",
                             fontsize=9, fontname="helv")
    doc.save(path)
    doc.close()


if __name__ == "__main__":
    import tempfile, os
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.pdf"), os.path.join(tmpdir, "out.pdf")
    build_doc(src)

    d = pymupdf.open(src)
    blocks = sum(1 for p in d for b in p.get_text("dict")["blocks"] if b["type"] == 0)
    d.close()
    print(f"输入 PDF: 3 页, {blocks} 个文本块")

    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=4)
    stats = PdfTranslator(engine).translate(src, "en", "zh", out)
    print(f"翻译: {stats['total_translated']}/{stats['total_segments']}, "
          f"完整写入: {stats['written_blocks']}, 部分写入: {stats['overflow_blocks']}, "
          f"空译文保留原文: {stats['skipped_empty_blocks']}")

    # 统计输出 PDF 的中文内容覆盖率（按字符数，避免 get_text 块合并干扰统计）
    d = pymupdf.open(out)
    out_zh_chars = 0
    for p in d:
        for ch in p.get_text("text"):
            if '\u4e00' <= ch <= '\u9fff':
                out_zh_chars += 1
    d.close()

    # 预期写入的中文字符数（Mock 译文的字符总量）
    # 注意：引擎构建 prompt 时会把块文本单行化，MockLLM 按单行化后的
    # 文本长度生成译文，预期值必须用同一口径计算
    d = pymupdf.open(src)
    expected_zh = 0
    for p in d:
        for b in p.get_text("dict")["blocks"]:
            if b["type"] == 0:
                text = "".join(s["text"] for l in b.get("lines", [])
                               for s in l.get("spans", []))
                safe_text = " ".join(text.strip().split())
                expected_zh += max(4, len(safe_text) // 3)
    d.close()

    print(f"输出中文字符数: {out_zh_chars}, 预期: {expected_zh}")

    rate = out_zh_chars / expected_zh * 100 if expected_zh else 100
    print(f"中文字符覆盖率: {rate:.0f}%")
    assert rate >= 95, f"FAIL: 覆盖率过低 {rate:.0f}%"
    print("PASS: 真实场景模拟翻译写入率 >= 95%")
