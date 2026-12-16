# 多文件并发翻译（运行上限 3）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: 用 superpowers:subagent-driven-development（推荐）或 superpowers:executing-plans 逐任务实施本计划。步骤用 checkbox（`- [ ]`）语法跟踪。

**Goal:** 用户可累积提交多个翻译任务，系统同时最多并行运行 3 个，并对 LLM 总并发与大文件翻译做进程级资源保护。

**Architecture:** 新增 `backend/concurrency.py` 持有三个进程级信号量/参数单例（LLM 总并发、大文件闸门、运行上限）；`base.py` 在两处 LLM 请求包裹全局信号量；`access_ui.py` 后台线程对大文件走可取消的闸门；`history.begin()` 在事务内原子计数拒绝超限提交；前端以 DB `list_running` 为真相源渲染最多 3 张进度卡。数据层已支持多任务，不改 tasks 表 schema。

**Tech Stack:** Python 3.13、Streamlit、threading.Semaphore、SQLite（WAL）、Docker Compose 部署。

**项目约定（务必遵守）：**
- **无 Git**：所有"提交"步骤替换为"备份原文件"（`copy 文件 文件.bak_mfc`）；不执行 `git`。
- **测试运行器**：项目未安装 pytest，一律用 `& .\.venv\Scripts\python.exe _test_xxx.py`（unittest，`python 文件.py` 直接跑）。
- **PowerShell 假 ExitCode**：unittest 输出 `OK` 但 ExitCode 可能为 1（stderr 假象），**判成败看输出中的 `OK`/`FAILED` 与 `Ran N tests`**，不要只看退出码。
- **命令分隔符**用 `;`（PowerShell 不支持 `&&`）。
- **数据不出内网**；**不改动** PDF 排版、模型预检、词汇库等既有功能。
- 设计依据见 `docs/superpowers/specs/2026-10-15-multi-file-concurrent-translation-design.md`。

---

## File Structure

| 文件 | 职责 | 动作 |
|---|---|---|
| `backend/concurrency.py` | 进程级并发控制：LLM 信号量、大文件闸门、运行上限、阈值；`init_from_config` | 新建 |
| `backend/config.py` | 新增 `ConcurrencyConfig` dataclass 并入 `AppConfig` + `load_config` 解析 | 改 |
| `config.yaml` | 新增 `concurrency` 段 | 改 |
| `backend/history.py` | 新增 `ConcurrencyLimitReached`；`begin()` 事务内原子计数拒绝超限 | 改 |
| `backend/translator/base.py` | 两处 `self.llm.chat(...)` 包裹 `concurrency.llm_slot()` | 改 |
| `frontend/access_ui.py` | 后台线程大文件可取消闸门；重导出 `ConcurrencyLimitReached` | 改 |
| `frontend/app.py` | `_get_runtime` 初始化信号量；`_resolve_active_tasks`（复数）；多任务进度卡与完成结果渲染 | 改 |
| `_test_concurrency.py` | 信号量/上限/阈值/初始化单测 | 新建 |
| `_test_history_integration.py` | begin 超限拒绝 + 原子性 | 扩 |
| `_test_llm_concurrency.py` | LLM 全局并发不超上限 | 新建 |
| `_test_bigfile_gate.py` | 大文件闸门串行 + 等待中可取消 | 新建 |

任务顺序：1 配置与并发模块 → 2 上限拒绝 → 3 LLM 限流 → 4 大文件闸门 → 5 前端多任务 → 6 回归与部署。每个任务独立可测、累积交付。

---

## Task 1: `ConcurrencyConfig` + `backend/concurrency.py`

**Files:**
- Modify: `backend/config.py`（新增 dataclass、AppConfig 字段、load_config 解析）
- Create: `backend/concurrency.py`
- Modify: `config.yaml`（新增 concurrency 段）
- Test: `_test_concurrency.py`

- [ ] **Step 1: 写失败测试 `_test_concurrency.py`**

```python
# -*- coding: utf-8 -*-
"""并发控制模块单测：信号量容量、上限、阈值、初始化、并发不超限。

运行: python _test_concurrency.py
"""
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig, load_config


class ConcurrencyModuleTest(unittest.TestCase):
    def test_defaults_before_init(self):
        # 未 init 时提供安全默认值，保证 CLI/测试可用
        concurrency._reset_for_test()
        self.assertEqual(concurrency.max_concurrent_tasks(), 3)
        self.assertEqual(concurrency.bigfile_threshold_bytes(), 50 * 1024 * 1024)

    def test_init_from_config_sets_values(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(
            max_concurrent_tasks=2, llm_max_concurrency=5,
            big_file_threshold_mb=10, big_file_max_concurrent=1)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        self.assertEqual(concurrency.max_concurrent_tasks(), 2)
        self.assertEqual(concurrency.bigfile_threshold_bytes(), 10 * 1024 * 1024)

    def test_llm_slot_caps_concurrency(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(llm_max_concurrency=3)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        peak = {"now": 0, "max": 0}
        lock = threading.Lock()

        def worker():
            with concurrency.llm_slot():
                with lock:
                    peak["now"] += 1
                    peak["max"] = max(peak["max"], peak["now"])
                time.sleep(0.05)
                with lock:
                    peak["now"] -= 1

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(peak["max"], 3)
        self.assertGreaterEqual(peak["max"], 1)

    def test_bigfile_gate_serializes(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(big_file_max_concurrent=1)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)
        self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
        # 槽位已占：第二次在短超时内获取失败
        self.assertFalse(concurrency.try_acquire_bigfile(timeout=0.1))
        concurrency.release_bigfile()
        self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
        concurrency.release_bigfile()

    def test_load_config_parses_concurrency(self):
        cfg = load_config()
        self.assertIsInstance(cfg.concurrency, ConcurrencyConfig)
        self.assertEqual(cfg.concurrency.max_concurrent_tasks, 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
```

