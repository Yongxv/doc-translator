"""
德语词汇手册加载验证测试

场景:
  1. load_german_handbook() 加载条目数 ≥ 9000
  2. 德语索引已构建，可通过 de 语言查找
  3. 三语条目字段完整性（zh/en/de 均非空比例 ≥ 70%）
  4. 章节/小节标题行已正确跳过
  5. 德语停用词过滤（der/die/das 不会出现在匹配结果）
  6. find_relevant_entries() 德语文本匹配正常
  7. config.yaml 能加载 german_glossary_file
  8. 前端 LANG_PAIRS 包含德语方向
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from backend.glossary.loader import GlossaryManager, _GERMAN_STOPWORDS
from backend.config import load_config

GERMAN_FILE = Path(__file__).parent.parent / "data" / "glossary_de.xlsx"


def test_01_load_count():
    """场景 1：加载条目数 ≥ 9000"""
    mgr = GlossaryManager()
    count = mgr.load_german_handbook(GERMAN_FILE)
    print(f"  加载条目: {count}")
    assert count >= 9000, f"期望 ≥ 9000，实际 {count}"
    assert mgr.is_loaded
    print("  PASS")


def test_02_german_index():
    """场景 2：德语索引已构建"""
    mgr = GlossaryManager()
    mgr.load_german_handbook(GERMAN_FILE)
    de_index = mgr._index.get("de", {})
    print(f"  德语索引条目: {len(de_index)}")
    assert len(de_index) >= 5000, f"德语索引太少: {len(de_index)}"
    # 抽样检查某个已知术语
    sample_keys = list(de_index.keys())[:5]
    print(f"  示例: {[k.encode('ascii','replace').decode() for k in sample_keys]}")
    print("  PASS")


def test_03_trilingual_completeness():
    """场景 3：三语完整性（zh/en/de 均非空比例 ≥ 70%）"""
    mgr = GlossaryManager()
    mgr.load_german_handbook(GERMAN_FILE)
    total = len(mgr.entries)
    tri_count = sum(1 for e in mgr.entries if e.zh and e.en and e.de)
    ratio = tri_count / total if total else 0
    print(f"  三语完整: {tri_count}/{total} = {ratio:.1%}")
    assert ratio >= 0.70, f"三语比例太低: {ratio:.1%}"
    print("  PASS")


def test_04_no_chapter_headers():
    """场景 4：章节/小节标题行已跳过"""
    mgr = GlossaryManager()
    mgr.load_german_handbook(GERMAN_FILE)
    for e in mgr.entries:
        assert not e.en.startswith("第一章"), f"发现章节标题: {e.en}"
        assert not e.en.startswith("第十二章"), f"发现章节标题: {e.en}"
        # 小节标题形如 "1.1、xxx"
        import re
        assert not re.match(r'^\d+\.\d+\s*[、.]', e.en), f"发现小节标题: {e.en}"
    print("  未发现残留的章节/小节标题行")
    print("  PASS")


def test_05_german_stopwords():
    """场景 5：德语停用词过滤"""
    mgr = GlossaryManager()
    mgr.load_german_handbook(GERMAN_FILE)
    # 构造一个只包含停用词的文本
    text = "der die das ein eine ist sind und oder in an auf"
    results = mgr.find_relevant_entries(text)
    # 停用词不应匹配任何条目（单词形式）
    de_matches = [e for e in results if e.de.lower() in _GERMAN_STOPWORDS]
    print(f"  停用词匹配数: {len(de_matches)} (应为 0)")
    assert len(de_matches) == 0, f"停用词未过滤: {[e.de for e in de_matches[:5]]}"
    print("  PASS")


def test_06_german_text_matching():
    """场景 6：德语文本匹配正常"""
    mgr = GlossaryManager()
    mgr.load_german_handbook(GERMAN_FILE)
    # 取第一条有效条目做匹配测试
    sample = next((e for e in mgr.entries if e.de and len(e.de) > 4), None)
    assert sample is not None, "没有找到合适的样本条目"
    results = mgr.find_relevant_entries(f"Dies ist ein Test mit {sample.de}")
    matched_des = [e.de for e in results]
    print(f"  样本: {sample.de} → 匹配数: {len(results)}")
    found = sample.de in matched_des
    # 如果样本是单个单词且在停用词中，可能不会匹配
    if ' ' in sample.de or sample.de.lower() not in _GERMAN_STOPWORDS:
        assert found, f"样本 '{sample.de}' 未匹配到"
    print("  PASS")


def test_07_config_german_file():
    """场景 7：config.yaml 加载 german_glossary_file"""
    cfg = load_config()
    de_file = cfg.translation.german_glossary_file
    print(f"  german_glossary_file: {de_file}")
    assert de_file, "german_glossary_file 为空"
    assert "德语" in de_file or "german" in de_file.lower(), f"文件名异常: {de_file}"
    de_path = Path(__file__).parent.parent / de_file
    assert de_path.exists(), f"文件不存在: {de_path}"
    print("  PASS")


def test_08_lang_pairs():
    """场景 8：前端 LANG_PAIRS 包含德语方向"""
    # 直接检查 app.py 源文件
    app_py = Path(__file__).parent.parent / "frontend" / "app.py"
    content = app_py.read_text(encoding="utf-8")
    assert '"德语 → 中文"' in content or "'德语 → 中文'" in content, "缺少 德语→中文"
    assert '"中文 → 德语"' in content or "'中文 → 德语'" in content, "缺少 中文→德语"
    assert '"英语 → 德语"' in content or "'英语 → 德语'" in content, "缺少 英语→德语"
    assert '"德语 → 英语"' in content or "'德语 → 英语'" in content, "缺少 德语→英语"
    # 检查词汇预览显示德语
    assert 'e.de' in content, "词汇预览缺少 e.de"
    print("  4 个德语方向 + 词汇预览均存在")
    print("  PASS")


if __name__ == "__main__":
    tests = [
        test_01_load_count,
        test_02_german_index,
        test_03_trilingual_completeness,
        test_04_no_chapter_headers,
        test_05_german_stopwords,
        test_06_german_text_matching,
        test_07_config_german_file,
        test_08_lang_pairs,
    ]
    passed = failed = 0
    for t in tests:
        label = t.__doc__ or t.__name__
        print(f"\n[{t.__name__}] {label.strip()}")
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL: {e}")
            failed += 1
    print(f"\n{'='*50}")
    print(f"结果: {passed} PASS, {failed} FAIL")
