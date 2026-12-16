# -*- coding: utf-8 -*-
"""GlossaryManager 用户术语合并与优先覆盖测试（TDD）。

运行: python _test_glossary_user_merge.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.glossary.loader import GlossaryManager, GlossaryEntry  # noqa: E402


def _manager_with_base(en_term, zh_term):
    """构造一个仅含一条基础词条的 GlossaryManager（测试夹具）。"""
    gm = GlossaryManager()
    gm.entries.append(GlossaryEntry(zh=zh_term, en=en_term, source="base"))
    gm._index["en"][en_term.lower()] = 0
    gm._index["zh"][zh_term.lower()] = 0
    gm._loaded = True
    return gm


class UserMergeTest(unittest.TestCase):
    def test_add_user_entries_indexes_and_counts(self):
        gm = GlossaryManager()
        gm._loaded = True
        n = gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh",
             "source_term": "headlamp", "target_term": "前照灯"},
        ])
        self.assertEqual(n, 1)
        self.assertEqual(gm.entries[-1].source, "user")
        self.assertEqual(gm.entries[-1].en, "headlamp")
        self.assertEqual(gm.entries[-1].zh, "前照灯")
        # 能被文本匹配命中
        matched = gm.find_relevant_entries("the headlamp is bright")
        self.assertTrue(any(e.source == "user" for e in matched))

    def test_add_user_entries_skips_malformed(self):
        gm = GlossaryManager()
        gm._loaded = True
        n = gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh", "source_term": "", "target_term": "x"},
            {"source_lang": "en", "target_lang": "zh", "source_term": "ok", "target_term": "好"},
        ])
        self.assertEqual(n, 1)

    def test_add_user_entries_ja_maps_to_kata(self):
        gm = GlossaryManager()
        gm._loaded = True
        gm.add_user_entries([
            {"source_lang": "zh", "target_lang": "ja", "source_term": "车灯", "target_term": "ランプ"},
        ])
        self.assertEqual(gm.entries[-1].ja_kata, "ランプ")

    def test_user_overrides_base_in_prompt(self):
        gm = _manager_with_base("turn signal", "转向信号灯")
        gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh",
             "source_term": "turn signal", "target_term": "转向灯"},
        ])
        prompt = gm.build_glossary_prompt("en", "zh", ["the turn signal"])
        self.assertIn("转向灯", prompt)
        self.assertNotIn("转向信号灯", prompt)

    def test_prompt_includes_user_term_when_no_conflict(self):
        gm = _manager_with_base("brake", "制动")
        gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh",
             "source_term": "harness", "target_term": "线束"},
        ])
        prompt = gm.build_glossary_prompt("en", "zh", ["brake and harness"])
        self.assertIn("制动", prompt)
        self.assertIn("线束", prompt)

    def test_verify_prefers_user_term(self):
        gm = _manager_with_base("turn signal", "转向信号灯")
        gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh",
             "source_term": "turn signal", "target_term": "转向灯"},
        ])
        total, used, mismatches = gm.verify_translations(
            ["the turn signal"], ["这个转向灯"], "en", "zh")
        self.assertEqual(total, 1)
        self.assertEqual(used, 1)
        self.assertEqual(mismatches, [])

    def test_user_entries_survive_truncation(self):
        gm = GlossaryManager()
        gm._loaded = True
        # 大量基础词条 + 一条用户词条；限制 max_entries 后用户词条应保留
        for i in range(100):
            en = f"baseterm{i:03d}"
            gm.entries.append(GlossaryEntry(en=en, zh=f"基础{i}", source="base"))
            gm._index["en"][en] = len(gm.entries) - 1
        gm.add_user_entries([
            {"source_lang": "en", "target_lang": "zh",
             "source_term": "zzuserterm", "target_term": "用户术语"},
        ])
        text = " ".join([f"baseterm{i:03d}" for i in range(100)] + ["zzuserterm"])
        matched = gm.find_relevant_entries(text, max_entries=10)
        self.assertTrue(any(e.source == "user" for e in matched))


if __name__ == "__main__":
    unittest.main(verbosity=2)
