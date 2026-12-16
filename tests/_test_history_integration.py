# -*- coding: utf-8 -*-
"""前端接入层（frontend/access_ui.py）与翻译任务编排的离线集成测试。

覆盖范围：
1. runtime 构建（显式环境变量 + 配置错误原样抛中文 ValueError）
2. resolve_principal：无 Cookie / 伪造令牌 / 有效令牌
3. URL 构造（login / logout / download）
4. 任务编排：成功、翻译失败、预检失败、翻译抛异常、归档收尾
5. begin 后会话被吊销仍能正常收尾归档
6. 用户隔离（A/B 互不可见）
7. 历史查询零模型调用
8. 分页边界（45 条 → 20/20/5）
9. 管理员视图（门禁、全量、过滤）与统计（键完整、daily=7、top≤5）
10. 下载链接仅对 success 记录生成
11. 账号变化清状态辅助函数
12. 历史行格式化辅助（语言/时间/模式/策略）

全程不碰网络、不加载真实模型、不访问真实飞书。

运行：.\\.venv\\Scripts\\python.exe -m unittest _test_history_integration -v
"""
import importlib
import tempfile
import unittest
from pathlib import Path


def module(name):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            raise AssertionError("基础模块尚未实现：" + name) from None
        raise


def make_env(private_root: Path) -> dict:
    """完整 IdP 配置 + 显式回环源 + 管理员白名单 + 临时私有目录。"""
    return {
        "TRANSLATOR_APP_ID": "test-app",
        "TRANSLATOR_APP_SECRET": "only-a-test-secret",
        "TRANSLATOR_ALLOWED_TENANTS": "tenant-a",
        "TRANSLATOR_UI_ORIGIN": "http://127.0.0.1:8502",
        "TRANSLATOR_ACCESS_ORIGIN": "http://127.0.0.1:8503",
        "TRANSLATOR_ALLOW_INSECURE_HTTP": "1",
        "TRANSLATOR_ADMIN_USER_IDS": "ou_admin",
        "TRANSLATOR_PRIVATE_ROOT": str(private_root),
    }


