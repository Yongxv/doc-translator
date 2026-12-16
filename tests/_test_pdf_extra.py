"""补充验证：部分写入降级 + 扫描版 PDF 检测 + 字号与视觉检查"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pymupdf
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine
from backend.translator.pdf_translator import PdfTranslator


class _MockLLMConfig:
    # 引擎批量/单段翻译路径会读取 llm.config.enable_thinking 判定是否关闭思考；
    # mock 不设置该属性（getattr 默认 None）即走默认分支。
    pass


class MockLLM:
    config = _MockLLMConfig()

    def chat(self, messages, max_tokens=4096, temperature=0.1, timeout=90):
        import re
        user_msg = messages[-1]["content"]
        nums = re.findall(r"^\[(\d+)\]\s*(.*)$", user_msg, re.MULTILINE)
        return "\n".join(f"[{n}] 汽车前照灯模块功能规范要求测试验证" for n, _ in nums)


def make_engine():
    return TranslationEngine(llm=MockLLM(), glossary=GlossaryManager(),
                             batch_size=25, max_workers=1)


# ========= 场景 1: 极小区域 → 4pt 也放不下 → 部分写入降级 =========
print("=" * 60)
print("场景 1: 极小区域部分写入降级")
doc = pymupdf.open()
page = doc.new_page()
# 原文用大字号写入足够高度，但 bbox 紧贴文字：窄高度单行
page.insert_textbox(pymupdf.Rect(50, 50, 200, 80), "Small box",
                    fontsize=9, fontname="helv")
src1 = "_t1.pdf"
doc.save(src1)
doc.close()

# 查看实际提取的 bbox
d = pymupdf.open(src1)
bb = [b["bbox"] for b in d[0].get_text("dict")["blocks"] if b["type"] == 0][0]
d.close()
print(f"  原文块 bbox: {[round(x, 1) for x in bb]} (宽 {bb[2]-bb[0]:.0f} x 高 {bb[3]-bb[1]:.0f})")

engine = make_engine()
translator = PdfTranslator(engine)
stats = translator.translate(src1, "en", "zh", "_t1_out.pdf")
d = pymupdf.open("_t1_out.pdf")
out_text = d[0].get_text("text").replace("\n", "")
has_zh = "汽车" in out_text or "车灯" in out_text
print(f"  stats: written={stats['written_blocks']}, overflow={stats['overflow_blocks']}")
print(f"  输出含中文译文: {has_zh}, 截取: [{out_text.strip()[:30]}]")
d.close()
assert has_zh, "FAIL: 极小区域降级写入失败，译文完全丢失"
print("  PASS: 极小区域至少写入了部分译文（不再整块丢弃）")

# ========= 场景 2: 扫描版 PDF（无文本层）→ 明确报错 =========
print("=" * 60)
print("场景 2: 扫描版 PDF 检测")
doc = pymupdf.open()
page = doc.new_page()
# 放一张图片模拟扫描件（无任何文本）
pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100))
pix.clear_with(200)
page.insert_image(page.rect, pixmap=pix)
doc.save("_t2.pdf")
doc.close()

translator2 = PdfTranslator(make_engine())
try:
    translator2.translate("_t2.pdf", "en", "zh", "_t2_out.pdf")
    print("  FAIL: 未抛出扫描版提示")
    sys.exit(1)
except ValueError as e:
    print(f"  PASS: 抛出明确提示: {str(e)[:50]}...")

# ========= 场景 3: 视觉渲染检查（译文真实可见） =========
print("=" * 60)
print("场景 3: 视觉渲染检查")
d = pymupdf.open("_t1_out.pdf")
pix = d[0].get_pixmap(clip=pymupdf.Rect(50, 50, 200, 80))
# 统计非白色像素（文字渲染后应有深色像素）
dark = sum(1 for x in range(pix.width) for y in range(pix.height)
           if sum(pix.pixel(x, y)) < 500)
print(f"  译文区域深色像素数: {dark} (>0 即文字可见)")
d.close()
assert dark > 0, "FAIL: 译文区域渲染为空白"
print("  PASS: 译文渲染可见")

# 清理
import os
for f in ["_t1.pdf", "_t1_out.pdf", "_t2.pdf", "_t2_out.pdf"]:
    if os.path.exists(f):
        os.unlink(f)

print("=" * 60)
print("ALL SUPPLEMENTARY TESTS PASSED")
