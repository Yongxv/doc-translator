# -*- coding: utf-8 -*-
"""FeedbackStore 单元测试（TDD）。

运行: python _test_feedback_store.py
覆盖：落库路径、提交校验（空/超长/控制字符/多行允许）、按提交人隔离、
list_all 排序与分页、count、set_status 三态与处理人留痕、跨实例持久化、
与既有存储（state.db / user_glossary.db）同目录共存。
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.feedback_store import (  # noqa: E402
    FeedbackStore, FeedbackRecord, InvalidFeedback,
)


class FakeClock:
    def __init__(self, now=1_700_000_000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class FeedbackStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.store = FeedbackStore(self.root, clock=self.clock)

    def _submit(self, **kw):
        base = dict(content="翻译结果里表格错位了",
                    submitted_open_id="ou_a", submitted_name="甲")
        base.update(kw)
        return self.store.submit(**base)

    # ------------------------------------------------------------------ 落库

    def test_db_created_under_private_root(self):
        self.assertTrue((self.root / "db" / "feedback.db").exists())

    def test_feedback_record_fields(self):
        fid = self._submit()
        recs = self.store.list_all()
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertIsInstance(rec, FeedbackRecord)
        self.assertEqual(rec.id, fid)
        self.assertEqual(rec.status, "pending")
        self.assertEqual(rec.content, "翻译结果里表格错位了")
        self.assertEqual(rec.submitted_open_id, "ou_a")
        self.assertEqual(rec.submitted_name, "甲")
        self.assertEqual(rec.created_at, self.clock.now)
        self.assertIsNone(rec.handled_open_id)
        self.assertIsNone(rec.handled_name)
        self.assertIsNone(rec.handled_at)

    # ------------------------------------------------------------------ 提交校验

    def test_submit_rejects_empty_content(self):
        with self.assertRaises(InvalidFeedback):
            self._submit(content="")
        with self.assertRaises(InvalidFeedback):
            self._submit(content="   \n\t  ")

    def test_submit_rejects_non_string_content(self):
        with self.assertRaises(InvalidFeedback):
            self._submit(content=None)
        with self.assertRaises(InvalidFeedback):
            self._submit(content=123)

    def test_submit_rejects_overlong_content(self):
        with self.assertRaises(InvalidFeedback):
            self._submit(content="字" * 2001)
        # 边界：恰好 2000 字允许
        self.assertGreater(self._submit(content="字" * 2000), 0)

    def test_submit_allows_multiline_and_tabs(self):
        fid = self._submit(content="第一行\n第二行\t缩进\r\n第三行")
        rec = self.store.list_all()[0]
        self.assertEqual(rec.id, fid)
        self.assertIn("\n", rec.content)
        self.assertIn("\t", rec.content)

    def test_submit_rejects_control_chars(self):
        for bad in ("a\x00b", "a\x07b", "a\x7fb"):
            with self.assertRaises(InvalidFeedback, msg=repr(bad)):
                self._submit(content=bad)

    def test_submit_rejects_missing_submitter(self):
        with self.assertRaises(InvalidFeedback):
            self._submit(submitted_open_id="  ")
        with self.assertRaises(InvalidFeedback):
            self._submit(submitted_name="")

    def test_submit_strips_whitespace(self):
        self._submit(content="  前后留白  ")
        self.assertEqual(self.store.list_all()[0].content, "前后留白")

    # ------------------------------------------------------------------ 查询

    def test_list_by_submitter_isolation(self):
        self._submit(submitted_open_id="ou_a")
        self._submit(submitted_open_id="ou_b", submitted_name="乙")
        self.assertEqual(len(self.store.list_by_submitter("ou_a")), 1)
        self.assertEqual(len(self.store.list_by_submitter("ou_b")), 1)
        self.assertEqual(len(self.store.list_all()), 2)

    def test_list_all_ordering_newest_first(self):
        first = self._submit(content="最早")
        self.clock.advance(10)
        second = self._submit(content="居中")
        self.clock.advance(10)
        third = self._submit(content="最新")
        ids = [r.id for r in self.store.list_all()]
        self.assertEqual(ids, [third, second, first])

    def test_list_all_pagination(self):
        for i in range(5):
            self._submit(content=f"第{i}条")
        page1 = self.store.list_all(limit=2, offset=0)
        page2 = self.store.list_all(limit=2, offset=2)
        page3 = self.store.list_all(limit=2, offset=4)
        self.assertEqual(len(page1), 2)
        self.assertEqual(len(page2), 2)
        self.assertEqual(len(page3), 1)
        self.assertEqual(
            {r.id for r in page1} | {r.id for r in page2} | {r.id for r in page3},
            {r.id for r in self.store.list_all(limit=50)},
        )

    def test_count_all_and_by_status(self):
        a = self._submit()
        b = self._submit(content="又一条")
        self.assertEqual(self.store.count(), 2)
        self.assertEqual(self.store.count("pending"), 2)
        self.assertEqual(self.store.count("resolved"), 0)
        self.store.set_status(a, "resolved", handler_open_id="ou_adm",
                              handler_name="管")
        self.store.set_status(b, "ignored", handler_open_id="ou_adm",
                              handler_name="管")
        self.assertEqual(self.store.count("pending"), 0)
        self.assertEqual(self.store.count("resolved"), 1)
        self.assertEqual(self.store.count("ignored"), 1)

    # ------------------------------------------------------------------ 处理

    def test_set_status_resolved_records_handler(self):
        fid = self._submit()
        self.clock.advance(5)
        ok = self.store.set_status(fid, "resolved", handler_open_id="ou_adm",
                                   handler_name="管理员")
        self.assertTrue(ok)
        rec = self.store.list_all()[0]
        self.assertEqual(rec.status, "resolved")
        self.assertEqual(rec.handled_open_id, "ou_adm")
        self.assertEqual(rec.handled_name, "管理员")
        self.assertEqual(rec.handled_at, self.clock.now)

    def test_set_status_ignored(self):
        fid = self._submit()
        self.assertTrue(self.store.set_status(
            fid, "ignored", handler_open_id="ou_adm", handler_name="管"))
        self.assertEqual(self.store.list_all()[0].status, "ignored")

    def test_set_status_invalid_raises(self):
        fid = self._submit()
        with self.assertRaises(InvalidFeedback):
            self.store.set_status(fid, "deleted", handler_open_id="a",
                                  handler_name="A")

    def test_set_status_nonexistent_returns_false(self):
        self.assertFalse(self.store.set_status(
            9999, "resolved", handler_open_id="a", handler_name="A"))

    # ------------------------------------------------------------------ 持久化与共存

    def test_records_persist_across_instances(self):
        self._submit()
        self.clock.advance(1)
        store2 = FeedbackStore(self.root, clock=self.clock)
        recs = store2.list_all()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].content, "翻译结果里表格错位了")

    def test_coexists_with_sibling_databases(self):
        """同一 private_root 下与 StateStore / UserGlossaryStore 各自落库互不干扰。"""
        from backend.glossary.user_store import UserGlossaryStore
        self._submit()
        glossary = UserGlossaryStore(self.root, clock=self.clock)
        glossary.submit(source_lang="en", target_lang="zh", source_term="lamp",
                        target_term="灯", submitted_open_id="ou_a",
                        submitted_name="甲")
        self.assertTrue((self.root / "db" / "feedback.db").exists())
        self.assertTrue((self.root / "db" / "user_glossary.db").exists())
        self.assertFalse((self.root / "db" / "state.db").exists())
        self.assertEqual(len(self.store.list_all()), 1)
        self.assertEqual(len(glossary.list_pending()), 1)

    def test_status_check_constraint_rejects_bad_direct_insert(self):
        """库层 CHECK 约束兜底：绕过 API 直写非法状态必须失败。"""
        db = sqlite3.connect(self.root / "db" / "feedback.db")
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO feedback(content, status, submitted_open_id, "
                    "submitted_name, created_at) VALUES('x', 'deleted', 'a', 'A', 0)")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
