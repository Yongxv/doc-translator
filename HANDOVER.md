# doc-translator 项目交接文档

> 生成时间：2026-08-14  
> 项目路径：`c:\Users\huye\Documents\qoder\doc-translator`  
> 用途：Word / PPT / Excel / PDF 文档批量翻译，保留原始格式，注入车灯行业行业术语库。

---

## 1. 项目简介

`doc-translator` 是某公司业务部门用于翻译国外客户需求文件的 Web 工具。基于本地大模型 + 本公司翻译词汇库（5806 条中英日术语）工作，支持三种模型源：

| 模型 | 类型 | 说明 |
|------|------|------|
| Qwen 3.5-35B | 本地 | 默认推荐，速度快（约 5 倍于 gpt120），无推理泄漏 |
| gpt120 (GPT-OSS-120B) | 本地 | 备用推理模型，慢且容易把思考过程输出到译文 |
| Qwen-MT-Lite | 在线 API | 阿里云 DashScope 翻译模型，速度快质量好，但文档内容会外传 |

---

## 2. 快速启动

```bash
# 1. 进入项目目录
#    注意：必须在项目根目录启动（Streamlit 按工作目录加载 .streamlit/config.toml，
#    否则 1GB 上传限制会静默回落到默认 200MB；run.py 已显式 cwd 到项目根）
cd doc-translator

# 2. 安装依赖
pip install -r requirements.txt

# 3. 启动 Web 界面
python run.py
# 或直接用 streamlit（须在项目根目录执行）
streamlit run frontend/app.py --server.port 8502 --server.headless true
```

访问地址：`http://localhost:8502`

---

## 3. 项目结构

```
doc-translator/
├── backend/
│   ├── config.py              # 配置管理（YAML + dataclass）
│   ├── pipeline.py            # 翻译流水线编排
│   ├── model/
│   │   └── llm.py             # OpenAI-compatible LLM 客户端（支持 HTTPS）
│   ├── glossary/
│   │   └── loader.py          # 词汇库加载、匹配、停用词过滤、译后验证
│   └── translator/
│       ├── base.py             # 翻译引擎：并发批量翻译、prompt、解析、清理
│       ├── docx_translator.py # Word 文档翻译
│       ├── pptx_translator.py # PPT 文档翻译
│       ├── xlsx_translator.py # Excel 文档翻译
│       └── pdf_translator.py  # PDF 文档翻译
├── frontend/
│   └── app.py                 # Streamlit Web 界面
├── tests/                     # 回归测试脚本（_test_*.py，须从项目根目录运行）
├── scripts/                   # 一次性工具/评测脚本（词汇库导出、TOC 检查、评测模板等）
├── docs/                      # 设计文档、代码审查报告、部署手册、汇报材料
├── samples/                   # 样例输入/产出文档（PDF/DOCX/XLSX/PPTX）
├── screenshots/               # 界面截图（调试产物，已被 .gitignore 忽略）
├── archives/                  # 历史 .bak 备份归档（不纳入版本库）
├── logs/                      # 诊断日志（已被 .gitignore 忽略）
├── data/
│   └── glossary.xlsx     # 5806 条术语（中英日）
├── .streamlit/
│   └── config.toml            # Streamlit 服务配置（上传/消息上限 1GB）
├── config.yaml                # 主配置文件
├── requirements.txt           # Python 依赖
├── run.py                     # 一键启动入口（强制项目根为工作目录）
└── HANDOVER.md                # 本交接文档
```

> 说明：`tests/`、`scripts/` 内的脚本均通过 `Path(__file__).parent.parent` 定位项目根目录；
> 含相对路径（如 `翻译结果对比/`、`data/`）的脚本需在项目根目录下运行。

---

## 4. 核心代码说明

### 4.1 翻译引擎 `backend/translator/base.py`

