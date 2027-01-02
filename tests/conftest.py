"""briefdesk 测试套件共享配置。

路径隔离（为什么在 import 期做，而不是 autouse 夹具）：`briefdesk/config.py` 在
import 时构造全局 `config` 单例，其 `db_path` 默认值经 `paths.database_path()`
求值——只有**在 import 之前**把三个 `BRIEFDESK_*` 覆盖变量指向临时目录，才能保证
任何用例都不触碰真实用户数据目录。夹具跑得太晚：收集期已完成 import，那时
config 早已冻结成真实路径。会话级临时目录在解释器退出时清理。

存在性守卫：pytest-asyncio 是本套件的硬依赖（asyncio_mode = "auto"，
见 pyproject [tool.pytest.ini_options]）。required_plugins 已能在插件
未加载时报 "Missing required plugins"；本 import 提供第二道保险——
包未安装时收集阶段即 ImportError，不依赖 ini 解析顺序。
"""

import asyncio
import atexit
import faulthandler
import inspect
import os
import shutil
import sys
import tempfile
import time
import traceback
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path
from threading import Timer
from types import SimpleNamespace
from typing import TextIO
from unittest.mock import Mock
from weakref import WeakSet

_SESSION_TMP = Path(tempfile.mkdtemp(prefix="briefdesk-tests-"))
atexit.register(shutil.rmtree, _SESSION_TMP, True)

# 必须先于 briefdesk.* 的 import：config 单例与 settings_base 的 env_file 列表
# 都在 import 期求值，之后再设环境变量不会改变它们。
os.environ["BRIEFDESK_DATA_DIR"] = str(_SESSION_TMP / "data")
os.environ["BRIEFDESK_CACHE_DIR"] = str(_SESSION_TMP / "cache")
os.environ["BRIEFDESK_SETTINGS_FILE"] = str(_SESSION_TMP / "settings.env")

import aiosqlite
import pytest
import pytest_asyncio  # noqa: F401

from briefdesk import announcements, paths, settings_env
from briefdesk.config import Settings
from briefdesk.db import init_schema


@pytest.fixture(autouse=True)
async def _context_runtime_lifecycle(monkeypatch):
    from briefdesk import db

    async def reset_loaded_runtime():
        # 只清已加载的旁路；无关联工作的子进程探针不应为重置导入整条管道，
        # 否则模块解析会挤占测试协议自己的短超时预算。
        runtime = sys.modules.get("briefdesk.context.runtime")
        if runtime is not None:
            await runtime.reset_context_runtime_state(all_databases=True)

    previous_connection = db._db
    lock = asyncio.Lock()
    # 同步已导入的锁别名；只换 db/pipeline 会让 RAG 等插件保留上一把锁，
    # 测试中的核心事务与索引事务因而失去共同边界。也覆盖上例晚导入的模块。
    for name, module in tuple(sys.modules.items()):
        if name.startswith("briefdesk.") and module is not None:
            for attr in ("storage_lock", "_storage_lock"):
                if isinstance(getattr(module, attr, None), asyncio.Lock):
                    monkeypatch.setattr(module, attr, lock)
    await reset_loaded_runtime()
    announcements.reset_announcements()
    yield
    await reset_loaded_runtime()
    announcements.reset_announcements()
    # 只替换 pipeline SQL 助手的旧用例可能首次打开关联资格查询连接；
    # 回收本例新建的单例，避免 SQLite 非 daemon worker 阻止测试进程退出。
    if previous_connection is None and db._db is not None:
        await db._db.close()
        db._db = None


@pytest.fixture
async def context_db(memory_db, monkeypatch):
    from briefdesk import ai_ports, db
    from briefdesk.config import config

    async def get_connection():
        return memory_db

    monkeypatch.setattr(db, "get_db", get_connection)
    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: False)
    monkeypatch.setattr(config, "context_shadow_enabled", False)
    await memory_db.execute(
        "INSERT INTO sessions(source,session_id,name,is_group,enabled) VALUES ('fiction','room','群',1,1)")
    await memory_db.commit()
    return memory_db


