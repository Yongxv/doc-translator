# -*- coding: utf-8 -*-
"""base._collect_and_translate 协作式取消：进度回调抛异常时快速丢弃未开始批次（TDD）。

运行: python _test_cancel_batches.py
"""
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.translator.base import BaseDocumentTranslator, TranslationSegment  # noqa: E402


class _FakeGlossary:
    is_loaded = False


class _FakeEngine:
    """batch_size=1 + max_workers=1 → 批次严格串行，取消行为可确定断言。

    delay 让每批翻译耗时可控：无 delay 时批处理瞬间完成，工作线程会在主线程
    调用 cancel() 之前跑完全部批次，无法验证「丢弃未开始批次」。给一个小 delay，
    主线程就能在尾部批次仍处 PENDING 时取消它们。
    """

    def __init__(self, n_batches, delay=0.0):
        self.batch_size = 1
        self.max_workers = 1
        self.glossary = _FakeGlossary()
        self.timeout = 90
        self.llm = None  # 短文档不触发上下文分析，无需真实模型
        self.calls = 0
        self._n = n_batches
        self._delay = delay

    def _translate_batch_with_retry(self, texts, source_lang, target_lang, context=None):
        if self._delay:
            time.sleep(self._delay)
        self.calls += 1
        return [t.upper() for t in texts]


class _Sentinel(Exception):
    pass


class CancelBatchesTest(unittest.TestCase):
    def _segments(self, n):
        return [TranslationSegment(f"seg{i}", lambda _t: None) for i in range(n)]

    def test_callback_exception_cancels_pending_batches(self):
        engine = _FakeEngine(10, delay=0.03)
        translator = BaseDocumentTranslator(engine)

        def callback(step, current, total):
            # 初始 current=0；每完成一批 current 递增。完成第 2 批后请求终止。
            if current >= 2:
                raise _Sentinel("cancel")

        with self.assertRaises(_Sentinel):
            translator._collect_and_translate(
                self._segments(10), "en", "zh", progress_callback=callback)
        # max_workers=1 串行：前 2 批完成后回调抛异常，此时至多再有 1 批已在途，
        # 其余尾部批次仍 PENDING 被 cancel() 丢弃，绝不跑满 10 批。
        self.assertLessEqual(engine.calls, 3)
        self.assertLess(engine.calls, 10)

    def test_no_callback_translates_all(self):
        engine = _FakeEngine(4)
        translator = BaseDocumentTranslator(engine)
        stats = translator._collect_and_translate(
            self._segments(4), "en", "zh", progress_callback=None)
        self.assertEqual(engine.calls, 4)
        self.assertEqual(stats["translated"], 4)

    def test_callback_without_cancel_translates_all(self):
        engine = _FakeEngine(4)
        translator = BaseDocumentTranslator(engine)
        seen = []
        stats = translator._collect_and_translate(
            self._segments(4), "en", "zh",
            progress_callback=lambda s, c, t: seen.append(c))
        self.assertEqual(engine.calls, 4)
        self.assertEqual(stats["translated"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
