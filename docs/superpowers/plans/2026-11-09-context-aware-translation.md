# 上下文感知翻译（文档级术语预分析）实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 翻译前基于全文抽样生成「文档术语表」，注入每个翻译批次，解决多义词义项选错与跨批次译法不一致。

**Architecture:** 新增独立模块 `backend/translator/context.py`（抽样、模型调用、解析、与词汇库合并、prompt 构造），在 `BaseDocumentTranslator._collect_and_translate` 分批前调用一次，结果作为可选参数透传到 `TranslationEngine` 的批次 prompt。预分析整体 never-fail，失败即降级为现状行为。

**Tech Stack:** Python 3.13、标准库 logging/dataclasses/re、项目内 `LLMClient`、`GlossaryManager`、`concurrency.llm_slot()`、unittest（项目无 pytest）。

---

## 执行约定（本仓库特有）

- **本项目不是 git 仓库**：不执行 `git add/commit`。每个任务以「相关测试通过」作为完成门禁。
- **测试放在仓库根目录**，命名 `_test_*.py`，用 unittest 编写，在项目根目录运行：
  - bash: `.venv/Scripts/python.exe -m unittest _test_context_terms -v`
  - PowerShell: `.\.venv\Scripts\python.exe -m unittest _test_context_terms -v`
- **不要删除既有 `_test_*.py`**，它们是正式回归套件。
- 所有新增代码使用中文注释，风格与 `backend/translator/base.py` 保持一致。

## 文件结构

| 文件 | 动作 | 职责 |
|---|---|---|
| `backend/translator/context.py` | 新建 | 文档术语预分析：抽样、调用模型、解析、与词汇库合并、构造 prompt 段 |
| `backend/translator/base.py` | 修改 | 引擎支持 context 注入；`_collect_and_translate` 接入预分析 |
| `_test_context_terms.py` | 新建 | 上述功能的单元与集成测试 |

---

### Task 0: 基线确认

**Files:** 无改动

- [ ] **Step 1: 跑既有相关测试，确认起点全绿**

```bash
cd /c/Users/当前用户/Desktop/doc-translator
.venv/Scripts/python.exe -m unittest _test_ocr _test_history_store _test_access_control _test_bilingual_docx _test_tight_block_write 2>&1 | tail -5
```

Expected: `OK`（若有个别失败，先记录基线，不视为本次改动引入）。

---

### Task 1: 数据模型与全文抽样

**Files:**
- Create: `backend/translator/context.py`
- Test: `_test_context_terms.py`（新建测试骨架）

- [ ] **Step 1: 写失败测试**

新建 `_test_context_terms.py`：

```python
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


# === 后续任务的测试类追加在此行之前 ===

if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 运行测试确认失败**

```bash
cd /c/Users/当前用户/Desktop/doc-translator
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: FAIL，`ModuleNotFoundError: No module named 'backend.translator.context'`。

- [ ] **Step 3: 创建模块骨架与抽样实现**

新建 `backend/translator/context.py`：

