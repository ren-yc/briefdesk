"""真实 pytest 进程的连接与线程回收守卫，不依赖解释器强制退出。"""

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


@pytest.mark.parametrize("fail_test_body", [False, True], ids=["success", "failure"])
def test_core_connection_fixture_reaps_workers(fail_test_body):
    script = textwrap.dedent("""
        import asyncio
        import sys
        import threading
        import aiosqlite
        import pytest

        connections = []
        original_init = aiosqlite.core.Connection.__init__

        def tracked_init(connection, *args, **kwargs):
            original_init(connection, *args, **kwargs)
            connections.append(connection)

        aiosqlite.core.Connection.__init__ = tracked_init

        class Failure:
            calls = 0

            @pytest.hookimpl(wrapper=True)
            def pytest_runtest_call(self, item):
                self.calls += 1
                result = yield
                if sys.argv[1] == "True":
                    raise AssertionError("虚构用例失败，仍须回收两个核心连接")
                return result

        plugin = Failure()
        result = pytest.main([
            "tests/test_db.py::TestCloseDbLatch", "-q", "--tb=short",
        ], plugins=[plugin])
        workers = [thread for thread in threading.enumerate()
                   if thread is not threading.main_thread() and not thread.daemon]
        for worker in workers:
            worker.join(timeout=5)
        leaked = [worker.name for worker in workers if worker.is_alive()]
        if leaked:
            async def rescue_connections():
                for connection in connections:
                    await connection.close()
            asyncio.run(rescue_connections())
        assert not leaked, f"pytest 汇总后仍有 worker：{leaked}"
        assert plugin.calls == 3
        assert result == (1 if sys.argv[1] == "True" else 0)
        print("核心连接守卫：无 kill 退出")
    """)
    completed = subprocess.run(
        [sys.executable, "-c", script, str(fail_test_body)],
        cwd=Path(__file__).resolve().parents[1],
        check=False,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "无 kill 退出" in completed.stdout
