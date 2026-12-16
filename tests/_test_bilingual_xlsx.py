"""Excel 双语对照输出测试"""
import sys
import tempfile
import os
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import openpyxl
from openpyxl.cell.rich_text import CellRichText

from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.xlsx_translator import XlsxTranslator


class MockLLM:
    config = SimpleNamespace(enable_thinking=False)

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 译文内容{n}" for n, _ in nums)


class EchoLLM:
    """原样返回原文（模拟无需翻译的内容）"""
    config = SimpleNamespace(enable_thinking=False)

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
    # CellRichText 写入后普通读回是纯文本（原文\n译文）
    assert ws["A1"].value == "Hello world text\n译文内容1", repr(ws["A1"].value)
    assert ws["B1"].value == 12345, "数字单元格不应被改动"
    assert ws["A2"].value == "Second cell content\n译文内容2", repr(ws["A2"].value)
    assert ws["A1"].alignment.wrap_text is True, "应开启自动换行"
    # 行高按双语文本行数动态估算（M2）：
    # 默认列宽 8.43 字符（可用 7.93）→ "Hello world text"(16 半角)≈3 行 +
    # "译文内容1"(宽 9)≈2 行 = 5 行；原行高 20 按单行 20/3 等比 → 20/3×5≈33.3
    assert ws.row_dimensions[1].height == 33.3, \
        f"行高应按行数估算为 33.3, 实际 {ws.row_dimensions[1].height}"
    # A2 自动行高 → 默认行高 15×5 行 = 75（显式设置，不依赖 Excel 重算）
    assert ws.row_dimensions[2].height == 75, \
        f"自动行高行应显式设为 75, 实际 {ws.row_dimensions[2].height}"
    # 译文行灰色（M1）：富文本读回检查颜色
    wb_rich = openpyxl.load_workbook(out, rich_text=True)
    v = wb_rich.active["A1"].value
    assert isinstance(v, CellRichText), type(v)
    gray_blocks = [b for b in v
                   if hasattr(b, "font") and b.font.color
                   and b.font.color.rgb == "FF666666"]
    assert gray_blocks, "译文块应为灰色 FF666666"
    print("场景 1 PASS: 双语对照（两行文本、自动换行、动态行高、译文灰色）")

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

    # ---- 场景 4: 长译文行高动态适应（M2） ----
    class LongLLM:
        """返回很长的中文译文，验证行高按实际行数估算"""
        config = SimpleNamespace(enable_thinking=False)

        def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
            import re
            user_msg = messages[-1]["content"]
            nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
            return "\n".join(f"[{n}] {'这是一段很长的中文译文' * 6}" for n, _ in nums)

    src4, out4 = os.path.join(tmpdir, "in4.xlsx"), os.path.join(tmpdir, "out4.xlsx")
    wb4 = openpyxl.Workbook()
    wb4.active["A1"] = "Hello"
    wb4.active.row_dimensions[1].height = 20
    wb4.save(src4)
    make_translator(LongLLM()).translate(src4, "en", "zh", out4, output_mode="bilingual")
    wb4r = openpyxl.load_workbook(out4)
    h = wb4r.active.row_dimensions[1].height
    # 60 个全角字符≈16 行 + 原文 1 行，远超固定 ×1.6 的 32pt
    assert h is not None and h > 20 * 1.6, f"长译文行高应远超固定放大, 实际 {h}"
    print(f"场景 4 PASS: 长译文动态行高 {h}pt（M2）")

    print("ALL XLSX BILINGUAL TESTS PASSED")
