"""测试生命周期看门狗与受控时钟的真实期限守卫。"""

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests import conftest as test_config


def _run_pytest_probe(test_path, env, setup=""):
    script = textwrap.dedent("""
        import sys
        import time
        from pathlib import Path
        import pytest
        from tests import conftest
    """) + setup + textwrap.dedent("""
        result = pytest.main([
            sys.argv[1], "-q", "-s", "--tb=short",
            "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function",
            "--confcutdir=" + str(Path(sys.argv[1]).parent),
        ], plugins=[conftest])
        print("自然退出", flush=True)
        raise SystemExit(result)
    """)
    return subprocess.run(
        [sys.executable, "-c", script, str(test_path)],
        cwd=Path(__file__).resolve().parents[1], check=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        env={**env, "PYTHONIOENCODING": "utf-8"},
    )


@pytest.mark.parametrize("phase", ["setup", "call", "finalizer"])
def test_watchdog_covers_entire_test_protocol(tmp_path, phase):
    dump_path = tmp_path / "hang-dump.txt"
    test_path = tmp_path / "test_watchdog_target.py"
    test_path.write_text(textwrap.dedent(f"""
        import time
        import pytest

        @pytest.fixture
        def resource():
            if {phase!r} == "setup":
                time.sleep(2)
            yield
            if {phase!r} == "finalizer":
                time.sleep(2)

        def test_blocked_lifecycle(resource):
            if {phase!r} == "call":
                time.sleep(2)
    """), encoding="utf-8")
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "0.3",
                    "BRIEFDESK_HANG_DUMP": str(dump_path)},
    )
    assert completed.returncode != 0, completed.stdout + completed.stderr
    diagnostic = dump_path.read_text(encoding="utf-8")
    assert "Timeout" in diagnostic
    assert "test_watchdog_target.py" in diagnostic


def test_watchdog_without_dump_path_falls_back_to_stderr(tmp_path):
    test_path = tmp_path / "test_stderr_watchdog.py"
    test_path.write_text("import time\ndef test_blocked():\n    time.sleep(2)\n", encoding="utf-8")
    env = {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "0.3"}
    env.pop("BRIEFDESK_HANG_DUMP", None)
    completed = _run_pytest_probe(test_path, env)
    assert completed.returncode != 0
    assert "Timeout" in completed.stderr
    assert "test_stderr_watchdog.py" in completed.stderr


def _failed_teardown_probe(tmp_path, *, remove_rearm=False):
    dump_path = tmp_path / "failed-teardown-hang.txt"
    started_path = tmp_path / "call-started.txt"
    test_path = tmp_path / "test_failed_teardown.py"
    test_path.write_text(textwrap.dedent(f"""
        import time
        from pathlib import Path
        import pytest

        @pytest.fixture
        def resource():
            yield
            print("虚构失败后 teardown 已进入", flush=True)
            time.sleep(2)

        def test_failure_before_teardown(resource):
            Path({str(started_path)!r}).write_text(str(time.monotonic()), encoding="utf-8")
            time.sleep(0.2)
            assert False, "虚构用例失败"
    """), encoding="utf-8")
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "0.6",
                    "BRIEFDESK_HANG_DUMP": str(dump_path)},
        "conftest.pytest_exception_interact = lambda: None\n" if remove_rearm else "",
    )
    elapsed = time.monotonic() - float(started_path.read_text(encoding="utf-8"))
    diagnostic = dump_path.read_text(encoding="utf-8") if dump_path.exists() else ""
    return completed, diagnostic, elapsed


def _assert_failed_teardown_watchdog(completed, diagnostic, elapsed):
    output = completed.stdout + completed.stderr
    assert "虚构失败后 teardown 已进入" in output, output
    assert "Timeout" in diagnostic, "失败后的 teardown 未受到看门狗保护"
    assert "test_failed_teardown.py" in diagnostic and "in resource" in diagnostic
    assert "自然退出" not in output
    assert completed.returncode != 0
    assert elapsed < 1.5, f"用例预算为 0.6 秒，含退出余量实际耗时 {elapsed:.3f} 秒"


