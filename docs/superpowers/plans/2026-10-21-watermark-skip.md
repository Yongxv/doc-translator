# 不翻译文件中的水印 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 翻译时自动识别并跳过 PDF 水印（旋转/浅色/超大），保留原样不翻译；同时提供全格式手动关键词跳过。

**Architecture:** 新增可选 `WatermarkOptions` 贯穿 `params → access_ui → pipeline.translate_file → translator.translate`。关键词跳过集中在 `base._collect_and_translate`（四格式通用）；PDF 自动识别在 `PdfTranslator._do_translate` 抽取阶段（唯一有 span 颜色/方向元数据处）做两遍扫描判定。默认 `None`＝旧行为逐字节不变，无 DB/config 变更。

**Tech Stack:** Python 3.13、pymupdf 1.28.2、Streamlit 1.61.1、unittest（无 pytest）。

---

## 关键约束（Windows / 本项目）

- Shell 是 PowerShell，命令分隔用 `;`，**不支持 `&&`**。
- venv Python：`.\.venv\Scripts\python.exe`。
- **无 pytest**：测试用 unittest，运行 `.\.venv\Scripts\python.exe _test_xxx.py`。
- **无 Git**：不初始化、不提交、不重置。每个 Task 的"提交"步骤替换为 **① 改动前对目标文件做 `.bak_wm` 备份；② Task 末尾跑测试全绿作为检查点**。全部完成后统一删除 `.bak_wm` 与临时测试脚本。
- **PowerShell 前台命令常因 stderr 假报 ExitCode=1**：判成败以输出里的 `OK` / `Ran N tests` / `FAILED` 为准，不看退出码。
- **TDD 铁律**：先写失败测试→跑出预期失败→写最小实现→跑绿。禁止先写实现。
- 阈值全部来自用户样例实测（灰 192 / 45° / 100pt vs 黑色水平 10–11pt）。**禁止使用"跨页重复"作判据**（会误杀黑色页眉）。

## 文件结构（本次创建/修改）

- 修改 `backend/translator/base.py`：新增 `WatermarkOptions`；`_collect_and_translate` 关键词过滤；`translate` 签名加 `watermark`。
- 修改 `backend/translator/pdf_translator.py`：模块级检测纯函数；`translate/_do_translate` 两遍扫描 + 自动识别 + 统计。
- 修改 `backend/translator/docx_translator.py` / `pptx_translator.py` / `xlsx_translator.py`：`translate` 加 `watermark` 并透传给 `_collect_and_translate`。
- 修改 `backend/pipeline.py`：`translate_file` 加 `watermark` 透传。
- 修改 `frontend/access_ui.py`：两处 `translate_file` 调用前由 params 构建 `WatermarkOptions`。
- 修改 `frontend/app.py`：水印 UI + params + 结果统计展示。
- 创建 `_test_watermark_skip.py`：unittest + 合成 PDF + MockLLM（临时，末尾删除）。

---

### Task 1: WatermarkOptions 数据类 + matches_keyword

**Files:**
- Modify: `backend/translator/base.py`（在 `TranslationSegment` 类定义之前插入）
- Test: `_test_watermark_skip.py`

- [ ] **Step 1: 备份 + 写失败测试**

先备份：`Copy-Item backend\translator\base.py backend\translator\base.py.bak_wm`

创建 `_test_watermark_skip.py`：