class FakePipeline:
    """可编程流水线假件：仅实现 quick_check_model 与 translate_file。

    成功场景真实落盘输出文件，让 complete 的校验与 os.replace 走通。
    """

    def __init__(self, available=True, translate_result=None, translate_error=None):
        self.available = available
        self.precheck_message = "模型不可用（测试注入）"
        self.translate_result = translate_result
        self.translate_error = translate_error
        self.translate_calls = 0
        self.quick_check_calls = 0
        self.last_call = None

    def quick_check_model(self, timeout=15):
        self.quick_check_calls += 1
        return (True, "") if self.available else (False, self.precheck_message)

    def translate_file(self, **kwargs):
        self.translate_calls += 1
        self.last_call = dict(kwargs)
        if self.translate_error is not None:
            raise self.translate_error
        if self.translate_result is not None:
            return dict(self.translate_result)
        output_path = Path(kwargs["output_path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"translated-by-fake")
        return {
            "success": True,
            "output_path": str(output_path),
            "stats": {"total_segments": 2, "total_translated": 2},
            "file_type": Path(kwargs["file_path"]).suffix.lower(),
        }


class RevokingPipeline(FakePipeline):
    """翻译进行中吊销会话的假件：验证收尾不依赖会话。"""

    def __init__(self, store, token):
        super().__init__()
        self._store = store
        self._token = token

    def translate_file(self, **kwargs):
        self._store.revoke_session(self._token)
        return super().translate_file(**kwargs)


def make_save_upload(content=b"upload-bytes"):
    """注入的上传保存函数：真实写字节内容到给定路径（模拟分块保存）。"""
    def save_upload(path: Path):
        with open(path, "wb") as stream:
            stream.write(content)
    return save_upload


class IntegrationCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ui = module("frontend.access_ui")
        self.state_mod = module("backend.state_store")
        self.runtime = self.ui.build_runtime(make_env(self.root / "private"))
        self.config = self.runtime.config
        self.store = self.runtime.store
        self.history = self.runtime.history

    def login(self, open_id="ou_alice", name="用户甲", tenant="tenant-a"):
        return self.store.create_session(tenant, open_id, name)

    def params(self, name="report.pdf", **overrides):
        base = {
            "original_name": name,
            "source_lang": "en",
            "target_lang": "zh",
            "layout": "mono",
            "strategy": "direct",
        }
        base.update(overrides)
        return base

    def run_task(self, token, pipeline=None, params=None, save_upload=None):
        return self.ui.run_translation_task(
            self.history, token,
            save_upload or make_save_upload(),
            params or self.params(),
            pipeline or FakePipeline(),
            None,
        )

    def db_status(self, task_id):
        with self.store.transaction() as connection:
            return connection.execute(
                "SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]

    def work_exists(self, task_id):
        return (self.config.private_root / "tasks" / task_id / "work").exists()

    def result_path(self, task_id, ext=".pdf"):
        return self.config.private_root / "tasks" / task_id / ("result" + ext)


# --------------------------------------------------------------------- runtime

class RuntimeTests(IntegrationCase):
    def test_build_runtime_from_explicit_env(self):
        self.assertEqual(self.config.ui_origin, "http://127.0.0.1:8502")
        self.assertEqual(self.config.access_origin, "http://127.0.0.1:8503")
        self.assertEqual(self.config.private_root, self.root / "private")
        self.assertFalse(self.config.dev_mode)
        self.assertTrue((self.root / "private" / "db").is_dir())
        self.assertIs(self.history._store, self.store)

    def test_build_runtime_propagates_value_error_in_chinese(self):
        env = dict(make_env(self.root / "other"),
                   TRANSLATOR_UI_ORIGIN="http://8.8.8.8:8502",
                   TRANSLATOR_ACCESS_ORIGIN="http://8.8.8.8:8503")
        with self.assertRaises(ValueError) as caught:
            self.ui.build_runtime(env)
        self.assertNotIn("only-a-test-secret", str(caught.exception))
        self.assertRegex(str(caught.exception), "[\u4e00-\u9fff]")


# ------------------------------------------------------------- 会话与 URL 构造

class SessionAndUrlTests(IntegrationCase):
    def test_resolve_principal_without_or_forged_cookie(self):
        cookie_name = module("backend.access_config").COOKIE_NAME
        self.assertIsNone(self.ui.resolve_principal(self.store, {}))
        self.assertIsNone(self.ui.resolve_principal(self.store, None))
        self.assertIsNone(self.ui.resolve_principal(
            self.store, {cookie_name: "forged-token"}))
        self.assertIsNone(self.ui.resolve_principal(self.store, {cookie_name: ""}))

    def test_resolve_principal_with_valid_token(self):
        cookie_name = module("backend.access_config").COOKIE_NAME
        token = self.login("ou_alice", "用户甲")
        principal = self.ui.resolve_principal(self.store, {cookie_name: token})
        self.assertIsNotNone(principal)
        self.assertEqual(principal.open_id, "ou_alice")
        self.assertEqual(principal.display_name, "用户甲")

    def test_url_construction(self):
        self.assertEqual(self.ui.login_url(self.config),
                         "http://127.0.0.1:8503/auth/login")
        self.assertEqual(self.ui.login_url(self.config, retry=True),
                         "http://127.0.0.1:8503/auth/login?retry=1")
        self.assertEqual(self.ui.logout_url(self.config),
                         "http://127.0.0.1:8503/auth/logout")
        self.assertEqual(self.ui.download_url(self.config, "task-1"),
                         "http://127.0.0.1:8503/downloads/task-1")


# ------------------------------------------------------------------ 任务编排

class OrchestrationTests(IntegrationCase):
    def test_success_archives_result_and_cleans_workdir(self):
        token = self.login()
        pipeline = FakePipeline()
        outcome = self.run_task(token, pipeline=pipeline)

        self.assertEqual(outcome["status"], "success")
        self.assertEqual(outcome["reason"], "ok")
        task_id = outcome["task_id"]

        # DB 状态 success，且可在本人历史中看到
        self.assertEqual(self.db_status(task_id), "success")
        records = self.history.list_history(token)
        self.assertEqual([r.task_id for r in records], [task_id])
        self.assertEqual(records[0].result_size_bytes, len(b"translated-by-fake"))

        # 产物已原子归档到 tasks/<uuid>/result.pdf，work 目录已删除
        self.assertTrue(self.result_path(task_id).is_file())
        self.assertEqual(self.result_path(task_id).read_bytes(), b"translated-by-fake")
        self.assertFalse(self.work_exists(task_id))

        # 流水线恰好调用一次，输入为任务工作目录中的 source.pdf
        self.assertEqual(pipeline.translate_calls, 1)
        self.assertTrue(pipeline.last_call["file_path"].endswith("source.pdf"))
        self.assertEqual(pipeline.last_call["source_lang"], "en")
        self.assertEqual(pipeline.last_call["target_lang"], "zh")
        self.assertEqual(pipeline.last_call["output_mode"], "mono")

    def test_translate_failure_redacts_and_cleans(self):
        token = self.login()
        pipeline = FakePipeline(translate_result={"success": False, "error": "解析失败"})
        outcome = self.run_task(token, pipeline=pipeline)

        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "translate")
        self.assertEqual(outcome["message"], "解析失败")
        task_id = outcome["task_id"]

        self.assertEqual(self.db_status(task_id), "failed")
        self.assertFalse(self.result_path(task_id).exists())
        self.assertFalse(self.work_exists(task_id))
        record = self.history.list_history(token)[0]
        self.assertEqual(record.error_summary, "翻译失败，请重试。")
        self.assertFalse(self.ui.should_show_download(record))

    def test_precheck_failure_fails_task_without_translation(self):
        token = self.login()
        pipeline = FakePipeline(available=False)
        outcome = self.run_task(token, pipeline=pipeline)

        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "precheck")
        self.assertEqual(outcome["message"], "模型不可用（测试注入）")
        task_id = outcome["task_id"]

        self.assertEqual(self.db_status(task_id), "failed")
        self.assertFalse(self.work_exists(task_id))
        # 预检失败必须零翻译调用
        self.assertEqual(pipeline.translate_calls, 0)
        record = self.history.list_history(token)[0]
        self.assertEqual(record.status, "failed")

    def test_translate_exception_is_redacted_and_task_failed(self):
        token = self.login()
        pipeline = FakePipeline(translate_error=RuntimeError("secret-token-crash"))
        outcome = self.run_task(token, pipeline=pipeline)

        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "exception")
        self.assertEqual(outcome["message"], "翻译过程出现异常，请重试。")
        self.assertNotIn("secret-token-crash", outcome["message"])

        task_id = outcome["task_id"]
        self.assertEqual(self.db_status(task_id), "failed")
        self.assertFalse(self.work_exists(task_id))
        self.assertFalse(self.result_path(task_id).exists())

    def test_archive_failure_reports_fixed_message(self):
        from unittest.mock import patch
        token = self.login()
        pipeline = FakePipeline()

        with patch.object(self.history, "complete",
                          side_effect=self.ui.ArchiveError("任务归档失败，请重试。")):
            outcome = self.run_task(token, pipeline=pipeline)

        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["reason"], "archive")
        self.assertEqual(outcome["message"], "任务归档失败，请重试。")
        self.assertFalse(self.work_exists(outcome["task_id"]))

    def test_invalid_session_raises_access_denied(self):
        with self.assertRaises(self.state_mod.AccessDenied):
            self.run_task("forged-token")

    def test_revoked_session_mid_task_still_finalizes(self):
        token = self.login()
        pipeline = RevokingPipeline(self.store, token)
        outcome = self.run_task(token, pipeline=pipeline)

        # 会话在翻译途中被吊销：任务仍正常收尾归档，不卡 running
        self.assertEqual(outcome["status"], "success")
        self.assertEqual(self.db_status(outcome["task_id"]), "success")
        self.assertTrue(self.result_path(outcome["task_id"]).is_file())
        self.assertFalse(self.work_exists(outcome["task_id"]))


