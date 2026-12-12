"""基准运行监管（supervisor）的回归。

覆盖：判定→登记原子性（重复启动只起一个运行）、运行态的状态与取消、run_dir 生命周期
（meta 先落盘、回收补终态记录、轮转保底）、gc_orphans 的 best-effort，以及「结果分类
看三态、/report 只认 completed」这两条契约。

子进程模式的用例把 `_cases_sources` 指到临时夹具目录（快照就是这么来的），因此跑的是零重叠
的离线用例：不发 chat 请求，也不碰用户导出的真实用例。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from briefdesk.plugins.benchmark import router as bench_router
from briefdesk.plugins.benchmark import supervisor
from tests.conftest import _bounded_cleanup

_OFFLINE_CASE = {
    "id": "sup-1",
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


class _FakeProc:
    """假子进程句柄：只提供监控与取消会用到的成员。

    terminate 后立刻置退出码，取消用例因此不必真等一个真进程；Windows 上
    terminate 就是硬杀，退出码同样不承诺具体值。
    """

    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = 1

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int | None:
        return self.returncode


def _settings(**over: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "pause_pipeline": False,
        "keep_runs": 2,
        "run_timeout_seconds": 0,
        "run_stall_seconds": 600,
    }
    base.update(over)
    return SimpleNamespace(**base)


def _make_completed(run_dir: Path, started_at: str, run_id: str) -> None:
    """造一个「已完成」的运行目录，供轮转/挑目录用例使用。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps({"run_id": run_id, "started_at": started_at}), encoding="utf-8"
    )
    (run_dir / "progress.jsonl").write_text(
        json.dumps({"type": "done", "kind": "done"}) + "\n", encoding="utf-8"
    )
    (run_dir / "report.json").write_text(
        json.dumps({"run_id": run_id, "features": {}}), encoding="utf-8"
    )
    (run_dir / "report.html").write_text("<html></html>", encoding="utf-8")


# 主通道与角色配置的 Settings 字段名：父子等价断言要覆盖回退后的生效值，
# 不能只对拍档案本身（档案不含主通道回退结果）。
_MAIN_FIELDS = (
    "ai_model",
    "ai_api_base",
    "ai_api_key",
    "ai_json_mode",
    "ai_reasoning_effort",
    "ai_max_concurrency",
)


def _role_field_names() -> tuple[str, ...]:
    from briefdesk import ai_roles

    return tuple(
        field for mapping in ai_roles.ROLE_FIELDS.values() for field in mapping.values()
    )


def _reset_role_fields(stack: ExitStack) -> None:
    """把全部角色配置字段恢复成模型默认值。

    `config` 单例在 import 期就捕获了宿主环境（含项目 .env）里的角色配置；
    用例若不先清基线，「全未设置」场景会读到宿主值而假失败。显式来源集合由
    各用例单独覆盖，这里只还原值。
    """
    from briefdesk import ai_roles
    from briefdesk.config import Settings, config

    for mapping in ai_roles.ROLE_FIELDS.values():
        for field_name in mapping.values():
            stack.enter_context(
                patch.object(
                    config, field_name, Settings.model_fields[field_name].default
                )
            )


def _settings_from_child_env(env: dict[str, str]):
    """按子进程的真实加载方式构造 Settings：只注入 _child_env 里的配置键。"""
    from briefdesk.config import Settings

    values: dict[str, str] = {}
    for name in (*_MAIN_FIELDS, *_role_field_names()):
        alias = Settings.model_fields[name].alias
        if alias and alias in env:
            values[alias] = env[alias]
    with patch.dict(os.environ, values):
        return Settings(_env_file=[])


@contextmanager
def _config_from_settings(settings):
    """把全局 config 临时替换成子进程解析结果，用来比较引擎的实际通道解析。"""
    from briefdesk.config import config

    original_fields = set(config.model_fields_set)
    names = (*_MAIN_FIELDS, *_role_field_names())
    patchers = [patch.object(config, name, getattr(settings, name)) for name in names]
    patchers.append(
        patch.object(config, "__pydantic_fields_set__", set(settings.model_fields_set))
    )
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
        config.__pydantic_fields_set__ = original_fields


def _effective_role(role: str, settings=None) -> dict[str, object]:
    from briefdesk import ai_roles
    from briefdesk.config import config

    resolved = ai_roles.resolve_role(settings if settings is not None else config, role)
    return {
        key: getattr(resolved, key)
        for key in (
            "active",
            "model",
            "api_base",
            "json_mode",
            "reasoning_effort",
            "max_concurrency",
            "concurrency_state",
            "use_main_client",
        )
    }