- `TranslationEngine`：核心翻译类。
- 并发批量翻译：`ThreadPoolExecutor(max_workers=4)` 同时提交多个批次。
- 默认批次大小：25 段（可在 UI 或 `config.yaml` 调整）。
- 单段超时：90 秒；失败自动拆半重试，最终单段兜底保留原文。
- Prompt：英文 system prompt + `[N]` 编号示例格式，要求模型只输出编号翻译。
- 输出清理：7 层清理函数，去除 `[N]` 标记、推理分隔符、前缀、引号、原文重复、括号注释、英文推理句。
- 术语注入：每批根据原文自动匹配相关术语，注入 prompt。
- 译后验证：抽样最多 100 段，30 秒超时，统计术语覆盖率。

### 4.2 LLM 客户端 `backend/model/llm.py`

- 使用标准库 `http.client`（非 httpx），避免 Istio 网关 HTTP/2 兼容问题。
- 支持 HTTP 和 HTTPS。
- 支持 `supports_system_role=False`：Qwen-MT 不支持 system 角色，会自动把 system 内容合并到 user 消息。
- 兼容 reasoning 模型：`content` 为空时读取 `reasoning_content`。

### 4.3 词汇库 `backend/glossary/loader.py`

- `GlossaryManager`：加载 Excel，构建多语言索引。
- 停用词过滤：120+ 常见英文词（and/for/must 等）不会注入 prompt，避免噪声。
- 复合词优先：多词术语排在前面，优先匹配。
- 译后验证：`verify_translations()` 检查译文是否包含目标语言标准术语。

### 4.4 配置 `backend/config.py` + `config.yaml`

配置字段：

```yaml
model_mode: "local"          # "local" | "api"
api_model_choice: "openai"   # "openai" | "qwen_mt_lite"
local_model_choice: "qwen35" # "qwen35" | "gpt120"

local:
  llm:           # Qwen 3.5-35B
  llm_120b:      # gpt120

api:
  llm:           # OpenAI 兼容 / 自定义
  qwen_mt_lite:  # DashScope 预设

translation:
  glossary_file: "data/glossary.xlsx"
  batch_size: 25
  max_segment_chars: 2000
  timeout: 90
  skip_numeric: true
  max_workers: 4
```

---

## 5. 当前已完成功能

- [x] Word / PPT / Excel / PDF 文档翻译并保留格式，支持双语对照输出
- [x] 本地 Qwen 3.5-35B 和 gpt120 模型支持
- [x] 在线 Qwen-MT-Lite API 支持（需 UI 粘贴 Key）
- [x] 5806 条术语库注入 + 停用词过滤 + 覆盖率验证
- [x] 并发批量翻译（4 workers，25 段/批）
- [x] 推理内容泄漏清理
- [x] 进度条、时间估算、术语覆盖率展示
- [x] 模型连接测试

---

## 6. 已知问题与注意事项

1. **在线 API 数据安全**  
   Qwen-MT-Lite 会把文档内容发送到阿里云 DashScope。如果翻译客户保密文件，必须使用本地模型。

2. **API Key 未持久化**  
   前端输入的 Key 只存在 Streamlit 会话内存中，服务重启后需重新粘贴。

3. **术语验证是抽样**  
   大文档只验证最多 100 段，避免阻塞主线程。覆盖率数字是估算值。

4. **gpt120 推理模型**  
   输出中可能残留思考过程，已加 7 层清理但仍可能不完美。默认已切换到 Qwen 3.5-35B。

5. **Streamlit 端口**  
   固定 8502。如需修改，改 `run.py` 或启动命令。

6. **大文件内存风险（上传上限 1GB）**  
   上传限制已扩容到 1GB（`.streamlit/config.toml`，须从项目根目录启动才生效）。上传采用分块落盘避免了双重拷贝，但 Streamlit 缓存 + 文档解析库的内存放大仍在：1GB 的 xlsx 解压后可能占用数 GB 内存。建议服务器内存 ≥8GB，并避免多用户同时翻译超大文件；输出超过 200MB 时页面不提供浏览器下载，改为提示从服务器路径获取。

---

## 7. 推荐的下一步开发方向