```python
"""
上下文感知翻译 — 文档级术语预分析。

翻译前抽样通读文档，由模型给出本文档语境下的术语/多义词译法，
注入每个翻译批次，提升跨批一致性与义项准确性。
本模块所有分析失败都必须降级为空结果，绝不阻断主翻译流程。
"""
import logging
from dataclasses import dataclass
from typing import List, Tuple

from backend.glossary.loader import LANG_LABELS

logger = logging.getLogger(__name__)

# 触发阈值：低于任一阈值视为短文档，不做全局分析（无多义风险，省开销）
_MIN_SEGMENTS = 15
_MIN_CHARS = 3000
# 抽样预算（字符）：首 2000 + 中段 4000 + 尾 2000
_SAMPLE_BUDGET = 8000
_HEAD_BUDGET = 2000
_MIDDLE_BUDGET = 4000
_TAIL_BUDGET = 2000
# 术语表上限，控制注入 prompt 的长度
_MAX_TERMS = 40


@dataclass(frozen=True)
class ContextTerm:
    """一条文档语境术语。"""
    term: str
    translation: str
    note: str = ""


@dataclass(frozen=True)
class DocumentContext:
    """文档级上下文分析结果；terms 为空表示未分析或降级。"""
    terms: Tuple[ContextTerm, ...] = ()
    summary: str = ""


class ContextAnalyzer:
    """文档术语预分析器：抽样 → 模型分析 → 解析。"""

    def __init__(self, llm, timeout: int = 60):
        self.llm = llm
        self.timeout = timeout

    @staticmethod
    def _sample(texts) -> str:
        """按段落边界抽样全文；返回空串表示不满足触发条件。"""
        clean = [t.strip() for t in texts if t and t.strip()]
        total = sum(len(t) for t in clean)
        if len(clean) < _MIN_SEGMENTS or total < _MIN_CHARS:
            return ""
        if total <= _SAMPLE_BUDGET:
            return "\n".join(clean)
        head = ContextAnalyzer._take(clean, _HEAD_BUDGET, from_start=True)
        tail = ContextAnalyzer._take(clean, _TAIL_BUDGET, from_start=False)
        if len(head) + len(tail) < len(clean):
            middle_pool = clean[len(head):len(clean) - len(tail)]
        else:
            middle_pool = []
        middle = ContextAnalyzer._middle(middle_pool, _MIDDLE_BUDGET)
        return "\n".join(head + middle + tail)

    @staticmethod
    def _take(segments, budget, from_start):
        """从一端按段落累积取到预算为止；超长单段在边界处截断。"""
        out, used = [], 0
        seq = segments if from_start else list(reversed(segments))
        for s in seq:
            room = budget - used
            if room <= 0:
                break
            piece = s[:room] if from_start else s[-room:]
            out.append(piece)
            used += len(piece)
            if used >= budget:
                break
        return out if from_start else list(reversed(out))

    @staticmethod
    def _middle(segments, budget):
        """中段等距抽样，最多 20 段，超出预算的段落跳过。"""
        if not segments:
            return []
        step = max(1, len(segments) // 20)
        picked, used = [], 0
        for i in range(0, len(segments), step):
            s = segments[i]
            if used + len(s) > budget:
                continue
            picked.append(s)
            used += len(s)
            if used >= budget:
                break
        return picked
```

- [ ] **Step 4: 运行测试确认通过**

```bash
cd /c/Users/当前用户/Desktop/doc-translator
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 2 tests ... OK`。

---

### Task 2: 模型输出解析

**Files:**
- Modify: `backend/translator/context.py`（在 `_middle` 之后追加）
- Test: `_test_context_terms.py`

- [ ] **Step 1: 追加失败测试**

在 `_test_context_terms.py` 的追加点之前插入：

```python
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
```

- [ ] **Step 2: 运行确认失败**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms.ParseTermsTests -v
```

Expected: FAIL，`AttributeError: type object 'ContextAnalyzer' has no attribute '_parse_terms'`。

- [ ] **Step 3: 实现解析**

在 `backend/translator/context.py` 的 `_middle` 方法之后、类外之前，追加为 `ContextAnalyzer` 的静态方法（缩进与其他方法一致）：

```python
    @staticmethod
    def _parse_terms(raw: str) -> List[ContextTerm]:
        """解析 "源词 => 译法 # 说明" 逐行输出，容忍噪声行。"""
        terms: List[ContextTerm] = []
        seen = set()
        for line in (raw or "").splitlines():
            line = line.strip().lstrip("-*•").strip()
            if not line or "=>" not in line:
                continue
            term, rest = line.split("=>", 1)
            term = term.strip().strip("\"'")
            translation, note = rest, ""
            if "#" in rest:
                translation, note = rest.split("#", 1)
            translation = translation.strip().strip("\"'")
            note = " ".join(note.split())[:60]
            if not term or not translation:
                continue
            if len(term) > 60 or len(translation) > 120:
                continue
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            terms.append(ContextTerm(term=term, translation=translation, note=note))
            if len(terms) >= _MAX_TERMS:
                break
        return terms
