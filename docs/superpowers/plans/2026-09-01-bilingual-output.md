# 双语对照输出功能实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 四种格式（Word/PPT/Excel/PDF）支持"原文在上、译文在下"双语对照输出，UI 可选、默认纯译文。

**Architecture:** `output_mode`（`"mono"` 默认 / `"bilingual"`）从 UI → `Pipeline.translate_file()` → 各翻译器 `translate()` 贯穿传递；翻译逻辑（`_collect_and_translate`）不动，模式只影响各翻译器的写入策略（setter 一侧）。PDF 双语模式跳过 redaction，译文写入原文本块下方间隙（复用现有 `_write_translation` 字号降级链）。

**Tech Stack:** python-docx / python-pptx / openpyxl / PyMuPDF (pymupdf) / Streamlit

**环境说明:** 项目无 git 仓库，跳过 commit 步骤；每个任务以"测试运行通过"为完成检查点。测试为脚本式（`python _test_xxx.py`，断言失败非零退出），沿用项目现有测试惯例（见 `_test_pdf_e2e.py`）。

**设计文档:** `docs/superpowers/specs/2026-09-01-bilingual-output-design.md`

---

## 文件结构

| 文件 | 操作 | 职责 |
|---|---|---|
| `backend/translator/docx_translator.py` | 修改 | Word 双语 setter（深拷贝段落 XML 插入译文段落） |
| `backend/translator/pptx_translator.py` | 修改 | PPT 双语 setter（同型） |
| `backend/translator/xlsx_translator.py` | 修改 | Excel 双语 setter（单元格两行 + 自动换行 + 行高） |
| `backend/translator/pdf_translator.py` | 修改 | PDF 双语：跳过 redaction + 下方间隙写入 + `orig_text` 元数据 |
| `backend/translator/base.py` | 修改 | 基类 `translate` 抽象签名加 `output_mode` |
| `backend/pipeline.py` | 修改 | `translate_file` 增加 `output_mode` 透传 |
| `frontend/app.py` | 修改 | 输出模式单选 + `_bilingual` 文件名后缀 + 透传 |
| `_test_bilingual_docx.py` 等 5 个 | 新建 | 各任务测试脚本 |
| `HANDOVER.md` | 修改 | 功能说明同步 |

通用规则（全格式）：译文为空或译文 == 原文时跳过追加，原文保留。

---

### Task 1: Word 双语对照

**Files:**
- Modify: `backend/translator/docx_translator.py`
- Test: `_test_bilingual_docx.py`

- [ ] **Step 1: 写失败测试**

创建 `_test_bilingual_docx.py`：

```python
"""Word 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import docx
from docx.shared import RGBColor

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.docx_translator import DocxTranslator


class MockLLM:
    """确定性 Mock：每段返回 译文内容N"""
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


def build_docx(path):
    doc = docx.Document()
    doc.add_paragraph("First paragraph about headlamp")
    p2 = doc.add_paragraph()
    run = p2.add_run("Bold red paragraph")
    run.bold = True
    run.font.color.rgb = RGBColor(0xFF, 0x00, 0x00)
    doc.add_paragraph("Third paragraph about signal")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "Cell one"
    table.cell(0, 1).text = "Cell two"
    doc.save(path)


def make_translator():
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    return DocxTranslator(engine)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.docx"), os.path.join(tmpdir, "out.docx")

    # ---- 场景 1: 双语对照 ----
    build_docx(src)
    make_translator().translate(src, "en", "zh", out, output_mode="bilingual")

    d = docx.Document(out)
    texts = [p.text for p in d.paragraphs]
    # 原文保留 + 译文紧跟其后（原文在上、译文在下）
    assert texts[0] == "First paragraph about headlamp", texts[:6]
    assert texts[1] == "译文内容1", texts[:6]
    assert texts[2] == "Bold red paragraph", texts[:6]
    assert texts[3] == "译文内容2", texts[:6]
    assert len(texts) == 6, f"段落数应为 3×2=6, 实际 {len(texts)}: {texts}"
    # 样式保留：译文段落继承原段的加粗 + 红色
    assert d.paragraphs[3].runs[0].bold is True
    assert d.paragraphs[3].runs[0].font.color.rgb == RGBColor(0xFF, 0x00, 0x00)
    # 表格单元格同样成对
    cell_paras = d.tables[0].cell(0, 0).paragraphs
    assert [p.text for p in cell_paras] == ["Cell one", "译文内容4"], \
        [p.text for p in cell_paras]
    print("场景 1 PASS: 双语对照（段落成对、原文保留、样式一致、表格覆盖）")

    # ---- 场景 2: 默认 mono 回归 ----
    src2, out2 = os.path.join(tmpdir, "in2.docx"), os.path.join(tmpdir, "out2.docx")
    build_docx(src2)
    make_translator().translate(src2, "en", "zh", out2)  # 不传 output_mode
    d2 = docx.Document(out2)
    texts2 = [p.text for p in d2.paragraphs]
    assert texts2 == ["译文内容1", "译文内容2", "译文内容3"], texts2
    print("场景 2 PASS: 默认 mono 行为不变")
    print("ALL DOCX BILINGUAL TESTS PASSED")
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv\Scripts\python.exe _test_bilingual_docx.py`
Expected: `TypeError: DocxTranslator.translate() got an unexpected keyword argument 'output_mode'`

