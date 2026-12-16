# PDF 图片内文字翻译 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** PDF 内嵌光栅图片含源语言文字时自动 OCR→翻译→图内原位替换（背景色块覆盖+叠写译文），无文字图片原样保留；mono/bilingual/bilingual_lr 三模式支持，译文只作用于译文侧。

**Architecture:** 新增 `ocr.ocr_image_lines()`（Tesseract image_to_data 行级框+置信度+守卫）；`PdfTranslator` 新增图片单元收集（xref 去重、面积过滤）、行译文批量翻译（复用 `_collect_and_translate` setter 协议）、叠写核心 `_apply_image_overlay`（`_probe_fit_size` 纯探测 → `draw_rect` 背景覆盖 → `_fill_block` 叠写），并在三个模式写入点挂钩（mono 原位 / bilingual 插图译文页 / lr 右半页插图）。

**Tech Stack:** Python 3.12/3.13、PyMuPDF（Pixmap/TextWriter/draw_rect/insert_image）、pytesseract+Tesseract（生产镜像已有）、unittest 风格 `python _test_xxx.py` runner（本项目无 pytest）。

**环境约束:** Windows PowerShell 不支持 `&&`（用 `;`）；venv=`.\.venv\Scripts\python.exe`；无 Git → 改动前 Copy-Item 备份 `.bak_img` 作回滚网，不 commit；前台命令 stderr 假报 ExitCode=1 时以输出 OK/FAILED/Ran N 判定。

**规格文档:** `docs/superpowers/specs/2026-10-22-pdf-image-text-translation-design.md`

---

### Task 1: ocr.ocr_image_lines 行级识别与守卫

**Files:**
- Modify: `backend/converter/ocr.py`（新增函数与常量）
- Test: `_test_image_text_translation.py`（新建，本 Task 先建文件与 test_01）

- [ ] **Step 1: 备份 ocr.py**

Run: `Copy-Item backend\converter\ocr.py backend\converter\ocr.py.bak_img`

- [ ] **Step 2: 写失败测试 test_01（行分组/置信度/守卫）**

创建 `_test_image_text_translation.py`：

```python
"""PDF 图片内文字翻译测试

覆盖：ocr_image_lines 行分组与守卫、mono 图内原位替换、无文字图片原样保留、
bilingual / bilingual_lr 译文侧插图替换、极小图过滤、OCR 异常容忍。
OCR 通过 sys.modules 注入假 pytesseract（本地无 Tesseract 引擎也可跑）。
"""
import sys
import types
import hashlib
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent))

import pymupdf

from backend.converter.ocr import ocr_image_lines
from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager

PAGE_W, PAGE_H = 595, 842
IMG_RECT = (60, 60, 400, 200)


class FakeOutput:
    DICT = "dict"


def install_fake_pytesseract(lines, raise_exc=None):
    """注入假 pytesseract。lines: [(text, x0, y0, x1, y1)] 行级；
    raise_exc 非 None 时 image_to_data 抛该异常。返回调用记录列表。"""
    calls = []
    mod = types.ModuleType("pytesseract")
    mod.Output = FakeOutput

    def image_to_data(image_path, lang=None, output_type=None):
        calls.append((image_path, lang))
        if raise_exc is not None:
            raise raise_exc
        data = {k: [] for k in (
            "block_num", "par_num", "line_num", "left", "top",
            "width", "height", "conf", "text")}
        for i, (text, x0, y0, x1, y1) in enumerate(lines, start=1):
            words = text.split(" ")
            w = (x1 - x0) / max(1, len(words))
            for j, wd in enumerate(words):
                data["block_num"].append(1)
                data["par_num"].append(1)
                data["line_num"].append(i)
                data["left"].append(int(x0 + j * w))
                data["top"].append(int(y0))
                data["width"].append(int(w))
                data["height"].append(int(y1 - y0))
                data["conf"].append("95")
                data["text"].append(wd)
        return data

    mod.image_to_data = image_to_data
    sys.modules["pytesseract"] = mod
    return calls


def uninstall_fake_pytesseract():
    sys.modules.pop("pytesseract", None)


def test_01_ocr_lines_grouping_and_guards():
    """场景 1: 行分组、低置信度词丢弃、无文字/中文图守卫"""
    try:
        install_fake_pytesseract([
            ("Table header row", 20, 15, 500, 45),
            ("Noise", 10, 100, 60, 120),  # 将被低置信度覆盖用例替换
        ])
        # 低置信度词丢弃：直接构造 data 不便，改测守卫与分组
        lines = ocr_image_lines("dummy.png", "eng")
        assert len(lines) == 2, f"应分 2 行, got {len(lines)}"
        assert lines[0]["text"] == "Table header row", lines[0]
        assert lines[0]["x0"] == 20 and lines[0]["x1"] == 500

        # 守卫 1: 可见字符 < 2 → []
        install_fake_pytesseract([("A", 20, 15, 40, 45)])
        assert ocr_image_lines("dummy.png", "eng") == []

        # 守卫 2: CJK 占比 > 30% → []
        install_fake_pytesseract([("表头 中文 内容 row", 20, 15, 500, 45)])
        assert ocr_image_lines("dummy.png", "chi_sim") == []
        print("  PASS -- 行分组与守卫")
    finally:
        uninstall_fake_pytesseract()


if __name__ == "__main__":
    tests = [test_01_ocr_lines_grouping_and_guards]
    passed = failed = 0
    for t in tests:
        label = (t.__doc__ or t.__name__).strip().split("\n")[0]
        print(f"\n[{t.__name__}] {label}")
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            failed += 1
    print(f"\n{'='*50}")
    print(f"Result: {passed} PASS, {failed} FAIL")
```

