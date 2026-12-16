"""
TOC（目录）翻译处理测试

复现用户反馈：翻译含目录的文件时
  - mono 模式：中文直接替换英文，但页码丢失、域结构损坏
  - bilingual 模式：英文条目在上、中文条目堆在下面，且域结构被复制破坏

期望行为:
  1. Mono: TOC 条目原位替换条目文本，保留 tab/页码/域/超链接
  2. Bilingual: 原条目完整保留 + 干净的译文条目行（带 tab+页码），域结构零复制
  3. 非 TOC 域段落（PAGE/NUMPAGES 页码域）跳过，保护域结构
  4. 正文 PAGEREF 交叉引用段落：翻译且域保留
"""
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent.parent))

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from backend.translator.docx_translator import DocxTranslator
from backend.glossary.loader import GlossaryManager


def toc_entry_xml(num, title, page, style, first=False, last=False, anchor="_Toc100"):
    """构造贴近真实 Word 生成的 TOC 条目 XML（域+超链接+制表符+PAGEREF 页码域）"""
    field_open = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    ) if first else ""
    field_close = '<w:r><w:fldChar w:fldCharType="end"/></w:r>' if last else ""
    return (
        f'<w:p {nsdecls("w")}>'
        '<w:pPr>'
        f'<w:pStyle w:val="{style}"/>'
        '<w:tabs>'
        '<w:tab w:val="left" w:pos="440"/>'
        '<w:tab w:val="right" w:leader="dot" w:pos="10020"/>'
        '</w:tabs>'
        '</w:pPr>'
        f'{field_open}'
        f'<w:hyperlink w:anchor="{anchor}" w:history="1">'
        f'<w:r><w:t>{num}</w:t></w:r>'
        '<w:r><w:tab/></w:r>'
        f'<w:r><w:t>{title}</w:t></w:r>'
        '<w:r><w:tab/></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText xml:space="preserve"> PAGEREF {anchor} \\h </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:t>{page}</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '</w:hyperlink>'
        f'{field_close}'
        '</w:p>'
    )


def page_field_para_xml(prefix="Page ", suffix=" of 10"):
    """构造含 PAGE 复杂域的段落（模拟页脚页码域）"""
    return (
        f'<w:p {nsdecls("w")}>'
        f'<w:r><w:t xml:space="preserve">{prefix}</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:t>1</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        f'<w:r><w:t xml:space="preserve">{suffix}</w:t></w:r>'
        '</w:p>'
    )


def crossref_para_xml():
    """构造正文 PAGEREF 交叉引用段落"""
    return (
        f'<w:p {nsdecls("w")}>'
        '<w:r><w:t>For details see chapter 3 on page </w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText xml:space="preserve"> PAGEREF _Ref999 \\h </w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        '<w:r><w:t>12</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
        '</w:p>'
    )


def make_toc_doc(tmp_path):
    """创建含完整 TOC 域结构的测试文档"""
    doc = Document()
    body = doc.element.body
    sectPr = body.find(qn("w:sectPr"))

    # TOC 标题 + 3 个条目（首条目含 TOC 主域 begin，末条目含 end）
    p = parse_xml(f'<w:p {nsdecls("w")}><w:r><w:t>Contents</w:t></w:r></w:p>')
    sectPr.addprevious(p)
    entries = [
        ("1", "Contact Volkswagen", "3", "TOC1", True, False, "_Toc100"),
        ("2", "Preface", "9", "TOC1", False, False, "_Toc200"),
        ("2.1", "General requirements", "9", "TOC2", False, True, "_Toc300"),
    ]
    for num, title, page, style, first, last, anchor in entries:
        el = parse_xml(toc_entry_xml(num, title, page, style, first, last, anchor))
        sectPr.addprevious(el)

    # 页码域段落（应跳过不翻译）
    sectPr.addprevious(parse_xml(page_field_para_xml()))

    # 交叉引用段落（应翻译且域保留）
    sectPr.addprevious(parse_xml(crossref_para_xml()))

    # 正文标题与段落
    doc.add_heading("1 Contact Volkswagen", level=1)
    doc.add_paragraph("The contact information of Volkswagen is listed here.")
    doc.add_heading("2 Preface", level=1)
    doc.add_paragraph("This document describes the general requirements.")

    path = str(tmp_path / "toc_test.docx")
    doc.save(path)
    return path


def toc_style_paras(doc, style_ids=("TOC1", "TOC2")):
    """按 pStyle 定位 TOC 条目段落（含双语插入的新段落）"""
    out = []
    for p in doc.paragraphs:
        pPr = p._p.find(qn("w:pPr"))
        if pPr is None:
            continue
        ps = pPr.find(qn("w:pStyle"))
        if ps is not None and ps.get(qn("w:val")) in style_ids:
            out.append(p)
    return out


def count_el(path, tag):
    d = Document(path)
    return len(d.element.body.findall(f".//{qn(tag)}"))


def page_text_of(para):
    """取段落最后一个 w:t 的文本（TOC 条目即页码缓存）"""
    ts = para._p.findall(f".//{qn('w:t')}")
    return ts[-1].text if ts else ""


class MockEngine:
    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return [f"[T] {t}" for t in texts]


