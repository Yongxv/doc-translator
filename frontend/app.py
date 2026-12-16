"""
文档翻译工具 — Web 界面 (Streamlit)

功能:
  - 飞书登录门禁（会话由 8503 认证服务签发，两服务共享同一状态库）
  - 上传 Word/PPT/Excel/PDF 文档
  - 选择翻译语言方向
  - 使用本地 120B 模型 + 行业词汇库进行翻译
  - 保留原始格式输出
  - 产物自动存入私有历史（7 天内可重复下载）
"""
import html
import json
import sys
import shutil
import time as _time
from pathlib import Path
from datetime import datetime
from typing import Optional

# 确保项目根目录在 sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

import streamlit as st

from backend.config import load_config, AppConfig
from backend.pipeline import TranslationPipeline
from backend.state_store import AccessDenied
from frontend import access_ui

# ============================================================
# 工具函数与常量
# ============================================================

def format_file_size(size_bytes: int) -> str:
    """按大小自适应显示 KB/MB/GB（1GB 上限扩容后避免出现 1048576.0 KB）。"""
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / 1024 ** 3:.2f} GB"
    if size_bytes >= 1024 ** 2:
        return f"{size_bytes / 1024 ** 2:.1f} MB"
    return f"{size_bytes / 1024:.1f} KB"


def _save_upload_to(uploaded_file, target: Path) -> None:
    """将上传文件分块拷贝到任务工作目录。

    Streamlit 的 UploadedFile 本身已在内存缓存全部内容，若用 read()
    一次性写入会产生第二份全量拷贝（1GB 文件峰值内存 ≈2×）；
    shutil.copyfileobj 按 64KB 块拷贝可消除该拷贝（审查报告 H1）。
    """
    with open(target, "wb") as stream:
        shutil.copyfileobj(uploaded_file, stream)

# ============================================================
# 页面配置
# ============================================================

