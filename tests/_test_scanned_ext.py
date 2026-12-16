import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

"""回归测试：扫描件 PDF 经 OCR 重建为 DOCX 后，history.complete() 必须归档
workdir 内真实产物（output.docx），而非去校验并不存在的原始 .pdf staging 文件。

Bug 类：GBT3672.1-2025.pdf（中文扫描件）翻译始终显示"翻译失败，请重试"。
根因：begin() 依据原始上传名把 output_ext 固定为 .pdf、staging_path=output.pdf；
      pipeline 对无文字层 PDF 走 OCR 重建为 DOCX，实际在 workdir 写出 output.docx，
      并在 result['output_path'] 返回其绝对路径；complete() 却忽略 result，直接用
      task.staging_path(output.pdf) 校验归档 → ArchiveError("归档文件不存在")
      → 后台线程收敛为通用 translation_failed，用户看不到真实原因。

安全约束：绝不信任 result['output_path'] 的绝对路径（可能是越权路径），仅在
      task.workdir 内按同名换扩展定位真实文件。
"""
import tempfile
import unittest
from pathlib import Path

from backend.access_config import AccessConfig
from backend.state_store import StateStore
from backend.history import HistoryService


def _build(tmp: str):
    cfg = AccessConfig(
        app_id="test-app", app_secret="test-secret",
        allowed_tenants=frozenset({"test-tenant"}),
        ui_origin="http://127.0.0.1:8502",
        access_origin="http://127.0.0.1:8503",
        private_root=Path(tmp),
        dev_mode=True,
    )
    store = StateStore(cfg)
    hist = HistoryService(store)
    token = store.create_session("test-tenant", "user-1", "Tester")
    return hist, token


class ScannedExtRegression(unittest.TestCase):
    def test_complete_honors_scanned_docx_output_for_pdf_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist, token = _build(tmp)
            task = hist.begin(token, "GBT3672.1-2025.pdf", "en", "zh", "mono", "direct")
            self.assertEqual(task.output_ext, ".pdf")
            self.assertEqual(task.staging_path, task.workdir / "output.pdf")

            # pipeline 对无文字层 PDF 做 OCR 重建，实际产物是 output.docx
            produced = task.workdir / "output.docx"
            produced.write_bytes(b"fake-docx-payload")
            result = {
                "success": True,
                "output_path": str(produced),
                "stats": {"total_segments": 5, "total_translated": 5, "pages": 1},
                "file_type": ".docx",
            }

            record = hist.complete(task, result=result)

            self.assertTrue((task.workdir.parent / "result.docx").exists())
            self.assertFalse((task.workdir.parent / "result.pdf").exists())
            self.assertEqual(record.output_ext, ".docx")

    def test_complete_does_not_trust_absolute_output_path(self):
        # 伪造越权绝对路径：complete 不得采用，仍应归档 workdir 内的 staging。
        with tempfile.TemporaryDirectory() as tmp:
            hist, token = _build(tmp)
            task = hist.begin(token, "doc.pdf", "en", "zh", "mono", "direct")
            task.staging_path.write_bytes(b"staging-payload")
            outside = Path(tmp) / "evil" / "result.pdf"
            outside.parent.mkdir(parents=True, exist_ok=True)
            outside.write_bytes(b"evil")
            result = {"success": True, "output_path": str(outside),
                      "stats": {}, "file_type": ".pdf"}

            record = hist.complete(task, result=result)

            self.assertTrue((task.workdir.parent / "result.pdf").exists())
            self.assertEqual(
                (task.workdir.parent / "result.pdf").read_bytes(), b"staging-payload")

    def test_normal_pdf_staging_still_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist, token = _build(tmp)
            task = hist.begin(token, "normal.pdf", "en", "zh", "mono", "direct")
            produced = task.workdir / "output.pdf"
            produced.write_bytes(b"fake-pdf-payload")
            result = {"success": True, "output_path": str(produced),
                      "stats": {}, "file_type": ".pdf"}

            record = hist.complete(task, result=result)

            self.assertTrue((task.workdir.parent / "result.pdf").exists())
            self.assertEqual(record.output_ext, ".pdf")


if __name__ == "__main__":
    unittest.main()
