# -*- coding: utf-8 -*-
"""飞书 OAuth 授权码 + PKCE(S256) 客户端（仅授权页构造与两个服务端接口）。

安全约定：
- 异常一律使用 FeishuAuthError 且消息固定为中文短语，
  绝不携带 access_token、client_secret 或原始响应内容。
- 所有 HTTP 调用通过 httpx.Client，connect/read 超时 15 秒；
  测试可通过 http=httpx.Client(transport=MockTransport(...)) 注入假件。
"""
import base64
import hashlib
import json
import secrets
import string
import sys
from contextlib import contextmanager
from typing import Optional, Tuple
from urllib.parse import urlencode

import httpx

from .access_config import AccessConfig

_AUTHORIZE_ENDPOINT = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
# 授权端点 authen/v1/authorize 的 PKCE 当前仅兼容 v2 令牌端点；v3 对该
# 授权端点的 PKCE 支持尚未完成，会返回 20049 PKCE code challenge failed。
# v2 要求 JSON 请求体（Content-Type: application/json; charset=utf-8）。
_TOKEN_ENDPOINT = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
_USER_INFO_ENDPOINT = "https://open.feishu.cn/open-apis/authen/v1/user_info"
_TIMEOUT = httpx.Timeout(15.0, connect=15.0, read=15.0)

_MSG_LOGIN_FAILED = "飞书登录失败，请重试"
_MSG_USER_INVALID = "飞书用户信息无效"

_VERIFIER_CHARS = string.ascii_letters + string.digits + "-._~"


def _log_auth_failure(stage: str, status: int, payload) -> None:
    """记录飞书认证失败的错误码与描述，供生产排障定位根因。

    脱敏约定：仅输出 code / error / error_description / msg 字段，
    绝不记录 access_token、client_secret 或完整响应体。
    """
    code = error = desc = ""
    if isinstance(payload, dict):
        code = payload.get("code", "")
        error = payload.get("error", "") or payload.get("msg", "")
        desc = payload.get("error_description", "")
    print(f"[feishu-auth] {stage} failed: http={status} code={code} "
          f"error={error} desc={desc}", file=sys.stderr, flush=True)


def pkce_s256_challenge(verifier: str) -> str:
    """RFC 7636 S256：base64url(sha256(verifier)) 去除填充。"""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def generate_verifier() -> str:
    """生成 43~128 字符、字符集 [A-Za-z0-9-._~] 的随机 PKCE verifier。"""
    length = secrets.randbelow(86) + 43  # 43..128
    return "".join(secrets.choice(_VERIFIER_CHARS) for _ in range(length))


class FeishuAuthError(Exception):
    """飞书登录失败；对外消息固定，不含任何令牌或密钥。"""


class FeishuClient:
    """飞书认证客户端：构造授权页 URL、换取访问令牌、拉取用户信息。"""

    def __init__(self, config: AccessConfig, http: Optional[httpx.Client] = None):
        self._config = config
        self._http = http

    # ------------------------------------------------------------------ 内部

    @contextmanager
    def _request_client(self):
        # 注入的客户端由调用方管理生命周期，这里不关闭。
        if self._http is not None:
            yield self._http
            return
        with httpx.Client(timeout=_TIMEOUT) as client:
            yield client

    def _redirect_uri(self) -> str:
        return self._config.access_origin.rstrip("/") + "/auth/feishu/callback"

    # ------------------------------------------------------------------ 接口

    def authorization_url(self, state: str, code_challenge: str) -> str:
        """构造飞书授权页地址；不传 scope。"""
        params = {
            "client_id": self._config.app_id,
            "response_type": "code",
            "redirect_uri": self._redirect_uri(),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return _AUTHORIZE_ENDPOINT + "?" + urlencode(params)

    def exchange(self, code: str, code_verifier: str) -> Tuple[str, int]:
        """用授权码换访问令牌；成功返回 (access_token, expires_in)。"""
        body = {
            "grant_type": "authorization_code",
            "client_id": self._config.app_id,
            "client_secret": self._config.app_secret,
            "code": code,
            "redirect_uri": self._redirect_uri(),
            "code_verifier": code_verifier,
        }
        try:
            with self._request_client() as client:
                response = client.post(
                    _TOKEN_ENDPOINT,
                    content=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            # 网络异常（含超时）、非 JSON 响应一律转为固定中文错误。
            print(f"[feishu-auth] exchange network error: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            raise FeishuAuthError(_MSG_LOGIN_FAILED) from None
        if (response.status_code != 200 or not isinstance(payload, dict)
                or payload.get("code") != 0):
            _log_auth_failure("exchange", response.status_code, payload)
            raise FeishuAuthError(_MSG_LOGIN_FAILED)
        access_token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(access_token, str) or not access_token:
            raise FeishuAuthError(_MSG_LOGIN_FAILED)
        if type(expires_in) is not int or expires_in <= 0:
            raise FeishuAuthError(_MSG_LOGIN_FAILED)
        # 不保存 refresh_token，仅返回本次登录所需的最小信息。
        return access_token, expires_in

    def user_info(self, access_token: str) -> Tuple[str, str, str]:
        """拉取当前用户信息；成功返回 (open_id, tenant_key, name)。"""
        try:
            with self._request_client() as client:
                response = client.get(
                    _USER_INFO_ENDPOINT,
                    headers={"Authorization": "Bearer " + access_token},
                )
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            print(f"[feishu-auth] user_info network error: {type(exc).__name__}",
                  file=sys.stderr, flush=True)
            raise FeishuAuthError(_MSG_USER_INVALID) from None
        if (response.status_code != 200 or not isinstance(payload, dict)
                or payload.get("code") != 0):
            _log_auth_failure("user_info", response.status_code, payload)
            raise FeishuAuthError(_MSG_USER_INVALID)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise FeishuAuthError(_MSG_USER_INVALID)
        open_id = data.get("open_id")
        tenant_key = data.get("tenant_key")
        if not isinstance(open_id, str) or not open_id:
            raise FeishuAuthError(_MSG_USER_INVALID)
        if not isinstance(tenant_key, str) or not tenant_key:
            raise FeishuAuthError(_MSG_USER_INVALID)
        # 只取 name/open_id/tenant_key，其余字段一律忽略。
        name = str(data.get("name") or "").strip() or "飞书用户"
        return open_id, tenant_key, name