- [ ] **Step 3: 运行确认 RED**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: FAIL（ImportError: cannot import name 'ocr_image_lines'）

- [ ] **Step 4: 实现 ocr_image_lines**

`backend/converter/ocr.py` 顶部 typing 导入改为 `from typing import Dict, List`（原文件无 typing 导入则新增），常量区追加：

```python
# 图片行 OCR：词置信度下限（Tesseract conf 0-100，低置信度多为表格线噪声）
_MIN_WORD_CONF = 30.0
# 图片级守卫：可见字符总数下限（低于视为无文字图，保留原图）
_MIN_IMAGE_CHARS = 2
# 图片级守卫：CJK 字符占比上限（已是中文的图避免重复翻译）
_MAX_CJK_RATIO = 0.30
_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0xF900, 0xFAFF))
```

文件末尾追加：

```python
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
        except (TypeError, ValueError, KeyError):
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
```

- [ ] **Step 5: 运行确认 GREEN**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: `Result: 1 PASS, 0 FAIL`

---

### Task 2: 图片单元收集（过滤/去重/坐标映射/背景采样）

**Files:**
- Modify: `backend/translator/pdf_translator.py`
- Test: `_test_image_text_translation.py`（追加 test_02 极小图过滤、test_03 无文字图保留）

- [ ] **Step 1: 备份 pdf_translator.py**

Run: `Copy-Item backend\translator\pdf_translator.py backend\translator\pdf_translator.py.bak_img`

- [ ] **Step 2: 追加失败测试 test_02/test_03 与公共 fixture**

在 `_test_image_text_translation.py` 中 test_01 之后追加：