```

- [ ] **Step 4: 运行确认通过**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 6 tests ... OK`。

---

### Task 3: 模型调用、prompt 与降级

**Files:**
- Modify: `backend/translator/context.py`
- Test: `_test_context_terms.py`

- [ ] **Step 1: 追加失败测试**

在追加点之前插入（`_FakeLLM` 供本任务及后续任务共用）：

```python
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
```

- [ ] **Step 2: 运行确认失败**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms.AnalyzeTests -v
```

Expected: FAIL，`AttributeError: 'ContextAnalyzer' object has no attribute 'analyze'`。

- [ ] **Step 3: 实现 analyze 与 prompt**

在 `ContextAnalyzer.__init__` 之后、`_sample` 之前插入 `analyze` 与 `_build_messages`：

```python
    def analyze(self, texts, source_lang: str, target_lang: str) -> DocumentContext:
        """分析文档语境并产出术语表；任何失败返回空 DocumentContext。"""
        try:
            corpus = self._sample(texts)
            if not corpus:
                return DocumentContext()
            messages = self._build_messages(corpus, source_lang, target_lang)
            with concurrency.llm_slot():
                raw = self.llm.chat(
                    messages,
                    temperature=0.1,
                    max_tokens=1500,
                    timeout=self.timeout,
                )
            terms = self._parse_terms(raw or "")
            if not terms:
                logger.warning("文档上下文分析未产出术语表，降级为无上下文翻译")
                return DocumentContext()
            logger.info(f"文档上下文分析完成: 抽取术语 {len(terms)} 条")
            return DocumentContext(terms=tuple(terms))
        except Exception as e:
            logger.warning(f"文档上下文分析失败，降级为无上下文翻译: {e}")
            return DocumentContext()

    @staticmethod
    def _build_messages(corpus: str, source_lang: str, target_lang: str):
        """构造术语分析请求：只挑多义词/专业术语，不收录通用词。"""
        src = LANG_LABELS.get(source_lang, source_lang)
        tgt = LANG_LABELS.get(target_lang, target_lang)
        system = (
            f"You are a professional {src} -> {tgt} translator preparing a "
            "document-specific terminology list.\n"
            "Read the excerpt below and identify ONLY terms that are ambiguous "
            "(several possible meanings) or industry-specific, whose correct "
            "rendering depends on THIS document's context.\n"
            f"For each term give the {tgt} translation that fits this document "
            "and a very short context note.\n"
            "Rules:\n"
            "- Skip common words with a single obvious meaning.\n"
            "- Prefer terms that actually appear in the excerpt.\n"
            "- Output at most 40 lines, no numbering, no explanations.\n"
            "- Format exactly: source term => translation # short note\n"
        )
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "Document excerpt:\n" + corpus},
        ]
```

然后在文件顶部导入区补一行：

```python
from backend import concurrency
```

- [ ] **Step 4: 运行确认通过**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 10 tests ... OK`。

---

### Task 4: 与词汇库合并、prompt 段构造

**Files:**
- Modify: `backend/translator/context.py`（文件末尾追加两个模块级函数）
- Test: `_test_context_terms.py`

- [ ] **Step 1: 追加失败测试**

在追加点之前插入：

```python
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
```

- [ ] **Step 2: 运行确认失败**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms.MergeAndPromptTests -v
```

Expected: FAIL，`ImportError: cannot import name 'build_context_prompt'`。

- [ ] **Step 3: 实现合并与 prompt 构造**

在 `backend/translator/context.py` 文件末尾（类定义之后）追加：

```python
def merge_with_glossary(context: DocumentContext, glossary,
                        source_lang: str, target_lang: str,
                        texts) -> DocumentContext:
    """人工词汇库优先：剔除与词汇库同源词的自动条目。"""
    if context is None or not context.terms or glossary is None:
        return context or DocumentContext()
    try:
        if not glossary.is_loaded:
            return context
        relevant = glossary.find_relevant_entries(" ".join(texts))
        if not relevant:
            return context
        locked = set()
        for entry in relevant:
            src_term = entry.translations().get(source_lang, "")
            if src_term:
                locked.add(src_term.lower())
        kept = tuple(t for t in context.terms if t.term.lower() not in locked)
        return DocumentContext(terms=kept, summary=context.summary)
    except Exception as e:
        logger.warning(f"文档术语与词汇库合并失败，改用自动术语表: {e}")
        return context