class _RagStorageClock:
    """只推进索引截止时间；真实事件循环与 SQLite worker 仍正常运行。

    正常收尾不因机器负载耗尽预算；超时用例先确认等待已注册，再推进到截止时间。
    外层 wait_for 仅防止握手协议失效，不作为被测超时的触发器。
    """

    REAL_TIMEOUT_SECONDS = 30.0

    def __init__(self):
        self.now = 0.0
        self.wait_started = asyncio.Queue()
        self.close_started = asyncio.Queue()
        self._wait_timers = {}
        self._close_timers = {}
        self._wait = asyncio.wait
        self._timeout = asyncio.timeout
        self._loop = asyncio.get_running_loop()

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def get_running_loop(self):
        return SimpleNamespace(time=lambda: self.now)

    def advance_to(self, deadline):
        assert deadline >= self.now
        self.now = deadline
        for timer, expires_at in tuple(self._wait_timers.items()):
            if expires_at <= self.now and not timer.done():
                timer.set_result(None)
        for timer, expires_at in tuple(self._close_timers.items()):
            if expires_at <= self.now and not timer.expired():
                timer.reschedule(self._loop.time())

    async def wait(self, tasks, *, timeout):
        tasks = set(tasks)
        remaining = set(tasks)
        expiration = self._loop.create_future()
        deadline = self.now + timeout
        self._wait_timers[expiration] = deadline
        self.wait_started.put_nowait(deadline)
        if timeout <= 0:
            expiration.set_result(None)
        real_deadline = self._loop.time() + self.REAL_TIMEOUT_SECONDS
        try:
            while remaining and not expiration.done():
                finished, _ = await self._wait(
                    remaining | {expiration}, return_when=asyncio.FIRST_COMPLETED,
                    timeout=max(0.0, real_deadline - self._loop.time()),
                )
                if not finished:
                    raise RuntimeError("虚拟时钟未推进，真实兜底超时：asyncio.wait")
                remaining.difference_update(finished)
            finished = {task for task in tasks if task.done()}
            return finished, tasks - finished
        finally:
            self._wait_timers.pop(expiration)
            expiration.cancel()

    @asynccontextmanager
    async def timeout(self, seconds):
        deadline = self.now + seconds
        try:
            async with self._timeout(self.REAL_TIMEOUT_SECONDS) as timer:
                self._close_timers[timer] = deadline
                self.close_started.put_nowait(deadline)
                try:
                    yield timer
                finally:
                    self._close_timers.pop(timer)
        except TimeoutError as failure:
            if timer.expired() and self.now < deadline:
                raise RuntimeError("虚拟时钟未推进，真实兜底超时：asyncio.timeout") from failure
            raise


@pytest.fixture
async def rag_storage_clock(monkeypatch):
    from briefdesk.plugins.rag import storage

    clock = _RagStorageClock()
    monkeypatch.setattr(storage, "asyncio", clock)
    yield clock
    assert not clock._wait_timers
    assert not clock._close_timers


@pytest.fixture
def fast_pseudonymizer(tmp_path, monkeypatch):
    """非窗口语义用例使用独立注册表，避免每个新身份等待默认合并窗口。"""
    from briefdesk import pseudonym

    instance = pseudonym.Pseudonymizer(tmp_path / "pseudonym", flush_window=0.0)
    monkeypatch.setattr(pseudonym, "get_pseudonymizer", lambda: instance)
    return instance


@pytest.fixture(autouse=True)
def _without_project_dotenv(monkeypatch):
    """项目根 .env 不是测试输入：默认按 wheel 模式（不读隐式 .env）。

    为什么必须全局：`.env` 只在开发机存在（CI 没有），一旦它参与解析，用例就会
    随开发机内容变红或变绿——典型的「只在开发机失败」。需要验证源码模式行为的
    用例自行 patch `paths.project_dotenv_path()` 到临时文件即可覆盖本夹具。
    """
    monkeypatch.setattr(paths, "project_dotenv_path", lambda: None)
    # 宿主环境的第二个通道：shell 里可能预置 LOG_LEVEL / PLUGINS 这类同名变量，
    # 不清掉时用例结论随宿主变化（典型「只在某台机器失败」）。需要它们的用例用
    # monkeypatch.setenv / patch.dict 显式设置即可。
    for field_name in Settings.model_fields:
        key = settings_env.field_env_key(Settings, field_name)
        monkeypatch.delenv(key, raising=False)
        for existing in [k for k in os.environ if k.upper() == key.upper()]:
            monkeypatch.delenv(existing, raising=False)
    # 核心启动快照在 import config 时就捕获了（早于任何夹具），这里按「无项目 .env、
    # 无宿主变量」重算一次——否则用例会读到开发机真实来源，CI 上又变成另一套结论。
    settings_env.capture_startup_sources(Settings)