- [ ] **Step 2: 运行测试确认 RED**

Run: `& .\.venv\Scripts\python.exe _test_concurrency.py`
Expected: FAIL / ERROR（`ModuleNotFoundError: backend.concurrency` 或 `ImportError: ConcurrencyConfig`）

- [ ] **Step 3: 改 `backend/config.py` 新增 `ConcurrencyConfig`**

在 `OutputConfig` dataclass 之后（第 38 行附近）插入：

```python
@dataclass
class ConcurrencyConfig:
    """多文件并发翻译的资源控制参数。"""
    max_concurrent_tasks: int = 3       # 同时运行任务上限
    llm_max_concurrency: int = 12       # 全局 LLM 请求并发上限
    big_file_threshold_mb: int = 50     # 大文件阈值（MB）
    big_file_max_concurrent: int = 1    # 大文件同时翻译槽位
```

在 `AppConfig` 的 `output` 字段之后（第 50 行附近）新增一行：

```python
    output: OutputConfig = field(default_factory=OutputConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
```

在 `load_config` 的"输出配置"块之后（第 110 行附近）新增：

```python
    # 并发配置
    if "concurrency" in raw:
        cfg.concurrency = ConcurrencyConfig(**raw["concurrency"])
```

- [ ] **Step 4: 创建 `backend/concurrency.py`**

```python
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
    _llm_sem.acquire()
    try:
        yield
    finally:
        _llm_sem.release()


def try_acquire_bigfile(timeout: float = 0.5) -> bool:
    """带超时尝试获取大文件翻译槽位；成功返回 True（须配对 release_bigfile）。"""
    return _bigfile_gate.acquire(timeout=timeout)


def release_bigfile() -> None:
    _bigfile_gate.release()
```

- [ ] **Step 5: 改 `config.yaml` 新增 concurrency 段**

在 `translation:` 段之后、`output:` 段之前插入：

```yaml
# ==================== 并发控制 ====================
concurrency:
  # 同时运行的翻译任务上限（达上限时禁用上传/开始并提示，不排队）
  max_concurrent_tasks: 3
  # 全局 LLM 请求并发上限（所有任务共享，保护内网模型服务）
  llm_max_concurrency: 12
  # 大文件阈值（MB）：超过则须获取大文件槽位才进入翻译
  big_file_threshold_mb: 50
  # 大文件同时翻译槽位（内存保护）
  big_file_max_concurrent: 1
```

- [ ] **Step 6: 运行测试确认 GREEN**

Run: `& .\.venv\Scripts\python.exe _test_concurrency.py`
Expected: `Ran 5 tests ... OK`

- [ ] **Step 7: 备份并校验编译（无 Git）**

Run: `& .\.venv\Scripts\python.exe -m py_compile backend/concurrency.py backend/config.py; echo "compile=$?"`
Expected: `compile=True`（无 SyntaxError 输出）

---

## Task 2: `history.begin()` 原子拒绝超限提交

**Files:**
- Modify: `backend/history.py`（新增异常类；重写 `begin` 事务块）
- Modify: `frontend/access_ui.py`（重导出 `ConcurrencyLimitReached`）
- Test: `_test_history_integration.py`（扩展）

- [ ] **Step 1: 在 `_test_history_integration.py` 末尾（`if __name__` 之前）追加失败测试**

先确认文件顶部已 import `HistoryService` 与有测试基类可复用登录/建库（参照现有 `BackgroundTranslationTests` 的 `self.login()`、`self.history`、`self.params()`）。追加：

```python
class ConcurrencyLimitTest(unittest.TestCase):
    """begin() 达运行上限时原子拒绝（ConcurrencyLimitReached）。"""

    def setUp(self):
        from backend import concurrency
        concurrency._reset_for_test()
        # 复用本文件既有的临时库/登录夹具：见 BackgroundTranslationTests.setUp
        self.base = BackgroundTranslationTests("run")
        self.base.setUp()
        self.history = self.base.history
        self.token = self.base.login()

    def tearDown(self):
        from backend import concurrency
        concurrency._reset_for_test()
        self.base.tearDown()

    def test_begin_rejects_over_limit(self):
        from backend.history import ConcurrencyLimitReached
        p = self.base.params()
        self.history.begin(self.token, p["original_name"], p["source_lang"],
                           p["target_lang"], p["layout"], p["strategy"])
        self.history.begin(self.token, p["original_name"], p["source_lang"],
                           p["target_lang"], p["layout"], p["strategy"])
        self.history.begin(self.token, p["original_name"], p["source_lang"],
                           p["target_lang"], p["layout"], p["strategy"])
        # 第 4 个（默认上限 3）应被拒绝
        with self.assertRaises(ConcurrencyLimitReached):
            self.history.begin(self.token, p["original_name"], p["source_lang"],
                               p["target_lang"], p["layout"], p["strategy"])

    def test_limit_is_per_owner(self):
        from backend.history import ConcurrencyLimitReached
        p = self.base.params()
        for _ in range(3):
            self.history.begin(self.token, p["original_name"], p["source_lang"],
                               p["target_lang"], p["layout"], p["strategy"])
        other = self.base.store.create_session("tenant-a", "ou-bob", "Bob")
        # 其他用户不受本人上限影响
        self.history.begin(other, p["original_name"], p["source_lang"],
                           p["target_lang"], p["layout"], p["strategy"])
```

