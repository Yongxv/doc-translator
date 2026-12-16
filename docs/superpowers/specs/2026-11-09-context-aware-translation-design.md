# 上下文感知翻译：文档级术语预分析设计

日期：2026-11-09
状态：已确认

## 1. 背景与目标

翻译助手的翻译请求按 25 段一批、最多 4 批并发发送给模型（`backend/translator/base.py`
的 `_collect_and_translate`）。每批只能看到本批 25 段文本，看不到前后段落；词汇库
（`GlossaryManager.build_glossary_prompt`）也只注入本批文本中出现的词条。

这带来两类问题：

1. **义项选错**：多义词在具体语境下应取 A 义，模型却按最常见的 B 义翻译。
2. **译法不统一**：同一个词在不同批次被译成不同中文，全篇术语不一致。

目标：翻译前先基于全文语境确定本文档的术语译法，再注入每个翻译批次，在不放弃
并发的条件下提升准确性与全篇一致性。

已确认的约束：

- 优先级：准确性 > 一致性，两者都要。
- 性能：可接受整体变慢 10%–20%。
- 交互：全自动，翻译前不打断用户。
- 方案：文档级术语预分析（方案 A），不做批间上下文重叠、不做顺序流式。

## 2. 总体结构

新增独立模块 `backend/translator/context.py`，职责单一：读全文抽样、请求一次模型
分析、解析出文档术语表。翻译引擎只消费其结果，不关心其内部实现。

调用位置：`BaseDocumentTranslator._collect_and_translate` 中，在得到 `translatable`
列表之后、分批之前调用一次；结果作为参数向下传给批次翻译。

数据流：

```
translators (docx/pdf/pptx/xlsx)
        │ segments（全文顺序）
        ▼
BaseDocumentTranslator._collect_and_translate
        │ translatable texts
        ▼
ContextAnalyzer.analyze(texts, source_lang, target_lang) -> DocumentContext
        │ terms（≤40 条）+ summary
        ▼
TranslationEngine.translate_batch / _translate_batch_with_retry(texts, ..., context)
        │ system prompt 追加“文档术语段”与上下文规则
        ▼
LLMClient.chat
```

## 3. 数据模型与接口

```python
@dataclass(frozen=True)
class ContextTerm:
    term: str          # 源语言词条（原文中的形式）
    translation: str   # 本文档建议译法（目标语言）
    note: str = ""     # 语境说明，可为空

@dataclass(frozen=True)
class DocumentContext:
    terms: tuple = ()  # tuple[ContextTerm, ...]，最多 40 条
    summary: str = ""  # 文档主题一句话（可选，当前不注入 prompt）
```

`ContextAnalyzer` 接口：

```python
class ContextAnalyzer:
    def __init__(self, llm: LLMClient, timeout: int = 60): ...

    def analyze(self, texts: List[str], source_lang: str,
                target_lang: str) -> DocumentContext:
        """分析文档语境，返回术语表。任何失败返回空 DocumentContext()。"""
```

`analyze` 是 never-fail 的：它不向外抛任何异常。

## 4. 触发条件与抽样

跳过条件（满足任一即跳过，不发起模型调用，零额外开销）：

- 可翻译段数 < 15，或
- 可翻译正文字符总数 < 3000。

抽样规则（预算上限 8000 字符）：

- 总字符 ≤ 8000：使用全文。
- 总字符 > 8000：取「开头 2000 字符 + 中段等距抽取 4000 字符 + 结尾 2000 字符」，
  均按段落边界切分，段落内部不截断（单段超预算时截断该段）。
- 抽样结果按原文顺序拼接，保留段落换行，便于模型理解行文关系。

## 5. 模型调用与输出协议

- 复用 `LLMClient.chat`，`temperature=0.1`、`max_tokens=1500`、`timeout=60`。
- 调用包在 `concurrency.llm_slot()` 内，与翻译请求共享模型并发配额。
- system 提示：专业翻译 + 文档语境分析角色，要求只输出多义词与专业术语，
  不收录通用词；每条给出本文档语境下的统一译法与简短语境说明。
