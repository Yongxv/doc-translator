"""
PDF 文档翻译器 — 基于 PyMuPDF 的格式保留翻译

支持格式保留:
  - 文本位置和布局 (bbox 精确定位)
  - 字体大小和颜色
  - 文本对齐方式
  - 页面结构 (图片、表格线条等保持不变)

翻译策略:
  使用 PyMuPDF 的 redaction API 擦除原文文本区域（仅擦除文字，不影响图片/图形），
  然后在同一位置用 TextWriter.fill_textbox 写入翻译文本，保留原始字号、颜色和对齐方式。

  字号探测与实际写入统一使用 TextWriter.fill_textbox 同一 API，
  保证"探测能放下 = 写入必定成功"，避免 insert_textbox 在放不下时
  完全不写入导致的译文丢失。

  双语对照模式(output_mode="bilingual")：原文页完全不动，在其后插入
  一页同尺寸空白页作为译文页，将各文本块的译文按原排版位置（bbox /
  字号 / 对齐 / 颜色）写入。译文页有充足空间，无需挤压字号或检测间隙。
  译文过长时由 _write_translation 的字号自适应缩小链处理。
  从最后一页向前处理，避免插入页导致索引偏移。

  左右分栏双语模式(output_mode="bilingual_lr")：新建输出文档，每页宽度
  翻倍；左半页矢量复制原文整页（文字/图片/矢量图形全部保留），右半页
  按原排版位置（bbox + 页宽偏移）写入译文，中缝绘制灰色分隔线。
  仅用于 PDF「直接翻译」策略，输出页数与原文档一致。

已知限制:
  - 深色/彩色背景下，擦除区域会以背景检测色填充（无法完全透明擦除）。
  - 背景检测色采样发生在擦除前，1×1 平均色会混入原文文字像素，文字密集时填充色会略偏向文字颜色，属近似方案的固有局限。
  - 混合样式块（如加粗+普通混排）翻译后统一使用块内首个 span 的字号和颜色。
  - 译文远长于原文且区域过小时，字号会自动缩小（下限 4pt）；
    仍放不下时部分写入并计入 overflow_blocks 统计。
"""
import logging
import os
import re
import tempfile
from typing import Optional, List, Dict, Any, Tuple

import pymupdf

from backend.translator.base import (
    BaseDocumentTranslator,
    TranslationSegment,
    ProgressCallback,
    EmptyDocumentError,
    WatermarkOptions,
)

logger = logging.getLogger(__name__)

# 中文字符宽度约为字号的 1.0 倍（等宽方块字），行间距系数 1.2
_ZH_CHAR_WIDTH_RATIO = 1.0
_LINE_SPACING_RATIO = 1.2

# 字号自适应缩小的下限；低于此值可读性过差，改用部分写入降级
_MIN_FIT_FONTSIZE = 4.0

# 紧 bbox 单行块（bbox 高度≈字号，Word 导出 PDF 常见）在空白页模式下
# 向下扩展写入框的行高系数：fill_textbox 要求框高≥一行行高（约 1.32×字号），
# 扩展不足则仍会排版失败；文本顶端锚定，扩展不改变视觉位置。
_TIGHT_RECT_LINE_FACTOR = 1.5

# 图片文字翻译：面积与最小边同时低于阈值才跳过图标/logo
_IMAGE_MIN_AREA_RATIO = 0.015
_IMAGE_MIN_SIDE_PT = 40.0
# 图片叠写字字号上界封顶(pt)；覆盖矩形外扩(pt)
_IMAGE_FONTSIZE_CAP = 14.0
_IMAGE_COVER_INFLATE = 1.0

# 双语对照模式：译文写入原文本块下方间隙的参数
_GAP_TOP_PAD = 1.0          # 间隙顶部与原块底部的间距
_GAP_BOTTOM_PAD = 2.0       # 间隙底部与下方遮挡块的间距
_PAGE_BOTTOM_MARGIN = 36.0  # 无下方遮挡时，页底预留边距
_MIN_GAP_HEIGHT = 5.5       # 最小间隙高度（容纳一行 4pt 字号）
_OBSTACLE_INTRUSION_TOLERANCE = 0.5  # 判定遮挡块是否侵入间隙的垂直容差（pt）
# 译文 span 底部与下方遮挡块顶部之间的安全间隙（容忍字体度量/提取误差）
_SPAN_BOTTOM_CLEARANCE = 0.3

# 双语模式下间隙译文的统一灰色（RGB 0.4/0.4/0.4），与原文形成视觉区分；
# 退化为替换模式的块沿用原字色，保持该处文档外观
_BILINGUAL_TRANSLATION_COLOR = (0.4, 0.4, 0.4)

# N3: 模块级缓存 china-ss 字体对象，避免每次探测重复创建
_CHINA_SS_FONT: Optional["pymupdf.Font"] = None


def _get_china_ss_font() -> "pymupdf.Font":
    """获取（并缓存）china-ss 字体单例。"""
    global _CHINA_SS_FONT
    if _CHINA_SS_FONT is None:
        _CHINA_SS_FONT = pymupdf.Font("china-ss")
    return _CHINA_SS_FONT


# ==================== 水印识别（纯函数，便于单测） ====================
# 阈值依据用户样例实测：灰 Draft=RGB(192)/45°/100pt；正文=纯黑/水平/10-11pt。
_LIGHT_MIN_CHANNEL = 128
_ROTATED_DIR_Y_THRESHOLD = 0.05
_WATERMARK_SPAN_RATIO = 0.5
_WATERMARK_SIZE_RATIO = 3.0
_WATERMARK_SIZE_FLOOR_PT = 40.0


def _rgb_channels_from_int(color_int: int) -> tuple:
    c = int(color_int or 0)
    return ((c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF)


def _span_is_light(color_int: int) -> bool:
    """span 颜色是否为浅色（三通道均 ≥ 128）。"""
    r, g, b = _rgb_channels_from_int(color_int)
    return min(r, g, b) >= _LIGHT_MIN_CHANNEL


def _line_is_rotated(dir_vec) -> bool:
    """line 方向是否明显偏离水平（旋转/斜向）。"""
    if not dir_vec or len(dir_vec) < 2:
        return False
    return abs(dir_vec[1]) > _ROTATED_DIR_Y_THRESHOLD


def _is_watermark(max_size: float, light_ratio: float,
                  rotated_ratio: float, median_body_size: float) -> bool:
    """规则 A（旋转+浅色）或 规则 B（超大+浅色）。浅色为共同前提。"""
    if light_ratio < _WATERMARK_SPAN_RATIO:
        return False
    if rotated_ratio >= _WATERMARK_SPAN_RATIO:
        return True
    threshold = max(_WATERMARK_SIZE_RATIO * median_body_size, _WATERMARK_SIZE_FLOOR_PT)
    return max_size >= threshold


# 目录条目识别：行首编号前缀（如 "2.1.5.2.1"）
_TOC_KEY_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)")
# 同视觉行的 y0 容差（pt）：点线空隙/制表位/标签-值对拆分出的 line 同 y
_SAME_ROW_Y_TOL = 1.0


def _toc_entries(row_texts: List[str]):
    """目录条目切分（门控）：编号行开启新条目，无编号行并入上一条目。

    PyMuPDF 会把目录折行续行（无编号前缀）提取为独立 line；若逐行送翻/
    写回，续行会与上一条目错位。门控条件：编号行 ≥3 且占比 ≥1/2，否则
    返回 None（非目录，不得按条目写回，防表格/正文误判）。

    Returns:
        None 或 (entry_texts, keys, spans)：
        entry_texts — 各条目完整文本（续行空格并入上一条目）
        keys        — 各条目的编号（首行无编号为 None）
        spans       — 各条目覆盖的视觉行区间 [start, end)
    """
    keyed = sum(1 for t in row_texts if _TOC_KEY_RE.match(t))
    if keyed < 3 or keyed * 2 < len(row_texts):
        return None
    entry_texts: List[str] = []
    keys: List[Optional[str]] = []
    spans: List[List[int]] = []
    for i, t in enumerate(row_texts):
        m = _TOC_KEY_RE.match(t)
        if m or not spans:
            entry_texts.append(t)
            keys.append(m.group(1) if m else None)
            spans.append([i, i + 1])
        else:
            entry_texts[-1] = f"{entry_texts[-1]} {t}"
            spans[-1][1] = i + 1
    return entry_texts, keys, spans