> 注：若 `BackgroundTranslationTests` 未暴露 `self.store`，改用其已有的建库属性（阅读该测试类 setUp 确认属性名，如 `self.base.store` 或 `self.base.history._store`）。`create_session` 签名参照 `_test_access_control.py` 中 `self.store.create_session("tenant-a", "ou-bob", "Bob")`。

- [ ] **Step 2: 运行确认 RED**

Run: `& .\.venv\Scripts\python.exe _test_history_integration.py ConcurrencyLimitTest`
Expected: FAIL（`ImportError: cannot import name 'ConcurrencyLimitReached'`）

- [ ] **Step 3: 在 `backend/history.py` 新增异常类**

在 `class ArchiveError(Exception):` 之后（第 30 行附近）新增：

```python
class ConcurrencyLimitReached(Exception):
    """同一用户同时进行中的翻译任务已达上限（已脱敏，供前端中性提示）。"""
```

在文件顶部 import 区（第 25 行 `from .state_store import ...` 之后）新增：

```python
from . import concurrency
```

- [ ] **Step 4: 重写 `begin()` 的工作目录创建与事务块（原 L173-189）**

将原代码：

```python
        ext = PurePosixPath(name).suffix.lower()
        output_ext = ext
        task_id = str(uuid.uuid4())
        workdir = self._config.private_root / "tasks" / task_id / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        handle = TaskHandle(
            task_id=task_id, owner_id=principal.user_id, workdir=workdir,
            input_path=workdir / ("source" + ext), staging_path=workdir / ("output" + output_ext),
            original_name=name, output_ext=output_ext,
            source_lang=source_lang, target_lang=target_lang, layout=layout, strategy=strategy)
        with self._store.transaction() as connection:
            connection.execute(
                "INSERT INTO tasks(task_id, owner_id, original_name, source_lang, target_lang, "
                "layout, strategy, status, created_at) VALUES(?,?,?,?,?,?,?,'running',?)",
                (task_id, principal.user_id, name, source_lang, target_lang,
                 layout, strategy, self._clock()))
        return handle
```

替换为（先原子计数+插入，成功后再建工作目录，避免拒绝时残留空目录）：

```python
        ext = PurePosixPath(name).suffix.lower()
        output_ext = ext
        task_id = str(uuid.uuid4())
        # 运行上限：在同一事务内原子计数，达上限则拒绝（多标签页并发提交也不突破）。
        with self._store.transaction() as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM tasks WHERE owner_id=? AND status='running'",
                (principal.user_id,)).fetchone()
            running = row[0] if row else 0
            if running >= concurrency.max_concurrent_tasks():
                raise ConcurrencyLimitReached(
                    "已达同时翻译上限，请等待现有任务完成后再提交。")
            connection.execute(
                "INSERT INTO tasks(task_id, owner_id, original_name, source_lang, target_lang, "
                "layout, strategy, status, created_at) VALUES(?,?,?,?,?,?,?,'running',?)",
                (task_id, principal.user_id, name, source_lang, target_lang,
                 layout, strategy, self._clock()))
        workdir = self._config.private_root / "tasks" / task_id / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        handle = TaskHandle(
            task_id=task_id, owner_id=principal.user_id, workdir=workdir,
            input_path=workdir / ("source" + ext), staging_path=workdir / ("output" + output_ext),
            original_name=name, output_ext=output_ext,
            source_lang=source_lang, target_lang=target_lang, layout=layout, strategy=strategy)
        return handle
```

- [ ] **Step 5: `frontend/access_ui.py` 重导出 `ConcurrencyLimitReached`**

改第 27 行 import：

```python
from backend.history import ArchiveError, ConcurrencyLimitReached, HistoryService, TaskRecord
```

在 `__all__`（第 31-39 行）列表内 `"ArchiveError",` 之后加入 `"ConcurrencyLimitReached",`。

- [ ] **Step 6: 运行确认 GREEN**

Run: `& .\.venv\Scripts\python.exe _test_history_integration.py ConcurrencyLimitTest`
Expected: `Ran 2 tests ... OK`

再跑整个集成套件确认无回归：
Run: `& .\.venv\Scripts\python.exe _test_history_integration.py`
Expected: 末尾 `OK`（原有 BackgroundTranslationTests 等全绿）

---

## Task 3: `base.py` LLM 全局并发限流

**Files:**
- Modify: `backend/translator/base.py`（import + 两处 chat 包裹）
- Test: `_test_llm_concurrency.py`

- [ ] **Step 1: 写失败测试 `_test_llm_concurrency.py`**

