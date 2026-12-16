# PDF 转 Word 后翻译功能实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 PDF 文件可选"转为 Word 后翻译"的翻译策略，两套方案（转 Word / 直接翻译）并存。

**Architecture:** Pipeline 层拦截方案——`pipeline.py` 的 `translate_file()` 新增 `pdf_strategy` 参数，当策略为 `"to_docx"` 时先调 `pdf2docx` 转换为临时 DOCX，再委托给 DocxTranslator 翻译。前端上传 PDF 后显示策略选择器。

**Tech Stack:** pdf2docx (PDF→DOCX 转换), python-docx, PyMuPDF, Streamlit

---

## 文件结构

| 操作 | 文件路径 | 职责 |
|------|----------|------|
| 新建 | `backend/converter/__init__.py` | 包初始化 |
| 新建 | `backend/converter/pdf_to_docx.py` | PDF→DOCX 转换逻辑 + ConversionError |
| 修改 | `requirements.txt:5-9` | 新增 pdf2docx 依赖 |
| 修改 | `backend/pipeline.py:10-21,86-159` | translate_file() 增加 pdf_strategy 参数 |
| 修改 | `frontend/app.py:308-318,517-576` | PDF 策略选择器 + 传参 + 输出适配 |
| 新建 | `_test_pdf_to_docx.py` | 转换器单元测试 |
| 新建 | `_test_pipeline_pdf_strategy.py` | Pipeline 集成测试 |

---

### Task 1: 安装 pdf2docx 依赖

**Files:**
- Modify: `requirements.txt:5-9`

- [ ] **Step 1: 在 requirements.txt 添加 pdf2docx**

在 `requirements.txt` 的 `# 文档解析 (格式保留)` 区块末尾（`PyMuPDF>=1.24.0` 之后）添加一行：

```
pdf2docx>=0.5.8
```

修改后的依赖区块为：

```
# 文档解析 (格式保留)
python-docx>=1.1.2
python-pptx>=0.6.23
openpyxl>=3.1.2
PyMuPDF>=1.24.0
pdf2docx>=0.5.8
```

- [ ] **Step 2: 安装依赖**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\pip install pdf2docx>=0.5.8`
Expected: `Successfully installed pdf2docx-...`

- [ ] **Step 3: 验证安装**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python -c "from pdf2docx import Converter; print('pdf2docx OK')"`
Expected: `pdf2docx OK`

- [ ] **Step 4: Commit**

```bash
git add requirements.txt
git commit -m "deps: add pdf2docx for PDF-to-Word conversion"
```

---

### Task 2: 创建 PDF→DOCX 转换模块

**Files:**
- Create: `backend/converter/__init__.py`
- Create: `backend/converter/pdf_to_docx.py`

- [ ] **Step 1: 创建 backend/converter/__init__.py**

创建空文件 `backend/converter/__init__.py`：

```python
```

（空文件即可，仅使 converter 成为 Python 包）

- [ ] **Step 2: 创建 backend/converter/pdf_to_docx.py**

```python
"""
PDF → DOCX 格式转换模块

使用 pdf2docx 库将 PDF 文件转换为 Word (.docx) 格式，
转换后的 DOCX 交给 DocxTranslator 进行翻译。
"""
import logging
import tempfile
import time
from pathlib import Path
from typing import Optional

import pymupdf

logger = logging.getLogger(__name__)


class ConversionError(Exception):
    """PDF→DOCX 转换失败"""
    pass


def convert_pdf_to_docx(
    pdf_path: str,
    output_dir: Optional[str] = None,
) -> str:
    """
    将 PDF 转换为 DOCX 格式。

    Args:
        pdf_path: PDF 文件路径
        output_dir: 输出目录（None 则使用系统临时目录）

    Returns:
        生成的 DOCX 文件绝对路径

    Raises:
        ConversionError: 转换失败（文件不存在/空 PDF/加密/转换异常）
    """
    from pdf2docx import Converter

    pdf_path = Path(pdf_path)

    # ---- 前置校验 ----
    if not pdf_path.exists():
        raise ConversionError(f"PDF 文件不存在: {pdf_path}")

    if pdf_path.stat().st_size == 0:
        raise ConversionError(f"PDF 文件为空: {pdf_path}")

    # 检查加密（PyMuPDF 打开加密文件会抛异常）
    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise ConversionError(f"无法打开 PDF（可能已加密）: {e}") from e

    page_count = doc.page_count
    doc.close()

    if page_count == 0:
        raise ConversionError("PDF 文件无页面内容")

    # ---- 确定输出路径 ----
    if output_dir is None:
        output_dir = tempfile.gettempdir()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    docx_path = str(out_dir / f"{pdf_path.stem}.docx")

    # ---- 执行转换 ----
    logger.info(f"开始转换 PDF→DOCX: {pdf_path.name} ({page_count} 页)")
    t0 = time.time()

    try:
        cv = Converter(str(pdf_path))
        cv.convert(docx_path)
        cv.close()
    except Exception as e:
        raise ConversionError(f"PDF→DOCX 转换失败: {e}") from e

    elapsed = time.time() - t0

    # ---- 验证输出 ----
    docx_file = Path(docx_path)
    if not docx_file.exists() or docx_file.stat().st_size == 0:
        raise ConversionError("转换完成但输出文件无效（空或不存在）")

    logger.info(
        f"PDF→DOCX 转换完成: {pdf_path.name} → {docx_file.name} "
        f"({docx_file.stat().st_size / 1024:.1f} KB, 耗时 {elapsed:.1f}s)"
    )

    return str(docx_file)
```

