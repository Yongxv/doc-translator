# -*- coding: utf-8 -*-
"""任务终止（协作式取消）数据层测试（TDD）。

运行: python _test_task_cancel.py
覆盖:
  - state_store: tasks 新增 cancel_requested 列 + user_version 升到 5 + 旧库幂等迁移
  - history: request_cancel（属主/状态校验）、is_cancel_requested、fail_cancelled
"""
import dataclasses
import importlib
import sqlite3
import tempfile
import unittest
from pathlib import Path


def module(name):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            raise AssertionError("基础模块尚未实现：" + name) from None
        raise


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class CancelCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.config_mod = module("backend.access_config")
        self.config = self.config_mod.AccessConfig(
            app_id="test-app", app_secret="only-a-test-secret",
            allowed_tenants=frozenset({"tenant-a", "tenant-b"}),
            ui_origin="http://127.0.0.1:18502", access_origin="http://127.0.0.1:18503",
            private_root=self.root / "private", allow_insecure_http=True,
        )
        self.state_mod = module("backend.state_store")
        self.store = self.state_mod.StateStore(self.config, clock=self.clock)
        self.history_mod = module("backend.history")
        self.history = self.history_mod.HistoryService(self.store, self.clock)
        self.a = self.login("alice")
        self.b = self.login("bob")

    def login(self, user, tenant="tenant-a"):
        return self.store.create_session(tenant, user, "显示名" + user)

    def begin(self, token=None, name="doc.pdf"):
        return self.history.begin(token or self.a, name, "en", "zh", "mono", "direct")

    def finish(self, task):
        task.staging_path.write_bytes(b"result-bytes")
        return self.history.complete(task)

    def query(self, sql, args=()):
        with self.store.transaction() as connection:
            return connection.execute(sql, args).fetchall()


class CancelColumnTest(CancelCase):
    def test_new_db_has_cancel_requested_column(self):
        cols = {row[1] for row in self.query("PRAGMA table_info(tasks)")}
        self.assertIn("cancel_requested", cols)

    def test_user_version_is_5(self):
        with self.store.transaction() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_begin_defaults_cancel_requested_zero(self):
        task = self.begin()
        row = self.query("SELECT cancel_requested FROM tasks WHERE task_id=?",
                         (task.task_id,))
        self.assertEqual(row[0][0], 0)

    def test_migration_adds_cancel_to_legacy_v2_db(self):
        # 构造 v2 旧库（有进度列，无 cancel_requested），重开触发迁移补列并升 v3。
        db_path = self.config.private_root / "db" / "state.db"
        conn = sqlite3.connect(db_path)
        conn.execute("DROP TABLE tasks")
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, "
            "owner_id INTEGER NOT NULL, original_name TEXT NOT NULL, "
            "source_lang TEXT NOT NULL, target_lang TEXT NOT NULL, "
            "layout TEXT NOT NULL, strategy TEXT NOT NULL, "
            "status TEXT NOT NULL CHECK (status IN ('running','success','failed')), "
            "created_at REAL NOT NULL, finished_at REAL, expires_at REAL, "
            "error_code TEXT, error_summary TEXT, result_relpath TEXT, "
            "result_size_bytes INTEGER NOT NULL DEFAULT 0, output_ext TEXT, "
            "progress_step TEXT, progress_current INTEGER NOT NULL DEFAULT 0, "
            "progress_total INTEGER NOT NULL DEFAULT 0, result_stats TEXT)")
        conn.execute("PRAGMA user_version=2")
        conn.commit()
        conn.close()
        store2 = self.state_mod.StateStore(self.config, clock=self.clock)
        cols = {row[1] for row in store2._select("PRAGMA table_info(tasks)")}
        self.assertIn("cancel_requested", cols)
        self.assertEqual(store2._select("PRAGMA user_version")[0][0], 5)


class RequestCancelTest(CancelCase):
    def test_request_cancel_flags_own_running_task(self):
        task = self.begin()
        self.assertTrue(self.history.request_cancel(self.a, task.task_id))
        self.assertTrue(self.history.is_cancel_requested(task))

    def test_is_cancel_requested_false_by_default(self):
        task = self.begin()
        self.assertFalse(self.history.is_cancel_requested(task))

    def test_request_cancel_wrong_owner_returns_false(self):
        task = self.begin()
        self.assertFalse(self.history.request_cancel(self.b, task.task_id))
        self.assertFalse(self.history.is_cancel_requested(task))

    def test_request_cancel_unknown_task_returns_false(self):
        self.assertFalse(self.history.request_cancel(self.a, "no-such-task"))

    def test_request_cancel_finished_task_returns_false(self):
        task = self.begin()
        self.finish(task)
        self.assertFalse(self.history.request_cancel(self.a, task.task_id))

    def test_request_cancel_invalid_session_raises(self):
        task = self.begin()
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.request_cancel("bogus-token", task.task_id)


class FailCancelledTest(CancelCase):
    def test_fail_cancelled_sets_failed_with_cancelled_code(self):
        task = self.begin()
        record = self.history.fail_cancelled(task)
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "cancelled")

    def test_fail_cancelled_has_chinese_summary(self):
        task = self.begin()
        record = self.history.fail_cancelled(task)
        self.assertTrue(record.error_summary)
        self.assertNotIn("Traceback", record.error_summary)

    def test_fail_cancelled_task_leaves_running(self):
        task = self.begin()
        self.history.fail_cancelled(task)
        self.assertEqual(self.history.list_running(self.a), [])

    def test_fail_cancelled_on_finished_raises(self):
        task = self.begin()
        self.finish(task)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.fail_cancelled(task)


class ProgressThrottleCancelTest(unittest.TestCase):
    """_ProgressThrottle.emit：每次回调检查取消标记，命中即抛 TranslationCancelled。"""

    def setUp(self):
        self.ui = module("frontend.access_ui")

    def test_translation_cancelled_has_cancelled_error_code(self):
        self.assertTrue(issubclass(self.ui.TranslationCancelled, Exception))
        self.assertEqual(self.ui.TranslationCancelled.error_code, "cancelled")

    def test_emit_raises_when_cancel_requested(self):
        writes = []

        class FakeHistory:
            def is_cancel_requested(self, task):
                return True

            def update_progress(self, task, step, current, total):
                writes.append((current, total))

        throttle = self.ui._ProgressThrottle(
            FakeHistory(), object(), min_interval=0.0, min_delta=0.0)
        with self.assertRaises(self.ui.TranslationCancelled):
            throttle.emit("翻译中", 1, 10)
        self.assertEqual(writes, [])  # 取消优先于写进度

    def test_emit_writes_when_no_cancel(self):
        writes = []

        class FakeHistory:
            def is_cancel_requested(self, task):
                return False

            def update_progress(self, task, step, current, total):
                writes.append((current, total))

        throttle = self.ui._ProgressThrottle(
            FakeHistory(), object(), min_interval=0.0, min_delta=0.0)
        throttle.emit("翻译中", 5, 10)
        self.assertEqual(writes, [(5, 10)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