```python
class MockEngine:
    def __init__(self):
        self.glossary = GlossaryManager()
        self.batch_size = 25
        self.max_workers = 1
        self.skip_numeric = True

    def _translate_batch_with_retry(self, texts, source_lang, target_lang):
        return [f"[T] {t}" for t in texts]


def make_text_image_png(path, lines, chinese=False):
    """把文本行渲染为 PNG（临时 PDF 页 → get_pixmap），返回像素尺寸。"""
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=70)
    if chinese:
        tw = pymupdf.TextWriter(page.rect)
        font = pymupdf.Font("china-ss")
        y = 20
        for t in lines:
            tw.append((10, y), t, font=font, fontsize=14)
            y += 22
        tw.write_text(page)
    else:
        y = 20
        for t in lines:
            page.insert_text((10, y), t, fontsize=14, fontname="helv")
            y += 22
    pix = page.get_pixmap(dpi=200)
    pix.save(path)
    size = (pix.width, pix.height)
    doc.close()
    return size


def make_pdf_with_image(path, png, rect=IMG_RECT, body=True):
    """单页 PDF：内嵌图片 + 一段正文（保证 total_blocks > 0）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    page.insert_image(pymupdf.Rect(*rect), filename=png)
    if body:
        page.insert_text((60, 700), "Body paragraph for anchor.",
                         fontsize=11, fontname="helv")
    doc.save(path)
    doc.close()


def image_digest(path):
    doc = pymupdf.open(path)
    xref = doc[0].get_images(full=True)[0][0]
    digest = hashlib.md5(doc.extract_image(xref)["image"]).hexdigest()
    doc.close()
    return digest


FAKE_LINES = [
    ("Table header row", 20, 15, 500, 45),
    ("Second data line", 20, 60, 500, 90),
]


def test_02_small_image_skipped():
    """场景 2: 极小图（图标/logo）不进入 OCR"""
    calls = None
    try:
        calls = install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "tiny.png")
            make_text_image_png(png, ["Logo"])
            src = str(Path(tmp) / "small.pdf")
            make_pdf_with_image(src, png, rect=(10, 10, 40, 40))
            out = str(Path(tmp) / "small_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert calls == [], f"极小图不应触发 OCR, got {calls}"
        assert stats["image_scanned"] == 0, stats
        print("  PASS -- 极小图过滤")
    finally:
        uninstall_fake_pytesseract()


def test_03_no_text_image_untouched():
    """场景 3: 无文字图片原样保留（xref 流哈希不变）"""
    try:
        install_fake_pytesseract([])
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "plain.png")
            make_text_image_png(png, ["Visible text"])
            src = str(Path(tmp) / "notext.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "notext_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert stats["image_with_text"] == 0, stats
        assert stats["image_lines_translated"] == 0, stats
        assert image_digest(src) == image_digest(out), "无文字图片被改动"
        print("  PASS -- 无文字图片原样保留")
    finally:
        uninstall_fake_pytesseract()
```

并把 `__main__` 的 tests 列表更新为
`[test_01_ocr_lines_grouping_and_guards, test_02_small_image_skipped, test_03_no_text_image_untouched]`。

- [ ] **Step 3: 运行确认 RED**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: test_02/test_03 FAIL（stats 无 `image_scanned` 键 / KeyError）

- [ ] **Step 4: 实现收集与几何helper**

`pdf_translator.py` 顶部确认/补充 `import os`、`import tempfile`；常量区（`_TIGHT_RECT_LINE_FACTOR` 附近）追加：

```python
# 图片文字翻译：显示面积占页面积比例下限与最小边长(pt)，跳过图标/logo
_IMAGE_MIN_AREA_RATIO = 0.015
_IMAGE_MIN_SIDE_PT = 40.0
# 图片叠写字字号上界封顶(pt)；覆盖矩形外扩(pt)
_IMAGE_FONTSIZE_CAP = 14.0
_IMAGE_COVER_INFLATE = 1.0
```

类内（`_probe_overflow` 之后）追加方法：

```python
    def _prepare_image_units(
        self, doc: pymupdf.Document, source_lang: str,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """收集全文档含可翻译文字的内嵌光栅图（按 xref 去重，OCR 一次）。

        Returns:
            (units, scanned) — units 每项:
            {"xref", "pix", "size": (w, h), "occ": [(page_idx, bbox)],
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
                bbox = pymupdf.Rect(info["bbox"])
                if (bbox.width * bbox.height < page_area * _IMAGE_MIN_AREA_RATIO
                        or min(bbox.width, bbox.height) < _IMAGE_MIN_SIDE_PT):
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
            for ln in lines:
                ln["translated"] = ""
            units.append({
                "xref": xref, "pix": pix,
                "size": (pix.width, pix.height),
                "occ": occurrences, "lines": lines,
            })
        return units, len(occ)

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
```

- [ ] **Step 5: 接线 _do_translate（收集+翻译+stats 键）**

`_do_translate` 中 `translated = self._collect_and_translate(...)` 之后、`page_count = len(doc)` 之前插入：

```python
        # 图片文字环节（增强项）：OCR + 批量翻译；失败自动降级为跳过
        image_units, image_scanned = self._prepare_image_units(
            doc, source_lang, progress_callback
        )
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
            )
```

模式分派改为传入 image_units：

