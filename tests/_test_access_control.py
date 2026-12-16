import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

# -*- coding: utf-8 -*-
"""访问控制服务与飞书认证的离线单元测试。

覆盖范围（对应用户验收清单）：
1. 未登录的 /auth/me、/downloads/*、/api/admin/* 行为
2. 完整 OAuth 登录流（302 授权页 + 绑定 Cookie + 303 回跳 + 会话 Cookie 属性）
3. state 攻击防护（无绑定/错误绑定/重放/拒绝授权）
4. 换码与用户信息失败、租户白名单拒绝
5. 登出后会话失效
6. 下载矩阵（属主/他人/管理员/过期/HEAD/Range/响应头）
7. 管理员端点（门禁、列表、过滤、统计、分页校验）
8. dev_mode 直登
9. 会话跨应用重建持久化
10. 开放重定向防护
11. 启动维护（中断恢复 + 过期清理）
12. PKCE 向量与 FeishuClient 的 MockTransport 单元测试

运行：.\\.venv\\Scripts\\python.exe -m unittest _test_access_control -v
"""
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import httpx
from starlette.testclient import TestClient

from backend.access_config import AccessConfig
from backend.access_service import create_app
from backend.feishu_auth import (
    FeishuAuthError,
    FeishuClient,
    generate_verifier,
    pkce_s256_challenge,
)
from backend.history import HistoryService
from backend.state_store import StateStore

UI_ORIGIN = "http://127.0.0.1:18502"
ACCESS_ORIGIN = "http://127.0.0.1:18503"
SESSION_COOKIE = "translator_session"
BIND_COOKIE = "translator_oauth_bind"
RETRY_COOKIE = "translator_login_retry"
FIXED_MESSAGES = {"飞书登录失败，请重试", "飞书用户信息无效"}


# --------------------------------------------------------------------- 基础设施