```python
# -*- coding: utf-8 -*-
"""LLM 全局并发限流：多引擎并发翻译时对 llm.chat 的同时调用不超过上限。

运行: python _test_llm_concurrency.py
"""
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig
from backend.glossary.loader import GlossaryManager
from backend.model.llm import LLMClient
from backend.translator.base import TranslationEngine


class CountingLLM:
    """记录并发峰值的假 LLM；config.enable_thinking=False 走 thinking_off 分支。"""

    def __init__(self):
        from types import SimpleNamespace
        self.config = SimpleNamespace(enable_thinking=False, supports_system_role=True)
        self._lock = threading.Lock()
        self.now = 0
        self.peak = 0

    def chat(self, messages, **kwargs):
        with self._lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(0.05)
        with self._lock:
            self.now -= 1
        # 返回与输入段数匹配的 [N] 编号响应
        user = messages[-1]["content"]
        import re
        nums = re.findall(r"\[(\d+)\]", user)
        if nums:
            return "\n".join(f"[{n}] 译文{n}" for n in dict.fromkeys(nums))
        return "[1] 译文"


class LLMConcurrencyCapTest(unittest.TestCase):
    def test_global_cap_across_engines(self):
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(llm_max_concurrency=2)
        concurrency._reset_for_test()
        concurrency.init_from_config(cfg)

        shared = CountingLLM()
        engines = [
            TranslationEngine(llm=shared, glossary=GlossaryManager(),
                              batch_size=1, max_workers=4, timeout=30)
            for _ in range(3)
        ]
        texts = ["Hello world segment number %d" % i for i in range(8)]

        def run(eng):
            eng._collect_and_translate(
                [(i, type("S", (), {"text": t, "translation": "", "setter": lambda x: None})())
                 for i, t in enumerate(texts)], "en", "zh", "翻译中", None)

        threads = [threading.Thread(target=run, args=(e,)) for e in engines]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(shared.peak, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
```

> 实施提示：`_collect_and_translate` 的确切签名以 `backend/translator/base.py` 为准（阅读该方法确认参数顺序与 segment 结构）。若直接构造 segment 对象过繁，可改为对每个 engine 调用更高层的 `_translate_batch_call(texts, "en", "zh")` 并发压测——目标是让多个 `self.llm.chat` 并发发生，断言 `shared.peak <= 2`。用能真实触发并发 chat 的最小调用即可。

- [ ] **Step 2: 运行确认 RED**

Run: `& .\.venv\Scripts\python.exe _test_llm_concurrency.py`
Expected: FAIL（`shared.peak` 大于 2，因当前无限流，3 引擎 ×4 workers 并发打满）

- [ ] **Step 3: `base.py` 顶部新增 import**

在第 19 行 `from backend.glossary.loader import ...` 之后新增：

```python
from backend import concurrency
```

- [ ] **Step 4: 包裹批量翻译的 chat 调用（原 L264-269）**

将：

```python
        response = self.llm.chat(
            messages,
            temperature=0.1,
            max_tokens=max_tokens,
            timeout=self.timeout,
        )
```

替换为：

```python
        with concurrency.llm_slot():
            response = self.llm.chat(
                messages,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout=self.timeout,
            )
```

- [ ] **Step 5: 包裹单段重试的 chat 调用（原 L373-378）**

将该处：

```python
        response = self.llm.chat(
            messages,
            temperature=0.1,
            max_tokens=max_tokens,
            timeout=self.timeout,
        )
```

替换为：

```python
        with concurrency.llm_slot():
            response = self.llm.chat(
                messages,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout=self.timeout,
            )
```

> 两处代码文本相同，SearchReplace 时须带足上下文分别定位（批量处其后紧跟 `return self._refill_lost_translations(`；单段处位于其所在方法内，用前后行区分），或分两次调用逐处替换。

- [ ] **Step 6: 运行确认 GREEN + 回归**

Run: `& .\.venv\Scripts\python.exe _test_llm_concurrency.py`
Expected: `Ran 1 test ... OK`

Run: `& .\.venv\Scripts\python.exe _test_batch_completeness.py`
Expected: `CompletenessGuardTest` 全部 `ok`（`BilingualLongParagraphTest` 的 PDF 渲染失败为既有本地 pymupdf 环境问题，与本任务无关，见 Notes）

Run: `& .\.venv\Scripts\python.exe -m py_compile backend/translator/base.py; echo "compile=$?"`
Expected: `compile=True`

---

## Task 4: `access_ui.py` 大文件可取消闸门

**Files:**
- Modify: `frontend/access_ui.py`（import concurrency；重写 `_run_translation_background`）
- Test: `_test_bigfile_gate.py`

- [ ] **Step 1: 写失败测试 `_test_bigfile_gate.py`**

