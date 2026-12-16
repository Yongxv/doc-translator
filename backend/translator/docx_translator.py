"""
Word 文档翻译器 — 格式保留翻译

支持格式保留:
  - 段落样式 (标题、正文等)
  - 字体格式 (粗体、斜体、字号、颜色等)
  - 表格 (单元格内段落)
  - 页眉/页脚
  - 图片/图表 (保持不变)

翻译策略:
  在段落级别提取全文进行翻译，翻译结果写入第一个 run，
  清除其余 run 的文本。这样保留段落的主格式 (第一个 run 的格式)，
  同时获得完整的上下文翻译质量。

目录 (TOC) 特殊处理:
  Word 目录条目是复杂域结构（fldChar/instrText + 超链接 + PAGEREF
  页码域），按普通段落翻译会清除页码缓存、复制域标记，导致
  Word 打开报修复或目录错乱。因此目录条目走专门的写入策略:
  只翻译条目文本（编号+标题），保留 tab/页码/域/超链接；
  其余含域段落（PAGE/NUMPAGES 页码域等）跳过不翻译。
"""
import copy
import logging
import re
from pathlib import Path
from typing import Optional

import docx
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from backend.translator.base import (
    BaseDocumentTranslator,
    TranslationSegment,
    ProgressCallback,
    check_office_encrypted,
    EmptyDocumentError,
    WatermarkOptions,
)

logger = logging.getLogger(__name__)


