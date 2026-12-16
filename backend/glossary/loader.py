"""
词汇库加载器 — 解析本公司翻译词汇库 Excel 并构建多语言索引

Excel 格式 (Sheet "词汇库"):
  中文 | English | 日语片假名 | 日语平假名 | 音标 | 词性 | 分类 | 来源

支持功能:
  - 加载 Excel 词汇库（中英日格式）
  - 加载德语词汇手册（中英德三语格式）
  - 按翻译方向构建术语对照表 (中↔英, 中↔日, 英↔日, 中↔德, 英↔德, 日↔德)
  - 从文本中匹配相关术语，用于 LLM prompt 注入
  - 译后验证：检查翻译结果是否使用了术语标准译法
  - 常见词过滤：自动排除 and/for/must 等非行业术语噪声
"""
import io
import re
import time
from pathlib import Path
from typing import List, Dict, Optional, Union, Set, Tuple
from dataclasses import dataclass


# 英文常见词停用词表 — 这些词 LLM 本身就会翻译，注入只会浪费 token 和干扰
# 只有在术语库中以独立单词形式出现时才跳过；复合词（如 "turn signal"）不受影响
_STOPWORDS: Set[str] = {
    # 基础语法词
    "the", "a", "an", "and", "or", "but", "not", "no", "nor", "so", "yet",
    "for", "to", "of", "in", "on", "at", "by", "with", "from", "as", "into",
    "about", "above", "after", "before", "between", "through", "during",
    "without", "within", "under", "over", "up", "down", "out", "off",
    # 助动词/情态动词
    "is", "are", "was", "were", "be", "been", "being", "am",
    "have", "has", "had", "do", "does", "did", "done",
    "will", "would", "shall", "should", "can", "could", "may", "might",
    "must", "need", "ought",
    # 代词
    "it", "its", "he", "she", "they", "them", "their", "we", "us", "our",
    "you", "your", "his", "her", "this", "that", "these", "those",
    "which", "who", "whom", "what", "whose", "where", "when", "why", "how",
    # 常见动词/形容词（单音节短词）
    "get", "got", "let", "set", "put", "cut", "run", "ran", "made",
    "make", "take", "took", "give", "gave", "keep", "held", "tell",
    "said", "say", "see", "saw", "know", "knew", "come", "came",
    "new", "old", "own", "all", "any", "some", "each", "both",
    # 连词/副词
    "if", "than", "then", "too", "very", "also", "only", "just",
    "more", "most", "less", "least", "much", "many", "such", "same",
    # 其他高频短词
    "meet", "met", "part", "use", "used", "via", "per", "via",
    "high", "low", "turn", "side", "full", "stop", "light",
    "daytime", "running",
    # 补充：非行业-specific 的常见词
    "there", "their", "therefore", "following", "read", "location",
    "market", "target", "notice", "record", "scope", "process",
    "project", "contact", "description", "quotation", "therefore",
}

# 德语常见停用词 — der/die/das 等冠词和基础语法词
# 仅在单词形式时跳过；复合词（如 "der Scheinwerfer"）不受影响
_GERMAN_STOPWORDS: Set[str] = {
    # 冠词
    "der", "die", "das", "den", "dem", "des",
    "ein", "eine", "einer", "einem", "einen", "eines",
    "kein", "keine", "keiner", "keinem", "keinen", "keines",
    # 代词
    "ich", "du", "er", "sie", "es", "wir", "ihr",
    "mein", "dein", "sein", "unser", "euer",
    "dieser", "diese", "dieses", "jener", "jene", "jenes",
    # 助动词/常见动词
    "ist", "sind", "war", "waren", "sein", "gewesen",
    "hat", "haben", "hatte", "hatten", "gehabt",
    "wird", "werden", "wurde", "wurden", "geworden",
    "kann", "können", "konnte", "konnten",
    "muss", "müssen", "musste", "mussten",
    "soll", "sollen", "sollte", "sollten",
    "will", "wollen", "wollte", "wollten",
    "darf", "dürfen", "durfte", "durften",
    "mag", "mögen", "mochte", "mochten",
    # 连词/介词
    "und", "oder", "aber", "sondern", "denn", "weil",
    "wenn", "als", "ob", "dass", "damit", "obwohl",
    "in", "an", "auf", "aus", "bei", "mit", "nach",
    "seit", "von", "vor", "zu", "für", "über", "unter",
    "zwischen", "durch", "gegen", "ohne", "um",
    # 副词/其他
    "nicht", "auch", "noch", "schon", "sehr", "nur",
    "hier", "dort", "dann", "nun", "wohl", "doch",
}


