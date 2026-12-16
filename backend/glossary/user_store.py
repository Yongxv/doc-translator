# -*- coding: utf-8 -*-
"""用户术语纠错存储：业务人员提交的「翻译不准的词汇」及其审核状态。

设计要点：
- 独立 SQLite（private_root/db/user_glossary.db），随私有卷持久化，镜像重建不丢；
  与 StateStore 同目录、同安全范式（短连接事务、WAL、忙碌超时、路径安全检查）。
- 三态工作流：pending（待审）→ approved（生效，注入翻译词汇库）/ rejected（驳回留档）。
- revision：仅当「已批准集合」变化（批准 / 驳回已生效项 / 删除已生效项）时自增，
  作为词汇库进程级缓存键的一部分，实现审核后自动刷新、免重启、跨进程一致。
"""
from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from ..state_store import UnsafePath, _assert_safe_path  # 复用统一的路径安全校验

VALID_LANGS = frozenset({"zh", "en", "de", "ja"})
_MAX_TERM = 200
_MAX_NOTE = 500
_MAX_ID_TEXT = 256

_STATUSES = ("pending", "approved", "rejected")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS glossary_terms (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_lang TEXT NOT NULL,
        target_lang TEXT NOT NULL,
        source_term TEXT NOT NULL,
        target_term TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
        submitted_open_id TEXT NOT NULL,
        submitted_name TEXT NOT NULL,
        created_at REAL NOT NULL,
        reviewed_open_id TEXT,
        reviewed_name TEXT,
        reviewed_at REAL,
        reject_reason TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_terms_status ON glossary_terms(status)",
    "CREATE INDEX IF NOT EXISTS idx_terms_submitter ON glossary_terms(submitted_open_id)",
    """CREATE TABLE IF NOT EXISTS glossary_meta (
        k TEXT PRIMARY KEY,
        v INTEGER NOT NULL
    )""",
)


class InvalidTerm(Exception):
    """提交的术语不合法（语言非法、术语为空、超长或含控制字符）。"""


@dataclass(frozen=True)
class TermRecord:
    """一条术语纠错记录。"""
    id: int
    source_lang: str
    target_lang: str
    source_term: str
    target_term: str
    note: str
    status: str
    submitted_open_id: str
    submitted_name: str
    created_at: float
    reviewed_open_id: Optional[str] = None
    reviewed_name: Optional[str] = None
    reviewed_at: Optional[float] = None
    reject_reason: Optional[str] = None