class DocxTranslator(BaseDocumentTranslator):
    """Word 文档翻译器"""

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
        翻译 Word 文档，保留原格式。

        Returns:
            统计信息: {paragraphs, tables, headers_footers, total_translated}
        """
        if check_office_encrypted(file_path):
            raise ValueError(
                "Word 文档已加密，无法翻译。请先用 Word 打开文档，"
                "通过 文件 → 信息 → 保护文档 → 用密码进行加密 → 移除密码，"
                "另存为未加密的 .docx 文件后重新上传。"
            )

        doc = docx.Document(file_path)
        segments = []

        # 输出模式决定写入策略：mono 替换原文本；bilingual 原文后追加译文段落；
        # 目录条目两模式各有专用写入策略（保留 tab/页码/域结构）
        if output_mode == "bilingual":
            set_text = self._set_paragraph_text_bilingual
            toc_set_text = self._set_toc_entry_text_bilingual
        else:
            set_text = self._set_paragraph_text
            toc_set_text = self._set_toc_entry_text

        # 1. 收集正文段落
        if progress_callback:
            progress_callback("解析文档", 0, 1)

        for para in doc.paragraphs:
            seg = self._make_segment(para, set_text, toc_set_text)
            if seg is not None:
                segments.append(seg)

        body_para_count = len(segments)

        # 2. 收集表格中的段落
        table_para_count = 0
        # 合并单元格会被 row.cells 重复返回（同一 cell 的多次引用），
        # 按 XML 元素身份去重，避免双语模式下同一段落的译文被重复插入
        seen_paras = set()
        for table in doc.tables:
            for row in table.rows:
                for cell in row.cells:
                    for para in cell.paragraphs:
                        if id(para._p) in seen_paras:
                            continue
                        seen_paras.add(id(para._p))
                        seg = self._make_segment(para, set_text, toc_set_text)
                        if seg is not None:
                            segments.append(seg)
                            table_para_count += 1

        # 3. 收集页眉/页脚段落
        header_footer_count = 0
        for section in doc.sections:
            for header_footer in [section.header, section.footer,
                                  section.first_page_header, section.first_page_footer,
                                  section.even_page_header, section.even_page_footer]:
                if header_footer is None:
                    continue
                for para in header_footer.paragraphs:
                    seg = self._make_segment(para, set_text, toc_set_text)
                    if seg is not None:
                        segments.append(seg)
                        header_footer_count += 1

        total_segments = len(segments)
        logger.info(
            f"Word 文档解析完成: 正文 {body_para_count} 段, "
            f"表格 {table_para_count} 段, 页眉页脚 {header_footer_count} 段"
        )

        # 0 段可译：绝不静默返回空文档的 success，明确失败以便上层提示。
        if total_segments == 0:
            raise EmptyDocumentError(
                "文档未提取到可翻译文字。若为扫描件/图片型文档，"
                "请上传清晰的 PDF 或图片型 Word（会自动 OCR）；"
                "若文档确为空白，请确认内容后重试。"
            )

        if progress_callback:
            progress_callback("解析文档", 1, 1)

        # 4. 批量翻译
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )

        # 5. 保存
        doc.save(output_path)

        return {
            "paragraphs": body_para_count,
            "tables": table_para_count,
            "headers_footers": header_footer_count,
            "total_translated": translated["translated"],
            "total_segments": total_segments,
            "glossary_total": translated["glossary_total"],
            "glossary_used": translated["glossary_used"],
            "glossary_mismatches": translated["glossary_mismatches"],
        }

    # ==================== 目录（TOC）与域段落处理 ====================

    # 目录条目域指令（TOC 主域 / PAGEREF 页码引用域）
    _TOC_INSTR_RE = re.compile(r"\b(?:TOC|PAGEREF)\b", re.IGNORECASE)
    # 目录条目样式名（"toc 1" / "目录 1" 等）
    _TOC_STYLE_RE = re.compile(r"^(?:toc|目录)", re.IGNORECASE)

    def _make_segment(self, para, set_text, toc_set_text):
        """为段落构建翻译段；返回 None 表示跳过。

        - 含域结构的段落：目录条目（TOC/PAGEREF 域或 TOC 样式）只翻译
          条目文本（编号+标题，不含页码），其余域段落（PAGE/NUMPAGES
          页码域等）跳过以保护域结构
        - 普通段落按全文翻译
        """
        if self._is_field_paragraph(para):
            if not self._is_toc_paragraph(para):
                return None
            entry_text = self._toc_entry_text(para)
            if not entry_text:
                return None
            return TranslationSegment(
                text=entry_text,
                setter=lambda translated, p=para, fn=toc_set_text: fn(p, translated),
            )
        text = para.text.strip()
        if not text:
            return None
        return TranslationSegment(
            text=text,
            setter=lambda translated, p=para, fn=set_text: fn(p, translated),
        )

    @staticmethod
    def _is_field_paragraph(para) -> bool:
        """段落是否包含域结构（复杂域 fldChar/instrText 或简单域 fldSimple）"""
        p = para._p
        return bool(
            p.findall(f".//{qn('w:fldChar')}")
            or p.findall(f".//{qn('w:instrText')}")
            or p.findall(f".//{qn('w:fldSimple')}")
        )

    @classmethod
    def _is_toc_paragraph(cls, para) -> bool:
        """段落是否为目录条目（含 TOC/PAGEREF 域指令，或使用 TOC 样式）"""
        for instr in para._p.findall(f".//{qn('w:instrText')}"):
            if instr.text and cls._TOC_INSTR_RE.search(instr.text):
                return True
        try:
            style_name = para.style.name or ""
        except Exception:
            style_name = ""
        return bool(cls._TOC_STYLE_RE.match(style_name))

    @staticmethod
    def _toc_head_runs(para):
        """目录条目的翻译区 run 列表（保护边界之前的所有 run，按文档顺序）。

        保护规则：从最后一个 <w:tab/> run 或首个 PAGEREF 域指令 run
        （取更早者）到段落末尾一律不动 —— 其中有页码制表符、页码域
        和页码缓存文本，动了会导致页码丢失或域损坏。
        """
        all_r = para._p.findall(f".//{qn('w:r')}")
        protect_from = len(all_r)
        last_tab = -1
        for i, r in enumerate(all_r):
            if r.findall(qn("w:tab")):
                last_tab = i
            for instr in r.findall(qn("w:instrText")):
                if instr.text and "PAGEREF" in instr.text.upper():
                    protect_from = min(protect_from, i)
                    break
        if 0 <= last_tab < protect_from:
            protect_from = last_tab
        return all_r[:protect_from]

    @classmethod
    def _toc_entry_text(cls, para) -> str:
        """提取目录条目的可翻译文本（编号+标题，tab 转空格，不含页码）"""
        parts = []
        for r in cls._toc_head_runs(para):
            if r.findall(qn("w:tab")):
                parts.append(" ")
            for t in r.findall(qn("w:t")):
                parts.append(t.text or "")
        return " ".join("".join(parts).split())

    def _set_toc_entry_text(self, para, translated_text: str):
        """目录条目原位写入译文。

        译文写入翻译区首个文本 run，清除翻译区其余文本 run；
        tab / 页码域 / 页码缓存 / 超链接 / 域标记全部保留。
        """
        text_runs = [r for r in self._toc_head_runs(para) if r.findall(qn("w:t"))]
        if not text_runs:
            return
        self._set_run_text_preserve_media_r(text_runs[0], str(translated_text))
        for r in text_runs[1:]:
            self._clear_r_text(r)

    def _set_toc_entry_text_bilingual(self, para, translated_text: str):
        """目录条目双语：原条目不动，其后插入同样式的译文条目行。

        深拷贝原段落后剥离域结构（fldChar/instrText），避免复制出
        未配对的域标记导致 Word 报修复；tab 与页码缓存保留，
        译文行与原条目一样带点号前导符和页码。
        """
        text = str(translated_text).strip()
        if not text or text == self._toc_entry_text(para):
            return
        new_p = copy.deepcopy(para._p)
        # 剥离域结构：fldChar/instrText 删除（缓存文本 run 保留），
        # fldSimple 连同缓存整体删除
        for tag in ("w:fldChar", "w:instrText"):
            for el in new_p.findall(f".//{qn(tag)}"):
                el.getparent().remove(el)
        for el in new_p.findall(f".//{qn('w:fldSimple')}"):
            el.getparent().remove(el)
        # 清理剥离后的空壳 run
        for r in new_p.findall(f".//{qn('w:r')}"):
            if len(r) == 0:
                r.getparent().remove(r)
        self._strip_paragraph_refs(new_p)
        para._p.addnext(new_p)
        new_para = Paragraph(new_p, para._parent)
        self._set_toc_entry_text(new_para, text)
        # 译文灰色 + 最小间距（与正文双语风格一致）；
        # 遍历所有 run（含超链接内的，para.runs 只含直接子级）
        for r_elem in new_p.findall(f".//{qn('w:r')}"):
            Run(r_elem, new_para).font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        new_para.paragraph_format.space_before = Pt(2)

    def _set_paragraph_text(self, para, translated_text: str):
        """
        将翻译文本写入段落，保留图片/图表等媒体元素。

        策略:
          1. 遍历段落内所有 <w:r> 元素（含超链接等嵌套结构中的 run），
             找到第一个含 <w:t> 的 run，将译文写入
          2. 若段落无文本 run（纯图片段落），在段尾新建文本 run 写入译文
          3. 其余文本 run 清除 <w:t> 和 <w:br/>（软换行），含媒体的 run 跳过

        不使用 python-docx 的 run.text = xxx 赋值（内部 CT_R.clear_content()
        会删除 run 内所有子元素，导致图片/图表丢失）。
        """
        if not para.runs:
            para.add_run(translated_text)
            return

        # 遍历段落 XML 中所有 <w:r>（含嵌套在 <w:hyperlink> 等内的 run）
        all_r_elements = para._p.findall(f".//{qn('w:r')}")

        # 找到第一个含 <w:t> 的文本 run
        text_r = None
        for r_elem in all_r_elements:
            if r_elem.findall(qn('w:t')):
                text_r = r_elem
                break

        if text_r is None:
            # 段落只有图片 run，无文本 run —— 在段尾新建文本 run 写入译文
            new_run = para.add_run(translated_text)
            text_r = new_run._r
        else:
            # 写入译文到文本 run，只替换 <w:t>，保留 <w:drawing> 等
            self._set_run_text_preserve_media_r(text_r, translated_text)

        # 其余 run：清除 <w:t> 文本和 <w:br/> 软换行，含媒体的 run 跳过
        for r_elem in all_r_elements:
            if r_elem is text_r:
                continue
            if self._r_has_media(r_elem):
                continue
            self._clear_r_text(r_elem)

    @staticmethod
    def _set_run_text_preserve_media_r(r_elem, text: str):
        """只替换 run 内的 <w:t> 元素内容，不动 <w:drawing> 等媒体子元素。

        支持多行译文：按 \\n 拆分，用 <w:br/> 保持换行结构。
        """
        from docx.oxml import OxmlElement
        from docx.oxml.text.run import CT_Text

        t_elements = r_elem.findall(qn('w:t'))
        lines = text.split('\n')

        if t_elements:
            # 保留第一个 <w:t>，设置首行文本
            t_elements[0].text = lines[0]
            if lines[0] and (lines[0][0] == ' ' or lines[0][-1] == ' '):
                t_elements[0].set(qn('xml:space'), 'preserve')
            # 移除其余 <w:t>
            for t in t_elements[1:]:
                r_elem.remove(t)
            # 多行译文：在第一个 <w:t> 后插入 <w:br/> + <w:t>
            insert_after = t_elements[0]
            for line in lines[1:]:
                br = OxmlElement('w:br')
                insert_after.addnext(br)
                new_t = CT_Text()
                new_t.text = line
                if line and (line[0] == ' ' or line[-1] == ' '):
                    new_t.set(qn('xml:space'), 'preserve')
                br.addnext(new_t)
                insert_after = new_t
        else:
            # 无 <w:t> 元素，创建
            new_t = CT_Text()
            new_t.text = lines[0]
            if lines[0] and (lines[0][0] == ' ' or lines[0][-1] == ' '):
                new_t.set(qn('xml:space'), 'preserve')
            r_elem.insert(0, new_t)
            # 多行译文
            insert_after = new_t
            for line in lines[1:]:
                br = OxmlElement('w:br')
                insert_after.addnext(br)
                new_t = CT_Text()
                new_t.text = line
                if line and (line[0] == ' ' or line[-1] == ' '):
                    new_t.set(qn('xml:space'), 'preserve')
                br.addnext(new_t)
                insert_after = new_t

    # mc:AlternateContent 命名空间（Word 2010+ 向后兼容图片包裹）
    _MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"

    @staticmethod
    def _r_has_media(r_elem) -> bool:
        """检查 run XML 元素是否包含图片/图表/公式等不应清除的媒体元素"""
        # <w:drawing> 包含内联图片和浮动图片
        if r_elem.findall(qn('w:drawing')):
            return True
        # <w:pict> 兼容旧版 VML 图片/OLE 对象
        if r_elem.findall(qn('w:pict')):
            return True
        # <mc:AlternateContent> Word 2010+ 向后兼容包裹
        if r_elem.findall(f"{{{DocxTranslator._MC_NS}}}AlternateContent"):
            return True
        # <m:oMath> / <m:oMathPara> 数学公式
        if r_elem.findall('{http://schemas.openxmlformats.org/officeDocument/2006/math}oMath'):
            return True
        if r_elem.findall('{http://schemas.openxmlformats.org/officeDocument/2006/math}oMathPara'):
            return True
        return False

    @staticmethod
    def _clear_r_text(r_elem):
        """清除 run 内的 <w:t> 文本元素和 <w:br/> 软换行元素，保留媒体元素"""
        for t in r_elem.findall(qn('w:t')):
            r_elem.remove(t)
        for br in r_elem.findall(qn('w:br')):
            r_elem.remove(br)

    def _set_paragraph_text_bilingual(self, para, translated_text: str):
        """
        双语对照：保留原段落，在其后插入同样式的译文段落。
        深拷贝原段落 XML（含字体/字号/对齐/缩进），但清理编号/书签等
        引用元素（复制会导致编号重复或重复书签 ID），译文统一设为
        灰色并与原文留最小间距，形成视觉区分。
        """
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        if text == para.text.strip():
            return  # 译文与原文相同（无需翻译的内容），跳过追加
        new_p = copy.deepcopy(para._p)
        self._strip_paragraph_refs(new_p)
        para._p.addnext(new_p)
        new_para = Paragraph(new_p, para._parent)
        self._set_paragraph_text(new_para, text)
        # 译文统一灰色 + 与原文留最小间距（避免两段紧贴难以分辨）；
        # 遍历所有 run（含超链接内的，para.runs 只含直接子级）
        for r_elem in new_p.findall(f".//{qn('w:r')}"):
            Run(r_elem, new_para).font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        new_para.paragraph_format.space_before = Pt(2)

    @staticmethod
    def _strip_paragraph_refs(p_element):
        """从（深拷贝的）段落 XML 中移除不应复制到译文段落的引用元素：
        - numPr: 编号列表引用，复制会导致译文段落编号重复/跳号
        - bookmarkStart/bookmarkEnd: 书签，复制会产生重复书签 ID，
          Word 打开时可能报修复警告
        - drawing/pict/mc:AlternateContent: 图片/图表/OLE 对象，复制
          会导致译文段落重复显示原文图片
        - fldChar/instrText/fldSimple: 域结构，复制会产生未配对的
          begin/end 域标记，Word 打开时报"发现无法读取的内容"
        """
        for el in p_element.findall(f".//{qn('w:numPr')}"):
            el.getparent().remove(el)
        for tag in ("w:bookmarkStart", "w:bookmarkEnd"):
            for el in p_element.findall(f".//{qn(tag)}"):
                el.getparent().remove(el)
        # 移除图片/图表元素，避免双语模式下译文段落重复显示原文图片
        for tag in ("w:drawing", "w:pict"):
            for el in p_element.findall(f".//{qn(tag)}"):
                el.getparent().remove(el)
        # 移除 mc:AlternateContent（Word 2010+ 向后兼容图片包裹）
        for el in p_element.findall(f".//{{{DocxTranslator._MC_NS}}}AlternateContent"):
            el.getparent().remove(el)
        # 移除域结构：fldChar/instrText 删除（缓存文本保留），
        # fldSimple 连同内部缓存整体删除
        for tag in ("w:fldChar", "w:instrText"):
            for el in p_element.findall(f".//{qn(tag)}"):
                el.getparent().remove(el)
        for el in p_element.findall(f".//{qn('w:fldSimple')}"):
            el.getparent().remove(el)
        # 清理移除域元素后留下的空壳 run
        for r in p_element.findall(f".//{qn('w:r')}"):
            if len(r) == 0:
                r.getparent().remove(r)