@dataclass
class GlossaryEntry:
    """单条词汇条目"""
    zh: str = ""           # 中文
    en: str = ""           # English
    de: str = ""           # Deutsch（德语）
    ja_kata: str = ""      # 日语片假名
    ja_hira: str = ""      # 日语平假名
    phonetic: str = ""     # 音标
    pos: str = ""          # 词性
    category: str = ""     # 分类
    source: str = ""       # 来源

    def translations(self) -> Dict[str, str]:
        """返回所有非空语言字段"""
        result = {}
        if self.zh:
            result["zh"] = self.zh
        if self.en:
            result["en"] = self.en
        if self.de:
            result["de"] = self.de
        if self.ja_kata:
            result["ja"] = self.ja_kata
        elif self.ja_hira:
            result["ja"] = self.ja_hira
        return result


# 语言代码 → 中文名
LANG_NAMES = {
    "zh": "中文",
    "en": "英语",
    "de": "德语",
    "ja": "日语",
}

# 语言代码 → 用于 prompt 中的语言名称
LANG_LABELS = {
    "zh": "中文",
    "en": "English",
    "de": "Deutsch",
    "ja": "日本語",
}

# 语言代码 → GlossaryEntry 字段名（日语写入片假名字段）
_LANG_FIELD = {"zh": "zh", "en": "en", "de": "de", "ja": "ja_kata"}


