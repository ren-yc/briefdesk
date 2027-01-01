"""基准子进程入口的对外契约：参数 / 产物 / 终态语义。

契约先于实现冻结在这里：参数集合、run-dir 产物清单、progress.jsonl 的行 schema、
终态行的 kind、退出码粒度。**结果分类一律看终态行**，退出码只断言粒度（0 成功 /
2 用法错误 / 其余非 0）——1 被逃逸异常、Windows 上父进程的 terminate 与 db.py 的
SchemaMismatch 共用，用它分类必然误判。

夹具分两种：零重叠的 dedup 用例（预筛直接跳过 chat）与有重叠、必然触发判定的
用例（走 --ai-provider stub）。两种都显式把 EMBED_API_BASE 置空——只跳过 chat
并不等于离线，判重缓存加载还会按开发机 .env 去建向量。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import SecretStr

from briefdesk import ai_ports
from briefdesk.config import config
from briefdesk.plugins.benchmark import runner as bench_runner

ROOT = Path(__file__).resolve().parent.parent

# 零重叠的两条用例：预筛判无候选 → 不触发 AI，判定恒为 False
_OFFLINE_DATASET = {
    "feature": "dedup",
    "description": "契约测试夹具（虚构数据）",
    "cases": [
        {
            "id": "c1",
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
        },
        {
            "id": "c2",
            "items": [
                {
                    "msg_id": "i2",
                    "content": "食堂三楼新增窗口，本周试营业",
                    "sender_name": "虚构丙",
                    "sender_id": "u3",
                    "session_id": "s2",
                    "group_name": "虚构群",
                    "timestamp": "2026-04-03 11:00",
                    "source": "bench",
                    "title": "食堂三楼新增窗口",
                }
            ],
            "query": {
                "msg_id": "q2",
                "content": "图书馆闭馆时间调整为二十二点",
                "sender_name": "虚构丁",
                "sender_id": "u4",
                "session_id": "s2",
                "group_name": "虚构群",
                "timestamp": "2026-04-04 08:00",
                "source": "bench",
                "title": "图书馆闭馆时间调整",
            },
            "expected": {"same": False},
        },
    ],
}


async def _release_db_singletons() -> None:
    """关掉并复位 runner 在进程内留下的数据库单例。

    这里**不能**用 close_db()：它置位的 _db_closed 没有复位通道，会让同进程里之后
    所有用真实 get_db() 的用例抛「数据库已关闭」；但只把 close_db patch 掉又会让
    aiosqlite 的非 daemon worker 线程活着，pytest 退出时 join 它会挂住——所以直接
    关闭连接并清空模块级引用，两个问题一起避开。
    """
    import briefdesk.db as db_mod

    for name in ("_db", "_embed_db"):
        conn = getattr(db_mod, name, None)
        if conn is not None:
            await conn.close()
            setattr(db_mod, name, None)


# 标题有明显重叠 → 预筛给候选，必然触发 AI 判定（走 --ai-provider stub）。
# 标题对须在字符 bigram Jaccard 口径下仍 ≥ DEDUP_SIMILARITY_THRESHOLD（0.07）：
# 度量换轨后共同词稀疏的长标题会跌破门禁、AI 替身不被触发（skipped=1）。
_AI_DATASET = {
    "feature": "dedup",
    "description": "契约测试夹具（虚构数据，触发 AI 判定）",
    "cases": [
        {
            "id": "ai-1",
            "items": [
                {
                    "msg_id": "i1",
                    "content": "摄影社招新面试，周三下午三点，体育馆",
                    "sender_name": "虚构甲",
                    "sender_id": "u1",
                    "session_id": "s1",
                    "group_name": "虚构群",
                    "timestamp": "2026-04-01 10:00",
                    "source": "bench",
                    "title": "摄影社招新面试",
                }
            ],
            "query": {
                "msg_id": "q1",
                "content": "摄影社招新面试安排在体育馆",
                "sender_name": "虚构乙",
                "sender_id": "u2",
                "session_id": "s1",
                "group_name": "虚构群",
                "timestamp": "2026-04-02 09:30",
                "source": "bench",
                "title": "摄影社招新面试安排",
            },
            "expected": {"same": True},
        }
    ],
}


def _read_lines(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class RunnerContractTest(unittest.TestCase):
    """进程内直调 runner.main：覆盖参数、产物与终态行。

    close_db 会被替换掉——它置位的 _db_closed 没有复位通道，真跑一次就会毒化
    整个 pytest 进程；「完整运行含关闭」由下面的真实 spawn 用例承担。
    """

    def setUp(self) -> None:
        self._old_db_path = config.db_path
        self._old_ai = ai_ports.get_ai()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cases_dir = self.tmp / "cases"
        self.cases_dir.mkdir()
        (self.cases_dir / "dedup.json").write_text(
            json.dumps(_OFFLINE_DATASET, ensure_ascii=False), encoding="utf-8"
        )
        self.run_dir = self.tmp / "run"
        self.scratch = self.tmp / "scratch.sqlite"

    def tearDown(self) -> None:
        config.db_path = self._old_db_path
        ai_ports.set_ai(self._old_ai)
        asyncio.run(_release_db_singletons())
        self._tmp.cleanup()

    def _argv(self, *extra: str) -> list[str]:
        return [
            "--run-dir",
            str(self.run_dir),
            "--db",
            str(self.scratch),
            "--features",
            "dedup",
            "--source",
            "file",
            "--cases-dir",
            str(self.cases_dir),
            "--run-id",
            "test-run-1",
            *extra,
        ]

    def test_offline_run_writes_contract_artifacts(self) -> None:
        with patch.object(bench_runner, "close_db", new=AsyncMock()):
            rc = bench_runner.main(self._argv())
        self.assertEqual(rc, 0)

        for name in ("meta.json", "progress.jsonl", "report.json", "report.html"):
            self.assertTrue((self.run_dir / name).exists(), f"缺少产物 {name}")

        meta = json.loads((self.run_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["run_id"], "test-run-1")
        self.assertEqual(meta["db_path"], str(self.scratch))
        self.assertEqual(meta["terminal"]["kind"], "done")
        self.assertEqual(meta["terminal"]["exit_code"], 0)

        lines = _read_lines(self.run_dir / "progress.jsonl")
        self.assertEqual(lines[0]["type"], "start")
        self.assertEqual(lines[-1]["type"], "done")
        self.assertEqual(lines[-1]["kind"], "done")
        progress = [ln for ln in lines if ln["type"] == "progress"]
        self.assertTrue(progress, "至少要有一条进度行")
        for line in progress:
            self.assertEqual(
                set(line) >= {"feature", "done", "total", "failed"}, True, line
            )
            self.assertEqual(line["total"], 2)

        payload = json.loads((self.run_dir / "report.json").read_text(encoding="utf-8"))
        self.assertEqual(payload["run_id"], "test-run-1")
        self.assertIn("dedup", payload["features"])
        self.assertIn("summary", payload["features"]["dedup"])

        # 隔离是真的：scratch 库确实被创建并建好了表，而不是「哪儿都没写」
        self.assertTrue(self.scratch.exists())
        import sqlite3

        # 显式 close：sqlite3 上下文管理器不关连接，留着会让 Windows 上
        # 临时目录清理报 WinError 32。
        conn = sqlite3.connect(self.scratch)
        try:
            names = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()
        self.assertIn("items", names)
        self.assertIn("categories", names)

    def test_error_count_matches_progress_report_and_terminal_metadata(self) -> None:
        payload = {
            "run_id": "test-run-1",
            "elapsed_sec": 0.01,
            "features": {
                "dedup": {
                    "summary": {"cases": 2, "error_cases": 1},
                    "cases": [],
                }
            },
        }

        async def fake_run(
            _cases_by_feature: Any,
            _categories: Any,
            *,
            progress: Any,
            **_kwargs: Any,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            progress(SimpleNamespace(feature="dedup", done=2, total=2, failed=1, case_id="failed"))
            return payload, {}

        with (
            patch.object(bench_runner.bench_engine, "run_benchmark_cases", new=fake_run),
            patch.object(bench_runner, "close_db", new=AsyncMock()),
        ):
            rc = bench_runner.main(self._argv())
        self.assertEqual(rc, 0)

        lines = _read_lines(self.run_dir / "progress.jsonl")
        progress = [line for line in lines if line["type"] == "progress"]
        self.assertEqual(len(progress), 1)
        self.assertEqual(progress[0]["failed"], 1)
        self.assertEqual(lines[-1]["type"], "done")
        self.assertEqual(lines[-1]["failed"], 1)

        report = json.loads((self.run_dir / "report.json").read_text(encoding="utf-8"))
        report_errors = report["features"]["dedup"]["summary"]["error_cases"]
        self.assertEqual(report_errors, 1)
        meta = json.loads((self.run_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["terminal"]["failed"], report_errors)
        self.assertEqual(lines[-1]["failed"], report_errors)

    def test_usage_exit_when_db_is_production(self) -> None:
        rc = bench_runner.main(
            [
                "--run-dir",
                str(self.run_dir),
                "--db",
                str(config.db_path),
                "--features",
                "dedup",
            ]
        )
        self.assertEqual(rc, 2)
        self.assertFalse((self.run_dir / "meta.json").exists())

    def test_usage_exit_for_unknown_feature(self) -> None:
        rc = bench_runner.main(self._argv("--features", "nope"))
        self.assertEqual(rc, 2)

    def test_dataset_error_records_terminal_kind(self) -> None:
        empty = self.tmp / "empty"
        empty.mkdir()
        with patch.object(bench_runner, "close_db", new=AsyncMock()):
            rc = bench_runner.main(
                [
                    "--run-dir",
                    str(self.run_dir),
                    "--db",
                    str(self.scratch),
                    "--features",
                    "dedup",
                    "--source",
                    "file",
                    "--cases-dir",
                    str(empty),
                ]
            )
        self.assertNotIn(rc, (0, 2))
        lines = _read_lines(self.run_dir / "progress.jsonl")
        self.assertEqual(lines[-1]["type"], "error")
        self.assertEqual(lines[-1]["kind"], "dataset")
        meta = json.loads((self.run_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["terminal"]["kind"], "dataset")


class RunnerSpawnTest(unittest.TestCase):
    """真实 spawn：既验证产物，也验证「退出前关库」这条义务（进程必须自己退出）。"""

    def test_spawned_run_exits_and_writes_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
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
                    "--run-id",
                    "spawn-1",
                ],
                check=False,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                # EMBED_API_BASE 置空：嵌入去重关掉，判重缓存才不会去建向量——
                # 只跳过 chat 并不等于离线，开发机的 .env 往往配了嵌入端点。
                env={
                    **os.environ,
                    "PYTHONIOENCODING": "utf-8",
                    "EMBED_API_BASE": "",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            lines = _read_lines(run_dir / "progress.jsonl")
            self.assertEqual(lines[-1]["type"], "done")
            self.assertTrue((run_dir / "report.html").exists())
            self.assertTrue(scratch.exists())


@pytest.mark.parametrize(
    "sender_name", ["虚构社团", "虚构社团: 值班员"], ids=["plain-name", "separator-name"],
)
@pytest.mark.parametrize(
    "timestamps",
    [(1770000000,) * 3, (0, 0, 0), (0, 1770000000, 1770000060)],
    ids=["timed", "untimed", "mixed"],
)
def test_stub_parses_production_classify_rows(
    timestamps: tuple[int, int, int], sender_name: str
) -> None:
    from briefdesk.plugins.benchmark.schema import MessageIn
    from briefdesk.plugins.classify.engine import (
        _build_user_message_ex,
        _group_messages,
    )

    bodies = (
        "校园摄影社招新报名通知",
        "[公告]: 图书馆开放时间调整为上午九点至下午五点，请提前预约",
        "迎新晚会安排: 报名后请到礼堂签到",
    )
    rows = zip(bodies, ("甲", "乙", "甲"), timestamps, strict=True)
    messages = [
        MessageIn(
            msg_id=str(i), content=body, session_id=session, timestamp=ts,
            sender_name=sender_name,
        ).to_internal()
        for i, (body, session, ts) in enumerate(rows)
    ]
    prompt, dropped = _build_user_message_ex(_group_messages(messages))
    assert not dropped
    # 按会话分组会改变行序，不能用行的位置重编号。
    # 正文中的分隔符也可能来自昵称，日期样式不能消除这种歧义。
    assert bench_runner._parse_classify_items(prompt) == [
        (0, bodies[0] if sender_name == "虚构社团" else ""),
        (2, ""),
        (1, ""),
    ]


@pytest.mark.parametrize(
    "sender_name",
    ["值班: " + "Z" * 30, "值班 [2026-04-01 09:00]: " + "Z" * 30],
    ids=["separator-name", "date-name"],
)
@pytest.mark.parametrize(
    "body",
    [
        "校园摄影社招新报名通知",
        "迎新晚会安排: 报名后请到礼堂签到",
        "[公告]: 图书馆开放时间调整为上午九点至下午五点，请提前预约",
    ],
    ids=["plain", "body-separator", "bracketed-body-separator"],
)
async def test_stub_omits_ambiguous_untimed_quote_and_key(
    body: str, sender_name: str
) -> None:
    from briefdesk.plugins.benchmark.schema import MessageIn
    from briefdesk.plugins.classify.engine import (
        _build_user_message_ex,
        _group_messages,
    )

    messages = [
        MessageIn(msg_id="first", session_id="甲", content="校园活动报名通知").to_internal(),
        MessageIn(
            msg_id="target", session_id="乙", content=body,
            sender_name=sender_name,
        ).to_internal(),
        MessageIn(msg_id="last", session_id="甲", content="食堂开放时间调整").to_internal(),
    ]
    prompt, dropped = _build_user_message_ex(_group_messages(messages))
    assert not dropped
    assert bench_runner._parse_classify_items(prompt) == [
        (0, "校园活动报名通知"), (2, "食堂开放时间调整"), (1, ""),
    ]
    with patch(
        "briefdesk.db.get_enabled_categories",
        new=AsyncMock(return_value=[{"name": "活动通知"}]),
    ):
        payload = await bench_runner._StubProvider()._classify_payload(prompt)
    assert [item["index"] for item in payload["data"]] == [0, 2, 1]
    target = payload["data"][2]
    assert target["include"] is True and target["category"] == "活动通知"
    assert target["quote"] == "" and target["key"] == []


@pytest.mark.parametrize("bad_row", ["无法识别的消息行", "7: 缺少正文分隔符 [0]"])
def test_stub_rejects_unknown_classify_rows_even_in_partial_batch(bad_row: str) -> None:
    for prompt in (bad_row, f"3: 甲 [2026-04-01 09:00]: 校园活动报名通知\n{bad_row}"):
        with pytest.raises(RuntimeError, match="分类"):
            bench_runner._parse_classify_items(prompt)


def test_stub_keeps_legacy_classify_array() -> None:
    prompt = '待分类消息：\n[{"content":"校园摄影社招新"},{"content":"迎新晚会报名"}]'
    assert bench_runner._parse_classify_items(prompt) == [(0, ""), (1, "")]
    assert bench_runner._parse_classify_items("[]") == []


async def test_stub_summary_skips_classify_parser() -> None:
    from briefdesk.plugins.classify.engine import _SUMMARY_PROMPT_TEMPLATE

    response = await bench_runner._StubProvider().chat(
        [
            {"role": "system", "content": _SUMMARY_PROMPT_TEMPLATE},
            {"role": "user", "content": "[0] 类别：活动通知；内容：校园摄影社招新报名通知"},
        ],
        temperature=0.1,
        max_tokens=128,
    )
    assert json.loads(response.choices[0].message.content or "") == {"task": "summarize", "data": []}


async def test_stub_provider_accepts_role_without_type_error() -> None:
    """直接调用替身：补了与协议一致的签名后，judge/gen 不再 TypeError。"""
    from briefdesk.plugins.benchmark.runner import _StubProvider

    stub = _StubProvider()
    dedup_resp = await stub.chat(
        [
            {"role": "system", "content": "信息去重助手"},
            {"role": "user", "content": "A vs B"},
        ],
        temperature=0.1,
        max_tokens=128,
        role="judge",
    )
    assert dedup_resp.choices[0].message.content
    title_resp = await stub.chat(
        [{"role": "system", "content": "重拟一个标题"}],
        temperature=0.1,
        max_tokens=64,
        role="gen",
    )
    assert title_resp.choices[0].message.content
    # 未知 role 与正式端口同一套校验：直接调用替身也必须响亮失败，且不留下
    # 以乱码角色为名的回执计数（否则报告里会出现一个不存在的角色桶）。
    from briefdesk import telemetry

    try:
        await stub.chat(
            [{"role": "system", "content": "信息去重助手"}],
            temperature=0.1,
            max_tokens=128,
            role="judgee",
        )
    except ValueError as exc:
        assert "未知的 AI 角色" in str(exc)
    else:  # pragma: no cover — 不抛说明替身绕过了统一校验
        raise AssertionError("未知 role 应直接 ValueError")
    counters = telemetry.snapshot().get("counters") or {}
    assert "benchmark.stub.chat.judgee|" not in counters


class RunnerStubSpawnTest(unittest.TestCase):
    """真实 spawn + AI 替身：验证替身入口可达，且替身不吃网络也能跑完。

    与上面的离线用例互补——那条路径根本不调 AI，这条一定调。额外证明角色契约
    真的接到了替身：报告里的 `stub_role_counts` 是替身收到的 role 纯计数回执，
    它非零而 `egress_summary` 的发送尝试为零，才算「角色传到了、但没出境」。
    """

    def test_spawned_run_with_ai_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases_dir = base / "cases"
            cases_dir.mkdir()
            (cases_dir / "dedup.json").write_text(
                json.dumps(_AI_DATASET, ensure_ascii=False), encoding="utf-8"
            )
            run_dir = base / "run"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "briefdesk.plugins.benchmark.runner",
                    "--run-dir",
                    str(run_dir),
                    "--db",
                    str(base / "scratch.sqlite"),
                    "--features",
                    "dedup",
                    "--source",
                    "file",
                    "--cases-dir",
                    str(cases_dir),
                    "--ai-provider",
                    "stub",
                ],
                check=False,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                # EMBED_API_BASE 置空：嵌入去重关掉，判重缓存才不会去建向量——
                # 只跳过 chat 并不等于离线，开发机的 .env 往往配了嵌入端点。
                # 遥测与角色字段显式钉住：宿主项目 .env 的
                # TELEMETRY_ENABLED=false / AI_GEN_MODEL=custom 会让零值断言与
                # 「未激活角色」快照随机器漂移。
                env={
                    **os.environ,
                    "PYTHONIOENCODING": "utf-8",
                    "EMBED_API_BASE": "",
                    "TELEMETRY_ENABLED": "true",
                    "AI_PSEUDONYMIZE_NAMES": "off",
                    "AI_JUDGE_MODEL": "",
                    "AI_JUDGE_API_BASE": "",
                    "AI_JUDGE_API_KEY": "",
                    "AI_JUDGE_JSON_MODE": "",
                    "AI_JUDGE_REASONING_EFFORT": "",
                    # 空串 = 显式继承，不会像 "0"/"1" 那样构成「显式非空并发」
                    # 而误把角色激活（激活条件是显式非空值）。
                    "AI_JUDGE_MAX_CONCURRENCY": "",
                    "AI_GEN_MODEL": "",
                    "AI_GEN_API_BASE": "",
                    "AI_GEN_API_KEY": "",
                    "AI_GEN_JSON_MODE": "",
                    "AI_GEN_REASONING_EFFORT": "",
                    "AI_GEN_MAX_CONCURRENCY": "",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertNotIn("TypeError", proc.stderr)
            lines = _read_lines(run_dir / "progress.jsonl")
            self.assertEqual(lines[-1]["kind"], "done")
            payload = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
            summary = payload["features"]["dedup"]["summary"]
            self.assertEqual(summary["cases"], 1)
            self.assertEqual(summary["error_cases"], 0)
            # skipped=0 证明预筛给了候选、AI 替身确实被调用（走跳过路径时 skipped=1）；
            # 替身恒判「不重复」而用例期望 same=true → 记一个假阴性。
            self.assertEqual(summary["skipped"], 0)
            self.assertEqual((summary["tp"], summary["fn"]), (0, 1))
            # 角色实收：判官调用带着 role=judge 到达替身；回执是纯计数，不进
            # 出境桶——替身没有网络请求，把它算成发送会让「零出境」假绿。
            counts = payload["stub_role_counts"]
            self.assertGreaterEqual(counts.get("judge", 0), 1, counts)
            self.assertEqual(payload["egress_summary"]["attempt_total"], 0)
            self.assertEqual(payload["ai_errors"]["total"], 0)
            # 角色快照来自子进程读到的环境：全部角色键为空 → 未激活；并发字段
            # 显式空表示继承主预算（不是 unset，因为 env 里确实提供了空值）。
            self.assertFalse(payload["ai_roles"]["judge"]["active"])
            self.assertFalse(payload["ai_roles"]["gen"]["active"])
            self.assertEqual(
                payload["ai_roles"]["gen"]["concurrency_state"], "inherit"
            )
            self.assertNotIn("://", json.dumps(payload["ai_roles"], ensure_ascii=False))

        # 发送正控：在**同一套引擎与计数代码**上模拟一次远端 SDK 发送，证明出境
        # 计数入口真的会转动——只断言替身回执非零推不出这个结论（回归：施工单
        # 要求 stub 零值必须有启用遥测的真实发送正控）。
        # 正控必须隔离环境：固定遥测与主/备用客户端，并清掉角色端点，否则项目
        # .env 或角色配置会让「远端桶加一」指向别的目标（主端点本地时还会误红）。
        from briefdesk import telemetry
        from briefdesk.config import config
        from briefdesk.plugins.ai_provider import engine

        probe = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(
                        return_value=SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(content="ok"),
                                    finish_reason="stop",
                                )
                            ]
                        )
                    )
                )
            )
        )
        probe.with_options = lambda **_kwargs: probe
        original_fields = set(config.model_fields_set)
        with (
            patch.object(config, "telemetry_enabled", True),
            patch.object(config, "ai_api_base", "https://egress-probe.invalid/v1"),
            patch.object(config, "ai_api_key", SecretStr("")),
            patch.object(config, "ai_model", "probe-model"),
            patch.object(config, "ai_json_mode", "auto"),
            patch.object(config, "ai_reasoning_effort", "auto"),
            patch.object(config, "ai_max_concurrency", 4),
            patch.object(config, "ai_judge_model", ""),
            patch.object(config, "ai_judge_api_base", ""),
            patch.object(config, "ai_judge_api_key", SecretStr("")),
            patch.object(config, "ai_judge_json_mode", ""),
            patch.object(config, "ai_judge_reasoning_effort", ""),
            patch.object(config, "ai_judge_max_concurrency", 0),
            patch.object(config, "__pydantic_fields_set__", set()),
            patch.object(engine, "get_ai_client", return_value=probe),
            patch.object(engine, "get_alt_client", return_value=probe),
        ):
            baseline = dict(telemetry.snapshot().get("counters") or {})
            asyncio.run(
                engine.chat(
                    [{"role": "user", "content": "虚构请求"}],
                    role="judge",
                    temperature=0.1,
                    max_tokens=8,
                )
            )
        counters = telemetry.snapshot().get("counters") or {}
        # pydantic 的 setattr 会把被覆盖字段记进显式来源集合；不还原会让后续
        # 用例把临时覆盖读成「用户显式配置」（显式并发是角色激活条件之一）。
        config.__pydantic_fields_set__ = original_fields
        remote_delta = counters.get(
            "ai.egress.remote_attempt.chat.judge|", 0
        ) - baseline.get("ai.egress.remote_attempt.chat.judge|", 0)
        local_delta = counters.get("ai.local.attempt.chat.judge|", 0) - baseline.get(
            "ai.local.attempt.chat.judge|", 0
        )
        self.assertEqual(remote_delta, 1, "真实远端发送正控应把远端尝试桶加一")
        self.assertEqual(local_delta, 0, "固定主端点后不得落进本地发送桶")


class RunnerRealSendSpawnTest(unittest.TestCase):
    """同一子进程链路里的真实引擎发送正控：不可达本地端点也计入尝试与错误桶。

    替身路径不经过供应商引擎，零出境与零错误只能证明「没接网络」；这里用真实
    供应商打一个必然连接失败的本地端点，证明子进程里的发送尝试与 AI 错误桶确实
    可观测，再与 stub 的零值对照。
    """

    def test_spawned_real_provider_unreachable_counts_attempt_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases_dir = base / "cases"
            cases_dir.mkdir()
            (cases_dir / "dedup.json").write_text(
                json.dumps(_AI_DATASET, ensure_ascii=False), encoding="utf-8"
            )
            run_dir = base / "run"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "briefdesk.plugins.benchmark.runner",
                    "--run-dir",
                    str(run_dir),
                    "--db",
                    str(base / "scratch.sqlite"),
                    "--features",
                    "dedup",
                    "--source",
                    "file",
                    "--cases-dir",
                    str(cases_dir),
                    "--ai-provider",
                    "real",
                ],
                check=False,
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                env={
                    **os.environ,
                    "PYTHONIOENCODING": "utf-8",
                    "EMBED_API_BASE": "",
                    "TELEMETRY_ENABLED": "true",
                    # 主端点与两角色端点全部显式钉到本机拒连地址：源码模式子进程
                    # 仍会读项目 .env，只锁主端点时判官可能被角色配置带到别的
                    # 目标，失败仍满足「尝试与错误非零」却证明不了指定目标。
                    "AI_API_BASE": "http://127.0.0.1:1/v1",
                    "AI_API_KEY": "probe-key",
                    "AI_MODEL": "main-probe",
                    "AI_JSON_MODE": "auto",
                    "AI_REASONING_EFFORT": "auto",
                    "AI_MAX_CONCURRENCY": "4",
                    "AI_PSEUDONYMIZE_NAMES": "off",
                    "AI_JUDGE_MODEL": "judge-probe",
                    "AI_JUDGE_API_BASE": "http://127.0.0.1:1/v1",
                    "AI_JUDGE_API_KEY": "judge-probe-key",
                    "AI_JUDGE_JSON_MODE": "",
                    "AI_JUDGE_REASONING_EFFORT": "",
                    "AI_JUDGE_MAX_CONCURRENCY": "0",
                    "AI_GEN_MODEL": "",
                    "AI_GEN_API_BASE": "",
                    "AI_GEN_API_KEY": "",
                    "AI_GEN_JSON_MODE": "",
                    "AI_GEN_REASONING_EFFORT": "",
                    "AI_GEN_MAX_CONCURRENCY": "1",
                },
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertNotIn("TypeError", proc.stderr)
            payload = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
            summary = payload["egress_summary"]
            self.assertGreaterEqual(
                summary["attempt_total"], 1,
                "真实引擎发起过发送，尝试计数必须大于零",
            )
            # 实际目标断言：角色端点被固定为本机地址，发送必须落进本地桶且没有
            # 远端尝试——只断言总量非零时，角色端点被 .env 带偏也会误绿。
            self.assertEqual(
                summary["remote_attempt_total"], 0,
                f"所有端点均已固定为本地，不应出现远端尝试：{summary}",
            )
            self.assertGreaterEqual(
                summary["local_attempt_total"], 1,
                f"发送目标应是本机拒连地址：{summary}",
            )
            self.assertGreaterEqual(
                payload["ai_errors"]["total"], 1,
                "连接失败必须落进 AI 错误桶；全零说明错误计数链路没接上",
            )
            # 角色配置确实被子进程采用（判官被显式模型激活、模型名来自本夹具）
            judge_role = payload["ai_roles"]["judge"]
            self.assertTrue(judge_role["active"], judge_role)
            self.assertEqual(judge_role["model"], "judge-probe", judge_role)
            self.assertEqual(judge_role["concurrency_state"], "explicit")
            self.assertEqual(payload["stub_role_counts"], {})
            self.assertNotIn("://", json.dumps(payload["ai_roles"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