以下是同事接手后可能继续做的事情，按优先级排序：

### 高优先级
- [x] **PDF 支持**：已实现，基于 PyMuPDF redaction API，保留图片/图形，支持中文字号自适应。
  - 译文写入统一走 `TextWriter.fill_textbox`（探测与写入口径一致），放不下时二分缩小字号（下限 4pt），仍放不下则部分写入并计入 `overflow_blocks`。
  - 多行文本块（表格行、多行段落）在批量翻译 prompt 中会单行化，避免破坏 `[N]` 编号协议导致译文丢失。
  - 双重兜底：LLM 解析失败的段落回退原文；译文为空的块不擦除原文（`skipped_empty_blocks` 统计）。
  - 扫描件/图片型 PDF 会报错并提示先用 OCR，不会“翻译成功但内容没变”。
- [x] **双语对照输出**：四种格式均支持“原文在上、译文在下”对照模式（UI 可选，默认纯译文）。经过一轮代码审查优化（合并单元格去重、引用清理、视觉区分、动态行高、密集块退化策略）。
  - Word/PPT：原段落后插入同样式译文段落（深拷贝 XML，格式 100% 保留）；译文统一灰色（RGB 0x666666）与原文区分，段前留 2pt 间距；合并单元格按 XML 节点去重，译文只插入一次；深拷贝时移除编号/书签/项目符号引用（numPr/bookmark/buChar），避免重复编号和 Word 修复警告。
  - Excel：单元格内 CellRichText 富文本“原文\n灰色译文”，行高按译文长度动态估算（全角字符按 2 半角宽度计），未显式设置列宽时按默认 8.43 估算（openpyxl 索引访问未设置列会返回误导性默认 13）。
  - PDF：不擦除原文，译文写入原文本块下方间隙（统一灰色）；无下方间隙的密集块（密集表格/多栏）退化为替换模式——擦除原文后原位写入译文（沿用原字色，mono 同款字号降级链），计入 `bilingual_fallback_blocks` 统计，前端展示提示；间隙写入统一在所有擦除之后，避免误删。
  - 调用方式：`translate(..., output_mode="bilingual")`，默认 `"mono"` 与旧行为一致。
- [ ] **术语覆盖率优化**：当前 90% 左右，剩余 10% 多为同义词差异。可优化验证逻辑，允许同义词算命中。
- [ ] **翻译质量人工反馈**：允许用户在 UI 上标记某段翻译不好，收集 bad case。

### 中优先级
- [ ] **自动语言检测**：上传后自动判断源语言，减少用户选择。
- [ ] **术语库维护界面**：在 Web 上增删改术语，不需要改 Excel。
- [ ] **翻译记忆**：把已翻译过的句子缓存，相同原文直接复用。

### 低优先级
- [ ] **命令行模式完善**：`run.py translate <file>` 当前只启动 Web，可补全 CLI。
- [ ] **多文件批量上传**：一次翻译多个文档。
- [ ] **导出术语对照表**：生成翻译过程中实际使用的术语清单。

---

## 8. 环境要求

- Python >= 3.10
- 可访问内网本地模型（如使用本地模式）
- 如需在线 API：网络可访问 `https://dashscope.aliyuncs.com`

---

## 9. 关键命令速查

```bash
# 启动服务
streamlit run frontend/app.py --server.port 8502 --server.headless true

# 测试配置加载
python -c "from backend.config import load_config; print(load_config().active_llm)"

# 测试 LLM 连接
python -c "
from backend.config import load_config
from backend.pipeline import TranslationPipeline
cfg = load_config()
pipeline = TranslationPipeline(cfg)
print(pipeline.test_llm_connection())
"
```

---

## 10. 联系方式 / 上下文

- 原始需求：业务部门需要翻译国外客户发来的外文需求文件，要求中文直接替换、保留格式、术语统一。
- 近期关键修改：并发批量翻译优化、Qwen-MT-Lite 在线 API 接入、术语验证性能修复。