```python
import unittest
from backend.translator.base import WatermarkOptions


class TestWatermarkOptions(unittest.TestCase):
    def test_matches_keyword_contains_case_insensitive(self):
        opts = WatermarkOptions(auto_detect=True, keywords=("Draft", "机密"))
        self.assertTrue(opts.matches_keyword("This is a DRAFT page"))
        self.assertTrue(opts.matches_keyword("内部机密文件"))
        self.assertFalse(opts.matches_keyword("Headlamp assembly"))

    def test_empty_keywords_never_match(self):
        opts = WatermarkOptions(auto_detect=True, keywords=())
        self.assertFalse(opts.matches_keyword("Draft"))
        self.assertFalse(opts.matches_keyword(""))

    def test_defaults(self):
        opts = WatermarkOptions()
        self.assertTrue(opts.auto_detect)
        self.assertEqual(opts.keywords, ())
        self.assertFalse(opts.matches_keyword("anything"))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: FAIL / ERROR —— `ImportError: cannot import name 'WatermarkOptions'`。

- [ ] **Step 3: 最小实现**

在 `backend/translator/base.py` 顶部 import 区，把
`from typing import List, Optional, Callable` 改为
`from typing import List, Optional, Callable, Tuple`，并加 `from dataclasses import dataclass`（若未导入）。

在 `class TranslationSegment:` 定义**之前**插入：

```python
@dataclass(frozen=True)
class WatermarkOptions:
    """水印跳过选项。

    auto_detect: 是否启用 PDF 自动识别（旋转/浅色/超大）。默认 True。
    keywords: 手动水印关键词；整段文本包含任一关键词（不区分大小写）即跳过翻译。
    None（translate_file/translate 未传该对象）表示完全关闭水印逻辑，等价旧行为。
    """
    auto_detect: bool = True
    keywords: Tuple[str, ...] = ()

    def matches_keyword(self, text: str) -> bool:
        """整段文本包含任一关键词即判为水印（不区分大小写）。无关键词恒 False。"""
        if not self.keywords:
            return False
        low = (text or "").lower()
        return any(kw and kw.lower() in low for kw in self.keywords)
```

- [ ] **Step 4: 运行确认通过**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: `Ran 3 tests ... OK`。

- [ ] **Step 5: 检查点**

确认 `.\.venv\Scripts\python.exe -c "import backend.pipeline"` 无导入错误（base 改动未破坏下游 import）。

---

### Task 2: _collect_and_translate 关键词过滤（通用四格式）

**Files:**
- Modify: `backend/translator/base.py:553-570`（`_collect_and_translate` 签名与 `translatable` 构建）
- Test: `_test_watermark_skip.py`（追加）

- [ ] **Step 1: 写失败测试**

在 `_test_watermark_skip.py` 追加：

```python
from backend.translator.base import (
    BaseDocumentTranslator, TranslationSegment, WatermarkOptions,
)


class _FakeEngine:
    batch_size = 25
    max_workers = 1

    class glossary:
        is_loaded = False

    def _translate_batch_with_retry(self, texts, s, t):
        return [f"[译]{x}" for x in texts]


class _DummyTranslator(BaseDocumentTranslator):
    def translate(self, *a, **k):
        raise NotImplementedError


class TestKeywordFiltering(unittest.TestCase):
    def _run(self, watermark):
        called = []

        def make_setter(tag):
            return lambda translated: called.append((tag, translated))

        segs = [
            TranslationSegment("Headlamp requirement", make_setter("body")),
            TranslationSegment("Draft copy", make_setter("wm")),
        ]
        t = _DummyTranslator(_FakeEngine())
        t._collect_and_translate(segs, "en", "zh", None, "翻译", watermark=watermark)
        return called

    def test_keyword_segment_skipped(self):
        called = self._run(WatermarkOptions(auto_detect=False, keywords=("Draft",)))
        tags = [tag for tag, _ in called]
        self.assertIn("body", tags)
        self.assertNotIn("wm", tags)  # 命中关键词的段 setter 未被调用 → 原文保留

    def test_none_watermark_translates_all(self):
        called = self._run(None)
        tags = [tag for tag, _ in called]
        self.assertEqual(sorted(tags), ["body", "wm"])
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: FAIL —— `_collect_and_translate() got an unexpected keyword argument 'watermark'`。

- [ ] **Step 3: 最小实现**

在 `backend/translator/base.py` 修改 `_collect_and_translate` 签名，末尾加参数：

```python
    def _collect_and_translate(
        self,
        segments: List[TranslationSegment],
        source_lang: str,
        target_lang: str,
        progress_callback: Optional[ProgressCallback] = None,
        step_name: str = "翻译",
        watermark: Optional[WatermarkOptions] = None,
    ) -> dict:
```

把
```python
        translatable = [(i, seg) for i, seg in enumerate(segments) if seg.text.strip()]
```
改为
```python
        translatable = [
            (i, seg) for i, seg in enumerate(segments)
            if seg.text.strip()
            and not (watermark is not None and watermark.matches_keyword(seg.text))
        ]
```

- [ ] **Step 4: 运行确认通过**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: 全部 `OK`（Task1 的 3 + Task2 的 2 = 5 tests）。

