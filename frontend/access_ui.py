# -*- coding: utf-8 -*-
"""飞书登录接入的非渲染逻辑（与 Streamlit 解耦，可离线单元测试）。

职责边界：
- 构建 8502 进程内共享的访问控制运行时（配置 + 状态存储 + 历史服务，
  与 8503 认证服务读写同一 SQLite 与私有存储目录）；
- 从请求 Cookie 解析当前登录身份；
- 拼接 8503 认证/下载服务的 URL（登录 / 登出 / 下载）；
- 编排完整翻译任务：begin → 保存上传 → 模型预检 → 翻译 → complete/fail
  → 统一清理工作目录（产物归档到私有历史，7 天内可重复下载）；
- 历史行展示所需的纯格式化辅助，以及账号切换时的会话状态清理。

约定：本模块不得 import streamlit，保证可被 unittest 直接驱动。
"""
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import csv
import io
import logging
import threading
import time
from typing import Any, Optional

from backend import concurrency
from backend.access_config import COOKIE_NAME, AccessConfig
from backend.feedback_store import FeedbackStore
from backend.glossary.user_store import UserGlossaryStore
from backend.history import ArchiveError, ConcurrencyLimitReached, HistoryService, TaskRecord
from backend.state_store import AccessDenied, StateStore
from backend.translator.base import WatermarkOptions

logger = logging.getLogger(__name__)

# 重导出供调用方与测试直接引用
__all__ = [
    "COOKIE_NAME", "AccessConfig", "AccessDenied", "ArchiveError",
    "ConcurrencyLimitReached",
    "TaskRecord", "Runtime", "build_runtime", "resolve_principal",
    "session_token", "login_url", "logout_url", "download_url",
    "run_translation_task", "start_translation_task", "sync_session_user",
    "should_show_download", "lang_label", "layout_label", "strategy_label",
    "format_local_time", "parse_term_upload", "build_term_template",
    "TERM_TEMPLATE_HEADER",
]

# 会话状态中与单个用户绑定的键：账号变化时全部清除
# （_uploader_file 为上传控件 key，切换账号即清空待翻译文件）。
USER_STATE_KEYS = ("_history_page", "_admin_page", "_uploader_file")
USER_STATE_OPEN_ID_KEY = "_login_open_id"

# 语言代码 → 展示名称（与前端 LANG_PAIRS 支持的语言一致）
LANG_NAMES = {"zh": "中文", "en": "英语", "ja": "日语", "de": "德语"}

# 固定脱敏文案：不落任何原始异常文本、路径或令牌
_EXCEPTION_SUMMARY = "翻译过程出现异常，请重试。"
_ARCHIVE_SUMMARY = "任务归档失败，请重试。"
_UNKNOWN_ERROR = "未知错误"


@dataclass(frozen=True)
class Runtime:
    """Streamlit 进程内共享的访问控制运行时（进程单例，由缓存层持有）。"""

    config: AccessConfig
    store: StateStore
    history: HistoryService
    glossary_store: UserGlossaryStore
    feedback_store: FeedbackStore


def build_runtime(environ=None) -> Runtime:
    """按环境变量构建运行时；配置非法时 ValueError 原样抛出（中文消息）。"""
    config = AccessConfig.from_env(environ)
    store = StateStore(config)
    history = HistoryService(store)
    # 用户术语纠错存储与 StateStore 共用同一 private_root/db（已校验、已创建）。
    glossary_store = UserGlossaryStore(config.private_root)
    # 使用问题反馈存储：同目录、同安全范式的独立 SQLite。
    feedback_store = FeedbackStore(config.private_root)
    return Runtime(config=config, store=store, history=history,
                   glossary_store=glossary_store, feedback_store=feedback_store)


# ============================================================
# 术语纠错批量上传：解析与模板（不依赖 streamlit，可离线单测）
# ============================================================

TERM_TEMPLATE_HEADER = ["源语言", "目标语言", "原文术语", "正确译法", "备注"]