- [ ] **Step 3: 实现 docx_translator.py**

3a. 顶部 import 区（现有 `import docx` 附近）加：

```python
import copy

from docx.text.paragraph import Paragraph
```

3b. `translate()` 签名（现第 35-42 行）加参数：

```python
    def translate(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: str,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
    ) -> dict:
```

3c. `doc = docx.Document(file_path)` 与 `segments = []` 之后、收集正文段落之前，插入写入策略选择：

```python
        # 输出模式决定写入策略：mono 替换原文本；bilingual 原文后追加译文段落
        if output_mode == "bilingual":
            set_text = self._set_paragraph_text_bilingual
        else:
            set_text = self._set_paragraph_text
```

3d. 三处 segment 创建点（正文段落、表格单元格、页眉页脚，均形如 `setter=lambda translated, p=para: self._set_paragraph_text(p, translated)`）统一改为：

```python
            seg = TranslationSegment(
                text=text,
                setter=lambda translated, p=para, fn=set_text: fn(p, translated),
            )
```

（注意保持各处原有缩进层级。）

3e. 文件末尾 `_set_paragraph_text` 之后新增方法：

```python
    def _set_paragraph_text_bilingual(self, para, translated_text: str):
        """
        双语对照：保留原段落，在其后插入同样式的译文段落。
        深拷贝原段落 XML（含字体/字号/颜色/对齐/缩进/项目符号），样式 100% 保留。
        """
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        if text == para.text.strip():
            return  # 译文与原文相同（无需翻译的内容），跳过追加
        new_p = copy.deepcopy(para._p)
        para._p.addnext(new_p)
        new_para = Paragraph(new_p, para._parent)
        self._set_paragraph_text(new_para, text)
```

- [ ] **Step 4: 运行确认通过**

Run: `.venv\Scripts\python.exe _test_bilingual_docx.py`
Expected: `ALL DOCX BILINGUAL TESTS PASSED`

---

### Task 2: PPT 双语对照

**Files:**
- Modify: `backend/translator/pptx_translator.py`
- Test: `_test_bilingual_pptx.py`

- [ ] **Step 1: 写失败测试**

创建 `_test_bilingual_pptx.py`：

