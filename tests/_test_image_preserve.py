"""
图片保留验证测试 — 验证翻译后 DOCX 中的图片/图表是否保留

场景:
  1. 含内联图片的段落翻译后图片保留（mono 模式）
  2. 含多个 run（文本+图片+文本）的段落翻译后图片保留
  3. 双语模式下图片不重复（审查报告 H1）
  4. CT_R.text setter 确认调用 clear_content()（根因确认）
  5. _set_run_text_preserve_media 直接测试
  6. 图片首 run 时文本位置正常（审查报告 M2）
  7. 双语模式含图片段落翻译后图片不重复、文本正常
"""
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from docx import Document
from docx.shared import Inches
from docx.oxml.ns import qn
from backend.translator.docx_translator import DocxTranslator


def _create_docx_with_image(tmp_path: str):
    """创建一个含内联图片的测试 DOCX"""
    doc = Document()
    # 段落 1：纯文本
    doc.add_paragraph("This is a test paragraph with some text.")
    # 段落 2：文本 + 图片
    p2 = doc.add_paragraph("Before image ")
    # 创建一个最小的 PNG（1x1 像素）
    png_bytes = _minimal_png()
    run = p2.add_run()
    run.add_picture(io.BytesIO(png_bytes), width=Inches(0.5))
    p2.add_run(" after image")
    # 段落 3：图片独占一个 run
    p3 = doc.add_paragraph("Another paragraph ")
    run_img = p3.add_run()
    run_img.add_picture(io.BytesIO(png_bytes), width=Inches(0.5))
    doc.save(tmp_path)
    return tmp_path


def _minimal_png() -> bytes:
    """生成最小的合法 PNG 文件（1x1 透明像素）"""
    import struct, zlib
    # IHDR: 1x1, 8-bit RGBA
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    # IDAT: single row, filter byte 0, 4 bytes RGBA
    raw = b"\x00" + b"\x00\x00\x00\xFF"  # filter=0, R=0 G=0 B=0 A=255
    compressed = zlib.compress(raw)
    idat_crc = zlib.crc32(b"IDAT" + compressed) & 0xFFFFFFFF
    idat = struct.pack(">I", len(compressed)) + b"IDAT" + compressed + struct.pack(">I", idat_crc)
    # IEND
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    # PNG signature + chunks
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


def _count_drawings(doc_path: str) -> int:
    """统计文档中 <w:drawing> 元素的数量"""
    doc = Document(doc_path)
    count = 0
    for para in doc.paragraphs:
        for run in para.runs:
            count += len(run._r.findall(qn("w:drawing")))
    return count


def test_01_ct_r_clear_content():
    """场景 4：确认 CT_R.text setter 调用 clear_content()（根因确认）"""
    doc = Document()
    p = doc.add_paragraph()
    run = p.add_run("hello")
    # 手动添加一个假的 <w:drawing> 元素
    from lxml import etree
    drawing = etree.SubElement(run._r, qn("w:drawing"))
    drawing.text = "fake_image_data"

    # 设置 run.text（旧方式）
    run.text = "world"

    # 检查 drawing 是否还在
    drawings = run._r.findall(qn("w:drawing"))
    print(f"  run.text='world' 后 <w:drawing> 数量: {len(drawings)} (应为 0 = 根因确认)")
    assert len(drawings) == 0, "CT_R.text setter 未清除 drawing（根因假设不成立）"
    print("  PASS — 根因确认：run.text= 会删除图片")


def test_02_mono_image_preserved():
    """场景 1：mono 模式翻译后内联图片保留"""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as f:
        src_path = f.name
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as f:
        out_path = f.name

    _create_docx_with_image(src_path)
    src_drawings = _count_drawings(src_path)
    print(f"  源文档 <w:drawing> 数量: {src_drawings}")
    assert src_drawings >= 2, f"源文档图片不足: {src_drawings}"

    # 模拟翻译：直接调用 _set_paragraph_text
    doc = Document(src_path)
    translator = DocxTranslator.__new__(DocxTranslator)
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            translator._set_paragraph_text(para, f"[translated] {text}")
    doc.save(out_path)

    out_drawings = _count_drawings(out_path)
    print(f"  翻译后 <w:drawing> 数量: {out_drawings}")
    assert out_drawings == src_drawings, (
        f"图片丢失！源 {src_drawings} → 输出 {out_drawings}"
    )
    print("  PASS — 图片全部保留")

    import os
    os.unlink(src_path)
    os.unlink(out_path)


