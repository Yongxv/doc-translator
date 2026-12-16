"""
翻译引擎 — 核心翻译逻辑

功能:
  - 并发批量翻译文本段（ThreadPoolExecutor 多批次同时请求 LLM）
  - 自动注入词汇库术语对照表
  - 解析 LLM 批量翻译输出
  - 超时自动拆分重试 + 逐段兜底
"""
import re
import logging
import time
import zipfile
from pathlib import Path
from dataclasses import dataclass
from typing import List, Optional, Callable, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed, Future

from backend.model.llm import LLMClient
from backend.glossary.loader import GlossaryManager, LANG_LABELS
from backend import concurrency
from backend.translator.context import (
    ContextAnalyzer, build_context_prompt, merge_with_glossary,
)

logger = logging.getLogger(__name__)

# 翻译进度回调类型
ProgressCallback = Callable[[str, int, int], None]


class EmptyDocumentError(Exception):
    """文档解析后没有任何可翻译内容（0 段）。

    用于杜绝“无可译内容却静默返回 success 空文档”的误导。
    error_code 供上层映射为专用失败提示（非原始异常文本）。
    """
    error_code = "empty_document"


# Office 文件加密标志（OLE2 复合文档魔数）
# 正常的 docx/xlsx/pptx 是 ZIP 格式，文件头为 PK\x03\x04
# 加密后变为 OLE2 格式，文件头为 D0 CF 11 E0 A1 B1 1A E1
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def check_office_encrypted(file_path: str) -> bool:
    """检测 Office 文件（docx/xlsx/pptx）是否加密。

    加密的 Office 文件不再是 ZIP 格式，而是 OLE2 复合文档格式，
    python-docx / openpyxl / python-pptx 会抛出 "File is not a zip file"。

    Returns:
        True 表示文件已加密
    """
    try:
        with open(file_path, "rb") as f:
            header = f.read(8)
        # OLE2 魔数 → 加密文件
        if header == _OLE2_MAGIC:
            return True
        # 正常 ZIP 头 → 未加密
        if header[:4] == b"PK\x03\x04":
            return False
        # 其他情况（损坏文件等）也视为无法正常解析
        return True
    except Exception:
        return False


