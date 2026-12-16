# -*- coding: utf-8 -*-
"""批量翻译完整性守卫（TDD）：长段译文丢失时逐段补译，杜绝双语模式静默漏译。

运行: python _test_batch_completeness.py

生产证据：某 215 页 PDF 任务 result_stats 显示 written_blocks==text_blocks 且
overflow=0（写入层无异常），但页面存在"仅编号灰行、无中文"的长段——即该段译文
在解析层被静默丢失（模型重复编号覆盖/截断），残留下过短译文被原样写入。
本组测试复现该丢失并要求补译兜底。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf  # noqa: E402

from backend.glossary.loader import GlossaryManager  # noqa: E402
from backend.translator.base import TranslationEngine  # noqa: E402
from backend.translator.pdf_translator import PdfTranslator  # noqa: E402

LONG_PARA = (
    "The contractor shall ensure that the scope of supply meets all the "
    "requirements set forth in the requirement specifications. In particular, "
    "the contractor shall ensure that the planned tests and checks are suited "
    "to and sufficient for the development and delivery of a specification-"
    "compliant scope of supply, even in such cases where the type or number of "
    "tests and checks is proposed by the client. Should the contractor deem "
    "further tests and checks to be necessary, the contractor shall notify the "
    "client of this without delay and take appropriate action. Neither the "
    "performance of tests and checks by the contractor or client nor compliance "
    "with such tests and checks shall ever relieve the contractor of the "
    "obligation to fulfill the requirements of the requirement specifications. "
    "The contractor shall document fulfillment of the requirements in writing by "
    "means of test plans and reports."
)
LONG_ZH = (
    "承包商应确保供货范围满足要求规范中规定的所有要求。特别是，承包商应确保所计划"
    "的试验和检查适合并足以开发和交付符合规范的供货范围，即使试验和检查的类型"
    "或数量由客户提出。承包商如认为有必要进行进一步试验和检查，应毫不迟延地通"
    "知客户并采取适当措施。承包商或客户执行试验和检查以及符合这些试验和检查，"
    "均不能免除承包商履行要求规范要求的义务。承包商应以试验计划和报告的书面形"
    "式记录要求的履行情况。"
)


class ScriptedLLM:
    """批量响应按脚本给出；非批量（单段）调用返回 single_response 并计数。"""

    def __init__(self, batch_responses, single_response):
        self.config = SimpleNamespace(enable_thinking=False)
        self._batch = list(batch_responses)
        self.single_response = single_response
        self.single_calls = 0
        self.max_tokens_seen = []

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        self.max_tokens_seen.append(max_tokens)
        user = messages[-1]["content"]
        if user.startswith("Translate the following:"):
            return self._batch.pop(0)
        self.single_calls += 1
        return self.single_response


def make_engine(llm):
    return TranslationEngine(llm=llm, glossary=GlossaryManager(),
                             batch_size=25, max_workers=1)


class CompletenessGuardTest(unittest.TestCase):
    def test_duplicate_number_overwrite_loss_is_refilled(self):
        # 生产丢失形态：模型将长段译成编号残片（如仅剩 "STD-CODE"），
        # 残片非空且不等于原文，旧解析逻辑视为有效译文原样返回 → 双语层跳过中文。
        # 守卫应识别残片（原文子串/目标语言无 CJK）并单独补译。
        llm = ScriptedLLM(
            batch_responses=[
                "[1] 甲段中文译文\n"
                "[2] STD-CODE\n"
                "[3] 丙段中文译文"
            ],
            single_response=LONG_ZH,
        )
        engine = make_engine(llm)
        out = engine._translate_batch_with_retry(
            ["甲段原文", LONG_PARA, "丙段原文"], "en", "zh")
        self.assertEqual(llm.single_calls, 1)
        self.assertIn("承包商应确保", out[1])

    def test_missing_numbers_fallback_to_original_is_refilled(self):
        # 响应截断缺编号 → 旧逻辑回退原文（双语层 translated==orig 静默跳过）。
        llm = ScriptedLLM(
            batch_responses=["[1] 甲段中文译文"],
            single_response=LONG_ZH,
        )
        engine = make_engine(llm)
        out = engine._translate_batch_with_retry(
            ["甲段原文", LONG_PARA, LONG_PARA + " extra"], "en", "zh")
        self.assertEqual(llm.single_calls, 2)
        self.assertNotEqual(out[1], LONG_PARA)
        self.assertNotEqual(out[2], LONG_PARA + " extra")

    def test_complete_response_triggers_no_refill(self):
        # 完整响应不得触发补译（防止守卫过度触发浪费调用）。
        llm = ScriptedLLM(
            batch_responses=[
                "[1] 甲段中文译文\n[2] " + LONG_ZH + "\n[3] 丙段中文译文"
            ],
            single_response=LONG_ZH,
        )
        engine = make_engine(llm)
        out = engine._translate_batch_with_retry(
            ["甲段原文", LONG_PARA, "丙段原文"], "en", "zh")
        self.assertEqual(llm.single_calls, 0)
        self.assertEqual(out[1], LONG_ZH)

    def test_thinking_off_max_tokens_cap_not_binding_for_large_batch(self):
        # thinking_off 旧硬上限 2048 会使大批量长段输出被截断；应放宽。
        texts = [LONG_PARA] * 6
        llm = ScriptedLLM(
            batch_responses=[
                "\n".join(f"[{i}] 第{i}段中文" for i in range(1, 7))
            ],
            single_response=LONG_ZH,
        )
        engine = make_engine(llm)
        engine._translate_batch_call(texts, "en", "zh")
        self.assertGreater(llm.max_tokens_seen[0], 2048)


class BilingualLongParagraphTest(unittest.TestCase):
    """用户可见层复现：长段译文丢失时，双语 PDF 仍应写出中文。"""

    def test_long_paragraph_chinese_written_after_refill(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        src = Path(tmp.name) / "in.pdf"
        out = Path(tmp.name) / "out.pdf"
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 545, 320), LONG_PARA,
                            fontsize=10, fontname="helv")
        doc.save(src)
        doc.close()

        llm = ScriptedLLM(
            batch_responses=["[1] STD-CODE"],  # 长段中文丢失
            single_response=LONG_ZH,
        )
        engine = make_engine(llm)
        stats = PdfTranslator(engine).translate(
            str(src), "en", "zh", str(out), output_mode="bilingual")
        self.assertEqual(stats["overflow_blocks"], 0)
        full = pymupdf.open(out)[0].get_text("text")
        self.assertIn("承包商应确保", full)
        # 原文仍保留（双语不擦除）
        self.assertIn("The contractor shall ensure", full)


if __name__ == "__main__":
    unittest.main(verbosity=2)
