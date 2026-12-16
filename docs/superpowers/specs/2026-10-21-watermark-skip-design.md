# 不翻译文件中的水印 — 设计文档

日期：2026-10-21
状态：已与用户确认设计方向，待用户复审本文件

## 1. 目标

翻译文档时**自动识别并跳过水印文字**（保留原样、不翻译、不擦除、不在双语译文页写出），
避免把水印（如样例中的灰色斜向 "Draft"）当正文翻译，在输出里产生错误或错位的译文。
同时提供**手动关键词**兜底，让用户对自动识别未覆盖的水印自行指定跳过。

## 2. 背景与实测依据

用户提供样例：`sample_request_de.pdf`（224 页，OEM-A 技术规格书）。
用 pymupdf 实测 "Draft" 水印与正文的渲染属性（扫描前 12 页，逐页完全一致）：

| 特征 | 灰色 "Draft" 水印 | 正文文字 |
|---|---|---|
| 颜色 | RGB(192,192,192) 浅灰 | RGB(0,0,0) 纯黑（全文 1298 span 无例外） |
| 字号 | 100 pt | 10–11 pt |
| 行方向 dir | (0.707, 0.707)＝旋转 45° | (1, 0)＝水平 |
| 位置 | 页面正中、独立文本块 | 正常排版 |
| 字体 | Arial | 多种 |

**关键陷阱（已排除）**：该文档每页顶部有重复出现的黑色页眉「OEM-A - Confidential -
Schutzvermerk DIN ISO 16016 …」。它同样"跨页重复"，但属**需要翻译的黑色正文**。
因此识别规则**禁止使用"跨页重复"作为信号**（会误杀页眉/页脚），只能用
**颜色 + 旋转 + 字号**——这三者在样例中把灰色 Draft 与全部黑色正文 100% 区分，零误伤。

## 3. 需求

### 功能需求
- **F1（PDF 自动识别）**：PDF 直接翻译时，自动判定水印文本块并跳过翻译。
- **F2（手动关键词，全格式）**：用户在翻译页面填写关键词，命中的文本段在
  PDF/Word/PPT/Excel 四种格式中均跳过翻译。
- **F3（保留原样）**：被跳过的水印在输出中保持原状——mono 模式不擦除、不写译文；
  bilingual 模式原文页不动、译文页不写出该块。
- **F4（可见性）**：翻译结果统计新增"已跳过 N 处水印"，供用户核对未误删正文。
- **F5（开关）**：自动识别默认开启，用户可在翻译页面关闭。

### 非功能需求
- **N1（低误伤）**：合法正文（黑色水平文字、灰色小字说明、旋转的深色表格表头）不得被跳过。
- **N2（不破坏既有）**：纯新增可选参数，默认行为在无水印文档上与现状完全一致；
  既有 PDF/Office 翻译、双语对照、OCR 回退、进度/取消、并发多任务、历史记录全部不受影响。
- **N3（无 DB 变更）**：水印选项经任务 `params` 内存闭包下传，不改 history 表结构。

## 4. 范围与分阶段

- **一期（本设计交付）**：
  - PDF 自动识别（F1）——信号已实测验证，可造合成 PDF 写测试；
  - 全格式手动关键词跳过（F2）——集中在 base 层实现，四格式统一生效；
  - 统计与开关（F4/F5）。
- **二期（待用户提供 .docx/.pptx 样例后另立设计）**：
  - Word/PPT 水印自动识别（页眉艺术字/母版形状的 `rot` 旋转属性 + run 浅灰色 + 超大字号）；
  - Excel 无原生水印，仅走手动关键词（F2 已覆盖）。

一期即使只上 PDF 自动识别，Word/PPT/Excel 也已能用关键词框立即兜底跳过水印。

## 5. 架构与数据流

新增一个轻量选项对象贯穿调用链（默认 `None`＝完全关闭，等价旧行为）：

```
前端 app.py（水印设置 UI）
  └─ params: {"skip_watermark": bool, "watermark_keywords": [str], ...}
       └─ access_ui.start_translation_task / run_translation_task
            └─ _run_translation_background：由 params 构建 WatermarkOptions
                 └─ pipeline.translate_file(..., watermark=opts)
                      └─ translator.translate(..., watermark=opts)
                           ├─ PdfTranslator：抽取阶段自动识别 + 关键词跳过
                           └─ 各 translator：_collect_and_translate 关键词跳过（通用）
```

- `WatermarkOptions`：`auto_detect: bool = True`，`keywords: tuple[str, ...] = ()`。
- 定义在 `backend/translator/base.py`（translate 签名与 `_collect_and_translate` 都引用它）。
- `translate_file` / `translate` 新增可选参数 `watermark: Optional[WatermarkOptions] = None`；
  `None` 时行为与现状逐字节一致。

## 6. 组件设计