```python
"""PPT 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pptx
from pptx.util import Inches

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pptx_translator import PptxTranslator


class MockLLM:
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


def build_pptx(path):
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # 空白版式
    box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(5), Inches(1.5))
    tf = box.text_frame
    tf.text = "Hello headlamp world"
    p2 = tf.add_paragraph()
    p2.text = "Second line signal"
    shape = slide.shapes.add_table(2, 2, Inches(0.5), Inches(3), Inches(5), Inches(1.5))
    table = shape.table
    table.cell(0, 0).text = "Header A"
    table.cell(0, 1).text = "Header B"
    table.cell(1, 0).text = "Data one"
    table.cell(1, 1).text = "Data two"
    prs.save(path)


def make_translator():
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    return PptxTranslator(engine)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.pptx"), os.path.join(tmpdir, "out.pptx")

    # ---- 场景 1: 双语对照 ----
    build_pptx(src)
    make_translator().translate(src, "en", "zh", out, output_mode="bilingual")

    prs = pptx.Presentation(out)
    slide = prs.slides[0]
    texts = []
    for shape in slide.shapes:
        if shape.has_text_frame:
            texts = [p.text for p in shape.text_frame.paragraphs]
    assert texts == ["Hello headlamp world", "译文内容1",
                     "Second line signal", "译文内容2"], texts
    # 表格单元格成对
    table = [s for s in slide.shapes if s.has_table][0].table
    cell_paras = table.cell(0, 0).text_frame.paragraphs
    assert [p.text for p in cell_paras] == ["Header A", "译文内容3"], \
        [p.text for p in cell_paras]
    print("场景 1 PASS: 双语对照（文本框+表格段落成对、原文保留）")

    # ---- 场景 2: 默认 mono 回归 ----
    src2, out2 = os.path.join(tmpdir, "in2.pptx"), os.path.join(tmpdir, "out2.pptx")
    build_pptx(src2)
    make_translator().translate(src2, "en", "zh", out2)
    prs2 = pptx.Presentation(out2)
    tb_texts = []
    for shape in prs2.slides[0].shapes:
        if shape.has_text_frame:
            tb_texts = [p.text for p in shape.text_frame.paragraphs]
    assert tb_texts == ["译文内容1", "译文内容2"], tb_texts
    print("场景 2 PASS: 默认 mono 行为不变")
    print("ALL PPTX BILINGUAL TESTS PASSED")
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv\Scripts\python.exe _test_bilingual_pptx.py`
Expected: `TypeError: PptxTranslator.translate() got an unexpected keyword argument 'output_mode'`

- [ ] **Step 3: 实现 pptx_translator.py**

3a. 顶部 import 区（现有 `from pptx.util import Pt` 附近）加：

```python
import copy

from pptx.text.text import _Paragraph
```

3b. `translate()` 签名加 `output_mode: str = "mono"`（同 Task 1 3b）。

3c. `prs = pptx.Presentation(file_path)` 与 `segments = []` 之后加：

```python
        # 输出模式决定写入策略：mono 替换原文本；bilingual 原文后追加译文段落
        if output_mode == "bilingual":
            set_text = self._set_paragraph_text_bilingual
        else:
            set_text = self._set_paragraph_text
```

3d. `translate()` 内两处 segment 创建点（文本框段落、表格单元格段落）统一改为：

```python
                        seg = TranslationSegment(
                            text=text,
                            setter=lambda translated, p=para, fn=set_text: fn(p, translated),
                        )
```

3e. `_collect_group_shapes` 签名改为接收 setter 并在内部两处创建点使用：

```python
    def _collect_group_shapes(self, group_shape, segments: list, set_text) -> int:
```

内部两处 `seg = TranslationSegment(...)` 同样改为 `setter=lambda translated, p=para, fn=set_text: fn(p, translated)`。

调用点（`translate()` 内）改为：

```python
                if shape.shape_type == 6:  # MSO_SHAPE_TYPE.GROUP
                    group_count = self._collect_group_shapes(shape, segments, set_text)
```

3f. 文件末尾 `_set_paragraph_text` 之后新增：

```python
    def _set_paragraph_text_bilingual(self, para, translated_text: str):
        """
        双语对照：保留原段落，在其后插入同样式的译文段落。
        深拷贝原段落 XML（含字体/字号/颜色/对齐/项目符号），样式 100% 保留。
        """
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        if text == para.text.strip():
            return  # 译文与原文相同，跳过追加
        new_p = copy.deepcopy(para._p)
        para._p.addnext(new_p)
        new_para = _Paragraph(new_p, para._parent)
        self._set_paragraph_text(new_para, text)
```

- [ ] **Step 4: 运行确认通过**

Run: `.venv\Scripts\python.exe _test_bilingual_pptx.py`
Expected: `ALL PPTX BILINGUAL TESTS PASSED`

---

### Task 3: Excel 双语对照

**Files:**
- Modify: `backend/translator/xlsx_translator.py`
- Test: `_test_bilingual_xlsx.py`

- [ ] **Step 1: 写失败测试**

创建 `_test_bilingual_xlsx.py`：