# 表头列名同义词 → 规范字段（均为小写比对）
_HEADER_SYNONYMS = {
    "source_lang": {"源语言", "原文语言", "原语言", "源", "原文语种",
                    "source_lang", "source language", "source"},
    "target_lang": {"目标语言", "译文语言", "译语言", "目标", "译文语种",
                    "target_lang", "target language", "target"},
    "source_term": {"原文术语", "源术语", "原文", "术语", "原词",
                    "source_term", "term"},
    "target_term": {"正确译法", "标准译法", "正确翻译", "译法", "目标术语", "译文",
                    "target_term", "translation"},
    "note": {"备注", "说明", "理由", "原因", "note"},
}

# 语言名称/代码 → 规范代码
_LANG_ALIAS = {
    "zh": "zh", "中": "zh", "中文": "zh", "汉语": "zh", "chinese": "zh",
    "en": "en", "英": "en", "英语": "en", "英文": "en", "english": "en",
    "de": "de", "德": "de", "德语": "de", "德文": "de", "german": "de", "deutsch": "de",
    "ja": "ja", "日": "ja", "日语": "ja", "日文": "ja", "japanese": "ja",
}


def _norm_lang(value) -> str:
    """将语言名称/代码归一为 zh/en/de/ja；无法识别时原样返回（去首尾空白）。"""
    if value is None:
        return ""
    text = str(value).strip()
    return _LANG_ALIAS.get(text.lower(), text)


def _map_header(header) -> dict:
    """根据表头行建立 字段→列索引 映射。"""
    col_map = {}
    for i, cell in enumerate(header):
        norm = str(cell).strip().lower() if cell is not None else ""
        if not norm:
            continue
        for field, synonyms in _HEADER_SYNONYMS.items():
            if field in col_map:
                continue
            if norm in {s.lower() for s in synonyms}:
                col_map[field] = i
                break
    return col_map