### 6.1 WatermarkOptions（backend/translator/base.py）
- 冻结 dataclass：`auto_detect: bool = True`、`keywords: Tuple[str, ...] = ()`。
- 提供 `matches_keyword(text) -> bool`：`text`（不区分大小写）**包含**任一关键词即返回 True；
  关键词为空时恒 False。匹配语义：**整段文本包含关键词即跳过**（用户已确认）。

### 6.2 PDF 水印自动识别（backend/translator/pdf_translator.py，`_do_translate` 抽取阶段）
将现有"单遍边抽取边建段"改为**两遍**：
- **第一遍（采集特征）**：遍历每页每个文本块（`type==0`），聚合其所有非空 span：
  - `max_size`：块内最大字号；
  - `light_ratio`：浅色 span 占比（浅色＝该 span 颜色 int 转 RGB 后 `min(r,g,b) >= 128`）；
  - `rotated_ratio`：旋转 span 占比（旋转＝所在 line 的 `dir` 满足 `abs(dir[1]) > 0.05`）；
  - `block_text` / `bbox` / 首个有效 span 的 size+color / 对齐（沿用现有逻辑）。
  - 同时收集"正文候选字号"样本：`rotated_ratio < 0.5` 的块的 `max_size`，用于求中位数。
- **中位数**：`median_body_size = median(正文候选字号)`（无样本时取 12.0 兜底）。
- **第二遍（判定 + 建段）**：对每块按 §7 规则判定是否水印；
  - 命中水印：`watermark_skipped += 1`，**不建 meta、不建 segment**（原文自然保留）；
  - 未命中：按现有逻辑建 `block_meta` 与 `TranslationSegment`。
- 关键词跳过（F2）也在此阶段前置判断：`block_text` 命中关键词 → 同"命中水印"处理。
- `auto_detect=False` 时：跳过 §7 的 A/B 自动规则，仅保留关键词判断。

### 6.3 关键词跳过（通用，backend/translator/base.py `_collect_and_translate`）
- `_collect_and_translate` 新增可选参数 `watermark: Optional[WatermarkOptions] = None`。
- 构建 `translatable` 列表时，额外过滤：`watermark` 非 None 且 `watermark.matches_keyword(seg.text)`
  的段**不纳入翻译**（其 setter 不被调用 → 原文保留）。
- 这是四格式统一的关键词兜底：Word/PPT/Excel 无需各自改动即生效
  （它们的 translate 只需把 `watermark` 透传给 `_collect_and_translate`）。
- PDF 已在抽取阶段做过关键词跳过，故 PDF 的 `_collect_and_translate` 不会重复命中
  （水印块根本未建段）；即便透传也幂等无副作用。

### 6.4 各 translator.translate 签名
- `BaseDocumentTranslator.translate` 与四个子类 `translate` 均新增
  `watermark: Optional[WatermarkOptions] = None`，默认 None。
- docx/pptx/xlsx：把 `watermark` 透传给自己的 `_collect_and_translate` 调用；不做自动识别（二期）。
- pdf：如 §6.2 使用。

### 6.5 pipeline.translate_file
- 新增 `watermark: Optional[WatermarkOptions] = None`，透传给 `translator.translate(...)`。

### 6.6 access_ui 任务下传
- `_run_translation_background` 与 `run_translation_task` 两处 `translate_file(...)` 调用，
  由 `params` 构建 `WatermarkOptions(auto_detect=params.get("skip_watermark", True),
  keywords=tuple(params.get("watermark_keywords", ())))` 并传入。
- `params` 缺键时用默认（auto_detect=True、无关键词），兼容旧调用与既有测试的 params。

### 6.7 前端 UI 与统计（frontend/app.py）
- 在输出模式选择之后、"开始翻译"按钮之前，新增「水印」区（`st.expander` 或直接控件）：
  - `st.checkbox("自动跳过水印（旋转/浅色/超大文字，当前支持 PDF）", value=True, key="skip_watermark")`
    —— 仅当 `file_ext == ".pdf"` 时展示该勾选框；非 PDF 展示说明"当前格式请用下方关键词"。
  - `st.text_area("额外水印关键词（每行一个，可选，四种格式均生效）", key="watermark_keywords", height=68)`
    —— 解析：`[ln.strip() for ln in value.splitlines() if ln.strip()]`。
- 写入 `params`：`"skip_watermark": <bool>`、`"watermark_keywords": <list>`。
- 结果展示：`render_results` 中，当 `stats.get("watermark_skipped_blocks", 0) > 0` 时，
  追加一行"🚫 已跳过 N 处水印（未翻译，原样保留）"。

## 7. 检测规则精确定义（PDF 自动识别）

对每个文本块，令 `light_ratio`、`rotated_ratio`、`max_size`、`median_body_size` 如 §6.2 定义。
满足**任一**即判为水印并跳过：

- **规则 A（斜向浅色）**：`rotated_ratio >= 0.5` **且** `light_ratio >= 0.5`。
  （样例 Draft：rotated=1.0、light=1.0 → 命中。深色旋转表头 light≈0 → 不命中，保护正文。）
