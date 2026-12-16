# -*- coding: utf-8 -*-
"""UserGlossaryStore 单元测试（TDD）。

运行: python _test_user_glossary_store.py  或  python -m pytest _test_user_glossary_store.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.glossary.user_store import (  # noqa: E402
    UserGlossaryStore, InvalidTerm,
)


class FakeClock:
    def __init__(self, now=1_700_000_000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class UserGlossaryStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.store = UserGlossaryStore(self.root, clock=self.clock)

    def _submit(self, **kw):
        base = dict(source_lang="en", target_lang="zh", source_term="turn signal",
                    target_term="转向灯", note="", submitted_open_id="ou_a",
                    submitted_name="甲")
        base.update(kw)
        return self.store.submit(**base)

    def test_db_created_under_private_root(self):
        self.assertTrue((self.root / "db" / "user_glossary.db").exists())

    def test_submit_returns_id_and_pending(self):
        tid = self._submit()
        recs = self.store.list_pending()
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].id, tid)
        self.assertEqual(recs[0].status, "pending")
        self.assertEqual(recs[0].source_term, "turn signal")

    def test_submit_rejects_invalid_lang(self):
        with self.assertRaises(InvalidTerm):
            self._submit(source_lang="xx")
        with self.assertRaises(InvalidTerm):
            self._submit(source_lang="zh", target_lang="zh")

    def test_submit_rejects_empty_term(self):
        with self.assertRaises(InvalidTerm):
            self._submit(source_term="   ")
        with self.assertRaises(InvalidTerm):
            self._submit(target_term="")

    def test_exact_duplicate_pending_is_skipped(self):
        a = self._submit()
        b = self._submit()
        self.assertEqual(a, b)
        self.assertEqual(len(self.store.list_pending()), 1)

    def test_same_source_different_target_allowed(self):
        self._submit(target_term="转向灯")
        self._submit(target_term="方向指示灯")
        self.assertEqual(len(self.store.list_pending()), 2)

    def test_approve_moves_to_approved_and_bumps_revision(self):
        r0 = self.store.revision()
        tid = self._submit()
        self.assertEqual(self.store.revision(), r0)  # pending 不 bump
        ok = self.store.approve(tid, reviewer_open_id="ou_admin", reviewer_name="管")
        self.assertTrue(ok)
        self.assertEqual(self.store.revision(), r0 + 1)
        self.assertEqual(len(self.store.list_pending()), 0)
        approved = self.store.list_approved()
        self.assertEqual(len(approved), 1)
        self.assertEqual(approved[0].reviewed_name, "管")

    def test_reject_moves_to_rejected_no_bump(self):
        r0 = self.store.revision()
        tid = self._submit()
        self.store.reject(tid, reviewer_open_id="ou_admin", reviewer_name="管", reason="译法不妥")
        self.assertEqual(self.store.revision(), r0)
        rec = self.store.list_by_status("rejected")[0]
        self.assertEqual(rec.reject_reason, "译法不妥")

    def test_delete_approved_bumps_revision(self):
        tid = self._submit()
        self.store.approve(tid, reviewer_open_id="a", reviewer_name="A")
        r = self.store.revision()
        self.store.delete(tid)
        self.assertEqual(self.store.revision(), r + 1)
        self.assertEqual(self.store.list_approved(), [])

    def test_delete_pending_no_bump(self):
        tid = self._submit()
        r = self.store.revision()
        self.store.delete(tid)
        self.assertEqual(self.store.revision(), r)

    def test_active_entries_returns_approved_dicts(self):
        self._submit(source_term="headlamp", target_term="前照灯")
        self._submit(source_term="harness", target_term="线束")
        for rec in self.store.list_pending():
            self.store.approve(rec.id, reviewer_open_id="a", reviewer_name="A")
        entries = self.store.active_entries()
        self.assertEqual(len(entries), 2)
        self.assertTrue(all(e["source_lang"] == "en" and e["target_lang"] == "zh"
                            for e in entries))
        self.assertEqual({e["source_term"] for e in entries}, {"headlamp", "harness"})

    def test_list_by_submitter_isolation(self):
        self._submit(submitted_open_id="ou_a", source_term="aa")
        self._submit(submitted_open_id="ou_b", source_term="bb")
        self.assertEqual(len(self.store.list_by_submitter("ou_a")), 1)

    def test_submit_bulk_counts(self):
        rows = [
            {"source_lang": "en", "target_lang": "zh", "source_term": "brake",
             "target_term": "制动", "note": ""},
            {"source_lang": "en", "target_lang": "zh", "source_term": "brake",
             "target_term": "制动", "note": ""},  # 精确重复
            {"source_lang": "bad", "target_lang": "zh", "source_term": "x",
             "target_term": "y", "note": ""},  # 非法语言
        ]
        res = self.store.submit_bulk(rows, submitted_open_id="ou_a", submitted_name="甲")
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(len(res["errors"]), 1)

    def test_revision_persists_across_instances(self):
        tid = self._submit()
        self.store.approve(tid, reviewer_open_id="a", reviewer_name="A")
        r = self.store.revision()
        store2 = UserGlossaryStore(self.root, clock=self.clock)
        self.assertEqual(store2.revision(), r)
        self.assertEqual(len(store2.list_approved()), 1)

    def test_approve_nonexistent_returns_false(self):
        self.assertFalse(self.store.approve(9999, reviewer_open_id="a", reviewer_name="A"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
