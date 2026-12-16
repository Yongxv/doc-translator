import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

"""回归测试：用户活跃数据与翻译任务明细同步到飞书多维表。

覆盖：users 登录追踪迁移与回填、tasks 输入大小迁移、多维表行构建
（日期/月份/最近使用/页数/时长）、飞书客户端字段补齐与按主键 upsert。
"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.access_config import AccessConfig
from backend import bitable_sync
from backend import state_store


def _dev_config(root: Path) -> AccessConfig:
    return AccessConfig.from_env({
        "TRANSLATOR_UI_ORIGIN": "http://127.0.0.1:18502",
        "TRANSLATOR_ACCESS_ORIGIN": "http://127.0.0.1:18503",
        "TRANSLATOR_PRIVATE_ROOT": str(root),
    })


class LoginTrackingMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "private"
        self.db_path = self.root / "db" / "state.db"
        self.db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_id TEXT NOT NULL, tenant_key TEXT NOT NULL,
                open_id TEXT NOT NULL, display_name TEXT NOT NULL,
                UNIQUE(app_id, tenant_key, open_id));
            CREATE TABLE sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                app_id TEXT NOT NULL, csrf_hash TEXT,
                created_at REAL NOT NULL, duration_seconds INTEGER NOT NULL);
            CREATE TABLE oauth_pending (
                state_hash TEXT PRIMARY KEY, verifier TEXT NOT NULL,
                browser_token_hash TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
                original_name TEXT NOT NULL, source_lang TEXT NOT NULL,
                target_lang TEXT NOT NULL, layout TEXT NOT NULL,
                strategy TEXT NOT NULL, status TEXT NOT NULL,
                created_at REAL NOT NULL, finished_at REAL, expires_at REAL,
                error_code TEXT, error_summary TEXT, result_relpath TEXT,
                result_size_bytes INTEGER NOT NULL DEFAULT 0,
                output_ext TEXT, progress_step TEXT,
                progress_current INTEGER NOT NULL DEFAULT 0,
                progress_total INTEGER NOT NULL DEFAULT 0,
                result_stats TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0);
            INSERT INTO users(app_id, tenant_key, open_id, display_name)
                VALUES('dev-local', 'dev-local', 'ou_a', '张三');
            INSERT INTO sessions(token_hash, user_id, app_id, csrf_hash,
                created_at, duration_seconds)
                VALUES('h', 1, 'dev-local', NULL, 500.0, 28800);
            INSERT INTO tasks(task_id, owner_id, original_name, source_lang,
                target_lang, layout, strategy, status, created_at)
                VALUES('t1', 1, 'a.docx', 'en', 'zh', 'mono', 'default',
                       'success', 900.0);
            PRAGMA user_version=3;
            """
        )
        conn.commit()
        conn.close()

    def test_migration_adds_columns_and_backfills_from_sessions(self):
        store = state_store.StateStore(_dev_config(self.root))
        conn = sqlite3.connect(store.db_path)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            task_columns = {row[1]
                            for row in conn.execute("PRAGMA table_info(tasks)")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            row = conn.execute(
                "SELECT login_count, first_login_at, last_login_at FROM users"
            ).fetchone()
        finally:
            conn.close()
        self.assertTrue({"first_login_at", "last_login_at", "login_count"} <= columns)
        self.assertIn("input_size_bytes", task_columns)
        self.assertEqual(version, 5)
        self.assertEqual(row, (1, 500.0, 500.0))

    def test_create_session_increments_login_count_and_keeps_first(self):
        clocks = iter([1200.0, 1300.0])
        store = state_store.StateStore(
            _dev_config(self.root), clock=lambda: next(clocks))
        store.create_session("dev-local", "ou_a", "张三")
        conn = sqlite3.connect(store.db_path)
        try:
            row = conn.execute(
                "SELECT login_count, first_login_at, last_login_at FROM users"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, (2, 500.0, 1200.0))


class BuildRowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "private"
        self.store = state_store.StateStore(
            _dev_config(root), clock=lambda: 1000.0)
        self.store.create_session("dev-local", "ou_a", "张三")
        self.store.create_session("dev-local", "ou_b", "李四")
        conn = sqlite3.connect(self.store.db_path)
        conn.executemany(
            "INSERT INTO tasks(task_id, owner_id, original_name, source_lang,"
            " target_lang, layout, strategy, status, created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            [("t1", 1, "a.docx", "en", "zh", "mono", "d", "success", 3000.0),
             ("t2", 1, "b.docx", "en", "zh", "mono", "d", "failed", 4000.0),
             ("t3", 2, "c.docx", "en", "zh", "mono", "d", "success", 2000.0)],
        )
        conn.commit()
        conn.close()

    def test_rows_aggregate_logins_tasks_and_last_use(self):
        rows = bitable_sync.build_rows(self.store.db_path, now=5000.0)
        by_id = {row["open_id"]: row for row in rows}
        self.assertEqual(set(by_id), {"ou_a", "ou_b"})
        a = by_id["ou_a"]
        self.assertEqual(a["姓名"], "张三")
        self.assertEqual(a["登录次数"], 1)
        self.assertEqual(a["翻译任务数"], 2)
        self.assertEqual(a["成功数"], 1)
        self.assertEqual(a["最近使用时间"], 4_000_000)  # 最晚任务晚于登录
        self.assertEqual(a["最近同步时间"], 5_000_000)
        self.assertEqual(by_id["ou_b"]["翻译任务数"], 1)
        self.assertEqual(by_id["ou_b"]["最近使用时间"], 2_000_000)

    def test_month_format_uses_beijing_time(self):
        rows = bitable_sync.build_rows(self.store.db_path, now=5000.0)
        months = {row["open_id"]: row["首次登录月份"] for row in rows}
        # 1970-01-01 08:00 (UTC+8) 对应的会话创建时刻
        self.assertEqual(months["ou_a"], "1970-01")


class TaskRowsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "private"
        self.store = state_store.StateStore(
            _dev_config(root), clock=lambda: 1000.0)
        self.store.create_session("dev-local", "ou_a", "张三")
        conn = sqlite3.connect(self.store.db_path)
        conn.executemany(
            "INSERT INTO tasks(task_id, owner_id, original_name, source_lang,"
            " target_lang, layout, strategy, status, created_at, finished_at,"
            " error_summary, input_size_bytes, result_size_bytes, result_stats)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("t_pdf", 1, "a.pdf", "en", "zh", "bilingual", "d", "success",
                 100.0, 130.5, None, 2048000, 819200,
                 json.dumps({"stats": {"pages": 12}, "file_type": "pdf"})),
                ("t_ppt", 1, "b.pptx", "zh", "en", "mono", "d", "failed",
                 200.0, 210.0, "任务翻译失败，请稍后重试。", 0, 0, None),
                ("t_run", 1, "c.docx", "zh", "en", "mono", "d", "running",
                 300.0, None, None, 0, 0, None),
                ("t_xlsx", 1, "d.xlsx", "zh", "en", "mono", "d", "success",
                 400.0, 401.0, None, 512, 256,
                 json.dumps({"stats": {"sheets": 3}, "file_type": "xlsx"})),
            ],
        )
        conn.commit()
        conn.close()

    def _rows(self):
        rows = bitable_sync.build_task_rows(self.store.db_path, now=1000.0)
        return {row["任务ID"]: row for row in rows}

    def test_success_row_maps_units_duration_and_sizes(self):
        pdf = self._rows()["t_pdf"]
        self.assertEqual(pdf["用户姓名"], "张三")
        self.assertEqual(pdf["open_id"], "ou_a")
        self.assertEqual(pdf["文件名"], "a.pdf")
        self.assertEqual(pdf["翻译方向"], "English→中文")
        self.assertEqual(pdf["排版模式"], "双语对照")
        self.assertEqual(pdf["状态"], "成功")
        self.assertEqual(pdf["文件大小(KB)"], 2000.0)
        self.assertEqual(pdf["结果大小(KB)"], 800.0)
        self.assertEqual(pdf["统计数量"], 12)
        self.assertEqual(pdf["统计单位"], "页")
        self.assertEqual(pdf["翻译时长(秒)"], 30.5)
        self.assertEqual(pdf["提交时间"], 100_000)
        self.assertEqual(pdf["完成时间"], 130_500)
        self.assertEqual(pdf["最近同步时间"], 1_000_000)

    def test_xlsx_uses_sheet_unit(self):
        xlsx = self._rows()["t_xlsx"]
        self.assertEqual(xlsx["统计数量"], 3)
        self.assertEqual(xlsx["统计单位"], "工作表")

    def test_failed_row_keeps_duration_but_no_stats_or_size(self):
        ppt = self._rows()["t_ppt"]
        self.assertEqual(ppt["状态"], "失败")
        self.assertEqual(ppt["错误摘要"], "任务翻译失败，请稍后重试。")
        self.assertEqual(ppt["翻译时长(秒)"], 10.0)
        self.assertNotIn("统计数量", ppt)
        self.assertNotIn("统计单位", ppt)
        self.assertNotIn("文件大小(KB)", ppt)

    def test_running_row_has_no_finish_fields(self):
        running = self._rows()["t_run"]
        self.assertEqual(running["状态"], "进行中")
        self.assertNotIn("完成时间", running)
        self.assertNotIn("翻译时长(秒)", running)