def _clean(value, maximum: int, field: str) -> str:
    """去首尾空白后校验：非空、限长、无控制字符。返回规范化文本。"""
    if not isinstance(value, str):
        raise InvalidTerm(f"{field}必须为文本。")
    text = value.strip()
    if not text:
        raise InvalidTerm(f"{field}不能为空。")
    if len(text) > maximum:
        raise InvalidTerm(f"{field}过长（上限 {maximum} 字符）。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvalidTerm(f"{field}含非法控制字符。")
    return text


def _clean_note(value) -> str:
    """备注可为空；非空时同样限长并去控制字符。"""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidTerm("备注必须为文本。")
    text = value.strip()
    if len(text) > _MAX_NOTE:
        raise InvalidTerm(f"备注过长（上限 {_MAX_NOTE} 字符）。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InvalidTerm("备注含非法控制字符。")
    return text


def _row_to_record(row) -> TermRecord:
    return TermRecord(
        id=row["id"], source_lang=row["source_lang"], target_lang=row["target_lang"],
        source_term=row["source_term"], target_term=row["target_term"], note=row["note"],
        status=row["status"], submitted_open_id=row["submitted_open_id"],
        submitted_name=row["submitted_name"], created_at=row["created_at"],
        reviewed_open_id=row["reviewed_open_id"], reviewed_name=row["reviewed_name"],
        reviewed_at=row["reviewed_at"], reject_reason=row["reject_reason"],
    )


_SELECT_COLUMNS = (
    "id, source_lang, target_lang, source_term, target_term, note, status, "
    "submitted_open_id, submitted_name, created_at, reviewed_open_id, "
    "reviewed_name, reviewed_at, reject_reason"
)


class UserGlossaryStore:
    """用户术语纠错存储；所有方法均在调用方线程内同步执行。"""

    def __init__(self, private_root, clock: Optional[Callable[[], float]] = None):
        self._clock = clock or time.time
        root = Path(private_root)
        db_dir = root / "db"
        self.db_path = db_dir / "user_glossary.db"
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
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO glossary_meta(k, v) VALUES('revision', 0) "
                "ON CONFLICT(k) DO NOTHING")
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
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

    @staticmethod
    def _bump(connection) -> None:
        connection.execute("UPDATE glossary_meta SET v = v + 1 WHERE k = 'revision'")

    def revision(self) -> int:
        rows = self._select("SELECT v FROM glossary_meta WHERE k='revision'")
        return int(rows[0][0]) if rows else 0

    # ------------------------------------------------------------------ 提交

    def _validate(self, source_lang, target_lang, source_term, target_term, note,
                  submitted_open_id, submitted_name):
        if source_lang not in VALID_LANGS or target_lang not in VALID_LANGS:
            raise InvalidTerm("语言代码非法（支持 zh/en/de/ja）。")
        if source_lang == target_lang:
            raise InvalidTerm("源语言与目标语言不能相同。")
        src = _clean(source_term, _MAX_TERM, "原文术语")
        tgt = _clean(target_term, _MAX_TERM, "正确译法")
        note_text = _clean_note(note)
        if not isinstance(submitted_open_id, str) or not submitted_open_id.strip():
            raise InvalidTerm("缺少提交人标识。")
        if not isinstance(submitted_name, str) or not submitted_name.strip():
            raise InvalidTerm("缺少提交人姓名。")
        return src, tgt, note_text

    def _insert(self, source_lang, target_lang, source_term, target_term, note,
                submitted_open_id, submitted_name) -> Dict:
        """校验并写入一条 pending 记录；精确重复（同向同原文同译文，pending/approved）
        则跳过。返回 {"id": int, "created": bool}。"""
        src, tgt, note_text = self._validate(
            source_lang, target_lang, source_term, target_term, note,
            submitted_open_id, submitted_name)
        now = self._clock()
        with self.transaction() as connection:
            dup = connection.execute(
                "SELECT id FROM glossary_terms WHERE source_lang=? AND target_lang=? "
                "AND LOWER(source_term)=LOWER(?) AND LOWER(target_term)=LOWER(?) "
                "AND status IN ('pending', 'approved') LIMIT 1",
                (source_lang, target_lang, src, tgt)).fetchone()
            if dup is not None:
                return {"id": int(dup["id"]), "created": False}
            cursor = connection.execute(
                "INSERT INTO glossary_terms(source_lang, target_lang, source_term, "
                "target_term, note, status, submitted_open_id, submitted_name, created_at) "
                "VALUES(?,?,?,?,?, 'pending', ?,?,?)",
                (source_lang, target_lang, src, tgt, note_text,
                 submitted_open_id.strip(), submitted_name.strip(), now))
            return {"id": int(cursor.lastrowid), "created": True}

    def submit(self, *, source_lang, target_lang, source_term, target_term, note="",
               submitted_open_id, submitted_name) -> int:
        """提交单条纠错术语，返回记录 id（重复则返回既有 id）。"""
        return self._insert(source_lang, target_lang, source_term, target_term, note,
                            submitted_open_id, submitted_name)["id"]

    def submit_bulk(self, rows, *, submitted_open_id, submitted_name) -> Dict:
        """批量提交。rows 为 dict 列表（键同 submit）。

        返回 {"added": int, "skipped": int, "errors": [{"row": i, "reason": str}]}。
        非法行记入 errors 并继续；精确重复计入 skipped。
        """
        added = skipped = 0
        errors: List[Dict] = []
        for i, row in enumerate(rows or []):
            if not isinstance(row, dict):
                errors.append({"row": i, "reason": "行格式非法"})
                continue
            try:
                result = self._insert(
                    row.get("source_lang"), row.get("target_lang"),
                    row.get("source_term"), row.get("target_term"),
                    row.get("note", ""), submitted_open_id, submitted_name)
            except InvalidTerm as exc:
                errors.append({"row": i, "reason": str(exc)})
                continue
            if result["created"]:
                added += 1
            else:
                skipped += 1
        return {"added": added, "skipped": skipped, "errors": errors}

    # ------------------------------------------------------------------ 查询

    def list_by_status(self, status: str, limit: int = 500, offset: int = 0) -> List[TermRecord]:
        if status not in _STATUSES:
            raise InvalidTerm("状态非法。")
        rows = self._select(
            f"SELECT {_SELECT_COLUMNS} FROM glossary_terms WHERE status=? "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (status, int(limit), int(offset)))
        return [_row_to_record(r) for r in rows]

    def list_pending(self, limit: int = 500, offset: int = 0) -> List[TermRecord]:
        return self.list_by_status("pending", limit, offset)

    def list_approved(self, limit: int = 500, offset: int = 0) -> List[TermRecord]:
        return self.list_by_status("approved", limit, offset)

    def list_by_submitter(self, open_id: str, limit: int = 200) -> List[TermRecord]:
        rows = self._select(
            f"SELECT {_SELECT_COLUMNS} FROM glossary_terms WHERE submitted_open_id=? "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (open_id, int(limit)))
        return [_row_to_record(r) for r in rows]

    def count(self, status: Optional[str] = None) -> int:
        if status is None:
            rows = self._select("SELECT COUNT(*) FROM glossary_terms")
        else:
            rows = self._select("SELECT COUNT(*) FROM glossary_terms WHERE status=?", (status,))
        return int(rows[0][0]) if rows else 0

    def active_entries(self) -> List[Dict[str, str]]:
        """已批准术语，供词汇库合并注入（不含审核/提交元数据）。"""
        rows = self._select(
            "SELECT source_lang, target_lang, source_term, target_term "
            "FROM glossary_terms WHERE status='approved' ORDER BY id")
        return [{"source_lang": r["source_lang"], "target_lang": r["target_lang"],
                 "source_term": r["source_term"], "target_term": r["target_term"]}
                for r in rows]

    # ------------------------------------------------------------------ 审核

    def _set_status(self, term_id, new_status, reviewer_open_id, reviewer_name,
                    reject_reason=None) -> bool:
        now = self._clock()
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM glossary_terms WHERE id=?", (int(term_id),)).fetchone()
            if row is None:
                return False
            old = row["status"]
            connection.execute(
                "UPDATE glossary_terms SET status=?, reviewed_open_id=?, reviewed_name=?, "
                "reviewed_at=?, reject_reason=? WHERE id=?",
                (new_status, reviewer_open_id, reviewer_name, now, reject_reason,
                 int(term_id)))
            # 仅当「已批准集合」发生变化时 bump revision（触发词汇库刷新）。
            if (old == "approved") != (new_status == "approved"):
                self._bump(connection)
        return True

    def approve(self, term_id, *, reviewer_open_id, reviewer_name) -> bool:
        return self._set_status(term_id, "approved", reviewer_open_id, reviewer_name)

    def reject(self, term_id, *, reviewer_open_id, reviewer_name, reason="") -> bool:
        return self._set_status(term_id, "rejected", reviewer_open_id, reviewer_name,
                                _clean_note(reason))

    def delete(self, term_id) -> bool:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status FROM glossary_terms WHERE id=?", (int(term_id),)).fetchone()
            if row is None:
                return False
            connection.execute("DELETE FROM glossary_terms WHERE id=?", (int(term_id),))
            if row["status"] == "approved":
                self._bump(connection)
        return True