```python
# -*- coding: utf-8 -*-
"""大文件闸门：超过阈值的文件须获取全局槽位才翻译；等待期间可被取消。

运行: python _test_bigfile_gate.py
"""
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))

from backend import concurrency
from backend.config import AppConfig, ConcurrencyConfig
from frontend import access_ui


class FakeHistory:
    def __init__(self, cancel=False):
        self._cancel = cancel
        self.steps = []
        self.completed = False
        self.cancelled = False
        self.failed = False

    def update_progress(self, task, step, cur, total):
        self.steps.append(step)

    def is_cancel_requested(self, task):
        return self._cancel

    def complete(self, task, result=None):
        self.completed = True

    def fail_cancelled(self, task):
        self.cancelled = True

    def fail(self, task, error=None):
        self.failed = True

    def cleanup_work(self, task):
        pass


class FakePipeline:
    def __init__(self):
        self.calls = 0

    def quick_check_model(self, timeout=15):
        return True, "ok"

    def translate_file(self, **kwargs):
        self.calls += 1
        return {"success": True}


def _make_task(tmp, size_bytes):
    inp = Path(tmp) / "source.pdf"
    inp.write_bytes(b"x" * size_bytes)
    return SimpleNamespace(
        task_id="t1", owner_id=1, input_path=inp,
        staging_path=Path(tmp) / "output.pdf", workdir=Path(tmp))


class BigFileGateTest(unittest.TestCase):
    def setUp(self):
        concurrency._reset_for_test()
        cfg = AppConfig()
        cfg.concurrency = ConcurrencyConfig(big_file_threshold_mb=1, big_file_max_concurrent=1)
        concurrency.init_from_config(cfg)

    def test_small_file_skips_gate(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 100)  # < 1MB
            h, p = FakeHistory(), FakePipeline()
            access_ui._run_translation_background(h, task, self._params(), p)
            self.assertTrue(h.completed)
            self.assertNotIn("等待翻译槽位", h.steps)

    def test_big_file_waits_for_slot(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 2 * 1024 * 1024)  # > 1MB
            # 先占住唯一槽位
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
            h, p = FakeHistory(), FakePipeline()
            done = threading.Event()

            def run():
                access_ui._run_translation_background(h, task, self._params(), p)
                done.set()

            t = threading.Thread(target=run, daemon=True)
            t.start()
            time.sleep(0.3)
            # 仍卡在等待槽位：未开始翻译、未结束
            self.assertEqual(p.calls, 0)
            self.assertFalse(done.is_set())
            self.assertIn("等待翻译槽位", h.steps)
            concurrency.release_bigfile()
            self.assertTrue(done.wait(timeout=3))
            self.assertTrue(h.completed)
            self.assertEqual(p.calls, 1)

    def test_big_file_cancel_while_waiting(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            task = _make_task(tmp, 2 * 1024 * 1024)
            self.assertTrue(concurrency.try_acquire_bigfile(timeout=0.1))
            h, p = FakeHistory(cancel=True), FakePipeline()
            access_ui._run_translation_background(h, task, self._params(), p)
            self.assertTrue(h.cancelled)
            self.assertEqual(p.calls, 0)
            concurrency.release_bigfile()

    def _params(self):
        return {"source_lang": "en", "target_lang": "zh", "layout": "mono"}


if __name__ == "__main__":
    unittest.main(verbosity=2)
```

- [ ] **Step 2: 运行确认 RED**

Run: `& .\.venv\Scripts\python.exe _test_bigfile_gate.py`
Expected: FAIL（`test_big_file_waits_for_slot` / `test_big_file_cancel_while_waiting` 失败，因当前后台函数不检查文件大小、不走闸门）

- [ ] **Step 3: `access_ui.py` 顶部 import concurrency**

在第 28 行 `from backend.state_store import ...` 之后新增：

```python
from backend import concurrency
```

- [ ] **Step 4: 重写 `_run_translation_background`（原 L454-505）**

用以下完整实现替换整个函数体（保留原 docstring 风格，新增大文件闸门）：

```python
def _run_translation_background(history: HistoryService, task, params: dict,
                                pipeline) -> None:
    """后台守护线程主体：预检 →（大文件则等槽位）→ 翻译 → complete/fail → 清理。

    线程内任何异常都不得外泄（会被解释器静默丢弃），统一收敛为任务失败终态，
    保证前端轮询总能观察到 running → success/failed 的状态迁移。
    大文件（> 阈值）须先获取全局大文件槽位，等待期间可被取消。
    """
    acquired = False
    try:
        model_ok, _model_msg = pipeline.quick_check_model(timeout=15)
        if not model_ok:
            history.fail(task)
            return

        # 大文件闸门：内存保护，同一时刻仅允许有限个大文件在翻译。
        try:
            size = task.input_path.stat().st_size
        except OSError:
            size = 0
        if size > concurrency.bigfile_threshold_bytes():
            history.update_progress(task, "等待翻译槽位", 0, 0)
            while not concurrency.try_acquire_bigfile(timeout=0.5):
                if history.is_cancel_requested(task):
                    history.fail_cancelled(task)
                    return
            acquired = True

        throttle = _ProgressThrottle(history, task)
        result = pipeline.translate_file(
            file_path=str(task.input_path),
            source_lang=params["source_lang"],
            target_lang=params["target_lang"],
            output_path=str(task.staging_path),
            progress_callback=throttle.emit,
            output_mode=params["layout"],
        )
        if isinstance(result, dict) and result.get("success"):
            history.complete(task, result=result)
        else:
            code = result.get("error_code") if isinstance(result, dict) else None
            if code == "scan_unreadable":
                history.fail_scan_unreadable(task)
            elif code == "empty_document":
                history.fail_empty_document(task)
            elif code == "cancelled":
                history.fail_cancelled(task)
            else:
                history.fail(task)
    except TranslationCancelled:
        try:
            history.fail_cancelled(task)
        except Exception:
            pass
    except Exception:
        try:
            history.fail(task)
        except Exception:
            pass
    finally:
        if acquired:
            try:
                concurrency.release_bigfile()
            except Exception:
                pass
        try:
            history.cleanup_work(task)
        except Exception:
            pass
```

- [ ] **Step 5: 运行确认 GREEN**

Run: `& .\.venv\Scripts\python.exe _test_bigfile_gate.py`
Expected: `Ran 3 tests ... OK`

Run: `& .\.venv\Scripts\python.exe -m py_compile frontend/access_ui.py; echo "compile=$?"`
Expected: `compile=True`

---

## Task 5: 前端多任务渲染（`frontend/app.py`）

**Files:**
- Modify: `frontend/app.py`（`_get_runtime` 初始化；`_resolve_active_task`→复数；main 控制流；进度 fragment 多卡；取消状态按 task_id）

