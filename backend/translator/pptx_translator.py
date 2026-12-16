"""
PPT 文档翻译器 — 格式保留翻译

支持格式保留:
  - 幻灯片布局和版式
  - 文本框格式 (字体、字号、颜色、对齐等)
  - 表格
  - 图片/图表/SmartArt (保持不变)
  - 组合图形中的文本

翻译策略:
  在段落级别提取全文进行翻译，翻译结果写入第一个 run，
  清除其余 run 的文本，保留段落的主格式。
"""
import copy
import logging
from typing import Optional

import pptx
from pptx.dml.color import RGBColor
from pptx.oxml.ns import qn
from pptx.util import Pt
from pptx.text.text import _Paragraph

from backend.translator.base import (
    BaseDocumentTranslator,
    TranslationSegment,
    ProgressCallback,
    check_office_encrypted,
    WatermarkOptions,
)

logger = logging.getLogger(__name__)


class PptxTranslator(BaseDocumentTranslator):
    """PPT 文档翻译器"""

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
        翻译 PPT 文档，保留原格式。

        Returns:
            统计信息: {slides, shapes, tables, total_translated}
        """
        if check_office_encrypted(file_path):
            raise ValueError(
                "PPT 文档已加密，无法翻译。请先用 PowerPoint 打开文档，"
                "通过 文件 → 信息 → 保护演示文稿 → 用密码进行加密 → 移除密码，"
                "另存为未加密的 .pptx 文件后重新上传。"
            )

        prs = pptx.Presentation(file_path)
        segments = []

        # 输出模式决定写入策略：mono 替换原文本；bilingual 原文后追加译文段落
        if output_mode == "bilingual":
            set_text = self._set_paragraph_text_bilingual
        else:
            set_text = self._set_paragraph_text

        if progress_callback:
            progress_callback("解析文档", 0, 1)

        slide_count = 0
        shape_count = 0
        table_cell_count = 0

        for slide_idx, slide in enumerate(prs.slides, start=1):
            slide_count += 1

            for shape in slide.shapes:
                # 文本框
                if shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        text = para.text.strip()
                        if not text:
                            continue
                        seg = TranslationSegment(
                            text=text,
                            setter=lambda translated, p=para, fn=set_text: fn(p, translated),
                        )
                        segments.append(seg)
                        shape_count += 1

                # 表格
                if shape.has_table:
                    table = shape.table
                    # 合并单元格可能被 row.cells 重复返回，按段落 XML 去重，
                    # 避免双语模式下同一段落的译文被重复插入
                    seen_paras = set()
                    for row in table.rows:
                        for cell in row.cells:
                            for para in cell.text_frame.paragraphs:
                                if id(para._p) in seen_paras:
                                    continue
                                seen_paras.add(id(para._p))
                                text = para.text.strip()
                                if not text:
                                    continue
                                seg = TranslationSegment(
                                    text=text,
                                    setter=lambda translated, p=para, fn=set_text: fn(p, translated),
                                )
                                segments.append(seg)
                                table_cell_count += 1

                # 组合图形 — 递归处理
                if shape.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
                    group_count = self._collect_group_shapes(shape, segments, set_text)
                    shape_count += group_count

        total_segments = len(segments)
        logger.info(
            f"PPT 文档解析完成: {slide_count} 页, "
            f"文本框 {shape_count} 段, 表格 {table_cell_count} 段"
        )

        if progress_callback:
            progress_callback("解析文档", 1, 1)

        # 批量翻译
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )

        # 保存
        prs.save(output_path)

        return {
            "slides": slide_count,
            "shapes": shape_count,
            "tables": table_cell_count,
            "total_translated": translated["translated"],
            "total_segments": total_segments,
            "glossary_total": translated["glossary_total"],
            "glossary_used": translated["glossary_used"],
            "glossary_mismatches": translated["glossary_mismatches"],
        }

    def _collect_group_shapes(self, group_shape, segments: list, set_text) -> int:
        """递归收集组合图形中的文本段"""
        count = 0
        try:
            for child in group_shape.shapes:
                if child.has_text_frame:
                    for para in child.text_frame.paragraphs:
                        text = para.text.strip()
                        if not text:
                            continue
                        seg = TranslationSegment(
                            text=text,
                            setter=lambda translated, p=para, fn=set_text: fn(p, translated),
                        )
                        segments.append(seg)
                        count += 1

                if child.has_table:
                    table = child.table
                    # 合并单元格去重（与 translate 内表格收集同款防御）
                    seen_paras = set()
                    for row in table.rows:
                        for cell in row.cells:
                            for para in cell.text_frame.paragraphs:
                                if id(para._p) in seen_paras:
                                    continue
                                seen_paras.add(id(para._p))
                                text = para.text.strip()
                                if not text:
                                    continue
                                seg = TranslationSegment(
                                    text=text,
                                    setter=lambda translated, p=para, fn=set_text: fn(p, translated),
                                )
                                segments.append(seg)
                                count += 1

                if child.shape_type == 6:
                    count += self._collect_group_shapes(child, segments, set_text)
        except Exception as e:
            logger.warning(f"组合图形解析失败: {e}")

        return count

    def _set_paragraph_text(self, para, translated_text: str):
        """
        将翻译文本写入段落，保留第一个 run 的格式。

        策略：只操作 <a:t> 文本元素，不动 <a:br/> 以外的媒体元素。
        支持多行译文：按 \\n 拆分，用 <a:br/> 保持换行结构。
        """
        if not para.runs:
            para.add_run()
            if para.runs:
                para.runs[0].text = translated_text
            return

        # 遍历段落 XML 中所有 <a:r>（含嵌套结构中的 run）
        all_r_elements = para._p.findall(f".//{qn('a:r')}")

        # 找到第一个含 <a:t> 的文本 run
        text_r = None
        for r_elem in all_r_elements:
            if r_elem.findall(qn('a:t')):
                text_r = r_elem
                break

        if text_r is None:
            # 无文本 run，在第一个 run 的 <a:t> 中写入
            if all_r_elements:
                self._set_r_text(all_r_elements[0], translated_text)
            else:
                para.runs[0].text = translated_text
        else:
            self._set_r_text(text_r, translated_text)

        # 其余 run：清除 <a:t> 文本和 <a:br/> 软换行
        for r_elem in all_r_elements:
            if r_elem is text_r:
                continue
            self._clear_r_text(r_elem)

    @staticmethod
    def _set_r_text(r_elem, text: str):
        """只替换 run 内的 <a:t> 元素内容，支持多行译文"""
        from pptx.oxml import parse_xml
        from lxml import etree

        t_elements = r_elem.findall(qn('a:t'))
        lines = text.split('\n')

        if t_elements:
            t_elements[0].text = lines[0]
            for t in t_elements[1:]:
                r_elem.remove(t)
            insert_after = t_elements[0]
            for line in lines[1:]:
                br = etree.SubElement(r_elem, qn('a:br'))
                insert_after.addnext(br)
                new_t = etree.SubElement(r_elem, qn('a:t'))
                new_t.text = line
                br.addnext(new_t)
                insert_after = new_t
        else:
            new_t = etree.SubElement(r_elem, qn('a:t'))
            new_t.text = lines[0]
            insert_after = new_t
            for line in lines[1:]:
                br = etree.SubElement(r_elem, qn('a:br'))
                insert_after.addnext(br)
                new_t = etree.SubElement(r_elem, qn('a:t'))
                new_t.text = line
                br.addnext(new_t)
                insert_after = new_t

    @staticmethod
    def _clear_r_text(r_elem):
        """清除 run 内的 <a:t> 文本和 <a:br/> 软换行"""
        for t in r_elem.findall(qn('a:t')):
            r_elem.remove(t)
        for br in r_elem.findall(qn('a:br')):
            r_elem.remove(br)

    def _set_paragraph_text_bilingual(self, para, translated_text: str):
        """
        双语对照：保留原段落，在其后插入同样式的译文段落。
        深拷贝原段落 XML（含字体/字号/对齐），但清理项目符号/自动
        编号（复制会导致编号重复、符号冗余），译文统一设为灰色
        并与原文留最小间距，形成视觉区分。
        """
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        if text == para.text.strip():
            return  # 译文与原文相同，跳过追加
        new_p = copy.deepcopy(para._p)
        self._strip_paragraph_refs(new_p)
        para._p.addnext(new_p)
        new_para = _Paragraph(new_p, para._parent)
        self._set_paragraph_text(new_para, text)
        # 译文统一灰色 + 与原文留最小间距（避免两段紧贴难以分辨）
        for run in new_para.runs:
            run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        new_para.space_before = Pt(2)

    @staticmethod
    def _strip_paragraph_refs(p_element):
        """从（深拷贝的）段落 XML 中移除项目符号/自动编号元素：
        - buAutoNum: 自动编号，复制会导致译文段落编号重复
        - buChar: 项目符号字符，在对照排版中冗余
        """
        for tag in ("a:buAutoNum", "a:buChar"):
            for el in p_element.findall(f".//{qn(tag)}"):
                el.getparent().remove(el)
