# doc-translator

面向**企业内部业务场景**的批量文档翻译 Web 工具：基于 **Streamlit** 构建界面，通过 **OpenAI 兼容接口**接入本地或在线大模型，翻译 Word / PPT / Excel / PDF 时保留原始排版，支持术语库注入、双语对照输出，并与**飞书工作台**联动（登录鉴权、任务数据同步到多维表格）。

> 本仓库为脱敏后的代码版本：不含公司名称、内网地址、飞书租户/应用标识与人员信息，相关配置均以占位符给出。

## 功能特性

- **多格式翻译**：Word（.docx）、PPT（.pptx）、Excel（.xlsx）、PDF（.pdf），保留原有版式与图片
- **双语对照**：可选「原文在上、译文在下」对照模式，译文以灰色区分
- **术语库注入**：加载多语言 Excel 术语表，按批次自动匹配相关术语；停用词过滤、译后术语覆盖率校验
- **并发批量翻译**：分段批量提交、线程池并发；进度条、耗时估算、覆盖率展示
- **多模型源**：本地大模型（OpenAI 兼容）或在线翻译 API；支持不识别 system 角色的模型、reasoning 模型取值兼容
- **稳健兜底**：失败批次自动拆半重试，最终单段保留原文；推理内容多层清理；提供模型连接自测
- **飞书联动**：飞书应用 OAuth 登录、租户白名单与管理员鉴权；可选把用户活跃和翻译任务明细同步到飞书多维表格

## 技术栈

- Python ≥ 3.10
- Web：Streamlit；认证/下载服务 Starlette + Uvicorn
- 文档处理：python-docx、python-pptx、openpyxl、PyMuPDF、lxml；扫描件 OCR 走 Tesseract（需系统另装引擎与语言包）
- LLM 通信：Python 标准库 `http.client`（OpenAI 兼容，HTTP/HTTPS）
- 配置：PyYAML；打包部署：Docker / docker-compose

## 目录结构

```
doc-translator/
├── backend/
│   ├── config.py            # 配置加载（YAML + dataclass）
│   ├── pipeline.py          # 翻译流水线编排
│   ├── access_config.py     # 登录/访问配置
│   ├── access_service.py    # 会话与鉴权服务
│   ├── feishu_auth.py        # 飞书 OAuth 登录
│   ├── bitable_sync.py      # 多维表同步（可选）
│   ├── history.py           # 翻译任务历史
│   ├── state_store.py        # 会话/状态持久化
│   ├── feedback_store.py     # 反馈存储
│   ├── concurrency.py        # 并发槽位控制
│   ├── model/llm.py          # OpenAI 兼容 LLM 客户端
│   ├── glossary/loader.py    # 术语库加载、匹配与校验
│   ├── converter/ocr.py      # 扫描件 OCR 转换
│   └── translator/           # 各格式翻译引擎
│       ├── base.py           # 并发批量翻译、prompt、解析与清理
│       ├── docx_translator.py
│       ├── pptx_translator.py
│       ├── xlsx_translator.py
│       └── pdf_translator.py
├── frontend/
│   ├── app.py                # Streamlit 主界面
│   └── access_ui.py          # 认证/下载界面
├── tests/                    # 回归测试（从项目根目录运行）
├── scripts/                  # 工具与评测脚本
├── docs/                     # 设计文档、审查报告、部署手册
├── deployment-guide/         # 部署指南页面
├── .streamlit/config.toml    # Streamlit 上传/消息上限配置
├── config.yaml               # 主配置（模型、批次、并发、术语库路径）
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
└── run.py                    # 一键启动入口
```

## 快速开始

```bash
# 安装依赖
pip install -r requirements.txt

# 在项目根目录启动（Streamlit 按工作目录加载 .streamlit/config.toml）
python run.py
# 或：
streamlit run frontend/app.py --server.port 8502 --server.headless true
```

启动后访问 `http://localhost:8502`。

## 配置说明

- `config.yaml`：模型模式（`local` / `api`）、本地/在线模型端点、批次大小、并发数、超时、术语库路径等。
- `.env.example`：环境变量模板，包含飞书应用凭证（App ID / App Secret）、允许登录的租户名单、管理员名单、界面与认证服务公开地址、会话时长等。复制为 `.env` 后填写，**`.env` 不要提交到版本库**。
- 本地模式需要可访问对应的 OpenAI 兼容模型端点；在线 API 在界面填写 Key，仅保存在会话内存，重启后需重新输入。

## 飞书工作台联动

### 登录与访问控制

- 通过飞书开放平台应用走 **OAuth 2.0** 登录；配置允许的租户（`tenant_key`）白名单与管理员名单后，仅授权用户可进入工具。
- 界面入口与认证/下载服务分离部署，飞书回调地址在应用后台登记；会话有效期可通过环境变量调整。
- 会话令牌、CSRF 状态等凭据在本地持久化时做 **SHA-256 哈希**；用户标识（open_id / 姓名）仅保存在本地状态库用于身份匹配，不进入代码仓库；日志与异常信息不记录会话令牌和原始响应体。

### 多维表格同步（可选）

- 独立进程 `backend/bitable_sync.py` 定时从本地状态库读取用户活跃记录与翻译任务明细，按用户 / 任务 ID 写入（upsert）飞书多维表格，不做删除。
- 同步失败只记日志并以非 0 退出，不影响翻译主服务；应用凭证、多维表标识均通过环境变量注入。

> 未配置飞书凭证时，系统可降级为本地开发模式运行（仅供本地调试，不对外开放）。

> 术语库 Excel 未包含在本仓库中，可按 `config.yaml` 里的 `glossary_file` / `german_glossary_file` 路径自行准备。

## 安全提示

- 翻译保密文件时请使用**本地模型**；在线 API 会把文档内容发送给第三方服务。
- 生产部署建议配置 HTTPS 与登录鉴权；明文 HTTP 仅适合受信任内网联调。

## 开发与测试

```bash
# 测试配置加载
python -c "from backend.config import load_config; print(load_config().active_llm)"

# 运行测试（在项目根目录）
python -m unittest discover -s tests -p "_test_*.py" -v
```

## 许可

本仓库未声明开源许可证；代码仅作技术交流参考，如需复用请自行确认授权。
