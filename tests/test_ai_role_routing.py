"""角色通道契约：签名转发、role 校验、逐字段优先级与判官条件默认。

覆盖三类失败模式：

- 空值被塞进转发 kwargs → 旧测试桩/第三方 provider 的 chat 签名 TypeError；
- 判官条件默认读取了回退后的端点或参数覆盖 → 未配置 judge 的部署莫名改变
  主通道的 JSON/推理强度；
- 主通道/「只换模型」误走备用客户端 → 绕开主客户端测试缝，或为每个模型名
  复制一份连接池。

另用纯函数对拍 JSON 启发式与环回边界，保证主通道 auto 的既有语义零漂移。
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import SecretStr, ValidationError

from briefdesk import ai_ports
from briefdesk.config import Settings, config
from briefdesk.plugins.ai_provider import engine

_ROLE_DEFAULTS: dict[str, object] = {
    # 主通道：全部取非启发式模型（qwen 不触发 deepseek JSON），便于观察角色默认
    "ai_model": "main-model",
    "ai_api_base": "https://main.invalid/v1",
    "ai_api_key": SecretStr("main-key"),
    "ai_json_mode": "auto",
    "ai_reasoning_effort": "auto",
    "ai_max_concurrency": 4,
    # 判官/生成通道全部未配置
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
    """隔离本用例的配置与「显式来源」标记，退出时恢复。

    pydantic 的 setattr 会把被写字段记进 `model_fields_set`，patch 结束后这个
    标记不会自动复原——显式来源判定会因此把别的用例的临时覆盖读成「用户显式
    配置」。退出时连这个集合一起还原。
    """
    original_fields = set(config.model_fields_set)
    values = {**_ROLE_DEFAULTS, **overrides}
    provided_fields = cast(Iterable[str], values.pop("__pydantic_fields_set__", set()))
    patchers = []
    # 先压值、最后压来源标记：值 patch 会往集合里加字段，标记必须以给定值收口。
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
def _clean_engine_state():
    engine._effort_rejected.clear()
    engine._channel_sems.clear()
    engine._alt_clients.clear()
    yield
    engine._effort_rejected.clear()
    engine._channel_sems.clear()
    engine._alt_clients.clear()


def _fake_client() -> tuple[SimpleNamespace, AsyncMock]:
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"), finish_reason="stop"
                )
            ]
        )
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return client, create


async def _capture(kwargs: dict[str, Any]) -> tuple[Any, Mock, Mock, AsyncMock]:
    """跑一次 engine.chat 并返回 (SDK create kwargs, get_ai_client, get_alt_client, create)。"""
    client, create = _fake_client()
    main = Mock(return_value=client)
    alt = Mock(return_value=client)
    with (
        patch.object(engine, "get_ai_client", main),
        patch.object(engine, "get_alt_client", alt),
    ):
        await engine.chat([], temperature=0.1, max_tokens=64, **kwargs)
    return create.call_args.kwargs, main, alt, create


class TestRoleValidation:
    async def test_unknown_role_raises_before_provider(self) -> None:
        provider = Mock()
        provider.chat = AsyncMock()
        ai_ports.set_ai(provider)
        try:
            with pytest.raises(ValueError, match="judge") as ctx:
                await ai_ports.chat([], role="judgee")
        finally:
            ai_ports.set_ai(None)
        assert "gen" in str(ctx.value) and "classify" in str(ctx.value)
        provider.chat.assert_not_called()

    async def test_engine_rejects_unknown_role_before_client(self) -> None:
        with (
            _role_config(),
            patch.object(engine, "get_ai_client") as main,
            pytest.raises(ValueError, match="未知的 AI 角色"),
        ):
            await engine.chat([], role="jduge")
        main.assert_not_called()

    def test_validate_role_accepts_empty_and_known_values(self) -> None:
        for role in ("", "judge", "gen", "classify"):
            assert ai_ports.validate_role(role) == role


class TestEmptyNewKwargs:
    async def test_empty_new_kwargs_not_forwarded(self) -> None:
        """空四键不进转发 kwargs：旧签名 provider 不该因默认调用而 TypeError。"""

        class _OldProvider:
            def __init__(self) -> None:
                self.calls: list[dict] = []

            async def chat(self, messages, *, temperature, max_tokens, timeout=None,
                           max_retries=None):
                self.calls.append(
                    {
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "timeout": timeout,
                        "max_retries": max_retries,
                    }
                )
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="ok"),
                            finish_reason="stop",
                        )
                    ]
                )

        provider = _OldProvider()
        # 鸭子协议测试桩：签名只保留旧端口参数，用来证明空值不再下传
        ai_ports.set_ai(provider)  # type: ignore[arg-type]
        try:
            await ai_ports.chat([], telemetry_kind="judge.dedup")
            await ai_ports.chat([], max_retries=0)
        finally:
            ai_ports.set_ai(None)
        assert provider.calls[0]["max_retries"] is None
        assert provider.calls[1]["max_retries"] == 0
        # 空 role/model/api_base/api_key 与 telemetry_* 均不出现
        assert set(provider.calls[0]) == {
            "temperature",
            "max_tokens",
            "timeout",
            "max_retries",
        }

    async def test_unknown_role_error_lists_legal_values(self) -> None:
        with pytest.raises(ValueError) as ctx:
            ai_ports.validate_role("bogus")
        message = str(ctx.value)
        for expected in ("judge", "gen", "classify", "主通道"):
            assert expected in message


class TestUnconfiguredZeroDrift:
    async def test_unconfigured_roles_preserve_exact_sdk_kwargs(self) -> None:
        """空 role / judge / gen 的 SDK payload 逐键逐值一致，且不建通道层。"""
        with _role_config():
            main_kwargs, main_calls, main_alt, main_create = await _capture({})
            judge_kwargs, judge_calls, judge_alt, judge_create = await _capture(
                {"role": "judge"}
            )
            gen_kwargs, gen_calls, gen_alt, gen_create = await _capture(
                {"role": "gen"}
            )
        assert main_create.await_count == 1
        assert judge_create.await_count == 1
        assert gen_create.await_count == 1
        assert main_kwargs == judge_kwargs == gen_kwargs
        # 主/classify 无通道层；未配置的 judge/gen 同样没有
        assert engine._channel_sems == {}
        # 三个调用都走主客户端，备用客户端一次都没构造
        assert main_calls.call_count == judge_calls.call_count == gen_calls.call_count == 1
        assert not main_alt.called and not judge_alt.called and not gen_alt.called
        # 既有 payload 的键集合不变：没有 reasoning_effort/response_format
        assert set(main_kwargs) == {"model", "messages", "temperature", "max_tokens"}
        assert main_kwargs["model"] == "main-model"


class TestPrecedence:
    async def test_per_field_override_precedence_and_endpoint_choice(self) -> None:
        """参数 > role > 主，逐字段回退；三项各自独立生效。"""
        with _role_config(
            ai_judge_model="judge-model",
            ai_judge_api_base="https://judge.invalid/v1",
            ai_judge_api_key=SecretStr("judge-key"),
        ):
            # 只给调用级 model：base/key 仍取 role 值 → 需要备用客户端
            kwargs, _main, alt, _create = await _capture(
                {"role": "judge", "model": "call-model"}
            )
            assert kwargs["model"] == "call-model"
            assert alt.call_count == 1
            assert alt.call_args.args == ("https://judge.invalid/v1", "judge-key")
            # 三字段全给：调用级压过 role 级
            kwargs, _main, alt, _create = await _capture(
                {
                    "role": "judge",
                    "model": "call-model-2",
                    "api_base": "https://call.invalid/v1",
                    "api_key": "call-key",
                }
            )
            assert kwargs["model"] == "call-model-2"
            assert alt.call_args.args == ("https://call.invalid/v1", "call-key")
            # 只给 role 级：走 role 端点
            kwargs, _main, alt, _create = await _capture({"role": "judge"})
            assert kwargs["model"] == "judge-model"
            assert alt.call_args.args == ("https://judge.invalid/v1", "judge-key")

    async def test_roles_hit_their_own_endpoints(self) -> None:
        with _role_config(
            ai_judge_api_base="https://judge.invalid/v1",
            ai_gen_api_base="https://gen.invalid/v1",
        ):
            _, _, alt, _ = await _capture({"role": "judge"})
            assert alt.call_args.args == ("https://judge.invalid/v1", "main-key")
            _, _, alt, _ = await _capture({"role": "gen"})
            assert alt.call_args.args == ("https://gen.invalid/v1", "main-key")

    async def test_main_and_model_only_route_use_patched_main_client(self) -> None:
        """主通道与「只换模型」命中 get_ai_client，备用客户端不被构造。"""
        with _role_config(ai_gen_model="gen-model"):
            # role=gen 只换模型：base/key 仍是主值 → 主客户端
            kwargs, main, alt, _ = await _capture({"role": "gen"})
            assert kwargs["model"] == "gen-model"
            assert main.call_count == 1
            assert not alt.called
            # 主通道 + 调用级只换模型
            kwargs, main, alt, _ = await _capture({"model": "call-model"})
            assert kwargs["model"] == "call-model"
            assert not alt.called

    async def test_classify_role_uses_main_channel(self) -> None:
        """保留的 classify 角色没有独立配置段，生效参数恒回主通道。"""
        with _role_config(
            ai_judge_model="judge-model",
            ai_judge_api_base="https://judge.invalid/v1",
        ):
            kwargs, main, alt, _ = await _capture({"role": "classify"})
        assert kwargs["model"] == "main-model"
        assert main.call_count == 1
        assert not alt.called
        assert engine._channel_sems == {}


class TestJudgeConditionalDefaults:
    def test_judge_defaults_use_raw_model_or_base_only(self) -> None:
        with _role_config(ai_judge_model="judge-model"):
            resolved = engine._resolve_channel(role="judge")
            assert resolved.json_mode == "on"
            assert resolved.reasoning_effort == "off"
        with _role_config(ai_judge_api_base="https://judge.invalid/v1"):
            resolved = engine._resolve_channel(role="judge")
            assert resolved.json_mode == "on"
            assert resolved.reasoning_effort == "off"

    def test_inherited_base_does_not_trigger_judge_defaults(self) -> None:
        """主端点本地/远端都不触发：只有原始 role 字段非空才算。"""
        with _role_config(
            ai_api_base="http://localhost:11434/v1", ai_judge_api_base=""
        ):
            resolved = engine._resolve_channel(role="judge")
            assert resolved.active is False
            assert resolved.json_mode == "auto"
            assert resolved.reasoning_effort == "auto"

    def test_key_json_effort_concurrency_do_not_trigger_defaults(self) -> None:
        with _role_config(ai_judge_api_key=SecretStr("judge-key")):
            resolved = engine._resolve_channel(role="judge")
            assert resolved.json_mode == "auto"
            assert resolved.reasoning_effort == "auto"
        with _role_config(
            ai_judge_json_mode="auto",
            ai_judge_reasoning_effort="auto",
            ai_judge_max_concurrency=2,
            __pydantic_fields_set__={"ai_judge_max_concurrency"},
        ):
            resolved = engine._resolve_channel(role="judge")
            assert resolved.json_mode == "auto"
            assert resolved.reasoning_effort == "auto"

    async def test_explicit_auto_and_effort_override_judge_defaults(self) -> None:
        with _role_config(
            ai_judge_model="judge-model",
            ai_judge_json_mode="auto",
            ai_judge_reasoning_effort="high",
        ):
            kwargs, _main, _alt, _create = await _capture({"role": "judge"})
            resolved = engine._resolve_channel(role="judge")
        assert resolved.json_mode == "auto"
        assert resolved.reasoning_effort == "high"
        assert "response_format" not in kwargs
        assert kwargs["reasoning_effort"] == "high"

    async def test_role_effort_uses_effective_value(self) -> None:
        """主 high、判官条件默认 off：实际发送 none；未配置角色继承主强度。"""
        with _role_config(ai_reasoning_effort="high"):
            kwargs, *_ = await _capture({"role": "judge"})
            assert kwargs["reasoning_effort"] == "high"
        with _role_config(ai_reasoning_effort="high", ai_judge_model="judge-model"):
            kwargs, *_ = await _capture({"role": "judge"})
            assert kwargs["reasoning_effort"] == "none"

    async def test_role_off_degrades_on_rejection(self) -> None:
        """生效 off 被端点点名拒收后只降级一次，并按生效模型记能力。"""
        import json as _json

        import httpx
        from openai import BadRequestError

        body = {
            "error": {
                "message": "Invalid option",
                "type": "invalid_request_error",
                "param": "reasoning_effort",
            }
        }
        response = httpx.Response(
            400,
            request=httpx.Request("POST", "http://x.invalid/v1/chat/completions"),
            json=body,
        )
        error = BadRequestError(
            f"Error code: 400 - {_json.dumps(body)}", response=response, body=body
        )
        calls: list[dict] = []

        async def create(**kwargs):
            calls.append(kwargs)
            if "reasoning_effort" in kwargs:
                raise error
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
        with (
            _role_config(ai_judge_model="judge-model"),
            patch.object(engine, "get_ai_client", return_value=client),
        ):
            await engine.chat([], role="judge", temperature=0.1, max_tokens=64)
        assert [("reasoning_effort" in c) for c in calls] == [True, False]
        assert engine._effort_rejected == {
            ("https://main.invalid/v1", "judge-model")
        }


class TestJsonObjectHeuristic:
    def test_loopback_auto_scoped_to_explicit_role(self) -> None:
        """主通道 localhost 不自动开 JSON；显式 role 模型/端点才放宽。"""
        local = "http://localhost:11434/v1"
        with _role_config(ai_api_base=local, ai_model="qwen3.5"):
            main = engine._use_json_object(local, "qwen3.5", "main-key", "auto",
                                           allow_local_auto=False)
            role = engine._use_json_object(local, "qwen3.5", "main-key", "auto",
                                           allow_local_auto=True)
        assert main is False
        assert role is True

    def test_on_off_and_builtin_heuristics(self) -> None:
        # on/off 优先于一切启发式
        assert engine._use_json_object(
            "https://x.invalid/v1", "qwen", "k", "on", allow_local_auto=False
        )
        assert not engine._use_json_object(
            "http://localhost/v1", "deepseek-v4-flash", "ollama", "off",
            allow_local_auto=True,
        )
        # 既有启发式：ollama key 与 deepseek-v4 模型（含 vendor 前缀）
        assert engine._use_json_object(
            "https://x.invalid/v1", "qwen", "ollama", "auto", allow_local_auto=False
        )
        assert engine._use_json_object(
            "https://x.invalid/v1", "vendor/deepseek-v4-pro", "k", "auto",
            allow_local_auto=False,
        )
        assert not engine._use_json_object(
            "https://x.invalid/v1", "qwen", "k", "auto", allow_local_auto=False
        )


class TestStartupValidation:
    def test_invalid_role_enums_rejected_at_load(self) -> None:
        for kwargs in (
            {"AI_JUDGE_JSON_MODE": "bogus"},
            {"AI_GEN_JSON_MODE": "ON"},
            {"AI_JUDGE_REASONING_EFFORT": "highest"},
            {"AI_GEN_REASONING_EFFORT": "none"},
            {"AI_JUDGE_MAX_CONCURRENCY": "-1"},
            {"AI_GEN_MAX_CONCURRENCY": "abc"},
        ):
            with pytest.raises(ValidationError):
                # kwargs 形态是动态键，mypy 无法对 pydantic __init__ 的重载收窄
                Settings(_env_file=[], **cast(dict[str, Any], kwargs))

    def test_blank_role_values_mean_inherit(self) -> None:
        settings = Settings(
            _env_file=[],
            AI_JUDGE_JSON_MODE="",
            AI_GEN_JSON_MODE="",
            AI_JUDGE_REASONING_EFFORT="",
            AI_GEN_REASONING_EFFORT="",
            AI_JUDGE_MAX_CONCURRENCY="",
            AI_GEN_MAX_CONCURRENCY="",
        )
        assert settings.ai_judge_json_mode == ""
        assert settings.ai_judge_max_concurrency is None
        assert settings.ai_gen_max_concurrency is None
        # 空并发不激活：字段进入显式集合但值为 None
        assert "ai_judge_max_concurrency" in settings.model_fields_set

    async def test_startup_rejects_invalid_role_mapping(self) -> None:
        from briefdesk import ai_roles
        from briefdesk.plugins.ai_provider.plugin import AiProviderPlugin

        broken = dict(ai_roles.ROLE_FIELDS)
        broken["bogus"] = {"model": "ai_judge_model"}
        with (
            patch.object(ai_roles, "ROLE_FIELDS", broken),
            pytest.raises(RuntimeError, match="未知角色"),
        ):
            await AiProviderPlugin().setup(
                SimpleNamespace()  # type: ignore[arg-type]
            )

    def test_role_field_map_points_at_real_settings(self) -> None:
        from briefdesk import ai_roles

        ai_roles.validate_role_field_map()
        for role, fields in ai_roles.ROLE_FIELDS.items():
            for field_name in fields.values():
                assert field_name in Settings.model_fields, (role, field_name)


class TestSignatures:
    async def test_registered_provider_and_delegate_accept_new_signature(self) -> None:
        from briefdesk.plugins.ai_provider.plugin import AiProviderPlugin

        plugin = AiProviderPlugin()
        capture = Mock()
        capture.chat = AsyncMock(return_value=SimpleNamespace(choices=[]))
        plugin._provider = capture
        await plugin.chat(
            [], temperature=0.1, max_tokens=8, role="judge", model="m"
        )
        assert capture.chat.await_args.kwargs["role"] == "judge"
        assert capture.chat.await_args.kwargs["model"] == "m"
        # 空值只在非空时转发：委托层不能把空三元组补成完整包
        await plugin.chat([], temperature=0.1, max_tokens=8)
        assert "role" not in capture.chat.await_args.kwargs
        assert "model" not in capture.chat.await_args.kwargs
        assert "api_base" not in capture.chat.await_args.kwargs
        assert "api_key" not in capture.chat.await_args.kwargs

        # 实际注册的 Provider 也实现同一签名（直接调用走解析层）
        from briefdesk.plugins.ai_provider.engine import Provider

        with _role_config(ai_judge_model="judge-model"):
            client, create = _fake_client()
            with patch.object(engine, "get_ai_client", return_value=client):
                await Provider().chat(
                    [], temperature=0.1, max_tokens=8, role="judge"
                )
        assert create.await_count == 1
        assert create.call_args.kwargs["model"] == "judge-model"

    async def test_registered_provider_filters_empty_kwargs_for_old_module_chat(
        self,
    ) -> None:
        """注册 Provider 直接调用时也不得把空四键转发给模块 chat。

        失败模式：委托层已过滤、注册 Provider 漏过滤——把模块 chat 换成旧签名
        桩后，默认调用会 TypeError。显式非空的 role 仍应转发（那正是第三方实现
        需要显式迁移的破坏点，不能被吞成静默回主通道）。
        """
        from briefdesk.plugins.ai_provider.engine import Provider

        recorded: list[dict] = []

        async def legacy_chat(messages, *, temperature, max_tokens, timeout=None,
                              max_retries=None):
            recorded.append({"temperature": temperature, "max_tokens": max_tokens})
            return SimpleNamespace(choices=[])

        with patch.object(engine, "chat", legacy_chat):
            await Provider().chat([], temperature=0.1, max_tokens=8)
            with pytest.raises(TypeError):
                await Provider().chat(
                    [], temperature=0.1, max_tokens=8, role="judge"
                )
        assert recorded == [{"temperature": 0.1, "max_tokens": 8}]