def test_watchdog_survives_failure_before_hanging_teardown(tmp_path):
    _assert_failed_teardown_watchdog(*_failed_teardown_probe(tmp_path))


def test_watchdog_without_exception_rearm_mutation_is_rejected(tmp_path):
    with pytest.raises(AssertionError, match="teardown 未受到看门狗保护"):
        _assert_failed_teardown_watchdog(*_failed_teardown_probe(tmp_path, remove_rearm=True))


def _normal_protocols_probe(tmp_path, *, remove_disarm=False):
    dump_path = tmp_path / "normal-protocols-hang.txt"
    test_path = tmp_path / "test_normal_protocols.py"
    test_path.write_text(textwrap.dedent("""
        import time
        import pytest

        @pytest.mark.parametrize("iteration", range(4))
        def test_normal_protocol(iteration):
            time.sleep(0.2)
    """), encoding="utf-8")
    setup = textwrap.dedent("""
        import threading
        original_main = pytest.main

        def guarded_main(*args, **kwargs):
            result = original_main(*args, **kwargs)
            time.sleep(0.8)
            assert not any(isinstance(worker, threading.Timer) for worker in threading.enumerate())
            return result

        pytest.main = guarded_main
    """)
    if remove_disarm:
        setup += "conftest.faulthandler.cancel_dump_traceback_later = lambda: None\n"
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "0.6",
                    "BRIEFDESK_HANG_DUMP": str(dump_path)}, setup,
    )
    diagnostic = dump_path.read_text(encoding="utf-8") if dump_path.exists() else ""
    return completed, diagnostic


def _assert_normal_protocols_exit(completed, diagnostic):
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, "正常用例后残留看门狗导致误退出：" + output
    assert "4 passed" in output and "自然退出" in output
    assert "Timeout" not in diagnostic


def test_watchdog_normal_protocols_do_not_accumulate_or_leak(tmp_path):
    _assert_normal_protocols_exit(*_normal_protocols_probe(tmp_path))


def test_watchdog_without_disarm_mutation_is_rejected(tmp_path):
    with pytest.raises(AssertionError, match="残留看门狗导致误退出"):
        _assert_normal_protocols_exit(*_normal_protocols_probe(tmp_path, remove_disarm=True))


def test_dump_path_change_preserves_armed_stream(tmp_path, monkeypatch):
    first_path = tmp_path / "first-hang.txt"
    second_path = tmp_path / "second-hang.txt"
    monkeypatch.setenv("BRIEFDESK_HANG_DUMP", str(first_path))
    first = test_config._hang_dump_stream()
    try:
        monkeypatch.setenv("BRIEFDESK_HANG_DUMP", str(second_path))
        second = test_config._hang_dump_stream()
        try:
            assert not first.closed
            assert second is not first
            first.write("线程栈句柄保持有效\n")
            assert first_path.read_text(encoding="utf-8") == "线程栈句柄保持有效\n"
        finally:
            second.close()
    finally:
        first.close()


def _event_fixture_probe(tmp_path, *, remove_limit=False, fixture_kind="function", startup_delay=0):
    dump_path = tmp_path / "event-hang-dump.txt"
    test_path = tmp_path / "test_event_cleanup.py"
    source = textwrap.dedent("""
        import asyncio
        import pytest

        async def fictional_event_waiter(event):
            await event.wait()

        @pytest.fixture
        async def forgotten_event():
            event = asyncio.Event()
            task = asyncio.create_task(fictional_event_waiter(event), name="fictional-event-waiter")
            await asyncio.sleep(0)
            yield task
            await asyncio.gather(task)

        async def test_event_is_never_released(forgotten_event):
            assert not forgotten_event.done()
    """)
    if fixture_kind == "method":
        source = source[:source.index("@pytest.fixture")] + "class TestEventCleanup:\n" + textwrap.indent(
            source[source.index("@pytest.fixture"):].replace(
                "forgotten_event():", "forgotten_event(self):"
            ).replace("test_event_is_never_released(forgotten_event)",
                      "test_event_is_never_released(self, forgotten_event)"), "    "
        )
    test_path.write_text(source, encoding="utf-8")
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "2",
                    "BRIEFDESK_HANG_DUMP": str(dump_path)},
        # 延迟必须发生在 pytest 启动之后：放在 pytest.main 之前只能测到「调用前先睡了
        # 一觉」，测不到「pytest 自身启动或收集变慢会不会被误判成清理超时」。
        setup=(
            f"conftest._CLEANUP_TIMEOUT_SECONDS = {None if remove_limit else 0.15!r}\n"
            "conftest._CANCEL_TIMEOUT_SECONDS = 0.1\n"
        ) + ((
            "class _StartupDelay:\n"
            "    def pytest_sessionstart(self, session):\n"
            f"        time.sleep({startup_delay!r})\n"
            "_original_main = pytest.main\n"
            "def _main_with_delay(*args, **kwargs):\n"
            "    kwargs['plugins'] = [*(kwargs.get('plugins') or []), _StartupDelay()]\n"
            "    return _original_main(*args, **kwargs)\n"
            "pytest.main = _main_with_delay\n"
        ) if startup_delay else ""),
    )
    return completed, dump_path.read_text(encoding="utf-8")