class TranslationEngine:
    """翻译引擎 — 并发批量翻译 + 词汇库注入"""

    def __init__(
        self,
        llm: LLMClient,
        glossary: GlossaryManager,
        batch_size: int = 25,
        max_segment_chars: int = 2000,
        skip_numeric: bool = True,
        max_workers: int = 4,
        timeout: int = 90,
    ):
        self.llm = llm
        self.glossary = glossary
        self.batch_size = batch_size
        self.max_segment_chars = max_segment_chars
        self.skip_numeric = skip_numeric
        self.max_workers = max_workers
        self.timeout = timeout

    def translate_batch(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
        context=None,
    ) -> List[str]:
        """批量翻译文本段（顺序版，用于简单场景）"""
        if not texts:
            return []

        results = [""] * len(texts)
        pending_indices = []

        for i, text in enumerate(texts):
            if not text or not text.strip():
                results[i] = text
                continue
            if self.skip_numeric and self._is_numeric_or_symbol(text):
                results[i] = text
                continue
            pending_indices.append(i)

        for start in range(0, len(pending_indices), self.batch_size):
            batch_indices = pending_indices[start:start + self.batch_size]
            batch_texts = [texts[i] for i in batch_indices]
            translations = self._translate_batch_with_retry(
                batch_texts, source_lang, target_lang, context
            )
            for idx, trans in zip(batch_indices, translations):
                results[idx] = trans

        return results

    def translate_single(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
    ) -> str:
        """翻译单段文本"""
        if not text or not text.strip():
            return text
        if self.skip_numeric and self._is_numeric_or_symbol(text):
            return text
        return self._translate_single(text, source_lang, target_lang)

    # ==================== 内部方法 ====================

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
            # 如果批次大于1，拆分重试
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
            else:
                # 单段也失败，逐段兜底
                logger.error(f"单段翻译失败，保留原文: {e}")
                return texts

    @staticmethod
    def _build_translation_rules(source_lang: str, target_lang: str,
                                 with_context: bool = False) -> List[str]:
        """根据翻译方向生成语言无关的翻译规则。

        避免硬编码 "English→Chinese"，支持任意语言对（中/英/日/德）。
        with_context=True 时追加多义词与全篇一致规则（编号顺延）。
        """
        src_label = LANG_LABELS.get(source_lang, source_lang)
        tgt_label = LANG_LABELS.get(target_lang, target_lang)

        # 按目标语言给出“常见词必须翻译”示例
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

        user_lines = ["Translate the following:"]
        for i, text in enumerate(texts, start=1):
            # 块内换行会破坏 "[N] 单行文本" 的行协议（解析端按行匹配编号），
            # PDF 表格块等多行文本必须单行化后再嵌入，否则译文会串位或丢失
            safe_text = " ".join(text.split())
            user_lines.append(f"[{i}] {safe_text}")
        user_msg = "\n".join(user_lines)

        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": user_msg},
        ]

        # 推理模型需要先生成 reasoning_content，再生成 content
        # 预留推理空间 + 翻译空间，确保 content 不被截断
        # 若已关闭思考(enable_thinking=false)，无需预留推理空间
        input_chars = sum(len(t) for t in texts)
        thinking_off = getattr(self.llm.config, "enable_thinking", None) is False
        if thinking_off:
            # Flash 模型关闭思考后，译文长度 ≈ 输入长度 × 1.5
            estimated_tokens = max(512, int(input_chars * 1.5) + 256)
            # 上限过紧会使大批量长段输出被截断（尾部编号缺失→漏译），与思考开启同宽
            max_tokens = min(estimated_tokens, 8192)
        else:
            estimated_tokens = max(2048, int(input_chars * 2) + 1024)
            max_tokens = min(estimated_tokens, 8192)

        with concurrency.llm_slot():
            response = self.llm.chat(
                messages,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout=self.timeout,
            )

        return self._refill_lost_translations(
            self._parse_batch_response(response, len(texts), texts),
            texts, source_lang, target_lang,
        )

    def _refill_lost_translations(
        self,
        translations: List[str],
        texts: List[str],
        source_lang: str,
        target_lang: str,
    ) -> List[str]:
        """完整性守卫：长段译文疑似丢失时逐段补译。

        模型偶发重复编号覆盖或输出截断，会使某段译文只剩编号残片或回退原文；
        下游 PDF 双语模式对“过短/等同原文”的译文不会写出中文，用户看到长段
        漏译。此处仅对可疑段单独补译一次，补译失败则保留原解析结果。
        """
        for i, (orig, trans) in enumerate(zip(texts, translations)):
            if not self._looks_like_lost_translation(orig, trans, target_lang):
                continue
            logger.warning(
                f"段 {i + 1}/{len(texts)} 译文疑似丢失（原文 {len(orig)} 字符，"
                f"译文 {len(trans or '')} 字符），单独补译"
            )
            try:
                retry = self._translate_single(orig, source_lang, target_lang)
            except Exception as e:
                logger.warning(f"补译失败，保留原解析结果: {e}")
                continue
            retry = (retry or "").strip()
            if retry and retry != orig.strip():
                translations[i] = retry
        return translations

    @staticmethod
    def _looks_like_lost_translation(orig: str, trans: str, target_lang: str = "") -> bool:
        """长段（≥200 字符）译文丢失判定（不用长度比例：英→中译文天然更短）。

        丢失信号：译文为空；等同原文（回退未翻译）；是原文的子串残片；
        或目标语言为中/日时译文完全不含 CJK 字符（译文语言不对＝未译出）。
        """
        o = " ".join((orig or "").split())
        t = " ".join((trans or "").split())
        if len(o) < 200:
            return False  # 短段（编号/标题/代码）译文可与原文相近，不判定
        if not t:
            return True
        if t == o:
            return True  # 回退原文＝未翻译
        if t in o:
            return True  # 仅剩原文残片（如仅编号行）
        if target_lang in ("zh", "ja"):
            has_cjk = any(
                "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff"
                for ch in t
            )
            if not has_cjk:
                return True  # 目标语言字符完全缺失＝未译出
        return False

    def _translate_single(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
    ) -> str:
        """调用 LLM 翻译单段文本"""
        glossary_prompt = self.glossary.build_glossary_prompt(
            source_lang, target_lang, [text]
        )

        src_label = LANG_LABELS.get(source_lang, source_lang)
        tgt_label = LANG_LABELS.get(target_lang, target_lang)
        lang_pair = f"{src_label} to {tgt_label}"

        # 复用与批量翻译相同的规则生成逻辑
        rules = self._build_translation_rules(source_lang, target_lang)
        # 单段翻译无 [N] 编号要求，将规则 5 替换
        rules[-1] = "5. Output ONLY the translation. No explanations, no notes, no reasoning."

        system_parts = [
            f"You are a professional automotive headlamp industry translator. Translate {lang_pair}.",
            "Rules:",
        ] + rules

        if glossary_prompt:
            system_parts.insert(1, glossary_prompt)

        system_msg = "\n".join(system_parts)
        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": text},
        ]

        input_chars = len(text)
        thinking_off = getattr(self.llm.config, "enable_thinking", None) is False
        if thinking_off:
            max_tokens = min(max(256, int(input_chars * 1.5) + 128), 2048)
        else:
            max_tokens = min(max(1024, int(input_chars * 2) + 512), 4096)

        with concurrency.llm_slot():
            response = self.llm.chat(
                messages,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout=self.timeout,
            )
        return self._clean_translation(response.strip(), text)

    def _parse_batch_response(self, response: str, expected_count: int, originals: List[str] = None) -> List[str]:
        """解析 LLM 批量翻译响应"""
        lines = response.strip().split("\n")
        translations = []

        # 尝试匹配 [N] 格式
        pattern = re.compile(r"^\s*\[(\d+)\]\s*(.*)$")

        parsed = {}
        for line in lines:
            line = line.strip()
            if not line:
                continue
            match = pattern.match(line)
            if match:
                num = int(match.group(1))
                text = match.group(2).strip()
                parsed[num] = text
            elif parsed:
                # 无编号行，追加到上一个翻译
                last_num = max(parsed.keys())
                parsed[last_num] += "\n" + line

        if parsed:
            for i in range(1, expected_count + 1):
                raw = parsed.get(i, "")
                orig = originals[i - 1] if originals and i - 1 < len(originals) else ""
                if raw:
                    translations.append(self._clean_translation(raw, orig))
                else:
                    # 编号缺失或译文为空时回退原文：下游拿到空译文会出问题
                    # （PDF 翻译会先擦除原文，空译文会导致内容彻底消失）
                    translations.append(orig)
            # 检查是否解析到了足够的翻译
            non_empty_count = sum(1 for t in translations if t)
            if non_empty_count >= expected_count * 0.5:
                return translations
            # 如果大部分为空，继续尝试其他解析方式
            logger.warning(
                f"编号解析结果不完整 ({non_empty_count}/{expected_count})，尝试行解析"
            )

        # 按行数取
        non_empty = [l.strip() for l in lines if l.strip()]
        if len(non_empty) >= expected_count:
            result = []
            for i, line in enumerate(non_empty[:expected_count]):
                orig = originals[i] if originals and i < len(originals) else ""
                result.append(self._clean_translation(line, orig))
            return result

        # 不足则回退原文，避免产生空译文
        while len(non_empty) < expected_count:
            idx = len(non_empty)
            orig = originals[idx] if originals and idx < len(originals) else ""
            non_empty.append(orig)
        return non_empty[:expected_count]

    def _is_numeric_or_symbol(self, text: str) -> bool:
        """判断是否为纯数字或符号（不需要翻译）"""
        stripped = text.strip()
        if not stripped:
            return True
        return bool(re.match(
            r"^[\d\s\.\,\;\:\-\+\(\)\[\]\{\}\/\\\#\$\%\^\&\*\@\!\?\~\`\<\>\=\"\'\|\_]+$",
            stripped,
        ))

    def _clean_translation(self, text: str, original: str = "") -> str:
        """清理翻译输出中的推理模型残留"""
        result = text.strip()

        # 1. 移除开头的 [N] 格式标记
        result = re.sub(r"^\[\d+\]\s*", "", result)

        # 2. 移除推理痕迹：如果包含 → 或 ->，取最后一部分（实际翻译）
        if "\u2192" in result:
            parts = result.split("\u2192")
            result = parts[-1].strip()
        if "->" in result and len(result) > 20:
            parts = result.split("->")
            last_part = parts[-1].strip()
            if last_part and len(last_part) > 2:
                result = last_part

        # 3. 移除常见推理短语前缀（含 Thus: 等推理模型常见输出）
        reasoning_prefixes = [
            "Thus:",
            "The translation is:",
            "Translation:",
            "Translated:",
            "Output:",
            "Result:",
            "So:",
            "Therefore:",
            "Final:",
            "Answer:",
        ]
        changed = True
        while changed:
            changed = False
            for prefix in reasoning_prefixes:
                if result.lower().startswith(prefix.lower()):
                    result = result[len(prefix):].strip()
                    changed = True

        # 4. 移除引号包裹（模型有时用引号包裹翻译结果）
        if (result.startswith('"') and result.endswith('"')) or \
           (result.startswith("'") and result.endswith("'")):
            result = result[1:-1].strip()

        # 5. 如果结果包含原文且原文较短，可能是重复，取后半部分
        if original and len(original) < 200 and original in result:
            idx = result.rfind(original)
            after = result[idx + len(original):].strip()
            # 只有当后半部分有实质内容时才取
            if after and len(after) > 1:
                result = after

        # 6. 移除末尾的推理注释（括号内的解释）
        result = re.sub(r"\s*\([^)]*(?:translate|translation|mapping|keep|unchanged|not in|same)[^)]*\)\s*$", "", result, flags=re.IGNORECASE)

        # 7. 移除末尾的推理句子（以 . 结尾的英文注释）
        result = re.sub(r"\s*\.(?:\s+[A-Z][^.]*translate[^.]*|\s+[A-Z][^.]*mapping[^.]*|\s+[A-Z][^.]*keep[^.]*)\.?$", "", result, flags=re.IGNORECASE)

        return result if result else original


