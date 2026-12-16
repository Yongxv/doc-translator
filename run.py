"""
文档翻译工具 — 双进程监督启动器

同时启动并监督两个子进程：
  - 认证/下载服务（backend.access_service.run_standalone，按环境配置绑定端口，默认 8503）
  - Streamlit Web 界面（frontend/app.py，固定 8502）

用法:
  python run.py

行为说明:
  - 依赖缺失时直接报错退出，不在启动时自动安装；依赖清单见 requirements.txt
  - 启动前做配置预检（backend.access_config.AccessConfig.from_env）与端口占用检查，
    保证单实例运行；生产环境未配置飞书登录时拒绝启动
  - 先启动认证/下载服务并确认 /healthz 就绪，再启动界面
  - 任一子进程退出时停止另一个，主进程以相应退出码退出；Ctrl+C 依次优雅停止 8502 与 8503
"""
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

# 确保项目路径在 sys.path
PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

# 启动前必须可导入的模块（缺失不自动安装，直接报错）
REQUIRED_MODULES = (
    "streamlit", "uvicorn", "starlette", "httpx", "backend.access_service",
)

STREAMLIT_PORT = 8502          # 界面固定监听端口（与启动命令行参数一致）
ACCESS_STARTUP_TIMEOUT = 30.0  # 认证/下载服务就绪等待上限（秒）
HEALTH_POLL_INTERVAL = 0.5     # 健康端点轮询间隔（秒）
PROBE_TIMEOUT = 2.0            # 端口/健康探测超时（秒）
TERMINATE_GRACE = 10.0         # terminate 后等待退出的宽限（秒），超时升级为 kill


# ---------------------------------------------------------------- 纯逻辑（可测试）

def check_dependencies(required=None, importer=None):
    """检查必需模块是否可导入；返回中文问题列表（空列表表示依赖完整）。

    importer 参数供测试注入假导入函数，避免真实卸载模块。
    """
    if required is None:
        required = REQUIRED_MODULES
    if importer is None:
        import importlib
        importer = importlib.import_module
    problems = []
    for name in required:
        try:
            importer(name)
        except ImportError:
            problems.append(
                f"缺少必需依赖模块 {name}，请先安装 requirements.txt 中的全部依赖后重试。")
    return problems


def build_access_command():
    """构建认证/下载服务子进程命令（-c 方式加载 run_standalone，配置经环境变量传入）。"""
    return [sys.executable, "-c",
            "from backend.access_service import run_standalone; run_standalone()"]


def build_streamlit_args(frontend_path=None):
    """构建 Streamlit 界面子进程命令（cwd 由调用方固定为项目根）。"""
    if frontend_path is None:
        frontend_path = PROJECT_ROOT / "frontend" / "app.py"
    return [
        sys.executable, "-m", "streamlit", "run", str(frontend_path),
        "--server.port", str(STREAMLIT_PORT),
        "--server.address", "0.0.0.0",
        "--server.headless", "true",
        "--server.fileWatcherType", "none",
        "--server.maxUploadSize", "1024",
        "--browser.serverAddress", "localhost",
    ]


def probe_health(url, timeout=PROBE_TIMEOUT):
    """探测健康端点；HTTP 200 视为健康，任何网络异常一律视为不健康。

    说明：verify=False 仅用于本机探测——探测目标是同机回环/自签 TLS 场景，
    健康检查不需要校验证书，也不传输任何数据。
    """
    import httpx
    try:
        response = httpx.get(url, timeout=timeout, verify=False)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def wait_until_ready(url, deadline=ACCESS_STARTUP_TIMEOUT,
                     interval=HEALTH_POLL_INTERVAL, process=None):
    """轮询健康端点直到就绪；返回 True/False。

    process 提供时每轮先检查子进程是否已退出（退出即失败，不再等待）。
    """
    end = time.monotonic() + deadline
    while True:
        if process is not None and process.poll() is not None:
            return False
        if probe_health(url, timeout=max(interval, 0.2)):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(interval)