def _read_xlsx_table(content: bytes):
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        ws = None
        for name in wb.sheetnames:
            if "词" in name or "term" in name.lower():
                ws = wb[name]
                break
        if ws is None and wb.sheetnames:
            ws = wb[wb.sheetnames[0]]
        if ws is None:
            return []
        return [list(row) for row in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def _read_csv_table(content: bytes):
    text = None
    for encoding in ("utf-8-sig", "gbk"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("csv-decode-failed")
    return [row for row in csv.reader(io.StringIO(text))]


def parse_term_upload(content: bytes, filename: str):
    """解析上传的术语纠错表格（.xlsx / .csv）。

    Returns:
        (rows, errors)：rows 为规范 dict 列表（source_lang/target_lang/source_term/
        target_term/note）；errors 为 [{"reason": str}]。术语合法性交由
        UserGlossaryStore.submit_bulk 校验。
    """
    name = (filename or "").lower()
    try:
        if name.endswith(".csv") or name.endswith(".txt"):
            table = _read_csv_table(content)
        else:
            table = _read_xlsx_table(content)
    except Exception:
        return [], [{"reason": "文件解析失败，请下载模板并另存为 .xlsx 或 .csv 后上传。"}]
    if not table:
        return [], [{"reason": "文件为空。"}]

    col_map = _map_header(table[0])
    if "source_term" not in col_map or "target_term" not in col_map:
        return [], [{"reason": "缺少必需列：原文术语 / 正确译法，请下载模板填写。"}]

    def cell(raw, field):
        idx = col_map.get(field, -1)
        if 0 <= idx < len(raw) and raw[idx] is not None:
            return str(raw[idx]).strip()
        return ""

    rows = []
    for raw in table[1:]:
        source_lang = _norm_lang(cell(raw, "source_lang"))
        target_lang = _norm_lang(cell(raw, "target_lang"))
        source_term = cell(raw, "source_term")
        target_term = cell(raw, "target_term")
        note = cell(raw, "note")
        if not any([source_lang, target_lang, source_term, target_term, note]):
            continue  # 跳过空行
        rows.append({"source_lang": source_lang, "target_lang": target_lang,
                     "source_term": source_term, "target_term": target_term,
                     "note": note})
    return rows, []


def build_term_template() -> bytes:
    """生成术语纠错导入模板（.xlsx 字节），含表头与一行示例。"""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "术语纠错"
    ws.append(TERM_TEMPLATE_HEADER)
    ws.append(["英语", "中文", "turn signal", "转向灯", "原译“转向信号灯”，统一为“转向灯”"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def resolve_principal(store: StateStore, cookies: Optional[Mapping]) -> Optional[Any]:
    """从请求 Cookie 中解析当前登录身份；未登录或会话无效返回 None。"""
    token = session_token(cookies)
    if not token:
        return None
    return store.resolve_session(token)


def session_token(cookies: Optional[Mapping]) -> Optional[str]:
    """从 Cookie 中取出会话令牌（是否有效由服务端校验）。"""
    if cookies is None:
        return None
    token = cookies.get(COOKIE_NAME)
    if not isinstance(token, str) or not token:
        return None
    return token


def login_url(config: AccessConfig, retry: bool = False) -> str:
    """8503 登录入口（dev_mode 下直接签发本地会话并回跳）。

    retry=True 时附带 ?retry=1：登录服务据此记录一次性重试标记，
    回跳后前端不再自动重试，转入手动重试页，防止自动跳转环路。
    """
    base = config.access_origin.rstrip("/") + "/auth/login"
    return base + "?retry=1" if retry else base


def logout_url(config: AccessConfig) -> str:
    """8503 登出入口（吊销当前会话并清除 Cookie）。"""
    return config.access_origin.rstrip("/") + "/auth/logout"


def download_url(config: AccessConfig, task_id: str) -> str:
    """8503 鉴权下载入口（属主或管理员可访问，7 天保留期内有效）。"""
    return config.access_origin.rstrip("/") + "/downloads/" + task_id


def _watermark_from_params(params: dict) -> WatermarkOptions:
    """由任务 params 构建水印选项；缺键时用默认（auto_detect=True、无关键词）。"""
    return WatermarkOptions(
        auto_detect=bool(params.get("skip_watermark", True)),
        keywords=tuple(params.get("watermark_keywords", ()) or ()),
    )


def run_translation_task(history: HistoryService, token,
                         save_upload: Callable[[Path], None],
                         params: dict, pipeline,
                         on_event: Optional[Callable] = None) -> dict:
    """完整翻译任务编排。

    流程：begin（校验会话）→ 保存上传 → 模型预检 → translate_file →
    complete / fail → finally cleanup_work。

    Args:
        history: 历史服务（8502 进程内直连同一 SQLite）。
        token: 当前会话令牌。
        save_upload: 把上传内容写入任务输入路径的可调用对象。
        params: 任务参数，键为 original_name / source_lang / target_lang /
            layout（mono|bilingual）/ strategy（direct）。
        pipeline: 仅使用 quick_check_model(timeout) 与 translate_file(...)。
        on_event: 可选事件回调，签名 on_event(event: str, data: dict)；
            事件类型为 status（纯文本状态）与 progress（翻译进度）。

    Returns:
        统一结果 dict：{task_id, status(success|failed), reason
        (ok|precheck|translate|exception|archive), message, result, record}。
        预检失败 / 翻译失败 / 归档失败均收敛为返回值，不抛业务异常；
        仅会话失效类 AccessDenied 向上抛出，由调用方提示重新登录。
    """
    def emit(event: str, data: dict) -> None:
        if on_event is not None:
            on_event(event, data)

    # begin 内部校验会话：失效时抛 AccessDenied，由调用方提示重新登录。
    task = history.begin(
        token,
        params["original_name"],
        params["source_lang"],
        params["target_lang"],
        params["layout"],
        params["strategy"],
    )

    outcome = {
        "task_id": task.task_id,
        "status": "failed",
        "reason": "exception",
        "message": _EXCEPTION_SUMMARY,
        "result": None,
        "record": None,
    }
    try:
        try:
            # 保存上传文件（分块拷贝到任务独立工作目录）
            save_upload(task.input_path)

            # 翻译前快速预检模型连通性（15s 超时）：失败即终止并落失败态，
            # 修复旧实现预检提前返回不清理、不落库的缺陷。
            emit("status", {"message": "正在检查模型连接..."})
            model_ok, model_msg = pipeline.quick_check_model(timeout=15)
            if not model_ok:
                outcome.update(reason="precheck", message=model_msg)
                outcome["record"] = _finalize_failed(history, task)
                return outcome

            emit("status", {"message": "正在解析文档..."})
            result = pipeline.translate_file(
                file_path=str(task.input_path),
                source_lang=params["source_lang"],
                target_lang=params["target_lang"],
                output_path=str(task.staging_path),
                progress_callback=(
                    (lambda step, current, total: emit(
                        "progress", {"step": step, "current": current, "total": total}))
                    if on_event is not None else None),
                output_mode=params["layout"],
                watermark=_watermark_from_params(params),
            )
        except AccessDenied:
            # 会话中途失效：向上抛出，由调用方提示重新登录。
            raise
        except Exception:
            # 未预期异常统一收敛为固定脱敏文案。
            outcome.update(reason="exception", message=_EXCEPTION_SUMMARY)
            outcome["record"] = _finalize_failed(history, task)
            return outcome

        outcome["result"] = result
        if isinstance(result, dict) and result.get("success"):
            try:
                outcome["record"] = history.complete(task, result=result)
            except ArchiveError:
                # 归档失败：任务已在服务端标记 failed，不再重复收尾。
                outcome.update(reason="archive", message=_ARCHIVE_SUMMARY)
                return outcome
            outcome.update(status="success", reason="ok", message="")
            return outcome

        error = result.get("error", _UNKNOWN_ERROR) if isinstance(result, dict) else _UNKNOWN_ERROR
        outcome.update(reason="translate", message=error)
        code = result.get("error_code") if isinstance(result, dict) else None
        outcome["record"] = _fail_by_code(history, task, code)
        return outcome
    finally:
        # 成功与失败路径统一清理任务工作目录（可重复调用）。
        history.cleanup_work(task)


def _fail_by_code(history: HistoryService, task, code) -> Optional[TaskRecord]:
    """按 pipeline 返回的专用 error_code 落对应失败终态，未知码回落通用失败。

    同步与后台两条路径共用，保证用户看到的是具体可操作原因（旧版 .doc、
    扫描件无法识别等）而非笼统“翻译失败，请重试”。
    """
    try:
        if code == "scan_unreadable":
            return history.fail_scan_unreadable(task)
        if code == "empty_document":
            return history.fail_empty_document(task)
        if code == "cancelled":
            return history.fail_cancelled(task)
        if code == "legacy_doc":
            return history.fail_legacy_doc(task)
        if code == "unreadable_docx":
            return history.fail_unreadable_docx(task)
        return history.fail(task)
    except Exception:
        return None


def _finalize_failed(history: HistoryService, task) -> Optional[TaskRecord]:
    """尽力把任务标记为失败；任务已被并发终结时忽略，不掩盖编排结果。"""
    try:
        return history.fail(task)
    except Exception:
        return None


class TranslationCancelled(Exception):
    """用户在翻译进行中请求终止。

    携带 error_code='cancelled' 类属性：既供 pipeline.translate_file 的现有
    异常收敛通道（getattr(e, 'error_code')）映射为专用结果字典，也供后台
    线程直接识别并落 fail_cancelled 终态。
    """

    error_code = "cancelled"


class _ProgressThrottle:
    """翻译进度写库节流器：抑制 translate_file 高频回调对 SQLite 的写压。

    落库条件（满足其一）：距上次写入 ≥ min_interval 秒；进度比例变化
    ≥ min_delta；或到达末次（current ≥ total）。末次必写，保证完成态进度准确。
    实例由单个后台翻译线程独占，无需加锁。
    """

    def __init__(self, history: HistoryService, task, min_interval: float = 0.5,
                 min_delta: float = 0.01):
        self._history = history
        self._task = task
        self._min_interval = min_interval
        self._min_delta = min_delta
        self._last_time = 0.0
        self._last_pct = -1.0

    def emit(self, step, current, total) -> None:
        # 协作式取消检查点：每次回调（未节流前）都读库判断是否被请求终止，
        # 命中即抛 TranslationCancelled；该异常经 base._collect_and_translate
        # 丢弃未开始批次并上抛，最终由后台线程收敛为 cancelled 终态。
        if self._history.is_cancel_requested(self._task):
            raise TranslationCancelled()
        now = time.monotonic()
        pct = (current / total) if total and total > 0 else 0.0
        final = bool(total) and current >= total
        if (now - self._last_time >= self._min_interval
                or abs(pct - self._last_pct) >= self._min_delta
                or final):
            self._history.update_progress(self._task, step, current, total)
            self._last_time = now
            self._last_pct = pct


def _safe_fail(history: HistoryService, task) -> None:
    """尽力落失败态并清理工作目录；任何异常吞掉，避免掩盖主因。"""
    try:
        history.fail(task)
    except Exception:
        pass
    try:
        history.cleanup_work(task)
    except Exception:
        pass


def start_translation_task(history: HistoryService, token,
                           save_upload: Callable[[Path], None],
                           params: dict, pipeline) -> str:
    """创建任务并转入后台线程翻译，立即返回 task_id（不阻塞页面）。

    与同步版 run_translation_task 的差异：begin 与保存上传在主线程同步完成
    （会话失效即时反馈、上传文件在浏览器连接有效时落盘），预检/翻译/收尾
    移入后台守护线程，进度节流写库，供前端轮询与刷新后恢复。

    Returns:
        task_id 字符串。

    Raises:
        AccessDenied: 会话失效（begin 阶段同步抛出）。
    """
    task = history.begin(
        token,
        params["original_name"],
        params["source_lang"],
        params["target_lang"],
        params["layout"],
        params["strategy"],
    )
    try:
        # 同步保存上传：刷新后 Streamlit UploadedFile 会失效，必须先落盘。
        save_upload(task.input_path)
    except Exception:
        _safe_fail(history, task)
        raise
    threading.Thread(
        target=_run_translation_background,
        args=(history, task, params, pipeline),
        name="translate-" + task.task_id[:8],
        daemon=True,
    ).start()
    return task.task_id


def _run_translation_background(history: HistoryService, task, params: dict,
                                pipeline) -> None:
    """后台守护线程主体：预检 → 翻译（进度节流写库）→ complete/fail → 清理。

    线程内任何异常都不得外泄（会被解释器静默丢弃），统一收敛为任务失败终态，
    保证前端轮询总能观察到 running → success/failed 的状态迁移。
    """
    acquired = False  # 是否已持有大文件槽位；仅在成功 acquire 后置真，finally 据此释放
    try:
        model_ok, model_msg = pipeline.quick_check_model(timeout=15)
        if not model_ok:
            logger.error(f"模型预检失败：{model_msg}")
            history.fail(task)
            return
        throttle = _ProgressThrottle(history, task)
        # 大文件闸门：内存保护，同一时刻仅允许有限个大文件在翻译。
        try:
            size = task.input_path.stat().st_size
        except OSError:
            # stat 失败视为非大文件：跳过闸门，后续 translate_file 自会失败落终态，
            # 避免为不可读文件占用稀缺槽位（fail-open）。
            size = 0
        if size > concurrency.bigfile_threshold_bytes():
            # 单次写库、不经节流器；取消检查在下方轮询循环内。
            history.update_progress(task, "等待翻译槽位", 0, 0)
            # 轮询超时 0.5s：平衡取消响应延迟与空转开销（多文件并发设计 §4.3）。
            while not concurrency.try_acquire_bigfile(timeout=0.5):
                if history.is_cancel_requested(task):
                    history.fail_cancelled(task)
                    return
            acquired = True
        result = pipeline.translate_file(
            file_path=str(task.input_path),
            source_lang=params["source_lang"],
            target_lang=params["target_lang"],
            output_path=str(task.staging_path),
            progress_callback=throttle.emit,
            output_mode=params["layout"],
            watermark=_watermark_from_params(params),
        )
        if isinstance(result, dict) and result.get("success"):
            history.complete(task, result=result)
        else:
            # 根据专用 error_code 给用户具体原因，而非笼统“翻译失败请重试”。
            code = result.get("error_code") if isinstance(result, dict) else None
            # 真实失败原因仅写日志（含运维可见），绝不落库外泄给其他用户。
            logger.error(
                f"翻译未成功 task={task.task_id[:8]} "
                f"code={code} err={result.get('error') if isinstance(result, dict) else result!r}"
            )
            _fail_by_code(history, task, code)
    except TranslationCancelled:
        # 终止信号未被 pipeline 收敛为 error_code 字典时的防御路径（如直接上抛）：
        # 同样落 cancelled 终态，不归档、无下载。
        try:
            history.fail_cancelled(task)
        except Exception:
            pass
    except Exception as e:
        # 含 AccessDenied（会话中途失效）与一切未预期异常：落失败终态。
        import traceback
        logger.error(f"翻译任务异常：{e}\n{traceback.format_exc()}")
        try:
            history.fail(task)
        except Exception:
            pass
    finally:
        if acquired:
            try:
                concurrency.release_bigfile()
            except Exception:
                pass
        try:
            history.cleanup_work(task)
        except Exception:
            pass


def sync_session_user(state: MutableMapping, open_id: str) -> bool:
    """账号变化时清除本会话缓存的用户态键；返回是否发生了账号切换。

    清理范围：历史/管理面板页码、上传控件内容，以及侧边栏缓存中的
    API 凭据（api_key）；非凭据的侧边栏设置（模型选择、地址等）保留。
    """
    if state.get(USER_STATE_OPEN_ID_KEY) == open_id:
        return False
    for key in USER_STATE_KEYS:
        state.pop(key, None)
    sidebar = state.get("_sidebar_settings")
    if isinstance(sidebar, dict):
        # 侧边栏缓存的 API 凭据随账号一并清除，避免泄露给下一个账号。
        sidebar.pop("api_key", None)
    state[USER_STATE_OPEN_ID_KEY] = open_id
    return True


# ---------------------------------------------------------------- 展示辅助

def should_show_download(record: TaskRecord) -> bool:
    """仅成功任务生成下载链接（历史列表查询本身已过滤过期记录）。"""
    return record.status == "success"


def lang_label(code: Optional[str]) -> str:
    """语言代码 → 中文名称；未知代码原样显示，空值显示 —。"""
    if not code:
        return "—"
    return LANG_NAMES.get(code, code)


def layout_label(layout: Optional[str]) -> str:
    """排版模式 → 中文名称。"""
    if layout == "mono":
        return "纯译文"
    if layout == "bilingual":
        return "双语"
    if layout == "bilingual_lr":
        return "双语·左右分栏"
    return layout or "—"


def strategy_label(record: TaskRecord) -> str:
    """PDF 翻译策略仅对 PDF 原文件展示，其余格式显示 —。"""
    name = getattr(record, "original_name", "") or ""
    if not name.lower().endswith(".pdf"):
        return "—"
    return "直接翻译"


def format_local_time(timestamp: Optional[float]) -> str:
    """Unix 时间戳 → 本地时间字符串（%m-%d %H:%M）；空值显示 —。"""
    if not timestamp:
        return "—"
    return datetime.fromtimestamp(timestamp).strftime("%m-%d %H:%M")