@pytest.fixture
async def memory_db():
    """内存库：:memory: aiosqlite + Row 工厂 + 全量 schema；用例结束关闭。

    供 db/管道相关用例注入 get_db/get_embed_db 打桩（参考
    tests/test_db.py 的 _InMemoryDbTest 基座）。
    """
    db = await aiosqlite.connect(":memory:")
    db.row_factory = aiosqlite.Row
    await init_schema(db)
    yield db
    await db.close()


@pytest.fixture
def temp_db(tmp_path):
    """临时**库路径**（真实文件场景：走 get_db/get_embed_db 或备份/恢复）。

    返回路径而非连接——需要真实文件库的用例（关闭门闩、备份/恢复、WAL）
    都要求自己按各自口径建连接（部分还需同一文件的两条连接）；生命周期
    路径由 pytest 的 tmp_path 托管；实际连接与 worker 必须由使用方关闭。
    """
    return str(tmp_path / "briefdesk-test.sqlite")


@pytest.fixture
def fake_embed_provider():
    """可配 enabled 的嵌入 Provider Mock **工厂**（对应 test_rag_plugin 的
    _embed_provider 样板）：调用 fake_embed_provider(True/False) 取实例。"""

    def _make(enabled: bool = False):
        provider = Mock()
        provider.is_embedding_enabled = Mock(return_value=enabled)
        return provider

    return _make


_HANG_DUMP_HANDLES: dict[str, TextIO] = {}
_CLEANUP_TIMEOUT_SECONDS = 10.0
_CANCEL_TIMEOUT_SECONDS = 1.0
_REAL_ASYNCIO_WAIT = asyncio.wait
_TEST_LOOPS: WeakSet[asyncio.AbstractEventLoop] = WeakSet()


_TEST_TIMEOUT_SECONDS = float(os.environ.get("BRIEFDESK_TEST_TIMEOUT_SECONDS", "0") or "0")
_WATCHDOG_DEADLINE_KEY = pytest.StashKey[float]()


def _hang_dump_stream():
    """栈写到独立文件：pytest 的 fd 级捕获会吞掉 stderr 里的 dump。

    CI 用 BRIEFDESK_HANG_DUMP 指定路径，并由一个 always() 步骤回显；未指定时
    退回默认 stderr，本地行为不变。
    """
    path = os.environ.get("BRIEFDESK_HANG_DUMP", "")
    if not path:
        return None
    stream = _HANG_DUMP_HANDLES.get(path)
    if stream is None or stream.closed:
        # 句柄必须活到 faulthandler 真正写栈那一刻，不能用 with 关掉。
        stream = open(  # noqa: SIM115
            path, "a", encoding="utf-8", buffering=1
        )
        _HANG_DUMP_HANDLES[path] = stream
    return stream


def pytest_sessionfinish():
    for stream in _HANG_DUMP_HANDLES.values():
        stream.close()
    _HANG_DUMP_HANDLES.clear()


def _dump_pending_tasks(reason):
    stream = _hang_dump_stream() or sys.stderr
    print(f"\nasyncio 未完成任务：{reason}", file=stream)
    tasks = {task for loop in tuple(_TEST_LOOPS) if not loop.is_closed()
             for task in asyncio.all_tasks(loop) if not task.done()}
    for task in sorted(tasks, key=lambda pending: pending.get_name()):
        print(repr(task), file=stream)
        frames = task.get_stack()
        coroutines = [task.get_coro()]
        seen = set()
        while coroutines:
            coroutine = coroutines.pop()
            if coroutine is None or id(coroutine) in seen:
                continue
            seen.add(id(coroutine))
            frame = getattr(coroutine, "cr_frame", None) or getattr(coroutine, "ag_frame", None)
            if frame is not None:
                if frame not in frames:
                    frames.append(frame)
                generator = frame.f_locals.get("generator")
                if inspect.isasyncgen(generator):
                    coroutines.append(generator)
            coroutines.append(
                getattr(coroutine, "cr_await", None)
                or getattr(coroutine, "ag_await", None)
                or getattr(coroutine, "gi_yieldfrom", None)
            )
        for frame in frames:
            traceback.print_stack(frame, limit=1, file=stream)
    stream.flush()
    return tasks