def port_in_use(host, port, timeout=PROBE_TIMEOUT):
    """TCP 连接探测端口是否被占用（能建立连接即视为占用）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_host(config):
    """健康探测主机：bind_host 绑定具体地址时用该地址，否则用回环地址。"""
    if config.bind_host in ("", "0.0.0.0", "::"):
        return "127.0.0.1"
    return config.bind_host


def check_ports(config):
    """启动前端口占用检查；返回中文问题列表（空列表表示可以启动）。

    认证/下载服务的端口从 config.access_origin 解析，与 run_standalone 实际
    绑定端口一致；若该端口已有健康实例（/healthz 可达）或被其他程序占用，拒绝启动。
    """
    problems = []
    host = _probe_host(config)
    access = urlsplit(config.access_origin)
    access_health = f"{access.scheme}://{host}:{access.port}/healthz"
    if probe_health(access_health):
        problems.append(
            f"端口 {access.port} 上已有本服务实例在运行，请先停止上一实例后再启动。")
    elif port_in_use(host, access.port):
        problems.append(
            f"端口 {access.port} 已被其他程序占用，请先释放该端口或调整 TRANSLATOR_ACCESS_ORIGIN。")
    if port_in_use("127.0.0.1", STREAMLIT_PORT):
        problems.append(
            f"端口 {STREAMLIT_PORT} 已被占用，翻译界面无法启动，请先停止占用该端口的进程。")
    return problems


def stop_process(process, grace=TERMINATE_GRACE):
    """优雅停止子进程：先 terminate，宽限期内未退出再 kill；已退出则跳过。"""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass


def supervise(access_process, ui_process, poll_interval=HEALTH_POLL_INTERVAL):
    """监督两个子进程：任一退出则停止另一个，返回退出进程的退出码。"""
    while True:
        access_code = access_process.poll()
        if access_code is not None:
            stop_process(ui_process)
            return access_code
        ui_code = ui_process.poll()
        if ui_code is not None:
            stop_process(access_process)
            return ui_code
        time.sleep(poll_interval)


# ---------------------------------------------------------------- 启动主流程

def main():
    # 1) 依赖预检：缺失不自动安装，直接退出
    problems = check_dependencies()
    if problems:
        for line in problems:
            print(f"[错误] {line}")
        return 2

    # 2) 配置预检：生产环境未配置飞书登录时 from_env 会抛出中文 ValueError
    from backend.access_config import AccessConfig
    try:
        config = AccessConfig.from_env()
    except ValueError as error:
        print(f"[错误] 环境配置无效：{error}")
        return 2

    # 3) 端口预检：保证单实例与旧服务已退出（服务恢复中断任务的前提）
    problems = check_ports(config)
    if problems:
        for line in problems:
            print(f"[错误] {line}")
        return 2

    ui_port = urlsplit(config.ui_origin).port
    if ui_port != STREAMLIT_PORT:
        print(f"[提示] TRANSLATOR_UI_ORIGIN 端口为 {ui_port}，"
              f"而界面实际监听 {STREAMLIT_PORT}，请确认公开地址配置正确。")

    # 明文 HTTP 风险提示：仅在显式允许不安全 HTTP 且当前为 HTTP 源时打印
    if config.allow_insecure_http and urlsplit(config.ui_origin).scheme == "http":
        print("[警告] 当前以明文 HTTP 对外提供服务（仅限受信任内网联调）：")
        print("        登录会话 Cookie 与文档内容在内网链路上明文传输，存在被同网段")
        print("        窃听或篡改的风险；正式上线请改用 HTTPS 并配置可信证书。")

    # 4) 先启动认证/下载服务，并等待 /healthz 就绪；期间任何异常都
    #    协调停止已创建的子进程，不遗留孤儿进程
    host = _probe_host(config)
    access = urlsplit(config.access_origin)
    access_health = f"{access.scheme}://{host}:{access.port}/healthz"
    print(f"[启动] 认证/下载服务（端口 {access.port}）...")
    access_process = None
    try:
        access_process = subprocess.Popen(build_access_command(), cwd=str(PROJECT_ROOT))
        if not wait_until_ready(access_health, process=access_process):
            exit_code = access_process.poll()
            stop_process(access_process)
            if exit_code is not None:
                print(f"[错误] 认证/下载服务启动失败（进程已退出，退出码 {exit_code}），"
                      f"详细原因见上方服务输出。")
            else:
                print(f"[错误] 认证/下载服务在 {ACCESS_STARTUP_TIMEOUT:.0f} 秒内未就绪"
                      f"（{access_health}），已停止该服务。")
            return 1
        print(f"[就绪] 认证/下载服务：{config.access_origin}")

        # 5) 再启动 Streamlit 界面（启动失败时同样停止已就绪的认证/下载服务）
        print(f"[启动] 翻译界面（端口 {STREAMLIT_PORT}）...")
        ui_process = subprocess.Popen(build_streamlit_args(), cwd=str(PROJECT_ROOT))
    except BaseException:
        # 就绪等待/进程创建期间发生任何异常（含 Ctrl+C）：停止已创建的子进程后向上抛
        if access_process is not None:
            stop_process(access_process)
        raise
    print()
    print("文档翻译工具已启动")
    print(f"  访问地址: {config.ui_origin}")
    print(f"  认证/下载服务: {config.access_origin}")
    print("  按 Ctrl+C 停止全部服务")
    print()

    # 6) 监督循环：任一子进程退出则停止另一个，并以相应退出码退出
    try:
        code = supervise(access_process, ui_process)
    except KeyboardInterrupt:
        print()
        print("收到停止信号，正在依次停止翻译界面与认证/下载服务...")
        stop_process(ui_process)
        stop_process(access_process)
        return 130
    return code if isinstance(code, int) and code >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
