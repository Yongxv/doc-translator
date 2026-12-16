"""词汇库进程级缓存测试（TDD）。

根因：main() 每次 rerun 都新建 TranslationPipeline，render_sidebar 调
pipeline.test_glossary() 触发 glossary 属性从 Excel 全量加载（约 1.5w 条，
实测 2.2s），导致每次切换单选框/点击翻译都卡顿。

修复契约：同一 glossary_file 路径的词汇库在进程内只加载一次，多个
TranslationPipeline 实例共享同一已加载 GlossaryManager。
"""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend import pipeline as pipeline_mod
from backend.pipeline import TranslationPipeline


class _FakeGlossary:
    """记录加载调用的假词汇库；load_excel 不真正解析文件。"""

    def __init__(self, calls):
        self._calls = calls
        self.entries = []
        self.entry_count = 0
        self.is_loaded = False

    def load_excel(self, path):
        self._calls.append(("main", str(path)))
        self.is_loaded = True
        self.entry_count = 5
        return 5

    def load_german_handbook(self, path):
        self._calls.append(("de", str(path)))
        return 0


class GlossaryCacheTests(unittest.TestCase):
    def setUp(self):
        # 每个用例用独立临时目录，保证缓存键唯一、初始为空
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        # 词汇库文件需存在（属性内有 .exists() 判断），内容无关（load 被 fake）
        self.glossary_file = self.root / "g.xlsx"
        self.glossary_file.write_bytes(b"")
        # 清理模块级缓存，避免跨用例污染
        pipeline_mod._GLOSSARY_CACHE.clear()

    def _config(self):
        return SimpleNamespace(translation=SimpleNamespace(
            glossary_file=str(self.glossary_file),
            german_glossary_file="",
        ))

    def test_two_pipelines_share_one_loaded_glossary(self):
        calls = []
        with mock.patch.object(pipeline_mod, "GlossaryManager",
                               lambda: _FakeGlossary(calls)):
            p1 = TranslationPipeline(self._config())
            g1 = p1.glossary
            p2 = TranslationPipeline(self._config())
            g2 = p2.glossary
        # 同一路径只应真正加载一次
        self.assertEqual(calls, [("main", str(self.glossary_file))])
        # 两个全新 pipeline 共享同一已加载实例
        self.assertIs(g1, g2)

    def test_test_glossary_does_not_reload_on_second_pipeline(self):
        calls = []
        with mock.patch.object(pipeline_mod, "GlossaryManager",
                               lambda: _FakeGlossary(calls)):
            ok1, _ = TranslationPipeline(self._config()).test_glossary()
            ok2, _ = TranslationPipeline(self._config()).test_glossary()
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        # render_sidebar 每次都调 test_glossary；缓存后加载只发生一次
        self.assertEqual(len(calls), 1)

    def test_different_paths_cached_separately(self):
        other = self.root / "other.xlsx"
        other.write_bytes(b"")
        calls = []
        cfg_a = SimpleNamespace(translation=SimpleNamespace(
            glossary_file=str(self.glossary_file), german_glossary_file=""))
        cfg_b = SimpleNamespace(translation=SimpleNamespace(
            glossary_file=str(other), german_glossary_file=""))
        with mock.patch.object(pipeline_mod, "GlossaryManager",
                               lambda: _FakeGlossary(calls)):
            ga = TranslationPipeline(cfg_a).glossary
            gb = TranslationPipeline(cfg_b).glossary
        self.assertIsNot(ga, gb)
        self.assertEqual(sorted(p for _, p in calls),
                         sorted([str(self.glossary_file), str(other)]))


if __name__ == "__main__":
    unittest.main()