```python
"""Excel 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import openpyxl

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.xlsx_translator import XlsxTranslator


class MockLLM:
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


class EchoLLM:
    """原样返回原文（模拟无需翻译的内容）"""
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] {t}" for n, t in nums)


def build_xlsx(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Hello world text"
    ws["B1"] = 12345          # 数字，翻译器跳过
    ws["A2"] = "Second cell content"
    ws.row_dimensions[1].height = 20  # 固定行高
    wb.save(path)


def make_translator(llm):
    engine = TranslationEngine(llm=llm, glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    return XlsxTranslator(engine)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.xlsx"), os.path.join(tmpdir, "out.xlsx")

    # ---- 场景 1: 双语对照 ----
    build_xlsx(src)
    make_translator(MockLLM()).translate(src, "en", "zh", out, output_mode="bilingual")

    wb = openpyxl.load_workbook(out)
    ws = wb.active
    assert ws["A1"].value == "Hello world text\n译文内容1", repr(ws["A1"].value)
    assert ws["B1"].value == 12345, "数字单元格不应被改动"
    assert ws["A2"].value == "Second cell content\n译文内容2", repr(ws["A2"].value)
    assert ws["A1"].alignment.wrap_text is True, "应开启自动换行"
    assert ws.row_dimensions[1].height == 32, \
        f"固定行高应 ×1.6=32, 实际 {ws.row_dimensions[1].height}"
    assert ws.row_dimensions[2].height is None, "自动行高不应干预"
    print("场景 1 PASS: 双语对照（两行文本、自动换行、行高放大、数字不动）")

    # ---- 场景 2: 译文==原文 跳过追加 ----
    src2, out2 = os.path.join(tmpdir, "in2.xlsx"), os.path.join(tmpdir, "out2.xlsx")
    build_xlsx(src2)
    make_translator(EchoLLM()).translate(src2, "en", "zh", out2, output_mode="bilingual")
    wb2 = openpyxl.load_workbook(out2)
    assert wb2.active["A1"].value == "Hello world text", repr(wb2.active["A1"].value)
    print("场景 2 PASS: 译文==原文时跳过追加，不产生重复")

    # ---- 场景 3: 默认 mono 回归 ----
    src3, out3 = os.path.join(tmpdir, "in3.xlsx"), os.path.join(tmpdir, "out3.xlsx")
    build_xlsx(src3)
    make_translator(MockLLM()).translate(src3, "en", "zh", out3)
    wb3 = openpyxl.load_workbook(out3)
    assert wb3.active["A1"].value == "译文内容1", repr(wb3.active["A1"].value)
    print("场景 3 PASS: 默认 mono 行为不变")
    print("ALL XLSX BILINGUAL TESTS PASSED")
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv\Scripts\python.exe _test_bilingual_xlsx.py`
Expected: `TypeError: XlsxTranslator.translate() got an unexpected keyword argument 'output_mode'`

- [ ] **Step 3: 实现 xlsx_translator.py**

3a. 顶部 import 区加：

```python
from copy import copy

from openpyxl.styles import Alignment
```

3b. `translate()` 签名加 `output_mode: str = "mono"`。

3c. `wb = openpyxl.load_workbook(file_path)` 与 `segments = []` 之后加：

```python
        # 输出模式决定写入策略；行高调整去重集合（同一行多个单元格只放大一次）
        if output_mode == "bilingual":
            set_cell = self._set_cell_text_bilingual
        else:
            set_cell = self._set_cell_text
        self._bilingual_rows = set()
```

3d. segment 创建点改为：

```python
                    seg = TranslationSegment(
                        text=text,
                        setter=lambda translated, c=cell, fn=set_cell: fn(c, translated),
                    )
```

3e. `_set_cell_text` 之后新增：

```python
    def _set_cell_text_bilingual(self, cell, translated_text: str):
        """双语对照：单元格内 原文\n译文 两行，开启自动换行，固定行高放大一次。"""
        text = str(translated_text).strip()
        if not text:
            return  # 空译文：原文已保留，跳过写入
        original = str(cell.value)
        if text == original.strip():
            return  # 译文与原文相同（无需翻译的内容），跳过追加
        cell.value = f"{original}\n{text}"
        # 开启自动换行（保留原有对齐属性）
        align = cell.alignment
        if not align or not align.wrap_text:
            new_align = copy(align) if align else Alignment()
            new_align.wrap_text = True
            cell.alignment = new_align
        # 固定行高放大以容纳双行文本（同一行多个单元格只放大一次）
        ws = cell.parent
        row_key = (ws.title, cell.row)
        if row_key not in self._bilingual_rows:
            self._bilingual_rows.add(row_key)
            row_dim = ws.row_dimensions[cell.row]
            if row_dim.height is not None:
                row_dim.height = round(row_dim.height * 1.6, 1)
```

- [ ] **Step 4: 运行确认通过**