st.set_page_config(
    page_title="文档翻译工具",
    page_icon="🌍",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 样式
st.markdown("""
<style>
    .stat-card {
        background: #f8f9fa;
        border-radius: 8px;
        padding: 16px;
        text-align: center;
        border: 1px solid #e9ecef;
    }
    .stat-value {
        font-size: 1.8em;
        font-weight: bold;
        color: #2c3e50;
    }
    .stat-label {
        font-size: 0.85em;
        color: #6c757d;
        margin-top: 4px;
    }
    .lang-arrow {
        font-size: 1.5em;
        color: #3498db;
        font-weight: bold;
    }
    .login-btn {
        display: inline-block;
        padding: 10px 32px;
        background: #3498db;
        color: #fff !important;
        border-radius: 6px;
        text-decoration: none;
        font-weight: bold;
    }
    .download-link {
        display: inline-block;
        padding: 10px 24px;
        background: #27ae60;
        color: #fff !important;
        border-radius: 6px;
        text-decoration: none;
        font-weight: bold;
    }
    .admin-badge {
        display: inline-block;
        margin-left: 6px;
        padding: 1px 8px;
        background: #e8f0fe;
        color: #1a73e8;
        border-radius: 10px;
        font-size: 0.75em;
    }
    .logout-link {
        color: #6c757d;
        font-size: 0.85em;
        text-decoration: none;
    }
</style>
""", unsafe_allow_html=True)

# ============================================================
# 语言选项
# ============================================================

LANG_PAIRS = {
    "英语 → 中文": ("en", "zh"),
    "日语 → 中文": ("ja", "zh"),
    "德语 → 中文": ("de", "zh"),
    "中文 → 英语": ("zh", "en"),
    "中文 → 日语": ("zh", "ja"),
    "中文 → 德语": ("zh", "de"),
    "英语 → 日语": ("en", "ja"),
    "日语 → 英语": ("ja", "en"),
    "英语 → 德语": ("en", "de"),
    "德语 → 英语": ("de", "en"),
}

# ============================================================
# 访问控制运行时（进程单例）
# ============================================================

@st.cache_resource
def _get_runtime():
    """访问控制运行时：与 8503 认证服务共享同一 SQLite 与私有存储目录。

    进程单例，天然只执行一次：在此按 config 初始化并发信号量容量。
    配置非法时 ValueError 原样抛出（中文消息），由 main() 渲染错误页。
    """
    from backend import concurrency
    concurrency.init_from_config(load_config())
    return access_ui.build_runtime()

# ============================================================
# 侧边栏
# ============================================================

def render_sidebar(pipeline: TranslationPipeline, config: AppConfig):
    """渲染侧边栏"""
    with st.sidebar:
        st.title("⚙️ 翻译配置")

        # 模型模式
        model_mode = st.radio(
            "模型模式",
            options=["local", "api"],
            format_func=lambda x: "🏠 本地模型" if x == "local" else "☁️ 外部 API",
            horizontal=True,
        )

        if model_mode == "api":
            st.subheader("API 配置")
            api_model_choice = st.radio(
                "选择 API 模型",
                options=["openai", "qwen_mt_lite"],
                format_func=lambda x: "🔧 OpenAI 兼容" if x == "openai" else "🌐 Qwen-MT-Lite",
                horizontal=True,
            )

            if api_model_choice == "qwen_mt_lite":
                st.warning("⚠️ 在线翻译 API：文档内容将发送到阿里云 DashScope，请确认符合公司数据安全要求。")
                api_key = st.text_input(
                    "API Key",
                    type="password",
                    placeholder="sk-...",
                    value=config.qwen_mt_lite.api_key,
                )
                api_base = st.text_input(
                    "API Base URL",
                    value=config.qwen_mt_lite.base_url,
                )
                model_name = st.text_input(
                    "模型名称",
                    value=config.qwen_mt_lite.model_name,
                )
            else:
                api_key = st.text_input("API Key", type="password", placeholder="sk-...")
                api_base = st.text_input("API Base URL", value="https://api.openai.com/v1")
                model_name = st.text_input("模型名称", value="gpt-4o")

            local_model_choice = "qwen3827b"
        else:
            api_model_choice = "openai"
            _local_options = ["glm", "qwen38", "qwen3827b"]
            _default_choice = (config.local_model_choice
                               if config.local_model_choice in _local_options else "qwen3827b")
            local_model_choice = st.radio(
                "选择本地模型",
                options=_local_options,
                index=_local_options.index(_default_choice),
                format_func=lambda x: (
                    "⚡ GLM-5.3-Flash（易泄漏推理，不推荐）" if x == "glm"
                    else "🧠 Qwen3.8-Flash-Next（速度快）" if x == "qwen38"
                    else "🚀 Qwen3.8-27B（推荐）"
                ),
            )
            if local_model_choice == "glm":
                st.caption("⚠️ GLM-5.3-Flash — 推理模型，可能把思考过程混入译文，不推荐")
            elif local_model_choice == "qwen38":
                st.caption("🧠 Qwen3.8-Flash-Next — 速度快，输出干净")
            else:
                st.caption("🚀 Qwen3.8-27B — 参数更大、质量更高，输出干净")
            api_key = ""
            api_base = ""
            model_name = ""

        st.divider()

        # 词汇库状态
        st.subheader("📖 词汇库")
        ok, msg = pipeline.test_glossary()
        if ok:
            st.success(msg)
            # 展示术语预览（主词汇库 + 德语手册各取若干条）
            with st.expander("查看词汇库预览"):
                main_entries = [e for e in pipeline.glossary.entries if e.source != 'german_handbook'][:5]
                de_entries = [e for e in pipeline.glossary.entries if e.source == 'german_handbook'][:5]

                if main_entries:
                    st.caption("— 主词汇库 —")
                    for e in main_entries:
                        parts = []
                        if e.zh:
                            parts.append(f"中: {e.zh}")
                        if e.en:
                            parts.append(f"英: {e.en}")
                        if e.ja_kata or e.ja_hira:
                            parts.append(f"日: {e.ja_kata or e.ja_hira}")
                        st.caption(" | ".join(parts))

                if de_entries:
                    st.caption("— 德语手册 —")
                    for e in de_entries:
                        parts = []
                        if e.zh:
                            parts.append(f"中: {e.zh}")
                        if e.en:
                            parts.append(f"英: {e.en}")
                        if e.de:
                            parts.append(f"德: {e.de}")
                        st.caption(" | ".join(parts))

                if pipeline.glossary.entry_count > 10:
                    st.caption(f"... 共 {pipeline.glossary.entry_count} 条")
        else:
            st.warning(msg)

        st.divider()

        # 测试连接
        if st.button("🔌 测试模型连接", use_container_width=True):
            with st.spinner("正在测试连接..."):
                ok, msg = pipeline.test_llm_connection()
                if ok:
                    st.success(msg)
                else:
                    st.error(msg)

        st.divider()

        # 高级设置
        with st.expander("高级设置"):
            batch_size = st.slider("每批翻译段数", min_value=5, max_value=50, value=config.translation.batch_size)
            max_workers = st.slider("并发批次数", min_value=1, max_value=10, value=config.translation.max_workers,
                                   help="同时提交多少个批次到 LLM，越大越快但占用模型资源越多")
            skip_numeric = st.checkbox("跳过纯数字段落", value=config.translation.skip_numeric)

        return {
            "model_mode": model_mode,
            "local_model_choice": local_model_choice,
            "api_model_choice": api_model_choice,
            "api_key": api_key,
            "api_base": api_base,
            "model_name": model_name,
            "batch_size": batch_size,
            "max_workers": max_workers,
            "skip_numeric": skip_numeric,
        }


# ============================================================
# 登录门禁与页头
# ============================================================

def render_login_page(config):
    """登录门禁页：未登录时唯一可见内容，绝不渲染翻译功能。

    无落地页：新访问（无 ?login= 标志）与授权回跳（无 retry=1）都立即
    自动跳转飞书授权页（Streamlit 无服务端 302 能力，用 meta refresh
    客户端等价实现）；回跳后会话仍未建立时静默自动重试一次，只有
    重试回来的 ?login=...&retry=1 才展示提示与手动按钮，防止无限
    自动重定向循环。
    """
    flag = st.query_params.get("login")
    retried = st.query_params.get("retry") == "1"

    if flag is not None and retried:
        if flag == "denied":
            st.warning("授权被拒，未完成登录；如需使用请重新登录。")
        elif flag == "failed":
            st.warning("登录失败，请重试。")
        elif flag == "ok":
            st.warning("授权成功但会话未能建立，请检查浏览器是否禁用 Cookie 后重试。")
        login = access_ui.login_url(config)
        st.markdown(f'<a href="{login}" class="login-btn">飞书登录</a>', unsafe_allow_html=True)
        return

    # 直接跳转飞书授权页，仅保留一行跳转提示与兜底入口
    # （防 meta refresh 被拦截时用户停留空白页）。
    login = access_ui.login_url(config, retry=flag is not None)
    st.markdown(f'<meta http-equiv="refresh" content="0; url={login}">', unsafe_allow_html=True)
    st.markdown(f"正在跳转飞书授权页…若未自动跳转，请[点此]({login})手动前往。")


def render_header(principal, config, store):
    """渲染页面头部（登录用户姓名、管理员徽章与登出入口）"""
    col1, col2 = st.columns([3, 1])
    with col1:
        st.title("🌍 文档翻译工具")
        st.caption("Word · PPT · Excel · PDF | 保留原格式 | 本地模型 + 本公司行业词汇库")
    with col2:
        badge = '<span class="admin-badge">管理员</span>' if store.is_admin(principal) else ""
        logout = access_ui.logout_url(config)
        st.markdown(f"""
        <div style="text-align:right; padding-top:20px;">
        <span style="color:#2c3e50; font-size:0.9em;">👤 {html.escape(principal.display_name)}</span>{badge}
        <div style="margin-top:4px;">
        <span style="color:#666; font-size:0.85em;">车灯行业版</span>
        <span style="margin-left:8px;"><a href="{logout}" class="logout-link">退出登录</a></span>
        </div>
        </div>
        """, unsafe_allow_html=True)


# ============================================================
# 操作手册
# ============================================================

def render_user_manual():
    """操作手册：简介使用流程与主要功能（纯静态展示，无任何副作用）。"""
    with st.expander("📖 操作手册（如何使用）"):
        st.markdown(
            """
**① 上传文档**：支持 Word（.docx）/ PPT（.pptx）/ Excel（.xlsx）/ PDF，
单个文件不超过 1GB；翻译后保留原有排版、字体、图片与表格。

**② 选择翻译方向**：英语 → 中文、日语 → 中文、德语 → 中文、中文 → 英语、
中文 → 日语、中文 → 德语、英语 → 日语、日语 → 英语、英语 → 德语、德语 → 英语。

**③ 选择输出模式**：
- 📄 纯译文（默认）：全文替换为译文；
- 🔁 双语对照（Word/PPT/Excel）：原文在上、译文在下；
- ⬛ 双语对照（PDF）：原文在左、译文在右。

**④ 开始翻译**：任务后台运行、进度实时显示；完成后在
「我的翻译历史」点击下载，记录保留最近 7 天。

**相关功能**：
- 📂 我的翻译历史（最近7天）：查看进行中任务与已完成记录，一键下载译文；
- 📝 术语纠错：术语翻译不准可提交正确译法，管理员审核通过后全员生效；
- 📚 行业词汇库：内置车灯行业术语库自动应用，专业词汇翻译准确一致；
- 🔒 本地翻译：全程使用本地大模型，数据不出内网；
- ⚙️ 高级设置（左侧栏）：调整每批翻译段数与并发批次数，管理员另有
  管理员面板与词汇审核可用。
            """
        )


# ============================================================
# 我的翻译历史
# ============================================================

def render_history_row(record, config):
    """渲染单条历史记录行（成功任务附 8503 鉴权下载链接）"""
    name = html.escape(record.original_name)
    direction = f"{access_ui.lang_label(record.source_lang)} → {access_ui.lang_label(record.target_lang)}"
    layout = access_ui.layout_label(record.layout)
    strategy = access_ui.strategy_label(record)
    size = format_file_size(record.result_size_bytes)
    finish = access_ui.format_local_time(record.finished_at)
    output_ext = record.output_ext or "—"

    if record.status == "success":
        status_html = '<span style="color:#1e8e3e;">成功</span>'
        link = access_ui.download_url(config, record.task_id)
        tail = f' · <a href="{link}">下载</a>'
    else:
        # 失败行展示脱敏摘要，无下载链接
        status_html = '<span style="color:#d93025;">失败</span>'
        summary = html.escape(record.error_summary or "")
        tail = f"（{summary}）" if summary else ""

    st.markdown(
        f"- **{name}** · {finish} · {direction} · {output_ext} · {layout} · "
        f"{strategy} · {status_html}{tail} · {size}",
        unsafe_allow_html=True,
    )


def render_history_panel(runtime, token):
    """「我的翻译历史」面板：仅查询状态库，不触发任何模型调用。"""
    with st.expander("📂 我的翻译历史（最近7天）"):
        # 运行中任务
        try:
            running = runtime.history.list_running(token)
        except AccessDenied:
            st.warning("会话已失效，请重新登录。")
            return
        for record in running:
            total = record.progress_total or 0
            current = record.progress_current or 0
            if total > 0:
                pct = min(current / total, 1.0) * 100
                progress_html = f"（{current}/{total} · {pct:.0f}%）"
            else:
                progress_html = "（准备中）"
            st.markdown(
                f"- 🕐 **{html.escape(record.original_name)}** · "
                f"开始于 {access_ui.format_local_time(record.created_at)} · "
                f'<span style="color:#e67e22;">进行中</span>{progress_html}',
                unsafe_allow_html=True,
            )

        # 历史列表（本人、终态、未过期，按完成时间倒序）
        page = st.session_state.get("_history_page", 0)
        try:
            records = runtime.history.list_history(token, page=page, page_size=20)
        except AccessDenied:
            st.warning("会话已失效，请重新登录。")
            return

        if not records and not running:
            st.caption("最近7天暂无翻译记录")
            return

        if not records:
            st.caption("没有更多记录")
        else:
            for record in records:
                render_history_row(record, runtime.config)
            # 分页（页码存于 session_state，账号切换时清除）
            col1, _, col3 = st.columns([1, 3, 1])
            with col1:
                if st.button("⬅️ 上一页", disabled=(page == 0), key="history_prev_page"):
                    st.session_state["_history_page"] = max(page - 1, 0)
                    st.rerun()
            with col3:
                if st.button("下一页 ➡️", disabled=(len(records) < 20), key="history_next_page"):
                    st.session_state["_history_page"] = page + 1
                    st.rerun()


# ============================================================
# 术语纠错（业务人员自助提交 + 管理员审核）
# ============================================================

_LANG_OPTIONS = ["zh", "en", "de", "ja"]
_TERM_STATUS_LABEL = {
    "pending": ("⏳ 待审核", "#e67e22"),
    "approved": ("✅ 已生效", "#1e8e3e"),
    "rejected": ("❌ 已驳回", "#d93025"),
}


def _term_lang_label(code: str) -> str:
    return access_ui.LANG_NAMES.get(code, code)


def _render_term_record(record) -> str:
    """把一条术语记录格式化为展示文本（含状态标记）。"""
    label, color = _TERM_STATUS_LABEL.get(record.status, (record.status, "#6c757d"))
    direction = f"{_term_lang_label(record.source_lang)} → {_term_lang_label(record.target_lang)}"
    note = f" · 备注：{html.escape(record.note)}" if record.note else ""
    reason = (f" · 驳回理由：{html.escape(record.reject_reason)}"
              if record.status == "rejected" and record.reject_reason else "")
    return (f'- <span style="color:{color};">{label}</span> '
            f'**{html.escape(record.source_term)}** = '
            f'{html.escape(record.target_term)} · {direction}{note}{reason}')


def render_term_correction(runtime, principal):
    """所有登录用户可见：提交翻译不准的词汇，经管理员审核后并入词汇库。"""
    store = runtime.glossary_store
    with st.expander("📝 术语纠错（帮助改进翻译词汇库）"):
        st.caption("发现某个词翻译不准？在这里提交正确译法，管理员审核通过后，"
                   "所有人后续翻译都会自动采用。")

        tab_form, tab_bulk, tab_mine = st.tabs(["逐条提交", "批量上传", "我的提交"])

        with tab_form:
            c1, c2 = st.columns(2)
            with c1:
                src_lang = st.selectbox(
                    "源语言", _LANG_OPTIONS, index=1,
                    format_func=_term_lang_label, key="term_src_lang")
            with c2:
                tgt_lang = st.selectbox(
                    "目标语言", _LANG_OPTIONS, index=0,
                    format_func=_term_lang_label, key="term_tgt_lang")
            src_term = st.text_input("原文术语", key="term_src", max_chars=200,
                                     placeholder="如：turn signal")
            tgt_term = st.text_input("正确译法", key="term_tgt", max_chars=200,
                                     placeholder="如：转向灯")
            note = st.text_input("备注（可选）", key="term_note", max_chars=500,
                                 placeholder="原译法有什么问题")
            if st.button("提交纠错", type="primary", key="term_submit"):
                try:
                    store.submit(
                        source_lang=src_lang, target_lang=tgt_lang,
                        source_term=src_term, target_term=tgt_term, note=note,
                        submitted_open_id=principal.open_id,
                        submitted_name=principal.display_name)
                    st.success("已提交，待管理员审核后生效。")
                except Exception as exc:  # InvalidTerm 等
                    st.error(f"提交失败：{exc}")

        with tab_bulk:
            st.markdown(
                "**批量导入格式**：新建一个 .xlsx 或 .csv 文件，第一行为表头，"
                "从第二行起每行一条术语，列如下：")
            st.code("源语言,目标语言,原文术语,正确译法,备注", language=None)
            st.caption(
                '示例行：英语,中文,turn signal,转向灯,原译“转向信号灯”统一为“转向灯”。'
                '语言可填中文名（中文/英语/德语/日语）或代码（zh/en/de/ja）。')
            uploaded = st.file_uploader(
                "上传填写好的表格（.xlsx / .csv）",
                type=["xlsx", "csv"], key="term_bulk_uploader")
            if uploaded is not None and st.button("解析并提交", key="term_bulk_submit"):
                rows, errors = access_ui.parse_term_upload(
                    uploaded.getvalue(), uploaded.name)
                for err in errors:
                    st.error(err.get("reason", "解析失败"))
                if rows:
                    result = store.submit_bulk(
                        rows, submitted_open_id=principal.open_id,
                        submitted_name=principal.display_name)
                    st.success(f"已提交 {result['added']} 条"
                               f"（跳过重复 {result['skipped']} 条），待管理员审核。")
                    for err in result["errors"]:
                        st.warning(f"第 {err['row'] + 1} 行未提交：{err['reason']}")

        with tab_mine:
            mine = store.list_by_submitter(principal.open_id, limit=100)
            if not mine:
                st.caption("你还没有提交过术语纠错。")
            else:
                for record in mine:
                    st.markdown(_render_term_record(record), unsafe_allow_html=True)


def render_glossary_review(runtime, principal):
    """管理员：审核待处理术语、管理已生效术语。变更即时刷新词汇库缓存。"""
    store = runtime.glossary_store
    with st.expander("🛡️ 词汇审核"):
        pending = store.list_pending(limit=200)
        st.markdown(f"#### 待审核（{len(pending)}）")
        if not pending:
            st.caption("暂无待审核术语。")
        for record in pending:
            direction = (f"{_term_lang_label(record.source_lang)} → "
                         f"{_term_lang_label(record.target_lang)}")
            submitter = html.escape(record.submitted_name)
            note = f" · 备注：{html.escape(record.note)}" if record.note else ""
            st.markdown(
                f"- **{html.escape(record.source_term)}** = "
                f"{html.escape(record.target_term)} · {direction} · "
                f"提交人：{submitter}{note}", unsafe_allow_html=True)
            b1, b2, b3 = st.columns([1, 2, 1])
            with b1:
                if st.button("✅ 批准", key=f"term_appr_{record.id}"):
                    store.approve(record.id, reviewer_open_id=principal.open_id,
                                  reviewer_name=principal.display_name)
                    st.rerun()
            with b2:
                reason = st.text_input(
                    "驳回理由", key=f"term_rj_reason_{record.id}", max_chars=500,
                    label_visibility="collapsed", placeholder="驳回理由（可选）")
            with b3:
                if st.button("❌ 驳回", key=f"term_rj_{record.id}"):
                    store.reject(record.id, reviewer_open_id=principal.open_id,
                                 reviewer_name=principal.display_name, reason=reason)
                    st.rerun()

        st.divider()
        approved = store.list_approved(limit=200)
        st.markdown(f"#### 已生效术语（{len(approved)}）")
        if not approved:
            st.caption("暂无已生效的用户术语。")
        for record in approved:
            direction = (f"{_term_lang_label(record.source_lang)} → "
                         f"{_term_lang_label(record.target_lang)}")
            c1, c2 = st.columns([5, 1])
            with c1:
                st.markdown(
                    f"- **{html.escape(record.source_term)}** = "
                    f"{html.escape(record.target_term)} · {direction}",
                    unsafe_allow_html=True)
            with c2:
                if st.button("🗑️ 删除", key=f"term_del_{record.id}"):
                    store.delete(record.id)
                    st.rerun()


# ============================================================
# 问题反馈（所有登录用户可提交；管理员在收件箱汇总查看并标记处理状态）
# ============================================================

_FEEDBACK_STATUS_LABEL = {"pending": "待处理", "resolved": "已解决", "ignored": "已忽略"}


def _render_feedback_record(record):
    """单行反馈记录 HTML：用户可控字段全部转义，多行正文转为 <br>。"""
    name = html.escape(record.submitted_name)
    when = access_ui.format_local_time(record.created_at)
    status = _FEEDBACK_STATUS_LABEL.get(record.status, record.status)
    body = html.escape(record.content).replace("\n", "<br>")
    return f"- {name} · {when} · {status}：{body}"


def render_feedback(runtime, principal):
    """所有登录用户可见：文字描述使用中的问题并提交，可回看自己的反馈。"""
    store = runtime.feedback_store
    with st.expander("💬 问题反馈（使用中遇到问题请告诉我们）"):
        st.caption("描述你在使用过程中遇到的问题（如翻译异常、格式错乱、速度缓慢、"
                   "功能建议等），提交后管理员会在后台汇总查看并处理。")

        tab_submit, tab_mine = st.tabs(["提交反馈", "我的反馈"])

        with tab_submit:
            content = st.text_area(
                "问题描述", key="feedback_content", max_chars=2000, height=120,
                placeholder="请描述：遇到了什么问题、涉及哪个文件或页面、期望的表现……")
            if st.button("提交反馈", type="primary", key="feedback_submit"):
                try:
                    store.submit(content=content,
                                 submitted_open_id=principal.open_id,
                                 submitted_name=principal.display_name)
                    st.success("已提交，感谢反馈！")
                except Exception as exc:  # InvalidFeedback 等
                    st.error(f"提交失败：{exc}")

        with tab_mine:
            mine = store.list_by_submitter(principal.open_id, limit=100)
            if not mine:
                st.caption("你还没有提交过问题反馈。")
            else:
                for record in mine:
                    st.markdown(_render_feedback_record(record),
                                unsafe_allow_html=True)


def render_feedback_inbox(runtime, principal):
    """管理员：汇总查看全部用户反馈（新→旧），并可标记已解决/忽略。"""
    store = runtime.feedback_store
    with st.expander("📮 问题反馈收件箱"):
        st.markdown(f"#### 全部反馈（待处理 {store.count('pending')}）")
        records = store.list_all(limit=200)
        if not records:
            st.caption("暂无用户反馈。")
            return
        for index, record in enumerate(records):
            st.markdown(_render_feedback_record(record), unsafe_allow_html=True)
            if record.status == "pending":
                b1, b2 = st.columns(2)
                with b1:
                    if st.button("✅ 已解决", key=f"fb_res_{record.id}"):
                        store.set_status(record.id, "resolved",
                                         handler_open_id=principal.open_id,
                                         handler_name=principal.display_name)
                        st.rerun()
                with b2:
                    if st.button("🚫 忽略", key=f"fb_ign_{record.id}"):
                        store.set_status(record.id, "ignored",
                                         handler_open_id=principal.open_id,
                                         handler_name=principal.display_name)
                        st.rerun()
            else:
                handler = html.escape(record.handled_name or "")
                when = (access_ui.format_local_time(record.handled_at)
                        if record.handled_at else "")
                st.caption(f"处理人：{handler} · {when}")
            if index < len(records) - 1:
                st.divider()


# ============================================================
# 管理员面板
# ============================================================

def render_admin_row(record, config):
    """渲染单条管理员任务明细行"""
    owner = html.escape(record.owner_name)
    open_id = html.escape(record.owner_open_id)
    if len(open_id) > 18:
        open_id = open_id[:18] + "…"
    name = html.escape(record.original_name)
    finish = access_ui.format_local_time(record.finished_at)
    size = format_file_size(record.result_size_bytes)

    if record.status == "success":
        status_html = '<span style="color:#1e8e3e;">成功</span>'
        link = access_ui.download_url(config, record.task_id)
        tail = f' | <a href="{link}">下载</a>'
    else:
        status_html = '<span style="color:#d93025;">失败</span>'
        tail = ""

    st.markdown(
        f"- {owner}（{open_id}） · {name} · {status_html} · {finish} · {size}{tail}",
        unsafe_allow_html=True,
    )


def render_admin_panel(runtime, token):
    """管理员面板：汇总统计 + 全量任务明细（权限由服务端强制校验）。"""
    with st.expander("🛡️ 管理员面板"):
        try:
            stats = runtime.history.admin_stats(token)
        except AccessDenied:
            st.warning("会话已失效，请重新登录。")
            return

        # 汇总统计卡片
        cols = st.columns(4)
        with cols[0]:
            st.markdown(f"""
            <div class="stat-card">
                <div class="stat-value">{stats['total_users']}</div>
                <div class="stat-label">总用户</div>
            </div>
            """, unsafe_allow_html=True)
        with cols[1]:
            st.markdown(f"""
            <div class="stat-card">
                <div class="stat-value">{stats['total_tasks']}</div>
                <div class="stat-label">总任务</div>
            </div>
            """, unsafe_allow_html=True)
        with cols[2]:
            st.markdown(f"""
            <div class="stat-card">
                <div class="stat-value">{format_file_size(stats['total_storage_bytes'])}</div>
                <div class="stat-label">总存储</div>
            </div>
            """, unsafe_allow_html=True)
        with cols[3]:
            st.markdown(f"""
            <div class="stat-card">
                <div class="stat-value">{stats['running']}</div>
                <div class="stat-label">运行中</div>
            </div>
            """, unsafe_allow_html=True)

        # 近 7 天每日用量与状态分布
        by_status = stats["by_status"]
        st.caption(
            f"状态分布：成功 {by_status.get('success', 0)} · 失败 {by_status.get('failed', 0)}"
        )
        daily = " | ".join(
            f"{entry['date'][5:]}: {entry['count']}" for entry in stats["daily"])
        st.caption(f"近7天每日用量：{daily}")

        # Top5 用户
        if stats["top_users"]:
            top_parts = [
                f"{entry['name']}（{entry['open_id']}）：{entry['tasks']} 个任务 · "
                f"{format_file_size(entry['storage_bytes'])}"
                for entry in stats["top_users"]
            ]
            st.caption("Top 用户：" + "；".join(top_parts))

        st.divider()
        st.markdown("#### 任务明细")

        # 过滤条件（前端约束输入，避免服务端参数校验失败）
        col1, col2, col3 = st.columns(3)
        with col1:
            keyword = st.text_input("按文件名筛选", key="admin_keyword", max_chars=256)
        with col2:
            status_choice = st.selectbox("状态", ["全部", "成功", "失败"], key="admin_status")
        with col3:
            owner_open_id = st.text_input("用户 open_id", key="admin_owner", max_chars=256)

        page = st.session_state.get("_admin_page", 0)
        try:
            records = runtime.history.list_all_history(
                token,
                keyword=keyword.strip() or None,
                status={"成功": "success", "失败": "failed"}.get(status_choice),
                owner_open_id=owner_open_id.strip() or None,
                page=page,
                page_size=20,
            )
        except AccessDenied:
            st.warning("会话已失效，请重新登录。")
            return

        if not records:
            st.caption("暂无符合条件的任务")
        else:
            for record in records:
                render_admin_row(record, runtime.config)
            col1, _, col3 = st.columns([1, 3, 1])
            with col1:
                if st.button("⬅️ 上一页", disabled=(page == 0), key="admin_prev_page"):
                    st.session_state["_admin_page"] = max(page - 1, 0)
                    st.rerun()
            with col3:
                if st.button("下一页 ➡️", disabled=(len(records) < 20), key="admin_next_page"):
                    st.session_state["_admin_page"] = page + 1
                    st.rerun()


# ============================================================
# 主界面
# ============================================================

def render_upload_area(disabled: bool = False):
    """渲染文件上传区域（disabled=True 时禁止上传，用于单任务约束）"""
    col1, col2 = st.columns([2, 1])
    with col1:
        st.markdown("#### 上传待翻译文档")
        st.caption("支持 .docx (Word) / .pptx (PPT) / .xlsx (Excel) / .pdf (PDF)，单个文件不超过 1GB")
        uploaded_file = st.file_uploader(
            "上传文件",
            type=["docx", "pptx", "xlsx", "pdf"],
            label_visibility="collapsed",
            key="_uploader_file",
            disabled=disabled,
        )
    with col2:
        if uploaded_file:
            st.info(f"📄 **{uploaded_file.name}** ({format_file_size(uploaded_file.size)})")
    return uploaded_file


def render_language_selector():
    """渲染语言选择器"""
    col1, col2, col3 = st.columns([2, 1, 2])
    with col1:
        lang_pair = st.selectbox(
            "翻译方向",
            options=list(LANG_PAIRS.keys()),
            index=0,
        )
    with col2:
        st.markdown('<div style="text-align:center; padding-top:28px;" class="lang-arrow">⟶</div>',
                    unsafe_allow_html=True)
    with col3:
        st.markdown(f"""
        <div style="padding-top:28px;">
        <span style="color:#6c757d; font-size:0.9em;">
        源语言: <strong>{lang_pair.split(" → ")[0]}</strong>　→　
        目标语言: <strong>{lang_pair.split(" → ")[1]}</strong>
        </span>
        </div>
        """, unsafe_allow_html=True)
    return lang_pair


def render_output_mode(file_ext: str = "") -> str:
    """渲染输出模式选择。

    PDF 仅保留两种输出方式：纯译文 / 双语左右分栏（原文在左 · 译文在右）；
    Word/PPT/Excel 保留：纯译文 / 双语对照（原文段 + 译文段）。
    两类文件使用独立 widget key，避免切换文件类型时选项集不一致。
    """
    is_pdf = file_ext.lower() == ".pdf"
    options = ["mono", "bilingual_lr"] if is_pdf else ["mono", "bilingual"]

    def _format(x: str) -> str:
        if x == "mono":
            return "📄 纯译文（默认）"
        if x == "bilingual":
            return "🔁 双语对照（原文在上 · 译文在下）"
        return "⬛ 双语对照（原文在左 · 译文在右）"

    return st.radio(
        "输出模式",
        options=options,
        format_func=_format,
        horizontal=True,
        key="output_mode_pdf" if is_pdf else "output_mode_office",
    )


def render_results(result: dict, config, task_id: str, size_bytes: int,
                   duration_seconds: Optional[float] = None):
    """渲染翻译结果"""
    st.divider()
    st.subheader("📊 翻译结果")

    stats = result.get("stats", {})

    # 统计卡片
    cols = st.columns(4)
    with cols[0]:
        st.markdown(f"""
        <div class="stat-card">
            <div class="stat-value">{stats.get("total_translated", 0)}</div>
            <div class="stat-label">已翻译段数</div>
        </div>
        """, unsafe_allow_html=True)
    with cols[1]:
        st.markdown(f"""
        <div class="stat-card">
            <div class="stat-value">{stats.get("total_segments", 0)}</div>
            <div class="stat-label">总段数</div>
        </div>
        """, unsafe_allow_html=True)
    with cols[2]:
        file_type = result.get("file_type", "")
        type_label = {"docx": "Word", "pptx": "PPT", "xlsx": "Excel", "pdf": "PDF"}.get(file_type, file_type)
        st.markdown(f"""
        <div class="stat-card">
            <div class="stat-value">{type_label}</div>
            <div class="stat-label">文件类型</div>
        </div>
        """, unsafe_allow_html=True)
    with cols[3]:
        if duration_seconds is not None:
            mins, secs = divmod(int(duration_seconds), 60)
            duration_str = f"{mins:02d}:{secs:02d}"
        else:
            duration_str = "--:--"
        st.markdown(f"""
        <div class="stat-card">
            <div class="stat-value">{duration_str}</div>
            <div class="stat-label">完成时间</div>
        </div>
        """, unsafe_allow_html=True)

    # 详细统计
    if stats:
        st.markdown("")
        detail_parts = []
        if "paragraphs" in stats:
            detail_parts.append(f"正文段落: {stats['paragraphs']}")
        if "tables" in stats:
            detail_parts.append(f"表格段落: {stats['tables']}")
        if "headers_footers" in stats:
            detail_parts.append(f"页眉页脚: {stats['headers_footers']}")
        if "slides" in stats:
            detail_parts.append(f"幻灯片: {stats['slides']}")
        if "shapes" in stats:
            detail_parts.append(f"文本框: {stats['shapes']}")
        if "sheets" in stats:
            detail_parts.append(f"工作表: {stats['sheets']}")
        if "cells" in stats:
            detail_parts.append(f"文本单元格: {stats['cells']}")
        if detail_parts:
            st.caption(" | ".join(detail_parts))
        # PDF 特有统计
        if "pages" in stats:
            st.caption(f"PDF 页数: {stats['pages']} | 文本块: {stats.get('text_blocks', 0)}")
            # 写入状态提示（部分译文未按预期方式写入时告知用户）
            overflow = stats.get("overflow_blocks", 0)
            fallback = stats.get("bilingual_fallback_blocks", 0)
            skipped_empty = stats.get("skipped_empty_blocks", 0)
            if fallback or overflow or skipped_empty:
                tips = []
                if fallback:
                    tips.append(f"{fallback} 处无下方间隙，译文已替换原文写入（该部分无原文对照）")
                if overflow:
                    tips.append(f"{overflow} 处译文因区域过小仅部分写入")
                if skipped_empty:
                    tips.append(f"{skipped_empty} 处译文为空，保留原文")
                st.warning("⚠️ " + "；".join(tips))

        # 水印跳过统计（一期仅 PDF 自动/关键词识别产出该计数）
        wm_skipped = stats.get("watermark_skipped_blocks", 0)
        if wm_skipped:
            st.caption(f"🚫 已跳过 {wm_skipped} 处水印（未翻译，原样保留）")

    # 术语覆盖率统计
    g_total = stats.get("glossary_total", 0)
    g_used = stats.get("glossary_used", 0)
    g_mismatches = stats.get("glossary_mismatches", [])
    if g_total > 0:
        coverage = g_used / g_total * 100
        st.markdown("")
        if coverage >= 90:
            st.success(f"📖 术语覆盖率: {g_used}/{g_total} ({coverage:.0f}%)")
        elif coverage >= 70:
            st.warning(f"📖 术语覆盖率: {g_used}/{g_total} ({coverage:.0f}%)")
        else:
            st.error(f"📖 术语覆盖率: {g_used}/{g_total} ({coverage:.0f}%)")
        if g_mismatches:
            with st.expander(f"查看未使用标准术语的段落 ({len(g_mismatches)} 处)"):
                for m in g_mismatches[:20]:
                    st.markdown(f"**{m['source_term']}** → 应译为 **{m['expected_translation']}**")
                    st.caption(f"原文: {m['source_text']}")
                    st.caption(f"译文: {m['actual_translation']}")
                    st.markdown("")

    # 下载：统一走 8503 鉴权下载链接（产物已归档至私有历史，
    # 7 天保留期内可重复下载；大文件不再经过 Streamlit 通道）
    st.markdown("")
    url = access_ui.download_url(config, task_id)
    st.markdown(f"""
    <a href="{url}" class="download-link">📥 下载翻译文件（{format_file_size(size_bytes)}）</a>
    """, unsafe_allow_html=True)
    st.success("✅ 翻译完成！文件已存入历史记录，7天内可重复下载。")


# ============================================================
# 主入口
# ============================================================

def _apply_settings(config: AppConfig, pipeline: TranslationPipeline, settings: dict):
    """将侧边栏设置应用到 pipeline 配置。

    Streamlit 每次交互重新执行整个脚本，config 从 YAML 重新加载。
    此函数需在 render_sidebar() 之前调用（用上一轮设置），
    确保侧边栏内的交互操作（如「测试连接」按钮）使用正确的模型配置。
    """
    config.model_mode = settings.get("model_mode", "local")
    config.local_model_choice = settings.get("local_model_choice", "glm")
    config.api_model_choice = settings.get("api_model_choice", "openai")
    if settings.get("model_mode") == "api":
        if config.api_model_choice == "qwen_mt_lite":
            if settings.get("api_key"):
                config.qwen_mt_lite.api_key = settings["api_key"]
            if settings.get("api_base"):
                config.qwen_mt_lite.base_url = settings["api_base"]
            if settings.get("model_name"):
                config.qwen_mt_lite.model_name = settings["model_name"]
        else:
            if settings.get("api_key"):
                config.api_llm.api_key = settings["api_key"]
            if settings.get("api_base"):
                config.api_llm.base_url = settings["api_base"]
            if settings.get("model_name"):
                config.api_llm.model_name = settings["model_name"]
    config.translation.batch_size = settings.get("batch_size", config.translation.batch_size)
    config.translation.max_workers = settings.get("max_workers", config.translation.max_workers)
    config.translation.skip_numeric = settings.get("skip_numeric", config.translation.skip_numeric)
    # 重置引擎（配置可能已更改）
    pipeline._engine = None


def _resolve_active_tasks(runtime, token):
    """返回当前用户进行中的任务记录列表（最多 max_concurrent_tasks 个）。

    以数据库 list_running 为唯一真相源：刷新、多标签页均一致，不依赖
    session_state 中的单个活动任务 id。返回 None 表示会话失效。
    """
    from backend import concurrency
    try:
        running = runtime.history.list_running(token)
    except AccessDenied:
        return None
    return running[:concurrency.max_concurrent_tasks()]


def _render_running_progress(runtime, token, record):
    """渲染进行中任务的进度条、状态文本、ETA 与终止按钮（数据来自数据库轮询）。"""
    total = record.progress_total or 0
    current = record.progress_current or 0
    pct = (current / total) if total > 0 else 0.0
    step = record.progress_step or "准备中"

    # 进度条单调不回退：session_state 记录历史最大百分比
    max_key = f"_prog_max_pct_{record.task_id}"
    prev_max = st.session_state.get(max_key, 0.0)
    display_pct = min(max(pct, prev_max), 1.0)
    st.session_state[max_key] = display_pct
    st.progress(display_pct)

    if total > 0:
        st.caption(f"正在进行：{step}　·　{current}/{total}（{display_pct * 100:.0f}%）")
    else:
        st.caption(f"正在进行：{step}")

    # 阶段化 ETA：多阶段任务（解析/正文翻译/图片OCR/图片翻译）每阶段 current 归零，
    # 全任务口径 ETA 会失真为天文数字，故按阶段内速率估算；
    # 刷新后阶段基准重建，ETA 短暂偏差可自愈。
    stage_key = f"_prog_stage_{record.task_id}"
    stage_info = st.session_state.get(stage_key)
    now = _time.time()
    if stage_info is None or stage_info.get("step") != step:
        stage_info = {"step": step, "start": now, "base": current}
        st.session_state[stage_key] = stage_info
    stage_elapsed = now - stage_info["start"]
    stage_current = current - stage_info["base"]
    if stage_current > 0 and total > 0 and record.created_at:
        elapsed = now - record.created_at
        eta = stage_elapsed / stage_current * (total - current)
        st.caption(f"已耗时 {int(elapsed)}s　·　预计剩余 {int(eta // 60)}m{int(eta % 60)}s")
    cancel_ids = st.session_state.setdefault("_cancel_requested_ids", set())
    if record.task_id in cancel_ids:
        st.button("⏹️ 正在终止…", disabled=True, key=f"cancel_{record.task_id}")
        st.caption("已请求终止，将在当前批次结束后停止（通常几秒到约 1 分钟）。")
    elif st.button("⏹️ 终止翻译", key=f"term_{record.task_id}"):
        # 协作式取消：仅置库标记，后台线程在下一进度检查点感知并收敛终态。
        try:
            runtime.history.request_cancel(token, record.task_id)
            cancel_ids.add(record.task_id)
        except AccessDenied:
            st.warning("会话已失效，无法终止任务；请重新登录。")
        st.rerun()


def _format_failure(record) -> str:
    """将失败任务记录格式化为面向用户的脱敏错误文本。"""
    summary = record.error_summary or "未知错误"
    if record.error_code == "archive_failed":
        return "任务归档失败，请重试。"
    if record.error_code == "cancelled":
        return record.error_summary or "已终止翻译。"
    return f"翻译失败：{summary}"


@st.fragment(run_every="1s")
def render_progress_fragment(runtime, token, task_ids):
    """多任务进度轮询片段：每秒局部刷新，逐个读库更新进度卡。

    任一任务进入终态：结果写入 session_state['_completed_tasks']（dict:
    task_id -> 结果），随后整页刷新以渲染结果并更新上传区禁用态。
    """
    changed = False
    completed = st.session_state.setdefault("_completed_tasks", {})
    for task_id in task_ids:
        try:
            record = runtime.history.get_task(token, task_id)
        except AccessDenied:
            st.warning("会话已失效，请重新登录；任务仍在后台执行，结果已存入历史。")
            return
        if record is None:
            changed = True
            continue
        if record.status == "running":
            with st.container(border=True):
                st.caption(f"📄 {record.original_name}")
                _render_running_progress(runtime, token, record)
            continue
        changed = True
        if record.status == "success":
            result = {}
            if record.result_stats:
                try:
                    result = json.loads(record.result_stats)
                except (ValueError, TypeError):
                    result = {}
            completed[task_id] = {
                "status": "success", "result": result, "task_id": record.task_id,
                "size": record.result_size_bytes, "name": record.original_name,
                "duration": (record.finished_at - record.created_at)
                    if (record.finished_at and record.created_at) else None,
            }
        elif record.error_code == "cancelled":
            # 用户主动终止：中性呈现（非错误），不归档、无下载。
            completed[task_id] = {
                "status": "cancelled",
                "message": record.error_summary or "已终止翻译。",
                "name": record.original_name,
            }
        else:
            completed[task_id] = {
                "status": "failed", "error": _format_failure(record),
                "name": record.original_name,
            }
        st.session_state.get("_cancel_requested_ids", set()).discard(task_id)
    if changed:
        st.rerun()


def main():
    # ---- 访问控制运行时（进程单例：与 8503 共享同一 SQLite 与私有目录） ----
    try:
        runtime = _get_runtime()
    except ValueError as exc:
        # 配置非法：显示固定中文错误页，不渲染任何翻译 UI
        st.error(f"❌ 访问配置加载失败：{exc}")
        return

    cookies = st.context.cookies
    principal = access_ui.resolve_principal(runtime.store, cookies)

    # 未登录：只渲染登录页，绝不渲染翻译配置/上传/历史/管理面板
    if principal is None:
        render_login_page(runtime.config)
        return

    # 账号变化时清除本会话缓存的翻译结果 / 历史页码等用户态
    access_ui.sync_session_user(st.session_state, principal.open_id)
    token = access_ui.session_token(cookies)

    render_header(principal, runtime.config, runtime.store)

    # 加载配置
    config = load_config()
    # 注入用户纠错术语库：审核通过后 revision 自增，下次渲染自动重载并合并词汇库
    pipeline = TranslationPipeline(config, user_glossary=runtime.glossary_store)

    # 应用上一轮交互的侧边栏设置（关键：确保「测试模型连接」按钮
    # 使用用户选择的模型配置，而非 YAML 默认值）
    prev_settings = st.session_state.get("_sidebar_settings", {})
    if prev_settings:
        _apply_settings(config, pipeline, prev_settings)

    # 侧边栏
    settings = render_sidebar(pipeline, config)

    # 保存本轮设置到 session_state，供下次渲染前应用
    st.session_state["_sidebar_settings"] = settings

    # 立即应用本轮设置（为后续翻译操作准备）
    _apply_settings(config, pipeline, settings)

    # 操作手册（纯静态说明，置于历史面板上方）
    render_user_manual()

    # 我的翻译历史（无需上传即可查看；仅查库，不触发模型调用）
    render_history_panel(runtime, token)

    # 术语纠错（所有登录用户可提交；经管理员审核后并入词汇库）
    render_term_correction(runtime, principal)

    # 问题反馈（所有登录用户可提交；管理员在收件箱汇总查看并标记处理状态）
    render_feedback(runtime, principal)

    # 管理员面板（非管理员完全不渲染；服务端仍强制校验权限）
    if runtime.store.is_admin(principal):
        render_admin_panel(runtime, token)
        render_glossary_review(runtime, principal)
        render_feedback_inbox(runtime, principal)

    from backend import concurrency

    # 进行中任务（以 DB 为真相源；None 表示会话失效）
    active_tasks = _resolve_active_tasks(runtime, token)
    if active_tasks is None:
        st.warning("会话已失效，请重新登录。")
        return
    limit = concurrency.max_concurrent_tasks()
    at_limit = len(active_tasks) >= limit

    # 文件上传（达运行上限时禁用）
    uploaded_file = render_upload_area(disabled=at_limit)
    if at_limit:
        st.caption(f"已达同时翻译上限（{limit} 个），请等待现有任务完成后再提交。")

    # 提交表单：上传文件后紧跟其下（翻译方向 → 输出模式 → 开始翻译）。
    # 达上限时不渲染表单（保留上传内容，等现有任务完成）。
    if not at_limit and uploaded_file is not None:
        # 语言选择
        lang_pair = render_language_selector()
        source_lang, target_lang = LANG_PAIRS[lang_pair]

        # 文件扩展名（决定可选的输出模式）
        file_ext = Path(uploaded_file.name).suffix

        # 输出模式
        output_mode = render_output_mode(file_ext)

        # PDF 一律直接翻译并保留 PDF 格式（已取消「转为 Word 后翻译」选项；
        # 无文字层的扫描件仍由流水线自动走本地 OCR 重建为 Word 后翻译）
        pdf_strategy = "direct"

        # 水印设置：PDF 支持自动识别（旋转/浅色/超大）；关键词对四种格式均生效
        st.markdown("**🚫 水印设置**")
        is_pdf = file_ext.lower() == ".pdf"
        if is_pdf:
            skip_watermark = st.checkbox(
                "自动跳过水印（旋转/浅色/超大文字，当前支持 PDF）",
                value=True, key="skip_watermark",
            )
        else:
            skip_watermark = False
            st.caption("当前格式暂不支持自动识别，请用下方关键词指定要跳过的水印文字。")
        watermark_kw_text = st.text_area(
            "额外水印关键词（每行一个，可选，四种格式均生效）",
            key="watermark_keywords", height=68,
            placeholder="例如：\nDraft\n机密\n样张",
        )
        watermark_keywords = [
            ln.strip() for ln in watermark_kw_text.splitlines() if ln.strip()
        ]

        st.divider()

        # 翻译按钮
        col1, col2, col3 = st.columns([1, 2, 1])
        with col2:
            translate_btn = st.button(
                "🌍 开始翻译",
                use_container_width=True,
                type="primary",
            )

        if translate_btn:
            # 点击翻译后重新校验会话（防止长时间停留后提交）
            cookies = st.context.cookies
            principal = access_ui.resolve_principal(runtime.store, cookies)
            if principal is None:
                st.error("会话已失效，请重新登录。")
            else:
                token = access_ui.session_token(cookies)

                def save_upload(target: Path):
                    _save_upload_to(uploaded_file, target)

                params = {
                    "original_name": uploaded_file.name,
                    "source_lang": source_lang,
                    "target_lang": target_lang,
                    "layout": output_mode,
                    "strategy": pdf_strategy,
                    "skip_watermark": skip_watermark,
                    "watermark_keywords": watermark_keywords,
                }

                # 启动后台任务：begin + 同步保存上传在主线程完成，翻译转入后台守护线程；
                # 进度写库供前端轮询与刷新后恢复，页面立即刷新进入进度片段。
                try:
                    access_ui.start_translation_task(
                        runtime.history, token, save_upload, params, pipeline)
                except access_ui.ConcurrencyLimitReached:
                    st.warning(f"已达同时翻译上限（{limit} 个），请等待现有任务完成后再提交。")
                except AccessDenied:
                    st.error("会话已失效，请重新登录。")
                except Exception:
                    st.error("任务启动失败，请重试。")
                else:
                    # 清空上传控件，刷新后由 list_running 接回全部进行中任务
                    st.session_state.pop("_uploader_file", None)
                    st.rerun()
    elif not at_limit and uploaded_file is None and not active_tasks:
        # 无文件且无进行中任务：展示介绍三栏。
        st.divider()
        col1, col2, col3 = st.columns(3)
        with col1:
            st.markdown("""
            ### 📄 格式保留
            上传 Word/PPT/Excel/PDF 文档，翻译后保持原有排版、字体、图片、表格不变。
            """)
        with col2:
            st.markdown("""
            ### 📖 行业词汇库
            内置本公司翻译词汇库（中英日德多语），确保车灯专业术语翻译准确一致。
            """)
        with col3:
            st.markdown("""
            ### 🔒 本地翻译
            全程使用本地模型，数据不出内网，安全可靠。
            """)

    # 已完成任务结果（逐个渲染并清除）
    completed = st.session_state.pop("_completed_tasks", None)
    if completed:
        st.divider()
        for task_id, item in completed.items():
            # 多任务可能几乎同时完成：逐个标注文件名，便于区分结果归属。
            name = item.get("name")
            if name:
                st.markdown(f"#### 📄 {name}")
            if item.get("status") == "success":
                render_results(item["result"], runtime.config, item["task_id"],
                               item["size"], item.get("duration"))
            elif item.get("status") == "cancelled":
                st.info(item.get("message") or "已终止翻译。")
            else:
                st.error(item.get("error") or "翻译失败")

    # 翻译进行中：进度卡沉底展示（每秒轮询），不阻挡上方上传与提交表单。
    if active_tasks:
        st.divider()
        st.subheader("🌍 翻译进行中")
        render_progress_fragment(runtime, token, [t.task_id for t in active_tasks])
        st.info("翻译正在后台进行，可安全刷新或离开页面，稍后回来查看进度与结果。")


if __name__ == "__main__":
    main()
