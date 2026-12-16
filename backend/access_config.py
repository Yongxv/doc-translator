"""本地访问配置；仅显式读取环境，不创建目录、不加载翻译配置。"""
from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
import re
from typing import ClassVar, Mapping
from urllib.parse import urlsplit


COOKIE_NAME = "translator_session"
_DEFAULT_ROOT = Path(__file__).absolute().parent.parent / "var" / "private"
_ENV_FIELDS = frozenset({
    "APP_ID", "APP_SECRET", "ALLOWED_TENANTS", "UI_ORIGIN", "ACCESS_ORIGIN",
    "PRIVATE_ROOT", "ALLOW_INSECURE_HTTP", "TLS_CERTFILE", "TLS_KEYFILE", "BIND_HOST",
    "ADMIN_USER_IDS", "SESSION_SECONDS", "BITABLE_APP_TOKEN", "BITABLE_TABLE_ID",
    "BITABLE_TASK_TABLE_ID",
})
_PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))


def _text(value, maximum=1024):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= maximum and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _origin(value):
    try:
        if not _text(value) or any(char in value for char in ("?", "#", "\\", "%")):
            raise ValueError
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/") or parts.port is None
                or not 1 <= parts.port <= 65535):
            raise ValueError
        host = parts.hostname.lower()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host):
                raise ValueError from None
        return value.rstrip("/"), parts.scheme, host, parts.port
    except (ValueError, TypeError):
        raise ValueError("访问地址配置无效：必须为带独立端口的 HTTP/HTTPS 源地址，不能含路径、凭据或查询。") from None


def _internal_host(host):
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or any(address in network for network in _PRIVATE_NETWORKS)


def _loopback_host(host):
    # 仅回环地址（localhost / 127.0.0.0/8 / ::1）视为本地开发环境。
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _readable_file(value):
    try:
        path = Path(value).absolute()
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            stream.read(1)
        return path
    except (OSError, ValueError, TypeError):
        raise ValueError("HTTPS 必须配置存在且可读的证书和私钥文件。") from None