# --------------------------------------------------------------- 隔离与分页

class IsolationAndPaginationTests(IntegrationCase):
    def test_users_only_see_own_history(self):
        token_a = self.login("ou_alice", "用户甲")
        token_b = self.login("ou_bob", "用户乙")
        outcome_a = self.run_task(token_a, params=self.params(name="alpha.pdf"))
        outcome_b = self.run_task(token_b, params=self.params(name="beta.pdf"))

        ids_a = {r.task_id for r in self.history.list_history(token_a)}
        ids_b = {r.task_id for r in self.history.list_history(token_b)}
        self.assertEqual(ids_a, {outcome_a["task_id"]})
        self.assertEqual(ids_b, {outcome_b["task_id"]})

    def test_history_queries_never_touch_model(self):
        token = self.login()
        pipeline = FakePipeline()
        self.history.list_history(token)
        self.history.list_history(token, page=1, page_size=5)
        self.history.list_running(token)
        self.history.list_all_history(self.login("ou_admin", "管理员"))
        self.history.admin_stats(self.login("ou_admin", "管理员"))
        self.assertEqual(pipeline.translate_calls, 0)
        self.assertEqual(pipeline.quick_check_calls, 0)

    def test_pagination_boundary_45_items(self):
        token = self.login()
        for index in range(45):
            task = self.history.begin(token, f"batch-{index:02d}.pdf",
                                      "en", "zh", "mono", "direct")
            self.history.fail(task)
        self.assertEqual(len(self.history.list_history(token, page=0, page_size=20)), 20)
        self.assertEqual(len(self.history.list_history(token, page=1, page_size=20)), 20)
        self.assertEqual(len(self.history.list_history(token, page=2, page_size=20)), 5)
        self.assertEqual(self.history.list_history(token, page=3, page_size=20), [])


