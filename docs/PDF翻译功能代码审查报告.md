# PDF 格式翻译功能 — 代码审查报告

> 审查日期：2026-08-31
> 审查范围：本次"支持 PDF 格式文档翻译"优化所涉及的全部文件更新
> 审查方式：静态代码审查（未修改任何代码）

---

## 1. 更新文件清单

| 文件 | 变更类型 | 说明 |
|------|---------|------|
| `backend/translator/pdf_translator.py` | 新增 | 基于 PyMuPDF 的 PDF 格式保留翻译器 |
| `backend/pipeline.py` | 修改 | 导入 `PdfTranslator`，注册 `.pdf` 扩展名映射，更新错误提示 |
| `frontend/app.py` | 修改 | 上传类型、文案、MIME、统计卡片、功能介绍均加入 PDF |
| `requirements.txt` | 修改 | 新增 `PyMuPDF>=1.24.0` 依赖 |

---

## 2. 总体评价

整体实现质量良好，架构上与现有 docx/pptx/xlsx 翻译器保持了高度一致：

- ✅ 正确复用了 `BaseDocumentTranslator` / `TranslationSegment` / `_collect_and_translate` 的 setter 回调模式，并发翻译、词汇库注入、术语验证等能力自动继承，无重复造轮子。
- ✅ `pipeline.py` 中 `TRANSLATOR_MAP` 注册与错误提示文案同步更新，无遗漏。
- ✅ 前端上传类型、下载 MIME（`application/pdf`）、文件类型标签、PDF 专属统计（页数/文本块）均已补齐。
- ✅ 采用 redaction 擦除 + 原位回写的策略方向正确，并考虑了中文字号自适应缩小与放不下时的降级逻辑。
- ✅ `fontname="china-ss"` 为 PyMuPDF 内置简体中文字体，已核实可用，无需额外字体文件。

但存在 **2 个高优先级问题** 和若干中低优先级问题，建议在合入生产前修复高优先级项。

---

## 3. 问题清单

### 🔴 高优先级

#### H1. 文本放不下时的重试逻辑会导致译文重复叠加
**位置**：`backend/translator/pdf_translator.py` 第 188~206 行（`_apply_translations`）

```python
rc = page.insert_textbox(rect, translated, fontsize=adjusted_size, ...)
if rc < 0:
    smaller_size = max(adjusted_size * 0.7, 5.0)
    page.insert_textbox(rect, translated, fontsize=smaller_size, ...)  # ← 重复插入
```

**问题**：PyMuPDF 的 `insert_textbox` 在文本装不下时（返回负值），**已装入的部分文本仍然会写入页面**，负值仅表示缺失部分的高度。此时代码再次调用 `insert_textbox` 插入完整译文，会导致第一次已写入的部分文本与新文本叠加，页面上出现重复文字。

**建议方向**：先用探测方式（如逐步缩小字号计算是否能放下，或先插入到临时页/使用 `get_text` 校验）确定可行字号后再一次性写入；或在重试前先清除该区域已插入的内容。

#### H2. `apply_redactions()` 默认参数可能破坏图片和图形，与"格式保留"目标矛盾
**位置**：`backend/translator/pdf_translator.py` 第 175 行

```python
page.apply_redactions()
```

**问题**：已核实当前环境 PyMuPDF 的默认参数为 `images=2, graphics=1, text=0`，即：
- `images=2`：与擦除区域重叠的图片部分会被涂白；
- `graphics=1`：完全包含在擦除矩形内的矢量图形（如表格背景色块、装饰线条）会被删除。

文本块的 bbox 经常与表格底色、图片边缘重叠，这会导致译文区域附近的图片被涂白、表格背景块被删除，与文件头部注释"图片、表格线条等保持不变"的承诺直接矛盾。

**建议方向**：显式传入 `page.apply_redactions(images=0, graphics=0)`，仅擦除文本。

---

### 🟡 中优先级

#### M1. 字号估算的注释与代码不一致，实际会低估所需行数
**位置**：`backend/translator/pdf_translator.py` 第 217~226 行（`_adjust_font_size`）