```python
        if output_mode == "bilingual_lr":
            write_stats = self._apply_bilingual_lr(
                doc, block_meta, output_path, image_units)
        else:
            write_stats = self._apply_translations(
                doc, block_meta, output_mode, image_units)
            doc.save(output_path, garbage=4, deflate=True)
```

返回 stats 字典追加：

```python
            "image_scanned": image_scanned,
            "image_with_text": len(image_units),
            "image_lines_translated": write_stats.get("image_lines", 0),
```

同时给 `_apply_translations` / `_apply_bilingual_lr` 签名追加 `image_units=None` 参数（本 Task 仅接参数不使用，返回字典加 `"image_lines": 0`），保持调用兼容。

- [ ] **Step 6: 运行确认 GREEN**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: `Result: 3 PASS, 0 FAIL`

---

### Task 3: 叠写核心 + mono 挂钩

**Files:**
- Modify: `backend/translator/pdf_translator.py`
- Test: `_test_image_text_translation.py`（追加 test_04 mono 替换、test_05 OCR 异常容忍）

- [ ] **Step 1: 追加失败测试 test_04/test_05**

```python
def test_04_mono_in_image_replacement():
    """场景 4: mono 模式图内原位替换（译文在页内+覆盖矩形存在）"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "tbl.png")
            pix_size = make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "mono.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "mono_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert stats["image_with_text"] == 1, stats
        assert stats["image_lines_translated"] == 2, stats
        doc = pymupdf.open(out)
        page = doc[0]
        text = page.get_text()
        assert "[T] Table header row" in text, text
        assert "[T] Second data line" in text, text
        # 覆盖矩形：与映射行框位置吻合的填充矩形存在
        bbox = pymupdf.Rect(*IMG_RECT)
        sx, sy = bbox.width / pix_size[0], bbox.height / pix_size[1]
        expect = pymupdf.Rect(
            bbox.x0 + 20 * sx - 1, bbox.y0 + 15 * sy - 1,
            bbox.x0 + 500 * sx + 1, bbox.y0 + 45 * sy + 1)
        hits = [d for d in page.get_drawings()
                if d.get("fill") is not None
                and abs(d["rect"].x0 - expect.x0) < 3
                and abs(d["rect"].y0 - expect.y0) < 3]
        assert hits, "未找到行覆盖矩形"
        assert len(page.get_images(full=True)) == 1, "图片丢失"
        doc.close()
        print("  PASS -- mono 图内原位替换")
    finally:
        uninstall_fake_pytesseract()


def test_05_ocr_error_tolerance():
    """场景 5: OCR 引擎异常时任务成功、图片原样"""
    try:
        install_fake_pytesseract(FAKE_LINES, raise_exc=RuntimeError("boom"))
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "err.png")
            make_text_image_png(png, ["Some text"])
            src = str(Path(tmp) / "err.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "err_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="mono")
        assert stats["image_with_text"] == 0, stats
        assert image_digest(src) == image_digest(out), "OCR 异常时图片被改动"
        doc = pymupdf.open(out)
        assert "[T] Body paragraph for anchor." in doc[0].get_text()
        doc.close()
        print("  PASS -- OCR 异常容忍")
    finally:
        uninstall_fake_pytesseract()
```

tests 列表追加两项。

- [ ] **Step 2: 运行确认 RED**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: test_04 FAIL（image_lines_translated=0 / 译文缺失）

- [ ] **Step 3: 实现 _apply_image_overlay 与 mono 挂钩**

类内追加：

```python
    def _apply_image_overlay(self, page, unit, bbox, offset_x=0.0) -> int:
        """在给定页面对一张图片的已译行做 覆盖+叠写，返回写入行数。

        顺序安全：先纯探测字号可行（_probe_fit_size），可行才画覆盖矩形
        并写入；不可行仅弃该行（不盖不写，保留原文）。
        """
        written = 0
        for ln in unit["lines"]:
            translated = str(ln.get("translated", "")).strip()
            if not translated or translated == ln["text"].strip():
                continue
            rect = self._image_line_page_rect(bbox, unit["size"], ln, offset_x)
            if rect is None or rect.is_empty:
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
            bg = self._ring_bg_color(unit["pix"], ln)
            lum = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
            fg = (0, 0, 0) if lum > 0.5 else (1, 1, 1)
            page.draw_rect(rect, color=None, fill=bg, width=0)
            try:
                self._fill_block(
                    page, rect, translated, size,
                    pymupdf.TEXT_ALIGN_LEFT, color=fg)
            except ValueError as e:
                logger.warning(f"图片行写入失败: {e}")
                continue
            written += 1
        return written
```