def _assert_event_fixture_cleanup(completed, diagnostic):
    output = completed.stdout + completed.stderr
    assert "自然退出" in output, "未在清理期限内自然退出"
    assert completed.returncode == 1, output
    assert "1 passed" in output and "1 error" in output
    assert "清理超时" in output and "fictional-event-waiter" in output
    assert "fictional-event-waiter" in diagnostic
    assert "in fictional_event_waiter" in diagnostic
    assert "await event.wait()" in diagnostic


@pytest.mark.parametrize("fixture_kind", ["function", "method"])
def test_fixture_cleanup_bounds_unreleased_event_and_dumps_coroutine(tmp_path, fixture_kind):
    _assert_event_fixture_cleanup(*_event_fixture_probe(tmp_path, fixture_kind=fixture_kind))


def test_fixture_cleanup_does_not_count_pytest_startup(tmp_path):
    _assert_event_fixture_cleanup(*_event_fixture_probe(tmp_path, startup_delay=2.2))


def test_fixture_cleanup_without_limit_mutation_is_rejected(tmp_path):
    completed, diagnostic = _event_fixture_probe(tmp_path, remove_limit=True)
    with pytest.raises(AssertionError, match="未在清理期限内自然退出"):
        _assert_event_fixture_cleanup(completed, diagnostic)
    assert completed.returncode != 0
    assert "Timeout" in diagnostic
    assert "fictional-event-waiter" in diagnostic
    assert "in fictional_event_waiter" in diagnostic
    assert "await event.wait()" in diagnostic


async def test_cleanup_cancel_confirmation_is_also_bounded(tmp_path, monkeypatch):
    dump_path = tmp_path / "cancel-hang-dump.txt"
    monkeypatch.setenv("BRIEFDESK_HANG_DUMP", str(dump_path))
    monkeypatch.setattr(test_config, "_CLEANUP_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(test_config, "_CANCEL_TIMEOUT_SECONDS", 0.05)
    release = asyncio.Event()
    entered = asyncio.Event()

    async def fictional_slow_cancellation():
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(fictional_slow_cancellation(), name="fictional-slow-cancellation")
    try:
        await asyncio.wait_for(entered.wait(), 1)
        started = asyncio.get_running_loop().time()
        with pytest.raises(RuntimeError, match="fictional-slow-cancellation"):
            await test_config._bounded_cleanup(task, label="取消确认守卫")
        assert asyncio.get_running_loop().time() - started < 1
        assert not task.done()
        assert "取消确认超时" in dump_path.read_text(encoding="utf-8")
    finally:
        release.set()
        await asyncio.wait_for(task, 1)


def test_rag_gate_handshake_failure_releases_waiter_and_closes_workers(tmp_path):
    test_path = tmp_path / "test_rag_gate_failure.py"
    test_path.write_text(textwrap.dedent("""
        import pytest
        from tests.test_rag_plugin import TestRagIdentityCacheInvalidation, _GateLock

        original_init = _GateLock.__init__
        gates = []

        def failed_handshake_init(gate):
            original_init(gate)
            gates.append(gate)
            original_wait = gate.entered.wait

            async def failed_wait():
                await original_wait()
                raise RuntimeError("虚构门闩握手失败")

            gate.entered.wait = failed_wait

        _GateLock.__init__ = failed_handshake_init

        class TestRagGateFailure(TestRagIdentityCacheInvalidation):
            @pytest.fixture(autouse=True)
            def verify_release(self):
                yield
                assert gates and all(gate.release.is_set() for gate in gates)
    """), encoding="utf-8")
    setup = textwrap.dedent("""
        import aiosqlite
        import threading
        connections = []
        original_init = aiosqlite.core.Connection.__init__

        def tracked_init(connection, *args, **kwargs):
            original_init(connection, *args, **kwargs)
            connections.append(connection)

        aiosqlite.core.Connection.__init__ = tracked_init
        original_main = pytest.main

        def guarded_main(arguments, **kwargs):
            arguments[0] += "::TestRagGateFailure::test_maintenance_gc_refuses_retirement_while_waiting_for_lock"
            result = original_main(arguments, **kwargs)
            workers = [getattr(connection, "_thread", connection) for connection in connections]
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=1)
            assert not any(worker.is_alive() for worker in workers)
            assert not [worker for worker in threading.enumerate()
                        if worker is not threading.main_thread() and not worker.daemon]
            return result

        pytest.main = guarded_main
    """)
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "5",
                    "BRIEFDESK_HANG_DUMP": str(tmp_path / "rag-gate-hang.txt")}, setup,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "1 failed" in output and "ERROR at" not in completed.stdout
    assert "虚构门闩握手失败" in output
    assert "自然退出" in output