- [ ] **Step 3: 验证模块可导入**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python -c "from backend.converter.pdf_to_docx import convert_pdf_to_docx, ConversionError; print('import OK')"`
Expected: `import OK`

- [ ] **Step 4: Commit**

```bash
git add backend/converter/__init__.py backend/converter/pdf_to_docx.py
git commit -m "feat: add PDF-to-DOCX converter module"
```

---

### Task 3: 转换器单元测试

**Files:**
- Create: `_test_pdf_to_docx.py`

- [ ] **Step 1: 编写测试**

```python
"""
PDF→DOCX 转换器单元测试

测试场景:
  1. 基本转换: 含文本的 PDF → 有效 DOCX
  2. 文件不存在: ConversionError
  3. 空 PDF: ConversionError
  4. 无页面 PDF: ConversionError
"""
import sys
import os
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent))

import pymupdf

from backend.converter.pdf_to_docx import convert_pdf_to_docx, ConversionError


def _make_text_pdf(path: str, pages: int = 2):
    """创建含文本的多页 PDF"""
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text(
            pymupdf.Point(72, 72),
            f"Page {i + 1}: Introduction to headlamp system.",
            fontsize=12,
            fontname="helv",
        )
    doc.save(path)
    doc.close()


def _make_empty_pdf(path: str):
    """创建 0 字节文件"""
    Path(path).write_bytes(b"")


def _make_no_page_pdf(path: str):
    """创建无页面 PDF（合法 PDF 结构但 0 页）"""
    doc = pymupdf.open()
    doc.save(path)
    doc.close()


def test_basic_conversion():
    """基本转换: 含文本 PDF → 有效 DOCX"""
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "test_input.pdf")
        _make_text_pdf(pdf_path, pages=2)

        docx_path = convert_pdf_to_docx(pdf_path, output_dir=tmp)

        assert Path(docx_path).exists(), "DOCX 文件应存在"
        assert Path(docx_path).suffix == ".docx", "扩展名应为 .docx"
        assert Path(docx_path).stat().st_size > 0, "DOCX 不应为空"
        assert Path(docx_path).stem == "test_input", "文件名应保持"
        print("  PASS: test_basic_conversion")


def test_file_not_found():
    """文件不存在应抛 ConversionError"""
    try:
        convert_pdf_to_docx("/nonexistent/path/to/file.pdf")
        assert False, "应抛异常"
    except ConversionError as e:
        assert "不存在" in str(e)
        print("  PASS: test_file_not_found")


def test_empty_file():
    """0 字节文件应抛 ConversionError"""
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "empty.pdf")
        _make_empty_pdf(pdf_path)
        try:
            convert_pdf_to_docx(pdf_path)
            assert False, "应抛异常"
        except ConversionError:
            print("  PASS: test_empty_file")


def test_no_page_pdf():
    """无页面 PDF 应抛 ConversionError"""
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "nopages.pdf")
        _make_no_page_pdf(pdf_path)
        try:
            convert_pdf_to_docx(pdf_path)
            assert False, "应抛异常"
        except ConversionError as e:
            assert "无页面" in str(e)
            print("  PASS: test_no_page_pdf")


def test_default_output_dir():
    """output_dir=None 时使用系统临时目录"""
    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "default_dir.pdf")
        _make_text_pdf(pdf_path, pages=1)

        docx_path = convert_pdf_to_docx(pdf_path)  # output_dir=None

        assert Path(docx_path).exists(), "DOCX 应生成在临时目录"
        assert Path(docx_path).parent == Path(tempfile.gettempdir())
        # 清理
        os.unlink(docx_path)
        print("  PASS: test_default_output_dir")