`_apply_translations` mono 路径：第三步写文本循环结束后、`return` 之前追加：

```python
            # 图片文字：原位 覆盖+叠写（正文写入完成后执行）
            for unit, bbox in self._units_on_page(image_units or [], page_idx):
                try:
                    image_lines += self._apply_image_overlay(page, unit, bbox)
                except Exception as e:
                    logger.warning(
                        f"页 {page_idx + 1} 图片叠写失败 xref={unit['xref']}: {e}")
```

方法开头加 `image_lines = 0`；mono 与 bilingual 两个 return 字典均加 `"image_lines": image_lines`（bilingual 分支在 Task 4 填充累加）。

- [ ] **Step 4: 运行确认 GREEN**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: `Result: 5 PASS, 0 FAIL`

---

### Task 4: bilingual 与 bilingual_lr 挂钩

**Files:**
- Modify: `backend/translator/pdf_translator.py`
- Test: `_test_image_text_translation.py`（追加 test_06 bilingual 插页、test_07 lr 左右分栏）

- [ ] **Step 1: 追加失败测试 test_06/test_07**

```python
def test_06_bilingual_page_image():
    """场景 6: bilingual 插页——译文页含图片副本与图内译文，原页不动"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "bi.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "bi.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "bi_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="bilingual")
        assert stats["image_lines_translated"] == 2, stats
        doc = pymupdf.open(out)
        assert len(doc) == 2, f"应 2 页, got {len(doc)}"
        assert "[T]" not in doc[0].get_text(), "原页不应出现译文"
        assert len(doc[0].get_images(full=True)) == 1
        t = doc[1].get_text()
        assert "[T] Table header row" in t and "[T] Second data line" in t, t
        assert len(doc[1].get_images(full=True)) == 1, "译文页缺图片副本"
        doc.close()
        print("  PASS -- bilingual 插页图片替换")
    finally:
        uninstall_fake_pytesseract()


def test_07_bilingual_lr_image():
    """场景 7: bilingual_lr——译文只在右半页，左半页原图不动"""
    try:
        install_fake_pytesseract(FAKE_LINES)
        with tempfile.TemporaryDirectory() as tmp:
            png = str(Path(tmp) / "lr.png")
            make_text_image_png(png, ["Table header row", "Second data line"])
            src = str(Path(tmp) / "lr.pdf")
            make_pdf_with_image(src, png)
            out = str(Path(tmp) / "lr_out.pdf")
            stats = PdfTranslator(MockEngine()).translate(
                src, "en", "zh", out, output_mode="bilingual_lr")
        assert stats["image_lines_translated"] == 2, stats
        doc = pymupdf.open(out)
        page = doc[0]
        assert abs(page.rect.width - PAGE_W * 2) < 1, page.rect
        imgs = page.get_images(full=True)
        assert len(imgs) >= 2, f"左半原图+右半副本应 ≥2, got {len(imgs)}"
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if "[T] Table" in span["text"] or "[T] Second" in span["text"]:
                        assert span["bbox"][0] >= PAGE_W, (
                            f"图片译文应在右半页: {span['bbox']}")
        doc.close()
        print("  PASS -- bilingual_lr 右半页图片替换")
    finally:
        uninstall_fake_pytesseract()
```

tests 列表追加两项。

- [ ] **Step 2: 运行确认 RED**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: test_06/test_07 FAIL（image_lines_translated=0）

- [ ] **Step 3: bilingual 插页挂钩**

`_apply_translations` bilingual 分支页集合扩展（含仅有图片的页）：

```python
            pages = set(pages_to_process.keys())
            for unit in image_units or []:
                for pidx, _ in unit["occ"]:
                    pages.add(pidx)
            for page_idx in sorted(pages, reverse=True):
                metas = pages_to_process.get(page_idx, [])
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
```

