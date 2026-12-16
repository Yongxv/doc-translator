"""
PDF 翻译修复验证脚本 — 复现"译文丢失"bug 并验证修复

构造三类典型文本块:
  1. 正常块（译文能放下）
  2. 临界高度块（行高紧凑，旧行为会丢失）
  3. 极小区域长文本块（旧行为会丢失）

用 Mock LLM（固定返回中文译文）跑完整 PdfTranslator 流程，
检查输出 PDF 中每块的译文是否真的写入了。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class MockLLM:
    """Mock LLM — 按批次编号返回固定中文译文"""
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        user_msg = messages[-1]["content"]
        import re
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        lines = []
        for num, text in nums:
            lines.append(f"[{num}] 汽车前照灯模块功能规范要求测试验证")
        return "\n".join(lines)


def build_test_pdf(path: str):
    """构造含三类典型文本块的测试 PDF

    原文用足够高的框写入，get_text 提取的 block bbox 会自然紧贴
    实际文字边界 —— 这正是真实 PDF 中译入中文时面临的情况。
    """
    doc = pymupdf.open()
    page = doc.new_page()

    # 块1: 单行英文（译文中文 16 字比原文宽，但区域宽度足够）
    page.insert_textbox(pymupdf.Rect(50, 50, 350, 100), "Normal block text",
                         fontsize=11, fontname="helv")
    # 块2: 单行短英文（区域窄，译文需折行 → 高度需求翻倍）
    page.insert_textbox(pymupdf.Rect(50, 120, 220, 170), "Tight block",
                         fontsize=10, fontname="helv")
    # 块3: 多行长文本（译文更长，多行场景）
    page.insert_textbox(pymupdf.Rect(50, 200, 350, 280),
                         "Long paragraph line one\nSecond line of paragraph",
                         fontsize=9, fontname="helv")

    doc.save(path)
    doc.close()


def run_translation(pdf_path: str, output_path: str) -> dict:
    """用 Mock LLM 跑完整翻译流程"""
    engine = TranslationEngine(
        llm=MockLLM(),
        glossary=GlossaryManager(),  # 未加载词汇库
        batch_size=25,
        max_workers=1,
    )
    translator = PdfTranslator(engine)
    return translator.translate(
        file_path=pdf_path,
        source_lang="en",
        target_lang="zh",
        output_path=output_path,
    )


def count_written_blocks(pdf_path: str) -> int:
    """统计输出 PDF 中写入的译文块数。

    译文可能被 fill_textbox 折行（提取文本含换行），
    因此用短关键词「汽车前照灯」而非完整长句匹配。
    """
    doc = pymupdf.open(pdf_path)
    count = 0
    for page in doc:
        text = page.get_text("text")
        # 去除换行后统计关键词出现次数（同一块译文可能被折成多行）
        count += text.replace("\n", "").count("汽车前照灯")
    doc.close()
    return count


if __name__ == "__main__":
    import tempfile, os
    tmpdir = tempfile.mkdtemp()
    src = os.path.join(tmpdir, "input.pdf")
    out = os.path.join(tmpdir, "output.pdf")

    build_test_pdf(src)

    # 确认测试 PDF 有 3 个可提取文本块
    doc = pymupdf.open(src)
    src_blocks = [b for b in doc[0].get_text("dict")["blocks"] if b["type"] == 0]
    doc.close()
    print(f"测试 PDF 文本块数: {len(src_blocks)} (预期 3)")

    stats = run_translation(src, out)
    print(f"翻译统计: translated={stats['total_translated']}, total={stats['total_segments']}")

    written = count_written_blocks(out)
    print(f"输出 PDF 实际写入的译文块数: {written} (预期 3)")
    if written < 3:
        print(f"!!! BUG 复现: {3 - written} 个块的译文丢失（探测通过但写入失败）")
        sys.exit(1)
    else:
        print("PASS: 所有块的译文都成功写入")
