"""本地身份及历史存储隔离测试：不加载真实配置、不访问网络。"""
import dataclasses
import hashlib
import importlib
import os
import sqlite3
import stat
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch


def module(name):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            raise AssertionError("基础模块尚未实现：" + name) from None
        raise


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mod = module("backend.access_config")
        self.env = {
            "TRANSLATOR_APP_ID": "test-app",
            "TRANSLATOR_APP_SECRET": "only-a-test-secret",
            "TRANSLATOR_ALLOWED_TENANTS": "tenant-a,tenant-b",
            "TRANSLATOR_UI_ORIGIN": "http://127.0.0.1:18502",
            "TRANSLATOR_ACCESS_ORIGIN": "http://127.0.0.1:18503",
            "TRANSLATOR_ALLOW_INSECURE_HTTP": "1",
            "TRANSLATOR_PRIVATE_ROOT": str(self.root / "private"),
        }

    def test_config_explicit_http_and_fixed_intervals(self):
        config = self.mod.AccessConfig.from_env(self.env)
        self.assertEqual(config.allowed_tenants, frozenset({"tenant-a", "tenant-b"}))
        self.assertEqual((config.session_seconds, config.retention_seconds,
                          config.oauth_seconds, config.cleanup_seconds),
                         (28800, 604800, 300, 300))
        self.assertTrue(self.mod.COOKIE_NAME)
        self.assertNotIn(self.env["TRANSLATOR_APP_SECRET"], repr(config))
        self.assertFalse(config.private_root.exists())
        self.assertTrue(dataclasses.is_dataclass(config))

    def test_missing_configuration_is_chinese_and_redacted(self):
        for key in ("TRANSLATOR_APP_ID", "TRANSLATOR_APP_SECRET", "TRANSLATOR_ALLOWED_TENANTS"):
            env = dict(self.env)
            env.pop(key)
            with self.subTest(key=key), self.assertRaises(ValueError) as caught:
                self.mod.AccessConfig.from_env(env)
            self.assertNotIn("only-a-test-secret", str(caught.exception))
            self.assertRegex(str(caught.exception), "[\u4e00-\u9fff]")

    def test_http_disabled_by_default_and_strict_boolean(self):
        for flag in (None, "0", "true", "yes", " 1"):
            env = dict(self.env)
            if flag is None:
                env.pop("TRANSLATOR_ALLOW_INSECURE_HTTP")
            else:
                env["TRANSLATOR_ALLOW_INSECURE_HTTP"] = flag
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                self.mod.AccessConfig.from_env(env)

    def test_origins_reject_path_userinfo_query_fragment_and_port_collision(self):
        for origin in ("http://127.0.0.1:18502", "http://127.0.0.2:18503",
                       "https://127.0.0.1:18503", "http://127.0.0.1:18503/access",
                       "http://u:p@127.0.0.1:18503", "http://127.0.0.1:18503?q=1",
                       "http://127.0.0.1:18503/#x", "http://127.0.0.1:0",
                       "http://127.0.0.1:18503?", "http://127.0.0.1:18503#"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                self.mod.AccessConfig.from_env(dict(self.env, TRANSLATOR_ACCESS_ORIGIN=origin))

    def test_http_public_addresses_and_unverified_hostnames_are_rejected(self):
        for host in ("8.8.8.8", "example.com", "169.254.1.2", "0.0.0.0", "100.64.1.2"):
            env = dict(self.env, TRANSLATOR_UI_ORIGIN=f"http://{host}:8502",
                       TRANSLATOR_ACCESS_ORIGIN=f"http://{host}:8503")
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.mod.AccessConfig.from_env(env)

    def test_http_private_addresses_and_loopback_are_allowed(self):
        for host in ("10.20.30.40", "10.1.2.3", "192.168.2.1", "localhost", "[::1]"):
            env = dict(self.env, TRANSLATOR_UI_ORIGIN=f"http://{host}:8502/",
                       TRANSLATOR_ACCESS_ORIGIN=f"http://{host}:8503/")
            self.assertFalse(self.mod.AccessConfig.from_env(env).ui_origin.endswith("/"))

    def test_default_https_requires_readable_certificate_and_key(self):
        env = {k: v for k, v in self.env.items()
               if k not in ("TRANSLATOR_UI_ORIGIN", "TRANSLATOR_ACCESS_ORIGIN",
                            "TRANSLATOR_ALLOW_INSECURE_HTTP")}
        with self.assertRaises(ValueError):
            self.mod.AccessConfig.from_env(env)
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        cert.write_text("测试证书占位，配置仅校验可读性", encoding="utf-8")
        key.write_text("测试私钥占位", encoding="utf-8")
        env.update(TRANSLATOR_TLS_CERTFILE=str(cert), TRANSLATOR_TLS_KEYFILE=str(key))
        config = self.mod.AccessConfig.from_env(env)
        self.assertEqual(config.ui_origin, "https://10.20.30.40:8502")
        self.assertEqual(config.access_origin, "https://10.20.30.40:8503")
        self.assertFalse(config.private_root.exists())
        with patch("pathlib.Path.open", side_effect=PermissionError("测试拒绝访问")):
            with self.assertRaises(ValueError):
                self.mod.AccessConfig.from_env(env)

    def test_unknown_prefixed_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            self.mod.AccessConfig.from_env(dict(self.env, TRANSLATOR_APP_SECRT="typo"))

    def test_dataclass_construction_cannot_bypass_validation(self):
        config = self.mod.AccessConfig.from_env(self.env)
        with self.assertRaises(ValueError):
            dataclasses.replace(config, allowed_tenants=frozenset())
        with self.assertRaises(ValueError):
            dataclasses.replace(config, ui_origin="http://evil.example:8502")

    def test_admin_ids_and_session_seconds_parsing(self):
        config = self.mod.AccessConfig.from_env(self.env)
        self.assertEqual(config.session_seconds, 28800)
        self.assertEqual(config.admin_user_ids, frozenset())
        self.assertFalse(config.dev_mode)
        config = self.mod.AccessConfig.from_env(
            dict(self.env, TRANSLATOR_ADMIN_USER_IDS="id-a, id-b"))
        self.assertEqual(config.admin_user_ids, frozenset({"id-a", "id-b"}))
        config = self.mod.AccessConfig.from_env(
            dict(self.env, TRANSLATOR_SESSION_SECONDS="7200"))
        self.assertEqual(config.session_seconds, 7200)
        for bad in ("60", "700000", "abc", "28800.5", "0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.mod.AccessConfig.from_env(
                    dict(self.env, TRANSLATOR_SESSION_SECONDS=bad))
        for bad in (True, "28800", 299, 604801):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dataclasses.replace(config, session_seconds=bad)

    def test_dev_mode_enabled_for_loopback_without_idp_keys(self):
        for host in ("localhost", "127.0.0.1", "[::1]"):
            env = {
                "TRANSLATOR_UI_ORIGIN": "http://%s:18502" % host,
                "TRANSLATOR_ACCESS_ORIGIN": "http://%s:18503" % host,
                "TRANSLATOR_PRIVATE_ROOT": str(self.root / "private"),
            }
            with self.subTest(host=host):
                config = self.mod.AccessConfig.from_env(env)
                self.assertTrue(config.dev_mode)
                self.assertEqual(config.app_id, "dev-local")
                self.assertEqual(config.app_secret, "dev-local-unused")
                self.assertEqual(config.allowed_tenants, frozenset({"dev-local"}))

    def test_dev_mode_requires_idp_for_non_loopback(self):
        for host in ("10.20.30.40", "8.8.8.8"):
            env = {
                "TRANSLATOR_UI_ORIGIN": "http://%s:8502" % host,
                "TRANSLATOR_ACCESS_ORIGIN": "http://%s:8503" % host,
                "TRANSLATOR_PRIVATE_ROOT": str(self.root / "private"),
            }
            with self.subTest(host=host), self.assertRaises(ValueError) as caught:
                self.mod.AccessConfig.from_env(env)
            self.assertRegex(str(caught.exception), "[\u4e00-\u9fff]")

    def test_partial_idp_configuration_is_rejected(self):
        for drop in (("TRANSLATOR_APP_ID",), ("TRANSLATOR_APP_SECRET",),
                     ("TRANSLATOR_ALLOWED_TENANTS",),
                     ("TRANSLATOR_APP_ID", "TRANSLATOR_APP_SECRET")):
            env = {k: v for k, v in self.env.items() if k not in drop}
            with self.subTest(drop=drop), self.assertRaises(ValueError) as caught:
                self.mod.AccessConfig.from_env(env)
            self.assertRegex(str(caught.exception), "[\u4e00-\u9fff]")

    def test_full_idp_disables_dev_mode_even_on_loopback(self):
        config = self.mod.AccessConfig.from_env(self.env)
        self.assertFalse(config.dev_mode)

    def test_translator_dev_mode_env_key_is_unknown(self):
        with self.assertRaises(ValueError):
            self.mod.AccessConfig.from_env(dict(self.env, TRANSLATOR_DEV_MODE="1"))


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.config_mod = module("backend.access_config")
        self.config = self.config_mod.AccessConfig(
            app_id="test-app", app_secret="only-a-test-secret",
            allowed_tenants=frozenset({"tenant-a", "tenant-b"}),
            ui_origin="http://127.0.0.1:18502", access_origin="http://127.0.0.1:18503",
            private_root=self.root / "private", allow_insecure_http=True,
        )
        self.state_mod = module("backend.state_store")
        self.store = self.state_mod.StateStore(self.config, clock=self.clock)

    def login(self, user="alice", tenant="tenant-a"):
        return self.store.create_session(tenant, user, "相同显示名")

    def query(self, sql, args=()):
        with self.store.transaction() as connection:
            return connection.execute(sql, args).fetchall()


class StateTests(StoreCase):
    def test_migration_and_connection_pragmas(self):
        with self.store.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 5)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertGreater(connection.execute("PRAGMA busy_timeout").fetchone()[0], 0)
        self.assertEqual(self.store.db_path.parent, self.config.private_root / "db")

    def test_valid_forged_and_exact_expiry_session(self):
        token = self.login()
        principal = self.store.resolve_session(token)
        self.assertEqual((principal.app_id, principal.tenant_key, principal.open_id),
                         ("test-app", "tenant-a", "alice"))
        for bad in (None, "", "forged", token + "x", 123):
            self.assertIsNone(self.store.resolve_session(bad))
        self.clock.advance(28799.999)
        self.assertIsNotNone(self.store.resolve_session(token))
        self.clock.advance(0.001)
        self.assertIsNone(self.store.resolve_session(token))

    def test_sessions_store_only_hashes(self):
        token = self.login()
        row = dict(self.query("SELECT * FROM sessions")[0])
        self.assertEqual(row["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertNotIn(token, repr(row))
        self.assertNotIn("token", row)

    def test_tenant_denied_without_creating_user(self):
        with self.assertRaises(self.state_mod.AccessDenied):
            self.login(tenant="unapproved")
        self.assertEqual(self.query("SELECT count(*) FROM users")[0][0], 0)

    def test_user_identity_is_app_tenant_openid_tuple(self):
        a = self.store.resolve_session(self.login())
        b = self.store.resolve_session(self.login())
        c = self.store.resolve_session(self.login(tenant="tenant-b"))
        self.assertEqual(a.user_id, b.user_id)
        self.assertNotEqual(a.user_id, c.user_id)
        other = self.state_mod.StateStore(dataclasses.replace(self.config, app_id="other-app"), self.clock)
        d = other.resolve_session(other.create_session("tenant-a", "alice", "同名"))
        self.assertNotEqual(a.user_id, d.user_id)

    def test_rotate_and_revoke_session(self):
        first = self.login()
        second = self.store.create_session("tenant-a", "alice", "新名字", previous_token=first)
        self.assertIsNone(self.store.resolve_session(first))
        self.assertEqual(self.store.resolve_session(second).display_name, "新名字")
        self.store.revoke_session(second)
        self.assertIsNone(self.store.resolve_session(second))

    def test_revoke_all_requires_live_session_not_user_id(self):
        a, a2, b = self.login(), self.login(), self.login("bob")
        self.store.revoke_user_sessions(a)
        self.assertIsNone(self.store.resolve_session(a2))
        self.assertIsNotNone(self.store.resolve_session(b))
        with self.assertRaises(self.state_mod.AccessDenied):
            self.store.revoke_user_sessions(self.store.resolve_session(b).user_id)

    def test_csrf_is_session_bound_and_revalidated(self):
        a, b = self.login(), self.login("bob")
        csrf = self.store.csrf_token(a)
        self.assertNotEqual(csrf, a)
        self.assertTrue(self.store.verify_csrf(a, csrf))
        self.assertFalse(self.store.verify_csrf(b, csrf))
        self.store.revoke_session(a)
        self.assertFalse(self.store.verify_csrf(a, csrf))
        with self.assertRaises(self.state_mod.AccessDenied):
            self.store.csrf_token(a)

    def test_restart_recognizes_identity_and_app_boundary(self):
        token = self.login()
        restarted = self.state_mod.StateStore(self.config, self.clock)
        self.assertEqual(restarted.resolve_session(token), self.store.resolve_session(token))
        foreign = self.state_mod.StateStore(dataclasses.replace(self.config, app_id="other"), self.clock)
        self.assertIsNone(foreign.resolve_session(token))
        denied = self.state_mod.StateStore(dataclasses.replace(self.config, allowed_tenants={"tenant-b"}), self.clock)
        self.assertIsNone(denied.resolve_session(token))

    def test_oauth_hashes_browser_binding_and_one_shot(self):
        state = self.store.create_oauth_state("browser-a", "v" * 43)
        row = dict(self.query("SELECT * FROM oauth_pending")[0])
        self.assertEqual(row["state_hash"], hashlib.sha256(state.encode()).hexdigest())
        self.assertNotIn("browser-a", repr(row))
        self.assertEqual(row["verifier"], "v" * 43)
        self.assertIsNone(self.store.consume_oauth_state(state, "browser-b"))
        self.assertIsNone(self.store.consume_oauth_state(state, "browser-a"))
        state = self.store.create_oauth_state("browser-a", "v" * 43)
        self.assertEqual(self.store.consume_oauth_state(state, "browser-a"), "v" * 43)
        self.assertIsNone(self.store.consume_oauth_state(state, "browser-a"))

    def test_oauth_expiry_invalid_verifier_and_parallel_consumption(self):
        with self.assertRaises(ValueError):
            self.store.create_oauth_state("", "bad")
        state = self.store.create_oauth_state("browser", "x" * 43)
        self.clock.advance(300)
        self.assertIsNone(self.store.consume_oauth_state(state, "browser"))
        state = self.store.create_oauth_state("browser", "x" * 43)
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.store.consume_oauth_state(state, "browser"), range(8)))
        self.assertEqual(results.count("x" * 43), 1)

    def test_auth_cleanup_removes_expired_and_revoked_entries(self):
        token = self.login()
        self.store.create_oauth_state("browser", "v" * 43)
        self.store.revoke_session(token)
        self.clock.advance(300)
        self.store.cleanup_expired()
        self.assertEqual(self.query("SELECT count(*) FROM sessions")[0][0], 0)
        self.assertEqual(self.query("SELECT count(*) FROM oauth_pending")[0][0], 0)
        self.assertEqual(self.query("SELECT count(*) FROM users")[0][0], 1)

    def test_private_root_and_database_reparse_are_rejected(self):
        for blocked in (self.config.private_root, self.store.db_path.parent, self.store.db_path):
            real_lstat = Path.lstat
            def fake_lstat(path, *args, **kwargs):
                value = real_lstat(path, *args, **kwargs)
                if path == blocked:
                    class Reparse:
                        st_mode = value.st_mode
                        st_nlink = value.st_nlink
                        st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
                    return Reparse()
                return value
            with self.subTest(path=blocked), patch.object(Path, "lstat", fake_lstat):
                with self.assertRaises(self.state_mod.UnsafePath):
                    self.state_mod.StateStore(self.config, self.clock)

    def test_is_admin_whitelist_and_dev_mode(self):
        admin_config = dataclasses.replace(self.config, admin_user_ids=frozenset({"admin-1"}))
        store = self.state_mod.StateStore(admin_config, self.clock)
        normal = store.create_session("tenant-a", "alice", "普通用户")
        admin = store.create_session("tenant-a", "admin-1", "管理员")
        self.assertFalse(store.is_admin(store.resolve_session(normal)))
        self.assertTrue(store.is_admin(store.resolve_session(admin)))
        self.assertFalse(self.store.is_admin(self.store.resolve_session(self.login())))
        dev_store = self.state_mod.StateStore(
            dataclasses.replace(self.config, dev_mode=True), self.clock)
        anyone = dev_store.create_session("tenant-a", "alice", "普通用户")
        self.assertTrue(dev_store.is_admin(dev_store.resolve_session(anyone)))

    def test_dev_mode_store_accepts_local_login(self):
        config = self.config_mod.AccessConfig.from_env({
            "TRANSLATOR_UI_ORIGIN": "http://127.0.0.1:18502",
            "TRANSLATOR_ACCESS_ORIGIN": "http://127.0.0.1:18503",
            "TRANSLATOR_PRIVATE_ROOT": str(self.root / "dev-private"),
        })
        self.assertTrue(config.dev_mode)
        store = self.state_mod.StateStore(config, self.clock)
        token = store.create_session("dev-local", "dev-user", "本地开发")
        principal = store.resolve_session(token)
        self.assertIsNotNone(principal)
        self.assertEqual(principal.open_id, "dev-user")
        self.assertTrue(store.is_admin(principal))


