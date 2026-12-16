# 用户数据导出飞书多维表并定时同步设计

## 背景

管理员需要按“用户活跃周期”视角查看 doc-translator 的使用情况，数据需进入飞书多维表，并每天自动刷新。

参考表格字段：姓名、open_id、登录次数、首次登录时间、最后登录时间、保存项目数（本项目对应“翻译任务数”与“成功数”）、最近保存时间、最近同步时间、首次登录月份。

## 目标与非目标

目标：

- 每日 08:07 将生产 SQLite 中的用户活跃数据 upsert 到指定飞书多维表。
- 首次登录时间、登录次数为真实数据（新增登录追踪持久化）。
- 同步失败只记录日志，不影响线上服务。

非目标：

- 不对外开放 API，不在 Streamlit 页面内展示同步状态。
- 不删除多维表中用户已不存在的记录（保留历史）。

## 数据口径（完整活跃口径）

- 用户集合：`users` 表全部用户（含仅登录未翻译的用户）。
- 登录次数：`users.login_count`（v4 迁移新增，每次会话创建 +1）。
- 首次/最后登录时间：`users.first_login_at` / `last_login_at`。
- 翻译任务数、成功数：`tasks` 按 `owner_id` 聚合（`COUNT(*)`、`SUM(status='complete')`）。
- 最近使用时间：`max(last_login_at, MAX(tasks.created_at))`。
- 最近同步时间：本次同步时刻。

## 登录追踪持久化（迁移 v4）

`backend/state_store.py`：

- `users` 增加 `first_login_at REAL`、`last_login_at REAL`、`login_count INTEGER NOT NULL DEFAULT 0`。
- 回填：历史用户按残留 `sessions` 的 `MIN/MAX(created_at)` 推断，缺失时退回 `tasks` 的 `MIN/MAX(created_at)`；`login_count` 至少为 1。
- `create_session` 用 `ON CONFLICT(open_id, app_id)` 升级：更新姓名与最后登录时间、`login_count+1`、首次登录时间仅在为空时写入。
- 迁移按 `PRAGMA user_version` 幂等执行，版本 3 → 4。

## 同步模块（backend/bitable_sync.py）

- 只读打开 SQLite（`mode=ro` URI），不干扰线上写入。
- `build_rows()` 产出每个用户的字段字典；时间字段转为毫秒时间戳，`首次登录月份` 按 UTC+8 计算 `%Y-%m`。
- `BitableClient`：`tenant_access_token` 缓存；`ensure_fields()` 只补缺失字段；`_list_records()` 分页拉全量；`sync()` 按 `open_id` 匹配后批量 `batch_update` / `batch_create`（每批 ≤100）。
- 凭据取自环境变量：`TRANSLATOR_APP_ID` / `TRANSLATOR_APP_SECRET`（应用自建多维表的所有者），目标表由 `TRANSLATOR_BITABLE_APP_TOKEN` / `TRANSLATOR_BITABLE_TABLE_ID` 指定。
- `backend/access_config.py` 的 `_ENV_FIELDS` 白名单同步放行这两个 `TRANSLATOR_BITABLE_*` 变量（否则启动即拒绝未知配置项）。

字段类型：姓名、open_id、首次登录月份为文本；登录次数、翻译任务数、成功数为数字；四个时间字段为日期（毫秒时间戳）。

## 调度与部署

- 宿主机 cron：`7 8 * * * docker exec -e TZ=Asia/Shanghai doc-translator python -m backend.bitable_sync >> /var/log/doc-translator-bitable.log 2>&1`，保留既有 alarm-platform 任务。
- 代码烤进镜像，改动 `backend/*` 后需 `docker compose build` + `up -d` 重建容器；数据卷 `doc-translator-private` 不受影响，迁移在启动时自动执行。
- 多维表由应用自建：`app_token=BITABLE_APP_TOKEN`，`table_id=TABLE_ID`。

## 错误处理

- 缺配置、接口非 0 code、网络异常：记录 `logger.error` 并以非 0 退出码结束，cron 日志留痕；不重试、不通知。
- 页面与应用启动流程不感知本模块，任何同步故障都不影响在线服务。

## 验证

- 本地 `_test_bitable_sync.py`：迁移回填、登录计数递增、行构造、字段补齐、upsert 统计。
- 生产：首次同步新建 223 条；第二次同步新建 0、更新 223（幂等）；`PRAGMA user_version=4`；8502/8503 正常监听。
- 未完成：应用缺少 `docs:permission.member:create`（99991672），暂无法把管理员 open_id 加为协作者，需在开放平台补授该权限后重试。