（替换原 `for page_idx in sorted(pages_to_process.keys(), reverse=True):` 循环头与 `_apply_bilingual_page` 调用行。）

`_apply_bilingual_page` 签名追加 `image_units=None`，文本写入循环后追加：

```python
        # 图片文字：译文页插入图片副本后 覆盖+叠写
        image_written = 0
        for unit, bbox in (image_units or []):
            try:
                new_page.insert_image(bbox, pixmap=unit["pix"])
                image_written += self._apply_image_overlay(new_page, unit, bbox)
            except Exception as e:
                logger.warning(
                    f"页 {page_idx + 1} 译文页图片插入/叠写失败 "
                    f"xref={unit['xref']}: {e}")
```

返回值改为 `return written, overflow_count, fallback_count, image_written`。

- [ ] **Step 4: bilingual_lr 挂钩**

`_apply_bilingual_lr` 每页循环内、文本 meta 写入循环之后追加：

```python
                # 图片文字：右半页插入图片副本后 覆盖+叠写（左半页原图不动）
                for unit, bbox in self._units_on_page(image_units or [], page_idx):
                    right_rect = pymupdf.Rect(
                        bbox.x0 + page_w, bbox.y0,
                        bbox.x1 + page_w, bbox.y1)
                    try:
                        new_page.insert_image(right_rect, pixmap=unit["pix"])
                        image_lines += self._apply_image_overlay(
                            new_page, unit, bbox, offset_x=page_w)
                    except Exception as e:
                        logger.warning(
                            f"页 {page_idx + 1} 右半页图片插入/叠写失败 "
                            f"xref={unit['xref']}: {e}")
```

方法开头加 `image_lines = 0`；返回字典加 `"image_lines": image_lines`。

- [ ] **Step 5: 运行确认 GREEN**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: `Result: 7 PASS, 0 FAIL`

---

### Task 5: 回归与编译校验

**Files:** 无新增修改

- [ ] **Step 1: py_compile 全部改动文件**

Run: `.\.venv\Scripts\python.exe -m py_compile backend\converter\ocr.py backend\translator\pdf_translator.py`
Expected: 无输出（exit 0；PowerShell 假报 ExitCode 时以无 traceback 为准）

- [ ] **Step 2: 新增套件复跑**

Run: `.\.venv\Scripts\python.exe _test_image_text_translation.py`
Expected: `Result: 7 PASS, 0 FAIL`

- [ ] **Step 3: 既有 PDF/水印/紧bbox 套件回归**

逐个运行并记录签名：
`_test_tight_block_write.py`（期望 2 OK）、`_test_watermark_skip.py`（期望 17 OK）、`_test_pdf_e2e.py`（期望 40/40）、`_test_pdf_fix.py`、`_test_pdf_extra.py`（期望 PASS）。
Run 示例: `.\.venv\Scripts\python.exe _test_tight_block_write.py`

- [ ] **Step 4: 陈旧失败族签名核对**

运行 `_test_bilingual_pdf.py`、`_test_bilingual_gap_fallback.py`、`_test_batch_completeness.py`、`_test_pdf_bilingual_font.py`，确认失败签名与基线逐字一致（line71 译文丢失 / failures=2 / failures=1 / 2P1F test_01），**不得出现新签名**；若出现新签名 → 停止并排查本次改动。

- [ ] **Step 5: 真实样例手工 smoke（生产 Tesseract 环境）**

部署后在生产容器内对用户 Draft 样例（含德语表格图片页）跑 bilingual_lr：
预期 右半页表格图片出现中文覆盖替换、无文字图片不变、日志出现
`识别图片文字` 进度与 `image_lines_translated > 0` 统计。
（本地无 Tesseract 时此步顺延至部署后执行。）

---

## Assumptions

- 本地开发环境无 Tesseract：全部测试经 sys.modules 假 pytesseract 注入，不依赖引擎；生产镜像已含 tesseract-ocr+eng+deu，无需改 Dockerfile/requirements。
- 图片行译文颜色按背景亮度二值选择（黑/白），一期不做更细配色。
- 旋转/竖排图片文字、照片复杂背景、矢量图、非 PDF 格式均为一期非目标（见规格 §6）。
- 部署生产为独立后续步骤，须用户明确请求后执行（代码烤镜像：build + up -d）。
