# 多文件并发翻译（运行上限 3）设计

**日期：** 2026-10-15
**状态：** 已确认，待写实施计划
**目标：** 用户可累积提交多个翻译任务，系统同时最多并行运行 3 个；对 LLM 总并发与大文件翻译做进程级资源保护。

> 说明：本项目无 Git，设计文档不做 commit。

---

## 1. 背景与现状

现有架构中，翻译任务的**数据层已天然支持多任务并发**：

- `tasks` 表每个任务独立成行（带 `owner_id`），`list_running(token)` 已能查出某用户全部 `running` 任务。
- `start_translation_task`（`frontend/access_ui.py`）为每个文件启动独立后台守护线程 `_run_translation_background`，预检 → `translate_file`（进度经 `_ProgressThrottle` 节流写库）→ `complete`/`fail` → `cleanup_work`。
- 进度、协作式取消（`cancel_requested` 标记）、刷新恢复均为 per-task，SQLite 以 WAL + 每操作新建连接保证跨线程读写安全。
- 进程重启残留 `running` 由 `recover_interrupted` 标记 `failed`（僵尸回收）。

当前的"单任务"限制几乎全在**前端 UI 层**：`_active_task_id`（单数）、有任务运行时禁用上传控件、进度 fragment 只轮询一个任务、`get_active_task` 只恢复 `running[0]`。

因此本次改动集中在：① 新增进程级并发控制模块；② 后台线程接入两道资源闸门；③ 前端从"单活动任务"改为"最多 3 个活动任务"渲染。**不新增 DB 字段、不做 schema 迁移**（"等待翻译槽位"复用现有 `progress_step`）。

## 2. 需求决策（已与用户确认）

| 维度 | 决策 |
|---|---|
| 并发形态 | 可累积提交，同时运行上限 **3**；达上限禁用上传/开始并提示，**不排队** |
| LLM 总并发 | 进程级**全局信号量**限流，所有任务共享，默认容量 **12** |
| 大文件保护 | **大文件并发闸门**：同一时刻最多 **1** 个大文件（阈值 **>50MB**，可调）在实际翻译阶段 |
| 闸门语义 | **执行层串行**：第 2 个大文件任务照常启动显示"进行中"，后台等槽位，UI 显示"等待翻译槽位" |
| 实现方案 | 方案 A：新增 `backend/concurrency.py` 模块级信号量单例 + 前端以 DB `list_running` 为真相源 |

## 3. 架构总览

新增单元：

- `backend/concurrency.py`（新）— 两个进程级信号量单例 + 配置初始化 + 阈值常量。

改动单元：

- `backend/config.py` — 新增 `ConcurrencyConfig` dataclass。
- `config.yaml` — 新增 `concurrency` 段。
- `backend/translator/base.py` — 两处 `llm.chat` 调用包裹 LLM 全局信号量。
- `backend/history.py` — `begin()` 事务内原子计数，达上限抛 `ConcurrencyLimitReached`。
- `frontend/access_ui.py` — 后台线程接入大文件闸门（可取消）；透传上限异常。
- `frontend/app.py` — `get_active_tasks`（复数）、上传禁用条件、多任务进度卡渲染。

## 4. 组件设计

### 4.1 `backend/concurrency.py`

Streamlit 单进程，模块级对象在所有后台线程/session 天然共享。

```
_LLM_SEM: threading.Semaphore       # LLM 请求总并发（默认容量 12）
_BIGFILE_GATE: threading.Semaphore  # 大文件翻译槽位（默认容量 1）
BIG_FILE_THRESHOLD_BYTES: int       # 默认 50 * 1024 * 1024

init_from_config(cfg) -> None       # runtime 单例创建时调用一次，按 config 设定容量
llm_slot()                          # 上下文管理器：with 包裹 LLM 请求
bigfile_threshold_bytes() -> int    # 读取当前阈值
try_acquire_bigfile(timeout) -> bool  # 带超时试获取大文件槽位（供可取消等待用）
release_bigfile() -> None
```

**初始化时机：** 信号量容量须在进程启动时确定（`threading.Semaphore` 容量不可动态改）。由现有 `@st.cache_resource` runtime 单例初始化时调用 `init_from_config(cfg)` 一次；未初始化时使用安全默认值（12 / 1 / 50MB），保证 CLI 与测试环境可用。`init_from_config` 需幂等（重复调用不重复叠加容量）。

### 4.2 LLM 全局限流（`base.py`）

在两处 `self.llm.chat(...)`（批量 `_translate_batch_call` L264 / 单段重试 L373）外包 `with concurrency.llm_slot():`。

- 语义：**仅约束翻译正文的 LLM 请求**；`quick_check_model` 预检不占槽位（极快、是连通性探测）。
- 默认容量 12：略高于单任务峰值 `max_workers=8`，让 3 任务分摊又不过载模型服务。上线后可依观察调整（改 config 重启）。

### 4.3 大文件闸门（`access_ui.py`）

`_run_translation_background` 在调用 `pipeline.translate_file` 前判断 `task.input_path` 字节大小：

- **≤ 阈值：** 直接翻译（现状不变）。
- **> 阈值：** 先 `update_progress(task, "等待翻译槽位", 0, 0)`，再以**可取消的轮询式获取**大文件槽位：循环 `try_acquire_bigfile(timeout=0.5)`，每轮之间查 `history.is_cancel_requested(task)`，命中则落 `cancelled` 终态并退出（不进入翻译）；获取成功后进入 `translate_file`，`finally` 中 `release_bigfile()`。
- 等待期间任务状态保持 `running`，前端显示"等待翻译槽位"。

