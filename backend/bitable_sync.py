"""用户活跃与翻译任务明细同步到飞书多维表。

由宿主机 cron 每日调用一次（独立进程，不进入 Streamlit 主进程）：
    7 8 * * * docker exec -e TZ=Asia/Shanghai doc-translator \
        python -m backend.bitable_sync >> /var/log/doc-translator-bitable.log 2>&1

数据一律来自 state.db；用户表按 open_id、任务表按任务ID upsert，不做删除。
任何失败只记日志并以非 0 退出，不影响翻译主服务。
"""
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from backend.glossary.loader import LANG_LABELS

logger = logging.getLogger("bitable_sync")

FEISHU_BASE = "https://open.feishu.cn/open-apis"
_BEIJING = timezone(timedelta(hours=8))
_BATCH_LIMIT = 100

# (字段名, 建表定义)；文本=1、数字=2、日期=5
USER_FIELD_SPECS = [
    ("姓名", {"type": 1}),
    ("open_id", {"type": 1}),
    ("登录次数", {"type": 2, "property": {"formatter": "0"}}),
    ("首次登录时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
    ("最后登录时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
    ("翻译任务数", {"type": 2, "property": {"formatter": "0"}}),
    ("成功数", {"type": 2, "property": {"formatter": "0"}}),
    ("最近使用时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
    ("首次登录月份", {"type": 1}),
    ("最近同步时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
]

TASK_FIELD_SPECS = [
    ("任务ID", {"type": 1}),
    ("用户姓名", {"type": 1}),
    ("open_id", {"type": 1}),
    ("文件名", {"type": 1}),
    ("翻译方向", {"type": 1}),
    ("排版模式", {"type": 1}),
    ("状态", {"type": 1}),
    ("文件大小(KB)", {"type": 2, "property": {"formatter": "0.0"}}),
    ("统计数量", {"type": 2, "property": {"formatter": "0"}}),
    ("统计单位", {"type": 1}),
    ("翻译时长(秒)", {"type": 2, "property": {"formatter": "0.0"}}),
    ("提交时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
    ("完成时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
    ("结果大小(KB)", {"type": 2, "property": {"formatter": "0.0"}}),
    ("错误摘要", {"type": 1}),
    ("最近同步时间", {"type": 5, "property": {"date_formatter": "yyyy/MM/dd HH:mm"}}),
]

_ROWS_SQL = """
SELECT u.display_name, u.open_id, u.login_count,
       u.first_login_at, u.last_login_at,
       COUNT(t.task_id),
       SUM(CASE WHEN t.status = 'success' THEN 1 ELSE 0 END),
       MAX(t.created_at)
FROM users u LEFT JOIN tasks t ON t.owner_id = u.user_id
GROUP BY u.user_id
ORDER BY u.user_id
"""

_TASK_ROWS_SQL = """
SELECT t.task_id, u.display_name, u.open_id, t.original_name,
       t.source_lang, t.target_lang, t.layout, t.status,
       t.created_at, t.finished_at, t.error_summary,
       t.input_size_bytes, t.result_size_bytes, t.result_stats
FROM tasks t JOIN users u ON u.user_id = t.owner_id
ORDER BY t.created_at
"""

# 原文件扩展名 → (result_stats.stats 键, 展示单位)
_UNIT_BY_EXT = {
    ".pdf": ("pages", "页"),
    ".docx": ("paragraphs", "段落"),
    ".pptx": ("slides", "幻灯片"),
    ".xlsx": ("sheets", "工作表"),
}
_LAYOUT_LABELS = {"mono": "仅译文", "bilingual": "双语对照", "bilingual_lr": "左右对照"}
_STATUS_LABELS = {"success": "成功", "failed": "失败", "running": "进行中"}



def _ms(seconds):
    return None if seconds is None else int(round(seconds * 1000))


def _month(seconds):
    if seconds is None:
        return ""
    return datetime.fromtimestamp(seconds, _BEIJING).strftime("%Y-%m")


def build_rows(db_path, now=None):
    """从只读连接聚合每个用户的活跃与任务统计；无 open_id 的行跳过。"""
    sync_ms = _ms(now if now is not None else time.time())
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        records = conn.execute(_ROWS_SQL).fetchall()
    finally:
        conn.close()

    rows = []
    for name, open_id, logins, first, last, total, ok, last_task in records:
        if not open_id:
            continue
        last_use = max((value for value in (last, last_task) if value is not None),
                       default=None)
        row = {
            "姓名": name or "",
            "open_id": open_id,
            "登录次数": int(logins or 0),
            "翻译任务数": int(total or 0),
            "成功数": int(ok or 0),
            "首次登录月份": _month(first),
            "最近同步时间": sync_ms,
        }
        for key, value in (("首次登录时间", _ms(first)), ("最后登录时间", _ms(last)),
                           ("最近使用时间", _ms(last_use))):
            if value is not None:
                row[key] = value
        rows.append(row)
    return rows


def _kb(size):
    return round(size / 1024.0, 1) if size else None


def _unit_count(name, stats_json):
    """按原文件扩展名取统计键，从 result_stats 解析数量与单位。"""
    spec = _UNIT_BY_EXT.get(PurePosixPath(name or "").suffix.lower())
    if not spec or not stats_json:
        return None, ""
    try:
        stats = (json.loads(stats_json) or {}).get("stats") or {}
    except (TypeError, ValueError):
        return None, ""
    value = stats.get(spec[0])
    if type(value) is not int or value < 0:
        return None, ""
    return value, spec[1]


def build_task_rows(db_path, now=None):
    """从只读连接聚合每个任务的明细；失败任务无统计时相应列留空。"""
    sync_ms = _ms(now if now is not None else time.time())
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        records = conn.execute(_TASK_ROWS_SQL).fetchall()
    finally:
        conn.close()

    rows = []
    for (task_id, name, open_id, original, src, tgt, layout, status,
         created, finished, error, in_size, out_size, stats) in records:
        row = {
            "任务ID": task_id,
            "用户姓名": name or "",
            "open_id": open_id or "",
            "文件名": original or "",
            "翻译方向": (LANG_LABELS.get(src, src or "")
                         + "→" + LANG_LABELS.get(tgt, tgt or "")),
            "排版模式": _LAYOUT_LABELS.get(layout, layout or ""),
            "状态": _STATUS_LABELS.get(status, status or ""),
            "最近同步时间": sync_ms,
        }
        if created is not None:
            row["提交时间"] = _ms(created)
        if finished is not None and created is not None:
            row["完成时间"] = _ms(finished)
            row["翻译时长(秒)"] = round(finished - created, 1)
        if in_size:
            row["文件大小(KB)"] = _kb(in_size)
        if out_size:
            row["结果大小(KB)"] = _kb(out_size)
        if error:
            row["错误摘要"] = error
        count, unit = _unit_count(original, stats)
        if count is not None:
            row["统计数量"] = count
            row["统计单位"] = unit
        rows.append(row)
    return rows


def _http_json(method, url, headers=None, body=None):
    """标准库 HTTP 调用；非 200 或业务 code 非 0 均抛异常。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json; charset=utf-8")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"HTTP {error.code}: {detail}") from None
    if payload.get("code") != 0:
        raise RuntimeError(f"飞书接口失败 code={payload.get('code')} "
                           f"msg={payload.get('msg')}")
    return payload


class BitableClient:
    """最小飞书多维表客户端：换 token、补字段、按 open_id upsert。"""

    def __init__(self, app_id, app_secret, app_token, table_id,
                 transport=None, batch_limit=_BATCH_LIMIT):
        self.app_id = app_id
        self.app_secret = app_secret
        self.app_token = app_token
        self.table_id = table_id
        self.batch_limit = batch_limit
        self._transport = transport or _http_json
        self._token = None
        self._token_expire = 0.0

    def _call(self, method, path, body=None, auth=True):
        headers = {}
        if auth:
            headers["Authorization"] = "Bearer " + self._tenant_token()
        return self._transport(method, FEISHU_BASE + path, headers=headers, body=body)

    def _tenant_token(self):
        if self._token and time.time() < self._token_expire:
            return self._token
        payload = self._call(
            "POST", "/auth/v3/tenant_access_token/internal",
            {"app_id": self.app_id, "app_secret": self.app_secret}, auth=False)
        self._token = payload["tenant_access_token"]
        self._token_expire = time.time() + int(payload.get("expire", 7200)) - 60
        return self._token

    def _table_path(self, table_id=None):
        return f"/bitable/v1/apps/{self.app_token}/tables/{table_id or self.table_id}"

    def ensure_fields(self, specs, table_id=None):
        """补齐缺失字段；已存在字段不覆盖（避免破坏手工调整）。"""
        existing = set()
        page_token = ""
        while True:
            suffix = f"?page_size=100&page_token={page_token}" if page_token else "?page_size=100"
            payload = self._call("GET", self._table_path(table_id) + "/fields" + suffix)
            data = payload.get("data") or {}
            for item in data.get("items") or ():
                existing.add(item.get("field_name"))
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                break
        for name, spec in specs:
            if name in existing:
                continue
            body = {"field_name": name, **spec}
            self._call("POST", self._table_path(table_id) + "/fields", body)
            logger.info("已创建字段: %s", name)

    def _list_records(self, table_id=None):
        records = []
        page_token = ""
        while True:
            body = {"page_size": 500}
            if page_token:
                body["page_token"] = page_token
            payload = self._call("POST", self._table_path(table_id) + "/records/search", body)
            data = payload.get("data") or {}
            records.extend(data.get("items") or ())
            page_token = data.get("page_token") or ""
            if not data.get("has_more") or not page_token:
                break
        return records

    @staticmethod
    def _key_of(record, field):
        value = (record.get("fields") or {}).get(field)
        if isinstance(value, str):
            return value
        if isinstance(value, list) and value:
            first = value[0]
            if isinstance(first, dict):
                return first.get("text") or ""
            return str(first)
        if isinstance(value, dict):
            return value.get("text") or ""
        return ""

    def sync(self, rows, specs, key_field, table_id=None):
        """按 key_field 更新已有记录、创建缺失记录；返回统计。"""
        self.ensure_fields(specs, table_id)
        index = {}
        for record in self._list_records(table_id):
            key = self._key_of(record, key_field)
            if key and key not in index:
                index[key] = record.get("record_id")

        to_update, to_create = [], []
        for row in rows:
            record_id = index.get(row.get(key_field))
            if record_id:
                to_update.append({"record_id": record_id, "fields": row})
            else:
                to_create.append({"fields": row})

        for start in range(0, len(to_update), self.batch_limit):
            chunk = to_update[start:start + self.batch_limit]
            self._call("POST", self._table_path(table_id) + "/records/batch_update",
                       {"records": chunk})
        for start in range(0, len(to_create), self.batch_limit):
            chunk = to_create[start:start + self.batch_limit]
            self._call("POST", self._table_path(table_id) + "/records/batch_create",
                       {"records": chunk})
        return {"created": len(to_create), "updated": len(to_update)}


def _sync_table(client, rows, specs, key_field, label, table_id=None):
    stats = client.sync(rows, specs, key_field, table_id=table_id)
    logger.info("%s同步完成: 行 %d, 新建 %d, 更新 %d",
                label, len(rows), stats["created"], stats["updated"])


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    private_root = Path(os.environ.get("TRANSLATOR_PRIVATE_ROOT", "/app/var/private"))
    db_path = private_root / "db" / "state.db"
    app_token = os.environ.get("TRANSLATOR_BITABLE_APP_TOKEN", "")
    table_id = os.environ.get("TRANSLATOR_BITABLE_TABLE_ID", "")
    task_table_id = os.environ.get("TRANSLATOR_BITABLE_TASK_TABLE_ID", "")
    if not (app_token and table_id):
        logger.error("缺少 TRANSLATOR_BITABLE_APP_TOKEN / TRANSLATOR_BITABLE_TABLE_ID")
        return 2
    client = BitableClient(
        os.environ.get("TRANSLATOR_APP_ID", ""),
        os.environ.get("TRANSLATOR_APP_SECRET", ""),
        app_token, table_id)
    failed = False
    try:
        _sync_table(client, build_rows(db_path), USER_FIELD_SPECS, "open_id", "用户表")
    except Exception as error:
        logger.error("用户表同步失败: %s", error)
        failed = True
    if not task_table_id:
        logger.error("缺少 TRANSLATOR_BITABLE_TASK_TABLE_ID，跳过任务明细表")
        return 1
    try:
        _sync_table(client, build_task_rows(db_path), TASK_FIELD_SPECS, "任务ID",
                    "任务表", table_id=task_table_id)
    except Exception as error:
        logger.error("任务表同步失败: %s", error)
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
