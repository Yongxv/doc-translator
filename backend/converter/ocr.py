"""
扫描件 OCR 模块 — 无文字层 PDF 的本地识别与重建

用途：
  上传的 PDF 若为扫描件/图片型（无可提取文字层），直接解析只能得到
  图片、0 段文字，翻译器无内容可译，会静默返回未翻译的原文档。
  本模块在翻译前检测文字层，对无文字层 PDF 走 OCR：逐页渲染为图片 →
  Tesseract 本地离线识别（符合“数据不出内网”约束）→ 重建为可翻译 DOCX，
  再交现有 DocxTranslator 翻译。

约束：
  - 仅识别“源语言”（英/德等拉丁字母）；中文由后续大模型翻译生成。
  - 识别不到有效文字时抛 OcrError，绝不静默成功。
  - OCR 调用点收敛在 _ocr_image_file，便于测试 mock、且未安装引擎时给清晰报错。
"""
import logging
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

import pymupdf
import docx

logger = logging.getLogger(__name__)


class OcrError(Exception):
    """OCR 识别失败或无有效结果。"""


class OcrEmptyError(OcrError):
    """OCR 运行正常但未识别出有效文字（扫描件模糊/空白）。

    与一般 OcrError（引擎缺失、PDF 损坏）区分，供上层映射为专用的
    “扫描件无法识别”失败提示，而非笼统的“翻译失败请重试”。
    """


# 源语言 → Tesseract 语言包（当前生产仅装 eng/deu；其余为前向兼容映射）
_TESS_LANG = {"en": "eng", "de": "deu", "zh": "chi_sim", "ja": "jpn"}
_DEFAULT_TESS_LANG = "eng"

# 渲染分辨率：300dpi 是 OCR 精度与速度的常用平衡点
_RENDER_DPI = 300
# 判定“有文字层”的阈值：平均每页可提取字符数下限（远低于正常文字型PDF）
_MIN_CHARS_PER_PAGE = 10
# OCR 结果至少要有这么多可见字符，否则视为识别失败
_MIN_TOTAL_CHARS = 1
# 判定 docx “有文字”的总字符阈值（低于此值且含图片→视为图片型扫描件）
_MIN_DOCX_TEXT_CHARS = 10
# Tesseract 可直接识别的光栅图片格式（emf/wmf 等矢量图不支持，跳过）
_SUPPORTED_OCR_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}

# 图片行 OCR：词置信度下限（Tesseract conf 0-100，低置信度多为表格线噪声）
_MIN_WORD_CONF = 30.0
# 图片级守卫：可见字符总数下限（低于视为无文字图，保留原图）
_MIN_IMAGE_CHARS = 2
# 图片级守卫：CJK 字符占比上限（已是中文的图避免重复翻译）
_MAX_CJK_RATIO = 0.30
_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0xF900, 0xFAFF))


def pdf_has_text_layer(pdf_path) -> bool:
    """判断 PDF 是否含可提取文字层；扫描件/图片型返回 False。

    Raises:
        OcrError: PDF 无法打开（加密/损坏）。
    """
    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise OcrError(f"无法打开 PDF（可能已加密或损坏）：{e}") from e
    try:
        page_count = doc.page_count
        if page_count == 0:
            return False
        total = 0
        for page in doc:
            total += len(page.get_text("text").strip())
    finally:
        doc.close()
    return total >= _MIN_CHARS_PER_PAGE * page_count


def _ocr_image_file(image_path: str, tess_lang: str) -> str:
    """对单张图片调用 Tesseract 识别，返回文本。

    独立成函数以便测试 mock，并在未安装 pytesseract/Tesseract 引擎时
    统一收敛为 OcrError（清晰报错，而非隐晦的 ImportError。
    """
    try:
        import pytesseract
    except ImportError as e:
        raise OcrError("OCR 组件未安装（pytesseract），无法识别扫描件。") from e
    try:
        return pytesseract.image_to_string(image_path, lang=tess_lang)
    except Exception as e:
        raise OcrError(
            f"OCR 识别失败（可能未安装 Tesseract 引擎或缺少 {tess_lang} 语言包）：{e}"
        ) from e