Run: `.venv\Scripts\python.exe _test_bilingual_xlsx.py`
Expected: `ALL XLSX BILINGUAL TESTS PASSED`

---

### Task 4: PDF 双语对照

**Files:**
- Modify: `backend/translator/pdf_translator.py`
- Test: `_test_bilingual_pdf.py`

- [ ] **Step 1: 写失败测试**

创建 `_test_bilingual_pdf.py`：

```python
"""PDF 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import pymupdf

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class MockLLM:
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 第{n}段中文译文验证内容" for n, _ in nums)


def build_pdf(path):
    """4 个文本块：2 个宽间隙段落 + 2 个 25pt 紧凑间距表格行"""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 545, 72),
                        "First paragraph about headlamp system",
                        fontsize=12, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 100, 545, 122),
                        "Second paragraph about signal module",
                        fontsize=12, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 150, 545, 162),
                        "Table row one with function data",
                        fontsize=9, fontname="helv")
    page.insert_textbox(pymupdf.Rect(50, 175, 545, 187),
                        "Table row two with signal data",
                        fontsize=9, fontname="helv")
    doc.save(path)
    doc.close()


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.pdf"), os.path.join(tmpdir, "out.pdf")

    build_pdf(src)
    engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                               batch_size=25, max_workers=1)
    stats = PdfTranslator(engine).translate(src, "en", "zh", out, output_mode="bilingual")
    print(f"stats: written={stats['written_blocks']}, overflow={stats['overflow_blocks']}")

    d = pymupdf.open(out)
    page = d[0]
    full_text = page.get_text("text")

    # 1. 原文全部保留（双语模式不擦除）
    for en in ["First paragraph about headlamp system",
               "Second paragraph about signal module",
               "Table row one with function data",
               "Table row two with signal data"]:
        assert en in full_text, f"原文丢失: {en}"

    # 2. 译文全部写入（含紧凑表格行的缩小字号场景）
    for n in [1, 2, 3, 4]:
        zh = f"第{n}段中文译文验证内容"
        assert zh in full_text, f"译文丢失: {zh}"

    # 3. 译文与原文不重叠（span bbox 无交集）
    en_rects, zh_rects = [], []
    for b in page.get_text("dict")["blocks"]:
        if b["type"] != 0:
            continue
        for l in b.get("lines", []):
            for s in l.get("spans", []):
                if not s["text"].strip():
                    continue
                if any('\u4e00' <= ch <= '\u9fff' for ch in s["text"]):
                    zh_rects.append(pymupdf.Rect(s["bbox"]))
                else:
                    en_rects.append(pymupdf.Rect(s["bbox"]))
    assert zh_rects, "未找到中文译文 span"
    for zb in zh_rects:
        for eb in en_rects:
            inter = zb & eb
            assert inter.is_empty, f"译文与原文重叠: {zb} ∩ {eb}"
    d.close()
    print("PASS: PDF 双语对照（原文保留、译文完整写入下方间隙、无重叠）")
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv\Scripts\python.exe _test_bilingual_pdf.py`
Expected: `TypeError: PdfTranslator.translate() got an unexpected keyword argument 'output_mode'`

- [ ] **Step 3: 实现 pdf_translator.py**

3a. 模块常量区（`_MIN_FIT_FONTSIZE = 4.0` 之后）加：

```python
# 双语对照模式：译文写入原文本块下方间隙的参数
_GAP_TOP_PAD = 1.0          # 间隙顶部与原块底部的间距
_GAP_BOTTOM_PAD = 2.0       # 间隙底部与下方遮挡块的间距
_PAGE_BOTTOM_MARGIN = 36.0  # 无下方遮挡时，页底预留边距
_MIN_GAP_HEIGHT = 5.5       # 最小间隙高度（容纳一行 4pt 字号）
```

3b. `translate()` 签名加 `output_mode: str = "mono"`，并把它传给 `_do_translate`：

```python
        # M2: 用 try/finally 保证文档句柄在任何异常下都能关闭
        doc = pymupdf.open(file_path)
        try:
            return self._do_translate(
                doc, file_path, source_lang, target_lang, output_path,
                progress_callback, output_mode,
            )
        finally:
            doc.close()
```

3c. `_do_translate` 签名加 `output_mode: str`（放在 `progress_callback` 之后），内部两处修改：

meta 字典（现有 `"align": block_align,` 之后）增加一行：

```python
                    "orig_text": block_text,
```

`_apply_translations` 调用改为：