- **规则 B（超大浅色）**：`light_ratio >= 0.5` **且** `max_size >= max(3 × median_body_size, 40.0)`。
  （样例 Draft：100 ≥ max(3×10, 40)=40 → 命中。灰色小字说明 max_size 小 → 不命中。）

阈值依据实测：浅色门槛 `min(r,g,b) >= 128`（192 通过、0 不通过）；旋转门槛 `abs(dir_y) > 0.05`
（水平 dir_y=0 不触发、45° 的 0.707 触发）；超大门槛取"3× 正文中位字号"与"绝对 40pt"的较大者，
兼顾大文档与小文档。规则要求"浅色"为 A/B 共同前提，是低误伤的关键。

**明确不使用**的信号：跨页重复文本（会误杀页眉/页脚）、纯字号大（标题会误伤）、纯旋转（深色表头会误伤）。

## 8. 错误处理与边界

- `watermark=None`（默认）：完全跳过所有水印逻辑，行为与现状一致。
- `keywords` 为空：`matches_keyword` 恒 False，关键词跳过不生效。
- 块无任何 span 颜色/方向信息（异常结构）：`light_ratio`/`rotated_ratio` 视为 0 → 不判为水印（保守放行）。
- 全文无正文候选字号（如整页都是旋转文字）：`median_body_size` 兜底 12.0，规则 B 仍可运作。
- 扫描件 PDF：走既有 OCR 回退为 DOCX 路径，水印识别不参与（OCR 产物为普通正文），行为不变。
- 关键词大小写：统一小写比较；关键词首尾空白在解析时去除。

## 9. 测试策略（TDD）

新建 `_test_watermark_skip.py`（unittest + 合成 PDF + MockLLM，无 pytest 依赖）：
- **夹具自检**：用 pymupdf 造合成 PDF——黑色水平 10pt 正文若干块 + 灰色(192,192,192) 45° 100pt "Draft" 块；
  先断言 `get_text("dict")` 能读到该块的 `dir≈(0.707,0.707)`、颜色 min 通道≥128、size=100（确保夹具本身有效）。
- **T1 自动识别跳过**：auto_detect 开 → 翻译后统计 `watermark_skipped_blocks >= 1`；
  输出 PDF 仍含原文 "Draft"（保留）；MockLLM 收到的待译文本**不含** "Draft"（未被翻译）。
- **T2 正文不受影响**：黑色水平正文块全部正常翻译（写入译文），skipped 不含它们。
- **T3 深色旋转不误伤**：造一个黑色旋转块（如深色竖排表头）→ **不**被判为水印（仍翻译）。
- **T4 灰色小字不误伤**：造一个浅灰水平小字块（如灰色说明）→ **不**被判为水印。
- **T5 关键词跳过（PDF）**：auto_detect 关、keywords=["正文某词"] → 命中段被跳过、原文保留。
- **T6 关键词跳过（通用层）**：直接对 `_collect_and_translate` 传 watermark，断言命中段 setter 未被调用。
- **T7 默认无副作用**：watermark=None 时，对无水印 PDF 的翻译结果与统计同现状（skipped=0）。
- **回归**：跑既有 `_test_pdf_e2e`、`_test_bilingual_pdf`、`_test_batch_completeness`、`_test_pdf_fix`、
  `_test_access_control`、`_test_history_integration` 等，全绿。

验证口径（Windows PowerShell 假报 ExitCode）：以输出中的 `OK` / `Ran N tests` / `FAILED` 为准。

## 10. 影响边界

- 改动文件：`backend/translator/base.py`、`backend/translator/pdf_translator.py`、
  `backend/translator/{docx,pptx,xlsx}_translator.py`（仅签名透传）、`backend/pipeline.py`、
  `frontend/access_ui.py`（两处 translate_file 调用 + 构建 options）、`frontend/app.py`（UI + params + 统计展示）。
- 全部为**可选参数 + 默认关闭**式新增；无水印文档、旧调用、既有测试 params 均不受影响。
- 无 DB schema 变更；无 config.yaml 变更（除非二期需要阈值配置，本期阈值内置常量）。
- 生产部署：改了 backend/frontend 源码 → 需 `docker compose build` + `up -d`（代码烤进镜像）。

## 11. 非目标（YAGNI）

- 不做图片型水印处理（PDF 图片块本就 `type==1` 跳过，不翻译）。
- 不做水印"删除/擦除"（用户明确只要"不翻译、保留原样"）。
- 不做跨页重复检测（会误杀页眉，已排除）。
- 不做 Word/PPT/Excel 自动识别（二期，待样例）。
- 不做阈值/规则的用户可调 UI（本期阈值内置；如误伤再议）。
- 不做水印内容的持久化或审计。

## 12. 二期展望（非本次交付）

- 收集用户 .docx/.pptx 带水印样例，实测形状 `rot`、run 颜色、字号特征；
- 在 docx（页眉 VML/DrawingML 形状）与 pptx（母版/版式形状、占位符）各自实现自动识别；
- 阈值与规则同一期 PDF 保持"浅色 + 旋转/超大"的低误伤原则。