def test_03_bilingual_no_image_dup():
    """场景 3：双语模式下译文段落不含重复图片（审查报告 H1）"""
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as f:
        src_path = f.name
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as f:
        out_path = f.name

    _create_docx_with_image(src_path)
    src_drawings = _count_drawings(src_path)

    doc = Document(src_path)
    translator = DocxTranslator.__new__(DocxTranslator)
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            translator._set_paragraph_text_bilingual(para, f"[translated] {text}")
    doc.save(out_path)

    # 统计输出文档的段落和图片
    out_doc = Document(out_path)
    out_drawings = 0
    para_count = 0
    for para in out_doc.paragraphs:
        para_count += 1
        for run in para.runs:
            out_drawings += len(run._r.findall(qn("w:drawing")))

    print(f"  源文档: {src_drawings} drawings")
    print(f"  双语输出: {out_drawings} drawings, {para_count} paragraphs")
    # 双语模式：原文段落保留图片，译文段落不应有图片
    # 所以总图片数应 = 源文档图片数（不重复）
    assert out_drawings == src_drawings, (
        f"H1 图片重复! 源 {src_drawings} -> 输出 {out_drawings} "
        f"(译文段落应移除图片)"
    )
    print("  PASS -- bilingual no image duplication")

    import os
    os.unlink(src_path)
    os.unlink(out_path)


def test_04_set_run_text_preserve_media():
    """场景 2：_set_run_text_preserve_media 直接测试"""
    from lxml import etree
    doc = Document()
    p = doc.add_paragraph()
    run = p.add_run("original text")

    # 添加假的 <w:drawing>
    drawing = etree.SubElement(run._r, qn("w:drawing"))
    drawing.text = "image_data"

    translator = DocxTranslator.__new__(DocxTranslator)
    translator._set_run_text_preserve_media_r(run._r, "translated text")

    # drawing 应保留
    drawings = run._r.findall(qn("w:drawing"))
    assert len(drawings) == 1, f"drawing 丢失: {len(drawings)}"

    # 文本应更新
    t_elements = run._r.findall(qn("w:t"))
    assert len(t_elements) >= 1, "无 <w:t> 元素"
    assert t_elements[0].text == "translated text", (
        f"文本未更新: '{t_elements[0].text}'"
    )
    print("  drawing preserved, text updated")
    print("  PASS")


def test_06_image_first_run_m2():
    """场景 6：图片作为首 run 时，译文不混入图片 run（审查报告 M2）"""
    from lxml import etree
    doc = Document()
    # 段落: [图片 run] [文本 run]
    p = doc.add_paragraph()
    # 第一个 run: 纯图片（无 <w:t>）
    img_run = p.add_run()
    drawing = etree.SubElement(img_run._r, qn("w:drawing"))
    drawing.text = "image_data"
    # 第二个 run: 文本
    txt_run = p.add_run("Some text after image")

    translator = DocxTranslator.__new__(DocxTranslator)
    translator._set_paragraph_text(p, "Translated text")

    # 检查：图片 run 应保留 drawing
    assert len(img_run._r.findall(qn("w:drawing"))) == 1, "image run lost drawing"
    # 图片 run 不应新增 <w:t>（译文不应混入图片 run）
    assert len(img_run._r.findall(qn("w:t"))) == 0, (
        f"image run has unexpected <w:t>: {[t.text for t in img_run._r.findall(qn('w:t'))]}"
    )
    # 文本 run 应包含译文
    t_elements = txt_run._r.findall(qn("w:t"))
    assert any(t.text == "Translated text" for t in t_elements), (
        f"text run should contain 'Translated text', got: {[t.text for t in t_elements]}"
    )
    print("  image run preserved, text in text run")
    print("  PASS")


def test_07_pure_image_para():
    """场景 7：纯图片段落（无文本 run）翻译后图片保留 + 译文在段尾"""
    from lxml import etree
    doc = Document()
    p = doc.add_paragraph()
    # 只添加图片 run，无文本
    img_run = p.add_run()
    drawing = etree.SubElement(img_run._r, qn("w:drawing"))
    drawing.text = "image_data"

    translator = DocxTranslator.__new__(DocxTranslator)
    translator._set_paragraph_text(p, "Translated caption")

    # 图片应保留
    assert len(img_run._r.findall(qn("w:drawing"))) == 1, "image lost"
    # 应有新 run 在段尾含译文
    runs = p.runs
    assert len(runs) >= 2, f"expected new text run, got {len(runs)} runs"
    last_run_text = runs[-1].text
    assert last_run_text == "Translated caption", (
        f"last run text: '{last_run_text}'"
    )
    print("  image preserved, new text run at end")
    print("  PASS")


if __name__ == "__main__":
    tests = [
        test_01_ct_r_clear_content,
        test_04_set_run_text_preserve_media,
        test_02_mono_image_preserved,
        test_03_bilingual_no_image_dup,
        test_06_image_first_run_m2,
        test_07_pure_image_para,
    ]
    passed = failed = 0
    for t in tests:
        label = t.__doc__ or t.__name__
        print(f"\n[{t.__name__}] {label.strip()}")
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            import traceback
            traceback.print_exc()
            failed += 1
    print(f"\n{'='*50}")
    print(f"结果: {passed} PASS, {failed} FAIL")
