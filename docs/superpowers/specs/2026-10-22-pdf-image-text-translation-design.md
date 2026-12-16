# PDF 图片内文字翻译设计

> 状态：已确认（2026-10-22 用户批准）
> 范围：仅 PDF；始终自动开启；图内原位替换

## 1. 目标

PDF 内嵌光栅图片中若含源语言文字（表格截图、示意图、标题图等），自动完成
OCR 识别 → 批量翻译 → 图内原位替换（背景色块覆盖原文 + 同位置叠写译文）；
不含文字的图片原样保留。三种输出模式（mono / bilingual / bilingual_lr）全部支持，
译文只作用于"译文侧"，原文侧保持原图。

## 2. 机制选型

**方案 A（选定）：PDF 矢量叠写**
OCR 行级文字框 → `page.draw_rect` 以该行框内图片背景色填充覆盖原文 →
复用现有 `_probe_overflow`/`_fill_block`（china-ss 缓存字体）自适应字号叠写译文。
零新增系统依赖（Tesseract 与 pytesseract 生产镜像已具备）；译文为矢量文字
（放大清晰、可选中）；双语模式天然支持"仅译文侧替换"。
代价：照片类复杂背景可见色块补丁——目标文档域为工业规格书（表格/示意图/
纯色背景为主），可接受。

**方案 B（否决）：PIL 光栅改写 + `replace_image` 换图**
需向镜像引入 CJK TTF（fonts-noto-cjk 数百 MB）、译文被光栅化、改动面大。

## 3. 数据流

### 3.1 图片收集与过滤
- 每页 `page.get_image_info(xrefs=True)` 取内嵌光栅图：页面 bbox、transform
  矩阵、xref
- 过滤极小图（图标/logo）：显示 bbox 面积 < 页面积 1.5% **且** min(宽,高) < 40pt
  → 跳过（面积与最小边同时低于阈值才判为图标）
- 全文档按 xref 去重：同一图片多页复用只 OCR 一次

### 3.2 OCR 与行分组
- `pymupdf.Pixmap(doc, xref)` 提取原图（非 RGB 色彩空间先转换），`pix.save`
  临时 PNG（pytesseract 接受路径，无需引入 PIL）
- `pytesseract.image_to_data(lang=_TESS_LANG[源语言])` 取词级框 + 置信度
- 词过滤：conf < 30 丢弃；按 (block_num, par_num, line_num) 分组为行
- 图片级守卫（命中则跳过该图、保留原样）：
  - 可见字符总数 < 2
  - CJK 字符占比 > 30%（已是中文的图，避免重复翻译）
- 行背景色于收集期预计算存入 `ln["bg"]`；unit 不持有 pixmap，写入期
  `_open_unit_pixmap` 惰性重建（内存峰值 O(单图)）

### 3.3 翻译
- 行文本并入现有引擎批量协议（`[N]` 协议、词汇库匹配、skip_numeric 与正文一致）
- 缺失编号/翻译失败的回退语义与正文一致；失败行不覆盖不写入（保留原文）

### 3.4 坐标映射
- 一期仅处理轴对齐正向图片（transform 的 b/c 非零或 a/d 非正 → 跳过保留原图），旋转/竖排特化列为非目标
- 词/行像素框经该图 `transform` 矩阵映射回页面坐标（天然兼容旋转/缩放）
- bilingual_lr 模式再经既有左/右半页映射进入右半页坐标空间

### 3.5 写入（按输出模式）
- **mono**：工作页原位，逐行 覆盖+叠写
- **bilingual（插页）**：译文页为同尺寸空白页（已核实不含图片副本）→ 先将原图
  pixmap `insert_image` 到译文页原 bbox 位置，再逐行 覆盖+叠写；原页不动
- **bilingual_lr**：右半页为空白区（左半页矢量复制含原图）→ 将原图 pixmap
  `insert_image` 到右半页映射 rect，再在其内 覆盖+叠写；左半页原图不动
- 覆盖矩形：行框四周外扩约 1pt；填充色 = 行框边框环像素 RGB 中位数
  （`Pixmap.pixel(x, y)` 采样，归一化 0~1），无需 PIL；收集期已预计算存入
  `ln["bg"]`，写入期直接取用
- 写入顺序安全：先纯探测字号可行（复用 `_probe_overflow`），可行才画覆盖矩形
  并 `_fill_block` 写入；下限字号仍不可行 → 仅弃该行（不盖不写）
- 字号上界 = 行框高 / 1.3 且封顶 14pt；下限沿用 `_MIN_FIT_FONTSIZE`

### 3.6 执行时机
- 图片环节在正文写入完成后、按页执行（保证双语副本页/右半页已构建）
- 进度回调新增阶段文案："正在识别并翻译图片文字..."
- 前端 ETA 按阶段内速率估算（多阶段 current 归零时全任务口径失真）；进度条单调不回退

### 3.7 统计
stats 新增：`image_scanned`（过过滤阈值的图数）、`image_with_text`（命中文字
且通过守卫的图数）、`image_lines_translated`（成功覆盖写入的行数）。

## 4. 错误处理

| 场景 | 行为 |
|---|---|
| pytesseract/Tesseract 缺失（本地开发环境） | 整个图片环节 warn 跳过，正文翻译不受影响 |
| 单图 OCR 异常/为空/守卫命中 | 跳过该图保留原样（呼应"没有文字保留原图片"） |
| 单行翻译缺失 | 该行不覆盖不写入 |
| 单行写入不可行（框过小） | 仅弃该行 |
| 图片提取失败（xref 损坏等） | warn 跳过该图 |

任何图片环节异常不得导致整任务失败——图片翻译是增强项，正文翻译是基本盘。

## 5. 测试

新增 `_test_image_text_translation.py`：
1. 构造含英文文字图片的 PDF（临时页 insert_textbox 渲染 → get_pixmap 存 PNG →
   嵌入目标页）：mono 模式断言译文文字存在于页文本层、原文行区域被覆盖矩形
   遮挡（覆盖矩形计数/像素抽检）
2. 无文字图片：输出中该图 xref 流哈希与输入一致（原样保留）
3. bilingual_lr：左半页无译文叠写、右半页含图片副本与译文
4. 中文图片守卫：含中文文字图片不被覆盖
5. 极小图过滤：小图标不进入 OCR（mock pytesseract 断言未被调用）
6. OCR 异常 mock：pytesseract 抛错时任务 success、图片原样
回归：既有 pdf 测试套件签名不变（含 4 个已知陈旧失败文件签名不变）。

## 6. 一期非目标

- DOCX/PPTX/XLSX 内嵌图片
- 照片级复杂背景修复（inpainting）
- 矢量图（emf/wmf）
- 前端开关（始终自动开启）
- 旋转/竖排文字特化优化
- 旋转/镜像图片的图内翻译（保留原图）

## 7. 部署影响

- Dockerfile 无需变更（tesseract-ocr + eng/deu 已在镜像）
- requirements.txt 无需变更（pytesseract 已在；像素采样用 pymupdf，不引 PIL）
- 代码烤进镜像 → 上线需 `docker compose build` + `up -d`
