# PDF 格式翻译功能 — 复审报告（第二轮）

> 审查日期：2026-08-31
> 审查性质：针对第一轮审查问题的修复验证 + 修复代码的新增问题排查
> 审查方式：静态代码审查（未修改任何代码），关键 API 行为已对照当前环境 PyMuPDF 源码核实

---

## 1. 复审结论

**第一轮提出的 12 个问题已全部得到处理，其中 2 个高优先级问题修复方案正确有效。** 修复整体质量较高，`try/finally` 资源保护、加密检测、文档同步等均落实到位。

但新修复的代码（字号二分探测、对齐推断、背景色检测）引入了 **2 个中优先级新问题** 和若干低优先级问题，建议处理 N1 后再发布。

---

## 2. 第一轮问题修复核验

| # | 问题 | 状态 | 核验说明 |
|---|------|------|---------|
| H1 | 文本放不下时重试导致译文重复叠加 | ✅ 已修复 | 改为 `_find_fit_fontsize` 二分探测 + 一次性 `insert_textbox`，不再有二次插入。探测用 `TextWriter.fill_textbox`（已核实其返回未写入行元组，空即全部容纳；`warn` 默认 None 不抛异常；起始位置越界的 `ValueError` 被探测函数捕获并保守返回 False），方案正确 |
| H2 | `apply_redactions()` 默认参数破坏图片/图形 | ✅ 已修复 | 已显式传入 `images=0, graphics=0`（pdf_translator.py 第 233 行），仅擦除文字 |
| M1 | 字号估算系数 0.6 与注释不符 | ✅ 已修复 | 提取模块常量 `_ZH_CHAR_WIDTH_RATIO = 1.0`、`_LINE_SPACING_RATIO = 1.2`，注释与代码一致 |
| M2 | 文档句柄缺少异常保护 | ✅ 已修复 | `translate()` 拆分为外壳 + `_do_translate`，`try/finally` 保证 `doc.close()` |
| M3 | 擦除区域默认白填充 | ✅ 已修复（近似方案） | 新增 `_detect_bg_color` 以区域平均色作为 redaction 填充色，失败回退白色；文件头已如实记录该限制 |
| M4 | 未处理加密 PDF | ✅ 已修复 | 打开后检查 `doc.is_encrypted`，抛出带明确指引的 `ValueError`；pipeline 层会捕获并展示给用户 |
| L1 | 冗余 `spans_info` | ✅ 已修复 | 已移除，仅保留首个有效 span 的字号/颜色 |
| L2 | 对齐方式固定左对齐 | ✅ 已处理 | 新增基于首行 bbox 与块 bbox 左右间隙的对齐推断，回写时传入 `align` |
| L3 | 二次插入返回值被忽略 | ✅ 已修复 | 溢出时记录 warning 日志（页码、字号、溢出量） |
| L4 | `if not block_bbox` 判断无效 | ✅ 已修复 | 改为长度校验 + `is_empty` / `is_infinite` 过滤零面积区域 |
| L5 | app.py docstring 未提 PDF | ✅ 已修复 | 第 5 行已更新为 "Word/PPT/Excel/PDF" |
| L6 | HANDOVER.md 未同步 | ✅ 已修复 | 项目结构图、已完成功能、下一步待办三处均已同步 |

---

## 3. 新引入的问题

### 🟡 中优先级

#### N1. `_find_fit_fontsize` 可能返回大于原始字号的结果，或跳过验证直接返回
**位置**：`backend/translator/pdf_translator.py` 第 264~295 行

```python
estimated = self._estimate_fontsize(text, original_size, rect)
if estimated >= original_size:
    return original_size          # ① 未经实测验证即返回
lo, hi = 5.0, original_size       # ② 上界未封顶到 original_size
```

两个隐患：

1. **分支①**：`_estimate_fontsize` 是粗略启发式（按字符数均分估算），当它判断"放得下"时直接返回原始字号，**没有经过 `fill_textbox` 实测**。但估算的行高系数（1.2）与实际排版行高（`fill_textbox` 中为 `asc - dsc`，已核实约 1.32 倍字号）不一致，估算偏乐观，实际仍可能溢出。
2. **分支②**：二分上界是 `original_size`，但当 `estimated < original_size` 时，`estimated` 本身可能大于真实可容纳字号，二分区间起点偏高，最终返回值**可能超过原始字号**——译文反而比原文字体更大，破坏版式。

**建议方向**：二分区间的上界用 `min(original_size, estimated)`；且即使估算认为放得下，也应用 `_textbox_fits(rect, text, original_size, align)` 实测一次再返回。

#### N2. 对齐推断会把"两端对齐"文本误判为"居中"
**位置**：`backend/translator/pdf_translator.py` 第 115~130 行

```python
if abs(left_gap - right_gap) < 2:
    block_align = pymupdf.TEXT_ALIGN_CENTER
```

**问题**：两端对齐（justify）的多行段落，其块 bbox 通常紧贴文本外沿，首行左右间隙都接近 0，满足 `|left_gap - right_gap| < 2`，会被判定为居中对齐。正文两端对齐是文档（尤其英文文档）中最常见的排版，误判面可能不小——译后整段变成居中对齐，视觉上明显异常。

**建议方向**：仅对单行块（`len(lines) == 1`）启用居中/右对齐推断；多行块默认左对齐（或进一步实现 justify）。

---

### 🟢 低优先级

| # | 位置 | 问题 |
|---|------|------|
| N3 | `_textbox_fits` 第 310 行 | `pymupdf.Font("china-ss")` 在每次探测时新建。每个文本块最多 8 次二分迭代，大文档（数百块）会创建数千个字体对象。建议提升为模块级缓存的单例 |
| N4 | `_detect_bg_color` 第 344~361 行 | 采样发生在擦除**之前**，1×1 平均色会混入原文文字像素，填充色偏向文字颜色；文字密集的大块区域会更明显。属近似方案的固有局限，建议在文件头"已知限制"中补一句 |
| N5 | `_textbox_fits` 与 `insert_textbox` 的行高口径差异 | 已核实 `fill_textbox` 行高取 `asc - dsc`（≈1.32×字号），而 `insert_textbox`（Shape 实现）行高口径略有差异，探测结果可能偏乐观。当前已有 `rc < 0` 的 warning 日志兜底，可接受，但建议日志中补充块位置信息以便定位 |
| N6 | 对齐推断第 123 行 | 仅用首行 bbox 推断整块对齐，首行缩进的段落（中文文档常见首行缩进 2 字符）可能被误判为右对齐倾向，与 N2 同源 |

---

## 4. 修复优先级建议

1. **建议修复后发布**：N1（字号可能超原始值 / 未实测即返回）、N2（两端对齐误判为居中）——两者都会造成可见的版式缺陷，且 N2 命中概率较高。
2. **可排期处理**：N3~N6，均为体验或性能层面的优化。

## 5. 回归测试建议

在第一轮测试样本基础上，针对本轮修复补充：

- **两端对齐的英文正文 PDF** → 验证 N2，确认译后不变成居中；
- **首行缩进的中文段落 PDF** → 验证 N6；
- **狭小文本框 + 长译文** → 验证 N1，确认输出字号不超过原始字号、无溢出叠加；
- **单行居中标题 / 右对齐页码** → 确认 L2 修复生效；
- **深色背景 + 加密文档** → 确认 M3、M4 表现符合预期；
- docx/pptx/xlsx 各跑一份，确认公共链路无回归。
