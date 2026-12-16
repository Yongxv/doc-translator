"""翻译历史服务：任务生命周期、本人历史与产物下载。

关键不变式：
- 任务目录固定为 private_root/tasks/<uuid4>/work/{source,output}.<ext>，
  归档成功后产物被原子重命名为 tasks/<uuid>/result.<ext>，先文件后数据库。
- 失败信息一律脱敏：仅固定错误码与固定中文摘要，不落原始异常文本。
- 下载路径逐项校验（UUID、归属、状态、有效期、相对路径形态、真实路径
  边界、重解析点/符号链接），任何一环失败统一抛 AccessDenied。
"""
from dataclasses import dataclass
import gc
import json
import os
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import time
import uuid
import warnings
from typing import Callable, Optional, Tuple

from . import concurrency
from .access_config import AccessConfig
from .state_store import AccessDenied, StateStore


class ArchiveError(Exception):
    """任务归档失败（已脱敏）。"""


class ConcurrencyLimitReached(Exception):
    """同一用户同时进行中的翻译任务已达上限（已脱敏，供前端中性提示）。"""


SUPPORTED_EXTS = (".pdf", ".docx", ".pptx", ".xlsx")
LAYOUTS = ("mono", "bilingual", "bilingual_lr")
STRATEGIES = ("direct",)
MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_ERROR_SUMMARY = "翻译失败，请重试。"
_INTERRUPTED_SUMMARY = "任务因服务中断而失败，请重新提交。"
_OCR_UNREADABLE_SUMMARY = "扫描件未能识别出有效文字，请确认扫描件清晰度，或改用含可复制文字层的 PDF。"
_EMPTY_DOC_SUMMARY = "文档未提取到可翻译文字。若为扫描件/图片型文档请上传清晰版本（PDF 与图片型 Word 会自动 OCR），或确认文档非空白。"
_CANCELLED_SUMMARY = "已按你的要求终止翻译。"
_LEGACY_DOC_SUMMARY = (
    "文件实为旧版 Word（.doc）或非标准 .docx 包，无法解析。"
    "请用 Word 打开后「另存为」.docx 格式再上传。")
_UNREADABLE_DOCX_SUMMARY = (
    "Word 文档已损坏或加密，无法打开。请确认文件能正常打开后重新上传。")

_HISTORY_COLUMNS = (
    "t.task_id, t.owner_id, t.original_name, t.source_lang, t.target_lang, "
    "t.layout, t.strategy, t.status, t.created_at, t.finished_at, t.expires_at, "
    "t.error_code, t.error_summary, t.output_ext, "
    "t.progress_step, t.progress_current, t.progress_total, t.result_stats"
)

# 管理员与本人列表共用的完整列（含属主信息）。
_OWNER_COLUMNS = _HISTORY_COLUMNS + ", u.display_name AS owner_name, u.open_id AS owner_open_id, t.result_size_bytes"


def _sanitize_name(value) -> str:
    # 仅取基名并剔除控制字符；必须以受支持的文档扩展名结尾（大小写不敏感）。
    if not isinstance(value, str):
        raise ValueError("文件名必须为文本。")
    base = value.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in base if ord(ch) >= 32 and ord(ch) != 127)
    if not cleaned or cleaned != cleaned.strip():
        raise ValueError("文件名无效。")
    suffix = PurePosixPath(cleaned).suffix.lower()
    if suffix not in SUPPORTED_EXTS:
        raise ValueError("仅支持 PDF、DOCX、PPTX、XLSX 文档。")
    return cleaned


def _validate_pagination(page, page_size) -> Tuple[int, int]:
    if type(page) is not int or type(page_size) is not int:
        raise ValueError("分页参数必须为整数。")
    if page < 0 or not 1 <= page_size <= 100:
        raise ValueError("分页参数超出允许范围。")
    return page * page_size, page_size


