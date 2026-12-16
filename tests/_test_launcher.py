"""启动器 run.py 的离线测试（不依赖外网与真实飞书凭据）。

覆盖：
  1. build_streamlit_args：命令行参数齐全，frontend/app.py 路径正确
  2. build_access_command：-c 方式加载 run_standalone
  3. check_dependencies：正常环境无问题；注入缺失模块时返回中文提示
  4. probe_health：未监听端口快速返回 False
  5. 端到端冒烟：dev_mode 环境变量下真实启动 8503 子进程，
     /healthz 在超时内就绪且返回 {"status": "ok"}，最后终止子进程
  6. run.py 源码静态断言：无自动安装依赖逻辑、子进程显式 cwd=str(PROJECT_ROOT)
"""
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import httpx  # noqa: E402

import run  # noqa: E402


def _free_port():
    """让系统分配一个空闲高位端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _port_is_free(port):
    """通过 TCP 连接探测端口是否空闲（connect_ex 非 0 表示无监听）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _preferred_port(preferred):
    """优先使用指定端口；被占用时回退到系统分配的空闲端口。"""
    return preferred if _port_is_free(preferred) else _free_port()


class BuildCommandTests(unittest.TestCase):
    """子进程命令构建（纯函数）。"""

    def test_build_streamlit_args(self):
        args = run.build_streamlit_args()
        self.assertEqual(args[0], sys.executable)
        self.assertEqual(args[1:4], ["-m", "streamlit", "run"])
        # frontend/app.py 路径正确
        self.assertIn(str(PROJECT_ROOT / "frontend" / "app.py"), args)

        def flag(name):
            return args[args.index(name) + 1]

        self.assertEqual(flag("--server.port"), "8502")
        self.assertEqual(flag("--server.address"), "0.0.0.0")
        self.assertEqual(flag("--server.headless"), "true")
        self.assertEqual(flag("--server.fileWatcherType"), "none")
        self.assertEqual(flag("--server.maxUploadSize"), "1024")
        self.assertEqual(flag("--browser.serverAddress"), "localhost")

    def test_build_access_command(self):
        cmd = run.build_access_command()
        self.assertEqual(cmd[0], sys.executable)
        self.assertEqual(cmd[1], "-c")
        # -c 方式加载 run_standalone（不修改定稿的服务文件）
        self.assertIn("from backend.access_service import run_standalone", cmd[2])
        self.assertIn("run_standalone()", cmd[2])


class DependencyCheckTests(unittest.TestCase):
    """依赖预检：缺失时不自动安装，返回中文提示（注入式，不真卸载模块）。"""

    def test_all_dependencies_present(self):
        self.assertEqual(run.check_dependencies(), [])

    def test_missing_dependency_reports_chinese_hint(self):
        def fake_importer(name):
            if name == "httpx":
                raise ImportError("No module named 'httpx'")

        problems = run.check_dependencies(importer=fake_importer)
        self.assertEqual(len(problems), 1)
        self.assertIn("httpx", problems[0])
        # 提示必须是中文文案
        self.assertRegex(problems[0], "[\u4e00-\u9fff]")


class ProbeHealthTests(unittest.TestCase):
    """健康端点探测。"""

    def test_unlistened_port_returns_false_quickly(self):
        url = f"http://127.0.0.1:{_free_port()}/healthz"
        start = time.monotonic()
        self.assertFalse(run.probe_health(url, timeout=1.5))
        # 未监听端口应通过连接拒绝快速失败，而非等满超时
        self.assertLess(time.monotonic() - start, 3.0)


class AccessServiceSmokeTests(unittest.TestCase):
    """端到端冒烟：真实启动认证/下载服务子进程（dev_mode，无需飞书凭据）。"""

    def test_access_service_standalone_healthz(self):
        access_port = _preferred_port(18503)
        ui_port = _preferred_port(18502)
        health_url = f"http://127.0.0.1:{access_port}/healthz"

        with tempfile.TemporaryDirectory(prefix="launcher-smoke-") as tmpdir:
            # 三 IdP 键全部不设置 + 回环 UI_ORIGIN → from_env 自动进入 dev_mode；
            # 隔离本进程可能存在的其他 TRANSLATOR_ 变量（未知键会被 from_env 拒绝）
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("TRANSLATOR_")}
            env["TRANSLATOR_UI_ORIGIN"] = f"http://127.0.0.1:{ui_port}"
            env["TRANSLATOR_ACCESS_ORIGIN"] = f"http://127.0.0.1:{access_port}"
            env["TRANSLATOR_PRIVATE_ROOT"] = str(Path(tmpdir) / "private")

            process = subprocess.Popen(
                run.build_access_command(),
                cwd=str(PROJECT_ROOT), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                ready = run.wait_until_ready(health_url, deadline=30, process=process)
                if not ready:
                    run.stop_process(process, grace=10)
                    out, err = process.communicate(timeout=10)
                    self.fail(
                        f"认证/下载服务未在超时内就绪（{health_url}）\n"
                        f"退出码: {process.poll()}\n"
                        f"--- stdout ---\n{(out or b'').decode('utf-8', 'replace')}\n"
                        f"--- stderr ---\n{(err or b'').decode('utf-8', 'replace')}")

                # 就绪后健康端点应持续可探测（probe_health 返回 True 的正例）
                self.assertTrue(run.probe_health(health_url, timeout=3.0))
                # GET /healthz 返回 200 且 {"status": "ok"}
                response = httpx.get(health_url, timeout=5.0)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "ok"})
            finally:
                run.stop_process(process, grace=15)
                if process.poll() is not None:
                    try:
                        process.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
            self.assertIsNotNone(process.poll(), "子进程应已退出")


class RunSourceStaticTests(unittest.TestCase):
    """run.py 源码静态断言。"""

    def test_no_auto_install_and_explicit_cwd(self):
        source = (PROJECT_ROOT / "run.py").read_text(encoding="utf-8")
        # 不得在启动时自动安装依赖
        self.assertNotIn("pip install", source, "run.py 不得包含自动安装依赖逻辑")
        # 子进程必须显式设置 cwd 到项目根（_test_upload_limit 场景5 的要求）
        self.assertIn("cwd=str(PROJECT_ROOT)", source,
                      "子进程必须显式设置 cwd 到项目根")


if __name__ == "__main__":
    unittest.main(verbosity=2)