def build_context_prompt(context: DocumentContext) -> str:
    """构造注入 system prompt 的文档术语段；无术语返回空串。"""
    if context is None or not context.terms:
        return ""
    lines = ["=== DOCUMENT-SPECIFIC TERMS (with document context) ==="]
    for term in context.terms:
        line = f"  {term.term} = {term.translation}"
        if term.note:
            line += f"  ({term.note})"
        lines.append(line)
    return "\n".join(lines) + "\n"
```

- [ ] **Step 4: 运行确认通过**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 14 tests ... OK`。

---

### Task 5: 翻译引擎注入（规则 + system prompt）

**Files:**
- Modify: `backend/translator/base.py:164-277`（规则、`_translate_batch_with_retry`、`_translate_batch_call`）
- Modify: `backend/translator/base.py:89-120`（`translate_batch` 透传）
- Test: `_test_context_terms.py`

- [ ] **Step 1: 追加失败测试**

在追加点之前插入：

```python
from backend.translator.base import TranslationEngine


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
```

- [ ] **Step 2: 运行确认失败**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms.EnginePromptTests -v
```

Expected: FAIL，`TypeError: _translate_batch_call() got an unexpected keyword argument 'context'`。

- [ ] **Step 3: 修改引擎**

3a. 在 `backend/translator/base.py` 的导入区（`from backend import concurrency` 之后）追加：

```python
from backend.translator.context import build_context_prompt
```

3b. 将 `_build_translation_rules` 的签名与返回（当前在 `base.py` 约 164-206 行）改为带 `with_context` 参数：

```python
    @staticmethod
    def _build_translation_rules(source_lang: str, target_lang: str,
                                 with_context: bool = False) -> List[str]:
        """根据翻译方向生成语言无关的翻译规则。

        避免硬编码 "English→Chinese"，支持任意语言对（中/英/日/德）。
        with_context=True 时追加多义词与全篇一致规则（编号顺延）。
        """
        src_label = LANG_LABELS.get(source_lang, source_lang)
        tgt_label = LANG_LABELS.get(target_lang, target_lang)

        _WORD_EXAMPLES = {
            "zh": [
                "function=功能", "mode=模式", "indicator=指示灯", "turn=转向",
                "system=系统", "module=模块", "assembly=总成", "signal=信号",
                "light=灯", "lamp=灯", "beam=光束", "performance=性能",
            ],
            "en": [
                "功能=function", "模式=mode", "指示灯=indicator", "转向=turn",
                "系统=system", "模块=module", "总成=assembly", "信号=signal",
                "灯=light", "光束=beam", "性能=performance", "要求=requirement",
            ],
            "ja": [
                "機能=function", "モード=mode", "インジケータ=indicator",
                "システム=system", "モジュール=module", "信号=signal",
                "ライト=light", "ビーム=beam", "性能=performance",
            ],
            "de": [
                "Funktion=function", "Modus=mode", "Anzeige=indicator",
                "System=system", "Modul=module", "Baugruppe=assembly",
                "Signal=signal", "Lampe=light", "Leuchte=lamp",
                "Leistungs=performance", "Anforderung=requirement",
            ],
        }
        examples = _WORD_EXAMPLES.get(target_lang, _WORD_EXAMPLES["zh"])
        examples_str = ", ".join(examples[:8])

        rules = [
            f"1. Translate ALL {src_label} words into {tgt_label}. Every single word must be translated.",
            "2. ONLY keep these as-is: numbers, standard codes (ECE R112, STD-CODE, STD-CODE), industry abbreviations (LED, AFS, Bi-LED, DRL, PWM, ECU, CAN, LIN), file names, URLs.",
            f"3. Common words MUST be translated: {examples_str}.",
            "4. Use the glossary terms provided below for consistent terminology.",
        ]
        if with_context:
            rules.append(
                "5. When a term has multiple meanings, choose the sense "
                "consistent with the document-specific terms and the "
                "surrounding context. Keep the same term translated "
                "consistently across the whole document.")
            rules.append(
                "6. Output ONLY the [N] translations. No explanations, no notes, no reasoning.")
        else:
            rules.append(
                "5. Output ONLY the [N] translations. No explanations, no notes, no reasoning.")
        return rules