def _sorted_visual_rows(row_texts: List[str],
                        row_rects: List[Optional[pymupdf.Rect]]):
    """视觉行按 (y0, x0) 排序并校验可逐行写回性。

    PyMuPDF 按内容流顺序输出 line，与版面阅读顺序无关：折行条目的同视觉
    行碎片（不同字体的点线/尾缀，y0 差 > _SAME_ROW_Y_TOL 未被合并）可能
    排在相邻行之后，使 y0 序列非严格递增——修复前这会把整页目录误判为
    不可按行写回而降级整块流式重排（真实文档第 8/10/11 页即此形态，
    第 4 页碎片 y0 差 <1.0 被合并故正常）。排序恢复阅读顺序；排序后仍
    非严格递增（真正重叠布局）返回 None。

    Returns:
        None 或 (texts, rects) —— 排序后的新列表（不修改入参）。
    """
    if len(row_texts) < 2 or len(row_rects) != len(row_texts):
        return None
    if not all(r is not None and not r.is_empty and not r.is_infinite
               for r in row_rects):
        return None
    order = sorted(range(len(row_rects)),
                   key=lambda i: (row_rects[i].y0, row_rects[i].x0))
    texts = [row_texts[i] for i in order]
    rects = [row_rects[i] for i in order]
    ys = [r.y0 for r in rects]
    if not all(ys[i + 1] > ys[i] for i in range(len(ys) - 1)):
        return None
    return texts, rects


def _extract_block_features(block: dict):
    """从 get_text('dict') 的文本块聚合水印判定特征与既有样式。

    Returns: None 表示无有效文本；否则 dict(text, max_size, light_ratio,
             rotated_ratio, first_span_info)。
    """
    text_parts: List[str] = []
    row_texts: List[str] = []             # 视觉行文本（同 y 拆分行已合并）
    # 视觉行矩形（并集；bbox 无效为 None，整体降级整体写入）
    row_rects: List[Optional[pymupdf.Rect]] = []
    first_span_info: Optional[Dict[str, Any]] = None
    span_count = 0
    light_count = 0
    rotated_count = 0
    max_size = 0.0
    for line in block.get("lines", []):
        rotated = _line_is_rotated(line.get("dir", (1.0, 0.0)))
        line_text_parts: List[str] = []
        for span in line.get("spans", []):
            text = span.get("text", "")
            if not text:
                continue
            line_text_parts.append(text)
            span_count += 1
            if _span_is_light(span.get("color", 0)):
                light_count += 1
            if rotated:
                rotated_count += 1
            size = span.get("size", 0.0)
            if size > max_size:
                max_size = size
            if first_span_info is None:
                first_span_info = {"size": size, "color": span.get("color", 0)}
        if not line_text_parts:
            continue  # 纯空行不进文本，也不参与视觉行合并
        line_text = "".join(line_text_parts)
        text_parts.append(line_text)
        # 视觉行合并：容差内同 y 的相邻 line 是点线空隙/制表位/标签-值对
        # 拆出的同一视觉行，文本空格连接、矩形取并集；矩形跨全行，写回
        # 按行矩形排布即恢复目录逐条版式（不再整块重排堆积）。
        lb = line.get("bbox")
        lr = None
        if lb and len(lb) >= 4:
            lr_candidate = pymupdf.Rect(lb)
            if not lr_candidate.is_empty and not lr_candidate.is_infinite:
                lr = lr_candidate
        if (lr is not None and row_texts and row_rects
                and row_rects[-1] is not None
                and abs(lr.y0 - row_rects[-1].y0) < _SAME_ROW_Y_TOL):
            row_texts[-1] = f"{row_texts[-1]} {line_text}".strip()
            row_rects[-1] = row_rects[-1] | lr
        else:
            row_texts.append(line_text)
            row_rects.append(lr)
    block_text = "\n".join(text_parts).strip()
    if not block_text or span_count == 0:
        return None
    # 目录门控：视觉行呈编号条目形态时，送翻文本按条目（折行续行并入
    # 上一条目），写回按条目对齐；非目录块送翻文本保持视觉行形态。
    toc = _toc_entries(row_texts) if len(row_texts) >= 2 else None
    send_text = "\n".join(toc[0]) if toc else "\n".join(row_texts)
    return {
        "text": send_text,
        "max_size": max_size,
        "light_ratio": light_count / span_count,
        "rotated_ratio": rotated_count / span_count,
        "first_span_info": first_span_info,
        "row_texts": row_texts,
        "row_rects": row_rects,
    }


