"""基准运行与生产库的隔离回归：跑完一轮，生产库的逐表内容摘要必须完全不变。

为什么不用文件 SHA256：库是 WAL 模式，父进程持连接时对生产库的误写会停在 -wal
文件里，主库文件哈希不变、断言漏报；而最危险的泄漏恰恰是「DELETE FROM categories
后重建」这类**不改 items 行数**的写。这里的摘要经连接读取（WAL 中已提交的数据照样
可见），逐表逐行取内容，因此「行数不变但内容被改写」也能抓到。

为什么必须真 spawn：直接在当前测试进程内调用 runner 会共享该进程的配置和数据库
单例，无法验证真实子进程启动后生产库是否保持不变。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiosqlite

from briefdesk.db import init_schema

ROOT = Path(__file__).resolve().parent.parent

_OFFLINE_DATASET = {
    "feature": "dedup",
    "description": "隔离测试夹具（虚构数据）",
    "cases": [
        {
            "id": "iso-1",
            "items": [
                {
                    "msg_id": "i1",
                    "content": "出二手自行车，八成新，150元",
                    "sender_name": "虚构甲",
                    "sender_id": "u1",
                    "session_id": "s1",
                    "group_name": "虚构群",
                    "timestamp": "2026-04-01 10:00",
                    "source": "bench",
                    "title": "出二手自行车",
                }
            ],
            "query": {
                "msg_id": "q1",
                "content": "求购考研数学复习全书，价格可议",
                "sender_name": "虚构乙",
                "sender_id": "u2",
                "session_id": "s1",
                "group_name": "虚构群",
                "timestamp": "2026-04-02 09:30",
                "source": "bench",
                "title": "求购考研数学复习全书",
            },
            "expected": {"same": False},
        }
    ],
}


async def _build_production_db(path: Path) -> None:
    """造一个「像生产库」的夹具：建全表 + 一条类别 + 一张卡片。

    类别与卡片是**故意放的**：把它们换成摘要无关的空库，断言就检测不到
    「类目被重建」「合成卡片被插进生产库」这两类最危险的泄漏。
    """
    conn = await aiosqlite.connect(str(path))
    conn.row_factory = aiosqlite.Row  # init_schema 的查询按列名取值，同 _init_connection
    try:
        await init_schema(conn)
        await conn.execute(
            "INSERT INTO categories (name, prompt, color, enabled, created_at) "
            "VALUES (?, ?, ?, 1, datetime('now'))",
            ("生产类别", "生产提示词（虚构）", "#2563EB"),
        )
        await conn.execute(
            "INSERT INTO items (id, category, title, source_quote, source_group, "
            "source, source_msg_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, "
            "datetime('now'))",
            ("prod-1", "生产类别", "生产库卡片", "原文（虚构）", "虚构群", "weflow", "m-1"),
        )
        await conn.commit()
    finally:
        await conn.close()


def _digest(path: Path) -> str:
    """生产库全量逻辑摘要：逐表列名 + 全行内容 + user_version。

    经连接读取，天然绕开 WAL 的落盘时机问题。
    """
    h = hashlib.sha256()
    # 必须显式 close：sqlite3 的上下文管理器只提交事务、不关闭连接，
    # 连接开着会让 Windows 上临时目录清理报 WinError 32（文件被占用）。
    conn = sqlite3.connect(str(path))
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
            h.update(f"{table}{cols}".encode())
            rows = sorted(
                repr(tuple(r)) for r in conn.execute(f'SELECT * FROM "{table}"')
            )
            for row in rows:
                h.update(row.encode())
        version = conn.execute("PRAGMA user_version").fetchone()
        h.update(f"user_version={version[0]}".encode())
    finally:
        conn.close()
    return h.hexdigest()


class BenchmarkIsolationTest(unittest.TestCase):
    def test_rag_journal_sidecar_uses_injected_data_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "isolated-data"
            platform_root = Path(temporary) / "platform-default"
            env = dict(os.environ)
            env["WIN_PD_OVERRIDE_LOCAL_APPDATA" if os.name == "nt" else "XDG_DATA_HOME"] = str(platform_root)
            env.update(BRIEFDESK_DATA_DIR=str(data_root), BRIEFDESK_KEYRING="0", PYTHONIOENCODING="utf-8")
            code = (
                "from pathlib import Path\n"
                "from platformdirs import user_data_dir\n"
                "default_root = Path(user_data_dir('briefdesk', appauthor=False))\n"
                "print(default_root, flush=True)\n"
                f"assert default_root.resolve().is_relative_to(Path({str(platform_root)!r}).resolve()), str(default_root)\n"
                "from briefdesk import paths\n"
                "from briefdesk.plugins.rag.journal import RagJournal\n"
                "journal = RagJournal(paths.user_data_dir() / 'scratch.sqlite')\n"
                "journal.record([('bench', 'fictional-message')])\n"
                "assert journal.read() == [('bench', 'fictional-message', 1)]\n"
                "print(journal.path)\n"
            )
            try:
                result = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
                assert result.returncode == 0, result.stderr
                default_output, journal_output = result.stdout.strip().splitlines()
                default_root = Path(default_output)
                assert default_root.resolve().is_relative_to(platform_root.resolve())
                actual = Path(journal_output)
                identity = os.path.normcase(os.path.realpath(data_root / "scratch.sqlite"))
                expected = data_root / "rag" / hashlib.sha256(identity.encode()).hexdigest()[:16] / "pending.json"
                assert actual == expected
                assert actual.is_file()
                assert json.loads(actual.read_text(encoding="utf-8"))["keys"] == [["bench", "fictional-message", 1]]
            finally:
                assert not any(
                    path.is_file() and "rag" in path.relative_to(platform_root).parts
                    for path in platform_root.rglob("*")
                )

    def test_production_db_unchanged_and_scratch_gets_the_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            production = base / "production.sqlite"
            asyncio.run(_build_production_db(production))
            before = _digest(production)

            cases_dir = base / "cases"
            cases_dir.mkdir()
            (cases_dir / "dedup.json").write_text(
                json.dumps(_OFFLINE_DATASET, ensure_ascii=False), encoding="utf-8"
            )
            run_dir = base / "run"
            scratch = base / "scratch.sqlite"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "briefdesk.plugins.benchmark.runner",
                    "--run-dir",
                    str(run_dir),
                    "--db",
                    str(scratch),
                    "--features",
                    "dedup",
                    "--source",
                    "file",
                    "--cases-dir",
                    str(cases_dir),
                ],
                check=False,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                # 子进程的「生产库」由 DB_PATH 指定为夹具，这样断言检查的是它
                # 而不是本机真实库；runner 应在任何取连接之前就把路径改到 scratch。
                env={
                    **os.environ,
                    "DB_PATH": str(production),
                    "PYTHONIOENCODING": "utf-8",
                    # 嵌入关掉：否则判重缓存会按开发机配置去建向量，测试不再离线
                    "EMBED_API_BASE": "",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertEqual(
                _digest(production), before, "基准运行改动了生产库（隔离失效）"
            )

            # 反向确认这次运行真的做了事，否则「生产库没变」可能只是因为整个
            # 运行什么都没做。证据取两条留下的痕迹：
            #   ① scratch 库被本进程建表并播种（items 表若存在说明走完了建库路径）；
            #   ② 报告里确有该功能的用例评估记录（说明用例真被执行过）。
            # 不能用 items 行数当证据：判重用例跑完会回收自己插入的卡片——缓存
            # 作用域按 id 收窄后，留着残行只会让后续用例的向量加载越库越大。
            self.assertTrue(scratch.exists())
            conn = sqlite3.connect(str(scratch))
            try:
                cats = [
                    r[0] for r in conn.execute("SELECT name FROM categories ORDER BY id")
                ]
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
            finally:
                conn.close()
            self.assertIn("items", tables, "scratch 库没建表，运行未生效")
            report_path = run_dir / "report.json"
            self.assertTrue(report_path.exists(), "运行没产出报告")
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            dedup_summary = payload.get("features", {}).get("dedup", {}).get("summary", {})
            self.assertGreaterEqual(
                dedup_summary.get("cases", 0), 1, "报告里没有判重用例，运行未生效"
            )
            # 反向的隔离证据：scratch 库拿的是 init_schema 播种的默认类别，
            # **不含**生产库那条自建类别——它若出现就说明生产库被读了。
            self.assertNotIn("生产类别", cats, "scratch 库读到了生产库的类别（隔离失效）")
            self.assertIn("活动通知", cats, "scratch 库没有播种默认类别")


class _FakeProc:
    """假子进程句柄：只提供监控与取消会用到的那几个成员。

    用它把运行「按住」在 running 状态——真跑一轮离线夹具几秒就结束了，
    断言窗口太窄，而在运行态上做断言才是这两条保证的意义所在。
    """

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        # Windows 上 terminate 就是硬杀，退出码同样是 1（语义不承诺）
        self.returncode = 1

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int | None:
        return self.returncode


def _subprocess_settings() -> SimpleNamespace:
    return SimpleNamespace(
        pause_pipeline=False,
        keep_runs=5,
        run_timeout_seconds=0,
        run_stall_seconds=600,
    )


class RunAvailabilityTest(unittest.TestCase):
    """运行期间界面照常可用——子进程模式的**机制保证**。

    两条用户可见收益都系在同一个不变量上：父进程**从不重定向**自己的连接，
    界面侧的请求处理不因 benchmark 运行而改变。这里断言的就是这个不变量，
    以及它带来的可观测后果（写请求会走到处理器而不是被 409 拦下）。

    为什么不在这一层断言「GET /api/items 返回真实卡片」：那条路径会经
    `get_db()` 打开 `config.db_path` 指向的真实生产库，测试进程里留下一条
    aiosqlite 连接（非 daemon 线程）会把 pytest 卡在退出阶段。渲染层面的验收
    留给人工完整验证；这里断言的是让渲染成立的那个机制。
    """

    def test_run_does_not_block_writes_or_reads(self) -> None:
        from starlette.testclient import TestClient

        import briefdesk.server as srv
        from briefdesk.plugins.benchmark import router as bench_router
        from briefdesk.plugins.benchmark import supervisor

        srv.include_plugin_router(bench_router.router)
        with tempfile.TemporaryDirectory() as tmp:
            run_root = Path(tmp) / "runs"
            run_root.mkdir()
            supervisor._current = None
            supervisor._last = None
            try:
                with patch.object(supervisor, "_runs_root", return_value=run_root), patch.object(
                    supervisor, "_settings", _subprocess_settings
                ), patch.object(supervisor, "_spawn", new=_fake_spawn):
                    client = TestClient(
                        srv.app,
                        base_url="http://localhost",
                        headers={"Origin": "http://localhost"},
                    )
                    with client:
                        resp = client.post(
                            "/api/benchmark/run", json={"features": ["dedup"]}
                        )
                        self.assertEqual(resp.status_code, 200, resp.text)
                        self.assertTrue(resp.json()["started"])

                        # 写请求走到处理器（400 = body 非法），不是被任何闸门拦下
                        blocked = client.post(
                            "/api/items/batch", json={"ids": [], "action": "ignore"}
                        )
                        self.assertNotEqual(blocked.status_code, 409, blocked.text)
                        self.assertEqual(blocked.status_code, 400, blocked.text)
                        state = client.get("/api/benchmark/run").json()
                        self.assertTrue(state["running"])

                        # 取消 → 状态回落，且 meta 补记 aborted（这次运行没有终态行）
                        cancelled = client.delete("/api/benchmark/run")
                        self.assertEqual(cancelled.status_code, 200)
                        self.assertTrue(cancelled.json()["cancelled"])
                        for _ in range(100):
                            if not client.get("/api/benchmark/run").json()["running"]:
                                break
                            time.sleep(0.05)
                        self.assertFalse(
                            client.get("/api/benchmark/run").json()["running"],
                            "取消后状态必须回落",
                        )
                    run_dir = next(run_root.iterdir())
                    meta = json.loads(
                        (run_dir / "meta.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(meta["terminal"]["state"], "aborted")
                    self.assertIn("取消", str(meta["terminal"]["reason"]))
                    # 被取消的运行目录保留（供排查），不被当成残目录清掉
                    self.assertTrue(run_dir.exists())
            finally:
                supervisor._current = None
                supervisor._last = None


async def _fake_spawn(run) -> None:
    run.proc = _FakeProc()


if __name__ == "__main__":
    unittest.main()
