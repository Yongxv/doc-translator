# 翻译任务明细飞书多维表设计

## 背景

在「用户活跃周期」之后，管理员需要按任务维度查看翻译产出：页数、文件大小、翻译时长等。数据进入同一 base 的新表「翻译任务明细」，每天随用户表一并刷新。

## 目标与非目标

目标：

- 在同一 base 新建「翻译任务明细」表，一行一个任务（含失败与进行中）。
- 补齐输入文件大小：新增迁移 v5 记录 `input_size_bytes`。
- 每日 08:07 与用户表同一次 cron 执行内完成两张表的 upsert。

非目标：

- 不记录 token 消耗、模型耗时拆分等更细粒度指标。
- 不清理飞书表中已删除任务的历史行。

## 数据口径

- 行集合：`tasks` 全量（当前生产 77 条：71 成功、6 失败）。
- 主键：任务ID（`tasks.task_id`），按任务ID upsert。
- 用户：JOIN `users` 取 `display_name` / `open_id`。
- 翻译方向：`源→目标` 的中文标签，如「中文→英文」。
- 排版模式：`mono→仅译文`、`bilingual→双语对照`、`bilingual_lr→左右对照`。
- 状态：`success→成功`、`failed→失败`、`running→进行中`。
- 文件大小：`input_size_bytes`（v5 新增）换算 KB，保留 1 位小数；0 视为缺失不写。
- 统计数量/单位：解析 `result_stats.stats`，按原文件扩展名映射：
  PDF→(`pages`, 页)、DOCX→(`paragraphs`, 段落)、PPTX→(`slides`, 幻灯片)、XLSX→(`sheets`, 工作表)；无统计（失败任务）留空。
- 翻译时长(秒)：`finished_at - created_at`，保留 1 位小数；进行中留空。
- 结果大小：`result_size_bytes` 换算 KB；失败为 0 不写。
- 错误摘要：`error_summary`（已是脱敏中文提示），仅失败任务。
- 提交时间：`created_at`；完成时间：`finished_at`；最近同步时间：本次同步时刻。

## 存储层改动（迁移 v5）

`backend/state_store.py`：

- `tasks` 增加 `input_size_bytes INTEGER NOT NULL DEFAULT 0`（新库由 `_SCHEMA` 直接建好）。
- 迁移按 `PRAGMA user_version` 幂等执行：`version < 5` 时补齐该列并置 `user_version=5`。

`backend/history.py`：

- `complete()`：归档前对 `task.input_path` 做 best-effort `stat`，写入 `input_size_bytes`。
- `_finalize_row()` 增加可选 `input_path` 参数，失败/取消终态同样记录；文件不存在或读取失败记 0，绝不阻断终态提交。

## 同步模块改动（backend/bitable_sync.py）

- `BitableClient` 改为多表客户端：`ensure_fields/_list_records/sync` 接受 `table_id` 参数（缺省用构造入参），`sync(rows, key_field)` 支持自定义匹配字段。
- 新增 `build_task_rows(db_path, now=None)`：只读连接 SQLite，聚合用户信息与任务统计。
- 新增任务表字段 `TASK_FIELD_SPECS`：
  任务ID/用户姓名/open_id/文件名/翻译方向/排版模式/状态/统计单位/错误摘要（文本 type 1）；
  文件大小(KB)/统计数量/翻译时长(秒)/结果大小(KB)（数字 type 2）；
  提交时间/完成时间/最近同步时间（日期 type 5）。
- `main()`：先同步用户表（env `TRANSLATOR_BITABLE_TABLE_ID`），再同步任务表（env `TRANSLATOR_BITABLE_TASK_TABLE_ID`）；两张表各自 try，任一失败记日志并最终退出码 1，另一张不受影响。
- 新增环境变量 `TRANSLATOR_BITABLE_TASK_TABLE_ID`，同步登记 [access_config.py](../../../backend/access_config.py) 的 `_ENV_FIELDS` 白名单。

## 表创建与部署

- 表通过 `POST /bitable/v1/apps/{app_token}/tables` 一次性创建（字段由首次同步的 `ensure_fields` 补齐）。
- 代码烤进镜像：上传改动文件 → 追加 `.env` → `docker compose build` + `up -d`。
- cron 不变：`7 8 * * * docker exec -e TZ=Asia/Shanghai doc-translator python -m backend.bitable_sync ...`。
- 协作者权限在 base 级已授予管理员 full_access，新表自动继承。

## 错误处理

- 单表同步失败只记日志，不重试、不通知；退出码非 0 供 cron 日志检索。
- 同步始终只读打开 SQLite，不影响在线服务。

## 验证

- 单测：v5 迁移与 `input_size_bytes` 记录、任务行构造（单位映射/时长/状态/时间）、按任务ID upsert、用户表回归；现有 `user_version` 断言由 4 更新为 5。
- 生产：首次同步任务表生成 77 行，二次同步新建 0 且全部更新；`PRAGMA user_version=5`；8502/8503 正常。