class PdfTranslator(BaseDocumentTranslator):
    """PDF 文档翻译器"""

    def translate(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: str,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
        watermark: Optional[WatermarkOptions] = None,
    ) -> dict:
        """
        翻译 PDF 文档，保留原格式。

        Args:
            output_mode: "mono" 擦除原文原位写入译文；
                         "bilingual" 原文页保留，其后插入译文页；
                         "bilingual_lr" 同页左右分栏（原文在左 / 译文在右）。
            watermark: 可选水印跳过选项；None 表示不启用水印逻辑（等价旧行为）。

        Returns:
            统计信息: {pages, text_blocks, total_translated, ...}
        """
        # M2: 用 try/finally 保证文档句柄在任何异常下都能关闭
        doc = pymupdf.open(file_path)
        try:
            return self._do_translate(
                doc, file_path, source_lang, target_lang, output_path,
                progress_callback, output_mode, watermark,
            )
        finally:
            doc.close()

    def _do_translate(
        self,
        doc: pymupdf.Document,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: str,
        progress_callback: Optional[ProgressCallback],
        output_mode: str = "mono",
        watermark: Optional[WatermarkOptions] = None,
    ) -> dict:
        # M4: 检查加密状态
        if doc.is_encrypted:
            raise ValueError(
                f"PDF 文档已加密，无法翻译：{file_path}。请先解除文档密码保护后再上传。"
            )

        segments: List[TranslationSegment] = []
        # 保存每个文本块的元数据，用于译后回写
        block_meta: List[Dict[str, Any]] = []

        if progress_callback:
            progress_callback("解析文档", 0, 1)

        total_blocks = 0

        # ==================== 第一遍：采集块特征 ====================
        collected = []      # (page_idx, block, block_rect, features)
        body_sizes = []     # 非旋转块的最大字号，用于求正文中位字号
        for page_idx in range(len(doc)):
            page = doc[page_idx]
            text_dict = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
            for block in text_dict.get("blocks", []):
                if block.get("type", 0) != 0:
                    continue
                feats = _extract_block_features(block)
                if feats is None:
                    continue
                block_bbox_raw = block.get("bbox")
                if not block_bbox_raw or len(block_bbox_raw) < 4:
                    continue
                block_rect = pymupdf.Rect(block_bbox_raw)
                if block_rect.is_empty or block_rect.is_infinite:
                    continue
                collected.append((page_idx, block, block_rect, feats))
                if feats["rotated_ratio"] < _WATERMARK_SPAN_RATIO:
                    body_sizes.append(feats["max_size"])

        if body_sizes:
            s = sorted(body_sizes)
            n = len(s)
            median_body_size = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0
        else:
            median_body_size = 12.0

        # ==================== 第二遍：判定水印 + 建段 ====================
        watermark_skipped = 0
        for page_idx, block, block_rect, feats in collected:
            block_text = feats["text"]
            is_wm = False
            if watermark is not None:
                if watermark.matches_keyword(block_text):
                    is_wm = True
                elif watermark.auto_detect and _is_watermark(
                    feats["max_size"], feats["light_ratio"],
                    feats["rotated_ratio"], median_body_size,
                ):
                    is_wm = True
            if is_wm:
                watermark_skipped += 1
                continue

            # N2 + N6: 对齐方式推断——仅对单行块启用居中/右对齐推断。
            # 多行块（段落）最常见的是两端对齐，其块 bbox 紧贴文本外沿，
            # 左右间隙都接近 0，若用首行间隙判断会误判为居中；
            # 首行缩进（中文常见）也会导致首行间隙偏移，产生误判（N6）。
            # 因此多行块一律保持默认左对齐，仅单行标题/页码类内容才做推断。
            block_align = pymupdf.TEXT_ALIGN_LEFT
            lines = block.get("lines", [])
            if len(lines) == 1:
                line_bbox = lines[0].get("bbox")
                if line_bbox:
                    left_gap = line_bbox[0] - block_rect.x0
                    right_gap = block_rect.x1 - line_bbox[2]
                    if abs(left_gap - right_gap) < 2:
                        block_align = pymupdf.TEXT_ALIGN_CENTER
                    elif right_gap < left_gap - 2:
                        block_align = pymupdf.TEXT_ALIGN_RIGHT

            # L1: 取第一个有效 span 的样式（字号/颜色）
            first_span_info = feats["first_span_info"]
            font_size = first_span_info["size"] if first_span_info else 12.0
            font_color = (
                self._int_to_rgb(first_span_info["color"])
                if first_span_info else (0, 0, 0)
            )

            # 多行块采集视觉行矩形：译文行数与视觉行一致时逐行写回各行
            # 原位置（目录/列表类单块多行，防止整段重排堆积、行距错位）。
            # 视觉行已在特征提取时合并同 y 拆分行（点线空隙/制表位/标签-
            # 值对）；再按 (y0, x0) 排序恢复阅读顺序（内容流可能乱序发射），
            # 排序后校验 y0 严格递增，防重叠布局误判。
            line_rects = None
            feats_rows = feats.get("row_texts") or []
            feats_row_rects = feats.get("row_rects") or []
            sorted_rows = _sorted_visual_rows(feats_rows, feats_row_rects)
            if sorted_rows is not None:
                feats_rows, feats_row_rects = sorted_rows
                line_rects = feats_row_rects

            meta = {
                "page_idx": page_idx,
                "bbox": block_rect,
                "font_size": font_size,
                "color": font_color,
                "align": block_align,
                "orig_text": block_text,
                "line_rects": line_rects,
                "row_texts": feats_rows if line_rects is not None else None,
            }
            block_meta.append(meta)
            meta_idx = len(block_meta) - 1

            # 目录条目化：编号条目形态（_toc_entries 门控通过）且视觉行
            # 矩形有效时，每条目独立成一个翻译段。真实 LLM 对整块长目录
            # （几十行带点线/页码）的返回行结构不可控——合并标题行、丢
            # 编号、点线折叠成碎片行，整块送翻后 key 序列失配必然降级为
            # 整块流式重排堆积；单条短文本返回稳定（页眉标签-值对已验证），
            # 逐条目送翻 + 按条目 rect 写回可免疫 LLM 行数/结构波动。
            toc = None
            if line_rects is not None and len(line_rects) >= 2:
                toc = _toc_entries(feats_rows)
            if toc is not None:
                entry_texts, _keys, spans = toc
                min_line_h = font_size * _TIGHT_RECT_LINE_FACTOR
                entry_rects = []
                rects_ok = True
                for r0, r1 in spans:
                    top = line_rects[r0].y0
                    bottom = line_rects[r1 - 1].y1
                    # 行高不足一行时向下扩展，封顶下一条目首行顶端
                    if bottom - top < min_line_h:
                        limit = (line_rects[r1].y0 - 0.5
                                 if r1 < len(line_rects)
                                 else top + min_line_h * 1.5)
                        bottom = min(top + min_line_h, limit)
                    if bottom <= top:
                        rects_ok = False
                        break
                    x0 = min(line_rects[j].x0 for j in range(r0, r1))
                    x1 = max(line_rects[j].x1 for j in range(r0, r1))
                    entry_rects.append(pymupdf.Rect(x0, top, x1, bottom))
                if rects_ok and entry_rects:
                    meta["toc_entries"] = {
                        "rects": entry_rects,
                        "translations": [None] * len(entry_texts),
                    }
                    meta["translated_text"] = ""  # 由条目 setter 累积填充
                    for ei, etext in enumerate(entry_texts):
                        seg = TranslationSegment(
                            text=etext,
                            setter=lambda tr, idx=meta_idx, e=ei:
                                self._store_entry_translation(
                                    block_meta, idx, e, tr),
                        )
                        segments.append(seg)
                        total_blocks += 1
                    continue

            seg = TranslationSegment(
                text=block_text,
                setter=lambda translated, idx=meta_idx: self._store_translation(
                    block_meta, idx, translated
                ),
            )
            segments.append(seg)
            total_blocks += 1

        logger.info(
            f"PDF 文档解析完成: {len(doc)} 页, {total_blocks} 个文本块, "
            f"跳过水印 {watermark_skipped} 处"
        )

        # 扫描版 PDF 检测：全文无文本层时给出明确指引，避免“翻译成功但内容没变”的困惑
        if not collected:
            raise ValueError(
                "未检测到任何可翻译文本。该 PDF 可能是扫描件/图片型 PDF（无文本层），"
                "请先用 OCR 工具（如 Adobe Acrobat、WPS）将其转换为可选中文字的 PDF 后重试，"
                "或直接翻译对应的 Word/PPT 源文档。"
            )
        if total_blocks == 0:
            raise EmptyDocumentError("文档内容均为水印，无可翻译正文。")

        if progress_callback:
            progress_callback("解析文档", 1, 1)

        # 批量翻译
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )

        # 图片文字环节（增强项）：OCR + 批量翻译；失败自动降级为跳过。
        # 契约：图片环节任何异常都不得影响正文翻译，故整体兜底降级为空。
        try:
            image_units, image_scanned = self._prepare_image_units(
                doc, source_lang, progress_callback
            )
        except Exception as e:
            logger.warning(f"图片文字环节整体跳过（降级为不翻译图片）: {e}")
            image_units, image_scanned = [], 0
        if image_units:
            img_segments = []
            for unit in image_units:
                for li, ln in enumerate(unit["lines"]):
                    seg = TranslationSegment(
                        text=ln["text"],
                        setter=lambda tr, u=unit, i=li: u["lines"][i].__setitem__(
                            "translated", tr),
                    )
                    img_segments.append(seg)
            self._collect_and_translate(
                img_segments, source_lang, target_lang,
                progress_callback, "翻译图片文字",
                watermark=watermark,
            )

            # 疑似漏翻守卫：译文为空或与原文相同的图片行，单批重试一次。
            # 背景：LLM 批量波动可能对个别行（如德语长复合词标题）返回原文，
            # 叠写层会因「译文==原文」跳过该行，表现为漏翻；重试一次可显著
            # 降低该现象。重试失败或仍返回原文则维持跳过，绝不影响正文翻译。
            suspicious = []
            for unit in image_units:
                for li, ln in enumerate(unit["lines"]):
                    orig = ln["text"].strip()
                    trans = str(ln.get("translated", "")).strip()
                    if orig and (not trans or trans == orig):
                        suspicious.append((unit, li))
            if suspicious:
                try:
                    retry_texts = [u["lines"][i]["text"] for u, i in suspicious]
                    retry_out = self.engine._translate_batch_with_retry(
                        retry_texts, source_lang, target_lang) or []
                    for (u, i), rt in zip(suspicious, retry_out):
                        rt = str(rt or "").strip()
                        if rt and rt != u["lines"][i]["text"].strip():
                            u["lines"][i]["translated"] = rt
                except Exception as e:
                    logger.warning(f"图片行漏翻重试失败（维持跳过）: {e}")

        # 回写翻译到 PDF，并收集写入统计
        page_count = len(doc)
        if output_mode == "bilingual_lr":
            write_stats = self._apply_bilingual_lr(
                doc, block_meta, output_path, image_units)
        else:
            write_stats = self._apply_translations(
                doc, block_meta, output_mode, image_units)
            doc.save(output_path, garbage=4, deflate=True)

        return {
            "pages": page_count,
            "text_blocks": total_blocks,
            "total_translated": translated["translated"],
            "total_segments": total_blocks,
            "watermark_skipped_blocks": watermark_skipped,
            "written_blocks": write_stats["written"],
            "overflow_blocks": write_stats["overflow"],
            "skipped_empty_blocks": write_stats["skipped_empty"],
            "bilingual_fallback_blocks": write_stats.get("bilingual_fallback", 0),
            "glossary_total": translated["glossary_total"],
            "glossary_used": translated["glossary_used"],
            "glossary_mismatches": translated["glossary_mismatches"],
            "image_scanned": image_scanned,
            "image_with_text": len(image_units),
            "image_lines_translated": write_stats.get("image_lines", 0),
        }

    def _store_translation(
        self, block_meta: list, idx: int, translated_text: str
    ):
        """存储翻译结果到元数据（setter 回调）"""
        if idx < len(block_meta):
            block_meta[idx]["translated_text"] = translated_text

    def _store_entry_translation(
        self, block_meta: list, idx: int, entry_idx: int, translated: str
    ) -> None:
        """目录条目化块的单条目译文落盘，并累积整块 translated_text。

        mono/bilingual 的入口过滤与统计均以整块 translated_text 为准：
        全部条目为空时该字段为空 → 块被跳过、原文保留；部分条目为空时
        仍为非空 → 整块进入写回，空条目处跳过（mono 已擦除该处留空）。
        """
        if idx >= len(block_meta):
            return
        meta = block_meta[idx]
        entries = meta.get("toc_entries")
        if (entries is None
                or not 0 <= entry_idx < len(entries["translations"])):
            return
        entries["translations"][entry_idx] = translated
        meta["translated_text"] = "\n".join(
            str(t).strip()
            for t in entries["translations"] if str(t or "").strip()
        )

    def _apply_translations(
        self, doc: pymupdf.Document, block_meta: list, output_mode: str = "mono",
        image_units=None,
    ) -> dict:
        """将翻译结果应用到 PDF 文档。

        Args:
            output_mode: "mono" 擦除原文原位写入译文；
                         "bilingual" 原文页保留，其后插入译文页。
                         （bilingual_lr 由 _apply_bilingual_lr 处理，不走本方法）

        Returns:
            {"written": 完整写入块数, "overflow": 部分写入（截断）块数,
             "skipped_empty": 译文为空保留原文的块数,
             "bilingual_fallback": 双语模式下退化为替换模式的块数}
        """
        written = 0
        overflow_count = 0
        skipped_empty = 0
        bilingual_fallback = 0
        image_lines = 0

        # 按页分组处理
        pages_to_process: Dict[int, list] = {}
        for meta in block_meta:
            translated = meta.get("translated_text", "")
            if "translated_text" in meta and not str(translated).strip():
                # 译文为空：跳过该块（不擦除、不写入），保留原文。
                # 若继续执行 redaction 再写入空文本，该区域内容将彻底消失。
                skipped_empty += 1
                logger.warning(
                    f"页 {meta['page_idx'] + 1} bbox={meta['bbox']}: 译文为空，保留原文不擦除"
                )
                continue
            if "translated_text" not in meta:
                continue
            page_idx = meta["page_idx"]
            if page_idx not in pages_to_process:
                pages_to_process[page_idx] = []
            pages_to_process[page_idx].append(meta)

        if output_mode == "bilingual":
            # 插入译文页方案：原文页完全不动，每页后插入一页同尺寸空白页写译文。
            # 从最后一页向前处理，避免插入页导致索引偏移。
            # 页集合并入「只有图片、无矢量文字块」的页，保证纯图片页也有译文页。
            image_pages = {
                pidx for u in (image_units or []) for pidx, _ in u["occ"]}
            all_pages = set(pages_to_process.keys()) | image_pages
            for page_idx in sorted(all_pages, reverse=True):
                metas = pages_to_process.get(page_idx, [])
                # 过滤掉无译文 / 等同原文的块（疑似上游翻译丢失）
                valid_metas = [
                    m for m in metas
                    if str(m.get("translated_text", "")).strip()
                    and str(m.get("translated_text", "")).strip()
                        != str(m.get("orig_text", "")).strip()
                ]
                units_here = list(
                    self._units_on_page(image_units or [], page_idx))
                if not valid_metas and not units_here:
                    continue
                w, o, fb, iw = self._apply_bilingual_page(
                    doc, page_idx, valid_metas, units_here)
                written += w
                overflow_count += o
                bilingual_fallback += fb
                image_lines += iw
            return {
                "written": written,
                "overflow": overflow_count,
                "skipped_empty": skipped_empty,
                "bilingual_fallback": bilingual_fallback,
                "image_lines": image_lines,
            }

        # ---- mono 路径：擦除原文原位写入译文 ----
        for page_idx, metas in pages_to_process.items():
            page = doc[page_idx]

            # 第一步：为每个文本块添加 redaction 注释
            # H2: 显式传入 images=0, graphics=0，仅擦除文字，不破坏图片和矢量图形
            # M3: 用背景检测色作为填充色，降低深色背景下的白块问题
            for meta in metas:
                rect = meta["bbox"]
                fill_color = self._detect_bg_color(page, rect)
                page.add_redact_annot(rect, fill=fill_color)

            # 第二步：一次性应用所有 redaction（仅擦除文字）
            page.apply_redactions(images=0, graphics=0)

            # 第三步：写入所有翻译文本
            for meta in metas:
                translated = meta["translated_text"]

                try:
                    fit_size, overflow_text = self._write_meta_translation(
                        page, meta, translated
                    )
                    if overflow_text:
                        overflow_count += 1
                        logger.warning(
                            f"页 {page_idx + 1} bbox={meta['bbox']}: 区域过小，译文在字号 "
                            f"{fit_size:.1f}pt 下仅写入部分内容（丢失 {len(overflow_text)} 字符），"
                            f"译文长度={len(translated)}"
                        )
                    else:
                        written += 1
                except Exception as e:
                    overflow_count += 1
                    logger.warning(f"写入翻译文本失败 (页 {page_idx + 1} bbox={rect}): {e}")

            # 图片文字：原位 覆盖+叠写（正文写入完成后执行）
            for unit, bbox in self._units_on_page(image_units or [], page_idx):
                try:
                    image_lines += self._apply_image_overlay(page, unit, bbox)
                except Exception as e:
                    logger.warning(
                        f"页 {page_idx + 1} 图片叠写失败 xref={unit['xref']}: {e}")

        # 纯图片页（无矢量文字块）不在 pages_to_process，补跑图片叠写
        image_pages = {
            pidx for u in (image_units or []) for pidx, _ in u["occ"]}
        for page_idx in sorted(image_pages - set(pages_to_process)):
            page = doc[page_idx]
            for unit, bbox in self._units_on_page(image_units, page_idx):
                try:
                    image_lines += self._apply_image_overlay(page, unit, bbox)
                except Exception as e:
                    logger.warning(
                        f"页 {page_idx + 1} 图片叠写失败 xref={unit['xref']}: {e}")

        return {
            "written": written,
            "overflow": overflow_count,
            "skipped_empty": skipped_empty,
            "bilingual_fallback": bilingual_fallback,
            "image_lines": image_lines,
        }

    def _apply_bilingual_page(
        self, doc: pymupdf.Document, page_idx: int, metas: List[Dict[str, Any]],
        page_unit_pairs=None,
    ) -> Tuple[int, int, int, int]:
        """双语对照模式（插入译文页）：原文页完全不动，在其后插入一页
        同尺寸空白页，将各文本块的译文按原排版位置（bbox / 字号 / 对齐 / 颜色）写入。

        译文页是空白页，有充足空间，无需挤压字号或检测间隙。
        译文过长时由 _write_translation 的字号自适应缩小链处理。

        Args:
            page_unit_pairs: 本页的 (unit, bbox) 列表；译文页先 insert_image
                放置图片，再叠写图内译文行。

        Returns:
            (written, overflow_count, fallback_count, image_written) —
            完整写入块数, 部分写入（截断）块数, 退化为替换模式的块数（新方案始终为 0）,
            图内译文写入行数
        """
        written = 0
        overflow_count = 0
        fallback_count = 0

        original_page = doc[page_idx]
        # 在原文页后插入一页同尺寸空白页作为译文页
        new_page = doc.new_page(
            pno=page_idx + 1,
            width=original_page.rect.width,
            height=original_page.rect.height,
        )
        logger.info(
            f"页 {page_idx + 1}: 插入译文页（{len(metas)} 个文本块）"
        )

        # 译文页为空白页：先复制原页矢量图形（表格框线等），沉到译文
        # 文字层之下；失败仅警告，不影响译文写入。doc.new_page 插入后
        # 旧 page 对象可能失效，故重新获取原文页。
        self._copy_page_vector_graphics(doc[page_idx], new_page)

        for meta in metas:
            translated = str(meta.get("translated_text", "")).strip()
            if not translated:
                continue
            rect = meta["bbox"]
            # 译文页为空白页：紧 bbox 单行块向下扩展一行，保留原字号写入
            rect = self._expand_tight_rect(rect, meta["font_size"])
            try:
                fit_size, overflow_text = self._write_meta_translation(
                    new_page, meta, translated, rect=rect
                )
                if overflow_text:
                    overflow_count += 1
                    logger.warning(
                        f"页 {page_idx + 1}(译文) bbox={rect}: 译文在字号 "
                        f"{fit_size:.1f}pt 下仅写入部分内容"
                        f"（丢失 {len(overflow_text)} 字符）"
                    )
                else:
                    written += 1
            except Exception as e:
                overflow_count += 1
                logger.warning(
                    f"写入译文失败 (页 {page_idx + 1} 译文页 bbox={rect}): {e}"
                )

        # 图片文字：译文页先放置图片，再覆盖+叠写图内译文行
        image_written = 0
        for unit, bbox in (page_unit_pairs or []):
            try:
                pix = self._open_unit_pixmap(doc, unit)
                # overlay=False：插图沉到文字层之下，不遮挡先写的正文译文
                # （译文页先按 bbox 写正文译文，后插图；图纸页图片 bbox 常与
                # 正文译文行重叠，插图在最上层会盖住译文——同 lr 模式）
                new_page.insert_image(bbox, pixmap=pix, overlay=False)
                del pix
                image_written += self._apply_image_overlay(new_page, unit, bbox)
            except Exception as e:
                logger.warning(
                    f"页 {page_idx + 1} 译文页图片插入/叠写失败 "
                    f"xref={unit['xref']}: {e}")

        return written, overflow_count, fallback_count, image_written

    def _apply_bilingual_lr(
        self, doc: pymupdf.Document, block_meta: list, output_path: str,
        image_units=None,
    ) -> dict:
        """左右分栏双语：新建输出文档，每页宽度为原页的 2 倍。

        左半页用 show_pdf_page 矢量复制原文整页（文字层、图片、矢量图形
        全部保留）；右半页按原排版位置（bbox 水平偏移一个页宽）写入译文，
        字号 / 对齐 / 颜色沿用原文；中缝绘制灰色分隔线便于对照。

        输出页数与原文档一一对应，由本方法内部保存到 output_path。

        Returns:
            {"written": 完整写入块数, "overflow": 部分写入（截断）块数,
             "skipped_empty": 译文为空而跳过的块数, "bilingual_fallback": 0}
        """
        written = 0
        overflow_count = 0
        skipped_empty = 0
        image_lines = 0

        # 按页分组（跳过无译文 / 空白译文的块）
        pages_to_process: Dict[int, list] = {}
        for meta in block_meta:
            if "translated_text" not in meta:
                continue
            if not str(meta.get("translated_text", "")).strip():
                skipped_empty += 1
                logger.warning(
                    f"页 {meta['page_idx'] + 1} bbox={meta['bbox']}: "
                    f"译文为空，左右分栏跳过写入"
                )
                continue
            pages_to_process.setdefault(meta["page_idx"], []).append(meta)

        out = pymupdf.open()
        try:
            for page_idx in range(len(doc)):
                src_page = doc[page_idx]
                page_w = src_page.rect.width
                page_h = src_page.rect.height
                # 新页宽度翻倍：左半原文 / 右半译文
                new_page = out.new_page(width=page_w * 2, height=page_h)
                # 左半页：矢量复制原文整页（不缩放，文字/图片/矢量全部保留）
                new_page.show_pdf_page(
                    pymupdf.Rect(0, 0, page_w, page_h), doc, page_idx
                )
                # 中缝分隔线
                new_page.draw_line(
                    pymupdf.Point(page_w, 0),
                    pymupdf.Point(page_w, page_h),
                    color=(0.75, 0.75, 0.75),
                    width=0.5,
                )
                # 右半页为空白页：先复制原页矢量图形（表格框线等），
                # 沉到译文文字层之下；失败仅警告，不影响译文写入
                self._copy_page_vector_graphics(src_page, new_page,
                                                offset_x=page_w)
                for meta in pages_to_process.get(page_idx, []):
                    # 紧 bbox 单行块向下扩展一行（原页坐标，偏移在写入时统一加）
                    rect = self._expand_tight_rect(
                        meta["bbox"], meta["font_size"])
                    try:
                        fit_size, overflow_text = \
                            self._write_meta_translation(
                                new_page, meta,
                                str(meta["translated_text"]).strip(),
                                rect=rect, offset_x=page_w,
                            )
                        if overflow_text:
                            overflow_count += 1
                            logger.warning(
                                f"页 {page_idx + 1}(右栏) bbox={rect}: 译文在字号 "
                                f"{fit_size:.1f}pt 下仅写入部分内容"
                                f"（丢失 {len(overflow_text)} 字符）"
                            )
                        else:
                            written += 1
                    except Exception as e:
                        overflow_count += 1
                        logger.warning(
                            f"写入译文失败 (页 {page_idx + 1} 右栏 bbox={rect}): {e}"
                        )
                # 图片文字：右半页先放置图片（bbox 水平偏移一个页宽），
                # 再叠写图内译文行（_apply_image_overlay 内部用 offset_x 自行偏移）
                for unit, bbox in self._units_on_page(
                        image_units or [], page_idx):
                    try:
                        right_rect = pymupdf.Rect(
                            bbox.x0 + page_w, bbox.y0,
                            bbox.x1 + page_w, bbox.y1)
                        pix = self._open_unit_pixmap(doc, unit)
                        # overlay=False：插图沉到文字层之下，不遮挡正文译文
                        # （正文译文先写，图片 bbox 可能与译文行重叠——图纸页常见
                        # 文字浮于图上的排版，后插的图若在最上层会盖住译文）
                        new_page.insert_image(right_rect, pixmap=pix, overlay=False)
                        del pix
                        image_lines += self._apply_image_overlay(
                            new_page, unit, bbox, offset_x=page_w)
                    except Exception as e:
                        logger.warning(
                            f"页 {page_idx + 1} 右半页图片插入/叠写失败 "
                            f"xref={unit['xref']}: {e}")
            out.save(output_path, garbage=4, deflate=True)
        finally:
            out.close()

        logger.info(
            f"左右分栏双语输出完成: {len(doc)} 页, 写入 {written} 块, "
            f"截断 {overflow_count} 块, 跳过 {skipped_empty} 块"
        )
        return {
            "written": written,
            "overflow": overflow_count,
            "skipped_empty": skipped_empty,
            "bilingual_fallback": 0,
            "image_lines": image_lines,
        }

    def _write_translation(
        self,
        page: pymupdf.Page,
        rect: pymupdf.Rect,
        text: str,
        original_size: float,
        align: int,
        color: tuple,
    ) -> Tuple[float, str]:
        """
        选定字号并将译文写入 rect，返回 (最终字号, 未写入的溢出文本)。

        根因修复：旧实现探测用 fill_textbox、写入用 insert_textbox，
        两个 API 行高口径不同（约 1.32×字号 vs 1.57×字号），临界块
        “探测通过但写入失败”；而 insert_textbox 放不下时完全不写入，
        导致译文整块丢失。本方法探测与写入统一使用 fill_textbox，
        保证探测通过后写入必定成功。

        降级链：
          1. 估算上界字号 → fill_textbox 实测，能放下则直接写入；
          2. 否则在 [_MIN_FIT_FONTSIZE, 上界] 内二分找最大可容纳字号写入；
          3. 下限字号仍放不下 → 按下限字号部分写入（fill_textbox 会写入
             能容纳的行），返回溢出文本供上层统计。
        """
        # 快速估算上界（解析式，零成本）
        estimated = self._estimate_fontsize(text, original_size, rect)
        upper = min(original_size, estimated)  # N1: 上界不超过原始字号

        # 1. 快速路径：上界字号实测能放下，直接写入。
        #    rect 高度不足一行时 fill_textbox 直接抛异常（紧 bbox 单行块），
        #    探测须把排版异常视为“放不下”送入降级链，否则异常穿透本方法，
        #    调用方 except 后整块丢弃＝漏译。
        ov_upper = self._probe_overflow(page, rect, text, upper, align)
        if ov_upper is not None and not ov_upper:
            self._fill_block(page, rect, text, upper, align, color=color)
            return upper, ""

        # 2. 下限字号也放不下 → 直接降级为部分写入
        ov_min = self._probe_overflow(page, rect, text, _MIN_FIT_FONTSIZE, align)
        if ov_min is None:
            # 下限字号仍排版异常（框高不足下限一行）：无法写入，整块计溢出
            return _MIN_FIT_FONTSIZE, text
        if ov_min:
            overflow = self._fill_block(
                page, rect, text, _MIN_FIT_FONTSIZE, align, color=color
            )
            return _MIN_FIT_FONTSIZE, overflow

        # 3. 二分搜索 [_MIN_FIT_FONTSIZE, upper] 内的最大可容纳字号
        #    （lo 保持可行，hi 不可行，收敛后 lo 即最优）
        lo, hi = _MIN_FIT_FONTSIZE, upper
        for _ in range(8):  # 精度约 0.4%
            mid = (lo + hi) / 2.0
            ov = self._probe_overflow(page, rect, text, mid, align)
            if ov is None or ov:
                hi = mid  # mid 放不下（含排版异常）
            else:
                lo = mid  # mid 能放下

        # lo 是二分收敛后的最大可行字号，用它写入（与探测同一 API，必定成功）
        overflow = self._fill_block(page, rect, text, lo, align, color=color)
        return lo, overflow

    def _write_meta_translation(
        self,
        page: pymupdf.Page,
        meta: Dict[str, Any],
        translated: str,
        rect: Optional[pymupdf.Rect] = None,
        offset_x: float = 0.0,
    ) -> Tuple[float, str]:
        """按 meta 版式写入译文：多行块译文行数与原文一致时逐行写回原位置。

        目录/列表类内容常被提取为单块多行（如 Word 目录域导出 PDF），
        整段译文若重新排入块 bbox，行距按译文重算，文字会堆积在块顶部
        （用户反馈：目录翻译后全部堆在一起、与原文行位置错位）。LLM 对
        编号目录逐行对应返回译文时，逐行写回各行原位置，行距与缩进同
        原版式；目录折行使译文行数少于视觉行时，按编号条目对齐写回
        （源/译文双侧 key 序列一致才生效）；行数不一致或非多行块时
        降级整体写入（既有行为）。

        Args:
            rect: 整体写入用的块矩形（调用方可能已做紧 bbox 扩展）；
                  None 时取 meta["bbox"]。
            offset_x: 译文页相对原页的水平偏移（左右分栏 = 页宽）。

        Returns:
            (最终字号, 未写入的溢出文本) —— 语义同 _write_translation。
        """
        text = str(translated).strip()
        rows = [r.strip() for r in text.split("\n")] if text else []
        # 目录条目化：送翻即逐条目（每段一条短文本，LLM 返回稳定），
        # 译文与条目 rect 一一对应写回，不依赖 LLM 行数/结构；空译文
        # 条目跳过（整块入口过滤已保证至少一条非空）。
        toc = meta.get("toc_entries")
        if toc:
            sizes: List[float] = []
            overflows: List[str] = []
            for r, tr in zip(toc["rects"], toc["translations"]):
                entry_text = str(tr or "").strip()
                if not entry_text:
                    continue
                entry_rect = pymupdf.Rect(
                    r.x0 + offset_x, r.y0, r.x1 + offset_x, r.y1)
                fit, overflow = self._write_translation(
                    page, entry_rect, entry_text, meta["font_size"],
                    pymupdf.TEXT_ALIGN_LEFT, meta["color"])
                sizes.append(fit)
                if overflow:
                    overflows.append(overflow)
            if not sizes:
                return meta["font_size"], ""
            return min(sizes), "\n".join(overflows)
        line_rects = meta.get("line_rects")
        if (line_rects and len(line_rects) > 1
                and len(rows) == len(line_rects)
                and all(rows)):
            font_size = meta["font_size"]
            min_line_h = font_size * _TIGHT_RECT_LINE_FACTOR
            overflows = []
            sizes = []
            for i, row in enumerate(rows):
                r = line_rects[i]
                top, bottom = r.y0, r.y1
                # 行高不足一行时向下扩展，封顶下一行顶端避免叠行
                if bottom - top < min_line_h:
                    limit = (line_rects[i + 1].y0 - 0.5
                             if i + 1 < len(line_rects)
                             else top + min_line_h * 1.5)
                    bottom = min(top + min_line_h, limit)
                row_rect = pymupdf.Rect(
                    r.x0 + offset_x, top, r.x1 + offset_x, bottom)
                fit, overflow = self._write_translation(
                    page, row_rect, row, font_size,
                    pymupdf.TEXT_ALIGN_LEFT, meta["color"])
                sizes.append(fit)
                if overflow:
                    overflows.append(overflow)
            return min(sizes), "\n".join(overflows)
        # 目录条目对齐：源视觉行与译文行均呈编号条目形态、且 key 序列
        # 完全一致时，按条目写回（折行条目矩形覆盖其全部视觉行）；key
        # 不一致或门控不通过则 fallthrough 整体写入，不错位、不 crash。
        row_texts = meta.get("row_texts")
        if row_texts and line_rects and len(row_texts) == len(line_rects):
            src_toc = _toc_entries(row_texts)
            dst_toc = _toc_entries(rows)
            if (src_toc and dst_toc
                    and src_toc[1] == dst_toc[1]
                    and len(src_toc[0]) == len(dst_toc[0])
                    and all(dst_toc[0])):
                font_size = meta["font_size"]
                min_line_h = font_size * _TIGHT_RECT_LINE_FACTOR
                overflows = []
                sizes = []
                for i, entry in enumerate(dst_toc[0]):
                    r0, r1 = src_toc[2][i]
                    top = line_rects[r0].y0
                    bottom = line_rects[r1 - 1].y1
                    # 行高不足一行时向下扩展，封顶下一条目首行顶端
                    if bottom - top < min_line_h:
                        limit = (line_rects[r1].y0 - 0.5
                                 if r1 < len(line_rects)
                                 else top + min_line_h * 1.5)
                        bottom = min(top + min_line_h, limit)
                    x0 = min(line_rects[j].x0 for j in range(r0, r1))
                    x1 = max(line_rects[j].x1 for j in range(r0, r1))
                    entry_rect = pymupdf.Rect(
                        x0 + offset_x, top, x1 + offset_x, bottom)
                    fit, overflow = self._write_translation(
                        page, entry_rect, entry, font_size,
                        pymupdf.TEXT_ALIGN_LEFT, meta["color"])
                    sizes.append(fit)
                    if overflow:
                        overflows.append(overflow)
                return min(sizes), "\n".join(overflows)
        base = rect if rect is not None else meta["bbox"]
        shifted = pymupdf.Rect(base.x0 + offset_x, base.y0,
                               base.x1 + offset_x, base.y1)
        return self._write_translation(
            page, shifted, text, meta["font_size"],
            meta.get("align", pymupdf.TEXT_ALIGN_LEFT), meta["color"])

    def _probe_overflow(
        self,
        page: pymupdf.Page,
        rect: pymupdf.Rect,
        text: str,
        fontsize: float,
        align: int,
    ) -> Optional[str]:
        """纯探测排版：返回溢出文本（空串＝完全容纳）；
        fill_textbox 抛排版异常（如 rect 高度不足一行）时返回 None。

        降级链凭此区分“放不下”与“排版异常”，避免异常穿透降级链
        导致整块译文丢失。
        """
        try:
            return self._fill_block(page, rect, text, fontsize, align)
        except ValueError:
            return None

    def _prepare_image_units(
        self, doc: pymupdf.Document, source_lang: str,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """收集全文档含可翻译文字的内嵌光栅图（按 xref 去重，OCR 一次）。

        Returns:
            (units, scanned) — units 每项:
            {"xref", "size": (w, h), "occ": [(page_idx, bbox)],
             "lines": [{"text","x0","y0","x1","y1","translated"}]}
            scanned = 过过滤阈值的图片数。
            图片环节任何失败降级为跳过（空 units），绝不影响正文翻译。
        """
        from backend.converter.ocr import (
            ocr_image_lines, OcrError, _TESS_LANG, _DEFAULT_TESS_LANG,
        )
        tess_lang = _TESS_LANG.get((source_lang or "").lower(), _DEFAULT_TESS_LANG)

        occ: Dict[int, List[Tuple[int, "pymupdf.Rect"]]] = {}
        for page_idx, page in enumerate(doc):
            page_area = page.rect.width * page.rect.height
            try:
                infos = page.get_image_info(xrefs=True)
            except Exception as e:
                logger.warning(f"页 {page_idx + 1} 图片信息获取失败: {e}")
                continue
            for info in infos:
                xref = info.get("xref", 0)
                if not xref:
                    continue
                # F1: 仅处理轴对齐正向图片；旋转/镜像一期跳过
                transform = info.get("transform")
                if transform is not None:
                    if hasattr(transform, "a"):
                        a, b, c, d = transform.a, transform.b, transform.c, transform.d
                    else:
                        a, b, c, d = transform[0], transform[1], transform[2], transform[3]
                    if abs(b) >= 1e-6 or abs(c) >= 1e-6 or a <= 0 or d <= 0:
                        logger.info(
                            f"页 {page_idx + 1} 图片 xref={xref} 旋转/镜像，一期跳过图内翻译"
                        )
                        continue
                bbox = pymupdf.Rect(info["bbox"])
                if bbox.is_empty or bbox.is_infinite:
                    continue
                if (bbox.width * bbox.height < page_area * _IMAGE_MIN_AREA_RATIO
                        and min(bbox.width, bbox.height) < _IMAGE_MIN_SIDE_PT):
                    continue
                occ.setdefault(xref, []).append((page_idx, bbox))

        if not occ:
            return [], 0
        if progress_callback:
            progress_callback("识别图片文字", 0, len(occ))

        units = []
        for done, (xref, occurrences) in enumerate(occ.items()):
            try:
                pix = pymupdf.Pixmap(doc, xref)
                if pix.alpha:
                    pix = pymupdf.Pixmap(pix, 0)
                if pix.colorspace is None or pix.colorspace.name != "DeviceRGB":
                    pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                with tempfile.TemporaryDirectory() as tmp:
                    png = os.path.join(tmp, f"img_{xref}.png")
                    pix.save(png)
                    lines = ocr_image_lines(png, tess_lang)
            except OcrError as e:
                logger.warning(f"图片 xref={xref} OCR 跳过: {e}")
                lines = []
            except Exception as e:
                logger.warning(f"图片 xref={xref} 提取/识别失败，跳过: {e}")
                lines = []
            if progress_callback:
                progress_callback("识别图片文字", done + 1, len(occ))
            if not lines:
                continue
            # 预计算行背景色，之后释放 pix（不驻留内存）
            for ln in lines:
                ln["translated"] = ""
                ln["bg"] = self._ring_bg_color(pix, ln)
            units.append({
                "xref": xref,
                "size": (pix.width, pix.height),
                "occ": occurrences, "lines": lines,
            })
            del pix
        return units, len(occ)

    def _open_unit_pixmap(self, doc: pymupdf.Document, unit: Dict[str, Any]):
        """写入阶段按需重建 unit 的归一化 pixmap（避免全文档图片驻留内存）。"""
        pix = pymupdf.Pixmap(doc, unit["xref"])
        if pix.alpha:
            pix = pymupdf.Pixmap(pix, 0)
        if pix.colorspace is None or pix.colorspace.name != "DeviceRGB":
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        return pix

    @staticmethod
    def _units_on_page(image_units, page_idx):
        """yield 某页上的 (unit, bbox)。"""
        for unit in image_units:
            for pidx, bbox in unit["occ"]:
                if pidx == page_idx:
                    yield unit, bbox

    @staticmethod
    def _image_line_page_rect(bbox, pix_size, ln, offset_x=0.0):
        """行像素框 → 页面坐标矩形（等比映射+外扩+水平偏移）。"""
        pw, ph = pix_size
        if pw <= 0 or ph <= 0:
            return None
        sx = bbox.width / pw
        sy = bbox.height / ph
        rect = pymupdf.Rect(
            bbox.x0 + ln["x0"] * sx, bbox.y0 + ln["y0"] * sy,
            bbox.x0 + ln["x1"] * sx, bbox.y0 + ln["y1"] * sy,
        )
        rect = pymupdf.Rect(
            rect.x0 - _IMAGE_COVER_INFLATE + offset_x,
            rect.y0 - _IMAGE_COVER_INFLATE,
            rect.x1 + _IMAGE_COVER_INFLATE + offset_x,
            rect.y1 + _IMAGE_COVER_INFLATE,
        )
        return rect

    @staticmethod
    def _ring_bg_color(pix, ln) -> tuple:
        """行框边框环像素 RGB 中位数 → 覆盖填充色 (0~1)。"""
        if pix.n - pix.alpha < 3:
            return (1.0, 1.0, 1.0)
        x0 = max(0, min(ln["x0"], pix.width - 1))
        x1 = max(x0, min(ln["x1"], pix.width - 1))
        y0 = max(0, min(ln["y0"], pix.height - 1))
        y1 = max(y0, min(ln["y1"], pix.height - 1))
        if x1 <= x0 or y1 <= y0:
            return (1.0, 1.0, 1.0)
        samples = []
        for x in range(x0, x1 + 1):
            samples.append(pix.pixel(x, y0)[:3])
            samples.append(pix.pixel(x, y1)[:3])
        for y in range(y0, y1 + 1):
            samples.append(pix.pixel(x0, y)[:3])
            samples.append(pix.pixel(x1, y)[:3])
        med = tuple(
            sorted(c[i] for c in samples)[len(samples) // 2] for i in range(3)
        )
        return (med[0] / 255.0, med[1] / 255.0, med[2] / 255.0)

    def _apply_image_overlay(self, page, unit, bbox, offset_x=0.0) -> int:
        """在给定页面对一张图片的已译行做 覆盖+叠写，返回写入行数。

        两阶段：先逐行纯探测字号可行性（无副作用），再统一画全部覆盖矩形，
        最后统一写译文——避免第 i+1 行覆盖矩形裁掉第 i 行已写译文下沿。
        覆盖矩形裁剪回图片显示 bbox，防止色块涂出图片外；
        背景色取收集期预计算的 ln["bg"]；字号不可行仅弃该行（不盖不写）。
        """
        clip = pymupdf.Rect(
            bbox.x0 + offset_x, bbox.y0, bbox.x1 + offset_x, bbox.y1)
        planned = []
        for ln in unit["lines"]:
            translated = str(ln.get("translated", "")).strip()
            if not translated or translated == ln["text"].strip():
                continue
            rect = self._image_line_page_rect(bbox, unit["size"], ln, offset_x)
            if rect is None or rect.is_empty:
                continue
            rect = rect & clip
            if rect.is_empty:
                continue
            upper = min(_IMAGE_FONTSIZE_CAP, rect.height / 1.3)
            if upper < _MIN_FIT_FONTSIZE:
                continue
            try:
                size = self._probe_fit_size(
                    page, rect, translated, upper, pymupdf.TEXT_ALIGN_LEFT)
            except ValueError:
                size = None
            if size is None:
                logger.warning(f"图片行框过小，跳过写入: bbox={rect}")
                continue
            bg = ln.get("bg", (1.0, 1.0, 1.0))
            lum = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
            fg = (0, 0, 0) if lum > 0.5 else (1, 1, 1)
            planned.append((rect, size, translated, bg, fg))
        for rect, _s, _t, bg, _fg in planned:
            page.draw_rect(rect, color=None, fill=bg, width=0)
        written = 0
        for rect, size, translated, _bg, fg in planned:
            try:
                self._fill_block(
                    page, rect, translated, size,
                    pymupdf.TEXT_ALIGN_LEFT, color=fg)
            except ValueError as e:
                logger.warning(f"图片行写入失败: {e}")
                continue
            written += 1
        return written

    @staticmethod
    def _expand_tight_rect(rect: pymupdf.Rect, font_size: float) -> pymupdf.Rect:
        """空白页模式（双语插页/左右分栏）紧 bbox 向下扩展一行。

        单行块 bbox 高度≈字号时 fill_textbox 排不下一行直接抛异常；
        空白页无原文可遮挡，向下扩展一行既保留原字号又不改变顶端锚定
        的视觉位置；框高封顶一行，不会比扩展前多写入跨行内容。
        mono 模式不扩展（下方邻文未擦除，扩展会叠字）。
        """
        min_line_h = font_size * _TIGHT_RECT_LINE_FACTOR
        if rect.height >= min_line_h:
            return rect
        return pymupdf.Rect(rect.x0, rect.y0, rect.x1, rect.y0 + min_line_h)

    @staticmethod
    def _rgb_or_none(color):
        """仅接受 RGB 三元组；ICC/pattern 等色彩空间无法重放，降级丢弃。"""
        if isinstance(color, (tuple, list)) and len(color) == 3:
            return tuple(color)
        return None

    def _copy_page_vector_graphics(
        self, src_page: pymupdf.Page, dst_page: pymupdf.Page,
        offset_x: float = 0.0,
    ) -> int:
        """把 src_page 的矢量图形（表格框线、背景色块等）重放到 dst_page。

        双语译文页为空白页：译文文字/图片按原排版位置写入，但原页的
        矢量绘图不随版式复制会让译文页丢失表格框线（用户反馈）。本方法
        用 get_drawings 提取基本图元（line/rect/curve/quad），坐标按
        offset_x 水平偏移后重放，overlay=False 沉到译文文字层之下，
        版式顺序等价于原页"先画线后写字"。

        降级原则：单条 drawing 重放失败仅记警告跳过；渐变/pattern 等
        无法表达的填充降级丢弃，绝不影响正文译文写入。

        Returns:
            重放成功的 drawing 数。
        """
        try:
            drawings = src_page.get_drawings()
        except Exception as e:
            logger.warning(f"提取原页矢量图形失败，译文页不复制框线: {e}")
            return 0
        copied = 0
        for d in drawings:
            try:
                color = self._rgb_or_none(d.get("color"))
                fill = self._rgb_or_none(d.get("fill"))
                if color is None and fill is None:
                    continue  # 无描边无填充（或色彩空间不可重放），跳过
                dashes = d.get("dashes")
                if not dashes or dashes == "None":
                    dashes = None
                so = d.get("stroke_opacity")
                fo = d.get("fill_opacity")
                # draw_line 不接受 fill 参数（新版 pymupdf 会抛 TypeError），
                # 故 fill 只传给面状图元（rect/quad/curve）
                common = dict(
                    color=color,
                    width=d.get("width") or 0,
                    dashes=dashes,
                    stroke_opacity=so if so is not None else 1,
                    fill_opacity=fo if fo is not None else 1,
                    overlay=False,  # 沉到译文文字层之下
                )
                for item in d["items"]:
                    op = item[0]
                    if op == "l":
                        dst_page.draw_line(
                            item[1] + (offset_x, 0), item[2] + (offset_x, 0),
                            **common)
                    elif op == "re":
                        r = item[1]
                        dst_page.draw_rect(
                            pymupdf.Rect(r.x0 + offset_x, r.y0,
                                         r.x1 + offset_x, r.y1),
                            fill=fill, **common)
                    elif op == "c":
                        dst_page.draw_curve(
                            item[1] + (offset_x, 0), item[2] + (offset_x, 0),
                            item[3] + (offset_x, 0), item[4] + (offset_x, 0),
                            fill=fill, **common)
                    elif op == "qu":
                        q = item[1]
                        dst_page.draw_quad(
                            pymupdf.Quad(
                                q.ul + (offset_x, 0), q.ur + (offset_x, 0),
                                q.ll + (offset_x, 0), q.lr + (offset_x, 0)),
                            fill=fill, **common)
                    else:
                        continue  # 未知图元跳过
                copied += 1
            except Exception as e:
                logger.warning(f"重放矢量图形失败（已跳过该图形）: {e}")
        return copied

    def _probe_fit_size(
        self,
        page: pymupdf.Page,
        rect: pymupdf.Rect,
        text: str,
        upper: float,
        align: int,
    ) -> Optional[float]:
        """探测 rect 能完整容纳 text 的最大字号（纯排版，不写入页面）。

        双语页内统一字号的前置探测：为每个间隙块返回"容纳能力"
        （最大可容纳字号），供页内取最小值统一。

        与 _write_translation 的降级链同口径：
          1. 上界字号实测能放下 → 直接返回上界；
          2. 下限字号也放不下 → 返回 None（极端块，调用方按下限部分写入）；
          3. 否则二分 [_MIN_FIT_FONTSIZE, 上界] 找最大可容纳字号。
        """
        # 1. 快速路径：上界字号能放下
        if not self._fill_block(page, rect, text, upper, align):
            return upper

        # 2. 下限字号也放不下 → 极端块
        if self._fill_block(page, rect, text, _MIN_FIT_FONTSIZE, align):
            return None

        # 3. 二分搜索最大可容纳字号（lo 保持可行，收敛后 lo 即最优）
        lo, hi = _MIN_FIT_FONTSIZE, upper
        for _ in range(8):  # 精度约 0.4%
            mid = (lo + hi) / 2.0
            if self._fill_block(page, rect, text, mid, align):
                hi = mid  # mid 放不下
            else:
                lo = mid  # mid 能放下
        return lo

    def _fill_block(
        self,
        page: pymupdf.Page,
        rect: pymupdf.Rect,
        text: str,
        fontsize: float,
        align: int,
        color: Optional[tuple] = None,
    ) -> str:
        """
        排版（并可选写入）译文块。

        color=None 时仅探测：用 fill_textbox 排版但不写入页面，
        返回溢出文本（空字符串表示全部容纳）。
        color 给定时写入页面，返回溢出文本。

        探测与写入走同一段代码，字号口径完全一致。
        """
        try:
            tw = pymupdf.TextWriter(page.rect)
            # N3: 使用模块级缓存字体，避免每次探测重复创建
            font = _get_china_ss_font()
            # fill_textbox 返回溢出内容；空列表表示全部放下。
            # 溢出元素为 (未写入文本, 宽度) 元组。
            # 探测模式（color=None）只排版不写入，无任何副作用。
            overflow = tw.fill_textbox(
                rect, text, font=font, fontsize=fontsize, align=align
            )
            overflow_text = self._join_overflow(overflow)
            if color is not None:
                tw.write_text(page, color=color)
            return overflow_text
        except Exception as e:
            # 排版异常时向上抛出，由 _write_translation 的调用方统计
            raise ValueError(f"fill_textbox 排版失败 (fontsize={fontsize}): {e}")

    @staticmethod
    def _join_overflow(overflow) -> str:
        """将 fill_textbox 返回的溢出内容拼接为字符串。

        溢出元素为 (未写入文本, 宽度) 元组，也可能是字符串，统一处理。
        """
        if not overflow:
            return ""
        parts = []
        for item in overflow:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, tuple) and item:
                parts.append(str(item[0]))
            else:
                parts.append(str(item))
        return "".join(parts)

    def _estimate_fontsize(
        self, text: str, original_size: float, rect: pymupdf.Rect
    ) -> float:
        """
        M1: 粗略估算字号——中文字符宽度约为字号 1.0 倍（修正原来的 0.6 系数）。
        用于快速判断是否需要进入二分搜索。
        """
        char_count = len(text.replace("\n", ""))
        rect_width = rect.width
        rect_height = rect.height

        if rect_width <= 0 or rect_height <= 0 or char_count == 0:
            return original_size

        # 中文等宽字符：每行可容纳字符数
        chars_per_line = max(1, int(rect_width / (original_size * _ZH_CHAR_WIDTH_RATIO)))
        lines_needed = max(1, (char_count + chars_per_line - 1) // chars_per_line)
        lines_available = max(1, int(rect_height / (original_size * _LINE_SPACING_RATIO)))

        if lines_needed <= lines_available:
            return original_size

        # 线性缩放，最低 0.5 倍
        ratio = lines_available / lines_needed
        return max(original_size * max(ratio, 0.5), 5.0)

    @staticmethod
    def _detect_bg_color(page: pymupdf.Page, rect: pymupdf.Rect) -> tuple:
        """
        M3: 检测矩形区域的背景主色，用作 redaction 填充色。
        通过将区域渲染为 1×1 像素的缩略图来取平均色。
        失败时回退到白色。
        """
        try:
            # 仅渲染 1x1 像素以取平均色，性能极低开销
            clip = rect & page.rect  # 裁剪到页面范围内
            if clip.is_empty:
                return (1, 1, 1)
            mat = pymupdf.Matrix(1 / max(clip.width, 1), 1 / max(clip.height, 1))
            pix = page.get_pixmap(matrix=mat, clip=clip, alpha=False)
            r, g, b = pix.pixel(0, 0)[:3]
            return (r / 255.0, g / 255.0, b / 255.0)
        except Exception:
            return (1, 1, 1)  # 回退白色

    @staticmethod
    def _int_to_rgb(color_int: int) -> tuple:
        """将整数颜色值转换为 RGB 元组 (0~1 范围)"""
        r = ((color_int >> 16) & 0xFF) / 255.0
        g = ((color_int >> 8) & 0xFF) / 255.0
        b = (color_int & 0xFF) / 255.0
        return (r, g, b)
