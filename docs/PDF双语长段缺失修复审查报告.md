# PDF 双语对照长段译文缺失修复 — 代码审查报告

> 审查时间：2026-09-18  
> 审查范围：`backend/translator/pdf_translator.py`  
> 审查模式：只读审查，不修改代码

---

## 1. 问题背景

在 PDF 双语对照 + 直接翻译模式下，长段英文原文的中文译文出现整段缺失。

### 根因分析

长段英文（如多行技术规格段落）翻译后中文译文可能达数千字符。旧代码在探测间隙是否可容纳译文时，直接对**完整译文**调用 `fill_textbox` 排版探测：

1. 间隙区域通常很小（仅原文本块下方几行空间），数千字符的完整排版探测极慢；
2. 探测失败后，旧代码没有"续页"降级路径——译文被**静默丢弃**；
3. 或探测通过但实际写入溢出，译文仅写入前几行，其余丢失。

### 修复方案

引入**两阶段探测 + 译文续页**机制：

| 阶段 | 做法 | 目的 |
|------|------|------|
| 前缀快探 | 先用译文前 512 字符探测间隙 | 快速排除"间隙太小"的情况，避免对数千字符反复排版 |
| 全文精探 | 前缀通过后才探测完整译文 | 确认全文是否可容纳 |
| 续页写入 | 间隙不足时，整段译文写入原页后的新增页面 | 保证译文零丢失 |

---

## 2. 修复正确性评估

### 2.1 两阶段探测逻辑（[pdf_translator.py#L408-L416](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L408-L416)）

```python
fit_size = self._probe_fit_size(page, layout_rect, translated[:512], upper, align)
if fit_size is not None and len(translated) > 512:
    fit_size = self._probe_fit_size(page, layout_rect, translated, upper, align)
if fit_size is None:
    continuations[index] = meta
```

**评估：✅ 正确**

| 场景 | 前缀探测结果 | 全文探测 | 最终决策 |
|------|------------|---------|---------|
| 译文 ≤ 512 字符，间隙够 | 通过 | 跳过（`len > 512` 为 False） | 间隙写入 ✅ |
| 译文 > 512 字符，间隙够 | 通过 | 通过 | 间隙写入 ✅ |
| 译文 > 512 字符，前缀通过但全文放不下 | 通过 | None | 续页 ✅ |
| 译文任意长度，间隙太小 | None | 跳过 | 续页 ✅ |

四种场景的决策路径均正确，无遗漏。

### 2.2 续页分页算法（[pdf_translator.py#L442-L487](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L442-L487)）

采用**指数扩张 + 二分搜索**混合策略确定每页可容纳的字符数：

```
1. 从 512 字符开始，指数倍增（512 → 1024 → 2048 → ...）直到放不下
2. 在 [lo, hi] 区间二分搜索精确截断点
3. 尝试在空格/换行处断行，避免单词被截断
```

**评估：✅ 算法正确且高效**

- 指数搜索 O(log n) 次探测即可定位上界，二分搜索再 O(log n) 次精确定位
- 对 5000 字符的译文，最多约 26 次 `fill_textbox` 调用（远优于线性扫描的 5000 次）
- 断行逻辑 `boundary >= cut // 2` 确保不在页面前半部分断行（避免浪费空间）

### 2.3 续页页面结构（[pdf_translator.py#L454-L460](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L454-L460)）

每个续页包含：
- 页眉：`原第 N 页 · 第 M 段 · 译文续页 K`（可追溯来源）
- 原文摘要：前 80 字符（便于对照）
- 译文正文：10pt 灰色字体

**评估：✅ 结构合理**，用户可从续页页眉追溯到原文位置。

### 2.4 倒序插页（[pdf_translator.py#L317](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L317)）

```python
for page_idx in sorted(pages_to_process, reverse=True):
```

**评估：✅ 正确** — 倒序处理确保在原页后插入续页时，尚未处理的原页索引不被打乱。

---

## 3. 发现的问题

### H1（高）：续页写入异常未捕获