```python
        # 回写翻译到 PDF，并收集写入统计
        write_stats = self._apply_translations(doc, block_meta, output_mode)
```

3d. `_apply_translations` 签名与页循环改为：

```python
    def _apply_translations(
        self, doc: pymupdf.Document, block_meta: list, output_mode: str = "mono"
    ) -> dict:
        """将翻译结果应用到 PDF 文档。

        Args:
            output_mode: "mono" 擦除原文原位写入译文；
                         "bilingual" 保留原文，译文写入原文本块下方间隙。
        """
```

页循环开头（`page = doc[page_idx]` 之后、redaction 逻辑之前）插入分支：

```python
        for page_idx, metas in pages_to_process.items():
            page = doc[page_idx]

            if output_mode == "bilingual":
                w, o = self._apply_bilingual_page(page, page_idx, metas)
                written += w
                overflow_count += o
                continue

            # 第一步：为每个文本块添加 redaction 注释
            # （以下 mono 路径原有代码不变）
```

3e. `_apply_translations` 之后新增两个方法：

```python
    def _apply_bilingual_page(
        self, page: pymupdf.Page, page_idx: int, metas: list
    ) -> Tuple[int, int]:
        """双语对照模式：原文不动，译文写入每个原文本块正下方的可用间隙。

        Returns:
            (完整写入块数, 部分写入/跳过块数)
        """
        written = 0
        overflow_count = 0

        # 全量遮挡块（文本块 + 图片块，含未翻译块），用于计算下方可用间隙
        obstacles = []
        for b in page.get_text("dict").get("blocks", []):
            r = pymupdf.Rect(b["bbox"])
            if not r.is_empty and not r.is_infinite:
                obstacles.append(r)

        for meta in metas:
            translated = str(meta.get("translated_text", "")).strip()
            orig_text = str(meta.get("orig_text", "")).strip()
            if not translated or translated == orig_text:
                continue  # 空译文或无需翻译：原文已保留，直接跳过

            gap = self._bilingual_gap_rect(page, meta["bbox"], obstacles)
            if gap is None:
                overflow_count += 1
                logger.warning(
                    f"页 {page_idx + 1} bbox={meta['bbox']}: "
                    f"下方无可用间隙，跳过译文写入（原文已保留）"
                )
                continue

            try:
                fit_size, overflow_text = self._write_translation(
                    page, gap, translated, meta["font_size"],
                    meta.get("align", pymupdf.TEXT_ALIGN_LEFT), meta["color"],
                )
                if overflow_text:
                    overflow_count += 1
                    logger.warning(
                        f"页 {page_idx + 1} bbox={gap}: 间隙过小，译文在字号 "
                        f"{fit_size:.1f}pt 下仅写入部分内容（丢失 {len(overflow_text)} 字符）"
                    )
                else:
                    written += 1
            except Exception as e:
                overflow_count += 1
                logger.warning(f"写入翻译文本失败 (页 {page_idx + 1} bbox={gap}): {e}")

        return written, overflow_count

    def _bilingual_gap_rect(
        self, page: pymupdf.Page, block_rect: pymupdf.Rect, obstacles: list
    ) -> Optional[pymupdf.Rect]:
        """计算原文本块正下方的可用间隙区域。

        水平方向与原块同宽（紧贴 bbox），垂直方向从块底向下延伸到
        最近水平重叠遮挡块的顶部（留 2pt 间距），无遮挡则到页底边距。
        """
        gap_top = block_rect.y1 + _GAP_TOP_PAD
        avail_bottom = page.rect.y1 - _PAGE_BOTTOM_MARGIN

        for ob in obstacles:
            # 水平投影无重叠的块（如并排单元格）不构成遮挡
            if ob.x1 <= block_rect.x0 or ob.x0 >= block_rect.x1:
                continue
            if ob.y0 <= block_rect.y1 + 0.5 and ob.y1 > block_rect.y1 + 0.5:
                # 垂直方向侵入间隙区域（起于原块高度内且下探），无法安全写入
                return None
            if ob.y0 > block_rect.y1 + 0.5:
                avail_bottom = min(avail_bottom, ob.y0 - _GAP_BOTTOM_PAD)

        if avail_bottom <= gap_top:
            return None
        rect = pymupdf.Rect(block_rect.x0, gap_top, block_rect.x1, avail_bottom)
        rect = rect & page.rect
        if rect.is_empty or rect.height < _MIN_GAP_HEIGHT:
            return None
        return rect
```