# ------------------------------------------------------------------ 管理员

class AdminTests(IntegrationCase):
    def setUp(self):
        super().setUp()
        self.token_a = self.login("ou_alice", "用户甲")
        self.token_b = self.login("ou_bob", "用户乙")
        self.admin = self.login("ou_admin", "管理员")
        self.run_task(self.token_a, params=self.params(name="alpha-report.pdf"))
        self.run_task(self.token_b,
                      pipeline=FakePipeline(translate_result={"success": False, "error": "失败"}),
                      params=self.params(name="beta-notes.docx"))

    def test_non_admin_cannot_list_all_history(self):
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.list_all_history(self.token_a)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.admin_stats(self.token_b)

    def test_admin_sees_all_with_owner_fields(self):
        records = self.history.list_all_history(self.admin)
        self.assertEqual(len(records), 2)
        by_name = {r.original_name: r for r in records}
        self.assertEqual(by_name["alpha-report.pdf"].owner_name, "用户甲")
        self.assertEqual(by_name["alpha-report.pdf"].owner_open_id, "ou_alice")
        self.assertEqual(by_name["alpha-report.pdf"].status, "success")
        self.assertEqual(by_name["beta-notes.docx"].owner_open_id, "ou_bob")
        self.assertEqual(by_name["beta-notes.docx"].status, "failed")

    def test_admin_filters_keyword_status_and_owner(self):
        self.assertEqual({r.original_name for r in self.history.list_all_history(
            self.admin, keyword="ALPHA")}, {"alpha-report.pdf"})
        self.assertEqual({r.original_name for r in self.history.list_all_history(
            self.admin, status="failed")}, {"beta-notes.docx"})
        self.assertEqual({r.original_name for r in self.history.list_all_history(
            self.admin, owner_open_id="ou_bob")}, {"beta-notes.docx"})

    def test_admin_stats_shape(self):
        stats = self.history.admin_stats(self.admin)
        self.assertEqual(set(stats), {
            "total_users", "total_tasks", "total_storage_bytes",
            "by_status", "running", "daily", "top_users"})
        self.assertEqual(stats["total_users"], 3)
        self.assertEqual(stats["total_tasks"], 2)
        self.assertEqual(stats["by_status"], {"success": 1, "failed": 1})
        self.assertEqual(stats["running"], 0)
        self.assertEqual(stats["total_storage_bytes"], len(b"translated-by-fake"))
        self.assertEqual(len(stats["daily"]), 7)
        self.assertTrue(all(set(entry) == {"date", "count"} for entry in stats["daily"]))
        self.assertLessEqual(len(stats["top_users"]), 5)
        top_ids = {entry["open_id"] for entry in stats["top_users"]}
        self.assertIn("ou_alice", top_ids)


# ------------------------------------------------------------- 展示辅助函数

