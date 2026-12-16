# -*- coding: utf-8 -*-
"""词汇库匹配性能优化（TDD）：分词索引替代逐术语全文正则扫描。

运行: python _test_glossary_match_perf.py

生产证据：215 页 PDF（5367 段、batch=10 → 537 批）总耗时 21-27 分钟；
生产 LLM 实测吞吐 31 段/秒（8 并发 batch25），LLM 仅需 3-6 分钟。
本地实测 build_glossary_prompt 每批 2.04s（5806 词条 ×3 语言索引 = 15322 次
现场 re.compile + 全文 search，超出 re 内部 512 缓存），537 批 ≈ 18 分钟，
且 GIL 下 8 线程无法并行——即主要瓶颈。

优化：load 后一次性建匹配索引（单词 token dict + 多词 n-gram dict +
CJK 首字符桶子串匹配），每批匹配从 O(词条×文本) 降为 O(文本+词条)。
等价性守卫：测试内嵌旧算法副本，对多语言样本文本断言新旧结果一致。
"""
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.glossary.loader import (  # noqa: E402
    GlossaryManager, _STOPWORDS, _GERMAN_STOPWORDS,
)

GLOSSARY_FILE = Path(__file__).parent.parent / "data" / "glossary.xlsx"


def legacy_find_relevant_entries(g: GlossaryManager, text: str, max_entries: int = 80):
    """旧算法副本（优化前 find_relevant_entries 的逐字拷贝），作等价性基准。"""
    if not g._loaded:
        return []
    text_lower = text.lower()
    relevant_indices = set()
    for lang, index in g._index.items():
        for term_lower, idx in index.items():
            is_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in term_lower)
            min_len = 2 if is_cjk else 3
            if len(term_lower) < min_len:
                continue
            if is_cjk:
                if term_lower in text_lower:
                    relevant_indices.add(idx)
            else:
                if ' ' not in term_lower:
                    stopwords = _GERMAN_STOPWORDS if lang == 'de' else _STOPWORDS
                    if term_lower in stopwords:
                        continue
                pattern = re.compile(r'\b' + re.escape(term_lower) + r'\b', re.IGNORECASE)
                if pattern.search(text):
                    relevant_indices.add(idx)
    entries = [g.entries[idx] for idx in relevant_indices]
    entries.sort(key=lambda e: (
        0 if e.source == 'user' else 1,
        0 if (' ' in (e.en or '') or ' ' in (e.zh or '')) else 1,
        -len(e.en or e.zh or ''),
    ))
    if len(entries) > max_entries:
        entries = entries[:max_entries]
    return entries


SAMPLES = [
    # 英文：含常见行业词与复合词场景
    ("The headlamp assembly shall be designed such that the light source is "
     "replaceable without special tools. The beam axis of the driving beam "
     "headlamp shall not be adjustable. Turn signal and daytime running lamp "
     "functions are controlled by the ECU via CAN."),
    # 中文原文（zh→en 方向）
    "前照灯总成应设计为光源可无需专用工具更换。光束轴线和转向灯功能由控制单元监控。",
    # 中英混合
    "The 前照灯 housing 的反射镜镀膜 shall withstand stone impact 试验 without 脱落.",
    # 纯数字/符号（无术语）
    "12345 --- === STD-CODE STD-CODE",
    # 含连字符/点号术语形态
    "The Bi-LED module and STD-CODE connector shall be UV-stabilized.",
    # 空与极短文本
    "",
    "LED",
]


class MatchEquivalenceTest(unittest.TestCase):
    """新分词索引实现必须与旧逐术语正则实现给出相同的相关词条。"""

    @classmethod
    def setUpClass(cls):
        cls.g = GlossaryManager()
        cls.g.load_excel(str(GLOSSARY_FILE))

    def test_same_entries_as_legacy_for_all_samples(self):
        for text in SAMPLES:
            with self.subTest(text=text[:40]):
                expected = legacy_find_relevant_entries(self.g, text)
                actual = self.g.find_relevant_entries(text)
                self.assertEqual(
                    [(e.zh, e.en, e.ja_kata) for e in expected],
                    [(e.zh, e.en, e.ja_kata) for e in actual],
                )

    def test_max_entries_truncation_same(self):
        text = SAMPLES[0]
        expected = legacy_find_relevant_entries(self.g, text, max_entries=3)
        actual = self.g.find_relevant_entries(text, max_entries=3)
        self.assertEqual(len(expected), len(actual))
        self.assertEqual(
            [(e.zh, e.en) for e in expected], [(e.zh, e.en) for e in actual])

    def test_rebuild_after_user_entries_added(self):
        """用户纠错词条热更新后匹配索引须自动重建（含用户词条命中）。"""
        g = GlossaryManager()
        g.load_excel(str(GLOSSARY_FILE))
        from backend.glossary.loader import GlossaryEntry
        g.entries.append(GlossaryEntry(zh="探针术语", en="probe term",
                                       source="user", category="user"))
        idx = len(g.entries) - 1
        g._index["en"]["probe term"] = idx
        g._index["zh"]["探针术语"] = idx
        out = g.find_relevant_entries("The probe term shall be used.")
        self.assertTrue(any(e.en == "probe term" for e in out))


class MatchPerfTest(unittest.TestCase):
    def test_batch_prompt_build_under_150ms(self):
        """一批 25 段的 prompt 构建须 <0.15s（优化前实测 2.04s）。"""
        g = GlossaryManager()
        g.load_excel(str(GLOSSARY_FILE))
        texts = [SAMPLES[0]] * 25
        g.build_glossary_prompt("en", "zh", texts)  # 预热（首次含索引构建）
        t0 = time.time()
        for _ in range(3):
            g.build_glossary_prompt("en", "zh", texts)
        per_call = (time.time() - t0) / 3
        self.assertLess(per_call, 0.15, f"build_glossary_prompt 每批 {per_call:.3f}s，仍过慢")


if __name__ == "__main__":
    unittest.main(verbosity=2)