> 前端为 Streamlit 脚本，无纯单测覆盖；本任务以 `py_compile` + 人工/浏览器验证为主，逻辑正确性由 Task 2-4 的后端测试保障。改动前**先备份** `frontend/app.py`。

- [ ] **Step 1: 备份**

Run: `Copy-Item frontend/app.py frontend/app.py.bak_mfc`

- [ ] **Step 2: `_get_runtime()` 初始化信号量（原 L145-151）**

替换为：

```python
@st.cache_resource
def _get_runtime():
    """访问控制运行时：与 8503 认证服务共享同一 SQLite 与私有存储目录。

    进程单例，天然只执行一次：在此按 config 初始化并发信号量容量。
    配置非法时 ValueError 原样抛出（中文消息），由 main() 渲染错误页。
    """
    from backend import concurrency
    concurrency.init_from_config(load_config())
    return access_ui.build_runtime()
```

- [ ] **Step 3: `_resolve_active_task` → `_resolve_active_tasks`（原 L920-946 整个函数）**

用以下实现替换（返回当前用户全部 running 任务记录列表，以 DB 为真相源）：

```python
def _resolve_active_tasks(runtime, token):
    """返回当前用户进行中的任务记录列表（最多 max_concurrent_tasks 个）。

    以数据库 list_running 为唯一真相源：刷新、多标签页均一致，不依赖
    session_state 中的单个活动任务 id。
    """
    from backend import concurrency
    try:
        running = runtime.history.list_running(token)
    except AccessDenied:
        return None  # 会话失效：调用方提示重新登录
    return running[:concurrency.max_concurrent_tasks()]
```

- [ ] **Step 4: 重写 `render_progress_fragment` 支持多任务（原 L989-1041）**

替换为（遍历多个 task_id，各渲染一卡；任一进入终态则记录到 `_completed_tasks` 并整页刷新）：

```python
@st.fragment(run_every="1s")
def render_progress_fragment(runtime, token, task_ids):
    """多任务进度轮询片段：每秒局部刷新，逐个读库更新进度卡。

    任一任务进入终态：成功/失败/终止结果写入 session_state['_completed_tasks']
    （dict: task_id -> 结果），随后整页刷新以渲染结果并更新上传区禁用态。
    """
    changed = False
    completed = st.session_state.setdefault("_completed_tasks", {})
    for task_id in task_ids:
        try:
            record = runtime.history.get_task(token, task_id)
        except AccessDenied:
            st.warning("会话已失效，请重新登录；任务仍在后台执行，结果已存入历史。")
            return
        if record is None:
            changed = True
            continue
        if record.status == "running":
            with st.container(border=True):
                st.caption(f"📄 {record.original_name}")
                _render_running_progress(runtime, token, record)
            continue
        # 终态：记录结果，稍后整页渲染
        changed = True
        if record.status == "success":
            result = {}
            if record.result_stats:
                try:
                    result = json.loads(record.result_stats)
                except (ValueError, TypeError):
                    result = {}
            completed[task_id] = {
                "status": "success", "result": result, "task_id": record.task_id,
                "size": record.result_size_bytes, "name": record.original_name,
            }
        elif record.error_code == "cancelled":
            completed[task_id] = {
                "status": "cancelled",
                "message": record.error_summary or "已终止翻译。",
                "name": record.original_name,
            }
        else:
            completed[task_id] = {
                "status": "failed", "error": _format_failure(record),
                "name": record.original_name,
            }
        st.session_state.get("_cancel_requested_ids", set()).discard(task_id)
    if changed:
        st.rerun()
```

- [ ] **Step 5: `_render_running_progress` 的取消按钮改为按 task_id（原 L949-976）**

将该函数内两处 session_state 键从全局 `_cancel_requested` 改为按任务 id 的集合 `_cancel_requested_ids`。替换函数尾部取消按钮部分：

```python
    cancel_ids = st.session_state.setdefault("_cancel_requested_ids", set())
    if record.task_id in cancel_ids:
        st.button("⏹️ 正在终止…", disabled=True, key=f"cancel_{record.task_id}")
        st.caption("已请求终止，将在当前批次结束后停止（通常几秒到约 1 分钟）。")
    elif st.button("⏹️ 终止翻译", key=f"term_{record.task_id}"):
        try:
            runtime.history.request_cancel(token, record.task_id)
            cancel_ids.add(record.task_id)
        except AccessDenied:
            st.warning("会话已失效，无法终止任务；请重新登录。")
        st.rerun()
    st.info("翻译正在后台进行，可安全刷新或离开页面，稍后回来查看进度与结果。")
```

> **ETA 处理（修正：规格 §4.5 要求每卡独立 ETA，不得删除）**：原函数用 session 单值 `_active_task_started` 计算 ETA，多任务下会失真。改为用 **`record.created_at`**（`TaskRecord.created_at: float`，源自 `time.time()`，per-task 且刷新不丢）计算 elapsed。把原 ETA 那几行（依赖 `started = st.session_state.get("_active_task_started")`）替换为：
>
> ```python
>     if current > 0 and total > 0 and record.created_at:
>         elapsed = _time.time() - record.created_at
>         eta = elapsed / current * (total - current)
>         st.caption(f"已耗时 {int(elapsed)}s　·　预计剩余 {int(eta // 60)}m{int(eta % 60)}s")
> ```
>
> 大文件等待槽位阶段 `current==0`，ETA 自然不显示（受 `current > 0` 门控），无除零。相应地 Step 7 提交后不再需要写 `_active_task_started`。