@dataclass(frozen=True)
class WatermarkOptions:
    """水印跳过选项。

    auto_detect: 是否启用 PDF 自动识别（旋转/浅色/超大）。默认 True。
    keywords: 手动水印关键词；整段文本包含任一关键词（不区分大小写）即跳过翻译。
    None（translate_file/translate 未传该对象）表示完全关闭水印逻辑，等价旧行为。
    """
    auto_detect: bool = True
    keywords: Tuple[str, ...] = ()

    def matches_keyword(self, text: str) -> bool:
        """整段文本包含任一关键词即判为水印（不区分大小写）。无关键词恒 False。"""
        if not self.keywords:
            return False
        low = (text or "").lower()
        return any(kw and kw.lower() in low for kw in self.keywords)


class TranslationSegment:
    """翻译文本段 — 记录原文位置以便回写"""

    def __init__(self, text: str, setter: Callable[[str], None]):
        self.text = text
        self.setter = setter
        self.translation: str = ""


class BaseDocumentTranslator:
    """文档翻译器基类"""

    def __init__(self, engine: TranslationEngine):
        self.engine = engine

    def translate(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: str,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
        watermark: Optional[WatermarkOptions] = None,
    ) -> dict:
        """
        翻译文档。

        Args:
            file_path: 输入文件路径
            source_lang: 源语言代码 (zh/en/de/ja)
            target_lang: 目标语言代码 (zh/en/de/ja)
            output_path: 输出文件路径
            progress_callback: 进度回调 (step_name, current, total)
            output_mode: 输出模式 "mono"(纯译文,默认) / "bilingual"(双语对照)
                         / "bilingual_lr"(双语左右分栏，仅 PDF 直接翻译有效)
            watermark: 可选水印跳过选项；None 表示不启用水印逻辑（等价旧行为）

        Returns:
            统计信息 dict
        """
        raise NotImplementedError("子类必须实现 translate 方法")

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
        """
        收集文本段并并发批量翻译，然后回写。

        Returns:
            {"translated": int, "glossary_total": int, "glossary_used": int,
             "glossary_mismatches": list, "context_terms": int}
        """
        translatable = [
            (i, seg) for i, seg in enumerate(segments)
            if seg.text.strip()
            and not (watermark is not None and watermark.matches_keyword(seg.text))
        ]

        if not translatable:
            return {"translated": 0, "glossary_total": 0, "glossary_used": 0,
                    "glossary_mismatches": [], "context_terms": 0}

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

        total = len(translatable)
        batch_size = self.engine.batch_size
        max_workers = self.engine.max_workers

        # 分批
        batches = []
        for start in range(0, total, batch_size):
            batch = translatable[start:start + batch_size]
            batches.append(batch)

        total_batches = len(batches)
        logger.info(
            f"开始翻译: {total} 段, {total_batches} 批, "
            f"每批 {batch_size} 段, {max_workers} 并发"
        )

        if progress_callback:
            progress_callback(step_name, 0, total)

        # 并发翻译所有批次
        results = {}  # batch_index -> list of translations
        completed_batches = 0
        translated_count = 0

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # 提交所有批次
            future_to_batch = {}
            for batch_idx, batch in enumerate(batches):
                batch_texts = [seg.text for _, seg in batch]
                future = executor.submit(
                    self._translate_batch_threaded,
                    batch_texts,
                    source_lang,
                    target_lang,
                    batch_idx,
                    context,
                )
                future_to_batch[future] = (batch_idx, batch)

            # 收集结果
            try:
                for future in as_completed(future_to_batch):
                    batch_idx, batch = future_to_batch[future]
                    try:
                        translations = future.result()
                        results[batch_idx] = translations
                    except Exception as e:
                        logger.error(f"批次 {batch_idx + 1}/{total_batches} 失败: {e}")
                        # 兜底：保留原文
                        results[batch_idx] = [seg.text for _, seg in batch]

                    completed_batches += 1
                    done_segments = min(completed_batches * batch_size, total)
                    if progress_callback:
                        progress_callback(step_name, done_segments, total)
            except BaseException:
                # 进度回调抛出（如用户请求终止）：丢弃尚未开始的批次，尽快退出；
                # 已在途的批次无法中断，随 with 退出自然结束后异常继续上抛。
                for pending in future_to_batch:
                    pending.cancel()
                raise

        # 顺序回写（线程安全）
        for batch_idx, batch in enumerate(batches):
            translations = results.get(batch_idx, [])
            for j, (orig_idx, seg) in enumerate(batch):
                trans = translations[j] if j < len(translations) else seg.text
                seg.translation = trans
                seg.setter(trans)
                translated_count += 1

        logger.info(f"翻译完成: {translated_count}/{total} 段")

        # 译后验证：检查术语使用情况（抽样，避免大文档阻塞主线程）
        glossary_total = 0
        glossary_used = 0
        glossary_mismatches = []
        try:
            glossary = self.engine.glossary
            if glossary.is_loaded:
                # 大文档时只抽样验证，最多100段，均匀分布
                sample_size = min(100, total)
                step = max(1, total // sample_size)
                sample_indices = list(range(0, total, step))[:sample_size]

                src_texts = [translatable[i][1].text for i in sample_indices]
                trans_texts = [translatable[i][1].translation for i in sample_indices]

                # 添加 30 秒超时保护
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(
                        glossary.verify_translations,
                        src_texts, trans_texts, source_lang, target_lang
                    )
                    try:
                        glossary_total, glossary_used, glossary_mismatches = future.result(timeout=30)
                        coverage = (glossary_used / glossary_total * 100) if glossary_total > 0 else 100
                        logger.info(
                            f"术语验证(抽样{sample_size}段): {glossary_used}/{glossary_total} ({coverage:.0f}%), "
                            f"{len(glossary_mismatches)} 处未使用标准术语"
                        )
                    except concurrent.futures.TimeoutError:
                        logger.warning("术语验证超时（不影响翻译结果），跳过覆盖率检查")
        except Exception as e:
            logger.warning(f"术语验证失败（不影响翻译结果）: {e}")

        return {
            "translated": translated_count,
            "glossary_total": glossary_total,
            "glossary_used": glossary_used,
            "glossary_mismatches": glossary_mismatches[:20],  # 最多返回20条
            "context_terms": len(context.terms),
        }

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
