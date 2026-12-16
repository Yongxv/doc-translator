# -*- coding: utf-8 -*-
"""access_ui 术语上传解析 / 模板 / Runtime 装配测试（TDD）。

运行: python _test_term_upload.py
"""
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import openpyxl  # noqa: E402
from frontend import access_ui  # noqa: E402


def _xlsx_bytes(rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_bytes(rows, encoding="utf-8"):
    text = "\n".join(",".join(str(c) for c in row) for row in rows)
    return text.encode(encoding)


def _env(private_root):
    return {
        "TRANSLATOR_APP_ID": "test-app",
        "TRANSLATOR_APP_SECRET": "only-a-test-secret",
        "TRANSLATOR_ALLOWED_TENANTS": "tenant-a",
        "TRANSLATOR_UI_ORIGIN": "http://127.0.0.1:8502",
        "TRANSLATOR_ACCESS_ORIGIN": "http://127.0.0.1:8503",
        "TRANSLATOR_ALLOW_INSECURE_HTTP": "1",
        "TRANSLATOR_ADMIN_USER_IDS": "ou_admin",
        "TRANSLATOR_PRIVATE_ROOT": str(private_root),
    }


HEADER = ["源语言", "目标语言", "原文术语", "正确译法", "备注"]


class ParseTermUploadTest(unittest.TestCase):
    def test_parse_xlsx_normalizes_lang_names(self):
        content = _xlsx_bytes([
            HEADER,
            ["英语", "中文", "turn signal", "转向灯", "原来译错了"],
            ["en", "zh", "headlamp", "前照灯", ""],
        ])
        rows, errors = access_ui.parse_term_upload(content, "terms.xlsx")
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], {"source_lang": "en", "target_lang": "zh",
                                   "source_term": "turn signal", "target_term": "转向灯",
                                   "note": "原来译错了"})
        self.assertEqual(rows[1]["source_lang"], "en")

    def test_parse_csv_utf8(self):
        content = _csv_bytes([HEADER, ["英语", "中文", "brake", "制动", ""]])
        rows, errors = access_ui.parse_term_upload(content, "t.csv")
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_term"], "brake")

    def test_parse_csv_gbk(self):
        content = _csv_bytes([HEADER, ["英语", "中文", "车灯", "前照灯", ""]], encoding="gbk")
        rows, errors = access_ui.parse_term_upload(content, "t.csv")
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_term"], "车灯")

    def test_missing_columns_returns_error(self):
        content = _xlsx_bytes([["foo", "bar"], ["1", "2"]])
        rows, errors = access_ui.parse_term_upload(content, "t.xlsx")
        self.assertEqual(rows, [])
        self.assertTrue(errors)

    def test_blank_rows_skipped(self):
        content = _xlsx_bytes([HEADER, ["英语", "中文", "a", "b", ""], ["", "", "", "", ""]])
        rows, errors = access_ui.parse_term_upload(content, "t.xlsx")
        self.assertEqual(len(rows), 1)

    def test_unrecognized_lang_passed_through_stripped(self):
        content = _xlsx_bytes([HEADER, ["  Klingon", "中文", "x", "y", ""]])
        rows, errors = access_ui.parse_term_upload(content, "t.xlsx")
        self.assertEqual(rows[0]["source_lang"], "Klingon")

    def test_garbage_bytes_returns_error(self):
        rows, errors = access_ui.parse_term_upload(b"\x00\x01not-a-file", "t.xlsx")
        self.assertEqual(rows, [])
        self.assertTrue(errors)


class TemplateTest(unittest.TestCase):
    def test_template_bytes_loadable_with_expected_header(self):
        content = access_ui.build_term_template()
        wb = openpyxl.load_workbook(io.BytesIO(content))
        ws = wb.active
        header = [c.value for c in ws[1]]
        self.assertEqual(header, HEADER)


class RuntimeWiringTest(unittest.TestCase):
    def test_build_runtime_includes_glossary_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = access_ui.build_runtime(_env(Path(tmp)))
            self.assertIsNotNone(rt.glossary_store)
            self.assertTrue((Path(tmp) / "db" / "user_glossary.db").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