- [ ] **Step 5: 检查点**

无需额外；`watermark` 默认 None，既有调用方（docx/pptx/xlsx/pdf）不改也照常工作。

---

### Task 3: base.translate 与三个 Office 翻译器签名透传

**Files:**
- Modify: `backend/translator/base.py:527-551`（`translate` 抽象签名）
- Modify: `backend/translator/docx_translator.py:49-57` + `:143`
- Modify: `backend/translator/pptx_translator.py:38-46` + `:130`
- Modify: `backend/translator/xlsx_translator.py:46-54` + `:127`

- [ ] **Step 1: 备份**

```
Copy-Item backend\translator\docx_translator.py backend\translator\docx_translator.py.bak_wm
Copy-Item backend\translator\pptx_translator.py backend\translator\pptx_translator.py.bak_wm
Copy-Item backend\translator\xlsx_translator.py backend\translator\xlsx_translator.py.bak_wm
```

- [ ] **Step 2: 修改 base.translate 抽象签名**

在 `backend/translator/base.py` 的 `def translate(` 参数列表 `output_mode: str = "mono",` 之后加一行
`watermark: Optional[WatermarkOptions] = None,`（docstring 里补一句说明可选水印选项）。

- [ ] **Step 3: 三个 Office 翻译器透传**

对 docx/pptx/xlsx **各做两处**改动（模式完全一致）：

（a）import 区加入（若已从 base import 其它符号，则并入同一行）：
```python
from backend.translator.base import WatermarkOptions
```

（b）`def translate(` 的 `output_mode: str = "mono",` 之后加：
```python
        watermark: Optional[WatermarkOptions] = None,
```
（确认该文件已 `from typing import ... Optional`；三个文件均已用 `Optional[ProgressCallback]`，故已导入。）

（c）把
```python
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档"
        )
```
改为
```python
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )
```

- [ ] **Step 4: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile backend\translator\base.py backend\translator\docx_translator.py backend\translator\pptx_translator.py backend\translator\xlsx_translator.py`
Expected: 无输出（编译成功）。

- [ ] **Step 5: 关键词跳过端到端（Office 通用层）验证**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: 仍 `OK`（Task2 的 `_collect_and_translate` 用例覆盖了 Office 走的同一路径）。

---

### Task 4: PDF 水印检测纯函数（无 pymupdf 依赖）

**Files:**
- Modify: `backend/translator/pdf_translator.py`（模块级常量区，`_get_china_ss_font` 之后、`class PdfTranslator` 之前）
- Test: `_test_watermark_skip.py`（追加）

- [ ] **Step 1: 备份 + 写失败测试**

```
Copy-Item backend\translator\pdf_translator.py backend\translator\pdf_translator.py.bak_wm
```

在 `_test_watermark_skip.py` 追加：

```python
from backend.translator.pdf_translator import (
    _span_is_light, _line_is_rotated, _is_watermark, _extract_block_features,
)


class TestDetectionRules(unittest.TestCase):
    def test_span_is_light(self):
        self.assertTrue(_span_is_light(0xC0C0C0))   # 192,192,192
        self.assertFalse(_span_is_light(0x000000))  # 黑
        self.assertFalse(_span_is_light(0x323232))  # 深灰 50

    def test_line_is_rotated(self):
        self.assertTrue(_line_is_rotated((0.7071, 0.7071)))   # 45°
        self.assertFalse(_line_is_rotated((1.0, 0.0)))        # 水平
        self.assertFalse(_line_is_rotated(None))

    def test_rule_a_rotated_light(self):
        self.assertTrue(_is_watermark(100.0, 1.0, 1.0, 10.0))

    def test_rule_b_oversized_light(self):
        self.assertTrue(_is_watermark(100.0, 1.0, 0.0, 10.0))   # 100>=max(30,40)
        self.assertFalse(_is_watermark(12.0, 1.0, 0.0, 10.0))   # 灰色小字不判

    def test_dark_never_watermark(self):
        self.assertFalse(_is_watermark(100.0, 0.0, 1.0, 10.0))  # 深色旋转（表头）
        self.assertFalse(_is_watermark(100.0, 0.0, 0.0, 10.0))  # 深色超大（大标题）

    def test_extract_features_from_block_dict(self):
        block = {
            "type": 0,
            "lines": [{
                "dir": (0.7071, 0.7071),
                "spans": [{"text": "Draft", "size": 100.0, "color": 0xC0C0C0}],
            }],
        }
        f = _extract_block_features(block)
        self.assertEqual(f["text"], "Draft")
        self.assertEqual(f["max_size"], 100.0)
        self.assertEqual(f["light_ratio"], 1.0)
        self.assertEqual(f["rotated_ratio"], 1.0)
        self.assertEqual(f["first_span_info"], {"size": 100.0, "color": 0xC0C0C0})

    def test_extract_features_empty_block(self):
        self.assertIsNone(_extract_block_features({"type": 0, "lines": []}))
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: ERROR —— `cannot import name '_span_is_light'`（等）。