class HistoryTests(StoreCase):
    def setUp(self):
        super().setUp()
        # 管理员场景：open_id=admin 的用户进入白名单，其余行为不变。
        self.config = dataclasses.replace(self.config, admin_user_ids=frozenset({"admin"}))
        self.store = self.state_mod.StateStore(self.config, self.clock)
        self.history_mod = module("backend.history")
        self.history = self.history_mod.HistoryService(self.store, self.clock)
        self.a, self.b = self.login(), self.login("bob")
        self.admin = self.login("admin")

    def begin(self, token=None, name="same.pdf", strategy="direct"):
        return self.history.begin(token or self.a, name, "en", "zh", "mono", strategy)

    def finish(self, task):
        task.staging_path.write_bytes(b"test-document")
        return self.history.complete(task)

    def renew(self):
        self.a, self.b = self.login(), self.login("bob")

    def test_same_filename_has_unique_owner_scoped_paths(self):
        a, b = self.begin(), self.begin(self.b)
        self.assertNotEqual(a.task_id, b.task_id)
        self.assertEqual(str(uuid.UUID(a.task_id)), a.task_id)
        self.assertNotEqual(a.workdir, b.workdir)
        self.assertEqual(a.input_path, a.workdir / "source.pdf")
        self.assertEqual(a.staging_path, a.workdir / "output.pdf")
        self.assertEqual(a.workdir.parent.parent, self.config.private_root / "tasks")
        self.finish(a)
        self.finish(b)
        self.assertEqual(len(self.history.list_history(self.a)), 1)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, b.task_id)

    def test_name_sanitization_does_not_become_storage_path(self):
        task = self.begin(name="C:\\fake\\..\\../../folder/report\r\n\x00.pdf")
        self.assertEqual(task.original_name, "report.pdf")
        self.assertEqual(task.input_path.name, "source.pdf")
        self.assertNotIn("report", str(task.workdir))

    def test_handle_is_frozen_and_forged_owner_cannot_finalize(self):
        task = self.begin()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            task.owner_id = 999
        fake = dataclasses.replace(task, owner_id=self.store.resolve_session(self.b).user_id)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.fail(fake)
        self.assertEqual(len(self.history.list_running(self.a)), 1)

    def test_expired_begin_and_invalid_options_are_rejected_without_task(self):
        for name, strategy in (("bad.exe", "direct"), ("doc.pdf", "invalid")):
            with self.assertRaises(ValueError):
                self.begin(name=name, strategy=strategy)
        with self.assertRaises(ValueError):
            self.history.begin(self.a, "doc.pdf", "en", "zh", "invalid", "direct")
        self.store.revoke_session(self.a)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.begin()
        self.assertEqual(self.query("SELECT count(*) FROM tasks")[0][0], 0)

    def test_complete_survives_old_session_but_read_requires_new_session(self):
        task = self.begin()
        self.clock.advance(28800)
        self.finish(task)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, task.task_id)
        self.renew()
        self.assertEqual(self.history.get_download(self.a, task.task_id).path.read_bytes(), b"test-document")

    def test_success_download_metadata_and_retention_starts_at_finish(self):
        task = self.begin(name="abc.DOCX")
        self.assertEqual(task.staging_path.suffix, ".docx")
        self.clock.advance(100)
        record = self.finish(task)
        self.assertEqual(record.status, "success")
        self.assertEqual(record.finished_at, self.clock())
        self.assertEqual(record.expires_at, self.clock() + 604800)
        download = self.history.get_download(self.a, task.task_id)
        self.assertEqual(download.path.name, "result.docx")
        self.assertEqual(download.download_name, "abc_translated.docx")
        self.assertEqual(download.mime, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertEqual(download.expires_at, record.expires_at)
        self.assertFalse(task.staging_path.exists())

    def test_all_supported_extensions_and_bilingual_download_name(self):
        for ext in (".pdf", ".docx", ".pptx", ".xlsx"):
            task = self.history.begin(self.a, "doc" + ext, "auto", "de", "bilingual", "direct")
            self.finish(task)
            download = self.history.get_download(self.a, task.task_id)
            self.assertEqual(download.path.suffix, ext)
            self.assertEqual(download.download_name, "doc_translated_bilingual" + ext)

    def test_list_pagination_terminal_only_and_running_separate(self):
        running = self.begin()
        finished = []
        for _ in range(23):
            task = self.begin()
            self.history.fail(task)
            finished.append(task.task_id)
            self.clock.advance(1)
        first, second = self.history.list_history(self.a), self.history.list_history(self.a, page=1)
        self.assertEqual(len(first), 20)
        self.assertEqual(len(second), 3)
        self.assertEqual(first[0].task_id, finished[-1])
        self.assertFalse({x.task_id for x in first} & {x.task_id for x in second})
        self.assertEqual([x.task_id for x in self.history.list_running(self.a)], [running.task_id])
        for kwargs in ({"page": -1}, {"page_size": 0}, {"page_size": 101}, {"page": True}):
            with self.assertRaises(ValueError):
                self.history.list_history(self.a, **kwargs)

    def test_seven_day_exact_boundary_before_physical_cleanup(self):
        task = self.begin()
        self.finish(task)
        self.clock.advance(604799.999)
        self.renew()
        self.assertEqual(len(self.history.list_history(self.a)), 1)
        self.clock.advance(0.001)
        self.assertEqual(self.history.list_history(self.a), [])
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, task.task_id)
        self.assertTrue(task.workdir.parent.exists())

    def test_list_and_download_revalidate_session_instead_of_user_id(self):
        task = self.begin()
        self.finish(task)
        user_id = self.store.resolve_session(self.a).user_id
        for token in (user_id, "forged", self.b):
            with self.assertRaises(self.state_mod.AccessDenied):
                self.history.get_download(token, task.task_id)
        self.store.revoke_session(self.a)
        for call in (self.history.list_history, self.history.list_running):
            with self.assertRaises(self.state_mod.AccessDenied):
                call(self.a)

    def test_failure_is_redacted_no_result_and_cleanup_only_own_work(self):
        task, other = self.begin(), self.begin(self.b)
        task.staging_path.write_bytes(b"partial")
        (task.workdir / "convert.docx").write_bytes(b"temporary")
        record = self.history.fail(task, "secret-password-in-exception")
        self.assertEqual(record.error_code, "translation_failed")
        self.assertEqual(record.error_summary, "翻译失败，请重试。")
        self.assertNotIn("secret-password", repr(self.query("SELECT * FROM tasks")))
        self.assertFalse((task.workdir.parent / "result.pdf").exists())
        self.history.cleanup_work(task)
        self.history.cleanup_work(task)
        self.assertFalse(task.workdir.exists())
        self.assertTrue(other.workdir.exists())
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, task.task_id)

    def test_fail_scan_unreadable_sets_specific_summary(self):
        task = self.begin()
        record = self.history.fail_scan_unreadable(task)
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "scan_unreadable")
        self.assertEqual(record.error_summary,
                         "扫描件未能识别出有效文字，请确认扫描件清晰度，或改用含可复制文字层的 PDF。")

    def test_fail_empty_document_sets_specific_summary(self):
        task = self.begin()
        record = self.history.fail_empty_document(task)
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "empty_document")
        self.assertIn("未提取到可翻译文字", record.error_summary)

    def test_input_size_recorded_on_success_and_failure(self):
        ok = self.begin()
        ok.input_path.write_bytes(b"a" * 2048)
        self.finish(ok)
        bad = self.begin()
        bad.input_path.write_bytes(b"b" * 512)
        self.history.fail(bad)
        missing = self.begin()
        self.finish(missing)
        connection = sqlite3.connect(self.store.db_path)
        try:
            sizes = dict(connection.execute(
                "SELECT task_id, input_size_bytes FROM tasks").fetchall())
        finally:
            connection.close()
        self.assertEqual(sizes[ok.task_id], 2048)
        self.assertEqual(sizes[bad.task_id], 512)
        self.assertEqual(sizes[missing.task_id], 0)

    def test_atomic_rename_precedes_success_database_commit(self):
        task = self.begin()
        task.staging_path.write_bytes(b"complete")
        replace = os.replace
        def inspect_replace(source, target):
            with sqlite3.connect(self.store.db_path) as connection:
                self.assertEqual(connection.execute("SELECT status FROM tasks WHERE task_id=?", (task.task_id,)).fetchone()[0], "running")
            self.assertTrue(Path(source).is_file())
            self.assertFalse(Path(target).exists())
            replace(source, target)
        with patch.object(self.history_mod.os, "replace", side_effect=inspect_replace) as operation:
            self.history.complete(task)
        operation.assert_called_once()

    def test_archive_commit_failure_removes_result_and_cannot_report_success(self):
        task = self.begin()
        task.staging_path.write_bytes(b"complete")
        real_transaction = self.store.transaction
        calls = 0
        @contextmanager
        def failing_commit():
            nonlocal calls
            calls += 1
            with real_transaction() as connection:
                yield connection
                if calls == 1:
                    raise sqlite3.OperationalError("secret-from-database")
        with patch.object(self.store, "transaction", failing_commit):
            with self.assertRaises(self.history_mod.ArchiveError) as caught:
                self.history.complete(task)
        self.assertNotIn("secret-from-database", str(caught.exception))
        self.assertFalse((task.workdir.parent / "result.pdf").exists())
        self.assertNotEqual(self.query("SELECT status FROM tasks WHERE task_id=?", (task.task_id,))[0][0], "success")

    def test_rename_failure_is_failed_and_never_downloadable(self):
        task = self.begin()
        task.staging_path.write_bytes(b"complete")
        with patch.object(self.history_mod.os, "replace", side_effect=PermissionError("文件被占用")):
            with self.assertRaises(self.history_mod.ArchiveError):
                self.history.complete(task)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, task.task_id)

    def test_completion_rejects_outside_wrong_extension_and_missing_output(self):
        outside = self.root / "outside.pdf"
        outside.write_bytes(b"keep")
        for variant in ("outside", "extension", "missing"):
            task = self.begin()
            path = outside if variant == "outside" else task.workdir / ("bad.exe" if variant == "extension" else "output.pdf")
            if variant == "extension":
                path.write_bytes(b"bad")
            with self.subTest(variant=variant), self.assertRaises(self.history_mod.ArchiveError):
                self.history.complete(task, path)
        self.assertEqual(outside.read_bytes(), b"keep")

    def test_download_rejects_corrupt_relpath_extension_and_unknown_uuid(self):
        task = self.begin()
        self.finish(task)
        original = self.query("SELECT result_relpath FROM tasks WHERE task_id=?", (task.task_id,))[0][0]
        for path in ("../outside.pdf", str(self.root / "outside.pdf"), "tasks/" + task.task_id + "/result.exe"):
            with self.store.transaction() as connection:
                connection.execute("UPDATE tasks SET result_relpath=? WHERE task_id=?", (path, task.task_id))
            with self.assertRaises(self.state_mod.AccessDenied):
                self.history.get_download(self.a, task.task_id)
        with self.store.transaction() as connection:
            connection.execute("UPDATE tasks SET result_relpath=?,output_ext='.exe' WHERE task_id=?", (original, task.task_id))
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, task.task_id)
        for task_id in ("../outside", "not-a-uuid", str(uuid.uuid4())):
            with self.assertRaises(self.state_mod.AccessDenied):
                self.history.get_download(self.a, task_id)

    def test_download_reparse_and_symlink_are_rejected_without_following(self):
        task = self.begin()
        self.finish(task)
        download = self.history.get_download(self.a, task.task_id)
        real_lstat = Path.lstat
        for kind in ("reparse", "symlink"):
            def fake_lstat(path, *args, **kwargs):
                value = real_lstat(path, *args, **kwargs)
                if path == download.path:
                    class Unsafe:
                        st_mode = stat.S_IFLNK if kind == "symlink" else value.st_mode
                        st_nlink = 1
                        st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT if kind == "reparse" else 0
                    return Unsafe()
                return value
            with patch.object(Path, "lstat", fake_lstat):
                with self.assertRaises(self.state_mod.AccessDenied):
                    self.history.get_download(self.a, task.task_id)

    def test_cleanup_expired_busy_file_keeps_metadata_for_retry(self):
        task = self.begin()
        self.finish(task)
        self.clock.advance(604800)
        self.renew()
        with patch.object(self.history, "_remove_task_dir", side_effect=PermissionError("文件被占用")):
            self.assertEqual(self.history.cleanup_expired(), 0)
        self.assertEqual(len(self.query("SELECT * FROM tasks")), 1)
        self.assertEqual(self.history.list_history(self.a), [])
        self.assertEqual(self.history.cleanup_expired(), 1)
        self.assertEqual(self.query("SELECT * FROM tasks"), [])
        self.assertFalse(task.workdir.parent.exists())

    def test_cleanup_preserves_running_legacy_and_non_uuid_directories(self):
        running = self.begin()
        legacy = self.root / "old-system-tmp"
        legacy.mkdir()
        (legacy / "keep").write_text("keep")
        unknown = self.config.private_root / "tasks" / "not-a-task"
        unknown.mkdir()
        orphan = self.config.private_root / "tasks" / str(uuid.uuid4())
        orphan.mkdir()
        (orphan / "leftover").write_text("old")
        self.clock.advance(700000)
        self.history.cleanup_expired()
        self.assertTrue(running.workdir.exists())
        self.assertTrue(legacy.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(orphan.exists())

    def test_cleanup_reparse_directory_keeps_outside_and_metadata(self):
        task = self.begin()
        self.finish(task)
        self.clock.advance(604800)
        real_lstat = Path.lstat
        def fake_lstat(path, *args, **kwargs):
            value = real_lstat(path, *args, **kwargs)
            if path == task.workdir:
                class Reparse:
                    st_mode = value.st_mode
                    st_nlink = value.st_nlink
                    st_file_attributes = stat.FILE_ATTRIBUTE_REPARSE_POINT
                return Reparse()
            return value
        with patch.object(Path, "lstat", fake_lstat):
            self.assertEqual(self.history.cleanup_expired(), 0)
        self.assertEqual(len(self.query("SELECT * FROM tasks")), 1)
        self.assertTrue(task.workdir.exists())

    def test_restart_does_not_recover_running_implicitly(self):
        task = self.begin()
        task.staging_path.write_bytes(b"partial")
        restarted_store = self.state_mod.StateStore(self.config, self.clock)
        restarted = self.history_mod.HistoryService(restarted_store, self.clock)
        self.assertEqual(len(restarted.list_running(self.a)), 1)
        with self.assertRaises(ValueError):
            restarted.recover_interrupted()
        self.assertEqual(restarted.recover_interrupted(confirmed_stopped=True), 1)
        record = restarted.list_history(self.a)[0]
        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "interrupted")
        self.assertFalse(task.workdir.exists())
        self.assertEqual(restarted.recover_interrupted(confirmed_stopped=True), 0)

    def test_double_finalization_cannot_overwrite_completed_result(self):
        task = self.begin()
        self.finish(task)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.complete(task)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.fail(task)
        self.assertEqual(self.history.get_download(self.a, task.task_id).path.read_bytes(), b"test-document")

    def test_restart_history_and_download_do_not_need_ui_state(self):
        task = self.begin()
        self.finish(task)
        self.history.cleanup_work(task)
        new_store = self.state_mod.StateStore(self.config, self.clock)
        new_service = self.history_mod.HistoryService(new_store, self.clock)
        self.assertEqual(new_service.list_history(self.a)[0].task_id, task.task_id)
        self.assertEqual(new_service.get_download(self.a, task.task_id).path.read_bytes(), b"test-document")

    def test_list_all_history_admin_only_with_filters_and_pagination(self):
        a_done = self.begin(name="report-a.pdf")
        self.finish(a_done)
        self.clock.advance(1)
        b_done = self.begin(self.b, name="notes-b.pdf")
        self.finish(b_done)
        self.clock.advance(1)
        b_failed = self.begin(self.b, name="broken-b.pdf")
        self.history.fail(b_failed)
        running = self.begin(name="running-a.pdf")
        records = self.history.list_all_history(self.admin)
        self.assertEqual([r.task_id for r in records],
                         [b_failed.task_id, b_done.task_id, a_done.task_id])
        by_id = {r.task_id: r for r in records}
        self.assertEqual(by_id[a_done.task_id].owner_open_id, "alice")
        self.assertEqual(by_id[a_done.task_id].owner_name, "相同显示名")
        self.assertEqual(by_id[b_done.task_id].owner_open_id, "bob")
        self.assertEqual(by_id[b_failed.task_id].owner_open_id, "bob")
        for token in (self.a, self.b, "forged"):
            with self.assertRaises(self.state_mod.AccessDenied):
                self.history.list_all_history(token)
        self.assertEqual({r.task_id for r in self.history.list_all_history(
            self.admin, keyword="REPORT-A")}, {a_done.task_id})
        self.assertEqual({r.task_id for r in self.history.list_all_history(
            self.admin, keyword="b")}, {b_done.task_id, b_failed.task_id})
        self.assertEqual({r.task_id for r in self.history.list_all_history(
            self.admin, status="success")}, {a_done.task_id, b_done.task_id})
        self.assertEqual({r.task_id for r in self.history.list_all_history(
            self.admin, status="failed")}, {b_failed.task_id})
        self.assertEqual({r.task_id for r in self.history.list_all_history(
            self.admin, owner_open_id="bob")}, {b_done.task_id, b_failed.task_id})
        self.assertEqual([r.task_id for r in self.history.list_all_history(
            self.admin, page=0, page_size=2)], [b_failed.task_id, b_done.task_id])
        self.assertEqual([r.task_id for r in self.history.list_all_history(
            self.admin, page=1, page_size=2)], [a_done.task_id])
        for kwargs in ({"page": -1}, {"page_size": 0}, {"page_size": 101}, {"page": True}):
            with self.assertRaises(ValueError):
                self.history.list_all_history(self.admin, **kwargs)

    def test_admin_stats_exact_aggregates_from_sql(self):
        import datetime
        base = self.clock.now
        today = datetime.datetime.fromtimestamp(base).date()
        day = datetime.timedelta(days=1)
        # 8 天前完成任务：已过保留期，不计入任何统计。
        self.clock.now = base - 8 * 86400 - 100
        old = self.begin(self.b, name="old-bob.pdf")
        self.finish(old)
        # 6 天前（today-6 同时刻）。
        self.clock.now = base - 6 * 86400
        week = self.begin(name="week-alice.pdf")
        self.finish(week)
        # 昨天。
        self.clock.now = base - 86400
        yesterday = self.begin(self.b, name="yesterday-bob.pdf")
        self.finish(yesterday)
        # 今天：alice 三个成功、bob 一个成功一个失败、另一个运行中。
        self.clock.now = base
        for name in ("today-a1.pdf", "today-a2.pdf", "today-a3.pdf"):
            self.finish(self.begin(name=name))
            self.clock.advance(1)
        self.finish(self.begin(self.b, name="today-b1.pdf"))
        self.clock.advance(1)
        self.history.fail(self.begin(self.b, name="today-b2.pdf"))
        self.begin(name="running.pdf")
        stats = self.history.admin_stats(self.admin)
        self.assertEqual(stats["total_users"], 3)
        self.assertEqual(stats["total_tasks"], 7)
        self.assertEqual(stats["total_storage_bytes"], 78)
        self.assertEqual(stats["by_status"], {"success": 6, "failed": 1})
        self.assertEqual(stats["running"], 1)
        self.assertEqual(stats["daily"], [
            {"date": str(today - 6 * day), "count": 1},
            {"date": str(today - 5 * day), "count": 0},
            {"date": str(today - 4 * day), "count": 0},
            {"date": str(today - 3 * day), "count": 0},
            {"date": str(today - 2 * day), "count": 0},
            {"date": str(today - 1 * day), "count": 1},
            {"date": str(today), "count": 5},
        ])
        self.assertEqual(stats["top_users"], [
            {"open_id": "alice", "name": "相同显示名", "tasks": 4, "storage_bytes": 52},
            {"open_id": "bob", "name": "相同显示名", "tasks": 3, "storage_bytes": 26},
        ])
        for token in (self.a, self.b, "forged"):
            with self.assertRaises(self.state_mod.AccessDenied):
                self.history.admin_stats(token)

    def test_admin_can_download_others_result(self):
        b_task = self.begin(self.b, name="b-doc.pdf")
        self.finish(b_task)
        download = self.history.get_download(self.admin, b_task.task_id)
        self.assertEqual(download.path.read_bytes(), b"test-document")
        self.assertEqual(download.download_name, "b-doc_translated.pdf")
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download(self.a, b_task.task_id)
        with self.assertRaises(self.state_mod.AccessDenied):
            self.history.get_download("forged", b_task.task_id)

    def test_task_record_owner_and_size_fields(self):
        task = self.begin(name="size.pdf")
        record = self.finish(task)
        self.assertEqual(record.result_size_bytes, 13)
        self.assertEqual(record.owner_open_id, "alice")
        self.assertEqual(record.owner_name, "相同显示名")
        failed = self.begin(name="fail.pdf")
        failed_record = self.history.fail(failed)
        self.assertEqual(failed_record.result_size_bytes, 0)
        listed = self.history.list_history(self.a)
        self.assertEqual([r.result_size_bytes for r in listed], [0, 13])
        self.assertTrue(all(r.owner_open_id == "alice" for r in listed))
        self.assertTrue(all(r.owner_name == "相同显示名" for r in listed))


if __name__ == "__main__":
    unittest.main()