- [ ] **Step 6: 重写 main() 的任务展示控制流（原 L1098-1121）**

替换为（上传区按上限禁用；多任务进度卡；已完成结果逐个渲染；不再因有活动任务而 return）：

```python
    from backend import concurrency

    # 进行中任务（以 DB 为真相源；None 表示会话失效）
    active_tasks = _resolve_active_tasks(runtime, token)
    if active_tasks is None:
        st.warning("会话已失效，请重新登录。")
        return
    limit = concurrency.max_concurrent_tasks()
    at_limit = len(active_tasks) >= limit

    # 文件上传（达运行上限时禁用）
    uploaded_file = render_upload_area(disabled=at_limit)
    if at_limit:
        st.caption(f"已达同时翻译上限（{limit} 个），请等待现有任务完成后再提交。")

    # 进行中任务：渲染多张进度卡（每秒轮询）
    if active_tasks:
        st.divider()
        st.subheader("🌍 翻译进行中")
        render_progress_fragment(runtime, token, [t.task_id for t in active_tasks])

    # 已完成任务结果（逐个渲染并清除）
    completed = st.session_state.pop("_completed_tasks", None)
    if completed:
        st.divider()
        for task_id, item in completed.items():
            if item.get("status") == "success":
                render_results(item["result"], runtime.config, item["task_id"], item["size"])
            elif item.get("status") == "cancelled":
                st.info(item.get("message") or "已终止翻译。")
            else:
                st.error(item.get("error") or "翻译失败")

    # 达上限：不再渲染提交表单（保留上传内容，等现有任务完成）。未达上限时，
    # 即使有任务在跑也继续向下渲染表单，使用户能累积提交至 3 个（规格 §5 数据流）。
    if at_limit:
        return

    if uploaded_file is None:
        # 仅在无进行中任务时展示介绍三栏（有进度卡时不重复噪音）。
        if not active_tasks:
            st.divider()
            col1, col2, col3 = st.columns(3)
            with col1:
                st.markdown("""
                ### 📄 格式保留
                上传 Word/PPT/Excel/PDF 文档，翻译后保持原有排版、字体、图片、表格不变。
                """)
            with col2:
                st.markdown("""
                ### 📖 行业词汇库
                内置本公司翻译词汇库（中英日德多语），确保车灯专业术语翻译准确一致。
                """)
            with col3:
                st.markdown("""
                ### 🔒 本地翻译
                全程使用本地 120B 大模型，数据不出内网，安全可靠。
                """)
        return
```

> 说明：上方替换覆盖原 L1098-1141（含旧的单任务 `return`、旧 `_completed_task` 单数块、旧三栏介绍块）。其后的语言选择/输出模式/开始按钮/`start_translation_task`（原 L1143-1205）保持不变，仅需按 Step 7 调整提交后的 session_state 与异常处理。

- [ ] **Step 7: 调整提交后的异常处理与 session_state（原 L1192-1205）**

将：

```python
    try:
        task_id = access_ui.start_translation_task(
            runtime.history, token, save_upload, params, pipeline)
    except AccessDenied:
        st.error("会话已失效，请重新登录。")
        return
    except Exception:
        st.error("任务启动失败，请重试。")
        return

    st.session_state["_active_task_id"] = task_id
    st.session_state["_active_task_started"] = _time.time()
    st.session_state.pop("_cancel_requested", None)
    st.rerun()
```

替换为：

```python
    try:
        access_ui.start_translation_task(
            runtime.history, token, save_upload, params, pipeline)
    except access_ui.ConcurrencyLimitReached:
        st.warning("已达同时翻译上限（3 个），请等待现有任务完成后再提交。")
        return
    except AccessDenied:
        st.error("会话已失效，请重新登录。")
        return
    except Exception:
        st.error("任务启动失败，请重试。")
        return

    # 清空上传控件，刷新后由 list_running 接回全部进行中任务
    st.session_state.pop("_uploader_file", None)
    st.rerun()
```

- [ ] **Step 8: 编译校验**

Run: `& .\.venv\Scripts\python.exe -m py_compile frontend/app.py; echo "compile=$?"`
Expected: `compile=True`

- [ ] **Step 9: 本地启动人工验证（可选，需飞书登录环境）**

Run: `& .\.venv\Scripts\python.exe -m streamlit run frontend/app.py --server.port 8599 --server.headless true`（后台运行）
验证点：①连续提交 3 个任务，第 4 次上传区禁用并提示上限；②3 张进度卡并存、各自进度/终止独立；③某任务完成后其结果单独渲染、其余卡不受影响；④刷新页面后 3 个进行中任务全部接回。验证后停止该进程。

---

## Task 6: 全量回归与生产部署

**Files:** 无新增；运行回归 + 部署改动文件

- [ ] **Step 1: 后端回归全绿**

Run（逐个，判成败看输出 OK/FAILED）:
```
& .\.venv\Scripts\python.exe _test_concurrency.py
& .\.venv\Scripts\python.exe _test_llm_concurrency.py
& .\.venv\Scripts\python.exe _test_bigfile_gate.py
& .\.venv\Scripts\python.exe _test_history_integration.py
& .\.venv\Scripts\python.exe _test_history_store.py
& .\.venv\Scripts\python.exe _test_access_control.py
& .\.venv\Scripts\python.exe _test_task_cancel.py
& .\.venv\Scripts\python.exe _test_cancel_batches.py
& .\.venv\Scripts\python.exe _test_glossary_match_perf.py
& .\.venv\Scripts\python.exe _test_glossary_cache.py
& .\.venv\Scripts\python.exe _test_glossary_user_merge.py
```
Expected: 每个末尾 `OK`。