- [ ] **Step 4: 运行确认通过**

Run: `.venv\Scripts\python.exe _test_bilingual_pdf.py`
Expected: `PASS: PDF 双语对照（原文保留、译文完整写入下方间隙、无重叠）`

- [ ] **Step 5: PDF mono 回归**

Run: `.venv\Scripts\python.exe _test_pdf_e2e.py`
Expected: `PASS: 真实场景模拟翻译写入率 >= 95%`（mono 默认行为不变）

---

### Task 5: Pipeline 参数贯穿 + 基类签名

**Files:**
- Modify: `backend/pipeline.py`、`backend/translator/base.py`
- Test: `_test_bilingual_pipeline.py`

- [ ] **Step 1: 写失败测试**

创建 `_test_bilingual_pipeline.py`：

```python
"""Pipeline output_mode 参数贯穿测试"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import docx as docx_lib

from backend.config import load_config
from backend.pipeline import TranslationPipeline
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine


class MockLLM:
    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


def build_docx(path):
    doc = docx_lib.Document()
    doc.add_paragraph("First paragraph")
    doc.add_paragraph("Second paragraph")
    doc.save(path)


if __name__ == "__main__":
    tmpdir = tempfile.mkdtemp()
    src, out = os.path.join(tmpdir, "in.docx"), os.path.join(tmpdir, "out.docx")
    build_docx(src)

    pipeline = TranslationPipeline(load_config())
    # 注入 Mock 引擎（与 app.py 的 pipeline._engine 重置模式一致）
    pipeline._engine = TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                                         batch_size=25, max_workers=1)

    result = pipeline.translate_file(src, "en", "zh", out, output_mode="bilingual")
    assert result["success"], result
    d = docx_lib.Document(out)
    texts = [p.text for p in d.paragraphs]
    assert texts == ["First paragraph", "译文内容1",
                     "Second paragraph", "译文内容2"], texts
    print("PASS: pipeline 双语对照参数贯穿生效")

    # 默认 mono 兼容
    src2, out2 = os.path.join(tmpdir, "in2.docx"), os.path.join(tmpdir, "out2.docx")
    build_docx(src2)
    result2 = pipeline.translate_file(src2, "en", "zh", out2)
    assert result2["success"], result2
    d2 = docx_lib.Document(out2)
    assert [p.text for p in d2.paragraphs] == ["译文内容1", "译文内容2"]
    print("PASS: pipeline 默认 mono 兼容")
    print("ALL PIPELINE TESTS PASSED")
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv\Scripts\python.exe _test_bilingual_pipeline.py`
Expected: `TypeError: TranslationPipeline.translate_file() got an unexpected keyword argument 'output_mode'`

- [ ] **Step 3: 实现**

3a. `backend/pipeline.py` 的 `translate_file` 签名（现第 75-82 行）改为：

```python
    def translate_file(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: Optional[str] = None,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
    ) -> dict:
```

docstring 的 Args 段补一行：

```python
            output_mode: 输出模式 "mono"(纯译文,默认) / "bilingual"(双语对照)
```

3b. 内部 `translator.translate(...)` 调用（现第 124-130 行）加参数：

```python
            stats = translator.translate(
                file_path=str(file_path),
                source_lang=source_lang,
                target_lang=target_lang,
                output_path=output_path,
                progress_callback=progress_callback,
                output_mode=output_mode,
            )
```

3c. `backend/translator/base.py` 的 `BaseDocumentTranslator.translate` 抽象方法签名（现第 363-371 行）加参数，保持基类/子类签名一致：

```python
    def translate(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: str,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
    ) -> dict:
        raise NotImplementedError("子类必须实现 translate 方法")
```

- [ ] **Step 4: 运行确认通过**

Run: `.venv\Scripts\python.exe _test_bilingual_pipeline.py`
Expected: `ALL PIPELINE TESTS PASSED`

---

### Task 6: UI 输出模式选择

**Files:**
- Modify: `frontend/app.py`

UI 层无 headless 测试框架，以语法编译检查 + 手动验证代替。

- [ ] **Step 1: 新增输出模式渲染函数**

在 `render_language_selector()` 函数之后（现第 250 行附近）新增：

