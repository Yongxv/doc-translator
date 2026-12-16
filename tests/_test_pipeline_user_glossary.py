# -*- coding: utf-8 -*-
"""pipeline 词汇库注入用户纠错术语 + revision 缓存刷新测试（TDD）。

运行: python _test_pipeline_user_glossary.py
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import backend.pipeline as pipeline_mod  # noqa: E402
from backend.pipeline import TranslationPipeline, _GLOSSARY_CACHE  # noqa: E402
from backend.glossary.user_store import UserGlossaryStore  # noqa: E402


class PipelineUserGlossaryTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _GLOSSARY_CACHE.clear()
        self.store = UserGlossaryStore(self.root)
        # 指向不存在的词库文件：跳过 Excel，仅验证用户术语合并路径
        self.cfg = SimpleNamespace(translation=SimpleNamespace(
            glossary_file=str(self.root / "none.xlsx"), german_glossary_file=""))

    def _pipeline(self):
        return TranslationPipeline(self.cfg, user_glossary=self.store)

    def _add_approved(self, src, tgt):
        tid = self.store.submit(source_lang="en", target_lang="zh", source_term=src,
                                target_term=tgt, submitted_open_id="a", submitted_name="A")
        self.store.approve(tid, reviewer_open_id="r", reviewer_name="R")

    def test_approved_user_term_merged(self):
        self._add_approved("headlamp", "前照灯")
        g = self._pipeline().glossary
        self.assertTrue(any(e.source == "user" and e.en == "headlamp" for e in g.entries))

    def test_pending_not_merged(self):
        self.store.submit(source_lang="en", target_lang="zh", source_term="pendingonly",
                          target_term="待定", submitted_open_id="a", submitted_name="A")
        g = self._pipeline().glossary
        self.assertFalse(any(e.source == "user" for e in g.entries))

    def test_revision_change_triggers_reload(self):
        g1 = self._pipeline().glossary
        self.assertFalse(any(e.source == "user" for e in g1.entries))
        self._add_approved("brake", "制动")
        g2 = self._pipeline().glossary
        self.assertIsNot(g1, g2)
        self.assertTrue(any(e.source == "user" and e.en == "brake" for e in g2.entries))

    def test_same_revision_shares_cache(self):
        pa = self._pipeline()
        pb = self._pipeline()
        self.assertIs(pa.glossary, pb.glossary)

    def test_old_revision_evicted_from_cache(self):
        self._pipeline().glossary  # revision 0 cached
        self._add_approved("battery", "蓄电池")  # revision 1
        self._pipeline().glossary
        keys = [k for k in _GLOSSARY_CACHE
                if k[0] == str(self.root / "none.xlsx") and k[1] == ""]
        self.assertEqual(len(keys), 1)  # 旧 revision 已淘汰

    def test_backward_compatible_without_store(self):
        p = TranslationPipeline(self.cfg)  # 不传 user_glossary
        g = p.glossary
        self.assertIsNotNone(g)
        self.assertFalse(any(e.source == "user" for e in g.entries))


if __name__ == "__main__":
    unittest.main(verbosity=2)