def test_rag_unreleased_gate_dumps_actual_teardown_and_waiter_stack(tmp_path):
    test_path = tmp_path / "test_rag_unreleased_gate.py"
    dump_path = tmp_path / "rag-unreleased-hang.txt"
    test_path.write_text(textwrap.dedent("""
        import asyncio
        from tests.test_rag_plugin import _MemoryEngineBase, _GateLock

        class TestRagUnreleasedGate(_MemoryEngineBase):
            async def test_leaves_gate_unreleased(self, monkeypatch):
                gate = _GateLock()
                monkeypatch.setattr(self.engine.storage, "lock", gate)
                asyncio.create_task(self.engine.maintenance_gc(), name="fictional-rag-gc-waiter")
                await asyncio.wait_for(gate.entered.wait(), 1)
    """), encoding="utf-8")
    completed = _run_pytest_probe(
        test_path, {**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "5",
                    "BRIEFDESK_HANG_DUMP": str(dump_path)},
        "conftest._CLEANUP_TIMEOUT_SECONDS = 0.15\nconftest._CANCEL_TIMEOUT_SECONDS = 1\n",
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "自然退出" in output
    assert "_MemoryEngineBase._autouse_setup finalizer 清理超时" in output
    diagnostic = dump_path.read_text(encoding="utf-8")
    assert "fictional-rag-gc-waiter" in diagnostic
    assert "rag-index-close" in diagnostic
    assert "in _autouse_setup" in diagnostic and "await self.engine.teardown()" in diagnostic
    assert "in teardown" in diagnostic and "await self.storage.close()" in diagnostic
    assert "in __aenter__" in diagnostic and "await self.release.wait()" in diagnostic


@pytest.mark.parametrize("outcome", ["normal", "exception", "external-cancel", "disabled"])
def test_watchdog_always_disarms_and_clears_deadline(monkeypatch, outcome):
    monkeypatch.setattr(test_config, "_TEST_TIMEOUT_SECONDS", 0 if outcome == "disabled" else 90)
    arm = Mock()
    cancel = Mock()
    monkeypatch.setattr(test_config.faulthandler, "dump_traceback_later", arm)
    monkeypatch.setattr(test_config.faulthandler, "cancel_dump_traceback_later", cancel)
    monkeypatch.setattr(test_config, "_hang_dump_stream", lambda: None)
    timer = Mock()
    monkeypatch.setattr(test_config, "Timer", Mock(return_value=timer))
    monkeypatch.setattr(test_config.time, "monotonic", lambda: 100)
    item = SimpleNamespace(stash=pytest.Stash())
    protocol = test_config.pytest_runtest_protocol(item, None)
    next(protocol)
    if outcome == "exception":
        with pytest.raises(RuntimeError, match="模拟协议异常"):
            protocol.throw(RuntimeError("模拟协议异常"))
    else:
        if outcome == "external-cancel":
            test_config.faulthandler.cancel_dump_traceback_later()
        with pytest.raises(StopIteration):
            protocol.send(True)
    if outcome == "disabled":
        arm.assert_not_called()
        cancel.assert_not_called()
        timer.start.assert_not_called()
    else:
        arm.assert_called_once_with(90, exit=True, file=None)
        assert cancel.call_count == (2 if outcome == "external-cancel" else 1)
        timer.cancel.assert_called_once()
        timer.join.assert_called_once_with(timeout=test_config._CANCEL_TIMEOUT_SECONDS)
    assert test_config._WATCHDOG_DEADLINE_KEY not in item.stash


@pytest.mark.parametrize("remaining", [20, -1])
def test_watchdog_rearms_after_exception_interaction_with_remaining_budget(monkeypatch, remaining):
    item = SimpleNamespace(stash=pytest.Stash())
    item.stash[test_config._WATCHDOG_DEADLINE_KEY] = 90
    monkeypatch.setattr(test_config.time, "monotonic", lambda: 90 - remaining)
    arm = Mock()
    monkeypatch.setattr(test_config.faulthandler, "dump_traceback_later", arm)
    monkeypatch.setattr(test_config, "_hang_dump_stream", lambda: None)
    interaction = test_config.pytest_exception_interact(item, None, None)
    next(interaction)
    arm.assert_not_called()
    with pytest.raises(StopIteration):
        interaction.send(None)
    arm.assert_called_once_with(max(0.001, remaining), exit=True, file=None)


def test_watchdog_does_not_arm_outside_active_protocol(monkeypatch):
    arm = Mock()
    monkeypatch.setattr(test_config.faulthandler, "dump_traceback_later", arm)
    interaction = test_config.pytest_exception_interact(
        SimpleNamespace(stash=pytest.Stash()), None, None,
    )
    next(interaction)
    with pytest.raises(StopIteration):
        interaction.send(None)
    arm.assert_not_called()


@pytest.mark.parametrize("operation", ["wait", "timeout"])
async def test_clock_without_advance_fails_on_real_fallback(rag_storage_clock, monkeypatch, operation):
    clock = rag_storage_clock
    monkeypatch.setattr(clock, "REAL_TIMEOUT_SECONDS", 0.2)
    pending = asyncio.get_running_loop().create_future()

    async def blocked():
        if operation == "wait":
            await clock.wait({pending}, timeout=0.05)
        else:
            async with clock.timeout(0.05):
                await asyncio.shield(pending)

    task = asyncio.create_task(blocked())
    try:
        registered = clock.wait_started if operation == "wait" else clock.close_started
        assert await asyncio.wait_for(registered.get(), 1) == 0.05
        with pytest.raises(RuntimeError, match="虚拟时钟未推进，真实兜底超时"):
            await asyncio.wait_for(task, 1)
        assert clock.now == 0
        assert not clock._wait_timers and not clock._close_timers
    finally:
        task.cancel()
        pending.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("operation", ["wait", "timeout"])
async def test_clock_virtual_deadline_keeps_original_timeout_semantics(rag_storage_clock, operation):
    clock = rag_storage_clock
    pending = asyncio.get_running_loop().create_future()

    async def blocked():
        if operation == "wait":
            return await clock.wait({pending}, timeout=0.05)
        async with clock.timeout(0.05):
            await asyncio.shield(pending)

    task = asyncio.create_task(blocked())
    try:
        registered = clock.wait_started if operation == "wait" else clock.close_started
        deadline = await asyncio.wait_for(registered.get(), 1)
        clock.advance_to(deadline - 0.001)
        await asyncio.sleep(0)
        assert not task.done()
        clock.advance_to(deadline)
        if operation == "wait":
            assert await asyncio.wait_for(task, 1) == (set(), {pending})
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 1)
    finally:
        task.cancel()
        pending.cancel()
        await asyncio.gather(task, return_exceptions=True)
