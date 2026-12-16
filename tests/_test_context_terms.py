import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

"""回归测试：文档级术语预分析（上下文感知翻译）。

覆盖：全文抽样预算、模型输出解析、异常降级、词汇库优先级、
prompt 注入、阈值跳过、多批次共享同一术语表。
"""
import re
import types
import unittest

from backend.translator.context import (
    ContextAnalyzer, ContextTerm, DocumentContext,
    build_context_prompt, merge_with_glossary,
)


class SamplingTests(unittest.TestCase):
    def test_short_document_skips_analysis(self):
        # 段数或字符不足时不抽样，返回空串表示跳过
        self.assertEqual(ContextAnalyzer._sample(["短文本"] * 20), "")

    def test_long_document_respects_budget_and_keeps_edges(self):
        head = "HEAD" + "甲" * 3000
        middle = [f"MID{i}" + "乙" * 200 for i in range(30)]
        tail = "TAIL" + "丙" * 3000
        sample = ContextAnalyzer._sample([head] + middle + [tail])
        self.assertLessEqual(len(sample), 8300)   # 8000 预算 + 换行余量
        self.assertTrue(sample.startswith("HEAD"))  # 开头保留
        self.assertTrue(sample.endswith("丙" * 100))  # 结尾保留


class ParseTermsTests(unittest.TestCase):
    def test_parses_standard_lines_with_notes(self):
        raw = "turn => 转向 # 车灯转向信号语境\nassembly => 总成\n"
        terms = ContextAnalyzer._parse_terms(raw)
        self.assertEqual(len(terms), 2)
        self.assertEqual(terms[0].term, "turn")
        self.assertEqual(terms[0].translation, "转向")
        self.assertEqual(terms[0].note, "车灯转向信号语境")
        self.assertEqual(terms[1].note, "")

    def test_skips_noise_lines(self):
        raw = "好的，以下是术语表：\n\n- light => 灯\nbad line\n=> \n"
        self.assertEqual([t.term for t in ContextAnalyzer._parse_terms(raw)], ["light"])

    def test_deduplicates_case_insensitively(self):
        raw = "Turn => 转向\nTURN => 转弯\n"
        terms = ContextAnalyzer._parse_terms(raw)
        self.assertEqual(len(terms), 1)
        self.assertEqual(terms[0].translation, "转向")

    def test_caps_at_40_terms(self):
        raw = "\n".join(f"term{i} => 译{i}" for i in range(60))
        self.assertEqual(len(ContextAnalyzer._parse_terms(raw)), 40)


class _FakeLLM:
    """按 system 内容区分「术语分析」与「翻译」两类请求。"""

    def __init__(self, context_reply="", translate_reply=None, fail_context=False):
        self.context_reply = context_reply
        self.translate_reply = translate_reply
        self.fail_context = fail_context
        self.calls = []
        self.config = types.SimpleNamespace(enable_thinking=False)

    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        system = messages[0]["content"]
        if "terminology list" in system:
            if self.fail_context:
                raise RuntimeError("model unavailable")
            return self.context_reply
        if self.translate_reply is not None:
            return self.translate_reply
        user = messages[1]["content"]
        count = len(re.findall(r"^\[\d+\]", user, flags=re.M))
        return "\n".join(f"[{i}] 译文{i}" for i in range(1, count + 1))


class AnalyzeTests(unittest.TestCase):
    @staticmethod
    def _texts(n=20, size=200):
        return [f"第{i}段" + "字" * size for i in range(n)]

    def test_returns_terms_from_model_reply(self):
        llm = _FakeLLM(context_reply="turn => 转向 # 转向灯语境")
        ctx = ContextAnalyzer(llm).analyze(self._texts(), "en", "zh")
        self.assertEqual(len(ctx.terms), 1)
        self.assertEqual(ctx.terms[0].translation, "转向")
        self.assertEqual(len(llm.calls), 1)

    def test_model_error_degrades_to_empty_context(self):
        ctx = ContextAnalyzer(_FakeLLM(fail_context=True)).analyze(
            self._texts(), "en", "zh")
        self.assertEqual(ctx.terms, ())

    def test_empty_reply_degrades_to_empty_context(self):
        ctx = ContextAnalyzer(_FakeLLM(context_reply="")).analyze(
            self._texts(), "en", "zh")
        self.assertEqual(ctx.terms, ())

    def test_short_document_never_calls_model(self):
        llm = _FakeLLM(context_reply="turn => 转向")
        ctx = ContextAnalyzer(llm).analyze(["短"] * 3, "en", "zh")
        self.assertEqual(ctx.terms, ())
        self.assertEqual(llm.calls, [])


class _FakeEntry:
    def __init__(self, pairs):
        self._pairs = pairs

    def translations(self):
        return dict(self._pairs)


