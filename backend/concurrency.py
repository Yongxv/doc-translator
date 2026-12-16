# -*- coding: utf-8 -*-
"""进程级并发控制单例。

Streamlit 单进程运行，模块级对象在所有后台翻译线程与 session 间天然共享。
提供三道保护：
  - LLM 全局信号量：限制所有任务对模型服务的并发请求总数；
  - 大文件闸门：限制同一时刻进行内存密集翻译的大文件数量；
  - 运行上限：供 history.begin 原子拒绝超限提交。

容量在进程启动时由 init_from_config 设定一次（Semaphore 容量不可动态改），
未初始化时使用安全默认值，保证 CLI 与单测可用。
"""
import threading
from contextlib import contextmanager

# 安全默认值（未 init_from_config 时生效）
_DEFAULT_LLM = 12
_DEFAULT_BIGFILE = 1
_DEFAULT_MAX_TASKS = 3
_DEFAULT_THRESHOLD_MB = 50

_lock = threading.Lock()
_llm_sem = threading.Semaphore(_DEFAULT_LLM)
_bigfile_gate = threading.Semaphore(_DEFAULT_BIGFILE)
_max_tasks = _DEFAULT_MAX_TASKS
_threshold_bytes = _DEFAULT_THRESHOLD_MB * 1024 * 1024


def init_from_config(cfg) -> None:
    """按 AppConfig.concurrency 重建信号量与参数。仅进程启动时调用一次。"""
    global _llm_sem, _bigfile_gate, _max_tasks, _threshold_bytes
    c = getattr(cfg, "concurrency", None)
    with _lock:
        _max_tasks = int(getattr(c, "max_concurrent_tasks", _DEFAULT_MAX_TASKS))
        _threshold_bytes = int(getattr(c, "big_file_threshold_mb", _DEFAULT_THRESHOLD_MB)) * 1024 * 1024
        _llm_sem = threading.Semaphore(int(getattr(c, "llm_max_concurrency", _DEFAULT_LLM)))
        _bigfile_gate = threading.Semaphore(int(getattr(c, "big_file_max_concurrent", _DEFAULT_BIGFILE)))


def _reset_for_test() -> None:
    """测试辅助：恢复默认信号量与参数。"""
    global _llm_sem, _bigfile_gate, _max_tasks, _threshold_bytes
    with _lock:
        _llm_sem = threading.Semaphore(_DEFAULT_LLM)
        _bigfile_gate = threading.Semaphore(_DEFAULT_BIGFILE)
        _max_tasks = _DEFAULT_MAX_TASKS
        _threshold_bytes = _DEFAULT_THRESHOLD_MB * 1024 * 1024


def max_concurrent_tasks() -> int:
    return _max_tasks


def bigfile_threshold_bytes() -> int:
    return _threshold_bytes


@contextmanager
def llm_slot():
    """包裹一次 LLM 请求，全局并发不超过 llm_max_concurrency。"""
    sem = _llm_sem  # 捕获当前信号量引用，保证 acquire/release 作用于同一对象
    sem.acquire()
    try:
        yield
    finally:
        sem.release()


def try_acquire_bigfile(timeout: float = 0.5) -> bool:
    """带超时尝试获取大文件翻译槽位；成功返回 True（须配对 release_bigfile）。"""
    return _bigfile_gate.acquire(timeout=timeout)


def release_bigfile() -> None:
    _bigfile_gate.release()
