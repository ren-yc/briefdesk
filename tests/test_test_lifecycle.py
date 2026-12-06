"""测试生命周期看门狗与受控时钟的真实期限守卫。"""

import asyncio
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests import conftest as test_config


@pytest.mark.parametrize("phase", ["setup", "call", "finalizer"])
def test_watchdog_covers_entire_test_protocol(tmp_path, phase):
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
    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        import pytest
        from tests import conftest
        raise SystemExit(pytest.main([
            sys.argv[1], "-q", "-s", "--confcutdir=" + str(Path(sys.argv[1]).parent),
        ], plugins=[conftest]))
    """)
    completed = subprocess.run(
        [sys.executable, "-c", script, str(test_path)],
        cwd=Path(__file__).resolve().parents[1], check=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        env={**os.environ, "BRIEFDESK_TEST_TIMEOUT_SECONDS": "0.3", "PYTHONIOENCODING": "utf-8"},
    )
    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert "Timeout" in completed.stderr
    assert "test_watchdog_target.py" in completed.stderr


@pytest.mark.parametrize("outcome", ["normal", "exception", "external-cancel", "disabled"])
def test_watchdog_always_disarms_without_rearming(monkeypatch, outcome):
    monkeypatch.setattr(test_config, "_TEST_TIMEOUT_SECONDS", 0 if outcome == "disabled" else 90)
    arm = Mock()
    cancel = Mock()
    monkeypatch.setattr(test_config.faulthandler, "dump_traceback_later", arm)
    monkeypatch.setattr(test_config.faulthandler, "cancel_dump_traceback_later", cancel)
    protocol = test_config.pytest_runtest_protocol(None, None)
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
    else:
        arm.assert_called_once_with(90, exit=True)
        assert cancel.call_count == (2 if outcome == "external-cancel" else 1)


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