```python
# 估算中文字符宽度（约为字号的 1.0 倍）   ← 注释
chars_per_line = max(1, int(rect_width / (original_size * 0.6)))  # ← 代码用 0.6
```

**问题**：注释说中文字符宽度约为字号的 1.0 倍，代码却按 0.6 倍计算。0.6 更接近英文字符宽度，用于中文会高估每行可容纳字数 → 低估所需行数 → 字号缩小不足 → 译文溢出文本框（再叠加 H1 问题会更明显）。

#### M2. 文档句柄缺少异常保护，失败时资源泄漏
**位置**：`backend/translator/pdf_translator.py` 第 44~135 行

`doc = pymupdf.open(file_path)` 之后若解析/翻译/保存任一环节抛异常，`doc.close()` 不会执行。建议使用 `with pymupdf.open(...) as doc:` 或 `try/finally`。

#### M3. 擦除区域默认填充白色，深色背景文档会出现白块
**位置**：`backend/translator/pdf_translator.py` 第 172 行

`add_redact_annot(rect)` 未指定 `fill` 参数，默认以白色填充擦除区域。若原 PDF 为深色/彩色背景（如深色封底、彩色表格底纹），译文区域会呈现刺眼白块；若原文恰好是白色字体，回写白色文字还会不可见。建议检测背景或至少将此项列为已知限制。

#### M4. 未处理加密/受保护的 PDF
**位置**：`backend/translator/pdf_translator.py` `translate()` 入口

未检查 `doc.is_encrypted`。加密 PDF 打开后读取文本会失败或得到空内容，报错信息对用户不友好。建议在打开后判断并返回明确错误（如"文档已加密，请先解密"）。

---

### 🟢 低优先级

| # | 位置 | 问题 |
|---|------|------|
| L1 | `pdf_translator.py` 第 92~104 行 | 整个文本块只取第一个 span 的字号/颜色，混合样式块（如加粗标题+普通正文混排）会丢失样式差异；且 `spans_info` 被完整存入 `meta` 但后续从未使用，属于冗余数据 |
| L2 | `pdf_translator.py` 第 194 行 | 对齐方式固定为 `TEXT_ALIGN_LEFT`，原文居中/右对齐的文本（如页码、标题）回写后变为左对齐 |
| L3 | `pdf_translator.py` 第 197~206 行 | 第二次 `insert_textbox` 的返回值被忽略，若缩小后仍放不下，文本会被静默截断且无任何日志 |
| L4 | `pdf_translator.py` 第 88~90 行 | `if not block_bbox` 判断无效：bbox 是四元组，即使为 `(0,0,0,0)` 也是真值，该保护不会生效 |
| L5 | `frontend/app.py` 第 5 行 | 模块头部 docstring 仍写"上传 Word/PPT/Excel 文档"，未同步加入 PDF |
| L6 | `HANDOVER.md` | 交接文档未同步：PDF 仍列在"推荐的下一步开发方向（高优先级）"待办中，项目结构图也缺少 `pdf_translator.py` |

---

## 4. 修复优先级建议

1. **必须修复**：H1（译文重复叠加）、H2（图片/图形被误擦除）——两者都会直接造成输出文件可见的质量缺陷。
2. **建议尽快修复**：M1（字号估算系数）、M2（资源泄漏）。
3. **可排期处理**：M3、M4 及全部低优先级项；L5、L6 属于文档同步，随手即可补齐。

## 5. 测试建议

修复后建议用以下样本回归验证：

- 含表格（带底纹）和图片混排的 PDF → 验证 H2；
- 长段落、文本框狭小的 PDF → 验证 H1、M1，确认无重复文字、无溢出；
- 深色背景 PDF → 验证 M3；
- 加密 PDF → 验证 M4 的报错提示；
- 居中页码/标题的 PDF → 验证 L2；
- 最后与 docx/pptx/xlsx 各跑一份，确认公共链路无回归。