class FakeClock:
    """可控时钟：store / history / app 共用同一实例。"""

    def __init__(self, now=1_700_000_000.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class FakeFeishu:
    """可编程的飞书客户端假件：记录调用、可注入失败；授权 URL 委托真实实现。"""

    def __init__(self, config):
        self._real = FeishuClient(config)
        self.exchange_calls = []
        self.user_info_calls = []
        self.next_token = ("unit-access-token", 7200)
        self.next_user = ("ou-alice", "tenant-a", "Alice")
        self.exchange_error = None
        self.user_info_error = None

    def authorization_url(self, state, code_challenge):
        return self._real.authorization_url(state, code_challenge)

    def exchange(self, code, code_verifier):
        self.exchange_calls.append((code, code_verifier))
        if self.exchange_error is not None:
            raise self.exchange_error
        return self.next_token

    def user_info(self, access_token):
        self.user_info_calls.append(access_token)
        if self.user_info_error is not None:
            raise self.user_info_error
        return self.next_user


def make_config(root: Path, **overrides) -> AccessConfig:
    """构造正式模式的测试配置；dev 模式由调用方显式覆盖。"""
    defaults = dict(
        app_id="cli_test_app",
        app_secret="test_secret_value",
        allowed_tenants=frozenset({"tenant-a", "tenant-b"}),
        ui_origin=UI_ORIGIN,
        access_origin=ACCESS_ORIGIN,
        private_root=root / "private",
        allow_insecure_http=True,
        session_seconds=3600,
        admin_user_ids=frozenset({"ou-admin"}),
    )
    defaults.update(overrides)
    return AccessConfig(**defaults)


def cookie_attributes(header: str) -> dict:
    """把 Set-Cookie 头解析成属性字典（键小写，无值标记为 True）。"""
    parts = [part.strip() for part in header.split(";")]
    attrs = {}
    for part in parts[1:]:
        if "=" in part:
            key, value = part.split("=", 1)
            attrs[key.strip().lower()] = value.strip()
        elif part:
            attrs[part.lower()] = True
    return attrs


def cookie_value(header: str) -> str:
    return header.split("=", 1)[1].split(";", 1)[0]


def header_starting(response, prefix: str):
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(prefix):
            return header
    return None


# ------------------------------------------------------------ PKCE 与校验器

class PkceTest(unittest.TestCase):

    def test_rfc7636_vector(self):
        # RFC 7636 Appendix B 的标准测试向量。
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertEqual(
            pkce_s256_challenge(verifier),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        )

    def test_generate_verifier_shape(self):
        allowed = set(
            "ABCDEFGHIJKLMNOPQRSTUOEM-BXYZabcdefghijklmnopqrstuOEM-Bxyz0123456789-._~"
        )
        seen = set()
        for _ in range(30):
            verifier = generate_verifier()
            self.assertIsInstance(verifier, str)
            self.assertTrue(43 <= len(verifier) <= 128, verifier)
            self.assertTrue(set(verifier) <= allowed, verifier)
            seen.add(verifier)
        self.assertGreater(len(seen), 1)  # 具备随机性


# ------------------------------------------------------- FeishuClient 单元测试

class FeishuClientTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config = make_config(Path(self._tmp.name))
        self.requests = []

    def _client(self, responder) -> FeishuClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return responder(request)

        transport = httpx.MockTransport(handler)
        return FeishuClient(self.config, http=httpx.Client(transport=transport))

    def test_authorization_url_parameters(self):
        client = FeishuClient(self.config)
        url = client.authorization_url("state-abc", "challenge-xyz")
        parsed = urlparse(url)
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "accounts.feishu.cn")
        self.assertEqual(parsed.path, "/open-apis/authen/v1/authorize")
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["cli_test_app"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(
            query["redirect_uri"], [ACCESS_ORIGIN + "/auth/feishu/callback"]
        )
        self.assertEqual(query["state"], ["state-abc"])
        self.assertEqual(query["code_challenge"], ["challenge-xyz"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn("scope", query)  # 规范要求不传 scope

    def test_exchange_form_and_success(self):
        client = self._client(
            lambda request: httpx.Response(
                200,
                json={"code": 0, "access_token": "at-1", "expires_in": 7200,
                      "token_type": "Bearer", "scope": "default"},
            )
        )
        token, expires_in = client.exchange("the-code", "the-verifier")
        self.assertEqual(token, "at-1")
        self.assertEqual(expires_in, 7200)
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        # 飞书授权端点 authen/v1/authorize 的 PKCE 当前仅兼容 v2 令牌端点，
        # 且 v2 要求 JSON 请求体（Content-Type: application/json; charset=utf-8）。
        self.assertEqual(
            str(request.url),
            "https://open.feishu.cn/open-apis/authen/v2/oauth/token",
        )
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            request.headers["content-type"], "application/json; charset=utf-8"
        )
        body = json.loads(request.content.decode("utf-8"))
        self.assertEqual(body["grant_type"], "authorization_code")
        self.assertEqual(body["client_id"], "cli_test_app")
        self.assertEqual(body["client_secret"], "test_secret_value")
        self.assertEqual(body["code"], "the-code")
        self.assertEqual(
            body["redirect_uri"], ACCESS_ORIGIN + "/auth/feishu/callback"
        )
        self.assertEqual(body["code_verifier"], "the-verifier")

    def test_exchange_rejects_nonzero_code(self):
        client = self._client(
            lambda request: httpx.Response(
                200, json={"code": 20001, "error": "invalid_grant"}
            )
        )
        with self.assertRaises(FeishuAuthError):
            client.exchange("code", "verifier")

    def test_exchange_rejects_http_400(self):
        client = self._client(
            lambda request: httpx.Response(
                400, json={"code": 20003, "error": "invalid_request"}
            )
        )
        with self.assertRaises(FeishuAuthError):
            client.exchange("code", "verifier")

    def test_exchange_rejects_missing_access_token(self):
        client = self._client(
            lambda request: httpx.Response(200, json={"code": 0, "expires_in": 7200})
        )
        with self.assertRaises(FeishuAuthError):
            client.exchange("code", "verifier")

    def test_exchange_rejects_invalid_expires_in(self):
        for bad in ("7200", 0, -5, None):
            payload = {"code": 0, "access_token": "at-1"}
            if bad is not None:
                payload["expires_in"] = bad
            client = self._client(lambda request, p=payload: httpx.Response(200, json=p))
            with self.assertRaises(FeishuAuthError):
                client.exchange("code", "verifier")

    def test_exchange_timeout_raises_feishu_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("connection timed out", request=request)

        client = FeishuClient(
            self.config, http=httpx.Client(transport=httpx.MockTransport(handler))
        )
        with self.assertRaises(FeishuAuthError):
            client.exchange("code", "verifier")

    def test_user_info_bearer_header_and_success(self):
        client = self._client(
            lambda request: httpx.Response(
                200,
                json={"code": 0, "data": {"name": "张三", "open_id": "ou-1",
                                          "tenant_key": "tenant-a", "extra": "ignore"}},
            )
        )
        open_id, tenant_key, name = client.user_info("at-1")
        self.assertEqual((open_id, tenant_key, name), ("ou-1", "tenant-a", "张三"))
        request = self.requests[0]
        self.assertEqual(
            str(request.url), "https://open.feishu.cn/open-apis/authen/v1/user_info"
        )
        self.assertEqual(request.headers["authorization"], "Bearer at-1")

    def test_user_info_rejects_nonzero_code(self):
        client = self._client(
            lambda request: httpx.Response(200, json={"code": 20005, "msg": "invalid"})
        )
        with self.assertRaises(FeishuAuthError):
            client.user_info("at-1")

    def test_user_info_rejects_missing_fields(self):
        for payload in (
            {"code": 0, "data": {"name": "张三", "tenant_key": "tenant-a"}},
            {"code": 0, "data": {"name": "张三", "open_id": "ou-1"}},
            {"code": 0, "data": {}},
            {"code": 0},
        ):
            client = self._client(lambda request, p=payload: httpx.Response(200, json=p))
            with self.assertRaises(FeishuAuthError):
                client.user_info("at-1")

    def test_user_info_name_fallback_and_strip(self):
        cases = [
            ({"code": 0, "data": {"open_id": "ou-1", "tenant_key": "t"}},
             ("ou-1", "t", "飞书用户")),
            ({"code": 0, "data": {"open_id": "ou-1", "tenant_key": "t", "name": ""}},
             ("ou-1", "t", "飞书用户")),
            ({"code": 0, "data": {"open_id": "ou-1", "tenant_key": "t", "name": "  "}},
             ("ou-1", "t", "飞书用户")),
            ({"code": 0, "data": {"open_id": "ou-1", "tenant_key": "t",
                                  "name": "  李四  "}},
             ("ou-1", "t", "李四")),
        ]
        for payload, expected in cases:
            client = self._client(lambda request, p=payload: httpx.Response(200, json=p))
            self.assertEqual(client.user_info("at-1"), expected)

    def test_error_messages_are_fixed_and_safe(self):
        # 所有对外异常消息必须来自固定集合，绝不包含令牌或密钥。
        failures = []

        def collect(callable_):
            try:
                callable_()
            except FeishuAuthError as error:
                failures.append(str(error))
            else:
                failures.append("未抛出 FeishuAuthError")

        # 参数求值会先于 collect 执行，必须用 lambda 延迟触发异常。
        collect(lambda: self._client(
            lambda r: httpx.Response(400, json={"code": 1})
        ).exchange("code", "verifier"))
        collect(lambda: self._client(
            lambda r: httpx.Response(200, json={"code": 2})
        ).exchange("code", "verifier"))
        collect(lambda: self._client(
            lambda r: httpx.Response(200, json={"code": 3})
        ).user_info("at-1"))
        for message in failures:
            self.assertIn(message, FIXED_MESSAGES, message)
            self.assertNotIn("at-1", message)
            self.assertNotIn("test_secret_value", message)
            self.assertNotIn("the-code", message)


# ------------------------------------------------------------ 访问控制测试基类

class AccessTestBase(unittest.TestCase):
    """正式模式下的公共脚手架。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.config = make_config(self.root)
        self.store = StateStore(self.config, clock=self.clock)
        self.history = HistoryService(self.store, clock=self.clock)
        self.fake = FakeFeishu(self.config)
        self.app = create_app(
            self.config, store=self.store, history=self.history,
            feishu=self.fake, clock=self.clock, startup_maintenance=False,
        )
        self.client = TestClient(self.app, follow_redirects=False)

    # ---- 辅助 ------------------------------------------------------------

    def _login(self, open_id="ou-alice", name="Alice", tenant="tenant-a",
               code="authcode-1"):
        """走完整 OAuth 流程，返回会话令牌。"""
        self.fake.next_user = (open_id, tenant, name)
        resp = self.client.get("/auth/login")
        self.assertEqual(resp.status_code, 302, resp.text)
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        bind_header = header_starting(resp, BIND_COOKIE + "=")
        self.assertIsNotNone(bind_header)
        callback = self.client.get(
            "/auth/feishu/callback",
            params={"code": code, "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={cookie_value(bind_header)}"},
        )
        self.assertEqual(callback.status_code, 303, callback.text)
        session_header = header_starting(callback, SESSION_COOKIE + "=")
        self.assertIsNotNone(session_header)
        return cookie_value(session_header)

    def _auth(self, token):
        return {"Cookie": f"{SESSION_COOKIE}={token}"}

    def _finish_task(self, token, name="测试文档.pdf",
                     payload=b"0123456789abcdef", layout="bilingual"):
        handle = self.history.begin(token, name, "en", "zh", layout, "direct")
        handle.staging_path.write_bytes(payload)
        return self.history.complete(handle), payload

    def _fail_task(self, token, name="会议纪要.docx"):
        handle = self.history.begin(token, name, "en", "zh", "mono", "direct")
        return self.history.fail(handle)


# ------------------------------------------------------------- 访问控制主测试

class AccessControlTest(AccessTestBase):

    # ---- 探活与未登录 ----------------------------------------------------

    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})
        self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_me_unauthenticated(self):
        resp = self.client.get("/auth/me")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {"logged_in": False, "user": None, "auth_enabled": True, "is_admin": False},
        )

    def test_download_unauthenticated_401(self):
        resp = self.client.get("/downloads/" + "0" * 8 + "-0000-4000-8000-" + "0" * 12)
        self.assertEqual(resp.status_code, 401)
        body = resp.json()
        self.assertEqual(body["detail"], "未登录")
        self.assertEqual(body["login_url"], ACCESS_ORIGIN + "/auth/login")

    def test_admin_endpoints_unauthenticated_401(self):
        for path in ("/api/admin/tasks", "/api/admin/stats"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 401, path)
            body = resp.json()
            self.assertEqual(body["detail"], "未登录")
            self.assertEqual(body["login_url"], ACCESS_ORIGIN + "/auth/login")

    # ---- 登录流 ----------------------------------------------------------

    def test_login_redirect_and_bind_cookie(self):
        resp = self.client.get("/auth/login")
        self.assertEqual(resp.status_code, 302)
        location = resp.headers["location"]
        self.assertTrue(
            location.startswith("https://accounts.feishu.cn/open-apis/authen/v1/authorize?"),
            location,
        )
        query = parse_qs(urlparse(location).query)
        self.assertEqual(query["client_id"], ["cli_test_app"])
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(
            query["redirect_uri"], [ACCESS_ORIGIN + "/auth/feishu/callback"]
        )
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(len(query["state"][0]), 43)  # token_urlsafe(32)
        self.assertNotIn("scope", query)
        bind_header = header_starting(resp, BIND_COOKIE + "=")
        self.assertIsNotNone(bind_header)
        attrs = cookie_attributes(bind_header)
        self.assertEqual(attrs.get("path"), "/auth")
        self.assertTrue(attrs.get("httponly"))
        self.assertEqual(attrs.get("samesite", "").lower(), "lax")
        self.assertEqual(attrs.get("max-age"), "600")
        self.assertNotIn("domain", attrs)
        self.assertNotIn("secure", attrs)  # HTTP 源不要求 Secure

    def test_full_login_flow(self):
        resp = self.client.get("/auth/login")
        location = resp.headers["location"]
        challenge = parse_qs(urlparse(location).query)["code_challenge"][0]
        state = parse_qs(urlparse(location).query)["state"][0]
        bind = cookie_value(header_starting(resp, BIND_COOKIE + "="))
        callback = self.client.get(
            "/auth/feishu/callback",
            params={"code": "authcode-1", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(callback.status_code, 303)
        # 成功回跳带 ok 标志：前端据此区分「新访问（自动跳转授权）」与
        # 「已授权但会话未建立（Cookie 被禁等）」，避免自动重定向死循环。
        self.assertEqual(callback.headers["location"], UI_ORIGIN + "?login=ok")
        session_header = header_starting(callback, SESSION_COOKIE + "=")
        attrs = cookie_attributes(session_header)
        self.assertTrue(attrs.get("httponly"))
        self.assertEqual(attrs.get("samesite", "").lower(), "lax")
        self.assertEqual(attrs.get("path"), "/")
        self.assertEqual(attrs.get("max-age"), "3600")
        self.assertNotIn("domain", attrs)
        self.assertNotIn("secure", attrs)
        # 成功后应清除绑定 Cookie。
        cleared = header_starting(callback, BIND_COOKIE + "=")
        self.assertIsNotNone(cleared)
        self.assertEqual(cookie_attributes(cleared).get("max-age"), "0")
        # 换码调用的 verifier 与授权页 challenge 一致（PKCE 闭环）。
        self.assertEqual(len(self.fake.exchange_calls), 1)
        code_used, verifier_used = self.fake.exchange_calls[0]
        self.assertEqual(code_used, "authcode-1")
        self.assertEqual(challenge, pkce_s256_challenge(verifier_used))
        self.assertEqual(self.fake.user_info_calls, ["unit-access-token"])
        token = cookie_value(session_header)
        me = self.client.get("/auth/me", headers=self._auth(token))
        self.assertEqual(me.status_code, 200)
        self.assertEqual(
            me.json(),
            {"logged_in": True, "user": {"name": "Alice", "open_id": "ou-alice"},
             "auth_enabled": True, "is_admin": False},
        )

    def test_login_sets_retry_cookie_only_when_asked(self):
        resp = self.client.get("/auth/login", params={"retry": "1"})
        self.assertEqual(resp.status_code, 302)
        retry_header = header_starting(resp, RETRY_COOKIE + "=")
        self.assertIsNotNone(retry_header)
        attrs = cookie_attributes(retry_header)
        self.assertEqual(attrs.get("path"), "/auth")
        self.assertTrue(attrs.get("httponly"))
        self.assertEqual(attrs.get("samesite", "").lower(), "lax")
        self.assertEqual(attrs.get("max-age"), "300")
        # 普通登录（未要求重试）清除上一次重试标记，防旧标记泄漏。
        plain = self.client.get("/auth/login")
        cleared = header_starting(plain, RETRY_COOKIE + "=")
        self.assertIsNotNone(cleared)
        self.assertEqual(cookie_attributes(cleared).get("max-age"), "0")

    def test_retry_round_trip_appends_flag_and_clears_cookie(self):
        resp = self.client.get("/auth/login", params={"retry": "1"})
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        bind = cookie_value(header_starting(resp, BIND_COOKIE + "="))
        callback = self.client.get(
            "/auth/feishu/callback",
            params={"code": "authcode-r", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}; {RETRY_COOKIE}=1"},
        )
        self.assertEqual(callback.status_code, 303)
        # 重试回跳携带 retry=1：前端据此停止自动跳转，展示手动重试页。
        self.assertEqual(callback.headers["location"], UI_ORIGIN + "?login=ok&retry=1")
        cleared = header_starting(callback, RETRY_COOKIE + "=")
        self.assertIsNotNone(cleared)
        self.assertEqual(cookie_attributes(cleared).get("max-age"), "0")

    def test_denied_with_retry_cookie_appends_flag(self):
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"error": "access_denied"},
            headers={"Cookie": f"{RETRY_COOKIE}=1"},
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=denied&retry=1")

    # ---- state 攻击防护 --------------------------------------------------

    def _start_login(self):
        resp = self.client.get("/auth/login")
        state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
        bind = cookie_value(header_starting(resp, BIND_COOKIE + "="))
        return state, bind

    def test_state_attack_without_bind_cookie(self):
        state, bind = self._start_login()
        # 清空客户端 Cookie 池，模拟攻击者浏览器（无绑定 Cookie）。
        self.client.cookies.clear()
        resp = self.client.get(
            "/auth/feishu/callback", params={"code": "c", "state": state}
        )
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.text.strip())
        cleared = header_starting(resp, BIND_COOKIE + "=")
        self.assertIsNotNone(cleared)
        # 未携带绑定 Cookie 的请求不会获得任何会话。
        self.assertIsNone(header_starting(resp, SESSION_COOKIE + "="))
        # 攻击者伪造任意绑定值：403，且 state 被消费（不匹配也消费）。
        forged = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}=attacker-forged"},
        )
        self.assertEqual(forged.status_code, 403)
        # 受害者浏览器随后使用同一 state：已被消费，同样 403（防重放）。
        victim = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(victim.status_code, 403)

    def test_state_attack_wrong_bind_cookie(self):
        state, _ = self._start_login()
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}=wrong-browser-token"},
        )
        self.assertEqual(resp.status_code, 403)

    def test_state_replay_rejected(self):
        token = self._login()
        self.assertTrue(token)
        state, bind = self._start_login()
        ok = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c2", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(ok.status_code, 303)
        replay = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c2", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(replay.status_code, 403)

    def test_callback_error_denied(self):
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"error": "access_denied", "error_description": "user denied"},
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=denied")

    # ---- 换码 / 用户信息 / 租户白名单失败 ---------------------------------

    def test_exchange_failure_redirects_failed(self):
        self.fake.exchange_error = FeishuAuthError("飞书登录失败，请重试")
        state, bind = self._start_login()
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=failed")

    def test_user_info_failure_redirects_failed(self):
        self.fake.user_info_error = FeishuAuthError("飞书用户信息无效")
        state, bind = self._start_login()
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=failed")

    def test_tenant_not_in_whitelist_403(self):
        self.fake.next_user = ("ou-x", "tenant-x", "X")
        state, bind = self._start_login()
        resp = self.client.get(
            "/auth/feishu/callback",
            params={"code": "c", "state": state},
            headers={"Cookie": f"{BIND_COOKIE}={bind}"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.headers["content-type"].startswith("text/plain"))
        self.assertTrue(resp.text.strip())
        # 未产生任何会话。
        self.assertIsNone(header_starting(resp, SESSION_COOKIE + "="))

    # ---- 登出 ------------------------------------------------------------

    def test_logout_invalidates_session(self):
        token = self._login()
        record, _ = self._finish_task(token)
        resp = self.client.get("/auth/logout", headers=self._auth(token))
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN)
        cleared = header_starting(resp, SESSION_COOKIE + "=")
        self.assertIsNotNone(cleared)
        self.assertEqual(cookie_attributes(cleared).get("max-age"), "0")
        me = self.client.get("/auth/me", headers=self._auth(token))
        self.assertFalse(me.json()["logged_in"])
        download = self.client.get(
            f"/downloads/{record.task_id}", headers=self._auth(token)
        )
        self.assertEqual(download.status_code, 401)

    # ---- 下载矩阵 --------------------------------------------------------

    def test_download_owner_success_headers(self):
        token = self._login()
        record, payload = self._finish_task(token, name="测试文档.pdf")
        resp = self.client.get(f"/downloads/{record.task_id}", headers=self._auth(token))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, payload)
        disposition = resp.headers["content-disposition"]
        self.assertIn('attachment; filename="download.pdf"', disposition)
        expected_name = quote("测试文档_translated_bilingual.pdf")
        self.assertIn("filename*=UTF-8''" + expected_name, disposition)
        self.assertEqual(resp.headers["x-content-type-options"], "nosniff")
        self.assertEqual(resp.headers["referrer-policy"], "no-referrer")
        self.assertEqual(resp.headers["cache-control"], "no-store")
        self.assertEqual(resp.headers["content-type"], "application/pdf")

    def test_download_other_user_forbidden(self):
        alice = self._login()
        record, payload = self._finish_task(alice, name="机密文件.pdf")
        bob = self._login(open_id="ou-bob", name="Bob")
        resp = self.client.get(f"/downloads/{record.task_id}", headers=self._auth(bob))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["detail"], "无权访问该文件")
        self.assertNotIn(payload, resp.content)

    def test_download_admin_allowed(self):
        alice = self._login()
        record, payload = self._finish_task(alice, name="机密文件.pdf")
        admin = self._login(open_id="ou-admin", name="Admin")
        resp = self.client.get(f"/downloads/{record.task_id}", headers=self._auth(admin))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, payload)

    def test_download_expired_403(self):
        token = self._login()
        record, _ = self._finish_task(token, name="过期文件.pdf")
        # 前进超过保留期（604800s）；随后重新签发会话，隔离“会话过期”因素。
        self.clock.advance(604800 + 60)
        fresh = self.store.create_session("tenant-a", "ou-alice", "Alice")
        resp = self.client.get(f"/downloads/{record.task_id}", headers=self._auth(fresh))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["detail"], "无权访问该文件")

    def test_download_head_no_body(self):
        token = self._login()
        record, payload = self._finish_task(token, name="测试文档.pdf")
        resp = self.client.head(f"/downloads/{record.task_id}", headers=self._auth(token))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"")
        self.assertEqual(resp.headers["content-length"], str(len(payload)))
        self.assertIn("filename*", resp.headers["content-disposition"])

    def test_download_range_single(self):
        token = self._login()
        record, payload = self._finish_task(token, name="测试文档.pdf")
        resp = self.client.get(
            f"/downloads/{record.task_id}",
            headers={**self._auth(token), "Range": "bytes=0-3"},
        )
        self.assertEqual(resp.status_code, 206)
        self.assertEqual(resp.content, payload[:4])
        self.assertEqual(
            resp.headers["content-range"], f"bytes 0-3/{len(payload)}"
        )

    # ---- 管理员端点 ------------------------------------------------------

    def test_admin_tasks_requires_admin(self):
        alice = self._login()
        for path in ("/api/admin/tasks", "/api/admin/stats"):
            resp = self.client.get(path, headers=self._auth(alice))
            self.assertEqual(resp.status_code, 403, path)
            self.assertEqual(resp.json()["detail"], "需要管理员权限")

    def test_admin_tasks_listing(self):
        alice = self._login()
        bob = self._login(open_id="ou-bob", name="Bob", code="authcode-bob")
        done, payload = self._finish_task(alice, name="季度报告.pdf")
        failed = self._fail_task(alice)
        bob_done, _ = self._finish_task(bob, name="bob手册.pdf", payload=b"bob-data")
        admin = self._login(open_id="ou-admin", name="Admin", code="authcode-admin")
        resp = self.client.get("/api/admin/tasks", headers=self._auth(admin))
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["page"], 0)
        self.assertEqual(body["page_size"], 20)
        self.assertEqual(len(body["items"]), 3)
        by_id = {item["task_id"]: item for item in body["items"]}
        expected_keys = {
            "task_id", "original_name", "status", "created_at", "finished_at",
            "expires_at", "layout", "strategy", "source_lang", "target_lang",
            "output_ext", "error_code", "error_summary", "owner_name",
            "owner_open_id", "result_size_bytes", "download_url",
        }
        for item in body["items"]:
            self.assertEqual(set(item.keys()), expected_keys)
            self.assertEqual(
                item["download_url"], ACCESS_ORIGIN + "/downloads/" + item["task_id"]
            )
        self.assertEqual(by_id[done.task_id]["owner_name"], "Alice")
        self.assertEqual(by_id[done.task_id]["owner_open_id"], "ou-alice")
        self.assertEqual(by_id[done.task_id]["status"], "success")
        self.assertEqual(by_id[done.task_id]["result_size_bytes"], len(payload))
        self.assertEqual(by_id[failed.task_id]["status"], "failed")
        self.assertEqual(by_id[bob_done.task_id]["owner_name"], "Bob")

    def test_admin_tasks_filters(self):
        alice = self._login()
        bob = self._login(open_id="ou-bob", name="Bob", code="authcode-bob")
        self._finish_task(alice, name="季度报告.pdf")
        self._fail_task(alice)
        self._finish_task(bob, name="bob手册.pdf", payload=b"bob-data")
        admin = self._login(open_id="ou-admin", name="Admin", code="authcode-admin")

        resp = self.client.get(
            "/api/admin/tasks", params={"keyword": "报告"}, headers=self._auth(admin)
        )
        items = resp.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["original_name"], "季度报告.pdf")

        resp = self.client.get(
            "/api/admin/tasks", params={"status": "failed"}, headers=self._auth(admin)
        )
        items = resp.json()["items"]
        self.assertTrue(items)
        self.assertTrue(all(item["status"] == "failed" for item in items))

        resp = self.client.get(
            "/api/admin/tasks", params={"user": "ou-bob"}, headers=self._auth(admin)
        )
        items = resp.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["owner_open_id"], "ou-bob")

        resp = self.client.get(
            "/api/admin/tasks", params={"status": "bogus"}, headers=self._auth(admin)
        )
        self.assertEqual(resp.status_code, 400)

    def test_admin_stats_shape(self):
        alice = self._login()
        bob = self._login(open_id="ou-bob", name="Bob", code="authcode-bob")
        self._finish_task(alice, name="季度报告.pdf", payload=b"0123456789")
        self._fail_task(alice)
        self._finish_task(bob, name="bob手册.pdf", payload=b"bob")
        admin = self._login(open_id="ou-admin", name="Admin", code="authcode-admin")
        resp = self.client.get("/api/admin/stats", headers=self._auth(admin))
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in ("total_users", "total_tasks", "total_storage_bytes",
                    "by_status", "running", "daily", "top_users"):
            self.assertIn(key, data, key)
        self.assertEqual(set(data["by_status"]), {"success", "failed"})
        self.assertEqual(data["total_users"], 3)  # alice + bob + admin
        self.assertEqual(data["total_tasks"], 3)
        self.assertEqual(data["by_status"]["success"], 2)
        self.assertEqual(data["by_status"]["failed"], 1)
        self.assertEqual(data["running"], 0)
        self.assertEqual(len(data["daily"]), 7)
        self.assertTrue(all(set(entry) == {"date", "count"} for entry in data["daily"]))

    def test_admin_tasks_invalid_pagination_400(self):
        admin = self._login(open_id="ou-admin", name="Admin")
        for params in ({"page": "abc"}, {"page": "-1"}, {"page_size": "0"},
                       {"page_size": "101"}, {"page_size": "xyz"}):
            resp = self.client.get(
                "/api/admin/tasks", params=params, headers=self._auth(admin)
            )
            self.assertEqual(resp.status_code, 400, params)
            self.assertIn("detail", resp.json())

    # ---- 开放重定向防护 --------------------------------------------------

    def test_open_redirect_protection(self):
        evil = "http://evil.example/hijack"
        resp = self.client.get("/auth/login", params={"next": evil, "redirect": evil})
        self.assertEqual(resp.status_code, 302)
        location = resp.headers["location"]
        self.assertEqual(urlparse(location).netloc, "accounts.feishu.cn")

        resp = self.client.get(
            "/auth/feishu/callback",
            params={"error": "access_denied", "next": evil, "redirect_uri": evil},
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=denied")

        token = self._login()
        resp = self.client.get(
            "/auth/logout", params={"next": evil}, headers=self._auth(token)
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN)


# ------------------------------------------------------------------ dev 模式

class DevModeTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.clock = FakeClock()
        self.config = make_config(
            Path(self._tmp.name),
            app_id="dev-local",
            app_secret="dev-local-unused",
            allowed_tenants=frozenset({"dev-local"}),
            admin_user_ids=frozenset(),
            dev_mode=True,
        )
        self.store = StateStore(self.config, clock=self.clock)
        self.history = HistoryService(self.store, clock=self.clock)
        self.fake = FakeFeishu(self.config)
        self.app = create_app(
            self.config, store=self.store, history=self.history,
            feishu=self.fake, clock=self.clock, startup_maintenance=False,
        )
        self.client = TestClient(self.app, follow_redirects=False)

    def _login(self):
        resp = self.client.get("/auth/login")
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=ok")
        session_header = header_starting(resp, SESSION_COOKIE + "=")
        self.assertIsNotNone(session_header)
        return cookie_value(session_header)

    def test_dev_login_retry_flag_echoed(self):
        resp = self.client.get("/auth/login", params={"retry": "1"})
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(resp.headers["location"], UI_ORIGIN + "?login=ok&retry=1")

    def test_dev_login_direct_session(self):
        token = self._login()
        me = self.client.get("/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        self.assertEqual(me.status_code, 200)
        data = me.json()
        self.assertTrue(data["logged_in"])
        self.assertFalse(data["auth_enabled"])
        self.assertTrue(data["is_admin"])  # dev 全员管理员
        self.assertEqual(data["user"]["open_id"], "dev-user")
        self.assertEqual(data["user"]["name"], "本地开发")

    def test_dev_download_and_cross_user(self):
        token = self._login()
        handle = self.history.begin(token, "开发文档.pdf", "en", "zh", "mono", "direct")
        handle.staging_path.write_bytes(b"dev-payload")
        record = self.history.complete(handle)
        resp = self.client.get(
            f"/downloads/{record.task_id}", headers={"Cookie": f"{SESSION_COOKIE}={token}"}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"dev-payload")
        # dev 模式全员管理员：另一本地用户也能下载（正常归属 + 管理员放行）。
        other = self.store.create_session("dev-local", "dev-user-2", "同事")
        resp = self.client.get(
            f"/downloads/{record.task_id}",
            headers={"Cookie": f"{SESSION_COOKIE}={other}"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"dev-payload")


# -------------------------------------------------------------- 会话持久化

class SessionPersistenceTest(AccessTestBase):

    def test_session_survives_app_restart(self):
        token = self._login()
        record, payload = self._finish_task(token, name="重启测试.pdf")
        # 用同一 store/history 重建应用，模拟服务重启。
        rebuilt = create_app(
            self.config, store=self.store, history=self.history,
            feishu=self.fake, clock=self.clock, startup_maintenance=False,
        )
        client2 = TestClient(rebuilt, follow_redirects=False)
        me = client2.get("/auth/me", headers=self._auth(token))
        self.assertEqual(me.status_code, 200)
        data = me.json()
        self.assertTrue(data["logged_in"])
        self.assertEqual(data["user"]["name"], "Alice")
        download = client2.get(f"/downloads/{record.task_id}", headers=self._auth(token))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content, payload)


# -------------------------------------------------------------- 启动维护

class StartupMaintenanceTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.config = make_config(self.root)
        self.store = StateStore(self.config, clock=self.clock)
        self.history = HistoryService(self.store, clock=self.clock)
        alice = self.store.create_session("tenant-a", "ou-alice", "Alice")
        running = self.history.begin(alice, "中断任务.pdf", "en", "zh", "mono", "direct")
        done = self.history.begin(alice, "过期任务.pdf", "en", "zh", "mono", "direct")
        done.staging_path.write_bytes(b"stale")
        self.history.complete(done)
        self.running_id = running.task_id
        self.done_id = done.task_id
        self.clock.advance(604800 + 60)  # 越过保留期
        self.fake = FakeFeishu(self.config)

    def test_startup_maintenance_recovers_and_cleans(self):
        app = create_app(
            self.config, store=self.store, history=self.history,
            feishu=self.fake, clock=self.clock, startup_maintenance=True,
        )
        with TestClient(app, follow_redirects=False) as client:
            self.assertEqual(client.get("/healthz").status_code, 200)
            admin = self.store.create_session("tenant-a", "ou-admin", "Admin")
            headers = {"Cookie": f"{SESSION_COOKIE}={admin}"}
            resp = client.get("/api/admin/tasks", headers=headers)
            self.assertEqual(resp.status_code, 200)
            items = resp.json()["items"]
            ids = {item["task_id"] for item in items}
            self.assertIn(self.running_id, ids)
            self.assertNotIn(self.done_id, ids)
            interrupted = next(
                item for item in items if item["task_id"] == self.running_id
            )
            self.assertEqual(interrupted["status"], "failed")
            self.assertEqual(interrupted["error_code"], "interrupted")
            # 过期任务目录与行均被清理。
            self.assertFalse(
                (self.config.private_root / "tasks" / self.done_id).exists()
            )
        # 关闭（on_shutdown 取消周期任务）不应产生异常。
        self.assertTrue(True)


class ProgressPersistenceTest(unittest.TestCase):
    """翻译进度持久化：进度写库 + list_running 读取（刷新恢复的数据基础）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = FakeClock()
        self.config = make_config(self.root)
        self.store = StateStore(self.config, clock=self.clock)
        self.history = HistoryService(self.store, clock=self.clock)
        self.token = self.store.create_session("tenant-a", "ou-alice", "Alice")

    def test_tasks_table_has_progress_columns(self):
        columns = {row[1] for row in self.store._select("PRAGMA table_info(tasks)")}
        self.assertIn("progress_step", columns)
        self.assertIn("progress_current", columns)
        self.assertIn("progress_total", columns)

    def test_begin_progress_defaults_zero(self):
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        running = self.history.list_running(self.token)
        self.assertEqual(len(running), 1)
        self.assertEqual(running[0].task_id, task.task_id)
        self.assertEqual(running[0].progress_current, 0)
        self.assertEqual(running[0].progress_total, 0)

    def test_update_progress_persists_to_running(self):
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        self.history.update_progress(task, "正在翻译第3段", 3, 10)
        record = self.history.list_running(self.token)[0]
        self.assertEqual(record.progress_step, "正在翻译第3段")
        self.assertEqual(record.progress_current, 3)
        self.assertEqual(record.progress_total, 10)

    def test_update_progress_ignores_finished_task(self):
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        task.staging_path.write_bytes(b"result")
        self.history.complete(task)
        # 已完成任务不再接受进度更新：静默忽略，不改终态。
        self.history.update_progress(task, "迟到进度", 9, 10)
        record = self.history._record(task.task_id)
        self.assertEqual(record.status, "success")
        self.assertEqual(record.progress_current, 0)

    def test_migration_adds_progress_to_legacy_db(self):
        # 构造旧版库（user_version=1、tasks 无进度列），重建 StateStore 触发迁移补列。
        import sqlite3 as _sqlite3
        db_path = self.config.private_root / "db" / "state.db"
        conn = _sqlite3.connect(db_path)
        conn.execute("DROP TABLE tasks")
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, "
            "owner_id INTEGER NOT NULL, original_name TEXT NOT NULL, "
            "source_lang TEXT NOT NULL, target_lang TEXT NOT NULL, "
            "layout TEXT NOT NULL, strategy TEXT NOT NULL, status TEXT NOT NULL, "
            "created_at REAL NOT NULL, finished_at REAL, expires_at REAL, "
            "error_code TEXT, error_summary TEXT, result_relpath TEXT, "
            "result_size_bytes INTEGER NOT NULL DEFAULT 0, output_ext TEXT)")
        conn.execute("PRAGMA user_version=1")
        conn.commit()
        conn.close()
        store2 = StateStore(self.config, clock=self.clock)
        columns = {row[1] for row in store2._select("PRAGMA table_info(tasks)")}
        self.assertIn("progress_step", columns)
        self.assertIn("progress_current", columns)
        self.assertIn("progress_total", columns)
        self.assertEqual(store2._select("PRAGMA user_version")[0][0], 5)

    def test_complete_persists_result_stats_redacted(self):
        import json
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        task.staging_path.write_bytes(b"result-bytes")
        result = {
            "success": True,
            "output_path": "/private/tasks/secret/result.pdf",
            "stats": {"total_segments": 10, "total_translated": 9, "pages": 3},
            "file_type": "pdf",
        }
        self.history.complete(task, result=result)
        record = self.history._record(task.task_id)
        self.assertIsNotNone(record.result_stats)
        persisted = json.loads(record.result_stats)
        self.assertEqual(persisted["stats"]["total_segments"], 10)
        self.assertEqual(persisted["file_type"], "pdf")
        # 脱敏：绝不落本地输出路径
        self.assertNotIn("output_path", persisted)

    def test_get_task_returns_own_running_task(self):
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        self.history.update_progress(task, "翻译中", 2, 5)
        record = self.history.get_task(self.token, task.task_id)
        self.assertIsNotNone(record)
        self.assertEqual(record.task_id, task.task_id)
        self.assertEqual(record.status, "running")
        self.assertEqual(record.progress_current, 2)

    def test_get_task_other_user_returns_none(self):
        task = self.history.begin(self.token, "文档.pdf", "en", "zh", "mono", "direct")
        other = self.store.create_session("tenant-a", "ou-bob", "Bob")
        self.assertIsNone(self.history.get_task(other, task.task_id))

    def test_get_task_nonexistent_returns_none(self):
        self.assertIsNone(self.history.get_task(self.token, "no-such-task"))


if __name__ == "__main__":
    unittest.main()