- [ ] **Step 3: 最小实现**

在 `backend/translator/pdf_translator.py`，`_get_china_ss_font()` 函数之后、`class PdfTranslator` 之前插入：

```python
# ==================== 水印识别（纯函数，便于单测） ====================
# 阈值依据用户样例实测：灰 Draft=RGB(192)/45°/100pt；正文=纯黑/水平/10-11pt。
_LIGHT_MIN_CHANNEL = 128          # 浅色：RGB 三通道最小值 ≥ 128
_ROTATED_DIR_Y_THRESHOLD = 0.05   # 旋转：line dir 的 y 分量绝对值 > 0.05
_WATERMARK_SPAN_RATIO = 0.5       # 块内 span 占比阈值（多数）
_WATERMARK_SIZE_RATIO = 3.0       # 超大：≥ 3× 正文中位字号
_WATERMARK_SIZE_FLOOR_PT = 40.0   # 超大绝对下限，保护小文档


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
        return True  # 规则 A
    threshold = max(_WATERMARK_SIZE_RATIO * median_body_size, _WATERMARK_SIZE_FLOOR_PT)
    return max_size >= threshold  # 规则 B


def _extract_block_features(block: dict):
    """从 get_text('dict') 的文本块聚合水印判定特征与既有样式。

    Returns: None 表示无有效文本；否则 dict(text, max_size, light_ratio,
             rotated_ratio, first_span_info)。
    """
    text_parts: List[str] = []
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
        if line_text_parts:
            text_parts.append("".join(line_text_parts))
    block_text = "\n".join(text_parts).strip()
    if not block_text or span_count == 0:
        return None
    return {
        "text": block_text,
        "max_size": max_size,
        "light_ratio": light_count / span_count,
        "rotated_ratio": rotated_count / span_count,
        "first_span_info": first_span_info,
    }
```

确认文件顶部已 `from typing import List, Optional, Dict, Any`（现有代码已用这些类型）。

- [ ] **Step 4: 运行确认通过**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: 全部 `OK`（累计 12 tests）。

- [ ] **Step 5: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile backend\translator\pdf_translator.py`
Expected: 无输出。

---

### Task 5: PDF _do_translate 两遍扫描 + 自动识别 + 统计

**Files:**
- Modify: `backend/translator/pdf_translator.py:84-267`（`translate` / `_do_translate` 抽取循环 / stats 返回）
- Test: `_test_watermark_skip.py`（追加合成 PDF 集成测试）

- [ ] **Step 1: 写失败测试（含夹具自检）**

在 `_test_watermark_skip.py` 追加。用 MockLLM 记录送入翻译的文本，验证水印未进入翻译、原文保留：

```python
import os
import tempfile
import pymupdf
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator
from backend.glossary.loader import GlossaryManager


class _RecordingLLM:
    """记录所有送入 chat 的 user 文本；返回可解析的 [N] 译文。"""
    def __init__(self):
        self.seen = []
        self.config = type("C", (), {"enable_thinking": False})()

    def chat(self, messages, **kwargs):
        user = next((m["content"] for m in messages if m["role"] == "user"), "")
        self.seen.append(user)
        out = []
        for line in user.splitlines():
            line = line.strip()
            if line[:1] == "[":
                num = line[1:line.index("]")]
                out.append(f"[{num}] 译文{num}")
        return "\n".join(out) or "[1] 译文"


