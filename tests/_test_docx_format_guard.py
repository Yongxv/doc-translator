import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

"""回归测试：伪装/损坏的 .docx 应返回专用错误码，而非笼统翻译失败。

Bug 类：用户上传"关键岗位中文JD.docx"（实为旧版 Word .doc，魔数 OLE2
      d0cf11e0a1b11ae1），纯译文与双语均显示"翻译失败，请重试"。
根因：pipeline.translate_file 的 docx_has_text() 在 try/except OcrError 之外，
      旧版/损坏文件抛 OcrError 直接冒泡，被上层收敛成通用 translation_failed，
      用户看不到"请另存为 .docx"这类可操作提示。
"""
import tempfile
import unittest
from pathlib import Path

from backend.config import load_config
from backend.pipeline import TranslationPipeline

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class DocxFormatGuardTests(unittest.TestCase):
    def _run(self, path: Path) -> dict:
        pipeline = TranslationPipeline(load_config())
        return pipeline.translate_file(
            file_path=str(path), source_lang="zh", target_lang="en",
            output_path=str(path.with_name("out.docx")), output_mode="mono",
        )

    def test_legacy_ole2_docx_returns_legacy_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "关键岗位中文JD.docx"
            p.write_bytes(OLE2_MAGIC + b"\x00" * 504 + b"legacy-word-binary")
            result = self._run(p)
            self.assertFalse(result.get("success"))
            self.assertEqual(result.get("error_code"), "legacy_doc")

    def test_broken_non_zip_docx_returns_unreadable_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "broken.docx"
            p.write_bytes(b"this-is-not-a-zip-package" * 8)
            result = self._run(p)
            self.assertFalse(result.get("success"))
            self.assertEqual(result.get("error_code"), "unreadable_docx")

    def test_helper_detects_problem_kinds(self):
        from backend.converter.ocr import docx_format_problem
        import docx as _docx
        with tempfile.TemporaryDirectory() as tmp:
            legacy = Path(tmp) / "a.docx"
            legacy.write_bytes(OLE2_MAGIC + b"\x00" * 64)
            self.assertEqual(docx_format_problem(str(legacy)), "legacy_doc")

            broken = Path(tmp) / "b.docx"
            broken.write_bytes(b"garbage")
            self.assertEqual(docx_format_problem(str(broken)), "broken_docx")

            good = Path(tmp) / "c.docx"
            d = _docx.Document()
            d.add_paragraph("这是一个合法的 Word 文档。")
            d.save(str(good))
            self.assertIsNone(docx_format_problem(str(good)))


class _FakeHistory:
    """只记录被调用的失败终态方法名，用于校验 error_code 到终态的分发。"""

    def __init__(self):
        self.called = None

    def _hit(self, name):
        self.called = name
        return name

    def fail(self, task):
        return self._hit("fail")

    def fail_legacy_doc(self, task):
        return self._hit("legacy_doc")

    def fail_unreadable_docx(self, task):
        return self._hit("unreadable_docx")

    def fail_scan_unreadable(self, task):
        return self._hit("scan_unreadable")

    def fail_empty_document(self, task):
        return self._hit("empty_document")

    def fail_cancelled(self, task):
        return self._hit("cancelled")


class FailByCodeDispatchTests(unittest.TestCase):
    """专用 error_code 必须分发到对应失败终态，未知码回落通用失败。"""

    def test_codes_dispatch_to_dedicated_finalizers(self):
        from frontend.access_ui import _fail_by_code
        cases = {
            "legacy_doc": "legacy_doc",
            "unreadable_docx": "unreadable_docx",
            "scan_unreadable": "scan_unreadable",
            "empty_document": "empty_document",
            "cancelled": "cancelled",
            None: "fail",
            "unknown_code": "fail",
        }
        for code, expected in cases.items():
            history = _FakeHistory()
            self.assertEqual(_fail_by_code(history, object(), code), expected,
                             msg=f"code={code!r} 应分发到 {expected}")


if __name__ == "__main__":
    unittest.main()
