# -*- coding: utf-8 -*-
"""LLM 全局并发限流：多引擎并发翻译时对 llm.chat 的同时调用不超过上限。

运行: python _test_llm_concurrency.py
"""
import re
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine


class CountingLLM:
    """记录并发峰值的假 LLM；enable_thinking=False 走 thinking_off 分支。"""

    def __init__(self):
        from types import SimpleNamespace
        self.config = SimpleNamespace(enable_thinking=False, supports_system_role=True)
        self._lock = threading.Lock()
        self.now = 0
        self.peak = 0

    def chat(self, messages, **kwargs):
        with self._lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(0.08)
        with self._lock:
            self.now -= 1
        # 根据 user message 中的 [N] 编号生成格式正确的响应
        user = messages[-1]["content"]
        nums = re.findall(r"\[(\d+)\]", user)
        if nums:
            return "\n".join(f"[{n}] 译文{n}" for n in dict.fromkeys(nums))
        return "[1] 译文"


class LLMConcurrencyCapTest(unittest.TestCase):
    def tearDown(self):
        concurrency._reset_for_test()

    def test_global_cap_across_engines(self):
        """6 个线程各自拥有引擎共享同一 LLM，并发 chat 峰值应 <= 2。"""
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(llm_max_concurrency=2)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)

        shared = CountingLLM()
        texts = ["Hello world segment number %d" % i for i in range(3)]

        errors = []

        def run(idx):
            try:
                eng = TranslationEngine(
                    llm=shared,
                    glossary=GlossaryManager(),
                    batch_size=25,
                    max_workers=4,
                    timeout=30,
                )
                eng._translate_batch_call(texts, "en", "zh")
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=run, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 打印诊断信息
        print(f"\n  peak={shared.peak}, errors={len(errors)}")
        if errors:
            print(f"  first error: {errors[0]}")

        # 断言：所有线程正常执行完毕（防止 chat 未真实触发时静默通过）
        self.assertEqual(errors, [], f"线程执行异常: {errors[:2]}")
        # 断言：并发峰值不超过配置上限 2
        self.assertLessEqual(shared.peak, 2,
                             f"LLM 并发峰值 {shared.peak} 超过上限 2")
        self.assertGreaterEqual(shared.peak, 1,
                                "peak 应至少为 1（chat 确实被调用了）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
