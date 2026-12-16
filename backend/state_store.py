"""本地状态存储：用户身份、会话与 OAuth 状态（SQLite 短连接事务）。

安全约定：
- 会话令牌、防伪令牌与浏览器令牌仅保存 SHA-256 哈希，数据库不落明文。
- 每次访问使用独立短连接事务：WAL、外键开启、忙碌超时大于零。
- Windows 重解析点与符号链接一律视为不安全路径（UnsafePath）。
- 用户身份以（app_id, tenant_key, open_id）三元组唯一确定。
"""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import re
import secrets
import sqlite3
import stat
import time
from pathlib import Path
from typing import Callable, Optional

from .access_config import AccessConfig


class AccessDenied(Exception):
    """凭据无效或权限不足。"""


class UnsafePath(Exception):
    """存储路径不安全（符号链接或 Windows 重解析点）。"""


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY AUTOINCREMENT,
        app_id TEXT NOT NULL,
        tenant_key TEXT NOT NULL,
        open_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        UNIQUE(app_id, tenant_key, open_id)
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        app_id TEXT NOT NULL,
        csrf_hash TEXT,
        created_at REAL NOT NULL,
        duration_seconds INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS oauth_pending (
        state_hash TEXT PRIMARY KEY,
        verifier TEXT NOT NULL,
        browser_token_hash TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
        original_name TEXT NOT NULL,
        source_lang TEXT NOT NULL,
        target_lang TEXT NOT NULL,
        layout TEXT NOT NULL,
        strategy TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
        created_at REAL NOT NULL,
        finished_at REAL,
        expires_at REAL,
        error_code TEXT,
        error_summary TEXT,
        result_relpath TEXT,
        result_size_bytes INTEGER NOT NULL DEFAULT 0,
        output_ext TEXT,
        progress_step TEXT,
        progress_current INTEGER NOT NULL DEFAULT 0,
        progress_total INTEGER NOT NULL DEFAULT 0,
        result_stats TEXT,
        input_size_bytes INTEGER NOT NULL DEFAULT 0,
        cancel_requested INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_finished ON tasks(finished_at)",
)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _plain_text(value, maximum: int) -> bool:
    # 与配置校验一致的轻量文本校验：非空、无首尾空白、无控制字符、限长。
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= maximum
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))


def _is_reparse_or_link(info) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _assert_safe_path(path: Path) -> None:
    # 不存在的路径视作可新建；存在但为重解析点/链接则拒绝，绝不跟随。
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        raise UnsafePath("存储路径无法安全访问。") from None
    if _is_reparse_or_link(info):
        raise UnsafePath("存储路径不允许包含符号链接或 Windows 重解析点。")


@dataclass(frozen=True)
class Principal:
    """已通过会话校验的用户身份。"""
    user_id: int
    app_id: str
    tenant_key: str
    open_id: str
    display_name: str