def _call_level_channel(role: str, model: str) -> dict[str, object]:
    """引擎在「调用级模型覆盖」下解析出的通道（不发送请求）。"""
    from briefdesk.plugins.ai_provider import engine

    channel = engine._resolve_channel(role=role, model=model)
    return {
        "active": channel.active,
        "model": channel.model,
        "api_base": channel.api_base,
        "concurrency_state": channel.concurrency_state,
        "max_concurrency": channel.max_concurrency,
    }


async def _peak_with_current_config(
    *, role: str = "", model: str = "", calls: int = 4, expected_peak: int
) -> int:
    """在**当前全局配置**下并发发 calls 次 chat，返回同时进入 create 的峰值。

    只看解析结果不够：许可层若漏接调用级激活，解析仍可能一致而实际峰值不同。
    因此每个场景都真的跑一遍并发（SDK 用会合 gate 挡住，不联网）。
    """
    from briefdesk.plugins.ai_provider import engine

    engine._channel_sems.clear()
    engine._ai_semaphore = None
    gate = asyncio.Event()
    entered = asyncio.Event()
    state = {"active": 0, "peak": 0}

    async def create(**_kwargs: object) -> SimpleNamespace:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        if state["active"] >= expected_peak:
            entered.set()
        try:
            await gate.wait()
        finally:
            state["active"] -= 1
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"), finish_reason="stop"
                )
            ]
        )

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    client.with_options = lambda **_kwargs: client
    with (
        patch.object(engine, "get_ai_client", return_value=client),
        patch.object(engine, "get_alt_client", return_value=client),
    ):
        tasks = [
            asyncio.create_task(
                engine.chat(
                    [],
                    role=role,
                    model=model,
                    temperature=0.1,
                    max_tokens=8,
                    timeout=10.0,
                )
            )
            for _ in range(calls)
        ]
        # 会合由「进入 create 的计数达到预期峰值」事件驱动；峰值在全部任务结束
        # 之后读取，避免只验证释放 gate 前的初始观察窗口。
        await asyncio.wait_for(entered.wait(), 5.0)
        gate.set()
        await asyncio.gather(*tasks)
    engine._channel_sems.clear()
    engine._ai_semaphore = None
    return state["peak"]


async def test_supervisor_cleanup_timeout_still_restores_state(tmp_path, monkeypatch):
    from tests import conftest as test_config

    class RefusesExitProc(_FakeProc):
        def __init__(self):
            super().__init__()
            self.killed = False
            self.release = asyncio.Event()

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        async def wait(self):
            if not self.killed:
                raise TimeoutError("虚构子进程未响应 terminate")
            await self.release.wait()
            return self.returncode

    monkeypatch.setenv("BRIEFDESK_HANG_DUMP", str(tmp_path / "supervisor-cleanup-hang.txt"))
    monkeypatch.setattr(test_config, "_CLEANUP_TIMEOUT_SECONDS", 0.05)
    names = ("_runs_root", "_cases_sources", "_settings")
    originals = {name: getattr(supervisor, name) for name in names}
    case = SupervisorTest()
    case.setUp()
    proc = RefusesExitProc()
    supervisor._current = supervisor._Run(
        run_id="fictional-stubborn-run", run_dir=case.run_root, features=[],
        started_at="2026-01-01 00:00:00", t0=0, proc=proc, pause=False,
    )
    supervisor._last = {"run_id": "fictional-last-run"}
    supervisor._last_cache = {"run_id": "fictional-cached-run"}
    try:
        with pytest.raises(RuntimeError, match="基准监管异步清理 清理超时"):
            await case.asyncTearDown()
        assert proc.terminated and proc.killed
        assert all(getattr(supervisor, name) is original for name, original in originals.items())
        assert supervisor._current is None
        assert supervisor._last is None
        assert supervisor._last_cache is None
        assert not case.base.exists()
    finally:
        proc.release.set()
        for patcher in case._patches:
            patcher.stop()
        supervisor._current = None
        supervisor._last = None
        supervisor._last_cache = None
        case._tmp.cleanup()


class SupervisorTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.run_root = self.base / "runs"
        self.run_root.mkdir()
        self.cases = self.base / "cases"
        self.cases.mkdir()
        (self.cases / "dedup.fromweb.json").write_text(
            json.dumps({"feature": "dedup", "cases": [_OFFLINE_CASE]}),
            encoding="utf-8",
        )
        self.settings = _settings()
        self._patches: list[Any] = [
            patch.object(supervisor, "_runs_root", return_value=self.run_root),
            patch.object(supervisor, "_cases_sources", return_value=(self.cases,)),
            patch.object(supervisor, "_settings", lambda: self.settings),
        ]
        for p in self._patches:
            p.start()
        supervisor._current = None
        supervisor._last = None
        supervisor._last_cache = None

    async def asyncTearDown(self) -> None:
        # 任何还在跑的运行都要收掉，否则子进程会活过测试进程
        try:
            await _bounded_cleanup(supervisor.stop_all(), label="基准监管异步清理")
        finally:
            for patcher in self._patches:
                patcher.stop()
            supervisor._current = None
            supervisor._last = None
            supervisor._last_cache = None
            self._tmp.cleanup()

    def _pin_spawn(self):
        """把运行钉在「子进程已起、尚未退出」上：只替换 spawn 一步。

        真等一轮子进程既慢又与这两条断言无关（要测的是运行态的取消与重复启动），
        所以句柄交给 _FakeProc 顶替；监控、取消与收尾仍走生产代码。
        """

        async def _spawn(run) -> None:
            run.proc = _FakeProc()

        return [patch.object(supervisor, "_spawn", new=_spawn)]

    async def test_start_state_and_idempotent_cancel(self) -> None:
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            info = await supervisor.start(["dedup"])
            state = supervisor.state()
            self.assertTrue(state["running"])
            self.assertEqual(state["run_id"], info["run_id"])
            self.assertIsInstance(state["elapsed_sec"], float)

            self.assertEqual(
                await supervisor.cancel(),
                {"cancelled": True, "run_id": info["run_id"]},
            )
            for _ in range(400):
                if not supervisor.is_running():
                    break
                await asyncio.sleep(0.05)
            self.assertFalse(supervisor.is_running())
        finally:
            for p in patchers:
                p.stop()
        self.assertEqual(
            await supervisor.cancel(), {"cancelled": False, "reason": "not_running"}
        )

    async def test_double_start_conflicts_at_router(self) -> None:
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            await supervisor.start(["dedup"])
            with self.assertRaises(RuntimeError):
                await supervisor.start(["dedup"])
            with self.assertRaises(HTTPException) as ctx:
                await bench_router.start_run(None)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("基准正在运行中", str(ctx.exception.detail))
        finally:
            for p in patchers:
                p.stop()

    async def test_subprocess_run_completes_and_serves_report(self) -> None:
        self.settings = _settings(mode="subprocess")
        from briefdesk.config import config

        original_fields = set(config.model_fields_set)
        # 走**真实** _child_env：让角色十键与生效档案真的经过一次父子进程传递，
        # 子进程报告里的角色快照才能证明 profile 被应用（mock 掉就只测了个空壳）。
        with (
            patch.object(config, "embed_api_base", ""),  # 判重缓存不去建向量
            patch.object(config, "ai_gen_api_base", "http://127.0.0.1:9/v1"),
            patch.object(config, "ai_gen_max_concurrency", 1),
            # setattr 会把字段记进显式来源集合；不清空会让后续用例把临时覆盖
            # 读成「用户显式配置」（显式并发是角色激活条件的一部分）。
            patch.object(config, "__pydantic_fields_set__", set()),
        ):
            info = await supervisor.start(["dedup"])
            for _ in range(1200):
                if not supervisor.is_running():
                    break
                await asyncio.sleep(0.1)
        config.__pydantic_fields_set__ = original_fields
        self.assertFalse(supervisor.is_running(), "子进程未在限时内结束")

        dirs = list(self.run_root.iterdir())
        self.assertEqual(len(dirs), 1)
        run_dir = dirs[0]
        self.assertEqual(run_dir.name.startswith("20"), True)
        self.assertTrue((run_dir / "cases" / "dedup.fromweb.json").exists(), "缺用例快照")

        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["run_id"], info["run_id"])
        self.assertEqual(meta["terminal"]["state"], "completed")
        self.assertEqual(meta["terminal"]["exit_code"], 0)

        payload = supervisor.report_payload()
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["run_id"], info["run_id"])
        self.assertIn("dedup", payload["features"])
        # 角色生效档案跨进程等价：父进程把生成通道冻结成 explicit 1，子进程
        # 重建出的快照必须仍是激活 + 峰值 1（不能退化成「继承主预算」）。
        gen = payload["ai_roles"]["gen"]
        self.assertTrue(gen["active"], gen)
        self.assertEqual(gen["max_concurrency"], 1)
        self.assertEqual(gen["concurrency_state"], "explicit")
        # 判官未配置 → 未激活，不因缺省属性值建通道
        self.assertFalse(payload["ai_roles"]["judge"]["active"])
        self.assertNotIn("127.0.0.1", json.dumps(payload, ensure_ascii=False))
        html = supervisor.report_html()
        self.assertTrue(html and "html" in html.lower())
        self.assertIn("生成通道", html or "")

        state = supervisor.state()
        self.assertFalse(state["running"])
        self.assertEqual(state["run_id"], info["run_id"])
        self.assertIn("summary", state)

    def test_child_env_carries_effective_benchmark_config(self) -> None:
        """子进程环境必须带生效的 benchmark 行为配置与角色生效档案。

        直接调真实实现——既有的子进程用例会把 _child_env mock 掉，用它断言等于
        什么都没测（下传键名改错也不会红）。
        """
        from briefdesk import ai_roles
        from briefdesk.config import config

        # 二十多个配置项超过 with 语句的静态嵌套上限，改用 ExitStack 逐个压栈。
        overrides: dict[str, object] = {
            "ai_reasoning_effort": "off",
            "ai_model": "m1",
            "ai_json_mode": "on",
            "ai_pseudonymize_names": "on",
            "max_classify_tokens": 1234,
            "ai_vision_enabled": True,
            "ai_vision_max_images": 7,
            "embed_api_base": "",
            "embed_model": "",
            "embed_batch_size": 9,
            "dedup_similarity_threshold": 0.11,
            "dedup_embed_threshold": 0.77,
            "dedup_embed_top_k": 5,
            "dedup_embed_fallback_threshold": 0.44,
            "dedup_strong_threshold": 0.98,
            # 判官：模型激活、并发显式 2；JSON/effort 原始留空 → 条件默认由
            # 子进程用同一套解析重算，档案里记 inherit 而不是把 on/off 写死。
            "ai_judge_model": "judge-m",
            "ai_judge_api_base": "",
            "ai_judge_api_key": SecretStr(""),
            "ai_judge_json_mode": "",
            "ai_judge_reasoning_effort": "",
            "ai_judge_max_concurrency": 2,
            # 生成：全部未配置 → 档案必须写 unset，不能写空串（空串会被子进程
            # 读成显式继承，把缺省 1 变成继承主预算）。
            "ai_gen_model": "",
            "ai_gen_api_base": "",
            "ai_gen_api_key": SecretStr(""),
            "ai_gen_json_mode": "",
            "ai_gen_reasoning_effort": "",
            "ai_gen_max_concurrency": 1,
        }
        original_fields = set(config.model_fields_set)
        with ExitStack() as stack:
            _reset_role_fields(stack)
            for name, value in overrides.items():
                stack.enter_context(patch.object(config, name, value))
            # pydantic 的 setattr 会把被写字段记进 fields_set（显式并发来源是激活
            # 条件的一部分），这些临时覆盖必须在判定期间清空来源标记。
            stack.enter_context(
                patch.object(config, "__pydantic_fields_set__", set())
            )
            env = supervisor._child_env()
            expected_profile = ai_roles.build_profile(config)
        config.__pydantic_fields_set__ = original_fields
        self.assertEqual(env.get("AI_REASONING_EFFORT"), "off")
        self.assertEqual(env.get("AI_MODEL"), "m1")
        self.assertEqual(env.get("AI_JSON_MODE"), "on")
        # 隐私开关下传的是**当前生效值**（这里故意取非默认的 on）：传默认值会让
        # 父子两侧跑在不同隐私策略上，而同一次基准的报告不体现这个差异。
        self.assertEqual(env.get("AI_PSEUDONYMIZE_NAMES"), "on")
        self.assertEqual(env.get("MAX_CLASSIFY_TOKENS"), "1234")
        self.assertEqual(env.get("AI_VISION_ENABLED"), "true")
        self.assertEqual(env.get("AI_VISION_MAX_IMAGES"), "7")
        self.assertEqual(env.get("EMBED_API_BASE"), "")
        self.assertEqual(env.get("EMBED_MODEL"), "")
        self.assertEqual(env.get("EMBED_BATCH_SIZE"), "9")
        self.assertEqual(env.get("DEDUP_SIMILARITY_THRESHOLD"), "0.11")
        self.assertEqual(env.get("DEDUP_EMBED_THRESHOLD"), "0.77")
        self.assertEqual(env.get("DEDUP_EMBED_TOP_K"), "5")
        self.assertEqual(env.get("DEDUP_EMBED_FALLBACK_THRESHOLD"), "0.44")
        self.assertEqual(env.get("DEDUP_STRONG_THRESHOLD"), "0.98")
        for secret_name in (
            "AI_API_KEY",
            "EMBED_API_KEY",
            "RAG_API_KEY",
            "AI_JUDGE_API_KEY",
            "AI_GEN_API_KEY",
        ):
            self.assertNotIn(secret_name, env)
        # 角色十键：传**原始值**，不传主通道回退值（否则子进程会把「未配置」
        # 读成「显式配置主值」并多出一层父进程没有的通道预算）。
        self.assertEqual(env.get("AI_JUDGE_MODEL"), "judge-m")
        self.assertEqual(env.get("AI_JUDGE_API_BASE"), "")
        self.assertEqual(env.get("AI_JUDGE_JSON_MODE"), "")
        self.assertEqual(env.get("AI_JUDGE_REASONING_EFFORT"), "")
        self.assertEqual(env.get("AI_JUDGE_MAX_CONCURRENCY"), "2")
        self.assertEqual(env.get("AI_GEN_MODEL"), "")
        self.assertEqual(env.get("AI_GEN_MAX_CONCURRENCY"), "1")
        # 生效档案与父进程解析同源：判官被原始模型激活，未显式给的 JSON/effort
        # 记 inherit（子进程用同一套条件默认重算）；生成全部 unset。
        profile = json.loads(env["BRIEFDESK_BENCH_AI_PROFILE"])
        self.assertEqual(profile, expected_profile)
        self.assertEqual(profile["judge"]["model"], {"state": "explicit", "value": "judge-m"})
        self.assertEqual(profile["judge"]["json_mode"], {"state": "inherit"})
        self.assertEqual(
            profile["judge"]["max_concurrency"], {"state": "explicit", "value": 2}
        )
        self.assertEqual(profile["gen"]["max_concurrency"], {"state": "unset"})
        self.assertEqual(profile["gen"]["model"], {"state": "unset"})
        self.assertNotIn("api_key", json.dumps(profile))

    def test_child_profile_roundtrips_effective_roles(self) -> None:
        """父进程冻结的档案在子进程重建出同一份**生效**角色状态。

        不只对拍档案本身：还要把子进程 Settings 放进引擎解析一次，比较回退后的
        模型/端点/JSON/effort/预算与调用级覆盖后的通道。失败模式是只靠十个环境
        变量的空串表达不了「未设置」——生成角色的缺省预算 1 会被读成「显式空 =
        继承主预算」，父子同一实验配置跑出不同峰值。
        """
        from briefdesk import ai_roles
        from briefdesk.config import config

        main_config: dict[str, object] = {
            "ai_model": "main-model",
            "ai_api_base": "https://main.invalid/v1",
            "ai_api_key": SecretStr("main-key"),
            "ai_json_mode": "auto",
            "ai_reasoning_effort": "auto",
            "ai_max_concurrency": 4,
        }
        original_fields = set(config.model_fields_set)
        with ExitStack() as stack:
            _reset_role_fields(stack)
            for name, value in main_config.items():
                stack.enter_context(patch.object(config, name, value))
            stack.enter_context(
                patch.object(config, "__pydantic_fields_set__", set())
            )
            env = supervisor._child_env()
            parent_profile = ai_roles.build_profile(config)
            parent_effective = {
                role: _effective_role(role) for role in ("judge", "gen")
            }
            parent_call = _call_level_channel("gen", "call-model")
        config.__pydantic_fields_set__ = original_fields
        child = _settings_from_child_env(env)
        ai_roles.apply_profile(child, json.loads(env["BRIEFDESK_BENCH_AI_PROFILE"]))
        self.assertEqual(ai_roles.build_profile(child), parent_profile)
        with _config_from_settings(child):
            child_effective = {
                role: _effective_role(role) for role in ("judge", "gen")
            }
            child_call = _call_level_channel("gen", "call-model")
        # 行未激活（全部 unset）时调用级模型触发激活：两侧都按生成缺省预算 1
        self.assertEqual(parent_profile["gen"]["max_concurrency"], {"state": "unset"})
        self.assertEqual(parent_effective, child_effective)
        self.assertEqual(parent_call, child_call)
        self.assertEqual(
            (
                parent_call["active"],
                parent_call["model"],
                parent_call["concurrency_state"],
                parent_call["max_concurrency"],
            ),
            (True, "call-model", "explicit", 1),
        )

    def test_child_profile_preserves_explicit_blank_concurrency(self) -> None:
        """显式空并发（继承主预算）在未激活角色上也要父子一致。

        档案若把它写成 unset，子进程会恢复生成角色缺省 1；同样调用级激活后父侧
        继承主预算 4、子侧却建出上限 1 的通道层——同一实验两组并发峰值。
        """
        from briefdesk import ai_roles
        from briefdesk.config import config

        main_config: dict[str, object] = {
            "ai_model": "main-model",
            "ai_api_base": "https://main.invalid/v1",
            "ai_api_key": SecretStr("main-key"),
            "ai_json_mode": "auto",
            "ai_reasoning_effort": "auto",
            "ai_max_concurrency": 4,
        }
        original_fields = set(config.model_fields_set)
        with ExitStack() as stack:
            _reset_role_fields(stack)
            for name, value in main_config.items():
                stack.enter_context(patch.object(config, name, value))
            stack.enter_context(
                patch.object(config, "ai_gen_max_concurrency", None)
            )
            stack.enter_context(
                patch.object(
                    config,
                    "__pydantic_fields_set__",
                    {"ai_gen_max_concurrency"},
                )
            )
            env = supervisor._child_env()
            parent_profile = ai_roles.build_profile(config)
            parent_call = _call_level_channel("gen", "call-model")
        config.__pydantic_fields_set__ = original_fields
        self.assertEqual(
            parent_profile["gen"]["max_concurrency"], {"state": "inherit"}
        )
        child = _settings_from_child_env(env)
        ai_roles.apply_profile(child, json.loads(env["BRIEFDESK_BENCH_AI_PROFILE"]))
        self.assertEqual(ai_roles.build_profile(child), parent_profile)
        with _config_from_settings(child):
            child_call = _call_level_channel("gen", "call-model")
        self.assertEqual(parent_call, child_call)
        self.assertEqual(
            (parent_call["concurrency_state"], parent_call["max_concurrency"]),
            ("inherit", 4),
        )

    async def test_child_and_parent_peak_match_for_budget_matrix(self) -> None:
        """四个预算场景下父子**实际并发峰值**一致，不只对拍解析结果。

        只看解析对拍不足以防住「调用级激活漏接许可层」：解析可以一致而实际峰值
        不同。每个场景都真跑一遍并发（SDK 桩用 gate 会合，不联网）。
        """
        from briefdesk import ai_roles
        from briefdesk.config import config

        cases: tuple[tuple[str, dict[str, object], set[str], str, int], ...] = (
            # 全未设置 + 调用级模型：两侧都按生成缺省预算 1
            ("unset", {}, set(), "call-model", 1),
            # 显式空并发 + 调用级模型：两侧都继承主预算 4
            (
                "explicit_blank",
                {"ai_gen_max_concurrency": None},
                {"ai_gen_max_concurrency"},
                "call-model",
                4,
            ),
            # 显式 0：只受全局限制
            (
                "explicit_zero",
                {"ai_gen_max_concurrency": 0},
                {"ai_gen_max_concurrency"},
                "",
                4,
            ),
            # 配置激活（只配模型）：缺省预算 1
            ("configured_default", {"ai_gen_model": "gen-model"}, set(), "", 1),
        )
        main_config: dict[str, object] = {
            "ai_model": "main-model",
            "ai_api_base": "https://main.invalid/v1",
            "ai_api_key": SecretStr("main-key"),
            "ai_json_mode": "auto",
            "ai_reasoning_effort": "auto",
            "ai_max_concurrency": 4,
        }
        for name, role_overrides, provided, call_model, expected in cases:
            original_fields = set(config.model_fields_set)
            with ExitStack() as stack:
                _reset_role_fields(stack)
                for key, value in {**main_config, **role_overrides}.items():
                    stack.enter_context(patch.object(config, key, value))
                stack.enter_context(
                    patch.object(config, "__pydantic_fields_set__", provided)
                )
                env = supervisor._child_env()
                parent_profile = ai_roles.build_profile(config)
                parent_peak = await _peak_with_current_config(
                    role="gen", model=call_model, expected_peak=expected
                )
            config.__pydantic_fields_set__ = original_fields
            child = _settings_from_child_env(env)
            ai_roles.apply_profile(
                child, json.loads(env["BRIEFDESK_BENCH_AI_PROFILE"])
            )
            self.assertEqual(ai_roles.build_profile(child), parent_profile, name)
            with _config_from_settings(child):
                child_peak = await _peak_with_current_config(
                    role="gen", model=call_model, expected_peak=expected
                )
            self.assertEqual(parent_peak, expected, name)
            self.assertEqual(child_peak, expected, name)

    def test_child_env_role_keys_inherit_from_parent_env_only(self) -> None:
        """两把角色 Key 不从父 config 解密注入；父环境原有的同名 Key 自然继承。"""
        from briefdesk.config import config

        saved = os.environ.pop("AI_JUDGE_API_KEY", None)
        try:
            with patch.object(config, "ai_judge_api_key", SecretStr("from-config")):
                env = supervisor._child_env()
            self.assertNotIn("AI_JUDGE_API_KEY", env)
        finally:
            if saved is not None:
                os.environ["AI_JUDGE_API_KEY"] = saved
        with patch.dict(os.environ, {"AI_GEN_API_KEY": "env-key"}):
            self.assertEqual(supervisor._child_env().get("AI_GEN_API_KEY"), "env-key")

    async def test_state_does_not_scan_disk_while_running(self) -> None:
        """运行期间 state() 不扫盘：这是 3s 轮询的热路径，而扫盘是同步 I/O。

        前端在运行中只读 running/progress；上一次的摘要等运行结束（_finish 把
        _last 写进内存）自然会给出。
        """
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            await supervisor.start(["dedup"])
            with patch.object(supervisor, "latest_report_dir") as scan:
                st = supervisor.state()
            self.assertTrue(st["running"])
            scan.assert_not_called()
        finally:
            for p in patchers:
                p.stop()

    async def test_last_from_disk_is_cached(self) -> None:
        """同一份报告不重复解析：state() 在轮询路径上，解析结果应按戳命中缓存。"""
        run_dir = self.run_root / "20260101-000000-aaaa"
        _make_completed(run_dir, "2026-01-01 00:00:00", "aaaa")
        (run_dir / "report.json").write_text(
            json.dumps(
                {
                    "run_id": "aaaa",
                    "elapsed_sec": 1.5,
                    "features": {"dedup": {"summary": {"cases": 3}}},
                }
            ),
            encoding="utf-8",
        )
        with patch.object(supervisor, "_reports", wraps=supervisor._reports) as parse:
            first = supervisor.state()
            second = supervisor.state()
        self.assertEqual(parse.call_count, 1, "第二次 state() 应命中缓存")
        self.assertEqual(first["run_id"], "aaaa")
        self.assertEqual(first["summary"], {"dedup": {"cases": 3}})
        self.assertEqual(first, second)

    async def test_rotation_keeps_latest_completed(self) -> None:
        _make_completed(self.run_root / "20260101-000000-aaaa0001", "2026-01-01 00:00:00", "r1")
        _make_completed(self.run_root / "20260102-000000-bbbb0002", "2026-01-02 00:00:00", "r2")
        latest = self.run_root / "20260103-000000-cccc0003"
        _make_completed(latest, "2026-01-03 00:00:00", "r3")
        # 一个失败目录（没有终态行）同样计入轮转，但不占保底名额
        failed = self.run_root / "20260104-000000-dddd0004"
        failed.mkdir()
        (failed / "meta.json").write_text(
            json.dumps({"run_id": "r4", "started_at": "2026-01-04 00:00:00"}),
            encoding="utf-8",
        )
        await supervisor._rotate()
        remaining = {p.name for p in self.run_root.iterdir()}
        self.assertEqual(len(remaining), 2, remaining)
        self.assertIn(latest.name, remaining, "最新一个 completed 必须留下")
        self.assertIn(failed.name, remaining)

    async def test_gc_orphans_is_best_effort(self) -> None:
        orphan = self.run_root / "20260101-000000-deadbeef"
        orphan.mkdir()
        await supervisor.gc_orphans()
        self.assertFalse(orphan.exists(), "缺 meta.json 的残目录应被清掉")
        with patch.object(supervisor, "_run_dirs", side_effect=OSError("boom")):
            await supervisor.gc_orphans()  # 不得向上抛：抛了会让插件被标记 failed