class GlossaryManager:
    """词汇库管理器"""

    def __init__(self):
        self.entries: List[GlossaryEntry] = []
        # 多语言索引: lang -> {term_lower -> entry_index}
        self._index: Dict[str, Dict[str, int]] = {"zh": {}, "en": {}, "de": {}, "ja": {}}
        self._loaded = False
        # 分词匹配索引（惰性构建，指纹变化时重建，兼容 add_user_entries 热更新）
        self._match_fp: Optional[Tuple[int, ...]] = None
        self._tok_index: Dict[str, int] = {}                                  # 单词术语 token -> entry_idx
        self._ngram_index: Dict[int, Dict[str, int]] = {}                     # 词数 -> {"w1 w2": entry_idx}
        self._cjk_buckets: Dict[str, List[Tuple[str, int]]] = {}              # 首字符 -> [(术语, entry_idx)]

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def entry_count(self) -> int:
        return len(self.entries)

    def load_excel(self, file_path: Union[str, Path, io.BytesIO, bytes]) -> int:
        """
        从 Excel 文件加载词汇库。

        Returns:
            加载的条目数量
        """
        try:
            import openpyxl
        except ImportError:
            raise ImportError("需要安装 openpyxl: pip install openpyxl")

        if isinstance(file_path, (str, Path)):
            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        elif isinstance(file_path, bytes):
            wb = openpyxl.load_workbook(io.BytesIO(file_path), read_only=True, data_only=True)
        else:
            wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)

        self.entries = []
        self._index = {"zh": {}, "en": {}, "de": {}, "ja": {}}

        # 找到词汇库 Sheet
        ws = None
        for name in wb.sheetnames:
            if "词汇" in name or "词" in name:
                ws = wb[name]
                break
        if ws is None and wb.sheetnames:
            ws = wb[wb.sheetnames[0]]

        if ws is None:
            wb.close()
            return 0

        # 读取表头，确定列映射
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), None)
        if header_row is None:
            wb.close()
            return 0

        headers = [str(h).strip() if h is not None else "" for h in header_row]

        # 自动检测列位置
        col_map = self._detect_columns(headers)

        # 读取数据行
        for row in ws.iter_rows(min_row=2, values_only=True):
            if all(v is None or str(v).strip() == "" for v in row):
                continue

            row_strs = [str(v).strip() if v is not None else "" for v in row]

            entry = GlossaryEntry(
                zh=self._get_col(row_strs, col_map["zh"]),
                en=self._get_col(row_strs, col_map["en"]),
                ja_kata=self._get_col(row_strs, col_map["ja_kata"]),
                ja_hira=self._get_col(row_strs, col_map["ja_hira"]),
                phonetic=self._get_col(row_strs, col_map["phonetic"]),
                pos=self._get_col(row_strs, col_map["pos"]),
                category=self._get_col(row_strs, col_map["category"]),
                source=self._get_col(row_strs, col_map["source"]),
            )

            # 至少有一个语言字段非空才保留
            if entry.zh or entry.en or entry.ja_kata or entry.ja_hira:
                idx = len(self.entries)
                self.entries.append(entry)
                # 建立索引
                if entry.zh:
                    self._index["zh"][entry.zh.lower()] = idx
                if entry.en:
                    self._index["en"][entry.en.lower()] = idx
                ja_val = entry.ja_kata or entry.ja_hira
                if ja_val:
                    self._index["ja"][ja_val.lower()] = idx

        wb.close()
        self._loaded = True
        return len(self.entries)

    # 章节/小节标题正则（德语手册专用）
    _RE_CHAPTER = re.compile(r'^第[一二三四五六七八九十百千]+章')
    _RE_SECTION = re.compile(r'^\d+\.\d+\s*[、.]')

    def load_german_handbook(self, file_path: Union[str, Path]) -> int:
        """
        加载本公司德语词汇手册（中英德三语，无标准表头行）。

        Excel 格式 (Sheet "Table 1"):
          col 0  = English
          col 4  = 词性 (POS)
          col 5  = 音标
          col 13 或 col 14 = 中文（两列不互斥，取非空）
          col 19 = Deutsch

        前 38 行为封面/序言/目录，词汇数据从 row 39 开始。
        章节标题行（"第X章"）和小节标题行（"1.1、xxx"）会被跳过。

        Returns:
            新增的条目数量
        """
        try:
            import openpyxl
        except ImportError:
            raise ImportError("需要安装 openpyxl: pip install openpyxl")

        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)

        # 找到 "Table 1" sheet
        ws = None
        for name in wb.sheetnames:
            if 'table' in name.lower():
                ws = wb[name]
                break
        if ws is None and wb.sheetnames:
            ws = wb[wb.sheetnames[0]]
        if ws is None:
            wb.close()
            return 0

        before = len(self.entries)

        for row in ws.iter_rows(min_row=39, values_only=True):
            if all(v is None or str(v).strip() == '' for v in row):
                continue

            row_strs = [str(v).strip() if v is not None else '' for v in row]

            en_val = self._get_col(row_strs, 0)
            de_val = self._get_col(row_strs, 19)

            # 英语和德语均非空才是有效词汇行
            if not en_val or not de_val:
                continue

            # 跳过章节标题（"第一章 …"）和小节标题（"1.1、…"）
            if self._RE_CHAPTER.match(en_val) or self._RE_SECTION.match(en_val):
                continue

            # 中文在 col 13 或 col 14（取非空值）
            zh_val = self._get_col(row_strs, 13) or self._get_col(row_strs, 14)

            entry = GlossaryEntry(
                zh=zh_val,
                en=en_val,
                de=de_val,
                phonetic=self._get_col(row_strs, 5),
                pos=self._get_col(row_strs, 4),
                source='german_handbook',
            )

            idx = len(self.entries)
            self.entries.append(entry)

            # 建立索引
            if entry.zh:
                self._index['zh'][entry.zh.lower()] = idx
            if entry.en:
                self._index['en'][entry.en.lower()] = idx
            if entry.de:
                self._index['de'][entry.de.lower()] = idx

        wb.close()
        self._loaded = True
        added = len(self.entries) - before
        return added

    def add_user_entries(self, entries) -> int:
        """合并用户纠错术语（source='user'）。

        entries 为 dict 列表，键: source_lang, target_lang, source_term, target_term。
        仅接受两端语言合法（zh/en/de/ja 且不同）且术语非空的条目；返回成功合并数量。
        用户词条在 prompt 注入与译后校验中优先于基础词库的同名术语。
        """
        added = 0
        for item in entries or []:
            if not isinstance(item, dict):
                continue
            src_field = _LANG_FIELD.get(item.get("source_lang"))
            tgt_field = _LANG_FIELD.get(item.get("target_lang"))
            src = (item.get("source_term") or "").strip()
            tgt = (item.get("target_term") or "").strip()
            if not src_field or not tgt_field or src_field == tgt_field:
                continue
            if not src or not tgt:
                continue
            kwargs = {"source": "user", "category": "user", src_field: src, tgt_field: tgt}
            entry = GlossaryEntry(**kwargs)
            idx = len(self.entries)
            self.entries.append(entry)
            # 建立索引（与 load_excel 一致）；同名基础词条被用户词条覆盖指向，
            # 实现「用户译法优先」的匹配层去重。
            if entry.zh:
                self._index["zh"][entry.zh.lower()] = idx
            if entry.en:
                self._index["en"][entry.en.lower()] = idx
            if entry.de:
                self._index["de"][entry.de.lower()] = idx
            ja_val = entry.ja_kata or entry.ja_hira
            if ja_val:
                self._index["ja"][ja_val.lower()] = idx
            added += 1
        self._loaded = True
        return added

    def _direction_pairs(self, relevant: List[GlossaryEntry],
                         source_lang: str, target_lang: str) -> List[Tuple[str, str]]:
        """从相关词条抽取 (源术语, 目标术语) 对，按源术语去重，用户词条优先覆盖。

        保证同一源术语在给定翻译方向下只输出一条标准译法，避免向 LLM 注入冲突指令。
        """
        chosen: Dict[str, List] = {}   # src_lower -> [src, tgt, is_user]
        order: List[str] = []
        for entry in relevant:
            trans = entry.translations()
            src_term = trans.get(source_lang, "")
            tgt_term = trans.get(target_lang, "")
            if not src_term or not tgt_term:
                continue
            key = src_term.lower()
            is_user = entry.source == "user"
            if key in chosen:
                if is_user and not chosen[key][2]:
                    chosen[key] = [src_term, tgt_term, True]
                continue
            chosen[key] = [src_term, tgt_term, is_user]
            order.append(key)
        return [(chosen[k][0], chosen[k][1]) for k in order]

    def _detect_columns(self, headers: List[str]) -> Dict[str, int]:
        """自动检测各列的位置"""
        col_map = {
            "zh": -1, "en": -1, "ja_kata": -1, "ja_hira": -1,
            "phonetic": -1, "pos": -1, "category": -1, "source": -1,
        }

        for i, h in enumerate(headers):
            h_lower = h.lower()
            if "中文" in h or h_lower == "chinese":
                col_map["zh"] = i
            elif h_lower == "english" or "英文" in h or "英语" in h:
                col_map["en"] = i
            elif "片假名" in h:
                col_map["ja_kata"] = i
            elif "平假名" in h:
                col_map["ja_hira"] = i
            elif "音标" in h or "phonetic" in h_lower:
                col_map["phonetic"] = i
            elif "词性" in h:
                col_map["pos"] = i
            elif "分类" in h or "category" in h_lower:
                col_map["category"] = i
            elif "来源" in h or "source" in h_lower:
                col_map["source"] = i

        # 兜底: 如果没检测到中文列，用第0列
        if col_map["zh"] < 0:
            col_map["zh"] = 0
        # 兜底: 英文列
        if col_map["en"] < 0 and len(headers) > 1:
            col_map["en"] = 1

        return col_map

    def _get_col(self, row: List[str], idx: int) -> str:
        """安全获取列值"""
        if 0 <= idx < len(row):
            return row[idx]
        return ""

    # 术语/文本分词：unicode \w+（含 CJK 汉字与假名），与旧实现 re.IGNORECASE 边界匹配语义等价
    _TOKEN_RE = re.compile(r"\w+")

    def _match_fingerprint(self) -> Tuple[int, ...]:
        """匹配索引指纹：条目数 + 各语言索引大小。

        三个索引入口（load_excel / 德语手册 / add_user_entries）都会同步
        append entries 并写 _index，任何变更都会体现在指纹上。
        """
        return (len(self.entries),) + tuple(len(v) for v in self._index.values())

    def _ensure_match_indexes(self) -> None:
        fp = self._match_fingerprint()
        if fp != self._match_fp:
            self._build_match_indexes()
            self._match_fp = fp

    def _build_match_indexes(self) -> None:
        """一次性构建分词匹配索引，把 find_relevant_entries 的复杂度
        从 O(词条数 × 文本长度)（每次现场 re.compile + 全文 search）
        降为查询时 O(文本 token 数)。

        过滤规则与旧实现完全一致：
          - CJK（含汉字）术语：min_len 2，子串匹配（首字符桶加速）
          - 非 CJK 术语：min_len 3；单词术语先过停用词表（de 用德语表）
        """
        tok_index: Dict[str, int] = {}
        ngram_index: Dict[int, Dict[str, int]] = {}
        cjk_buckets: Dict[str, List[Tuple[str, int]]] = {}

        for lang, index in self._index.items():
            stopwords = _GERMAN_STOPWORDS if lang == 'de' else _STOPWORDS
            for term_lower, idx in index.items():
                is_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in term_lower)
                min_len = 2 if is_cjk else 3
                if len(term_lower) < min_len:
                    continue
                if is_cjk:
                    cjk_buckets.setdefault(term_lower[0], []).append((term_lower, idx))
                    continue
                if ' ' not in term_lower:
                    # 停用词过滤：仅单词术语；复合词不受影响（与旧实现一致）
                    if term_lower in stopwords:
                        continue
                    tokens = self._TOKEN_RE.findall(term_lower)
                    if len(tokens) == 1:
                        # 同名术语后写覆盖（用户词条优先），与旧 dict 索引语义一致
                        tok_index[tokens[0]] = idx
                    elif len(tokens) > 1:
                        ngram_index.setdefault(len(tokens), {})[" ".join(tokens)] = idx
                else:
                    tokens = self._TOKEN_RE.findall(term_lower)
                    if len(tokens) > 1:
                        ngram_index.setdefault(len(tokens), {})[" ".join(tokens)] = idx
                    elif tokens:
                        tok_index[tokens[0]] = idx

        self._tok_index = tok_index
        self._ngram_index = ngram_index
        self._cjk_buckets = cjk_buckets

    def find_relevant_entries(self, text: str, max_entries: int = 80) -> List[GlossaryEntry]:
        """
        从文本中匹配相关词汇条目，用于 LLM prompt 注入。

        优化策略:
          1. 停用词过滤：排除 and/for/must 等常见词，只保留行业术语
          2. 复合词优先：多词术语（如 "turn signal"）比单词（如 "turn"）更有价值
          3. 按专业度排序：长术语 > 短术语，行业术语 > 通用词
          4. 分词匹配索引：查询复杂度 O(文本 token 数)，不再随词条数线性增长
        """
        if not self._loaded:
            return []

        self._ensure_match_indexes()

        text_lower = text.lower()
        relevant_indices = set()

        # 非 CJK：单词术语查 token 索引，多词术语查 n-gram 索引（窗口 = 术语词数）
        tokens = self._TOKEN_RE.findall(text_lower)
        for tok in tokens:
            idx = self._tok_index.get(tok)
            if idx is not None:
                relevant_indices.add(idx)
        for n, grams in self._ngram_index.items():
            if n > len(tokens):
                continue
            for i in range(len(tokens) - n + 1):
                idx = grams.get(" ".join(tokens[i:i + n]))
                if idx is not None:
                    relevant_indices.add(idx)

        # CJK：先用文本字符集合门控，只对可能出现的首字符做子串匹配
        text_chars = set(text_lower)
        for ch, bucket in self._cjk_buckets.items():
            if ch not in text_chars:
                continue
            for term_lower, idx in bucket:
                if term_lower in text_lower:
                    relevant_indices.add(idx)

        # 按专业度排序：多词术语优先，其次按长度降序
        entries = [self.entries[idx] for idx in relevant_indices]
        entries.sort(key=lambda e: (
            # 用户纠错术语优先（截断时不被丢弃）
            0 if e.source == 'user' else 1,
            # 多词术语（含空格）排前面
            0 if (' ' in (e.en or '') or ' ' in (e.zh or '')) else 1,
            # 按英文术语长度降序
            -len(e.en or e.zh or ''),
        ))

        if len(entries) > max_entries:
            entries = entries[:max_entries]

        return entries

    def build_glossary_prompt(self, source_lang: str, target_lang: str, texts: List[str]) -> str:
        """
        构建词汇库 prompt 文本，用于注入 LLM 翻译请求。
        """
        if not self._loaded:
            return ""

        combined_text = " ".join(texts)
        relevant = self.find_relevant_entries(combined_text)

        if not relevant:
            return ""

        pairs = self._direction_pairs(relevant, source_lang, target_lang)
        if not pairs:
            return ""

        lines = ["=== INDUSTRY GLOSSARY (MUST USE these standard translations) ==="]
        for src_term, tgt_term in pairs:
            lines.append(f"  {src_term} = {tgt_term}")

        return "\n".join(lines) + "\n"

    def verify_translations(
        self,
        source_texts: List[str],
        translated_texts: List[str],
        source_lang: str,
        target_lang: str,
    ) -> Tuple[int, int, List[Dict]]:
        """
        译后验证：检查翻译结果是否使用了术语标准译法。

        Returns:
            (total_terms, used_terms, mismatch_list)
            - total_terms: 原文中匹配到的术语总数
            - used_terms: 翻译结果中正确使用了术语的数量
            - mismatch_list: 未使用标准术语的列表
        """
        if not self._loaded or not source_texts:
            return (0, 0, [])

        total_terms = 0
        used_terms = 0
        mismatches = []

        for src, trans in zip(source_texts, translated_texts):
            if not src or not trans:
                continue

            # 找到原文中的术语（按源术语去重，用户纠错术语优先）
            relevant = self.find_relevant_entries(src, max_entries=30)
            for src_term, tgt_term in self._direction_pairs(relevant, source_lang, target_lang):
                # 确认原文确实包含此术语
                if src_term.lower() not in src.lower():
                    continue

                total_terms += 1
                # 检查翻译结果是否包含目标语言术语
                if tgt_term.lower() in trans.lower():
                    used_terms += 1
                else:
                    mismatches.append({
                        "source_term": src_term,
                        "expected_translation": tgt_term,
                        "source_text": src[:80],
                        "actual_translation": trans[:80],
                    })

        return (total_terms, used_terms, mismatches)
