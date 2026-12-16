# -*- coding: utf-8 -*-
"""使用问题反馈存储：所有登录用户可提交使用中遇到的问题（多行文本），
管理员可汇总查看并标记处理状态。

设计要点：
- 独立 SQLite（private_root/db/feedback.db），随私有卷持久化，镜像重建不丢；
  与 StateStore / UserGlossaryStore 同目录、同安全范式（短连接事务、WAL、
  忙碌超时、路径安全检查）。
- 三态工作流：pending（待处理）→ resolved（已解决）/ ignored（已忽略），
  处理人与处理时间留痕，记录永久保留（无自动清理）。
- 纯新增：不改动任何既有表结构或存储文件。
"""
from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
import time
from pathlib import Path
from typing import Callable, List, Optional

from .state_store import UnsafePath, _assert_safe_path  # 复用统一的路径安全校验

_MAX_CONTENT = 2000
_MAX_NAME = 64
_MAX_OPEN_ID = 128

_STATUSES = ("pending", "resolved", "ignored")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'resolved', 'ignored')),
        submitted_open_id TEXT NOT NULL,
        submitted_name TEXT NOT NULL,
        created_at REAL NOT NULL,
        handled_open_id TEXT,
        handled_name TEXT,
        handled_at REAL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback(status)",
    "CREATE INDEX IF NOT EXISTS idx_feedback_submitter ON feedback(submitted_open_id)",
)


class InvalidFeedback(Exception):
    """提交的反馈内容不合法（为空、超长或含非法控制字符）。"""


@dataclass(frozen=True)
class FeedbackRecord:
    """一条问题反馈记录。"""

    id: int
    content: str
    status: str
    submitted_open_id: str
    submitted_name: str
    created_at: float
    handled_open_id: Optional[str] = None
    handled_name: Optional[str] = None
    handled_at: Optional[float] = None


def _has_illegal_control(text: str) -> bool:
    """多行文本允许 \\t \\n \\r，仅拒绝其它控制字符（ord<32 与 ord==127）。"""
    return any((ord(ch) < 32 and ch not in "\t\n\r") or ord(ch) == 127
               for ch in text)


def _clean_content(value) -> str:
    """反馈正文：去首尾空白后非空、限长、无非法控制字符。"""
    if not isinstance(value, str):
        raise InvalidFeedback("反馈内容必须为文本。")
    text = value.strip()
    if not text:
        raise InvalidFeedback("反馈内容不能为空。")
    if len(text) > _MAX_CONTENT:
        raise InvalidFeedback(f"反馈内容过长（上限 {_MAX_CONTENT} 字符）。")
    if _has_illegal_control(text):
        raise InvalidFeedback("反馈内容含非法控制字符。")
    return text


def _clean_name(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidFeedback("缺少提交人姓名。")
    text = value.strip()
    if len(text) > _MAX_NAME:
        raise InvalidFeedback(f"提交人姓名过长（上限 {_MAX_NAME} 字符）。")
    return text


def _clean_open_id(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidFeedback("缺少提交人标识。")
    text = value.strip()
    if len(text) > _MAX_OPEN_ID:
        raise InvalidFeedback("提交人标识过长。")
    return text


def _row_to_record(row) -> FeedbackRecord:
    return FeedbackRecord(
        id=row["id"], content=row["content"], status=row["status"],
        submitted_open_id=row["submitted_open_id"],
        submitted_name=row["submitted_name"], created_at=row["created_at"],
        handled_open_id=row["handled_open_id"], handled_name=row["handled_name"],
        handled_at=row["handled_at"],
    )


_SELECT_COLUMNS = (
    "id, content, status, submitted_open_id, submitted_name, created_at, "
    "handled_open_id, handled_name, handled_at"
)


class FeedbackStore:
    """使用问题反馈存储；所有方法均在调用方线程内同步执行。"""

    def __init__(self, private_root, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or time.time
        root = Path(private_root)
        db_dir = root / "db"
        self.db_path = db_dir / "feedback.db"
        # 先做安全检查，再创建目录，避免跟随任何已存在的重解析点。
        _assert_safe_path(root)
        _assert_safe_path(db_dir)
        _assert_safe_path(self.db_path)
        root.mkdir(parents=True, exist_ok=True)
        db_dir.mkdir(parents=True, exist_ok=True)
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
        connection = self._connect()
        try:
            return connection.execute(sql, args).fetchall()
        finally:
            connection.close()

    # ------------------------------------------------------------------ 提交

    def submit(self, *, content, submitted_open_id, submitted_name) -> int:
        """提交一条问题反馈，返回记录 id（新记录恒为 pending 状态）。"""
        text = _clean_content(content)
        oid = _clean_open_id(submitted_open_id)
        name = _clean_name(submitted_name)
        now = self._clock()
        with self.transaction() as connection:
            cursor = connection.execute(
                "INSERT INTO feedback(content, status, submitted_open_id, "
                "submitted_name, created_at) VALUES(?, 'pending', ?, ?, ?)",
                (text, oid, name, now))
            return int(cursor.lastrowid)

    # ------------------------------------------------------------------ 查询

    def list_by_submitter(self, open_id: str, limit: int = 100) -> List[FeedbackRecord]:
        """某用户提交过的全部反馈（新→旧）。"""
        rows = self._select(
            f"SELECT {_SELECT_COLUMNS} FROM feedback WHERE submitted_open_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (open_id, int(limit)))
        return [_row_to_record(r) for r in rows]

    def list_all(self, limit: int = 200, offset: int = 0) -> List[FeedbackRecord]:
        """全部用户反馈（新→旧），供管理员汇总查看。"""
        rows = self._select(
            f"SELECT {_SELECT_COLUMNS} FROM feedback "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (int(limit), int(offset)))
        return [_row_to_record(r) for r in rows]

    def count(self, status: Optional[str] = None) -> int:
        if status is None:
            rows = self._select("SELECT COUNT(*) FROM feedback")
        else:
            rows = self._select("SELECT COUNT(*) FROM feedback WHERE status=?",
                                (status,))
        return int(rows[0][0]) if rows else 0

    # ------------------------------------------------------------------ 处理

    def set_status(self, feedback_id, status, *, handler_open_id,
                   handler_name) -> bool:
        """标记处理状态（resolved/ignored 或重置回 pending），处理人留痕。

        返回是否有记录被更新（id 不存在返回 False）。
        """
        if status not in _STATUSES:
            raise InvalidFeedback("状态非法。")
        oid = _clean_open_id(handler_open_id)
        name = _clean_name(handler_name)
        now = self._clock()
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE feedback SET status=?, handled_open_id=?, handled_name=?, "
                "handled_at=? WHERE id=?",
                (status, oid, name, now, int(feedback_id)))
            return cursor.rowcount > 0
