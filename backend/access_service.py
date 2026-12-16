# -*- coding: utf-8 -*-
"""8503 端口的 Starlette 认证/下载服务。

职责：飞书 OAuth（PKCE S256）登录、会话管理、本人产物下载、
管理员任务视图与统计。安全约定：
- 跳转目标只来自配置（ui_origin / accounts.feishu.cn），不接受请求参数。
- 所有响应携带 Cache-Control: no-store；错误提示为固定中文，
  5xx 统一兜底为 {"detail":"服务内部错误"}，不外泄内部异常文本。
- 会话 Cookie 为 host-only（不设 Domain）、HttpOnly、SameSite=Lax。
"""
import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlsplit

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from .access_config import COOKIE_NAME, AccessConfig
from .feishu_auth import (
    FeishuAuthError,
    FeishuClient,
    generate_verifier,
    pkce_s256_challenge,
)
from .history import HistoryService
from .state_store import AccessDenied, StateStore

OAUTH_BIND_COOKIE = "translator_oauth_bind"
OAUTH_BIND_MAX_AGE = 600
OAUTH_RETRY_COOKIE = "translator_login_retry"

_STATE_INVALID_MESSAGE = "登录状态无效或已过期，请重新登录。"
_TENANT_DENIED_MESSAGE = "当前企业不在允许使用范围内，无法登录。"
_ADMIN_REQUIRED_MESSAGE = "需要管理员权限"
_UNAUTHORIZED_MESSAGE = "未登录"


# ------------------------------------------------------------------ 中间件