> 不使用阻塞式 `with bigfile_slot()`，因为纯 `acquire()` 无法在等待中被取消。

### 4.4 运行上限 3 的判定与竞态（`history.py`）

- 判定以 **DB running 计数为真相源**（刷新/多标签页一致）。
- **严格原子：** 在 `begin()` 的同一 SQLite 事务内执行 `SELECT COUNT(*) FROM tasks WHERE owner_id=? AND status='running'`，若 `>= max_concurrent_tasks` 则抛新异常 `ConcurrencyLimitReached`，不插入新行。即使多标签页同时点开始也不会突破 3。
- `start_translation_task` 透传该异常；`app.py` 捕获后 `st.warning("已达同时翻译上限（3 个），请等待现有任务完成后再提交")`，**不清空已上传文件**。

### 4.5 前端多任务渲染（`app.py`）

- `get_active_task`（单）→ `get_active_tasks`（复数）：返回 `list_running(token)` 全部 running 任务（最多 3），不再只取 `running[0]`；移除 `_active_task_id` 单数状态，以 DB 列表为准。
- **上传区：** `disabled = (len(running) >= 3)`；达上限时 `st.caption("已达同时翻译上限（3 个），请等待现有任务完成后再提交")`。
- **进度：** `@st.fragment(run_every="1s")` 遍历所有活动任务，**每任务一张卡**：独立进度条、step 文本、ETA、"⏹️ 终止翻译"按钮、完成后独立结果/下载。
- **取消状态：** 现有 `_cancel_requested`（单布尔）改为按 task_id 存于 dict（如 `_cancel_requested_ids: set`），各卡独立。
- **终态：** 某任务完成即从活动列表移除并渲染其结果；其余任务卡不受影响（fragment 局部刷新，不整页 rerun，除非全部结束后回到可提交状态）。

### 4.6 配置（`config.yaml` + `config.py`）

```yaml
concurrency:
  max_concurrent_tasks: 3      # 同时运行任务上限
  llm_max_concurrency: 12      # 全局 LLM 请求并发上限
  big_file_threshold_mb: 50    # 大文件阈值（MB）
  big_file_max_concurrent: 1   # 大文件同时翻译槽位
```

`backend/config.py` 新增 `ConcurrencyConfig` dataclass（默认值同上），并入 `AppConfig`。生产 `config.yaml` 为只读卷挂载，改后重启容器生效。

## 5. 数据流

```
用户上传文件 → 点开始
  → app.py: 若 len(list_running) >= 3 → 提示达上限（保留上传）
  → history.begin(): 事务内 COUNT running，>=3 抛 ConcurrencyLimitReached
     否则插入 running 行 → save_upload 落盘 → 起后台守护线程
  → 后台线程:
       quick_check_model（不占 LLM 槽位）
       若文件 > 阈值: update_progress("等待翻译槽位") → 可取消轮询获取 bigfile 槽位
       translate_file:
           每个 LLM 批次 with llm_slot()（全局并发 ≤ 12）
           进度回调 → _ProgressThrottle 节流写库；每次回调查 cancel_requested
       complete/fail/cancelled → cleanup_work → finally 释放 bigfile 槽位
  → 前端 fragment 每秒轮询 list_running，渲染多张进度卡；终态渲染结果/下载
```

## 6. 错误处理与边界

- **达上限提交** → `ConcurrencyLimitReached` → 前端中性提示，保留上传内容。
- **大文件等待中被终止** → `cancelled` 终态，不归档、无下载，释放（未持有的）槽位不报错。
- **进程重启残留 running** → 现有 `recover_interrupted` 标记 failed（已覆盖多任务）。
- **信号量异常安全** → LLM 槽位用 `with`；大文件槽位 `try/finally` 释放，确保不泄漏。
- **未初始化信号量** → 使用安全默认值，CLI/测试可用。

## 7. 测试策略（TDD）

- `_test_concurrency.py`（新）：`init_from_config` 设定容量；`llm_slot` 并发计数不超上限；大文件槽位 `try_acquire_bigfile`/`release_bigfile` 语义；未初始化默认值可用；幂等初始化。
- `_test_history_integration.py`（扩）：`begin` 达上限抛 `ConcurrencyLimitReached`；并发 begin 下 running 计数严格不超 3（原子性）。
- `_test_access_control.py` / 新增：大文件走闸门（占槽期间第二个大文件停在"等待翻译槽位"）；等待中可取消落 cancelled。
- 前端：`get_active_tasks` 返回全部 running（≤3）单测。
- 回归：现有 history / cancel / glossary / 并发相关套件保持全绿。

## 8. 部署

代码烤进镜像的文件（`backend/*`、`frontend/*`）需上传 → `docker compose build` → `up -d`；`config.yaml` 为只读卷挂载，上传后重启生效。部署后容器内 smoke：验证 `ConcurrencyConfig` 生效、信号量容量、健康检查 8502/8503。

## 9. 不做（YAGNI）

- 不做提交层排队（明确不排队）。
- 不改 tasks 表 schema（复用 progress_step）。
- 不引入常驻调度器线程（方案 C 已否决）。
- 不改动 PDF 排版、模型预检、词汇库等既有功能。
