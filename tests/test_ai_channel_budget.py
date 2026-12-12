"""两级并发预算：通道激活条件、上限组合、取得/释放次序与失败归还。

为什么这些断言需要 spy/计数器而不是「没挂住」：许可泄漏的表现是后续请求偶发
卡死，单次调用永远等不到症状；二级超时/取消若不归还一级许可，全局预算会静默
变小、吞吐逐次下降。因此每个失败出口都要直接验证「许可已归还」。

时间断言只用宽裕上界，不用 sleep 精确等待：慢机器上宽限会被拉长，但「两级各拿
一份完整超时」会让总耗时翻倍，量级差异仍可分辨。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import SecretStr

from briefdesk.config import config
from briefdesk.plugins.ai_provider import engine

_DEFAULTS: dict[str, object] = {
    "ai_model": "main-model",
    "ai_api_base": "https://main.invalid/v1",
    "ai_api_key": SecretStr("main-key"),
    "ai_json_mode": "auto",
    "ai_reasoning_effort": "auto",
    "ai_max_concurrency": 4,
    "ai_judge_model": "",
    "ai_judge_api_base": "",
    "ai_judge_api_key": SecretStr(""),
    "ai_judge_json_mode": "",
    "ai_judge_reasoning_effort": "",
    "ai_judge_max_concurrency": 0,
    "ai_gen_model": "",
    "ai_gen_api_base": "",
    "ai_gen_api_key": SecretStr(""),
    "ai_gen_json_mode": "",
    "ai_gen_reasoning_effort": "",
    "ai_gen_max_concurrency": 1,
    "__pydantic_fields_set__": set(),
}


@contextmanager
def _role_config(**overrides: object):
    """隔离配置与「显式来源」标记；退出时把 pydantic 的 fields_set 一并还原。

    setattr 会把字段记进 `model_fields_set`，不还原会让后续用例把临时覆盖读成
    「用户显式配置」（显式并发来源是激活条件的一部分）。
    """
    original_fields = set(config.model_fields_set)
    values = {**_DEFAULTS, **overrides}
    provided_fields = cast(Iterable[str], values.pop("__pydantic_fields_set__", set()))
    patchers = []
    for name, value in values.items():
        patchers.append(patch.object(config, name, value))
    patchers.append(
        patch.object(config, "__pydantic_fields_set__", set(provided_fields))
    )
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
        config.__pydantic_fields_set__ = original_fields


@pytest.fixture(autouse=True)
def _clean_engine_state(monkeypatch):
    """清引擎缓存，并临时强制遥测开启：指标断言的成败不应随宿主开关漂移。"""
    monkeypatch.setattr(config, "telemetry_enabled", True)
    engine._channel_sems.clear()
    engine._alt_clients.clear()
    engine._effort_rejected.clear()
    engine._ai_semaphore = None
    yield
    engine._channel_sems.clear()
    engine._alt_clients.clear()
    engine._effort_rejected.clear()
    engine._ai_semaphore = None


def _response() -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="ok"), finish_reason="stop"
            )
        ]
    )


def _fake_client(
    gate: asyncio.Event | None = None,
    on_enter: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[SimpleNamespace, dict[str, Any]]:
    """create 桩：可选 gate（None 立即返回；否则等事件）与调用/同时在场上限计数。

    on_enter 在每次进入 create、更新 active/peak 之后回调——并发峰值用例用它
    驱动「已达到预期峰值」的事件，不用固定 sleep 赌调度。
    返回 (client, state)。state 记录 calls、peak（同时进入 create 的最大数量）与
    每次 create 的 kwargs（用于断言请求 timeout 未被排队期限改写）。
    """
    state: dict[str, Any] = {"active": 0, "peak": 0, "calls": 0, "kwargs": []}

    async def create(**kwargs) -> SimpleNamespace:
        state["active"] += 1
        state["calls"] += 1
        state["peak"] = max(state["peak"], state["active"])
        state["kwargs"].append(kwargs)
        if on_enter is not None:
            on_enter(state)
        try:
            if gate is not None:
                await gate.wait()
        finally:
            state["active"] -= 1
        return _response()

    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    client.with_options = lambda **_kwargs: client
    return client, state


class _SpySem(asyncio.Semaphore):
    """记录 acquire/release 次序的信号量。"""

    def __init__(self, value: int, name: str, log: list[tuple[str, str]]) -> None:
        super().__init__(value)
        self.name = name
        self.log = log

    # 记录后再走基类实现；typeshed 把基类返回值收窄成 Literal[True]
    async def acquire(self) -> bool:  # type: ignore[override]
        self.log.append(("acquire", self.name))
        return await super().acquire()

    def release(self) -> None:
        self.log.append(("release", self.name))
        super().release()


class TestActivation:
    def test_activated_gen_defaults_one(self) -> None:
        with _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"):
            channel = engine._resolve_channel(role="gen")
            assert channel.active is True
            assert channel.concurrency_state == "explicit"
            assert channel.max_concurrency == 1
            semaphore = engine._channel_semaphore(channel)
        assert semaphore is not None
        assert semaphore._value == 1

    def test_unconfigured_gen_has_no_channel_semaphore(self) -> None:
        with _role_config():
            channel = engine._resolve_channel(role="gen")
            assert channel.active is False
            assert channel.max_concurrency is None
            assert engine._channel_semaphore(channel) is None

    def test_explicit_blank_gen_concurrency_inherits_main(self) -> None:
        """显式空并发 = 继承主预算，不等于激活后的缺省 1。"""
        with _role_config(
            ai_gen_api_base="http://127.0.0.1:9/v1",
            ai_gen_max_concurrency=None,
            __pydantic_fields_set__={"ai_gen_max_concurrency"},
        ):
            channel = engine._resolve_channel(role="gen")
        assert channel.active is True
        assert channel.concurrency_state == "inherit"
        assert channel.max_concurrency == 4  # 主通道并发

    def test_zero_concurrency_has_no_channel_layer(self) -> None:
        with _role_config(
            ai_gen_api_base="http://127.0.0.1:9/v1",
            ai_gen_max_concurrency=0,
        ):
            channel = engine._resolve_channel(role="gen")
            assert channel.active is True
            assert channel.max_concurrency is None
            assert engine._channel_semaphore(channel) is None


class TestPeakConcurrency:
    async def _peak(self, *, role: str, expected_peak: int, calls: int = 4) -> int:
        """让并发调用在 create 里会合，返回**任务全部结束后**的完整峰值。

        会合由「进入 create 的计数达到预期峰值」事件驱动，不用固定 sleep：
        CI 慢时固定等待会漏记峰值，快时又白等；峰值在 gather 之后读取，避免只
        验证释放 gate 之前的初始观察窗口。
        """
        engine._ai_semaphore = None
        gate = asyncio.Event()
        entered = asyncio.Event()

        def _mark(state: dict[str, Any]) -> None:
            if state["active"] >= expected_peak:
                entered.set()

        client, state = _fake_client(gate, on_enter=_mark)
        alt = Mock(return_value=client)
        with (
            patch.object(engine, "get_ai_client", return_value=client),
            patch.object(engine, "get_alt_client", alt),
        ):
            tasks = [
                asyncio.create_task(
                    engine.chat(
                        [], role=role, temperature=0.1, max_tokens=8, timeout=10.0
                    )
                )
                for _ in range(calls)
            ]
            await asyncio.wait_for(entered.wait(), 5.0)
            gate.set()
            await asyncio.gather(*tasks)
        assert state["calls"] == calls
        return state["peak"]

    async def test_global_and_role_caps_compose(self) -> None:
        # 通道上限 1：全局 4 但生成通道同时只放 1 个
        with _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"):
            peak = await self._peak(role="gen", expected_peak=1)
        assert peak == 1

        # 通道上限 2：全局 4 下同时 2 个
        with _role_config(
            ai_gen_api_base="http://127.0.0.1:9/v1",
            ai_gen_max_concurrency=2,
        ):
            peak = await self._peak(role="gen", expected_peak=2)
        assert peak == 2

        # 通道无上限（0）：全局层兜底
        with _role_config(
            ai_gen_api_base="http://127.0.0.1:9/v1",
            ai_gen_max_concurrency=0,
            ai_max_concurrency=2,
        ):
            peak = await self._peak(role="gen", expected_peak=2)
        assert peak == 2

    async def test_judge_zero_limit_only_global(self) -> None:
        with _role_config(
            ai_judge_model="judge-model",
            ai_max_concurrency=2,
        ):
            peak = await self._peak(role="judge", expected_peak=2)
        assert peak == 2


class TestAcquisitionOrder:
    async def test_global_then_channel_acquisition_order(self) -> None:
        log: list[tuple[str, str]] = []
        global_sem = _SpySem(2, "global", log)
        channel_sem = _SpySem(1, "channel", log)
        client, _state = _fake_client()
        with (
            _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"),
            patch.object(engine, "get_ai_semaphore", return_value=global_sem),
            patch.object(engine, "_channel_semaphore", return_value=channel_sem),
            patch.object(engine, "get_alt_client", return_value=client),
        ):
            await engine.chat(
                [], role="gen", temperature=0.1, max_tokens=8, timeout=10.0
            )
        assert log == [
            ("acquire", "global"),
            ("acquire", "channel"),
            ("release", "channel"),
            ("release", "global"),
        ]

    async def test_two_waits_share_one_deadline(self) -> None:
        """两级排队用同一个 monotonic deadline，请求仍获完整 timeout。"""
        recorded: list[float | None] = []
        original = engine._acquire_queued

        async def spy(sem, port, role, deadline):
            recorded.append(deadline)
            return await original(sem, port, role, deadline)

        client, create_state = _fake_client()
        global_sem = asyncio.Semaphore(4)
        with (
            _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"),
            patch.object(engine, "get_ai_semaphore", return_value=global_sem),
            patch.object(engine, "_acquire_queued", side_effect=spy),
            patch.object(engine, "get_alt_client", return_value=client),
        ):
            await engine.chat(
                [], role="gen", temperature=0.1, max_tokens=8, timeout=5.0
            )
        assert len(recorded) == 2, "先全局后通道各一次"
        assert recorded[0] is not None and recorded[0] == recorded[1]
        assert create_state["calls"] == 1
        # 请求超时仍是调用方给的完整值，不随排队消耗而缩短
        assert create_state["kwargs"][0]["timeout"] == 5.0

    async def test_second_wait_gets_remaining_time(self) -> None:
        """第二级只拿剩余排队时间；请求保留完整 timeout（假时钟 + wait_for 缝）。"""
        recorded: list[float] = []

        async def fake_wait_for(awaitable: Any, timeout: float) -> Any:
            recorded.append(timeout)
            return await awaitable

        # 调用链需要三次 monotonic：deadline 基线、全局剩余、通道剩余。
        clock = iter([100.0, 100.0, 100.8])
        client, state = _fake_client()
        global_sem = asyncio.Semaphore(4)
        with (
            _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"),
            patch.object(engine, "get_ai_semaphore", return_value=global_sem),
            patch.object(engine, "_WAIT_FOR", fake_wait_for),
            patch.object(engine.time, "monotonic", lambda: next(clock, 100.8)),
            patch.object(engine, "get_alt_client", return_value=client),
        ):
            await engine.chat(
                [], role="gen", temperature=0.1, max_tokens=8, timeout=1.0
            )
        assert len(recorded) == 2
        assert recorded[0] == pytest.approx(1.0)
        assert recorded[1] == pytest.approx(0.2)
        assert state["kwargs"][0]["timeout"] == 1.0

    async def test_repeated_calls_reuse_channel_semaphore(self) -> None:
        with _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"):
            first = engine._channel_semaphore(engine._resolve_channel(role="gen"))
            second = engine._channel_semaphore(engine._resolve_channel(role="gen"))
        assert first is second


class _CountingSem(asyncio.Semaphore):
    """统计 acquire/release 次数的全局层信号量。"""

    def __init__(self, value: int) -> None:
        super().__init__(value)
        self.acquires = 0
        self.releases = 0

    # typeshed 把基类返回值收窄成 Literal[True]
    async def acquire(self) -> bool:  # type: ignore[override]
        self.acquires += 1
        return await super().acquire()

    def release(self) -> None:
        self.releases += 1
        super().release()


class TestSharedGlobalBudget:
    async def test_all_ports_share_global_budget(self) -> None:
        """chat 主/判官/生成、RAG 与嵌入**同时**竞争同一个全局层。"""
        from briefdesk.plugins.ai_provider import engine

        engine._channel_sems.clear()
        engine._ai_semaphore = None
        sem = _CountingSem(2)
        gate = asyncio.Event()
        state: dict[str, Any] = {"active": 0, "peak": 0}
        in_flight: dict[str, int] = {}
        peaks: dict[str, int] = {}

        def _enter(label: str) -> None:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            in_flight[label] = in_flight.get(label, 0) + 1
            peaks[label] = max(peaks.get(label, 0), in_flight[label])

        def _leave(label: str) -> None:
            state["active"] -= 1
            in_flight[label] -= 1

        async def create(**kwargs: Any) -> SimpleNamespace:
            label = str(kwargs.get("model") or "main-model")
            _enter(label)
            try:
                await gate.wait()
            finally:
                _leave(label)
            return _response()

        async def embed_create(**kwargs: Any) -> SimpleNamespace:
            inputs = kwargs.get("input") or []
            _enter("embed")
            try:
                await gate.wait()
            finally:
                _leave("embed")
            return SimpleNamespace(
                data=[
                    SimpleNamespace(index=index, embedding=[0.25])
                    for index in range(len(inputs))
                ]
            )

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        client.with_options = lambda **_kwargs: client
        embed_client = SimpleNamespace(
            embeddings=SimpleNamespace(create=embed_create)
        )
        with (
            _role_config(
                ai_judge_model="judge-model", ai_gen_model="gen-model"
            ),
            patch.object(engine, "get_ai_semaphore", return_value=sem),
            patch.object(engine, "get_ai_client", return_value=client),
            patch.object(engine, "get_alt_client", return_value=client),
            patch.object(engine, "get_embed_client", return_value=embed_client),
        ):
            tasks = [
                *[
                    asyncio.create_task(
                        engine.chat([], temperature=0.1, max_tokens=8)
                    )
                    for _ in range(3)
                ],
                *[
                    asyncio.create_task(
                        engine.chat(
                            [], role="judge", temperature=0.1, max_tokens=8
                        )
                    )
                    for _ in range(3)
                ],
                *[
                    asyncio.create_task(
                        engine.chat(
                            [], role="gen", temperature=0.1, max_tokens=8
                        )
                    )
                    for _ in range(3)
                ],
                *[
                    asyncio.create_task(
                        engine.rag_chat([], temperature=0.2, max_tokens=8)
                    )
                    for _ in range(2)
                ],
                asyncio.create_task(engine.embed_texts(["甲", "乙"])),
            ]
            for _ in range(400):
                await asyncio.sleep(0.005)
                if state["active"] >= 2:
                    break
            await asyncio.sleep(0.05)
            overall_peak = state["peak"]
            gate.set()
            await asyncio.gather(*tasks)
        # 全局层上限 2：12 个请求同时竞争，任何时刻最多 2 个 create 在场
        assert overall_peak == 2, overall_peak
        # 生成通道上限 1 在全局层之下继续生效
        assert peaks.get("gen-model") == 1, peaks
        assert sem.acquires == 12
        assert sem.releases == 12
        assert sem._value == 2


class TestRoleMetricBuckets:
    async def test_send_attempts_bucket_by_effective_role(self) -> None:
        """逻辑发送与排队指标按生效角色分桶，不再一律记 main。"""
        from briefdesk import telemetry

        baseline = dict(telemetry.snapshot().get("counters") or {})
        client, _state = _fake_client()
        with (
            _role_config(),
            patch.object(engine, "get_ai_client", return_value=client),
        ):
            await engine.chat([], role="judge", temperature=0.1, max_tokens=8)
            await engine.chat([], role="gen", temperature=0.1, max_tokens=8)
            await engine.chat([], temperature=0.1, max_tokens=8)
        counters = telemetry.snapshot().get("counters") or {}

        def delta(key: str) -> int:
            return counters.get(key, 0) - baseline.get(key, 0)

        assert delta("ai.egress.remote_attempt.chat.judge|") == 1
        assert delta("ai.egress.remote_attempt.chat.gen|") == 1
        assert delta("ai.egress.remote_attempt.chat.main|") == 1


class TestFailureReleases:
    async def test_second_wait_timeout_releases_global(self) -> None:
        from briefdesk import telemetry

        baseline = dict(telemetry.snapshot().get("counters") or {})
        global_sem = asyncio.Semaphore(1)
        channel_sem = asyncio.Semaphore(1)
        await channel_sem.acquire()  # 通道层被占满：这一级注定超时
        client, state = _fake_client()
        with (
            _role_config(ai_judge_model="judge-model", ai_judge_max_concurrency=1),
            patch.object(engine, "get_ai_semaphore", return_value=global_sem),
            patch.object(engine, "_channel_semaphore", return_value=channel_sem),
            patch.object(engine, "get_ai_client", return_value=client),
            pytest.raises(TimeoutError),
        ):
            await engine.chat(
                [], role="judge", temperature=0.1, max_tokens=8, timeout=0.05
            )
        # 请求根本没发出去（只有许可等待，没有 create）
        assert state["calls"] == 0
        # 排队超时按实际角色分桶，不记成 main
        counters = telemetry.snapshot().get("counters") or {}
        assert (
            counters.get("ai.queue.timeout.chat.judge|", 0)
            - baseline.get("ai.queue.timeout.chat.judge|", 0)
            == 1
        )
        # 一级许可已归还：另一个请求能立即拿到
        assert await asyncio.wait_for(global_sem.acquire(), 0.2) is True
        global_sem.release()
        assert global_sem._value == 1

    async def test_second_wait_cancel_releases_global(self) -> None:
        from briefdesk import telemetry

        baseline = dict(telemetry.snapshot().get("counters") or {})
        global_sem = asyncio.Semaphore(1)
        channel_sem = asyncio.Semaphore(1)
        await channel_sem.acquire()
        client, state = _fake_client()
        # 明确证明「第二级 acquire 已开始」再取消：sleep 推断在慢机器上会先取消
        # 掉还在全局等待的任务，测不到二级取消归还一级的路径。
        second_wait_started = asyncio.Event()
        original_acquire = engine._acquire_queued

        async def acquire_spy(sem, port, role, deadline):
            if sem is channel_sem:
                second_wait_started.set()
            return await original_acquire(sem, port, role, deadline)

        with (
            _role_config(ai_judge_model="judge-model", ai_judge_max_concurrency=1),
            patch.object(engine, "get_ai_semaphore", return_value=global_sem),
            patch.object(engine, "_channel_semaphore", return_value=channel_sem),
            patch.object(engine, "_acquire_queued", acquire_spy),
            patch.object(engine, "get_ai_client", return_value=client),
        ):
            task = asyncio.create_task(
                engine.chat([], role="judge", temperature=0.1, max_tokens=8)
            )
            await asyncio.wait_for(second_wait_started.wait(), 5.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        # 峰值证据：取消发生在二级等待中，请求未发出
        assert state["calls"] == 0
        counters = telemetry.snapshot().get("counters") or {}
        assert (
            counters.get("ai.queue.cancelled.chat.judge|", 0)
            - baseline.get("ai.queue.cancelled.chat.judge|", 0)
            == 1
        )
        assert await asyncio.wait_for(global_sem.acquire(), 0.2) is True
        global_sem.release()

    async def test_sdk_exception_releases_both(self) -> None:
        async def create(**_kwargs):
            raise RuntimeError("sdk boom")

        client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        with (
            _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"),
            patch.object(engine, "get_alt_client", return_value=client),
        ):
            try:
                await engine.chat(
                    [], role="gen", temperature=0.1, max_tokens=8, timeout=10.0
                )
            except RuntimeError as exc:
                assert "sdk boom" in str(exc)
            else:  # pragma: no cover — 不抛异常说明 sdk 桩没被调用
                raise AssertionError("SDK 异常未向上抛出")
            channel_sem = engine._channel_semaphore(
                engine._resolve_channel(role="gen")
            )
            # 在配置块内取全局层：退出后宿主 AI_MAX_CONCURRENCY=0 会让
            # get_ai_semaphore() 返回 None，断言会随宿主环境假失败。
            global_sem = engine.get_ai_semaphore()
        assert channel_sem is not None and channel_sem._value == 1
        assert global_sem is not None and global_sem._value == 4

    async def test_close_clients_resets_two_levels(self) -> None:
        client, state = _fake_client()
        with (
            _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"),
            patch.object(engine, "get_alt_client", return_value=client),
        ):
            await engine.chat(
                [],
                role="gen",
                temperature=0.1,
                max_tokens=8,
                timeout=10.0,
                max_retries=0,
            )
        assert state["calls"] == 1
        assert engine._channel_sems, "生成通道层应已建立"
        old_channel_sem = next(iter(engine._channel_sems.values()))
        engine._client = SimpleNamespace(close=AsyncMock())  # type: ignore[assignment]
        engine._ai_semaphore = asyncio.Semaphore(1)

        await engine.close_clients()

        assert engine._client is None
        assert engine._ai_semaphore is None
        assert engine._channel_sems == {}
        with _role_config(ai_gen_api_base="http://127.0.0.1:9/v1"):
            new_channel_sem = engine._channel_semaphore(
                engine._resolve_channel(role="gen")
            )
        assert new_channel_sem is not None
        assert new_channel_sem is not old_channel_sem