class DisplayHelperTests(IntegrationCase):
    def _record(self, **overrides):
        base = dict(
            task_id="t", owner_id=1, original_name="a.pdf", source_lang="en",
            target_lang="zh", layout="mono", strategy="direct", status="success",
            created_at=1_800_000_000.0, finished_at=1_800_000_100.0,
            expires_at=1_800_604_900.0, error_code=None, error_summary=None,
            output_ext=".pdf", owner_name="n", owner_open_id="o",
            result_size_bytes=10)
        base.update(overrides)
        return self.ui.TaskRecord(**base)

    def test_download_link_only_for_success(self):
        self.assertTrue(self.ui.should_show_download(self._record(status="success")))
        self.assertFalse(self.ui.should_show_download(self._record(status="failed")))
        self.assertFalse(self.ui.should_show_download(self._record(status="running")))

    def test_lang_layout_and_time_labels(self):
        self.assertEqual(self.ui.lang_label("zh"), "中文")
        self.assertEqual(self.ui.lang_label("en"), "英语")
        self.assertEqual(self.ui.lang_label("ja"), "日语")
        self.assertEqual(self.ui.lang_label("de"), "德语")
        self.assertEqual(self.ui.lang_label("fr"), "fr")
        self.assertEqual(self.ui.layout_label("mono"), "纯译文")
        self.assertEqual(self.ui.layout_label("bilingual"), "双语")
        self.assertEqual(self.ui.format_local_time(None), "—")
        text = self.ui.format_local_time(1_800_000_100.0)
        self.assertRegex(text, r"^\d{2}-\d{2} \d{2}:\d{2}$")

    def test_strategy_label_only_for_pdf_sources(self):
        pdf_direct = self._record(original_name="a.pdf", strategy="direct")
        docx = self._record(original_name="a.docx", strategy="direct")
        self.assertEqual(self.ui.strategy_label(pdf_direct), "直接翻译")
        self.assertEqual(self.ui.strategy_label(docx), "—")


# ------------------------------------------------------------- 账号状态清理

class SessionStateTests(IntegrationCase):
    def test_account_switch_clears_user_state(self):
        state = {
            "_login_open_id": "ou_old",
            "_history_page": 3,
            "_admin_page": 1,
            "_uploader_file": object(),
            "_sidebar_settings": {
                "model_mode": "api",
                "api_key": "sk-secret",
                "api_base": "https://api.example.com",
            },
        }
        # 账号变化：清除用户态键并记录新身份
        self.assertTrue(self.ui.sync_session_user(state, "ou_new"))
        self.assertEqual(state["_login_open_id"], "ou_new")
        self.assertNotIn("_history_page", state)
        self.assertNotIn("_admin_page", state)
        self.assertNotIn("_uploader_file", state)
        # 侧边栏缓存保留非凭据设置，但 API 凭据被清除
        self.assertEqual(state["_sidebar_settings"].get("model_mode"), "api")
        self.assertNotIn("api_key", state["_sidebar_settings"])
        self.assertEqual(
            state["_sidebar_settings"].get("api_base"), "https://api.example.com")

        # 同一账号重复同步：无事发生（含已重新输入的凭据）
        state["_history_page"] = 2
        state["_sidebar_settings"]["api_key"] = "sk-again"
        self.assertFalse(self.ui.sync_session_user(state, "ou_new"))
        self.assertEqual(state["_history_page"], 2)
        self.assertEqual(state["_sidebar_settings"]["api_key"], "sk-again")

        # 再次切换：又清一次（页码与凭据一并清除）
        self.assertTrue(self.ui.sync_session_user(state, "ou_other"))
        self.assertNotIn("_history_page", state)
        self.assertNotIn("api_key", state["_sidebar_settings"])

    def test_account_switch_tolerates_missing_sidebar(self):
        # 侧边栏缓存尚未建立时切换账号不报错
        state = {"_login_open_id": "ou_old", "_history_page": 0}
        self.assertTrue(self.ui.sync_session_user(state, "ou_new"))
        self.assertNotIn("_history_page", state)

    def test_first_login_records_identity(self):
        state = {}
        self.assertTrue(self.ui.sync_session_user(state, "ou_first"))
        self.assertEqual(state["_login_open_id"], "ou_first")


# ------------------------------------------------------- 后台线程翻译与进度恢复