```

`_translate_single` 中的 `rules[-1] = "5. Output ONLY the translation. ..."` 无需改动
（单段补译不传 context，最后一条仍是第 5 条）。

3c. 将 `_translate_batch_with_retry` 改为透传 context：

```python
    def _translate_batch_with_retry(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
        context=None,
    ) -> List[str]:
        """带超时重试的批量翻译"""
        try:
            return self._translate_batch_call(texts, source_lang, target_lang, context)
        except Exception as e:
            logger.warning(f"批量翻译失败 ({len(texts)}段): {e}")
            if len(texts) > 1:
                mid = len(texts) // 2
                logger.info(f"拆分为 {mid}+{len(texts)-mid} 段重试")
                left = self._translate_batch_with_retry(
                    texts[:mid], source_lang, target_lang, context
                )
                right = self._translate_batch_with_retry(
                    texts[mid:], source_lang, target_lang, context
                )
                return left + right
            logger.error(f"单段翻译失败，保留原文: {e}")
            return texts
```

3d. 将 `_translate_batch_call` 签名与 prompt 组装改为：

```python
    def _translate_batch_call(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
        context=None,
    ) -> List[str]:
        """调用 LLM 批量翻译"""
        glossary_prompt = self.glossary.build_glossary_prompt(
            source_lang, target_lang, texts
        )
        context_prompt = build_context_prompt(context)

        src_label = LANG_LABELS.get(source_lang, source_lang)
        tgt_label = LANG_LABELS.get(target_lang, target_lang)
        lang_pair = f"{src_label} to {tgt_label}"

        rules = self._build_translation_rules(
            source_lang, target_lang, with_context=bool(context_prompt))
        system_parts = [
            f"You are a professional automotive headlamp industry translator. Translate {lang_pair}.",
            "Output format: each translation on its own line, starting with [N], matching input numbers exactly.",
            "Example input:",
            "[1] Hello world",
            "Example output:",
            "[1] 你好世界",
            "Rules:",
        ] + rules

        if glossary_prompt:
            system_parts.insert(1, glossary_prompt)
        if context_prompt:
            system_parts.insert(2 if glossary_prompt else 1, context_prompt)

        system_msg = "\n".join(system_parts)
        # 其余部分（user_lines、messages、max_tokens、chat 调用、解析）保持不变
```

3e. 将 `translate_batch` 签名与内部调用改为透传（当前在 `base.py:89-120`）：

```python
    def translate_batch(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
        context=None,
    ) -> List[str]:
        """批量翻译文本段（顺序版，用于简单场景）"""
```

并把其中的 `self._translate_batch_with_retry(batch_texts, source_lang, target_lang)`
改为 `self._translate_batch_with_retry(batch_texts, source_lang, target_lang, context)`。

- [ ] **Step 4: 运行确认通过**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 16 tests ... OK`。

---

### Task 6: 接入 `_collect_and_translate`

**Files:**
- Modify: `backend/translator/base.py:575-735`（`_collect_and_translate`、`_translate_batch_threaded`）
- Test: `_test_context_terms.py`

- [ ] **Step 1: 追加失败测试**

在追加点之前插入：

```python
from backend.translator.base import BaseDocumentTranslator, TranslationSegment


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
```