def _redact_result_stats(result) -> Optional[str]:
    """从翻译结果提取可展示统计（脱敏）：仅保留 stats 与 file_type，剔除
    output_path 等本地路径；序列化失败返回 None，绝不阻断归档主流程。"""
    if not isinstance(result, dict):
        return None
    persist = {"stats": result.get("stats", {}),
               "file_type": result.get("file_type", "")}
    try:
        return json.dumps(persist, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class TaskHandle:
    """进行中任务的句柄；owner 冻结，伪造句柄无法通过终态校验。"""
    task_id: str
    owner_id: int
    workdir: Path
    input_path: Path
    staging_path: Path
    original_name: str
    output_ext: str
    source_lang: str
    target_lang: str
    layout: str
    strategy: str


@dataclass(frozen=True)
class TaskRecord:
    """终态或进行中任务的只读视图。"""
    task_id: str
    owner_id: int
    original_name: str
    source_lang: str
    target_lang: str
    layout: str
    strategy: str
    status: str
    created_at: float
    finished_at: Optional[float]
    expires_at: Optional[float]
    error_code: Optional[str]
    error_summary: Optional[str]
    output_ext: Optional[str]
    owner_name: str
    owner_open_id: str
    result_size_bytes: int
    progress_step: Optional[str] = None
    progress_current: int = 0
    progress_total: int = 0
    result_stats: Optional[str] = None


@dataclass(frozen=True)
class Download:
    """通过全部安全校验后的产物下载视图。"""
    path: Path
    download_name: str
    mime: str
    expires_at: float


def _reparse_or_link(info) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


class HistoryService:
    """围绕 StateStore 构建的翻译历史服务。"""

    def __init__(self, store: StateStore, clock: Optional[Callable[[], float]] = None):
        self._store = store
        self._clock = clock or time.time
        self._config: AccessConfig = store._config
        self._retention = int(self._config.retention_seconds)

    # ------------------------------------------------------------------ 生命周期

    def begin(self, token, original_name, source_lang, target_lang, layout, strategy) -> TaskHandle:
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法提交翻译任务。")
        name = _sanitize_name(original_name)
        if strategy not in STRATEGIES:
            raise ValueError("翻译策略仅支持 direct。")
        if layout not in LAYOUTS:
            raise ValueError("排版模式仅支持 mono 或 bilingual。")
        for lang in (source_lang, target_lang):
            if not isinstance(lang, str) or not lang or len(lang) > 16 or lang != lang.strip():
                raise ValueError("源语言与目标语言配置无效。")
        ext = PurePosixPath(name).suffix.lower()
        output_ext = ext
        task_id = str(uuid.uuid4())
        # 顺序说明（勿改回旧的“先文件后库”）：COUNT+INSERT 必须同一事务，
        # 才能原子拒绝超限提交；mkdir 后置保证拒绝路径不留任何磁盘痕迹；
        # mkdir 自身失败由下方 OSError 兜底（标记 failed 后抛脱敏 ArchiveError）。
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE owner_id=? AND status='running'",
                (principal.user_id,)).fetchone()
            running = row[0]
            if running >= concurrency.max_concurrent_tasks():
                raise ConcurrencyLimitReached(
                    "已达同时翻译上限，请等待现有任务完成后再提交。")
            connection.execute(
                "INSERT INTO tasks(task_id, owner_id, original_name, source_lang, target_lang, "
                "layout, strategy, status, created_at) VALUES(?,?,?,?,?,?,?,'running',?)",
                (task_id, principal.user_id, name, source_lang, target_lang,
                 layout, strategy, self._clock()))
        workdir = self._config.private_root / "tasks" / task_id / "work"
        try:
            workdir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 行已提交（占用名额）：立即标记失败释放名额，绝不泄漏带绝对路径的裸 OSError。
            self._finalize_row(task_id, "failed", "workdir_failed", _ERROR_SUMMARY)
            raise ArchiveError("任务初始化失败，请重试。") from None
        handle = TaskHandle(
            task_id=task_id, owner_id=principal.user_id, workdir=workdir,
            input_path=workdir / ("source" + ext), staging_path=workdir / ("output" + output_ext),
            original_name=name, output_ext=output_ext,
            source_lang=source_lang, target_lang=target_lang, layout=layout, strategy=strategy)
        return handle

    def complete(self, task: TaskHandle, path=None, result=None) -> TaskRecord:
        self._assert_live(task)
        if path is not None:
            source = Path(path)
            # 显式传入 path：保持严格校验（扩展名必须与任务登记输出一致）。
            expected_ext = None
        else:
            source = task.staging_path
            # 扫描件 PDF 经 OCR 重建为 DOCX：pipeline 在 workdir 内写出与 staging
            # 同名但换扩展的真实产物（output.pdf→output.docx）。出于安全绝不采用其
            # 返回的绝对 output_path（可能指向 workdir 之外），仅在 workdir 内按同名
            # 换扩展定位真实文件；找不到则回退 staging，保持旧行为不变。
            if isinstance(result, dict):
                produced = result.get("output_path")
                if isinstance(produced, str) and produced:
                    alt_ext = PurePosixPath(produced).suffix.lower()
                    if alt_ext and alt_ext != task.output_ext:
                        alt = task.staging_path.with_suffix(alt_ext)
                        if alt.parent == task.workdir and alt.is_file():
                            source = alt
            expected_ext = source.suffix.lower()
        actual_ext = source.suffix.lower()
        self._validate_staging(task, source, expected_ext)
        result_path = task.workdir.parent / ("result" + actual_ext)
        relpath = "tasks/" + task.task_id + "/result" + actual_ext
        size = source.stat().st_size
        input_size = self._input_size(task.input_path)
        now = self._clock()
        stats_json = _redact_result_stats(result)
        try:
            # 先原子落盘，后提交数据库成功状态。
            os.replace(source, result_path)
        except OSError:
            self._finalize_row(task.task_id, "failed", "archive_failed", _ERROR_SUMMARY,
                               input_path=task.input_path)
            raise ArchiveError("任务归档失败，请重试。") from None
        try:
            with self._store.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE tasks SET status='success', finished_at=?, expires_at=?, "
                    "result_relpath=?, output_ext=?, result_size_bytes=?, input_size_bytes=?, "
                    "result_stats=? "
                    "WHERE task_id=? AND owner_id=? AND status='running'",
                    (now, now + self._retention, relpath, actual_ext, size, input_size,
                     stats_json, task.task_id, task.owner_id))
                if cursor.rowcount != 1:
                    raise sqlite3.OperationalError("任务状态已被并发修改。")
        except sqlite3.Error:
            # 数据库提交失败：删除已落盘结果，绝不报告成功。
            try:
                result_path.unlink()
            except OSError:
                pass
            raise ArchiveError("任务归档失败，请重试。") from None
        if os.name == "nt":
            # 归档链路中调用方可能在 replace 钩子里以短生命周期连接检视任务
            # 状态；此类连接依赖周期性回收释放 db 文件句柄（Windows 不允许
            # 删除被占用文件），这里同步回收一次，避免句柄滞留。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", ResourceWarning)
                gc.collect()
        return self._record(task.task_id)

    def fail(self, task: TaskHandle, error=None) -> TaskRecord:
        # error 参数仅用于调用方记录，任何原始异常文本都不落库。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "translation_failed", _ERROR_SUMMARY,
                           input_path=task.input_path)
        return self._record(task.task_id)

    def fail_scan_unreadable(self, task: TaskHandle) -> TaskRecord:
        # 扫描件无法识别的专用失败终态：写入预定义摘要（非原始异常文本），
        # 与 _INTERRUPTED_SUMMARY 同类，可安全落库并向用户展示具体原因。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "scan_unreadable", _OCR_UNREADABLE_SUMMARY,
                           input_path=task.input_path)
        return self._record(task.task_id)

    def fail_legacy_doc(self, task: TaskHandle) -> TaskRecord:
        # 旧版 .doc 改名 .docx 或非标准包：落“另存为 .docx”的可操作提示。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "legacy_doc", _LEGACY_DOC_SUMMARY,
                           input_path=task.input_path)
        return self._record(task.task_id)

    def fail_unreadable_docx(self, task: TaskHandle) -> TaskRecord:
        # Word 文档损坏/加密导致无法打开：专用提示，而非笼统翻译失败。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "unreadable_docx",
                           _UNREADABLE_DOCX_SUMMARY, input_path=task.input_path)
        return self._record(task.task_id)

    def fail_empty_document(self, task: TaskHandle) -> TaskRecord:
        # 文档无可翻译内容（0 段）的专用失败终态：写入预定义摘要（非原始异常文本）。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "empty_document", _EMPTY_DOC_SUMMARY,
                           input_path=task.input_path)
        return self._record(task.task_id)

    def fail_cancelled(self, task: TaskHandle) -> TaskRecord:
        # 用户主动终止：落 failed 终态并标记 error_code='cancelled'（不改 status CHECK），
        # 写入固定中性摘要（非原始异常文本），历史列表据此显示「已终止」。
        self._assert_live(task)
        self._finalize_row(task.task_id, "failed", "cancelled", _CANCELLED_SUMMARY,
                           input_path=task.input_path)
        return self._record(task.task_id)

    def cleanup_work(self, task: TaskHandle) -> None:
        # 仅清理该任务自身的 work 目录，可重复调用。
        shutil.rmtree(task.workdir, ignore_errors=True)

    def update_progress(self, task: TaskHandle, step: str, current: int, total: int) -> None:
        """更新进行中任务的翻译进度（写库节流由调用方控制）。

        仅对 status='running' 且属主匹配的任务生效；任务已终结或不存在时
        静默忽略（进度属非关键路径，绝不抛异常打断翻译）。step 限长 200，
        current/total 规整为非负整数。
        """
        if not isinstance(step, str):
            step = ""
        step = step[:200]
        try:
            current = max(0, int(current))
            total = max(0, int(total))
        except (TypeError, ValueError):
            return
        with self._store.transaction() as connection:
            connection.execute(
                "UPDATE tasks SET progress_step=?, progress_current=?, progress_total=? "
                "WHERE task_id=? AND owner_id=? AND status='running'",
                (step, current, total, task.task_id, task.owner_id))

    def request_cancel(self, token, task_id) -> bool:
        """请求终止本人正在运行的任务（协作式取消）。

        仅对属主匹配且 status='running' 的任务置取消标记；返回是否命中。
        会话无效抛 AccessDenied；越权/不存在/已终态统一返回 False（不泄露存在性）。
        """
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法终止任务。")
        if not isinstance(task_id, str) or not task_id:
            return False
        with self._store.transaction() as connection:
            cursor = connection.execute(
                "UPDATE tasks SET cancel_requested=1 "
                "WHERE task_id=? AND owner_id=? AND status='running'",
                (task_id, principal.user_id))
            return cursor.rowcount == 1

    def is_cancel_requested(self, task: TaskHandle) -> bool:
        """后台翻译线程轮询：该任务是否已被请求终止（读库，属主由句柄冻结）。"""
        rows = self._store._select(
            "SELECT cancel_requested FROM tasks WHERE task_id=? AND owner_id=?",
            (task.task_id, task.owner_id))
        return bool(rows) and bool(rows[0][0])

    # ------------------------------------------------------------------ 查询

    def list_history(self, token, page=0, page_size=20):
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法查看历史。")
        offset, limit = _validate_pagination(page, page_size)
        rows = self._store._select(
            "SELECT " + _OWNER_COLUMNS + " FROM tasks t "
            "JOIN users u ON u.user_id = t.owner_id "
            "WHERE t.owner_id=? AND t.status IN ('success','failed') AND t.expires_at > ? "
            "ORDER BY t.finished_at DESC LIMIT ? OFFSET ?",
            (principal.user_id, self._clock(), limit, offset))
        return [self._to_record(row) for row in rows]

    def list_running(self, token):
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法查看进行中任务。")
        rows = self._store._select(
            "SELECT " + _OWNER_COLUMNS + " FROM tasks t "
            "JOIN users u ON u.user_id = t.owner_id "
            "WHERE t.owner_id=? AND t.status='running' ORDER BY t.created_at ASC",
            (principal.user_id,))
        return [self._to_record(row) for row in rows]

    def get_task(self, token, task_id):
        """按 task_id 查询单个任务（校验属主）；不存在或无权返回 None。

        供前端轮询进行中任务的进度，以及刷新后恢复展示使用。
        """
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法查询任务。")
        if not isinstance(task_id, str) or not task_id:
            return None
        rows = self._store._select(
            "SELECT " + _OWNER_COLUMNS + " FROM tasks t "
            "JOIN users u ON u.user_id = t.owner_id "
            "WHERE t.task_id=? AND t.owner_id=?", (task_id, principal.user_id))
        if not rows:
            return None
        return self._to_record(rows[0])

    def list_all_history(self, token, keyword=None, status=None,
                          owner_open_id=None, page=0, page_size=20):
        """管理员视图：全部用户的终态任务，按完成时间倒序，支持过滤与分页。"""
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法查看历史。")
        if not self._store.is_admin(principal):
            raise AccessDenied("仅管理员可以查看全部用户历史。")
        offset, limit = _validate_pagination(page, page_size)
        if status is not None and status not in ("success", "failed"):
            raise ValueError("状态过滤仅支持 success 或 failed。")
        if keyword is not None and (not isinstance(keyword, str) or not keyword
                                    or keyword != keyword.strip() or len(keyword) > 256):
            raise ValueError("关键词过滤必须为非空文本。")
        if owner_open_id is not None and (not isinstance(owner_open_id, str)
                                          or not owner_open_id or len(owner_open_id) > 256):
            raise ValueError("用户过滤必须为非空文本。")
        clauses = ["t.status IN ('success','failed')", "t.expires_at > ?"]
        args = [self._clock()]
        if keyword is not None:
            # SQLite 的 instr 区分大小写，两侧同步 lower 实现不区分大小写子串。
            clauses.append("instr(lower(t.original_name), lower(?)) > 0")
            args.append(keyword)
        if status is not None:
            clauses.append("t.status = ?")
            args.append(status)
        if owner_open_id is not None:
            clauses.append("u.open_id = ?")
            args.append(owner_open_id)
        rows = self._store._select(
            "SELECT " + _OWNER_COLUMNS + " FROM tasks t "
            "JOIN users u ON u.user_id = t.owner_id WHERE " + " AND ".join(clauses)
            + " ORDER BY t.finished_at DESC LIMIT ? OFFSET ?",
            (*args, limit, offset))
        return [self._to_record(row) for row in rows]

    def admin_stats(self, token) -> dict:
        """管理员统计：所有数字均由 SQL 聚合得出，不遍历文件系统。"""
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法查看统计。")
        if not self._store.is_admin(principal):
            raise AccessDenied("仅管理员可以查看统计。")
        now = self._clock()
        visible = "t.status IN ('success','failed') AND t.expires_at > ?"
        total_users = self._store._select("SELECT count(*) FROM users")[0][0]
        by_status = {"success": 0, "failed": 0}
        for state, count in self._store._select(
                "SELECT t.status, count(*) FROM tasks t WHERE " + visible
                + " GROUP BY t.status", (now,)):
            by_status[state] = count
        total_tasks = by_status["success"] + by_status["failed"]
        total_storage = self._store._select(
            "SELECT coalesce(sum(t.result_size_bytes), 0) FROM tasks t WHERE " + visible,
            (now,))[0][0]
        running = self._store._select(
            "SELECT count(*) FROM tasks WHERE status='running'")[0][0]
        # 近 7 天（含今天）按 finished_at 的本地日期分组。
        today = datetime.fromtimestamp(now).date()
        window = {(today - timedelta(days=offset)).isoformat(): 0 for offset in range(6, -1, -1)}
        for day, count in self._store._select(
                "SELECT strftime('%Y-%m-%d', t.finished_at, 'unixepoch', 'localtime') AS day, "
                "count(*) FROM tasks t WHERE " + visible + " GROUP BY day", (now,)):
            if day in window:
                window[day] = count
        top_users = [
            {"open_id": row[0], "name": row[1], "tasks": row[2], "storage_bytes": row[3]}
            for row in self._store._select(
                "SELECT u.open_id, u.display_name, count(*) AS tasks, "
                "coalesce(sum(t.result_size_bytes), 0) AS storage_bytes FROM tasks t "
                "JOIN users u ON u.user_id = t.owner_id WHERE " + visible
                + " GROUP BY t.owner_id ORDER BY tasks DESC, storage_bytes DESC, u.open_id ASC "
                  "LIMIT 5", (now,))]
        return {
            "total_users": total_users,
            "total_tasks": total_tasks,
            "total_storage_bytes": total_storage,
            "by_status": by_status,
            "running": running,
            "daily": [{"date": day, "count": count} for day, count in window.items()],
            "top_users": top_users,
        }

    def get_download(self, token, task_id) -> Download:
        principal = self._store.resolve_session(token)
        if principal is None:
            raise AccessDenied("会话无效或已过期，无法下载。")
        if not isinstance(task_id, str):
            raise AccessDenied("任务不存在。")
        try:
            if str(uuid.UUID(task_id)) != task_id:
                raise ValueError
        except ValueError:
            raise AccessDenied("任务不存在。") from None
        rows = self._store._select(
            "SELECT " + _HISTORY_COLUMNS + ", t.result_relpath FROM tasks t WHERE t.task_id=?",
            (task_id,))
        if not rows:
            raise AccessDenied("任务不存在。")
        row = rows[0]
        if row["owner_id"] != principal.user_id and not self._store.is_admin(principal):
            raise AccessDenied("仅任务属主或管理员可以下载该产物。")
        if row["status"] != "success":
            raise AccessDenied("任务尚未成功完成，无法下载。")
        expires_at = row["expires_at"]
        if expires_at is None or not self._clock() < expires_at:
            raise AccessDenied("产物已过保留期，无法下载。")
        relpath = row["result_relpath"]
        output_ext = row["output_ext"]
        parts = PurePosixPath(str(relpath)).parts
        if (not isinstance(relpath, str) or len(parts) != 3 or parts[0] != "tasks"
                or parts[1] != task_id or parts[2] != "result" + str(output_ext)):
            raise AccessDenied("产物路径校验失败。")
        path = self._config.private_root / Path(*parts)
        self._assert_downloadable(path)
        stem = PurePosixPath(row["original_name"]).stem
        layout = row["layout"]
        if layout == "bilingual":
            layout_suffix = "_bilingual"
        elif layout == "bilingual_lr":
            layout_suffix = "_bilingual_lr"
        else:
            layout_suffix = ""
        download_name = stem + "_translated" + layout_suffix + str(output_ext)
        # 防御：即使库被篡改出白名单外扩展名，也按不可下载处理而非抛出内部错误
        mime = MIME_BY_EXT.get(str(output_ext).lower())
        if mime is None:
            raise AccessDenied("产物路径校验失败。")
        return Download(path=path, download_name=download_name,
                        mime=mime, expires_at=expires_at)

    # ------------------------------------------------------------------ 维护

    def cleanup_expired(self) -> int:
        now = self._clock()
        tasks_dir = self._config.private_root / "tasks"
        removed = 0
        rows = self._store._select(
            "SELECT task_id FROM tasks WHERE status != 'running' AND expires_at IS NOT NULL "
            "AND expires_at <= ?", (now,))
        for (task_id,) in rows:
            try:
                self._remove_task_dir(tasks_dir / task_id)
            except OSError:
                # 文件被占用或目录不安全：保留元数据，等待下次重试。
                continue
            with self._store.transaction() as connection:
                connection.execute(
                    "DELETE FROM tasks WHERE task_id=? AND status != 'running'", (task_id,))
            removed += 1
        known = {row[0] for row in self._store._select("SELECT task_id FROM tasks")}
        try:
            entries = list(tasks_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            try:
                uuid.UUID(entry.name)
            except (ValueError, AttributeError):
                continue  # 非 UUID 目录不属于本系统，一律不动。
            if entry.name in known:
                continue
            try:
                self._remove_task_dir(entry)
                removed += 1
            except OSError:
                continue
        return removed

    def recover_interrupted(self, confirmed_stopped: bool = False) -> int:
        if not confirmed_stopped:
            raise ValueError("必须先确认服务进程已完全停止，再执行中断恢复。")
        now = self._clock()
        rows = self._store._select(
            "SELECT task_id, owner_id FROM tasks WHERE status='running'")
        for task_id, owner_id in rows:
            with self._store.transaction() as connection:
                cursor = connection.execute(
                    "UPDATE tasks SET status='failed', error_code='interrupted', "
                    "error_summary=?, finished_at=?, expires_at=? "
                    "WHERE task_id=? AND status='running'",
                    (_INTERRUPTED_SUMMARY, now, now + self._retention, task_id))
                if cursor.rowcount != 1:
                    continue
            shutil.rmtree(self._config.private_root / "tasks" / task_id / "work",
                          ignore_errors=True)
        return len(rows)

    # ------------------------------------------------------------------ 内部

    def _assert_live(self, task: TaskHandle) -> None:
        rows = self._store._select(
            "SELECT owner_id, status FROM tasks WHERE task_id=?", (task.task_id,))
        if not rows or rows[0][0] != task.owner_id or rows[0][1] != "running":
            raise AccessDenied("任务不存在、已结束或无权操作。")

    def _validate_staging(self, task: TaskHandle, source: Path,
                          expected_ext: Optional[str] = None) -> None:
        if not source.parent == task.workdir:
            raise ArchiveError("归档文件必须位于任务工作目录内。")
        # 默认要求与任务登记的输出扩展名一致；扫描件 PDF 经 OCR 重建为 DOCX 时，
        # 调用方传入真实产物扩展名 expected_ext，此时以它为准（仍须落在白名单内）。
        expected = expected_ext if expected_ext is not None else task.output_ext
        if source.suffix.lower() != expected:
            raise ArchiveError("归档文件扩展名与任务输出不一致。")
        if expected not in SUPPORTED_EXTS:
            raise ArchiveError("归档文件扩展名不受支持。")
        try:
            info = source.stat()
        except OSError:
            raise ArchiveError("归档文件不存在。") from None
        if not stat.S_ISREG(info.st_mode):
            raise ArchiveError("归档文件必须是普通文件。")

    @staticmethod
    def _input_size(path) -> int:
        try:
            info = Path(path).stat()
        except (OSError, TypeError):
            return 0
        return info.st_size if stat.S_ISREG(info.st_mode) else 0

    def _finalize_row(self, task_id: str, status: str, error_code: str,
                      error_summary: str, input_path=None) -> None:
        now = self._clock()
        with self._store.transaction() as connection:
            cursor = connection.execute(
                "UPDATE tasks SET status=?, error_code=?, error_summary=?, finished_at=?, "
                "expires_at=?, result_size_bytes=0, input_size_bytes=? "
                "WHERE task_id=? AND status='running'",
                (status, error_code, error_summary, now, now + self._retention,
                 self._input_size(input_path), task_id))
            if cursor.rowcount != 1:
                raise AccessDenied("任务不存在、已结束或无权操作。")

    def _record(self, task_id: str) -> TaskRecord:
        rows = self._store._select(
            "SELECT " + _OWNER_COLUMNS + " FROM tasks t "
            "JOIN users u ON u.user_id = t.owner_id WHERE t.task_id=?", (task_id,))
        if not rows:
            raise AccessDenied("任务不存在。")
        return self._to_record(rows[0])

    @staticmethod
    def _to_record(row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"], owner_id=row["owner_id"], original_name=row["original_name"],
            source_lang=row["source_lang"], target_lang=row["target_lang"], layout=row["layout"],
            strategy=row["strategy"], status=row["status"], created_at=row["created_at"],
            finished_at=row["finished_at"], expires_at=row["expires_at"],
            error_code=row["error_code"], error_summary=row["error_summary"],
            output_ext=row["output_ext"], owner_name=row["owner_name"],
            owner_open_id=row["owner_open_id"], result_size_bytes=row["result_size_bytes"],
            progress_step=row["progress_step"], progress_current=row["progress_current"],
            progress_total=row["progress_total"], result_stats=row["result_stats"])

    def _assert_downloadable(self, path: Path) -> None:
        try:
            root_real = Path(os.path.realpath(self._config.private_root))
            real = Path(os.path.realpath(path))
            if real != root_real and root_real not in real.parents:
                raise AccessDenied("产物路径越界。")
        except OSError:
            raise AccessDenied("产物路径无法安全解析。") from None
        try:
            info = path.lstat()
        except OSError:
            raise AccessDenied("产物文件不存在。") from None
        if _reparse_or_link(info):
            # 拒绝符号链接与重解析点，绝不跟随。
            raise AccessDenied("产物路径不安全。")
        if not stat.S_ISREG(info.st_mode):
            raise AccessDenied("产物不是普通文件。")

    def _remove_task_dir(self, task_dir: Path) -> None:
        # 删除前逐层检查重解析点；被占用或不安全时抛 OSError 交由上层重试。
        for candidate in (task_dir, task_dir / "work"):
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            if _reparse_or_link(info):
                raise PermissionError("任务目录包含重解析点，暂不删除。")
        shutil.rmtree(task_dir)