- 输出格式（逐行）：

```
术语 => 译法 # 语境说明
```

- 解析规则：按 `=>` 切分，`#` 之后为说明；丢弃空行、格式不符行、译法为空的行；
  同一术语重复出现时保留第一条；最多保留 40 条；按出现顺序截断。
- 解析结果为空 → 视为分析失败，返回空 `DocumentContext`。

## 6. 注入与优先级

注入位置：system prompt 中现有 `INDUSTRY GLOSSARY` 段之后，追加：

```
=== DOCUMENT-SPECIFIC TERMS (with document context) ===
  源词 = 译法  （语境说明）
```

- **全表注入**：不按批次过滤。表长 ≤40 条（约 600 字符），对每批延迟影响可忽略，
  有利于强化跨批一致性。
- **优先级：人工词汇库 > 文档术语表**。合并时以源词（大小写不敏感）判重：
  对该文档文本调用 `GlossaryManager.find_relevant_entries` 得到相关词汇库条目，
  其源词已存在者，丢弃对应的自动条目（不加载全量词汇库做比对）。
- 翻译规则新增一条，置于“只输出译文”规则之前：

```
When a term has multiple meanings, choose the sense consistent with the
document-specific terms and the surrounding context. Keep the same term
translated consistently across the whole document.
```

## 7. 降级与可观测

- 预分析超时、HTTP 报错、解析失败、结果为空：`logger.warning` 记录原因，
  返回空 `DocumentContext`，翻译流程照常进行，行为与改动前完全一致。
- 进度：分析开始前回调 `progress_callback("正在分析文档上下文...", 0, 1)`；
  分析结束后进入原有“翻译”进度回调。
- 日志：记录是否触发、抽样字符数、抽取条数、耗时、是否降级。
- 统计：`_collect_and_translate` 返回值新增 `context_terms`（条数），
  仅用于日志与后续扩展，本期不新增前端展示。

## 8. 性能预算

- 额外 1 次模型调用：输入约 6–8K tokens（8000 字符抽样），输出约 600 tokens；
  本地 Qwen3.8-27B（thinking off）预计 10–25 秒。
- 每批 prompt 增加约 600 字符，单批延迟增加约 2%–5%。
- 对多页长文档整体耗时增加约 5%–15%，符合 10%–20% 的约定上限。
- 短文档（不触发）零开销。

## 9. 测试计划（TDD）

新增 `_test_context_terms.py`（项目约定：根目录 unittest，`python -m unittest`）：

1. 抽样：短文档返回全文；长文档不超过 8000 字符且保留首尾段落。
2. 解析：标准行、带语境说明、混入说明性废话、空输出、重复术语去重、超 40 条截断。
3. 降级：LLM 抛异常 / 返回空串 → `analyze` 返回空表且不抛异常。
4. 优先级：词汇库已有源词时自动条目被丢弃。
5. 注入：构造的 system prompt 同时包含词汇库段、文档术语段与上下文规则。
6. 触发阈值：段数或字符数不足时 `analyze` 不发起模型调用。
7. 集成：mock 引擎下，两个不同批次收到的 system prompt 含同一份术语表。

先写失败测试（RED），再实现（GREEN），最后回归既有套件
（`_test_ocr`、`_test_history_store`、`_test_access_control`、`_test_bilingual_docx`、
`_test_tight_block_write` 等）。

## 10. 不做的事（YAGNI）

- 不做翻译前人工确认术语表。
- 不做译后按主导译法批量替换（误改风险高）。
- 不做批间上下文重叠（方案 B）与顺序流式摘要（方案 C）。
- 不新增前端交互与展示字段。
- 不改动 PDF 双语、OCR、水印、并发控制等既有路径。

## 11. 兼容性与回滚

- `context` 参数在引擎层设为可选，默认 `None`；为空时 prompt 与现状逐字一致。
- 预分析在调用点整体降级（符合项目既定 never-fail 契约），不阻断主流程。
- 回滚方式：删除调用点一行即可恢复原行为，模块本身为独立新增文件。