@dataclass(frozen=True)
class AccessConfig:
    app_id: str
    app_secret: str = field(repr=False)
    allowed_tenants: frozenset[str]
    ui_origin: str = "https://内网服务器:8502"
    access_origin: str = "https://内网服务器:8503"
    private_root: Path = _DEFAULT_ROOT
    allow_insecure_http: bool = False
    tls_certfile: Path | None = None
    tls_keyfile: Path | None = field(default=None, repr=False)
    bind_host: str = "0.0.0.0"
    session_seconds: int = 28800
    admin_user_ids: frozenset[str] = frozenset()
    dev_mode: bool = False
    retention_seconds: ClassVar[int] = 604800
    oauth_seconds: ClassVar[int] = 300
    cleanup_seconds: ClassVar[int] = 300

    def __post_init__(self):
        if not _text(self.app_id, 256) or not _text(self.app_secret, 4096):
            raise ValueError("必须配置有效的应用标识和应用密钥。")
        if isinstance(self.allowed_tenants, (str, bytes)):
            raise ValueError("必须配置非空租户白名单。")
        try:
            tenants = frozenset(self.allowed_tenants)
        except TypeError:
            raise ValueError("必须配置非空租户白名单。") from None
        if not tenants or not all(_text(tenant, 256) for tenant in tenants):
            raise ValueError("必须配置非空租户白名单。")
        object.__setattr__(self, "allowed_tenants", tenants)
        if type(self.session_seconds) is not int or not 300 <= self.session_seconds <= 604800:
            raise ValueError("会话时长必须为 300 到 604800 之间的整数秒数。")
        if type(self.dev_mode) is not bool:
            raise ValueError("开发模式开关必须为布尔值。")
        if isinstance(self.admin_user_ids, (str, bytes)):
            raise ValueError("管理员白名单必须为集合。")
        try:
            admins = frozenset(self.admin_user_ids)
        except TypeError:
            raise ValueError("管理员白名单必须为集合。") from None
        if not all(_text(item, 256) for item in admins):
            raise ValueError("管理员白名单条目必须为非空文本且不含控制字符。")
        object.__setattr__(self, "admin_user_ids", admins)
        ui, scheme, host, port = _origin(self.ui_origin)
        access, access_scheme, access_host, access_port = _origin(self.access_origin)
        if scheme != access_scheme or host != access_host or port == access_port:
            raise ValueError("界面与认证地址必须同主机、同协议，且端口不能冲突。")
        if type(self.allow_insecure_http) is not bool:
            raise ValueError("不安全 HTTP 开关必须为布尔值。")
        if scheme == "http" and not (self.dev_mode and _loopback_host(host)) \
                and (not self.allow_insecure_http or not _internal_host(host)):
            raise ValueError("默认拒绝 HTTP；仅显式启用后允许回环或私网 IP 地址，本地开发模式仅允许回环。")
        if scheme == "https":
            object.__setattr__(self, "tls_certfile", _readable_file(self.tls_certfile))
            object.__setattr__(self, "tls_keyfile", _readable_file(self.tls_keyfile))
        if not _text(self.bind_host, 253) or not re.fullmatch(r"[a-zA-Z0-9_.:\-]+", self.bind_host):
            raise ValueError("监听主机配置无效。")
        try:
            root = Path(self.private_root).absolute()
            if root == Path(root.anchor) or ".." in root.parts:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("私有存储目录配置无效。") from None
        object.__setattr__(self, "private_root", root)
        object.__setattr__(self, "ui_origin", ui)
        object.__setattr__(self, "access_origin", access)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None):
        # 测试可传入独立字典；不读取 .env、不打印环境及任何配置值。
        env = os.environ if environ is None else environ
        if any(key.startswith("TRANSLATOR_") and key[11:] not in _ENV_FIELDS for key in env):
            raise ValueError("存在未知的 TRANSLATOR_ 配置项，请检查配置项名称。")
        def get(name, default=None):
            value = env.get("TRANSLATOR_" + name, default)
            if value is not None and not _text(value, 4096):
                raise ValueError("环境配置含空值、控制字符或首尾空白。")
            return value
        flag = get("ALLOW_INSECURE_HTTP", "0")
        if flag not in ("0", "1"):
            raise ValueError("不安全 HTTP 开关仅允许 0 或 1。")
        app_id = get("APP_ID")
        app_secret = get("APP_SECRET")
        tenants_raw = get("ALLOWED_TENANTS")
        session_raw = get("SESSION_SECONDS")
        admin_raw = get("ADMIN_USER_IDS")
        session_seconds = 28800
        if session_raw is not None:
            try:
                session_seconds = int(session_raw)
            except (TypeError, ValueError):
                raise ValueError("会话时长必须为 300 到 604800 之间的整数秒数。") from None
        admin_ids = frozenset()
        if admin_raw is not None:
            admin_ids = frozenset(item.strip() for item in admin_raw.split(",") if item.strip())
        dev_mode = False
        missing = sum(value is None for value in (app_id, app_secret, tenants_raw))
        if missing == 3:
            # 三个飞书登录键全部未配置：回环或私网地址自动进入本地开发模式。
            _, _, ui_host, _ = _origin(get("UI_ORIGIN", "https://内网服务器:8502"))
            if not _internal_host(ui_host):
                raise ValueError(
                    "生产地址必须配置飞书登录：APP_ID、APP_SECRET 与 ALLOWED_TENANTS 不能为空。")
            dev_mode = True
            app_id, app_secret, tenants_raw = "dev-local", "dev-local-unused", "dev-local"
        elif missing:
            raise ValueError(
                "飞书登录配置不完整：APP_ID、APP_SECRET 与 ALLOWED_TENANTS 必须同时配置。")
        return cls(
            app_id=app_id, app_secret=app_secret,
            allowed_tenants=frozenset(item.strip() for item in tenants_raw.split(",")),
            ui_origin=get("UI_ORIGIN", "https://内网服务器:8502"),
            access_origin=get("ACCESS_ORIGIN", "https://内网服务器:8503"),
            private_root=get("PRIVATE_ROOT", str(_DEFAULT_ROOT)),
            allow_insecure_http=flag == "1", tls_certfile=get("TLS_CERTFILE"),
            tls_keyfile=get("TLS_KEYFILE"), bind_host=get("BIND_HOST", "0.0.0.0"),
            session_seconds=session_seconds, admin_user_ids=admin_ids, dev_mode=dev_mode,
        )