def _make_watermark_pdf(path):
    """合成 PDF：黑色水平 10pt 正文 + 灰色 45° 100pt 'Draft' 水印。"""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "Headlamp assembly requirement", fontsize=10, color=(0, 0, 0))
    page.insert_text((72, 130), "Turn signal module function", fontsize=10, color=(0, 0, 0))
    pivot = pymupdf.Point(297, 421)
    tw = pymupdf.TextWriter(page.rect)
    tw.append((196, 470), "Draft", fontsize=100, font=pymupdf.Font("helv"))
    tw.write_text(page, color=(0.75, 0.75, 0.75), morph=(pivot, pymupdf.Matrix(45)))
    doc.save(path)
    doc.close()


class TestPdfWatermarkIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "in.pdf")
        _make_watermark_pdf(self.src)

    def _fixture_sanity(self):
        """夹具本身必须产出旋转/浅色/超大 span，否则后续断言无意义。"""
        doc = pymupdf.open(self.src)
        found = False
        for page in doc:
            d = page.get_text("dict")
            for b in d["blocks"]:
                if b.get("type", 0) != 0:
                    continue
                for ln in b.get("lines", []):
                    for sp in ln.get("spans", []):
                        if sp.get("text", "").strip() == "Draft":
                            found = True
                            self.assertGreater(abs(ln.get("dir", (1, 0))[1]), 0.5)
                            self.assertGreaterEqual(sp["size"], 99.0)
                            c = sp.get("color", 0)
                            self.assertGreaterEqual(min((c >> 16) & 255, (c >> 8) & 255, c & 255), 128)
        doc.close()
        self.assertTrue(found, "合成 PDF 未产出 Draft 水印 span（夹具无效）")

    def _translate(self, watermark):
        eng = TranslationEngine(llm=_RecordingLLM(), glossary=GlossaryManager(), max_workers=1)
        t = PdfTranslator(eng)
        out = os.path.join(self.tmp, "out.pdf")
        stats = t.translate(self.src, "en", "zh", out, None, "mono", watermark=watermark)
        text = "".join(p.get_text() for p in pymupdf.open(out))
        seen = " ".join(eng.llm.seen)
        return stats, text, seen

    def test_fixture_is_valid(self):
        self._fixture_sanity()

    def test_auto_detect_skips_watermark(self):
        self._fixture_sanity()
        stats, out_text, seen = self._translate(WatermarkOptions(auto_detect=True))
        self.assertGreaterEqual(stats["watermark_skipped_blocks"], 1)
        self.assertIn("Draft", out_text)          # 原文保留
        self.assertNotIn("Draft", seen)           # 未送入翻译
        self.assertIn("Headlamp", seen)           # 正文照常翻译

    def test_auto_detect_off_translates_watermark(self):
        stats, out_text, seen = self._translate(WatermarkOptions(auto_detect=False))
        self.assertEqual(stats["watermark_skipped_blocks"], 0)
        self.assertIn("Draft", seen)              # 关闭后 Draft 进入翻译

    def test_default_none_no_watermark_stat(self):
        stats, out_text, seen = self._translate(None)
        self.assertEqual(stats.get("watermark_skipped_blocks", 0), 0)
        self.assertIn("Draft", seen)

    def test_keyword_skip_pdf(self):
        stats, out_text, seen = self._translate(
            WatermarkOptions(auto_detect=False, keywords=("Headlamp",)))
        self.assertGreaterEqual(stats["watermark_skipped_blocks"], 1)
        self.assertNotIn("Headlamp", seen)
        self.assertIn("Headlamp", out_text)
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py TestPdfWatermarkIntegration`
Expected: FAIL/ERROR —— `translate() got an unexpected keyword argument 'watermark'`（或夹具自检失败，见 Step 3 备注）。

- [ ] **Step 3: 实现两遍扫描**

改 `PdfTranslator.translate` 签名，`output_mode: str = "mono",` 之后加
`watermark: Optional[WatermarkOptions] = None,`，并把它透传给 `self._do_translate(...)`（在 `output_mode,` 之后加 `watermark,`）。

改 `_do_translate` 签名同样加 `watermark: Optional[WatermarkOptions] = None,`（放在 `output_mode` 之后）。

在 import 区把 `WatermarkOptions` 加入 base 的 import；把 `EmptyDocumentError` 也加入（用于"全文皆水印"）。

把 `_do_translate` 中 **L139–L227 的单遍抽取循环**（`for page_idx in range(len(doc)):` 到 `total_blocks += 1` 结束，含 L227 的 `logger.info(...)`）整体替换为两遍扫描：

```python
        # ==================== 第一遍：采集块特征 ====================
        collected = []      # (page_idx, block, block_rect, features)
        body_sizes = []     # 非旋转块的最大字号，用于求正文中位字号
        for page_idx in range(len(doc)):
            page = doc[page_idx]
            text_dict = page.get_text("dict", flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
            for block in text_dict.get("blocks", []):
                if block.get("type", 0) != 0:   # 跳过图片块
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

        # 正文中位字号（规则 B 的相对基准）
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

            # 对齐推断（仅单行块，沿用原逻辑）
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

            first_span_info = feats["first_span_info"]
            font_size = first_span_info["size"] if first_span_info else 12.0
            font_color = (
                self._int_to_rgb(first_span_info["color"])
                if first_span_info else (0, 0, 0)
            )

            meta = {
                "page_idx": page_idx,
                "bbox": block_rect,
                "font_size": font_size,
                "color": font_color,
                "align": block_align,
                "orig_text": block_text,
            }
            block_meta.append(meta)
            meta_idx = len(block_meta) - 1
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
```

- [ ] **Step 4: 修正空文档判定 + stats**

把 L229–L235 的空文档判定：
```python
        if total_blocks == 0:
            raise ValueError(
                "未检测到任何可翻译文本。该 PDF 可能是扫描件/图片型 PDF（无文本层），"
                ...
            )
```
改为**先判有无文本块**，再判"全是水印"：
```python
        if not collected:
            raise ValueError(
                "未检测到任何可翻译文本。该 PDF 可能是扫描件/图片型 PDF（无文本层），"
                "请先用 OCR 工具（如 Adobe Acrobat、WPS）将其转换为可选中文字的 PDF 后重试，"
                "或直接翻译对应的 Word/PPT 源文档。"
            )
        if total_blocks == 0:
            raise EmptyDocumentError("文档内容均为水印，无可翻译正文。")
```

把 `_collect_and_translate` 调用（L241-243）加上 `watermark=watermark`：
```python
        translated = self._collect_and_translate(
            segments, source_lang, target_lang, progress_callback, "翻译文档",
            watermark=watermark,
        )
```

在 stats 返回 dict（L255-267）里加一行：
```python
            "watermark_skipped_blocks": watermark_skipped,
```

- [ ] **Step 5: 运行确认通过**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py TestPdfWatermarkIntegration -v`
Expected: 5 tests `OK`。
> 若 `test_fixture_is_valid` 失败（`TextWriter.write_text(morph=...)` 在本 pymupdf 版本未产出旋转 dir），改用 `page.insert_text((196,470), "Draft", fontsize=100, color=(0.75,0.75,0.75), morph=(pymupdf.Point(297,421), pymupdf.Matrix(45)))` 重建夹具，再跑；夹具必须先自检通过，才继续其余断言。

- [ ] **Step 6: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile backend\translator\pdf_translator.py`
Expected: 无输出。

---

### Task 6: pipeline.translate_file 透传 watermark

**Files:**
- Modify: `backend/pipeline.py:138-250`

- [ ] **Step 1: 备份 + 改签名与调用**

```
Copy-Item backend\pipeline.py backend\pipeline.py.bak_wm
```

import 区加入：`from backend.translator.base import WatermarkOptions`（与现有 base import 合并）。

`translate_file` 参数 `output_mode: str = "mono",` 之后加：
```python
        watermark: Optional[WatermarkOptions] = None,
```
（docstring Args 补一行说明。）

把 L243-250 的 `translator.translate(...)` 调用加 `watermark=watermark,`：
```python
            stats = translator.translate(
                file_path=str(file_path),
                source_lang=source_lang,
                target_lang=target_lang,
                output_path=output_path,
                progress_callback=progress_callback,
                output_mode=output_mode,
                watermark=watermark,
            )
```

- [ ] **Step 2: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile backend\pipeline.py`
Expected: 无输出。

- [ ] **Step 3: 检查点**

Run: `.\.venv\Scripts\python.exe _test_watermark_skip.py`
Expected: 全部 `OK`（默认 None 不影响既有用例）。

---

### Task 7: access_ui 由 params 构建 WatermarkOptions 并下传

**Files:**
- Modify: `frontend/access_ui.py:313-323`（`run_translation_task` 内 translate_file）
- Modify: `frontend/access_ui.py:486-493`（`_run_translation_background` 内 translate_file）

- [ ] **Step 1: 备份 + 加 import 与辅助函数**

```
Copy-Item frontend\access_ui.py frontend\access_ui.py.bak_wm
```

import 区加入：`from backend.translator.base import WatermarkOptions`。

在 `start_translation_task` 之前（模块级）加辅助函数：
```python
def _watermark_from_params(params: dict):
    """由任务 params 构建水印选项；缺键时用默认（auto_detect=True、无关键词）。"""
    return WatermarkOptions(
        auto_detect=bool(params.get("skip_watermark", True)),
        keywords=tuple(params.get("watermark_keywords", ()) or ()),
    )
```

- [ ] **Step 2: 两处 translate_file 调用加 watermark**

`run_translation_task`（L313-323）与 `_run_translation_background`（L486-493）两处 `pipeline.translate_file(...)` 调用，都在 `output_mode=params["layout"],` 之后加：
```python
                watermark=_watermark_from_params(params),
```
（注意缩进与各调用点一致：`run_translation_task` 内为 16 空格，`_run_translation_background` 内为 12 空格——按各文件实际缩进对齐。）

- [ ] **Step 3: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile frontend\access_ui.py`
Expected: 无输出。

- [ ] **Step 4: 既有 access/history 回归**

Run: `.\.venv\Scripts\python.exe _test_history_integration.py`
Expected: `OK`（FakePipeline.translate_file 收 `**kwargs`，新增 watermark 不破坏；params 缺键走默认）。
> 若该测试的 FakePipeline.translate_file 未用 `**kwargs` 而是固定形参，则给它补 `watermark=None` 形参后再跑（属测试适配，不改生产语义）。

---

### Task 8: 前端 UI（水印设置）+ params + 结果统计

**Files:**
- Modify: `frontend/app.py:1122-1157`（选项区 + params）
- Modify: `frontend/app.py`（`render_results` 内 stats 展示处）

- [ ] **Step 1: 备份 + 加水印 UI**

```
Copy-Item frontend\app.py frontend\app.py.bak_wm
```

在 L1122（`output_mode = render_output_mode(file_ext)`）与 L1126（`pdf_strategy = "direct"`）之间，`st.divider()` 之前插入水印设置区：

```python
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
```

- [ ] **Step 2: params 加字段**

在 L1151-1157 的 `params = {...}` 里，`"strategy": pdf_strategy,` 之后加：
```python
                    "skip_watermark": skip_watermark,
                    "watermark_keywords": watermark_keywords,
```

- [ ] **Step 3: 结果统计展示**

定位 stats 展示：
Run: `Select-String -Path frontend\app.py -Pattern "overflow_blocks|skipped_empty_blocks|bilingual_fallback_blocks"`
在 `render_results` 中展示这些统计的相邻位置，追加（保持与既有统计行同样的渲染风格，如 `st.caption`/`st.markdown`）：

```python
    wm_skipped = stats.get("watermark_skipped_blocks", 0) if isinstance(stats, dict) else 0
    if wm_skipped:
        st.caption(f"🚫 已跳过 {wm_skipped} 处水印（未翻译，原样保留）")
```
> 变量名（`stats` / `result`）以 `render_results` 内实际取统计 dict 的变量为准；若统计通过 `result["stats"]` 获取，相应调整。

- [ ] **Step 4: 编译校验**

Run: `.\.venv\Scripts\python.exe -m py_compile frontend\app.py`
Expected: 无输出。

- [ ] **Step 5: 头less 冒烟（可选，若本地服务在跑）**

若本地 dev 服务在运行，`RunPreview` 打开 http://localhost:8502，上传合成/样例 PDF，勾选自动跳过水印，确认结果区出现"已跳过 N 处水印"。否则跳过（Step 9 统一验证）。

---

### Task 9: 全量回归 + 头less 验证 + 清理

**Files:** 无（验证与清理）

- [ ] **Step 1: 全量单元/集成回归**

逐个运行（以输出 `OK` / `Ran N tests` 为准，忽略假报的 ExitCode）：
```
.\.venv\Scripts\python.exe _test_watermark_skip.py
.\.venv\Scripts\python.exe _test_history_integration.py
.\.venv\Scripts\python.exe _test_access_control.py
```
再运行既有 PDF 相关测试（按仓库实际文件名，逐个跑）：
```
Get-ChildItem _test_*.py | Select-Object -ExpandProperty Name
```
对上一步列出的每个 `_test_*.py` 逐一 `.\.venv\Scripts\python.exe <file>`，全部须 `OK`。
Expected: 全绿；`_test_watermark_skip.py` 至少 17 tests OK。

- [ ] **Step 2: 全模块导入校验**

Run: `.\.venv\Scripts\python.exe -c "import backend.pipeline, frontend.access_ui, backend.translator.pdf_translator; print('IMPORT_OK')"`
Expected: 打印 `IMPORT_OK`。

- [ ] **Step 3: 真实样例验证（用户提供的水印 PDF）**

用 `_RecordingLLM` 之外的真实/桩引擎对样例 `sample_request_de.pdf` 跑抽取阶段（可写临时脚本只跑到 stats，不实际调用 LLM：把 MockLLM 注入），断言 `watermark_skipped_blocks >= 1` 且正文块数正常。临时脚本用后删除。
Expected: Draft 被跳过、正文进入翻译。

- [ ] **Step 4: 清理临时产物**

删除 `_test_watermark_skip.py` 及 Step 3 的临时脚本、生成的临时 PDF。
删除所有 `.bak_wm` 备份：
```
Get-ChildItem -Recurse -Filter *.bak_wm | Select-Object FullName
```
逐一确认后用 `Remove-Item` 删除（仅删 `.bak_wm`，不动其它文件）。

- [ ] **Step 5: 交付说明（生产部署提示，不自动执行）**

改动涉及 `backend/` 与 `frontend/` 源码，生产为"代码烤进镜像"：需在 内网服务器 上
`cd /opt/doc-translator; docker compose build; docker compose up -d`。config.yaml/DB 卷不受影响。
（本计划不自动执行部署，等用户确认。）

---

## Self-Review（计划自审结果）

**1. 需求覆盖（对照设计文档）：**
- F1 PDF 自动识别 → Task 4（规则纯函数）+ Task 5（两遍扫描集成）✓
- F2 全格式关键词 → Task 1（matches_keyword）+ Task 2（base 通用过滤）+ Task 3（Office 透传）+ Task 5（PDF 抽取阶段关键词）✓
- F3 保留原样 → Task 5：命中块不建 meta/segment（mono 不擦除、bilingual 不写出）；Task 2：跳过段 setter 不调用 ✓
- F4 统计"已跳过 N 处" → Task 5（stats 加 `watermark_skipped_blocks`）+ Task 8（前端展示）✓
- F5 默认开启可关闭 → Task 8（checkbox value=True）+ Task 1（auto_detect 默认 True）✓
- N1 低误伤 → Task 4/5 的 `test_dark_never_watermark`、`test_rule_b_oversized_light`（灰色小字不判）✓
- N2 不破坏既有 → 全部可选参数默认 None；Task 3/6/7/9 回归 ✓
- N3 无 DB 变更 → Task 7 经 params 内存闭包下传 ✓

**2. 占位符扫描：** 无 TBD/TODO；所有代码步骤含完整代码；前端 stats 变量名以 `render_results` 实际为准（已给 grep 定位步骤，非占位）✓

**3. 类型/命名一致性：** `WatermarkOptions(auto_detect, keywords)`、`matches_keyword`、`_is_watermark`、`_extract_block_features`、`_span_is_light`、`_line_is_rotated`、`_watermark_from_params`、stats 键 `watermark_skipped_blocks`、params 键 `skip_watermark`/`watermark_keywords` —— 全计划前后一致 ✓

**4. 阈值一致性：** `min channel≥128`、`|dir_y|>0.05`、`span 占比≥0.5`、`max(3×median,40pt)` —— 设计文档 §7 与 Task 4 常量一致 ✓