async def _bounded_cleanup(awaitable, *, label, baseline=None, timeout=None):
    task = asyncio.ensure_future(awaitable)
    loop = task.get_loop()
    _TEST_LOOPS.add(loop)
    if isinstance(task, asyncio.Task) and task is not awaitable:
        task.set_name(label)
    limit = _CLEANUP_TIMEOUT_SECONDS if timeout is None else timeout
    _, pending = await _REAL_ASYNCIO_WAIT({task}, timeout=limit)
    if not pending:
        return task.result()
    unfinished = _dump_pending_tasks(f"{label} 清理超时（{limit} 秒）")
    owned = pending | (
        {unfinished_task for unfinished_task in unfinished
         if unfinished_task.get_loop() is loop and unfinished_task not in baseline}
        if baseline is not None else set()
    )
    owned.discard(asyncio.current_task())
    names = ", ".join(repr(unfinished_task) for unfinished_task in unfinished)
    for unfinished_task in owned:
        unfinished_task.cancel(f"{label} 清理超时")
    _, stubborn = await _REAL_ASYNCIO_WAIT(owned, timeout=_CANCEL_TIMEOUT_SECONDS)
    if stubborn:
        _dump_pending_tasks(f"{label} 取消确认超时")
    for finished_task in owned - stubborn:
        if not finished_task.cancelled():
            finished_task.exception()
    raise RuntimeError(f"{label} 清理超时；未完成任务：{names}")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_fixture_setup(fixturedef, request):
    original = fixturedef.func
    if not inspect.isasyncgenfunction(original):
        result = yield
        if isinstance(result, asyncio.Runner):
            _TEST_LOOPS.add(result.get_loop())
        return result
    fixture_function = original.__func__ if inspect.ismethod(original) else original

    @wraps(original)
    async def bounded_fixture(*args, **kwargs):
        generator = fixture_function(*args, **kwargs)
        _TEST_LOOPS.add(asyncio.get_running_loop())
        baseline = set(asyncio.all_tasks())
        yield await anext(generator)

        async def finish():
            try:
                await anext(generator)
            except StopAsyncIteration:
                return
            raise RuntimeError("异步夹具只能 yield 一次")

        await _bounded_cleanup(
            finish(), label=f"夹具 {original.__qualname__} finalizer", baseline=baseline,
        )

    fixturedef.func = (
        bounded_fixture.__get__(original.__self__) if inspect.ismethod(original) else bounded_fixture
    )
    try:
        return (yield)
    finally:
        fixturedef.func = original


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """按用例武装看门狗：超时就打印全线程栈并退出。

    为什么用环境变量控制而不默认开启：本地偶发长用例不必被打断，而 CI 上
    停滞会吃掉整个 job 的预算、只留下「被取消」这一条信息。看门狗把那种
    结局换成「指名到用例 + 全线程栈」的失败，才有东西可查。
    """
    timer = None
    if _TEST_TIMEOUT_SECONDS > 0:
        item.stash[_WATCHDOG_DEADLINE_KEY] = time.monotonic() + _TEST_TIMEOUT_SECONDS
        timer = Timer(
            max(0, _TEST_TIMEOUT_SECONDS - 0.05), _dump_pending_tasks,
            args=(f"看门狗：{getattr(item, 'nodeid', '<unknown>')}",),
        )
        timer.daemon = True
        timer.start()
        faulthandler.dump_traceback_later(
            _TEST_TIMEOUT_SECONDS, exit=True, file=_hang_dump_stream()
        )
    try:
        return (yield)
    finally:
        if _TEST_TIMEOUT_SECONDS > 0:
            faulthandler.cancel_dump_traceback_later()
            del item.stash[_WATCHDOG_DEADLINE_KEY]
        if timer is not None:
            timer.cancel()
            timer.join(timeout=_CANCEL_TIMEOUT_SECONDS)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_exception_interact(node, call, report):
    try:
        return (yield)
    finally:
        deadline = node.stash.get(_WATCHDOG_DEADLINE_KEY, None)
        if deadline is not None:
            faulthandler.dump_traceback_later(
                max(0.001, deadline - time.monotonic()), exit=True, file=_hang_dump_stream(),
            )
