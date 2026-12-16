# -*- coding: utf-8 -*-
"""大文件闸门：超过阈值的文件须获取全局槽位才翻译；等待期间可被取消。

运行: python _test_bigfile_gate.py
"""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig
from frontend import access_ui


class FakeHistory:
    def __init__(self, cancel=False):
        self._cancel = cancel
        self.steps = []
        self.completed = False
        self.cancelled = False
        self.failed = False

    def update_progress(self, task, step, cur, total):
        self.steps.append(step)

    def is_cancel_requested(self, task):
        return self._cancel

    def complete(self, task, path=None, result=None):
        self.completed = True

    def fail_cancelled(self, task):
        self.cancelled = True

    def fail_scan_unreadable(self, task):
        self.failed = True

    def fail_empty_document(self, task):
        self.failed = True

    def fail(self, task, error=None):
        self.failed = True

    def cleanup_work(self, task):
        pass


class FakePipeline:
    def __init__(self):
        self.calls = 0

    def quick_check_model(self, timeout=15):
        return True, "ok"

    def translate_file(self, **kwargs):
        self.calls += 1
        return {"success": True}


def _make_task(tmp, size_bytes):
    inp = Path(tmp) / "source.pdf"
    inp.write_bytes(b"x" * size_bytes)
    return SimpleNamespace(
        task_id="t1", owner_id=1, input_path=inp,
        staging_path=Path(tmp) / "output.pdf", workdir=Path(tmp))


class BigFileGateTest(unittest.TestCase):
    def setUp(self):
        concurrency._reset_for_test()
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(big_file_threshold_mb=1, big_file_max_concurrent=1)
        concurrency.init_from_config(cfg)

    def tearDown(self):
        concurrency._reset_for_test()

    def _params(self):
        return {"source_lang": "en", "target_lang": "zh", "layout": "mono"}

    def test_small_file_skips_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 100)  # < 1MB
            h, p = FakeHistory(), FakePipeline()
            access_ui._run_translation_background(h, task, self._params(), p)
            self.assertTrue(h.completed)
            self.assertNotIn("等待翻译槽位", h.steps)

    def test_big_file_waits_for_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 2 * 1024 * 1024)  # > 1MB
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))  # 先占住唯一槽位
            h, p = FakeHistory(), FakePipeline()
            done = threading.Event()

            def run():
                access_ui._run_translation_background(h, task, self._params(), p)
                done.set()

            t = threading.Thread(target=run, daemon=True)
            t.start()
            # 有界轮询等待后台线程写入“等待翻译槽位”，避免对绝对时长的时序假设（防 flaky）
            deadline = time.monotonic() + 3.0
            while "等待翻译槽位" not in h.steps and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn("等待翻译槽位", h.steps)
            self.assertEqual(p.calls, 0)          # 仍卡在等待槽位
            self.assertFalse(done.is_set())
            concurrency.release_bigfile()          # 释放后应继续
            self.assertTrue(done.wait(timeout=3))
            self.assertTrue(h.completed)
            self.assertEqual(p.calls, 1)
            # 翻译完成后槽位须经 finally 归还（无泄漏）
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
            concurrency.release_bigfile()

    def test_big_file_cancel_while_waiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 2 * 1024 * 1024)
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
            h, p = FakeHistory(cancel=True), FakePipeline()
            access_ui._run_translation_background(h, task, self._params(), p)
            self.assertTrue(h.cancelled)
            self.assertEqual(p.calls, 0)
            concurrency.release_bigfile()

    def test_big_file_releases_slot_on_translate_error(self):
        """翻译抛异常时，已持有的大文件槽位须经 finally 归还，杜绝泄漏。"""
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 2 * 1024 * 1024)

            class BoomPipeline(FakePipeline):
                def translate_file(self, **kwargs):
                    self.calls += 1
                    raise RuntimeError("boom")

            h, p = FakeHistory(), BoomPipeline()
            access_ui._run_translation_background(h, task, self._params(), p)
            self.assertTrue(h.failed)
            self.assertEqual(p.calls, 1)
            # 槽位应已归还：可再次获取
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
            concurrency.release_bigfile()


if __name__ == "__main__":
    unittest.main(verbosity=2)