class _FakeGlossary:
    """最小词汇库替身：仅实现合并与注入所需接口。"""

    def __init__(self, entries=None, loaded=True):
        self._entries = entries or []
        self.is_loaded = loaded

    def find_relevant_entries(self, text, max_entries=80):
        return list(self._entries)

    def build_glossary_prompt(self, source_lang, target_lang, texts):
        return ""

    def verify_translations(self, src, trans, s, t):
        return (0, 0, [])


class MergeAndPromptTests(unittest.TestCase):
    def test_glossary_terms_win_over_auto_terms(self):
        ctx = DocumentContext(terms=(
            ContextTerm("turn", "转向"),
            ContextTerm("beam", "光束"),
        ))
        glossary = _FakeGlossary([_FakeEntry({"en": "turn", "zh": "转弯"})])
        merged = merge_with_glossary(ctx, glossary, "en", "zh", ["text"])
        self.assertEqual([t.term for t in merged.terms], ["beam"])

    def test_not_loaded_glossary_keeps_auto_terms(self):
        ctx = DocumentContext(terms=(ContextTerm("turn", "转向"),))
        merged = merge_with_glossary(
            ctx, _FakeGlossary(loaded=False), "en", "zh", ["x"])
        self.assertEqual(len(merged.terms), 1)

    def test_build_context_prompt_contains_terms_and_notes(self):
        ctx = DocumentContext(terms=(ContextTerm("turn", "转向", "转向灯语境"),))
        prompt = build_context_prompt(ctx)
        self.assertIn("DOCUMENT-SPECIFIC TERMS", prompt)
        self.assertIn("turn = 转向", prompt)
        self.assertIn("转向灯语境", prompt)

    def test_build_context_prompt_empty_when_no_terms(self):
        self.assertEqual(build_context_prompt(DocumentContext()), "")


from backend.translator.base import (
    BaseDocumentTranslator, TranslationEngine, TranslationSegment,
)


class EnginePromptTests(unittest.TestCase):
    def test_context_terms_and_rule_injected_into_batch_prompt(self):
        llm = _FakeLLM()
        engine = TranslationEngine(llm=llm, glossary=_FakeGlossary())
        ctx = DocumentContext(terms=(ContextTerm("turn", "转向", "转向灯"),))
        engine._translate_batch_call(
            ["The turn signal is on."], "en", "zh", context=ctx)
        system = llm.calls[0][0]["content"]
        self.assertIn("DOCUMENT-SPECIFIC TERMS", system)
        self.assertIn("turn = 转向", system)
        self.assertIn("multiple meanings", system)

    def test_no_context_keeps_legacy_prompt(self):
        llm = _FakeLLM()
        engine = TranslationEngine(llm=llm, glossary=_FakeGlossary())
        engine._translate_batch_call(["Hello"], "en", "zh")
        system = llm.calls[0][0]["content"]
        self.assertNotIn("DOCUMENT-SPECIFIC TERMS", system)
        self.assertNotIn("multiple meanings", system)


class _StubTranslator(BaseDocumentTranslator):
    def translate(self, *args, **kwargs):
        raise NotImplementedError


class CollectIntegrationTests(unittest.TestCase):
    @staticmethod
    def _segments(n, size=200):
        return [TranslationSegment(f"段{i}" + "字" * size, lambda t: None)
                for i in range(n)]

    def test_context_analyzed_once_and_injected_into_all_batches(self):
        llm = _FakeLLM(context_reply="turn => 转向 # 转向灯")
        engine = TranslationEngine(
            llm=llm, glossary=_FakeGlossary(), batch_size=25, max_workers=1)
        stats = _StubTranslator(engine)._collect_and_translate(
            self._segments(30), "en", "zh")
        self.assertEqual(stats["context_terms"], 1)
        analyze_calls = [c for c in llm.calls
                         if "terminology list" in c[0]["content"]]
        self.assertEqual(len(analyze_calls), 1)
        translate_calls = [c for c in llm.calls
                           if "terminology list" not in c[0]["content"]]
        self.assertEqual(len(translate_calls), 2)   # 30 段 / 每批 25 段 = 2 批
        for call in translate_calls:
            self.assertIn("DOCUMENT-SPECIFIC TERMS", call[0]["content"])

    def test_short_document_skips_context_stage(self):
        llm = _FakeLLM(context_reply="turn => 转向")
        engine = TranslationEngine(
            llm=llm, glossary=_FakeGlossary(), batch_size=25, max_workers=1)
        stats = _StubTranslator(engine)._collect_and_translate(
            self._segments(3), "en", "zh")
        self.assertEqual(stats["context_terms"], 0)
        self.assertFalse(
            any("terminology list" in c[0]["content"] for c in llm.calls))


# === 后续任务的测试类追加在此行之前 ===

if __name__ == "__main__":
    unittest.main()