- [ ] **Step 2: 运行确认失败**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms.CollectIntegrationTests -v
```

Expected: FAIL，`KeyError: 'context_terms'`。

- [ ] **Step 3: 接线实现**

3a. 在 `base.py` 导入区追加：

```python
from backend.translator.context import (
    ContextAnalyzer, build_context_prompt, merge_with_glossary,
)
```

（若 Task 5 已导入 `build_context_prompt`，合并为这一条导入，不要重复。）

3b. `_collect_and_translate` 签名新增 `context_analyzer=None`：

```python
    def _collect_and_translate(
        self,
        segments: List[TranslationSegment],
        source_lang: str,
        target_lang: str,
        progress_callback: Optional[ProgressCallback] = None,
        step_name: str = "翻译",
        watermark: Optional[WatermarkOptions] = None,
        context_analyzer=None,
    ) -> dict:
```

3c. 在 `if not translatable:` 的返回字典中补 `"context_terms": 0`：

```python
        if not translatable:
            return {"translated": 0, "glossary_total": 0, "glossary_used": 0,
                    "glossary_mismatches": [], "context_terms": 0}
```

3d. 在该返回之后、`total = len(translatable)` 之前插入预分析：

```python
        # 文档级术语预分析：结合全文语境生成术语表，注入每个批次以统一译法。
        # 整体降级（never-fail）：分析失败返回空表，翻译行为与改动前一致。
        all_texts = [seg.text for _, seg in translatable]
        if progress_callback:
            progress_callback("正在分析文档上下文...", 0, 1)
        analyzer = context_analyzer or ContextAnalyzer(
            self.engine.llm, timeout=min(60, self.engine.timeout))
        context = analyzer.analyze(all_texts, source_lang, target_lang)
        context = merge_with_glossary(
            context, self.engine.glossary, source_lang, target_lang, all_texts)
```

3e. 批次提交处传入 context（`executor.submit(...)` 的实参追加 `context`）：

```python
                future = executor.submit(
                    self._translate_batch_threaded,
                    batch_texts,
                    source_lang,
                    target_lang,
                    batch_idx,
                    context,
                )
```

3f. `_translate_batch_threaded` 签名与调用改为：

```python
    def _translate_batch_threaded(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
        batch_idx: int,
        context=None,
    ) -> List[str]:
        """线程函数 — 翻译一个批次"""
        t0 = time.time()
        result = self.engine._translate_batch_with_retry(
            texts, source_lang, target_lang, context
        )
        elapsed = time.time() - t0
        logger.info(
            f"批次 {batch_idx + 1} 完成: {len(texts)} 段, 耗时 {elapsed:.1f}s"
        )
        return result
```

3g. 返回值新增 `"context_terms": len(context.terms)`：

```python
        return {
            "translated": translated_count,
            "glossary_total": glossary_total,
            "glossary_used": glossary_used,
            "glossary_mismatches": glossary_mismatches[:20],
            "context_terms": len(context.terms),
        }