class RuntimeSettingsSnapshotTest(SupervisorTest):
    """运行参数采用时点：start 冻结进 _Run，运行中改配置不影响活动运行。

    旧实现把 settings 对象直接交给监控协程，每次读的是解析时的命名空间——
    运行中换掉 _settings 的返回值就会改变活动运行的阈值（页面值与真实运行
    各说各话）。快照必须冻结在 _Run 上。
    """

    async def test_start_freezes_runtime_settings_into_run(self) -> None:
        self.settings = _settings(run_timeout_seconds=999, run_stall_seconds=888)
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            await supervisor.start(["dedup"])
            run = supervisor._current
            assert run is not None
            self.assertEqual(run.run_timeout_seconds, 999)
            self.assertEqual(run.run_stall_seconds, 888)
            self.assertEqual(run.pause_pipeline, False)
            # 运行中改配置：活动快照不变（「下次运行采用」才是 expected 的事）
            self.settings = _settings(run_timeout_seconds=1, run_stall_seconds=1)
            self.assertEqual(run.run_timeout_seconds, 999)
            self.assertEqual(supervisor.runtime_settings_snapshot()["run_timeout_seconds"], 999)
        finally:
            for p in patchers:
                p.stop()
        await supervisor.stop_all()

    async def test_snapshot_revoked_after_finish(self) -> None:
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            await supervisor.start(["dedup"])
            self.assertNotEqual(supervisor.runtime_settings_snapshot(), {})
        finally:
            for p in patchers:
                p.stop()
        await supervisor.stop_all()
        self.assertEqual(
            supervisor.runtime_settings_snapshot(),
            {},
            "运行收尾后不得继续露出旧 current 的快照"
        )

    async def test_keep_runs_read_fresh_at_each_rotate(self) -> None:
        """keep_runs 每次清理重读：start 之后的改动要影响下一次轮转。"""
        _make_completed(self.run_root / "a", "2026-01-01 00:00:00", "a")
        _make_completed(self.run_root / "b", "2026-01-02 00:00:00", "b")
        self.settings = _settings(keep_runs=5)
        await supervisor._rotate()
        self.assertEqual(len(list(self.run_root.iterdir())), 2)
        self.settings = _settings(keep_runs=1)
        await supervisor._rotate()
        names = {p.name for p in self.run_root.iterdir()}
        self.assertEqual(names, {"b"}, "keep_runs=1 只留最新的 completed")