def test_01_mono_toc(tmp_path):
    """Mono: TOC 条目原位替换，tab/页码/域/超链接全保留"""
    import tempfile
    tmp_path = Path(tempfile.mkdtemp())
    src = make_toc_doc(tmp_path)
    fld_before = count_el(src, "w:fldChar")
    instr_before = count_el(src, "w:instrText")

    out = str(tmp_path / "out_mono.docx")
    DocxTranslator(MockEngine()).translate(src, "en", "zh", out, output_mode="mono")

    d = Document(out)
    entries = toc_style_paras(d)
    assert len(entries) == 3, f"mono 不应插入新条目, got {len(entries)}"

    first = entries[0]
    # 条目文本已替换为译文：翻译区只剩 1 个 w:t（译文）+ 页码缓存 w:t
    ts = first._p.findall(f".//{qn('w:t')}")
    assert len(ts) == 2, f"翻译区应有译文+页码两个 w:t, got {len(ts)}: {[t.text for t in ts]}"
    assert ts[0].text.startswith("[T]"), f"译文未写入: {ts[0].text!r}"
    # 页码缓存保留
    assert ts[-1].text == "3", f"页码丢失: {[t.text for t in ts]}"
    # tab 元素保留（编号 tab + 页码 tab，不含 pPr 制表位定义）
    tabs = first._p.findall(f".//{qn('w:r')}/{qn('w:tab')}")
    assert len(tabs) == 2, f"run 内 tab 应为 2: {len(tabs)}"
    # 域结构完整（数量不变）
    assert count_el(out, "w:fldChar") == fld_before, "fldChar 数量变化 = 域结构被破坏"
    assert count_el(out, "w:instrText") == instr_before, "instrText 数量变化 = 域被破坏"
    # 超链接保留
    assert first._p.findall(f".//{qn('w:hyperlink')}"), "超链接丢失"
    print("  PASS -- mono: 条目替换+页码/tab/域/超链接全保留")


def test_02_bilingual_toc(tmp_path):
    """Bilingual: 原条目不动 + 干净译文条目行（带页码），域零复制"""
    import tempfile
    tmp_path = Path(tempfile.mkdtemp())
    src = make_toc_doc(tmp_path)
    fld_before = count_el(src, "w:fldChar")
    instr_before = count_el(src, "w:instrText")

    out = str(tmp_path / "out_bi.docx")
    DocxTranslator(MockEngine()).translate(src, "en", "zh", out, output_mode="bilingual")

    d = Document(out)
    entries = toc_style_paras(d)
    # 3 原条目 + 3 译文条目
    assert len(entries) == 6, f"应为 3 原条目+3 译文条目, got {len(entries)}"

    for i in range(3):
        orig_e, trans_e = entries[i * 2], entries[i * 2 + 1]
        # 原条目完整保留英文
        assert "Contact Volkswagen" in entries[0].text or i > 0
        assert "[T]" not in orig_e.text, f"原条目被改动: {orig_e.text!r}"
        # 译文条目：含译文 + 页码，无域结构
        assert "[T]" in trans_e.text, f"译文条目缺译文: {trans_e.text!r}"
        assert page_text_of(trans_e) in ("3", "9"), f"译文条目缺页码: {trans_e.text!r}"
        assert not trans_e._p.findall(f".//{qn('w:fldChar')}"), "译文条目复制了域结构!"
        assert not trans_e._p.findall(f".//{qn('w:instrText')}"), "译文条目复制了域指令!"
        # 译文条目保留 tab（点号前导符）
        assert trans_e._p.findall(f".//{qn('w:tab')}"), "译文条目丢失 tab"

    # 全文档域结构零复制（关键：避免 Word 打开报修复）
    assert count_el(out, "w:fldChar") == fld_before, "fldChar 被复制 = 域结构破坏"
    assert count_el(out, "w:instrText") == instr_before, "instrText 被复制 = 域结构破坏"
    print("  PASS -- bilingual: 原条目保留+干净译文行+域零复制")


def test_03_page_field_skipped(tmp_path):
    """非 TOC 域段落（PAGE 页码域）跳过，结构与文本不动"""
    import tempfile
    tmp_path = Path(tempfile.mkdtemp())
    src = make_toc_doc(tmp_path)
    out = str(tmp_path / "out_mono2.docx")
    DocxTranslator(MockEngine()).translate(src, "en", "zh", out, output_mode="mono")

    d = Document(out)
    for p in d.paragraphs:
        if p.text.startswith("Page ") and "of 10" in p.text:
            assert "[T]" not in p.text, f"PAGE 域段落被翻译: {p.text!r}"
            flds = p._p.findall(f".//{qn('w:fldChar')}")
            assert len(flds) == 3, f"PAGE 域结构变化: {len(flds)}"
            print("  PASS -- PAGE 域段落跳过且结构完整")
            return
    raise AssertionError("未找到 PAGE 域测试段落")


def test_04_crossref_preserved(tmp_path):
    """正文 PAGEREF 交叉引用：文本翻译，域保留"""
    import tempfile
    tmp_path = Path(tempfile.mkdtemp())
    src = make_toc_doc(tmp_path)
    out = str(tmp_path / "out_mono3.docx")
    DocxTranslator(MockEngine()).translate(src, "en", "zh", out, output_mode="mono")

    d = Document(out)
    for p in d.paragraphs:
        if "details see chapter" in p.text or "[T] For details" in p.text:
            assert "[T]" in p.text, f"交叉引用段落未翻译: {p.text!r}"
            flds = p._p.findall(f".//{qn('w:fldChar')}")
            assert len(flds) == 3, f"交叉引用域丢失: {len(flds)}"
            assert "12" in p.text, f"页码缓存丢失: {p.text!r}"
            print("  PASS -- 交叉引用翻译且域/页码保留")
            return
    raise AssertionError("未找到交叉引用测试段落")


if __name__ == "__main__":
    tests = [test_01_mono_toc, test_02_bilingual_toc, test_03_page_field_skipped, test_04_crossref_preserved]
    passed = failed = 0
    for t in tests:
        label = (t.__doc__ or t.__name__).strip().split("\n")[0]
        print(f"\n[{t.__name__}] {label}")
        try:
            t(None)
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
    print(f"\n{'='*50}")
    print(f"Result: {passed} PASS, {failed} FAIL")