class _NoStoreMiddleware:
    """给所有 HTTP 响应统一设置 Cache-Control: no-store。"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_no_store(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["cache-control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_with_no_store)


# ------------------------------------------------------------------ 辅助

def _is_secure(config: AccessConfig) -> bool:
    return config.access_origin.startswith("https://")


def _set_session_cookie(response, token: str, config: AccessConfig, secure: bool) -> None:
    # host-only：不设置 Domain；HttpOnly + SameSite=Lax + 受限生命周期。
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=config.session_seconds, path="/",
        httponly=True, samesite="lax", secure=secure,
    )


def _clear_bind_cookie(response, secure: bool) -> None:
    response.delete_cookie(OAUTH_BIND_COOKIE, path="/auth", secure=secure)


def _set_retry_cookie(response, config: AccessConfig, secure: bool) -> None:
    # 前端自动重试一次后，回调据此回传 retry=1，让页面停止自动跳转，兜底防环路。
    response.set_cookie(
        OAUTH_RETRY_COOKIE, "1",
        max_age=config.oauth_seconds, path="/auth",
        httponly=True, samesite="lax", secure=secure,
    )


def _clear_retry_cookie(response, secure: bool) -> None:
    response.delete_cookie(OAUTH_RETRY_COOKIE, path="/auth", secure=secure)


def _session(request: Request):
    """返回 (token, principal)；未登录时 (None, None)。"""
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None, None
    principal = request.app.state.store.resolve_session(token)
    if principal is None:
        return token, None
    return token, principal


def _unauthorized(config: AccessConfig) -> JSONResponse:
    return JSONResponse(
        {"detail": _UNAUTHORIZED_MESSAGE,
         "login_url": config.access_origin.rstrip("/") + "/auth/login"},
        status_code=401,
    )


def _content_disposition(path: Path, download_name: str) -> str:
    """ASCII 兜底文件名 + RFC 5987 UTF-8 扩展文件名（支持中文）。"""
    fallback = "download" + path.suffix.lower()
    encoded = quote(download_name, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


def _task_payload(config: AccessConfig, record) -> dict:
    return {
        "task_id": record.task_id,
        "original_name": record.original_name,
        "status": record.status,
        "created_at": record.created_at,
        "finished_at": record.finished_at,
        "expires_at": record.expires_at,
        "layout": record.layout,
        "strategy": record.strategy,
        "source_lang": record.source_lang,
        "target_lang": record.target_lang,
        "output_ext": record.output_ext,
        "error_code": record.error_code,
        "error_summary": record.error_summary,
        "owner_name": record.owner_name,
        "owner_open_id": record.owner_open_id,
        "result_size_bytes": record.result_size_bytes,
        "download_url": config.access_origin.rstrip("/")
                        + "/downloads/" + record.task_id,
    }


# ------------------------------------------------------------------ 路由

async def healthz(request: Request):
    # 无鉴权探活端点。
    return JSONResponse({"status": "ok"})


async def login(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    secure = _is_secure(config)
    retry = request.query_params.get("retry") == "1"
    if config.dev_mode:
        # 本地开发模式：跳过飞书，直接签发本地会话。
        token = store.create_session("dev-local", "dev-user", "本地开发")
        # ok 标志供前端区分「新访问」与「回跳」，避免自动重定向死循环。
        suffix = "?login=ok&retry=1" if retry else "?login=ok"
        response = RedirectResponse(config.ui_origin + suffix, status_code=303)
        _set_session_cookie(response, token, config, secure)
        return response
    verifier = generate_verifier()
    browser_token = secrets.token_urlsafe(32)
    state = store.create_oauth_state(browser_token, verifier)
    url = request.app.state.feishu.authorization_url(
        state, pkce_s256_challenge(verifier))
    response = RedirectResponse(url, status_code=302)
    # 绑定 Cookie 限定 /auth 路径，回调校验浏览器一致性。
    response.set_cookie(
        OAUTH_BIND_COOKIE, browser_token,
        max_age=OAUTH_BIND_MAX_AGE, path="/auth",
        httponly=True, samesite="lax", secure=secure,
    )
    if retry:
        # 记录本次为前端主动重试；回调据此回传 retry=1 并停止自动跳转。
        _set_retry_cookie(response, config, secure)
    else:
        _clear_retry_cookie(response, secure)
    return response


async def feishu_callback(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    secure = _is_secure(config)
    retried = request.cookies.get(OAUTH_RETRY_COOKIE) == "1"

    def redirect_with(flag: str) -> RedirectResponse:
        suffix = "?login=" + flag + ("&retry=1" if retried else "")
        response = RedirectResponse(config.ui_origin + suffix, status_code=303)
        _clear_bind_cookie(response, secure)
        _clear_retry_cookie(response, secure)
        return response

    if request.query_params.get("error"):
        # 用户在授权页拒绝（如 access_denied）。
        return redirect_with("denied")
    code = request.query_params.get("code", "")
    state = request.query_params.get("state", "")
    browser_token = request.cookies.get(OAUTH_BIND_COOKIE)
    verifier = store.consume_oauth_state(state, browser_token)
    if verifier is None:
        # state 不存在/已消费/浏览器不一致/过期：防重放与跨浏览器攻击。
        response = PlainTextResponse(_STATE_INVALID_MESSAGE, status_code=403)
        _clear_bind_cookie(response, secure)
        _clear_retry_cookie(response, secure)
        return response
    try:
        access_token, _expires_in = request.app.state.feishu.exchange(code, verifier)
        open_id, tenant_key, name = request.app.state.feishu.user_info(access_token)
    except FeishuAuthError:
        return redirect_with("failed")
    try:
        token = store.create_session(tenant_key, open_id, name)
    except AccessDenied:
        # 租户不在白名单：不签发任何会话。
        response = PlainTextResponse(_TENANT_DENIED_MESSAGE, status_code=403)
        _clear_bind_cookie(response, secure)
        _clear_retry_cookie(response, secure)
        return response
    # 完整跳转回 UI（重建 Streamlit WebSocket），同时换绑会话 Cookie。
    # ok 标志供前端区分「新访问（自动跳授权）」与「已授权但会话未建立」，防死循环。
    suffix = "?login=ok" + ("&retry=1" if retried else "")
    response = RedirectResponse(config.ui_origin + suffix, status_code=303)
    _set_session_cookie(response, token, config, secure)
    _clear_bind_cookie(response, secure)
    _clear_retry_cookie(response, secure)
    return response


async def logout(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    token = request.cookies.get(COOKIE_NAME)
    if token:
        store.revoke_session(token)
    response = RedirectResponse(config.ui_origin, status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


async def me(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    _token, principal = _session(request)
    logged_in = principal is not None
    return JSONResponse({
        "logged_in": logged_in,
        "user": ({"name": principal.display_name, "open_id": principal.open_id}
                 if logged_in else None),
        "auth_enabled": not config.dev_mode,
        "is_admin": store.is_admin(principal) if logged_in else False,
    })


async def downloads(request: Request):
    config: AccessConfig = request.app.state.config
    history: HistoryService = request.app.state.history
    token, principal = _session(request)
    if principal is None:
        return _unauthorized(config)
    task_id = request.path_params.get("task_id", "")
    try:
        download = history.get_download(token, task_id)
    except AccessDenied:
        # 任务不存在、非属主、未成功或已过保留期统一 403，不区分原因。
        return JSONResponse({"detail": "无权访问该文件"}, status_code=403)
    # FileResponse 流式发送（内建 HEAD 无体与单区间 Range 支持）。
    return FileResponse(
        download.path,
        media_type=download.mime,
        headers={
            "Content-Disposition": _content_disposition(
                download.path, download.download_name),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )


async def admin_tasks(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    history: HistoryService = request.app.state.history
    token, principal = _session(request)
    if principal is None:
        return _unauthorized(config)
    if not store.is_admin(principal):
        return JSONResponse({"detail": _ADMIN_REQUIRED_MESSAGE}, status_code=403)
    params = request.query_params
    keyword = params.get("keyword") or None
    status = params.get("status") or None
    owner = params.get("user") or None
    try:
        page = int(params.get("page", "0"))
        page_size = int(params.get("page_size", "20"))
    except (TypeError, ValueError):
        return JSONResponse({"detail": "分页参数必须为整数。"}, status_code=400)
    try:
        records = history.list_all_history(
            token, keyword=keyword, status=status,
            owner_open_id=owner, page=page, page_size=page_size,
        )
    except ValueError:
        # 过滤值或分页范围非法：由服务层校验后统一转 400。
        return JSONResponse({"detail": "请求参数无效。"}, status_code=400)
    items = [_task_payload(config, record) for record in records]
    return JSONResponse({"items": items, "page": page, "page_size": page_size})


async def admin_stats(request: Request):
    config: AccessConfig = request.app.state.config
    store: StateStore = request.app.state.store
    history: HistoryService = request.app.state.history
    token, principal = _session(request)
    if principal is None:
        return _unauthorized(config)
    if not store.is_admin(principal):
        return JSONResponse({"detail": _ADMIN_REQUIRED_MESSAGE}, status_code=403)
    try:
        stats = history.admin_stats(token)
    except AccessDenied:
        return JSONResponse({"detail": _ADMIN_REQUIRED_MESSAGE}, status_code=403)
    return JSONResponse(stats)


async def internal_error(request: Request, exc: Exception):
    # 统一 500 兜底；ServerErrorMiddleware 层生效，需自带安全头。
    return JSONResponse(
        {"detail": "服务内部错误"}, status_code=500,
        headers={"Cache-Control": "no-store"},
    )


# ------------------------------------------------------------------ 生命周期

async def _maintenance_loop(store: StateStore, history: HistoryService,
                            interval: int) -> None:
    while True:
        try:
            await asyncio.sleep(interval)
            history.cleanup_expired()
            store.cleanup_expired()
        except asyncio.CancelledError:
            # 停机取消必须向外传播终止循环，否则 lifespan 关闭阶段会永久挂死。
            raise
        except Exception:
            # 周期维护失败静默等待下一轮，绝不中断循环。
            continue


def _build_lifespan(store: StateStore, history: HistoryService,
                    config: AccessConfig, startup_maintenance: bool):
    @asynccontextmanager
    async def lifespan(app):
        cleanup_task = None
        if startup_maintenance:
            # 单实例前提由启动器保证；先恢复中断任务，再做首轮清理。
            history.recover_interrupted(confirmed_stopped=True)
            history.cleanup_expired()
            store.cleanup_expired()
            cleanup_task = asyncio.create_task(
                _maintenance_loop(store, history, config.cleanup_seconds))
        yield
        if cleanup_task is not None:
            cleanup_task.cancel()
            try:
                await cleanup_task
            except asyncio.CancelledError:
                pass

    return lifespan


# ------------------------------------------------------------------ 应用工厂

def create_app(config: AccessConfig,
               store: Optional[StateStore] = None,
               history: Optional[HistoryService] = None,
               feishu: Optional[FeishuClient] = None,
               clock=None,
               startup_maintenance: bool = True) -> Starlette:
    """构建认证/下载服务应用；依赖均可注入以便离线测试。"""
    store = store if store is not None else StateStore(config, clock=clock)
    history = history if history is not None else HistoryService(store, clock=clock)
    feishu = feishu if feishu is not None else FeishuClient(config)
    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/auth/login", login, methods=["GET"]),
        Route("/auth/feishu/callback", feishu_callback, methods=["GET"]),
        Route("/auth/logout", logout, methods=["GET"]),
        Route("/auth/me", me, methods=["GET"]),
        Route("/downloads/{task_id}", downloads, methods=["GET", "HEAD"]),
        Route("/api/admin/tasks", admin_tasks, methods=["GET"]),
        Route("/api/admin/stats", admin_stats, methods=["GET"]),
    ]
    app = Starlette(
        routes=routes,
        middleware=[Middleware(_NoStoreMiddleware)],
        exception_handlers={Exception: internal_error},
        lifespan=_build_lifespan(store, history, config, startup_maintenance),
    )
    app.state.config = config
    app.state.store = store
    app.state.history = history
    app.state.feishu = feishu
    return app


def run_standalone() -> None:
    """独立运行入口：读取环境配置并在 access_origin 端口启动 uvicorn。"""
    import uvicorn

    config = AccessConfig.from_env()
    app = create_app(config)
    port = urlsplit(config.access_origin).port
    if config.tls_certfile is not None and config.tls_keyfile is not None:
        uvicorn.run(app, host=config.bind_host, port=port,
                    ssl_certfile=str(config.tls_certfile),
                    ssl_keyfile=str(config.tls_keyfile))
    else:
        uvicorn.run(app, host=config.bind_host, port=port)