```python
def render_output_mode():
    """渲染输出模式选择（纯译文 / 双语对照）"""
    return st.radio(
        "输出模式",
        options=["mono", "bilingual"],
        format_func=lambda x: (
            "📄 纯译文（默认）" if x == "mono"
            else "🔁 双语对照（原文在上 · 译文在下）"
        ),
        horizontal=True,
    )
```

- [ ] **Step 2: main() 接入**

语言选择之后（现第 426-427 行）加：

```python
    lang_pair = render_language_selector()
    source_lang, target_lang = LANG_PAIRS[lang_pair]

    # 输出模式
    output_mode = render_output_mode()
```

输出路径（现第 451-455 行）改为：

```python
    # 输出路径（双语对照模式追加 _bilingual 后缀）
    output_suffix = config.output.suffix
    mode_suffix = "_bilingual" if output_mode == "bilingual" else ""
    output_path = str(
        Path(tempfile.gettempdir()) / f"{Path(uploaded_file.name).stem}{output_suffix}{mode_suffix}{Path(uploaded_file.name).suffix}"
    )
```

`pipeline.translate_file(...)` 调用（现第 482-488 行）加参数：

```python
        result = pipeline.translate_file(
            file_path=tmp_path,
            source_lang=source_lang,
            target_lang=target_lang,
            output_path=output_path,
            progress_callback=on_progress,
            output_mode=output_mode,
        )
```

- [ ] **Step 3: 语法检查**

Run: `.venv\Scripts\python.exe -m py_compile frontend/app.py`
Expected: 无输出（编译通过）

---

### Task 7: 全量回归 + 文档同步 + 重启服务

**Files:**
- Modify: `HANDOVER.md`

- [ ] **Step 1: 全量回归测试**

Run（8 条命令依次执行）：

```
.venv\Scripts\python.exe _test_bilingual_docx.py
.venv\Scripts\python.exe _test_bilingual_pptx.py
.venv\Scripts\python.exe _test_bilingual_xlsx.py
.venv\Scripts\python.exe _test_bilingual_pdf.py
.venv\Scripts\python.exe _test_bilingual_pipeline.py
.venv\Scripts\python.exe _test_pdf_fix.py
.venv\Scripts\python.exe _test_pdf_extra.py
.venv\Scripts\python.exe _test_pdf_e2e.py
```

Expected: 全部输出 PASS / ALL ... PASSED

- [ ] **Step 2: 更新 HANDOVER.md**

功能清单（现第 126 行）：

```markdown
- [x] Word / PPT / Excel / PDF 文档翻译并保留格式，支持双语对照输出
```

高优先级小节 PDF 支持条目块之后新增：

```markdown
- [x] **双语对照输出**：四种格式均支持"原文在上、译文在下"对照模式（UI 可选，默认纯译文）。
  - Word/PPT：原段落后插入同样式译文段落（深拷贝 XML，格式 100% 保留）。
  - Excel：单元格内"原文\n译文"两行 + 自动换行，固定行高 ×1.6。
  - PDF：不擦除原文，译文写入原文本块下方间隙，字号自适应缩小。
  - 调用方式：`translate(..., output_mode="bilingual")`，默认 `"mono"` 与旧行为一致。
```

- [ ] **Step 3: 重启 Streamlit 服务（后端模块已变更，需重启进程加载）**

终止现有 streamlit 进程后重新启动：

```
.venv\Scripts\python.exe -m streamlit run frontend/app.py --server.port 8502 --server.headless true
```

并告知用户通过预览打开验证：上传文档 → 选择"🔁 双语对照" → 开始翻译 → 下载 `*_translated_bilingual.*` 检查"原文在上、译文在下"。

---

## Self-Review 结果

- **Spec 覆盖**：设计文档 §3 参数贯穿（Task 5）、§4.1-4.4 四格式写入策略（Task 1-4）、§5 UI（Task 6）、§6 通用规则与错误处理（各 Task setter 内空译文/==原文跳过 + PDF 间隙不足降级）、§7 测试计划（5 个新测试 + 3 个回归，Task 7）、§8 兼容性（默认值 + mono 回归断言）——全覆盖。
- **占位符扫描**：无 TBD/TODO；所有代码步骤含完整代码。
- **类型一致性**：`output_mode: str = "mono"` 在 UI/pipeline/base/四翻译器签名一致；PDF `meta["orig_text"]` 的写入（Task 4 3c）与读取（Task 4 3e `_apply_bilingual_page`）对应；`_apply_bilingual_page` 返回 `Tuple[int, int]` 与调用处解包一致。