class BackgroundTranslationTests(IntegrationCase):
    """start_translation_task：立即返回 task_id，后台线程执行至终态。"""

    def tearDown(self):
        import gc
        import time as _time
        # 后台线程与轮询产生的 SQLite 短连接在 Windows 下句柄回收有延迟；
        # 等待线程收尾并强制 GC，避免临时目录清理时 state.db 被占用（WinError 32）。
        _time.sleep(0.2)
        gc.collect()

    def _wait_terminal(self, task_id, timeout=5.0):
        import time as _time
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            status = self.db_status(task_id)
            # 终态且工作目录已清理才算真正结束：cleanup_work 在 complete/fail
            # 之后的 finally 执行，与状态落库存在微小时间差。
            if status != "running" and not self.work_exists(task_id):
                return status
            _time.sleep(0.02)
        raise AssertionError("后台任务未在超时内结束并清理: " + task_id)

    def test_start_returns_running_task_and_saves_upload(self):
        import threading
        token = self.login()
        started = threading.Event()
        release = threading.Event()

        class BlockingPipeline(FakePipeline):
            def translate_file(self, **kwargs):
                started.set()
                release.wait(timeout=5)
                return super().translate_file(**kwargs)

        pipeline = BlockingPipeline()
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(b"payload"), self.params(), pipeline)
        self.assertIsInstance(task_id, str)
        # 后台翻译开始前，上传已同步落盘（刷新后 UploadedFile 失效的防护）
        self.assertTrue(started.wait(timeout=5))
        source = self.config.private_root / "tasks" / task_id / "work" / "source.pdf"
        self.assertTrue(source.is_file())
        self.assertEqual(source.read_bytes(), b"payload")
        release.set()
        self.assertEqual(self._wait_terminal(task_id), "success")

    def test_background_success_completes_and_cleans(self):
        token = self.login()
        pipeline = FakePipeline()
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertEqual(self._wait_terminal(task_id), "success")
        self.assertTrue(self.result_path(task_id).is_file())
        self.assertFalse(self.work_exists(task_id))
        self.assertEqual(pipeline.translate_calls, 1)
        self.assertEqual([r.task_id for r in self.history.list_history(token)], [task_id])

    def test_background_precheck_failure_fails_without_translate(self):
        token = self.login()
        pipeline = FakePipeline(available=False)
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertEqual(self._wait_terminal(task_id), "failed")
        self.assertEqual(pipeline.translate_calls, 0)
        self.assertFalse(self.work_exists(task_id))

    def test_background_translate_error_fails_and_cleans(self):
        token = self.login()
        pipeline = FakePipeline(translate_error=RuntimeError("boom"))
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertEqual(self._wait_terminal(task_id), "failed")
        self.assertFalse(self.work_exists(task_id))
        self.assertFalse(self.result_path(task_id).exists())

    def test_background_writes_progress_to_db(self):
        token = self.login()
        events = [("解析", 0, 4), ("翻译1", 1, 4), ("翻译2", 2, 4), ("收尾", 4, 4)]

        class ProgressPipeline(FakePipeline):
            def translate_file(self, **kwargs):
                callback = kwargs.get("progress_callback")
                if callback:
                    for step, cur, tot in events:
                        callback(step, cur, tot)
                return super().translate_file(**kwargs)

        pipeline = ProgressPipeline()
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertEqual(self._wait_terminal(task_id), "success")
        record = self.history._record(task_id)
        # 末次进度（final）必落库；complete 不覆盖进度列
        self.assertEqual(record.progress_current, 4)
        self.assertEqual(record.progress_total, 4)

    def test_start_with_invalid_session_raises_access_denied(self):
        with self.assertRaises(self.state_mod.AccessDenied):
            self.ui.start_translation_task(
                self.history, "forged-token", make_save_upload(),
                self.params(), FakePipeline())

    def test_background_cancelled_result_marks_cancelled_no_archive(self):
        # pipeline 将终止信号收敛为 error_code='cancelled' 的结果字典（真实路径）。
        token = self.login()
        pipeline = FakePipeline(
            translate_result={"success": False, "error_code": "cancelled"})
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertEqual(self._wait_terminal(task_id), "failed")
        record = self.history._record(task_id)
        self.assertEqual(record.error_code, "cancelled")
        self.assertFalse(self.result_path(task_id).exists())
        self.assertFalse(self.work_exists(task_id))

    def test_background_cancel_midway_raises_and_marks_cancelled(self):
        # 翻译进行中用户置取消标记，下一次进度回调 emit 抛 TranslationCancelled
        # （未被 pipeline 收敛的防御路径），后台线程应收敛为 cancelled 终态。
        import threading
        token = self.login()
        started = threading.Event()
        release = threading.Event()

        class CancelPipeline(FakePipeline):
            def translate_file(self, **kwargs):
                started.set()
                release.wait(timeout=5)
                callback = kwargs.get("progress_callback")
                if callback:
                    callback("翻译中", 1, 4)
                return super().translate_file(**kwargs)

        pipeline = CancelPipeline()
        task_id = self.ui.start_translation_task(
            self.history, token, make_save_upload(), self.params(), pipeline)
        self.assertTrue(started.wait(timeout=5))
        self.assertTrue(self.history.request_cancel(token, task_id))
        release.set()
        self.assertEqual(self._wait_terminal(task_id), "failed")
        record = self.history._record(task_id)
        self.assertEqual(record.error_code, "cancelled")
        self.assertFalse(self.result_path(task_id).exists())
        self.assertFalse(self.work_exists(task_id))


