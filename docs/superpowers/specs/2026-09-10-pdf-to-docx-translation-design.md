# PDF 转 Word 后翻译功能设计

## 背景

用户反馈 PDF 直接翻译效果不好（布局保持不佳、字号不一致等问题），希望先将 PDF 转换为 Word 格式再进行翻译。Word 翻译器（DocxTranslator）的格式保留能力更成熟，能提供更好的翻译质量。

## 需求

- PDF 上传后提供两种翻译策略供用户选择：
  - **转为 Word 后翻译**（推荐）：PDF → DOCX → 翻译 DOCX → 输出 .docx
  - **直接翻译 PDF**：保留现有 PdfTranslator 流程
- 两套方案并存，用户可自由选择

## 设计决策

### 方案选择：Pipeline 层拦截

在 `pipeline.py` 的 `translate_file()` 中增加 PDF 预处理分支。选择此方案的原因：
- 改动最小（pipeline 加 if 分支 + 前端加选项）
- pipeline 作为编排层天然适合预处理职责
- 前端无需了解转换细节

### 转换库：pdf2docx

- 开源免费（MIT License）
- 基于 PyMuPDF 提取 + python-docx 重建
- 本地运行，无需联网
- 依赖已包含 PyMuPDF（项目已有）和 python-docx（项目已有）

## 文件变更

### 新增文件

#### `backend/converter/__init__.py`
空文件，使 converter 成为包。

#### `backend/converter/pdf_to_docx.py`
封装 PDF→DOCX 转换逻辑：

```python
def convert_pdf_to_docx(pdf_path: str, output_dir: Optional[str] = None) -> str:
    """
    将 PDF 转换为 DOCX 格式。

    Args:
        pdf_path: PDF 文件路径
        output_dir: 输出目录（None 则使用临时目录）

    Returns:
        生成的 DOCX 文件路径

    Raises:
        ConversionError: 转换失败时抛出
    """
```

核心实现：
- 使用 `pdf2docx.Converter` 执行转换
- 输出文件名保持原 PDF 的文件名（扩展名改为 .docx）
- 异常处理：捕获 pdf2docx 的所有异常，包装为 `ConversionError`
- 日志记录转换耗时和页数

### 修改文件

#### `backend/pipeline.py`

1. 导入新模块：
```python
from backend.converter.pdf_to_docx import convert_pdf_to_docx, ConversionError
```

2. `translate_file()` 新增参数 `pdf_strategy: str = "to_docx"`：
   - `"to_docx"`：PDF 先转 DOCX 再翻译
   - `"direct"`：走现有 PdfTranslator

3. 在文件类型检查之后、翻译器选择之前，加入 PDF 预处理逻辑：
```python
# PDF 预处理：转 Word 后翻译
if ext == ".pdf" and pdf_strategy == "to_docx":
    # 1. 转换 PDF → DOCX
    temp_docx_path = convert_pdf_to_docx(file_path)
    # 2. 用 DocxTranslator 翻译
    translator_class = DocxTranslator
    ext = ".docx"  # 切换为 docx 流程
    file_path = Path(temp_docx_path)
    # 3. 输出路径扩展名改为 .docx
    output_path = str(Path(output_path).with_suffix(".docx"))
else:
    translator_class = TRANSLATOR_MAP[ext]
```

4. 进度回调增加转换阶段通知：
```python
if progress_callback:
    progress_callback("正在将 PDF 转换为 Word...", 0, 1)
```

5. 翻译完成后清理转换产生的临时 DOCX 文件。

#### `frontend/app.py`

1. 新增 `render_pdf_strategy()` 函数：
```python
def render_pdf_strategy(file_ext: str) -> str:
    """PDF 翻译策略选择（仅 PDF 文件显示）"""
    if file_ext.lower() != ".pdf":
        return "direct"  # 非 PDF 文件不需要此选项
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

2. 在语言选择和翻译按钮之间调用此函数（检测上传文件扩展名）。

3. 将 `pdf_strategy` 传递给 `pipeline.translate_file()`。

4. 结果展示适配：PDF 转 Word 翻译的输出文件类型显示为 "Word" 而非 "PDF"。

#### `requirements.txt`

新增一行：
```
pdf2docx>=0.5.8
```

## 输出路径规则

| 输入 | 策略 | 输出 |
|------|------|------|
| `report.pdf` | to_docx | `report_translated.docx` |
| `report.pdf` | direct | `report_translated.pdf` |
| `doc.docx` | N/A | `doc_translated.docx` |

## 错误处理

- **转换失败**：向用户显示明确错误消息，建议尝试"直接翻译 PDF"
- **加密 PDF**：pdf2docx 不支持加密 PDF，抛 ConversionError 并提示
- **空 PDF**：检测到 0 页时提前报错
- **超时**：超大 PDF（>100 页）转换可能耗时较长，进度条显示"正在转换"

## 测试策略

- 单元测试：验证 `convert_pdf_to_docx()` 基本转换功能
- 集成测试：验证 pipeline 端到端流程（PDF → DOCX → 翻译 → 输出）
- 回归测试：确保 "direct" 策略下现有 PDF 翻译不受影响
