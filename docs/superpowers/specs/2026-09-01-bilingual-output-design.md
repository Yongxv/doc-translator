# 双语对照输出功能设计

日期：2026-09-01
状态：已获用户批准的设计

## 1. 需求

使用者希望输出的翻译结果为中外文对照模式的文档：**外文在上、中文在下**。

确认的需求边界：
- 覆盖全部四种格式：Word / PPT / Excel / PDF
- UI 增加输出模式选项（纯译文 / 双语对照），**默认纯译文**，现有行为不变
- 对照顺序通用化为"**原文在上、译文在下**"（英→中即为外文上中文下；中→英/中→日时语义对称）
- PDF 对照方案：保留原版式，译文写入原文本块下方间隙，字号自适应缩小
- 两个已确认的默认决策：PDF 译文颜色沿用原文字色；对照顺序固定为原文上/译文下

## 2. 方案选型

采用 **方案 1：output_mode 参数贯穿链路**。

`translate()` 增加 `output_mode: str = "mono"` 关键字参数（默认值保证现有调用零改动），从 UI → `Pipeline.translate_file()` → 各翻译器传递。翻译逻辑（`_collect_and_translate`）与输出模式解耦，模式只影响写入策略（setter 一侧）。

已否决的备选：
- setter 装饰器包装：无法覆盖 PDF"跳过 redaction"这一发生在 setter 调用之前的差异点
- 每格式独立 Bilingual 子类：收集/翻译/保存逻辑约 80% 重复，维护成本高

## 3. 架构与数据流

```
UI (app.py)
  └─ output_mode ∈ {"mono", "bilingual"}
       ▼
Pipeline.translate_file(..., output_mode)
       ▼
DocxTranslator / PptxTranslator / XlsxTranslator / PdfTranslator
  .translate(..., output_mode="mono" 默认)
       ▼
模式分支仅影响写入侧：
  mono      → 现有 setter（替换文本）
  bilingual → 对照 setter（保留原文 + 追加译文）
```

## 4. 各格式写入策略

### 4.1 Word（docx_translator.py）

mono：现状不变（译文写入第一个 run，清除其余 run）。

bilingual setter：
1. `copy.deepcopy(para._p)` 深拷贝原段落 XML
2. `para._p.addnext(new_p)` 插入到原段落之后
3. 通过 python-docx Paragraph 包装新元素，译文写入第一个 run、清除其余 run（与现有 `_set_paragraph_text` 同策略）
4. 样式（字体/字号/颜色/对齐/缩进/项目符号）随 XML 深拷贝 100% 保留

覆盖范围：正文段落、表格单元格段落、页眉/页脚段落（三处收集点共用同一对照 setter）。

### 4.2 PPT（pptx_translator.py）

与 Word 同型：`deepcopy(para._p)` + `addnext` 插入译文段落。覆盖文本框、表格单元格、组合图形（递归收集点共用同一 setter）。

### 4.3 Excel（xlsx_translator.py）

bilingual setter：
1. `cell.value = f"{原文}\n{译文}"`
2. `cell.alignment` 补充开启 `wrap_text=True`（在原 Alignment 基础上覆盖该属性，其余对齐属性保留；原对象为 None 时新建）
3. 固定行高（`row_dimensions[r].height` 非空）时行高 ×1.6（双行文本 + 余量）；自动行高（height 为 None）不干预
4. 译文==原文时按通用规则跳过追加（见第 6 节）

### 4.4 PDF（pdf_translator.py）

mono：现状不变（redaction 擦除原文 + `_write_translation` 原位写入）。

bilingual 流程（`_apply_translations` 内分支）：
1. **跳过 redaction**——原文与图片/图形零改动（对照模式天然规避 redaction 风险）
2. 每页先收集**全量块 bbox**（`get_text("dict")` 的文本块 + 图片块，含未翻译块），构建遮挡图
3. 对每个待译块计算下方可用区域：
   - `目标区域 = Rect(x0, 块底 y1 + 1pt, x1, 可用底部)`
   - 可用底部 = 与该块水平投影 `[x0, x1]` 有重叠的**最近下方块**的 y0 − 2pt 间距；无下方遮挡块则取页底 margin（page.rect.y1 − 36pt）
4. 译文写入该区域：**复用现有 `_write_translation` 降级链**（估算字号上界 → fill_textbox 实测 → 二分缩小 → 4pt 下限部分写入），间距小的表格区域字号自动缩小，间距大的区域正常字号
5. 字号上界仍受 `min(原字号, 估算值)` 约束；颜色沿用原文字色
6. 译文为空的块直接跳过（原文已保留，无内容丢失风险）
7. 区域高度不足导致部分写入时，计入 `overflow_blocks` 并记 warning（与 mono 同口径）

## 5. UI 变更（app.py）

- 语言选择下方新增单选组"输出模式"：
  - `📄 纯译文（默认）`
  - `🔁 双语对照（原文在上 · 译文在下）`
- 选中对照时输出文件名后缀改为 `_bilingual`：`{stem}_translated_bilingual{ext}`
- `render_results` 无需改动（stats 字段两模式同构）

## 6. 通用规则与错误处理

通用规则（适用于全部四种格式）：
- **译文 == 原文时跳过追加**（LLM 判定无需翻译的数字/编码/专名），避免对照文档中出现重复两遍的内容

错误处理：
- 译文为空/翻译失败（bilingual）：各格式均为"保留原文、跳过写入"，无内容丢失风险（比 mono 更安全）
- 兼底链（prompt 单行化、空译文回退原文）在两种模式下同样生效
- PDF 间隙不足：字号降至 4pt 后部分写入，overflow_blocks 统计 + warning 日志
- 未知异常：维持各翻译器现有异常上抛路径（pipeline 统一捕获返回 error）

## 7. 测试计划

| 测试脚本 | 验证点 |
|---|---|
| `_test_bilingual_docx.py` | 段落数×2（原+译交替）、原文保留、译文紧跟其后、样式一致、mono 默认回归 |
| `_test_bilingual_pptx.py` | 文本框/表格段落成对、原文保留、样式一致 |
| `_test_bilingual_xlsx.py` | 单元格=`原文\n译文`、wrap_text 开启、固定行高放大、数字单元格不重复 |
| `_test_bilingual_pdf.py` | 原文（英文）保留不擦除、译文（中文）写入下方间隙、译文块与下方原块不重叠、表格场景字号缩小 |
| 回归：现有 `_test_pdf_fix/extra/e2e.py` | mono 默认行为不变，全 PASS |

## 8. 兼容性

- `translate(..., output_mode="mono")` 默认值：现有调用（run.py CLI、pipeline、全部现有测试）零改动
- `Pipeline.translate_file(..., output_mode)` 同样带默认值
- stats 字段结构两模式一致，app.py 渲染层无感知
