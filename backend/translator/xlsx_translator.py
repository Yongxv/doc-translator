"""
Excel 文档翻译器 — 格式保留翻译

支持格式保留:
  - 单元格格式 (字体、颜色、边框、对齐等)
  - 合并单元格
  - 公式 (保持不变，只翻译公式结果中的文本)
  - 图表/图片 (保持不变)

翻译策略:
  逐单元格翻译非空文本值。openpyxl 在修改 cell.value 时
  自动保留所有单元格格式 (字体、颜色、边框等)。
"""
import logging
import math
import re
from copy import copy
from typing import Optional

import openpyxl
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment
from openpyxl.styles.colors import Color

from backend.translator.base import (
    BaseDocumentTranslator,
    TranslationSegment,
    ProgressCallback,
    check_office_encrypted,
    WatermarkOptions,
)

logger = logging.getLogger(__name__)

# Excel 默认列宽（半角字符数）与默认行高（磅），用于自动行高的估算
_DEFAULT_COL_WIDTH = 8.43
_DEFAULT_ROW_HEIGHT = 15.0

# 双语模式下译文的统一灰色（RGB 0x666666），与原文形成视觉区分
_TRANSLATION_GRAY = "FF666666"


class XlsxTranslator(BaseDocumentTranslator):
    """Excel 文档翻译器"""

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
        翻译 Excel 文档，保留原格式。

        Args:
            output_mode: "mono" 仅译文 | "bilingual" 原文+译文同格双行

        Returns:
            统计信息: {sheets, cells, total_translated}
        """
        if check_office_encrypted(file_path):
            raise ValueError(
                "Excel 文档已加密，无法翻译。请先用 Excel 打开文档，"
                "通过 文件 → 信息 → 保护工作簿 → 用密码进行加密 → 移除密码，"
                "另存为未加密的 .xlsx 文件后重新上传。"
            )

        wb = openpyxl.load_workbook(file_path)
        segments = []

        # 输出模式决定写入策略
        if output_mode == "bilingual":
            set_cell = self._set_cell_text_bilingual
        else:
            set_cell = self._set_cell_text

        if progress_callback:
            progress_callback("解析文档", 0, 1)

        sheet_count = 0
        cell_count = 0

        for ws in wb.worksheets:
            sheet_count += 1

            for row in ws.iter_rows():
                for cell in row:
                    value = cell.value
                    if value is None:
                        continue

                    text = str(value).strip()
                    if not text:
                        continue

                    # 跳过公式 (以 = 开头)
                    if text.startswith("="):
                        continue

                    # 跳过纯数字
                    if self._is_numeric(text):
                        continue

                    # 跳过日期/时间
                    if self._is_datetime(value):
                        continue

                    seg = TranslationSegment(
                        text=text,
                        setter=lambda translated, c=cell, fn=set_cell: fn(c, translated),
                    )
                    segments.append(seg)
                    cell_count += 1

        total_segments = len(segments)
        logger.info(
            f"Excel 文档解析完成: {sheet_count} 个工作表, {cell_count} 个文本单元格"
        )

        if progress_callback:
            progress_callback("解析文档", 1, 1)

        # 批量翻译
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )

        # 保存
        wb.save(output_path)

        return {
            "sheets": sheet_count,
            "cells": cell_count,
            "total_translated": translated["translated"],
            "total_segments": total_segments,
            "glossary_total": translated["glossary_total"],
            "glossary_used": translated["glossary_used"],
            "glossary_mismatches": translated["glossary_mismatches"],
        }

    def _set_cell_text(self, cell, translated_text: str):
        """设置单元格文本值 (openpyxl 自动保留格式)"""
        # 尝试保持原始数据类型
        cell.value = translated_text

    def _set_cell_text_bilingual(self, cell, translated_text: str):
        """双语对照：单元格内 原文\n译文 两行（译文灰色），开启自动换行，
        行高按双语文本换行后的实际行数动态估算。"""
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        original = str(cell.value)
        if text == original.strip():
            return  # 译文与原文相同（无需翻译的内容），跳过追加
        # 富文本：原文保持原样式，译文单独设为灰色
        cell.value = CellRichText(
            original,
            TextBlock(InlineFont(color=Color(rgb=_TRANSLATION_GRAY)), f"\n{text}"),
        )
        # 开启自动换行（保留原有对齐属性）
        align = cell.alignment
        if not align or not align.wrap_text:
            new_align = copy(align) if align else Alignment()
            new_align.wrap_text = True
            cell.alignment = new_align
        # 行高按原文+译文换行后的行数动态估算
        self._adjust_row_height_for_bilingual(cell, original, text)

    def _adjust_row_height_for_bilingual(
        self, cell, original: str, translated: str
    ):
        """根据双语文本的估算行数调整行高，保证换行后内容完整可见。

        自定义行高按“原行高/原文行数”的单行高度等比放大；
        自动行高（None）按默认行高×总行数显式设置，避免不同
        Excel 版本对自动行高的重算行为不一致。同一行多个单元格
        各自独立估算后取最大值（多次设置只有更大值生效）。
        """
        ws = cell.parent
        # 用 get() 判断列宽是否显式设置：直接索引会在未设置时创建条目
        # 并返回 openpyxl 内部默认 13（非 Excel 实际渲染宽 8.43），
        # 导致估算行数偏少。
        col_dim = ws.column_dimensions.get(cell.column_letter)
        col_width = (
            col_dim.width if (col_dim is not None and col_dim.width)
            else _DEFAULT_COL_WIDTH
        )
        orig_lines = self._estimate_wrapped_lines(original, col_width)
        trans_lines = self._estimate_wrapped_lines(translated, col_width)
        total_lines = orig_lines + trans_lines

        row_dim = ws.row_dimensions[cell.row]
        current = row_dim.height
        if current is not None and orig_lines > 0:
            needed = round(current / orig_lines * total_lines, 1)
        else:
            needed = round(_DEFAULT_ROW_HEIGHT * total_lines, 1)
        if current is None or needed > current:
            row_dim.height = needed

    @staticmethod
    def _estimate_wrapped_lines(text: str, col_width_chars: float) -> int:
        """估算文本在指定列宽（半角字符数）下自动换行的行数。

        全角字符（中日韩）按 2 个半角宽度计；显式换行符强制分行。
        估算偏保守（留换行余量），行高略大于实际需要优于内容被截断。
        """
        total = 0
        for line in str(text).split("\n"):
            width = sum(2 if ord(ch) > 127 else 1 for ch in line)
            chars_per_line = max(1.0, col_width_chars - 0.5)  # 留换行余量
            total += max(1, math.ceil(width / chars_per_line))
        return total

    def _is_numeric(self, text: str) -> bool:
        """判断是否为纯数字"""
        try:
            float(text)
            return True
        except (ValueError, TypeError):
            return False

    def _is_datetime(self, value) -> bool:
        """判断是否为日期/时间类型"""
        import datetime
        return isinstance(value, (datetime.datetime, datetime.date, datetime.time))