[pdf_translator.py#L475-L476](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L475-L476)：

```python
if lo == 0:
    raise ValueError(f"...译文续页无法排版")
```

此异常在 `_write_continuation_pages` 中抛出，调用处 [L436](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L436) 无 try-except 包裹。如果某页在 10pt 下连 1 个字符都放不下（极端小页面或异常 PDF），异常会传播到 `_apply_translations`，导致**整个翻译失败**。

**影响**：一个块的续页失败会导致整份文档翻译崩溃。

**建议**：在 L436 包裹 try-except，失败时将译文以纯文本形式写入页面或记录到日志后跳过。

### H2（高）：HANDOVER.md 描述与实现不一致

[HANDOVER.md#L176](file:///c:/Users/当前用户/Desktop/doc-translator/HANDOVER.md#L176) 仍描述：

> 无下方间隙的密集块退化为替换模式——擦除原文后原位写入译文……计入 `bilingual_fallback_blocks` 统计

但实际代码已改为**续页机制**，`bilingual_fallback` 始终为 0（[L293](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L293)、[L370](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L370)）。运维人员按旧文档排查会被误导。

**建议**：更新 HANDOVER.md，将"退化为替换模式"改为"整段移入译文续页"。

### M1（中）：续页尺寸硬编码为 A4

[pdf_translator.py#L452](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L452)：

```python
body = pymupdf.Rect(40, 115, 555, 787)   # A4 正文区域
page = doc.new_page(pno=insert_at + added, width=595, height=842)  # A4
```

若原文档是 Letter（612×792）或自定义尺寸，续页与原页视觉不一致。

**建议**：使用 `doc[page_idx].rect` 动态获取原页尺寸，按比例计算正文区域。

### M2（中）：`written` 统计语义模糊

[pdf_translator.py#L439](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L439)：

```python
written += 1  # 续页写入也算 written
```

`written` 混合了"间隙写入"和"续页写入"两种情况。虽然 `continuation_blocks` 单独报告了续页数量，但前端展示的"已写入"包含两者，用户无法区分"在原页看到译文"和"需要翻到续页才能看到译文"。

**建议**：`written` 仅统计间隙写入数，续页数单独由 `continuation_blocks` 体现，前端展示时区分。

### M3（中）：二分搜索的探测与写入分离导致重复排版

续页分页算法中，二分搜索阶段每次调用 `_fill_block(color=None)` 做纯排版探测，最终确定截断点后再调用一次 `_fill_block(color=...)` 实际写入。最后一次探测和写入对**同一段文本**排版了两次。

**影响**：对 5000+ 字符的译文，多一次完整排版（约 50-100ms），性能影响轻微。

### L1（低）：断行仅考虑空格和换行

[pdf_translator.py#L481](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L481)：

```python
boundary = max(prefix.rfind("\n"), prefix.rfind(" "))
```

中文译文无空格分词，`rfind(" ")` 几乎总返回 -1，断行退化为任意字符位置截断。不影响正确性（PyMuPDF 会在页面边界自动换行），仅影响视觉美观。

### L2（低）：续页字号固定 10pt

[pdf_translator.py#L451](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L451)：`fontsize = 10.0`

若原文档正文为 8pt 或 12pt，续页的 10pt 视觉比例不协调。建议使用原文块字号或原文档中位数字号。

### L3（低）：模块文档字符串未更新

[pdf_translator.py#L29-L30](file:///c:/Users/当前用户/Desktop/doc-translator/backend/translator/pdf_translator.py#L29-L30) 仍描述：

> 双语模式改为完整译文续页，续页使用 10pt 字号。

此描述已正确反映新实现，但与 HANDOVER.md 不一致，应同步更新 HANDOVER.md。

---

## 4. 审查结论

| 维度 | 评价 |
|------|------|
| 修复正确性 | ✅ 两阶段探测 + 续页机制完整覆盖所有场景，长段译文不再丢失 |
| 算法质量 | ✅ 指数+二分搜索高效，时间复杂度 O(log²n) |
| 异常处理 | ⚠️ 续页写入异常未捕获（H1），可能导致整份翻译崩溃 |
| 文档同步 | ❌ HANDOVER.md 仍描述旧的"替换模式"（H2） |
| 统计准确性 | ⚠️ `written` 语义模糊（M2），`bilingual_fallback` 始终为 0 |

**总评**：修复方案设计合理，核心逻辑正确，长段译文缺失问题已解决。建议优先处理 H1（续页异常未捕获）和 H2（文档同步），其余为体验/优化项。