class ProgressThrottleTests(unittest.TestCase):
    """进度写库节流：按变化量与末次落库，抑制高频写。"""

    def test_throttle_writes_on_delta_and_final(self):
        ui = module("frontend.access_ui")
        writes = []

        class FakeHistory:
            def is_cancel_requested(self, task):
                return False

            def update_progress(self, task, step, current, total):
                writes.append((current, total))

        throttle = ui._ProgressThrottle(FakeHistory(), None, min_interval=9999.0, min_delta=0.5)
        throttle.emit("a", 0, 100)     # |0-(-1)|=1>=0.5 → 写
        throttle.emit("b", 10, 100)    # 0.1<0.5 → 抑制
        throttle.emit("c", 60, 100)    # |0.6-0|=0.6>=0.5 → 写
        throttle.emit("d", 70, 100)    # 0.1<0.5 → 抑制
        throttle.emit("e", 100, 100)   # 末次 → 写
        self.assertEqual(writes, [(0, 100), (60, 100), (100, 100)])

    def test_throttle_always_writes_final_even_small_delta(self):
        ui = module("frontend.access_ui")
        writes = []

        class FakeHistory:
            def is_cancel_requested(self, task):
                return False

            def update_progress(self, task, step, current, total):
                writes.append((current, total))

        throttle = ui._ProgressThrottle(FakeHistory(), None, min_interval=9999.0, min_delta=0.9)
        throttle.emit("a", 0, 10)      # 首次写
        throttle.emit("b", 10, 10)     # 末次必写（即使 delta 阈值大）
        self.assertEqual(writes[-1], (10, 10))


# ------------------------------------------------------- 并发上限原子拒绝

class ConcurrencyLimitTest(IntegrationCase):
    """begin() 达运行上限时原子拒绝（ConcurrencyLimitReached）。"""

    def setUp(self):
        super().setUp()
        from backend import concurrency
        concurrency._reset_for_test()
        self.concurrency = concurrency
        self.token = self.login()

    def tearDown(self):
        from backend import concurrency
        concurrency._reset_for_test()

    def _begin(self, token):
        p = self.params()
        return self.history.begin(token, p["original_name"], p["source_lang"],
                                  p["target_lang"], p["layout"], p["strategy"])

    def _running_count(self, token):
        uid = self.store.resolve_session(token).user_id
        with self.store.transaction() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE owner_id=? AND status='running'",
                (uid,)).fetchone()
        return row[0]

    def test_begin_rejects_over_limit(self):
        from backend.history import ConcurrencyLimitReached
        limit = self.concurrency.max_concurrent_tasks()
        for _ in range(limit):
            self._begin(self.token)
        # 超限提交应被拒绝
        with self.assertRaises(ConcurrencyLimitReached):
            self._begin(self.token)
        # 原子性：被拒后 running 行数仍等于上限（未产生第 limit+1 行）
        self.assertEqual(self._running_count(self.token), limit)
        # 磁盘无残留：tasks 目录下只有已成功 begin 的 limit 个任务目录
        tasks_dir = self.config.private_root / "tasks"
        entries = [e for e in tasks_dir.iterdir() if e.is_dir()]
        self.assertEqual(len(entries), limit)

    def test_limit_is_per_owner(self):
        limit = self.concurrency.max_concurrent_tasks()
        for _ in range(limit):
            self._begin(self.token)
        other = self.store.create_session("tenant-a", "ou_bob", "Bob")
        # 其他用户不受本人上限影响，begin 成功返回有效句柄
        handle = self._begin(other)
        self.assertIsNotNone(handle.task_id)
        self.assertTrue(handle.task_id)
        self.assertEqual(handle.owner_id,
                         self.store.resolve_session(other).user_id)


if __name__ == "__main__":
    unittest.main()