def ocr_pdf_to_docx(pdf_path: str, output_dir=None, source_lang: str = "en") -> str:
    """将无文字层 PDF 逐页 OCR 识别并重建为 DOCX，返回 DOCX 路径。

    Args:
        pdf_path: 扫描件 PDF 路径
        output_dir: 输出目录（None 则系统临时目录）
        source_lang: 源语言代码，用于选择 Tesseract 语言包

    Returns:
        重建的 DOCX 绝对路径（仅含识别出的文字段落，不保留原扫描排版）

    Raises:
        OcrError: 无法打开 PDF、OCR 组件缺失、或未识别出有效文字。
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise OcrError(f"PDF 文件不存在: {pdf_path}")

    tess_lang = _TESS_LANG.get((source_lang or "").lower(), _DEFAULT_TESS_LANG)

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise OcrError(f"无法打开 PDF（可能已加密或损坏）：{e}") from e

    if output_dir is None:
        output_dir = tempfile.gettempdir()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    docx_path = out_dir / f"{pdf_path.stem}.docx"

    logger.info(
        f"检测到无文字层PDF，启动本地OCR识别（{doc.page_count} 页，lang={tess_lang}）")
    t0 = time.time()
    page_texts = []
    try:
        with tempfile.TemporaryDirectory() as imgdir:
            for i, page in enumerate(doc):
                pix = page.get_pixmap(dpi=_RENDER_DPI)
                img_path = os.path.join(imgdir, f"page_{i:04d}.png")
                pix.save(img_path)
                page_texts.append(_ocr_image_file(img_path, tess_lang) or "")
    finally:
        doc.close()

    # 重建 DOCX：按识别文本的行拆分为段落，跳过空行，保留页序
    out = docx.Document()
    total_chars = 0
    for text in page_texts:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            out.add_paragraph(line)
            total_chars += len(line)

    if total_chars < _MIN_TOTAL_CHARS:
        try:
            docx_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise OcrEmptyError(
            "未能从扫描件识别出有效文字，请确认扫描件清晰度，"
            "或改用含可复制文字层的 PDF。")

    out.save(str(docx_path))
    logger.info(
        f"OCR识别完成: {pdf_path.name} → {docx_path.name} "
        f"（{total_chars} 字符，耗时 {time.time() - t0:.1f}s）")
    return str(docx_path)


def docx_text_length(docx_path) -> int:
    """统计 docx 正文与表格中可提取的文字总长度（去首尾空白）。"""
    try:
        d = docx.Document(str(docx_path))
    except Exception as e:
        raise OcrError(f"无法打开 Word 文档（可能已加密或损坏）：{e}") from e
    total = 0
    for p in d.paragraphs:
        total += len(p.text.strip())
    for table in d.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    total += len(p.text.strip())
    return total


def docx_has_text(docx_path) -> bool:
    """判断 Word 文档是否含可翻译文字；图片型（扫描贴图）返回 False。"""
    return docx_text_length(docx_path) >= _MIN_DOCX_TEXT_CHARS


# OLE2 复合文档魔数：旧版 Word 97-2003(.doc) 与加密 Office 包均以它开头。
_LEGACY_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def docx_format_problem(docx_path) -> Optional[str]:
    """探测“扩展名为 .docx”的文件真实内容，返回问题类型或 None。

    用户常把旧版 Word（.doc）或损坏文件直接改名为 .docx 上传，python-docx
    只会抛 PackageNotFoundError，无法区分“不存在/不是 ZIP/旧版”。此处按
    魔数先行判定，供上层给出可操作提示：
      - "legacy_doc"  ：OLE2 复合文档，实为旧版 .doc 或加密包
      - "broken_docx" ：既非 OLE2 也不是含 word/document.xml 的合法 ZIP
    合法 .docx 返回 None。
    """
    path = str(docx_path)
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return "broken_docx"
    if head == _LEGACY_OLE2_MAGIC:
        return "legacy_doc"
    if not zipfile.is_zipfile(path):
        return "broken_docx"
    try:
        with zipfile.ZipFile(path) as z:
            if "word/document.xml" not in z.namelist():
                return "broken_docx"
    except (zipfile.BadZipFile, OSError):
        return "broken_docx"
    return None


def _natural_key(name: str):
    """自然排序键：image2 < image10（按文件名中的数字）。"""
    return [int(t) if t.isdigit() else t.lower()
            for t in re.split(r"(\d+)", os.path.basename(name))]


def _extract_docx_images(docx_path, out_dir) -> list:
    """从 docx 中提取内嵌光栅图片（按自然顺序），返回本地图片路径列表。

    仅提取 Tesseract 可识别的格式；emf/wmf 等矢量图跳过。
    """
    paths = []
    with zipfile.ZipFile(str(docx_path)) as z:
        media = sorted(
            (n for n in z.namelist()
             if n.startswith("word/media/")
             and os.path.splitext(n)[1].lower() in _SUPPORTED_OCR_EXTS),
            key=_natural_key,
        )
        for i, n in enumerate(media):
            ext = os.path.splitext(n)[1].lower()
            p = os.path.join(out_dir, f"img_{i:04d}{ext}")
            with open(p, "wb") as f:
                f.write(z.read(n))
            paths.append(p)
    return paths


def ocr_docx_to_docx(docx_path: str, output_dir=None, source_lang: str = "en") -> str:
    """将图片型 Word（内嵌整页扫描图、无可提取文字）逐图 OCR 并重建为 DOCX。

    Args:
        docx_path: 图片型 Word 文档路径
        output_dir: 输出目录（None 则系统临时目录）
        source_lang: 源语言代码，用于选择 Tesseract 语言包

    Returns:
        重建的 DOCX 路径（文件名 <stem>_ocr.docx，仅含识别出的文字段落）

    Raises:
        OcrError: 无法打开文档、OCR 组件缺失。
        OcrEmptyError: 文档无可识别图片，或图片中未识别出有效文字。
    """
    docx_path = Path(docx_path)
    if not docx_path.exists():
        raise OcrError(f"Word 文档不存在: {docx_path}")

    tess_lang = _TESS_LANG.get((source_lang or "").lower(), _DEFAULT_TESS_LANG)
    out_dir = Path(output_dir) if output_dir else Path(tempfile.gettempdir())
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{docx_path.stem}_ocr.docx"

    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        images = _extract_docx_images(docx_path, tmp)
        if not images:
            raise OcrEmptyError(
                "文档未提取到可翻译文字，也没有可识别的内嵌图片。")
        logger.info(
            f"检测到图片型Word，启动本地OCR识别（{len(images)} 张图，lang={tess_lang}）")
        page_texts = [_ocr_image_file(img, tess_lang) or "" for img in images]

    out = docx.Document()
    total_chars = 0
    for text in page_texts:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            out.add_paragraph(line)
            total_chars += len(line)

    if total_chars < _MIN_TOTAL_CHARS:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise OcrEmptyError(
            "未能从文档图片中识别出有效文字，请确认扫描件清晰度，"
            "或改用含可复制文字的文档。")

    out.save(str(out_path))
    logger.info(
        f"图片型Word OCR完成: {docx_path.name} → {out_path.name} "
        f"（{total_chars} 字符，耗时 {time.time() - t0:.1f}s）")
    return str(out_path)


def _cjk_ratio(text: str) -> float:
    """统计文本中 CJK 字符占非空白字符的比例。"""
    chars = [ch for ch in text if not ch.isspace()]
    if not chars:
        return 0.0
    cjk = sum(
        1 for ch in chars
        if any(lo <= ord(ch) <= hi for lo, hi in _CJK_RANGES)
    )
    return cjk / len(chars)


def ocr_image_lines(image_path: str, tess_lang: str) -> List[Dict]:
    """OCR 单张图片，返回行级文本框（像素坐标）。

    Returns:
        [{"text", "x0", "y0", "x1", "y1"}, ...] 按阅读序排序；
        空列表 = 图片无可翻译文字（调用方保留原图）。

    Raises:
        OcrError: pytesseract 缺失或识别调用失败。
    """
    try:
        import pytesseract
    except ImportError as e:
        raise OcrError("OCR 组件未安装（pytesseract），无法识别图片文字。") from e
    try:
        data = pytesseract.image_to_data(
            image_path, lang=tess_lang, output_type=pytesseract.Output.DICT
        )
    except Exception as e:
        raise OcrError(f"OCR 识别失败（可能未安装 Tesseract 引擎或缺少 {tess_lang} 语言包）：{e}") from e

    lines: Dict[tuple, Dict] = {}
    for i in range(len(data.get("text", []))):
        word = str(data["text"][i] or "").strip()
        if not word:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError, KeyError, IndexError):
            conf = -1.0
        if conf < _MIN_WORD_CONF:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        x0 = int(data["left"][i])
        y0 = int(data["top"][i])
        x1 = x0 + int(data["width"][i])
        y1 = y0 + int(data["height"][i])
        ent = lines.setdefault(
            key, {"text": [], "x0": x0, "y0": y0, "x1": x1, "y1": y1})
        ent["text"].append(word)
        ent["x0"] = min(ent["x0"], x0)
        ent["y0"] = min(ent["y0"], y0)
        ent["x1"] = max(ent["x1"], x1)
        ent["y1"] = max(ent["y1"], y1)

    out = []
    total_chars = 0
    for ent in lines.values():
        text = " ".join(ent["text"])
        total_chars += len(text.replace(" ", ""))
        out.append({"text": text, "x0": ent["x0"], "y0": ent["y0"],
                    "x1": ent["x1"], "y1": ent["y1"]})
    if total_chars < _MIN_IMAGE_CHARS:
        return []
    if _cjk_ratio(" ".join(e["text"] for e in out)) > _MAX_CJK_RATIO:
        return []
    out.sort(key=lambda e: (e["y0"], e["x0"]))
    return out