class StateStore:
    """会话与用户状态存储；所有方法均在调用方线程内同步执行。"""

    def __init__(self, config: AccessConfig, clock: Optional[Callable[[], float]] = None):
        self._config = config
        self._clock = clock or time.time
        root = Path(config.private_root)
        db_dir = root / "db"
        self.db_path = db_dir / "state.db"
        # 先做安全检查，再创建目录，避免跟随任何已存在的重解析点。
        _assert_safe_path(root)
        _assert_safe_path(db_dir)
        _assert_safe_path(self.db_path)
        root.mkdir(parents=True, exist_ok=True)
        db_dir.mkdir(parents=True, exist_ok=True)
        (root / "tasks").mkdir(exist_ok=True)
        self._migrate()

    # ------------------------------------------------------------------ 基础

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _migrate(self) -> None:
        # 迁移使用自动提交连接：journal_mode 不能在事务内切换。
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            for statement in _SCHEMA:
                connection.execute(statement)
            # user_version 2：tasks 表补充翻译进度列。新库已由 _SCHEMA 建好，
            # 旧库（user_version<2）用 ALTER TABLE 幂等补齐缺失列。
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version < 2:
                existing = {row[1] for row
                            in connection.execute("PRAGMA table_info(tasks)")}
                for column, declaration in (
                        ("progress_step", "TEXT"),
                        ("progress_current", "INTEGER NOT NULL DEFAULT 0"),
                        ("progress_total", "INTEGER NOT NULL DEFAULT 0"),
                        ("result_stats", "TEXT")):
                    if column not in existing:
                        connection.execute("ALTER TABLE tasks ADD COLUMN "
                                           + column + " " + declaration)
                connection.execute("PRAGMA user_version=2")
            # user_version 3：tasks 表补充协作式取消标记列 cancel_requested。
            # 旧库（user_version<3）幂等 ALTER TABLE 补齐；新库已由 _SCHEMA 建好。
            if version < 3:
                existing = {row[1] for row
                            in connection.execute("PRAGMA table_info(tasks)")}
                if "cancel_requested" not in existing:
                    connection.execute("ALTER TABLE tasks ADD COLUMN "
                                       "cancel_requested INTEGER NOT NULL DEFAULT 0")
                connection.execute("PRAGMA user_version=3")
            # user_version 4：users 表补充登录追踪列，按现有会话与任务近似回填。
            # 登录次数从本次上线后开始精确累计，历史仅能按残留会话计数（下限 1）。
            if version < 4:
                existing = {row[1] for row
                            in connection.execute("PRAGMA table_info(users)")}
                for column, declaration in (
                        ("first_login_at", "REAL"),
                        ("last_login_at", "REAL"),
                        ("login_count", "INTEGER NOT NULL DEFAULT 0")):
                    if column not in existing:
                        connection.execute("ALTER TABLE users ADD COLUMN "
                                           + column + " " + declaration)
                connection.execute(
                    "UPDATE users SET "
                    "login_count = MAX(1, COALESCE((SELECT COUNT(*) FROM sessions s "
                    "WHERE s.user_id = users.user_id), 0)), "
                    "first_login_at = COALESCE("
                    "(SELECT MIN(s.created_at) FROM sessions s "
                    "WHERE s.user_id = users.user_id), "
                    "(SELECT MIN(t.created_at) FROM tasks t "
                    "WHERE t.owner_id = users.user_id)), "
                    "last_login_at = COALESCE("
                    "(SELECT MAX(s.created_at) FROM sessions s "
                    "WHERE s.user_id = users.user_id), "
                    "(SELECT MAX(t.created_at) FROM tasks t "
                    "WHERE t.owner_id = users.user_id)) "
                    "WHERE login_count = 0 AND first_login_at IS NULL")
                connection.execute("PRAGMA user_version=4")
            # user_version 5：tasks 表补充原始文件大小，供任务明细导出。
            if version < 5:
                existing = {row[1] for row
                            in connection.execute("PRAGMA table_info(tasks)")}
                if "input_size_bytes" not in existing:
                    connection.execute("ALTER TABLE tasks ADD COLUMN "
                                       "input_size_bytes INTEGER NOT NULL DEFAULT 0")
                connection.execute("PRAGMA user_version=5")
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        """短连接事务：立即获取写锁，保证并发下的读-改-写原子性。"""
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _select(self, sql: str, args=()):
        # 只读查询使用独立短连接，不占用也不干扰写事务。
        connection = self._connect()
        try:
            return connection.execute(sql, args).fetchall()
        finally:
            connection.close()

    # ------------------------------------------------------------------ 会话

    def create_session(self, tenant_key: str, open_id: str, display_name: str,
                       previous_token: Optional[str] = None) -> str:
        if tenant_key not in self._config.allowed_tenants:
            # 先拒绝未授权租户，保证不产生任何用户行。
            raise AccessDenied("租户未在白名单中，禁止登录。")
        if not _plain_text(tenant_key, 256) or not _plain_text(open_id, 256):
            raise ValueError("租户与用户标识必须为非空文本且不含控制字符。")
        if not _plain_text(display_name, 256):
            raise ValueError("显示名称必须为非空文本且不含控制字符。")
        if previous_token is not None and not _plain_text(previous_token, 4096):
            raise ValueError("旧会话令牌无效。")
        now = self._clock()
        with self.transaction() as connection:
            if previous_token is not None:
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash=? AND app_id=?",
                    (_sha256(previous_token), self._config.app_id))
            connection.execute(
                "INSERT INTO users(app_id, tenant_key, open_id, display_name,"
                " first_login_at, last_login_at, login_count) VALUES(?,?,?,?,?,?,1) "
                "ON CONFLICT(app_id, tenant_key, open_id) "
                "DO UPDATE SET display_name=excluded.display_name, "
                "last_login_at=excluded.last_login_at, "
                "login_count=users.login_count+1, "
                "first_login_at=COALESCE(users.first_login_at, excluded.first_login_at)",
                (self._config.app_id, tenant_key, open_id, display_name, now, now))
            user_id = connection.execute(
                "SELECT user_id FROM users WHERE app_id=? AND tenant_key=? AND open_id=?",
                (self._config.app_id, tenant_key, open_id)).fetchone()[0]
            token = secrets.token_urlsafe(32)
            connection.execute(
                "INSERT INTO sessions(token_hash, user_id, app_id, csrf_hash, "
                "created_at, duration_seconds) VALUES(?,?,?,NULL,?,?)",
                (_sha256(token), user_id, self._config.app_id, now,
                 int(self._config.session_seconds)))
        return token

    def resolve_session(self, token) -> Optional[Principal]:
        if not isinstance(token, str) or not token:
            return None
        rows = self._select(
            "SELECT s.user_id, s.app_id, s.created_at, s.duration_seconds, "
            "u.tenant_key, u.open_id, u.display_name "
            "FROM sessions s JOIN users u ON u.user_id = s.user_id WHERE s.token_hash=?",
            (_sha256(token),))
        if not rows:
            return None
        user_id, app_id, created_at, duration, tenant_key, open_id, display_name = rows[0]
        # 应用边界与租户白名单在读取时重新校验，防止跨应用/跨租户令牌复用。
        if app_id != self._config.app_id or tenant_key not in self._config.allowed_tenants:
            return None
        # 有效当且仅当 now < created + duration，到期即刻失效。
        if self._clock() >= created_at + duration:
            return None
        return Principal(user_id=user_id, app_id=app_id, tenant_key=tenant_key,
                         open_id=open_id, display_name=display_name)

    def _require_principal(self, token) -> Principal:
        principal = self.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期。")
        return principal

    def revoke_session(self, token) -> None:
        if not isinstance(token, str) or not token:
            return
        with self.transaction() as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash=? AND app_id=?",
                               (_sha256(token), self._config.app_id))

    def revoke_user_sessions(self, token) -> None:
        # 只接受活动会话令牌；用户 ID 等伪造输入一律拒绝。
        principal = self._require_principal(token)
        with self.transaction() as connection:
            connection.execute("DELETE FROM sessions WHERE user_id=? AND app_id=?",
                               (principal.user_id, self._config.app_id))

    def csrf_token(self, token) -> str:
        principal = self._require_principal(token)
        csrf = secrets.token_urlsafe(32)
        with self.transaction() as connection:
            connection.execute("UPDATE sessions SET csrf_hash=? WHERE token_hash=? AND user_id=?",
                               (_sha256(csrf), _sha256(token), principal.user_id))
        return csrf

    def verify_csrf(self, token, csrf) -> bool:
        if not isinstance(token, str) or not token:
            return False
        if not _plain_text(csrf, 4096):
            return False
        if self.resolve_session(token) is None:
            return False
        rows = self._select("SELECT csrf_hash FROM sessions WHERE token_hash=?", (_sha256(token),))
        if not rows or rows[0][0] is None:
            return False
        return secrets.compare_digest(rows[0][0], _sha256(csrf))

    # ------------------------------------------------------------------ OAuth

    def create_oauth_state(self, browser_token: str, verifier: str) -> str:
        if not _plain_text(browser_token, 512):
            raise ValueError("浏览器绑定令牌无效。")
        if (not isinstance(verifier, str) or not 43 <= len(verifier) <= 128
                or not re.fullmatch(r"[A-Za-z0-9\-._~]+", verifier)):
            raise ValueError("PKCE 校验器必须为 43 到 128 个字符的安全字符序列。")
        state = secrets.token_urlsafe(32)
        with self.transaction() as connection:
            connection.execute(
                "INSERT INTO oauth_pending(state_hash, verifier, browser_token_hash, created_at) "
                "VALUES(?,?,?,?)",
                (_sha256(state), verifier, _sha256(browser_token), self._clock()))
        return state

    def consume_oauth_state(self, state, browser_token):
        if not isinstance(state, str) or not state:
            return None
        if not isinstance(browser_token, str) or not browser_token:
            return None
        # 删除即消费：即使浏览器令牌不匹配，状态也一并失效以防枚举；
        # RETURNING 保证并发下仅一个调用能拿到该行。
        with self.transaction() as connection:
            row = connection.execute(
                "DELETE FROM oauth_pending WHERE state_hash=? "
                "RETURNING verifier, browser_token_hash, created_at",
                (_sha256(state),)).fetchone()
        if row is None:
            return None
        if row["browser_token_hash"] != _sha256(browser_token):
            return None
        if self._clock() >= row["created_at"] + self._config.oauth_seconds:
            return None
        return row["verifier"]

    # ------------------------------------------------------------------ 清理

    def cleanup_expired(self) -> int:
        now = self._clock()
        with self.transaction() as connection:
            gone_sessions = connection.execute(
                "DELETE FROM sessions WHERE created_at + duration_seconds <= ?", (now,)).rowcount
            gone_oauth = connection.execute(
                "DELETE FROM oauth_pending WHERE created_at + ? <= ?",
                (self._config.oauth_seconds, now)).rowcount
        return gone_sessions + gone_oauth

    # ------------------------------------------------------------------ 管理员

    def is_admin(self, principal) -> bool:
        """统一的管理员判定：开发模式全员，否则按 open_id 白名单。"""
        if principal is None:
            return False
        if self._config.dev_mode:
            return True
        return principal.open_id in self._config.admin_user_ids