class _FakeTransport:
    def __init__(self):
        self.calls = []
        self.fields = []
        self.records = []
        self.created = []
        self.updated = []

    def __call__(self, method, url, headers=None, body=None):
        self.calls.append((method, url, body))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return {"code": 0, "tenant_access_token": "tok", "expire": 7200}
        if "/fields" in url and method == "GET":
            return {"code": 0, "data": {"items": list(self.fields)}}
        if "/fields" in url and method == "POST":
            self.fields.append({"field_name": body["field_name"],
                                "field_id": "fld%d" % len(self.fields)})
            return {"code": 0, "data": {"field": self.fields[-1]}}
        if url.endswith("/records/search"):
            return {"code": 0, "data": {"items": list(self.records),
                                        "has_more": False}}
        if url.endswith("/records/batch_create"):
            self.created.extend(body["records"])
            return {"code": 0, "data": {"records": []}}
        if url.endswith("/records/batch_update"):
            self.updated.extend(body["records"])
            return {"code": 0, "data": {"records": []}}
        raise AssertionError("unexpected " + method + " " + url)


class BitableClientTests(unittest.TestCase):
    def make(self):
        transport = _FakeTransport()
        client = bitable_sync.BitableClient(
            "app_id", "secret", "app_tok", "tbl_x", transport=transport)
        return client, transport

    def test_ensures_all_fields_are_created_when_missing(self):
        client, transport = self.make()
        client.ensure_fields(bitable_sync.USER_FIELD_SPECS)
        names = [f["field_name"] for f in transport.fields]
        self.assertEqual(names, [spec[0] for spec in bitable_sync.USER_FIELD_SPECS])

    def test_skips_fields_that_already_exist(self):
        client, transport = self.make()
        transport.fields = [{"field_name": name, "field_id": "x"}
                            for name, _ in bitable_sync.USER_FIELD_SPECS]
        client.ensure_fields(bitable_sync.USER_FIELD_SPECS)
        self.assertEqual(len(transport.fields),
                         len(bitable_sync.USER_FIELD_SPECS))

    def test_upserts_updates_by_open_id_and_creates_missing(self):
        client, transport = self.make()
        transport.records = [{"record_id": "rec1",
                              "fields": {"open_id": [{"text": "ou_a"}]}}]
        stats = client.sync([
            {"open_id": "ou_a", "姓名": "张三"},
            {"open_id": "ou_b", "姓名": "李四"},
        ], bitable_sync.USER_FIELD_SPECS, "open_id")
        self.assertEqual(stats, {"created": 1, "updated": 1})
        self.assertEqual([r["record_id"] for r in transport.updated], ["rec1"])
        self.assertEqual(transport.created[0]["fields"]["姓名"], "李四")

    def test_task_table_sync_uses_task_id_key_and_table_override(self):
        client, transport = self.make()
        transport.records = [{"record_id": "recT",
                              "fields": {"任务ID": [{"text": "t1"}]}}]
        stats = client.sync([{"任务ID": "t1"}, {"任务ID": "t2"}],
                            bitable_sync.TASK_FIELD_SPECS, "任务ID",
                            table_id="tbl_tasks")
        self.assertEqual(stats, {"created": 1, "updated": 1})
        self.assertTrue(any("/tables/tbl_tasks/records" in url
                            for _, url, _ in transport.calls))
        self.assertEqual([r["record_id"] for r in transport.updated], ["recT"])