```

- [ ] **Step 4: 运行确认通过**

```bash
.venv/Scripts/python.exe -m unittest _test_context_terms -v
```

Expected: `Ran 18 tests ... OK`。

---

### Task 7: 回归既有套件

**Files:** 无改动

- [ ] **Step 1: 跑翻译链路相关回归**

```bash
cd /c/Users/当前用户/Desktop/doc-translator
.venv/Scripts/python.exe -m unittest _test_ocr _test_history_store _test_access_control _test_bilingual_docx _test_tight_block_write _test_context_terms 2>&1 | tail -5
```

Expected: `OK`，且无新增 FAIL/ERROR。

- [ ] **Step 2: 若出现失败，区分基线问题与本改动**

对每个失败用例，先单独重跑；再对照 Task 0 的基线结果。若 Task 0 已失败，则属既有问题，记录不改；否则修复本改动。

- [ ] **Step 3: 语法与导入冒烟**

```bash
.venv/Scripts/python.exe -c "from backend.translator.base import TranslationEngine; from backend.translator.context import ContextAnalyzer, merge_with_glossary, build_context_prompt; print('IMPORT_OK')"
```

Expected: `IMPORT_OK`。

---

### Task 8: 部署生产并验证

**Files:** 无代码改动（使用既有部署链路）

- [ ] **Step 1: 部署脚本上传两个文件并重建镜像**

写临时脚本 `_deploy_context.py`，用 paramiko（host `内网服务器`，port `SSH端口`，user `SSH用户`，密码取环境变量 `DT_PROD_PW`）：

- 远端目录 `/opt/doc-translator`
- 上传 `backend/translator/context.py`（新增）与 `backend/translator/base.py`（覆盖）
- 备份：`cp -n backend/translator/base.py backend/translator/base.py.bak_ctx`
- 每个文件上传后 `md5sum` 与本地比对，不一致则中止
- 执行 `cd /opt/doc-translator && docker compose build`（期望 exit 0）
- 执行 `docker compose up -d`（期望 exit 0）
- 等待容器 `running`

- [ ] **Step 2: 容器内冒烟**

```bash
docker exec <cid> python -c "from backend.translator.context import ContextAnalyzer, merge_with_glossary, build_context_prompt; print('CTX_OK')"
docker exec <cid> python -c "from backend.translator.base import TranslationEngine; import inspect; print('CONTEXT' in inspect.signature(TranslationEngine._translate_batch_call).parameters)"
```

Expected: `CTX_OK` 与 `True`。

- [ ] **Step 3: 容器内跑新增测试**

把 `_test_context_terms.py` 复制进容器 `/app/`，运行：

```bash
docker cp _test_context_terms.py <cid>:/app/_test_context_terms.py
docker exec -w /app <cid> python -m unittest _test_context_terms
```

Expected: `OK`。

- [ ] **Step 4: HTTP 探活**

```bash
curl -s -o /dev/null -w "%{http_code}" http://内网服务器:8502
```

Expected: `200`。

- [ ] **Step 5: 真实文档人工验证（需用户配合）**

请用户在页面重新翻译一份包含多义词的技术文档（如车前灯规格书，英→中），然后查容器日志：

```bash
docker logs --tail 200 <cid> 2>&1 | grep -E "文档上下文分析|DOCUMENT-SPECIFIC"
```

Expected: 出现 `文档上下文分析完成: 抽取术语 N 条`；短文档则无此行且翻译正常。

- [ ] **Step 6: 清理临时脚本**

删除本地 `_deploy_context.py`，保留 `_test_context_terms.py`。

---

## Self-Review

**1. Spec 覆盖检查**

| 设计章节 | 对应任务 |
|---|---|
| §2 总体结构、模块边界 | Task 1、Task 6 |
| §3 数据模型与接口 | Task 1、Task 3 |
| §4 触发条件与抽样 | Task 1（阈值与预算）、Task 3（不触发时不调模型） |
| §5 模型调用与输出协议 | Task 2、Task 3 |
| §6 注入与优先级 | Task 4、Task 5 |
| §7 降级与可观测 | Task 3（异常降级）、Task 6（进度回调、context_terms 统计） |
| §8 性能预算 | Task 6（仅一次分析调用）、Task 8（日志验证） |
| §9 测试计划 | Task 1—7 全部测试 |
| §10 不做的事 | 计划中无相关任务，符合 |
| §11 兼容性与回滚 | Task 5（context 默认 None 保持旧 prompt）、Task 5 测试 `test_no_context_keeps_legacy_prompt` |

**2. 占位符扫描**：无 TBD/TODO；所有代码步骤均给出完整可粘贴代码。

**3. 类型一致性**：`ContextTerm(term, translation, note)`、`DocumentContext(terms, summary)`、
`analyze(texts, source_lang, target_lang)`、`merge_with_glossary(context, glossary, source_lang, target_lang, texts)`、
`build_context_prompt(context)`、`_translate_batch_call(..., context=None)`、
`_collect_and_translate(..., context_analyzer=None)` 在全部任务中名称与签名一致。