class FinishRevokeOrderTest(SupervisorTest):
    """撤销顺序：_finish 先标 finished 并撤销 _current，之后才轮转。

    旧缺陷是「先轮转、后撤销」：轮转里 _settings()/删除抛错时 _current 还
    指向已完成的运行，设置页继续显示一份本该消失的「本次基准运行采用」。
    只在收尾结束后读一次快照看不到这个窗口，所以断言点在 _rotate 内部。
    """

    async def test_snapshot_revoked_before_rotate_raises(self) -> None:
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        observed: dict[str, object] = {}

        async def _rotate_boom() -> None:
            # 关键断言点：轮转抛错的那一刻，撤销必须已经发生。
            # 快照与 running 都不足以证明：_finish 先置 finished，快照遇 finished 即返回 {}、
            # is_running 也随之变 False——把「清 _current」挪到 _rotate 之后，这两条仍然成立。
            observed["snapshot_during_rotate"] = supervisor.runtime_settings_snapshot()
            observed["running_during_rotate"] = supervisor.state()["running"]
            observed["current_during_rotate"] = supervisor._current
            raise RuntimeError("轮转炸掉（模拟 _settings/删除失败）")

        try:
            await supervisor.start(["dedup"])
            run = supervisor._current
            assert run is not None
            self.assertNotEqual(supervisor.runtime_settings_snapshot(), {})
            with patch.object(supervisor, "_rotate", new=_rotate_boom):
                await supervisor.cancel()
                for _ in range(400):
                    if run.monitor is not None and run.monitor.done():
                        break
                    await asyncio.sleep(0.05)
                # 取回监控任务的异常（顺带断言轮转错误确实向上传播）
                monitor = run.monitor
                assert monitor is not None
                with self.assertRaises(RuntimeError):
                    await monitor
        finally:
            for p in patchers:
                p.stop()
        self.assertEqual(observed["snapshot_during_rotate"], {}, "轮转前必须已撤销快照")
        self.assertIs(observed["running_during_rotate"], False)
        self.assertIsNone(
            observed["current_during_rotate"], "轮转前运行指针必须已清空"
        )
        self.assertEqual(supervisor.runtime_settings_snapshot(), {})
        self.assertFalse(supervisor.state()["running"])
        self.assertIsNone(supervisor._current, "收尾后运行指针必须已清空")

    async def test_old_run_finish_does_not_clear_new_current(self) -> None:
        """旧 run 的收尾只清自己的字段：_finish 按身份判定撤销。

        若退回无条件 _current = None，第二个运行的快照会被第一个运行的收尾
        误清。这里对一个已退役的 run 手动补一次 _finish，断言当前运行不受影响。
        """
        patchers = self._pin_spawn()
        for p in patchers:
            p.start()
        try:
            await supervisor.start(["dedup"])
            run_a = supervisor._current
            assert run_a is not None
            stale_dir = self.run_root / "stale"
            stale_dir.mkdir()
            stale = supervisor._Run(
                run_id="stale-id", run_dir=stale_dir, features=["dedup"],
                started_at="2026-01-01 00:00:00", t0=0.0, pause=False,
            )
            await supervisor._finish(stale)
            self.assertIs(supervisor._current, run_a)
            self.assertNotEqual(supervisor.runtime_settings_snapshot(), {})
            self.assertEqual(supervisor.state()["run_id"], run_a.run_id)
        finally:
            for p in patchers:
                p.stop()


if __name__ == "__main__":
    unittest.main()
