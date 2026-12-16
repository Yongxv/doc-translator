"""Pipeline output_mode 参数贯穿测试"""
import sys
import tempfile
import os
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent))

import docx as docx_lib

from backend.config import load_config
from backend.pipeline import TranslationPipeline
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine


class MockLLM:
    config = SimpleNamespace(enable_thinking=False)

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