- [ ] **Step 2: py_compile 全部改动文件**

Run: `& .\.venv\Scripts\python.exe -m py_compile backend/concurrency.py backend/config.py backend/history.py backend/translator/base.py frontend/access_ui.py frontend/app.py; echo "compile=$?"`
Expected: `compile=True`

- [ ] **Step 3: 部署（上传改动文件 → build → up -d → 健康检查 → smoke）**

改动文件：`backend/concurrency.py`(新)、`backend/config.py`、`backend/history.py`、`backend/translator/base.py`、`frontend/access_ui.py`、`frontend/app.py`、`config.yaml`。

编写一次性部署脚本（paramiko + SFTP，参照既有部署模式；**含密码，用后即删**）：备份远端对应文件 → 上传 → `docker compose build doc-translator` → `docker compose up -d` → `curl 8502/8503 /healthz` 应 200 → 容器内 smoke：
```python
from backend.config import load_config
from backend import concurrency
cfg = load_config()
concurrency.init_from_config(cfg)
print("max_tasks=", concurrency.max_concurrent_tasks())
print("llm_cap=", cfg.concurrency.llm_max_concurrency)
print("threshold_mb=", cfg.concurrency.big_file_threshold_mb)
print("HAS_BEGIN_GUARD=", "ConcurrencyLimitReached" in open("backend/history.py",encoding="utf-8").read())
```
Expected: `max_tasks= 3`、`llm_cap= 12`、`threshold_mb= 50`、`HAS_BEGIN_GUARD= True`、健康检查 200/200。

- [ ] **Step 4: 清理含密码临时脚本**

删除部署脚本，Run: `Get-ChildItem -Recurse -File | Where-Object { $_.FullName -notmatch '\\.venv\\|__pycache__' } | Select-String -Pattern '<生产 root 密码：执行时经环境变量传入，禁止写入任何文件>' -List`
Expected: 无输出（0 命中）。

- [ ] **Step 5: 更新 memory**

记录多文件并发翻译交付（task_summary_experience）：运行上限 3 的 begin 原子计数、LLM 全局信号量、大文件可取消闸门、前端 DB 真相源多卡渲染；关键文件与默认参数。

---

## Notes（实施者必读）

- **既有本地环境失败（非本次引入）**：`_test_batch_completeness.py::BilingualLongParagraphTest` 与 `_test_bilingual_gap_fallback.py` 在本地 Windows + pymupdf 1.28.2 下因 PDF 写入层渲染问题失败（中文读回为空），与本计划无关；生产 Docker 固定依赖下正常。判回归时以其后端 `CompletenessGuardTest` 部分为准。
- **`_test_pipeline_pdf_strategy.py::test_non_pdf_ignores_strategy`** 为既有环境性失败（伪造极简 docx 触发 lxml/WinError 32），非本次引入。
- **信号量初始化仅在 `_get_runtime()` 单例调用一次**：切勿在每次 rerun 的路径调用 `init_from_config`（会重建信号量、丢失在途槽位状态）。
- **`transaction()` 语义**：Step（Task 2）依赖 `self._store.transaction()` 在异常时回滚、正常退出时提交；实施前阅读 `backend/state_store.py` 的 `transaction` 确认（`ConcurrencyLimitReached` 在 INSERT 前抛出，无副作用需回滚）。
- **前端无自动化测试**：Task 5 以 py_compile + 浏览器人工验证为准；后端行为（上限、限流、闸门）已由 Task 2-4 单测覆盖。
- **无 Git**：不执行任何 `git` 命令；改动前对将被大改的文件（尤其 `frontend/app.py`）做 `.bak_mfc` 备份。

---

## Self-Review

**1. Spec coverage：**
- 运行上限 3 不排队 → Task 2（begin 原子计数）+ Task 5（上传禁用/提示）✓
- LLM 全局信号量 → Task 1（模块）+ Task 3（base 包裹）✓
- 大文件闸门 + 执行层串行 + 可取消 → Task 1（gate API）+ Task 4（后台线程）✓
- "等待翻译槽位"复用 progress_step、无 schema 迁移 → Task 4（update_progress）✓
- config 段 + dataclass → Task 1 ✓
- 前端多卡渲染 + DB 真相源 + 刷新恢复 → Task 5 ✓
- 达上限中性提示、保留上传 → Task 5 Step 7 ✓
- 部署 → Task 6 ✓

**2. Placeholder scan：** 无 TBD/TODO；每个改代码步骤均给出完整代码块。前端 Step 5 的 ETA 处理给了明确"移除 4 行"的指令而非含糊描述。

**3. Type consistency：** `ConcurrencyLimitReached`（Task 2 定义 → access_ui 重导出 → app.py `access_ui.ConcurrencyLimitReached` 使用）一致；`concurrency.max_concurrent_tasks()`/`bigfile_threshold_bytes()`/`llm_slot()`/`try_acquire_bigfile()`/`release_bigfile()`/`init_from_config()`/`_reset_for_test()` 在 Task 1 定义，Task 2-5 引用名称一致；`_resolve_active_tasks`（复数）在 Task 5 Step 3 定义、Step 6 调用一致；`_completed_tasks`（dict）Step 4 写、Step 6 读一致；`_cancel_requested_ids`（set）Step 4/5 一致。