if __name__ == "__main__":
    print("=== PDF→DOCX 转换器测试 ===")
    test_basic_conversion()
    test_file_not_found()
    test_empty_file()
    test_no_page_pdf()
    test_default_output_dir()
    print("\n全部通过!")
```

- [ ] **Step 2: 运行测试验证失败**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pdf_to_docx.py`
Expected: 5 PASS（Task 2 已创建模块，此处应全部通过）

- [ ] **Step 3: Commit**

```bash
git add _test_pdf_to_docx.py
git commit -m "test: add PDF-to-DOCX converter unit tests"
```

---

### Task 4: Pipeline 集成 — PDF 策略分支

**Files:**
- Modify: `backend/pipeline.py:10-21,86-159`

- [ ] **Step 1: 编写 Pipeline 集成测试（先写测试）**

创建 `_test_pipeline_pdf_strategy.py`：

```python
"""
Pipeline PDF 策略集成测试

测试场景:
  1. pdf_strategy="to_docx": PDF 文件转为 DOCX 后翻译，输出 .docx
  2. pdf_strategy="direct": PDF 文件走 PdfTranslator，输出 .pdf
  3. 非 PDF 文件不受 pdf_strategy 影响
"""
import sys
import os
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).parent))

import pymupdf

from backend.config import load_config
from backend.pipeline import TranslationPipeline


def _make_text_pdf(path: str):
    """创建含文本的 PDF"""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text(
        pymupdf.Point(72, 72),
        "Introduction to the headlamp system.",
        fontsize=12,
        fontname="helv",
    )
    doc.save(path)
    doc.close()


def test_to_docx_strategy_output_extension():
    """to_docx 策略: 输出路径扩展名改为 .docx"""
    config = load_config()
    pipeline = TranslationPipeline(config)

    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "report.pdf")
        _make_text_pdf(pdf_path)
        output_path = os.path.join(tmp, "report_translated.pdf")

        # Mock DocxTranslator.translate 返回空统计
        mock_stats = {"paragraphs": 1, "total_segments": 1, "total_translated": 1}
        with patch(
            "backend.translator.docx_translator.DocxTranslator.translate",
            return_value=mock_stats,
        ) as mock_translate:
            result = pipeline.translate_file(
                file_path=pdf_path,
                source_lang="en",
                target_lang="zh",
                output_path=output_path,
                pdf_strategy="to_docx",
            )

        assert result["success"], f"应成功: {result.get('error')}"
        assert result["output_path"].endswith(".docx"), (
            f"输出路径应以 .docx 结尾，实际: {result['output_path']}"
        )
        assert result["file_type"] == ".docx", (
            f"file_type 应为 .docx，实际: {result['file_type']}"
        )
        # 确认调用了 DocxTranslator（而非 PdfTranslator）
        mock_translate.assert_called_once()
        print("  PASS: test_to_docx_strategy_output_extension")


def test_direct_strategy_unchanged():
    """direct 策略: PDF 走 PdfTranslator，输出 .pdf"""
    config = load_config()
    pipeline = TranslationPipeline(config)

    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "report.pdf")
        _make_text_pdf(pdf_path)
        output_path = os.path.join(tmp, "report_translated.pdf")

        mock_stats = {"pages": 1, "text_blocks": 1}
        with patch(
            "backend.translator.pdf_translator.PdfTranslator.translate",
            return_value=mock_stats,
        ) as mock_translate:
            result = pipeline.translate_file(
                file_path=pdf_path,
                source_lang="en",
                target_lang="zh",
                output_path=output_path,
                pdf_strategy="direct",
            )

        assert result["success"], f"应成功: {result.get('error')}"
        assert result["output_path"].endswith(".pdf"), (
            f"输出路径应以 .pdf 结尾，实际: {result['output_path']}"
        )
        assert result["file_type"] == ".pdf"
        mock_translate.assert_called_once()
        print("  PASS: test_direct_strategy_unchanged")


def test_non_pdf_ignores_strategy():
    """非 PDF 文件不受 pdf_strategy 影响"""
    config = load_config()
    pipeline = TranslationPipeline(config)

    with tempfile.TemporaryDirectory() as tmp:
        # 创建一个空 .docx（最小合法 ZIP）
        import zipfile
        docx_path = os.path.join(tmp, "doc.docx")
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("[Content_Types].xml", '<?xml version="1.0"?>')

        output_path = os.path.join(tmp, "doc_translated.docx")

        mock_stats = {"paragraphs": 1}
        with patch(
            "backend.translator.docx_translator.DocxTranslator.translate",
            return_value=mock_stats,
        ):
            # 传入 pdf_strategy="to_docx"，但对 .docx 文件不应生效
            result = pipeline.translate_file(
                file_path=docx_path,
                source_lang="en",
                target_lang="zh",
                output_path=output_path,
                pdf_strategy="to_docx",
            )

        assert result["success"], f"应成功: {result.get('error')}"
        assert result["file_type"] == ".docx"
        print("  PASS: test_non_pdf_ignores_strategy")


def test_conversion_error_propagated():
    """转换失败时 pipeline 返回错误"""
    config = load_config()
    pipeline = TranslationPipeline(config)

    with tempfile.TemporaryDirectory() as tmp:
        pdf_path = os.path.join(tmp, "bad.pdf")
        Path(pdf_path).write_bytes(b"")  # 空文件
        output_path = os.path.join(tmp, "bad_translated.pdf")

        result = pipeline.translate_file(
            file_path=pdf_path,
            source_lang="en",
            target_lang="zh",
            output_path=output_path,
            pdf_strategy="to_docx",
        )

        assert not result["success"], "应失败"
        assert "error" in result
        print("  PASS: test_conversion_error_propagated")


if __name__ == "__main__":
    print("=== Pipeline PDF 策略测试 ===")
    test_to_docx_strategy_output_extension()
    test_direct_strategy_unchanged()
    test_non_pdf_ignores_strategy()
    test_conversion_error_propagated()
    print("\n全部通过!")
```

