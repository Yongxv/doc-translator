"""
上下文感知翻译 — 文档级术语预分析。

翻译前抽样通读文档，由模型给出本文档语境下的术语/多义词译法，
注入每个翻译批次，提升跨批一致性与义项准确性。
本模块所有分析失败都必须降级为空结果，绝不阻断主翻译流程。
"""
import logging
from dataclasses import dataclass
from typing import List, Tuple

from backend import concurrency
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
            "terminology list for one document.\n"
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
