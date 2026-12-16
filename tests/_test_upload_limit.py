"""上传扩容（200MB → 1GB）审查报告问题修复 — 验证脚本

覆盖：
  1. M2: format_file_size 按大小自适应显示 KB/MB/GB
  2. H1: _save_upload_to 分块拷贝到任务目录（内容一致、指针位置从 0 开始）
  3. H2: 下载统一走 8503 鉴权链接（旧 st.download_button / 200MB 双轨阈值已移除）
"""
import io
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

# app.py 顶层有 st.set_page_config 等调用，bare mode 下仅产生警告不影响 import
import warnings
warnings.filterwarnings("ignore")

from frontend.app import format_file_size, _save_upload_to


class FakeUpload(io.BytesIO):
    """模拟 Streamlit UploadedFile（BytesIO + name 属性）"""
    def __init__(self, data: bytes, name: str = "test.docx"):
        super().__init__(data)
        self.name = name
        self.size = len(data)


# ---- 场景 1: format_file_size 自适应显示（M2） ----
assert format_file_size(512) == "0.5 KB", format_file_size(512)
assert format_file_size(15 * 1024 * 1024) == "15.0 MB", format_file_size(15 * 1024 * 1024)
assert format_file_size(1024 * 1024 * 1024) == "1.00 GB"
assert format_file_size(1536 * 1024 * 1024) == "1.50 GB"
# 旧实现大文件会显示 1048576.0 KB，新实现不再出现
assert "1048576" not in format_file_size(1024 * 1024 * 1024)
print("场景 1 PASS: 文件大小自适应显示（B→KB / MB / GB）")

# ---- 场景 2: 上传分块拷贝到任务目录（H1） ----
with tempfile.TemporaryDirectory() as workdir:
    # 2a. 小文件内容一致（目标路径由调用方指定，任务独立目录）
    data = os.urandom(256 * 1024)  # 256KB，跨多个 64KB 块
    target = Path(workdir) / "source.docx"
    _save_upload_to(FakeUpload(data, "small.docx"), target)
    with open(target, "rb") as f:
        assert f.read() == data, "分块拷贝内容不一致"

    # 2b. 大内容（8MB）验证跨块拷贝完整性
    data_big = os.urandom(8 * 1024 * 1024)
    target2 = Path(workdir) / "big.xlsx"
    _save_upload_to(FakeUpload(data_big, "big.xlsx"), target2)
    with open(target2, "rb") as f:
        assert f.read() == data_big, "大文件分块拷贝内容不一致"

    # 2c. 读取过程中指针已被消费过一半，仍应从当前指针拷贝（与 read() 行为一致）
    half = FakeUpload(b"0123456789", "a.pdf")
    half.read(5)  # 消费 5 字节
    target3 = Path(workdir) / "rest.pdf"
    _save_upload_to(half, target3)
    with open(target3, "rb") as f:
        assert f.read() == b"56789", "应从当前指针继续拷贝剩余部分"
print("场景 2 PASS: 上传分块拷贝（内容一致、指针语义正确）")

# ---- 场景 3: 下载统一走 8503 鉴权链接（H2 新语义） ----
# 旧实现按 200MB 阈值分流 st.download_button / 服务器路径提示，已按计划移除：
# 即时结果与历史结果统一使用 {access_origin}/downloads/{task_id} 受保护下载，
# 任何大小（含超过 200MB 的大文件）均由 8503 流式响应，不整文件读入内存。
app_src = (Path(__file__).parent.parent / "frontend" / "app.py").read_text(encoding="utf-8")
assert "st.download_button" not in app_src, "不得恢复绕过本人校验的浏览器直读下载"
assert "_DOWNLOAD_INLINE_LIMIT" not in app_src, "旧 200MB 双轨阈值常量应已移除"
assert "服务器获取" not in app_src and "磁盘路径提示" not in app_src, \
    "不得恢复暴露服务器磁盘路径的提示"
from frontend.access_ui import download_url  # noqa: E402
print("场景 3 PASS: 下载统一走鉴权链接（无 st.download_button / 双轨阈值残留）")

# ---- 场景 4: Streamlit 配置对齐（L3） ----
cfg = Path(__file__).parent.parent / ".streamlit" / "config.toml"
content = cfg.read_text(encoding="utf-8")
assert "maxUploadSize = 1024" in content, "maxUploadSize 应为 1024"
assert "maxMessageSize = 1024" in content, "maxMessageSize 应为 1024（与上传上限对齐）"
print("场景 4 PASS: Streamlit 配置（上传/消息上限均为 1GB）")

# ---- 场景 5: run.py 显式 cwd（M1） ----
run_src = (Path(__file__).parent.parent / "run.py").read_text(encoding="utf-8")
assert 'cwd=str(PROJECT_ROOT)' in run_src, "run.py 应显式设置 cwd 到项目根"
print("场景 5 PASS: run.py 显式工作目录到项目根（配置必生效）")

print()
print("ALL UPLOAD LIMIT TESTS PASSED")