- [ ] **Step 2: 运行测试验证失败**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pipeline_pdf_strategy.py`
Expected: FAIL — `translate_file()` 尚未接受 `pdf_strategy` 参数

- [ ] **Step 3: 修改 pipeline.py 实现 pdf_strategy**

在 `backend/pipeline.py` 中做以下修改：

**3a. 添加 import（第 21 行之后）：**

```python
import os
from backend.converter.pdf_to_docx import convert_pdf_to_docx, ConversionError
```

**3b. 修改 translate_file 签名（第 86-94 行）：**

将方法签名改为：

```python
    def translate_file(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: Optional[str] = None,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
        pdf_strategy: str = "to_docx",
    ) -> dict:
```

并在 docstring 的 Args 末尾添加：

```python
            pdf_strategy: PDF翻译策略 "to_docx"(转Word后翻译,默认) / "direct"(直接翻译PDF)
```

**3c. 在文件类型检查之后、输出路径生成之后、翻译器选择之前（第 131 行之后），替换翻译器选择逻辑：**

将原来的：

```python
        # 创建翻译器并执行
        translator_class = TRANSLATOR_MAP[ext]
```

替换为：

```python
        # PDF 预处理：转 Word 后翻译
        _temp_docx_path = None
        original_ext = ext
        if ext == ".pdf" and pdf_strategy == "to_docx":
            if progress_callback:
                progress_callback("正在将 PDF 转换为 Word...", 0, 1)
            try:
                _temp_docx_path = convert_pdf_to_docx(str(file_path))
            except ConversionError as e:
                return {
                    "success": False,
                    "error": f"PDF 转 Word 失败: {e}。可尝试「直接翻译 PDF」方式。",
                    "filename": file_path.name,
                }
            file_path = Path(_temp_docx_path)
            ext = ".docx"
            # 输出路径扩展名改为 .docx
            output_path = str(Path(output_path).with_suffix(".docx"))

        # 创建翻译器并执行
        translator_class = TRANSLATOR_MAP[ext]
```

**3d. try 块中的 return 语句保持不变**（`file_path.name` 在 to_docx 模式下自动变为 DOCX 文件名，符合预期）。

**3e. 在 except 块之后添加临时文件清理（整个 try/except 块之后）：**

```python
        finally:
            # 清理 PDF→DOCX 转换产生的临时文件
            if _temp_docx_path is not None:
                try:
                    os.unlink(_temp_docx_path)
                except Exception:
                    pass
```

（`import os` 已在 3a 步骤添加）

- [ ] **Step 4: 运行测试验证通过**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pipeline_pdf_strategy.py`
Expected: 4 PASS

- [ ] **Step 5: Commit**

```bash
git add backend/pipeline.py _test_pipeline_pdf_strategy.py
git commit -m "feat: pipeline PDF-to-Word strategy support"
```

---

### Task 5: 前端 — PDF 翻译策略选择器

**Files:**
- Modify: `frontend/app.py:308-318,517-576`

- [ ] **Step 1: 添加 render_pdf_strategy 函数**

在 `render_output_mode()` 函数（约第 308 行）之后添加：

