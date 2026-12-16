# -*- coding: utf-8 -*-
"""并发控制模块单测：信号量容量、上限、阈值、初始化、并发不超限。

运行: python _test_concurrency.py
"""
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig, load_config


class ConcurrencyModuleTest(unittest.TestCase):
    def tearDown(self):
        # 每个用例结束后还原全局单例，避免状态泄漏到后续用例/测试文件
        concurrency._reset_for_test()

    def test_defaults_before_init(self):
        concurrency._reset_for_test()
        self.assertEqual(concurrency.max_concurrent_tasks(), 3)
        self.assertEqual(concurrency.bigfile_threshold_bytes(), 50 * 1024 * 1024)

    def test_init_from_config_sets_values(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(
            max_concurrent_tasks=2, llm_max_concurrency=5,
            big_file_threshold_mb=10, big_file_max_concurrent=1)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        self.assertEqual(concurrency.max_concurrent_tasks(), 2)
        self.assertEqual(concurrency.bigfile_threshold_bytes(), 10 * 1024 * 1024)

    def test_llm_slot_caps_concurrency(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(llm_max_concurrency=3)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        peak = {"now": 0, "max": 0}
        lock = threading.Lock()

        def worker():
            with concurrency.llm_slot():
                with lock:
                    peak["now"] += 1
                    peak["max"] = max(peak["max"], peak["now"])
                time.sleep(0.05)
                with lock:
                    peak["now"] -= 1

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(peak["max"], 3)
        self.assertGreaterEqual(peak["max"], 1)

    def test_bigfile_gate_serializes(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(big_file_max_concurrent=1)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
        self.assertFalse(concurrency.try_acquire_bigfile(timeout=0.1))
        concurrency.release_bigfile()
        self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
        concurrency.release_bigfile()

    def test_load_config_parses_concurrency(self):
        cfg = load_config()
        self.assertIsInstance(cfg.concurrency, ConcurrencyConfig)
        self.assertEqual(cfg.concurrency.max_concurrent_tasks, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