```python
def render_pdf_strategy(file_ext: str) -> str:
    """PDF 翻译策略选择（仅 PDF 文件显示）"""
    if file_ext.lower() != ".pdf":
        return "to_docx"  # 非 PDF 文件默认值（不会生效）
    return st.radio(
        "PDF 翻译方式",
        options=["to_docx", "direct"],
        format_func=lambda x: (
            "📄 转为 Word 后翻译（推荐，格式保留更好）" if x == "to_docx"
            else "📑 直接翻译 PDF"
        ),
        horizontal=True,
    )
```

- [ ] **Step 2: 在 main() 中调用策略选择器**

在 `render_output_mode()` 调用之后（约第 518 行 `output_mode = render_output_mode()` 之后），添加：

```python
    # PDF 翻译策略
    file_ext = Path(uploaded_file.name).suffix
    pdf_strategy = render_pdf_strategy(file_ext)
```

- [ ] **Step 3: 输出路径适配**

将输出路径生成代码（约第 537-542 行）：

```python
    # 输出路径（双语对照模式追加 _bilingual 后缀）
    output_suffix = config.output.suffix
    mode_suffix = "_bilingual" if output_mode == "bilingual" else ""
    output_path = str(
        Path(tempfile.gettempdir()) / f"{Path(uploaded_file.name).stem}{output_suffix}{mode_suffix}{Path(uploaded_file.name).suffix}"
    )
```

替换为：

```python
    # 输出路径（双语对照模式追加 _bilingual 后缀）
    output_suffix = config.output.suffix
    mode_suffix = "_bilingual" if output_mode == "bilingual" else ""
    # PDF 转 Word 后翻译时，输出扩展名改为 .docx
    out_ext = ".docx" if (file_ext.lower() == ".pdf" and pdf_strategy == "to_docx") else file_ext
    output_path = str(
        Path(tempfile.gettempdir()) / f"{Path(uploaded_file.name).stem}{output_suffix}{mode_suffix}{out_ext}"
    )
```

- [ ] **Step 4: 传递 pdf_strategy 给 pipeline**

将 `pipeline.translate_file()` 调用（约第 569-576 行）：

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

替换为：

```python
        result = pipeline.translate_file(
            file_path=tmp_path,
            source_lang=source_lang,
            target_lang=target_lang,
            output_path=output_path,
            progress_callback=on_progress,
            output_mode=output_mode,
            pdf_strategy=pdf_strategy,
        )
```

- [ ] **Step 5: 结果展示适配**

在 `render_results()` 函数中（约第 346 行），file_type 映射已经包含 `"docx": "Word"`，无需修改——当 `pdf_strategy="to_docx"` 时，pipeline 返回的 `file_type` 是 `".docx"`，前端自动显示为 "Word"。

无需代码修改，确认逻辑正确即可。

- [ ] **Step 6: Commit**

```bash
git add frontend/app.py
git commit -m "feat: frontend PDF translation strategy selector"
```

---

### Task 6: 全量回归测试 + 服务重启

**Files:**
- 无新文件

- [ ] **Step 1: 运行转换器测试**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pdf_to_docx.py`
Expected: 5 PASS

- [ ] **Step 2: 运行 Pipeline 策略测试**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pipeline_pdf_strategy.py`
Expected: 4 PASS

- [ ] **Step 3: 运行既有回归测试**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_toc.py; .venv\Scripts\python _test_image_preserve.py; .venv\Scripts\python _test_image_e2e.py; .venv\Scripts\python _test_german.py`
Expected: 全部 PASS（TOC 4 + 图片 6 + 图片 E2E 3 + 德语 8）

- [ ] **Step 4: 运行 PDF 既有测试**

Run: `cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\python _test_pdf_fix.py; .venv\Scripts\python _test_pdf_extra.py; .venv\Scripts\python _test_pdf_e2e.py; .venv\Scripts\python _test_pdf_bilingual_font.py`
Expected: 全部 PASS

- [ ] **Step 5: 杀旧进程并重启服务**

```powershell
$conn = netstat -ano | Select-String ":8501" | Select-String "LISTENING"
if ($conn) { $procId = ($conn -split '\s+')[-1]; Stop-Process -Id $procId -Force; Start-Sleep -Seconds 2; "killed pid=$procId" } else { "no listener" }
```

```powershell
cd c:\Users\当前用户\Desktop\doc-translator; .venv\Scripts\streamlit run frontend\app.py --server.port 8501
```

Expected: 服务启动在 http://localhost:8501

- [ ] **Step 6: Commit all**

```bash
git add -A
git commit -m "feat: PDF-to-Word translation strategy - complete implementation"
```
