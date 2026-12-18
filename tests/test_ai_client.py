"""AI 客户端统一调用的思考模式开关测试（不触发真实网络请求）。"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import SecretStr

from briefdesk.config import config
from briefdesk.plugins.ai_provider.engine import chat, embed_texts, rag_chat


def _fake_client():
    """返回 (fake_client, create_mock)，create_mock 记录 chat.completions.create 调用。"""
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"),
                    finish_reason="stop",
                )
            ]
        )
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=create)
        )
    )
    return client, create


class TestChatThinkingSwitch:
    async def test_default_does_not_pass_reasoning_effort(self):
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_reasoning_effort", "auto"
        ), patch.object(config, "ai_api_key", SecretStr("deepseek")), patch.object(
            config, "ai_model", "qwen3.5"
        ):
            await chat([], temperature=0.1, max_tokens=64)

        _, kwargs = create.call_args
        assert "reasoning_effort" not in kwargs
        assert "response_format" not in kwargs
        assert kwargs["temperature"] == 0.1
        assert kwargs["max_tokens"] == 64

    async def test_off_passes_reasoning_effort_none(self):
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_reasoning_effort", "off"
        ), patch.object(config, "ai_api_key", SecretStr("deepseek")), patch.object(
            config, "ai_model", "qwen3.5"
        ):
            await chat([], temperature=0.1, max_tokens=64)

        _, kwargs = create.call_args
        assert kwargs["reasoning_effort"] == "none"

    async def test_omit_never_passes_reasoning_effort(self):
        """omit：永不发送该参数（用于已知端点拒收、且不想付一次探测的场合）。"""
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_reasoning_effort", "omit"
        ), patch.object(config, "ai_api_key", SecretStr("deepseek")), patch.object(
            config, "ai_model", "qwen3.5"
        ):
            await chat([], temperature=0.1, max_tokens=64)

        _, kwargs = create.call_args
        assert "reasoning_effort" not in kwargs

    async def test_explicit_effort_passed_through(self):
        """显式强度原样透传（顺带提供「不关思考但降低强度」的能力）。"""
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_reasoning_effort", "low"
        ), patch.object(config, "ai_api_key", SecretStr("deepseek")), patch.object(
            config, "ai_model", "qwen3.5"
        ):
            await chat([], temperature=0.1, max_tokens=64)

        _, kwargs = create.call_args
        assert kwargs["reasoning_effort"] == "low"
        assert "response_format" not in kwargs
        assert kwargs["temperature"] == 0.1
        assert kwargs["max_tokens"] == 64


class AltChannelClientTest(unittest.TestCase):
    """备用通道客户端：按 (base_url, api_key) 缓存；两项全空回退主客户端。"""

    def setUp(self) -> None:
        from briefdesk.plugins.ai_provider import engine

        self._engine = engine
        engine._alt_clients.clear()
        self.addCleanup(engine._alt_clients.clear)

    def test_empty_overrides_return_main_client(self) -> None:
        client, _ = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ):
            assert self._engine.get_alt_client("", "") is client
        assert self._engine._alt_clients == {}

    def test_same_override_pair_reuses_one_instance(self) -> None:
        with patch.object(config, "ai_api_key", SecretStr("main-key")), patch.object(
            config, "ai_api_base", "https://main.invalid/v1"
        ):
            first = self._engine.get_alt_client("https://alt.invalid/v1", "alt-key")
            second = self._engine.get_alt_client("https://alt.invalid/v1", "alt-key")
            third = self._engine.get_alt_client("https://other.invalid/v1", "alt-key")
        assert first is second
        assert first is not third
        assert len(self._engine._alt_clients) == 2

    def test_single_override_falls_back_per_item(self) -> None:
        """只给 api_key 时 base 回退主配置（"只换 Key 不换端点"）。"""
        with patch.object(config, "ai_api_key", SecretStr("main-key")), patch.object(
            config, "ai_api_base", "https://main.invalid/v1"
        ):
            self._engine.get_alt_client("", "alt-key")
        assert ("https://main.invalid/v1", "alt-key") in self._engine._alt_clients


class ClientRequestDefaultsTest(unittest.TestCase):
    """客户端必须显式声明超时与重试：SDK 默认 read 超时 600s，AI 端点挂起时
    单请求拖满 10 分钟（dedup/merge 判定还在存储锁内执行，会冻结整条管道）；
    重试次数显式声明防 SDK 默认漂移静默改变行为。"""

    def setUp(self) -> None:
        from briefdesk.plugins.ai_provider import engine

        self._engine = engine
        engine._client = None
        engine._embed_client = None
        engine._alt_clients.clear()
        self.addCleanup(engine._alt_clients.clear)
        self.addCleanup(setattr, engine, "_client", None)
        self.addCleanup(setattr, engine, "_embed_client", None)

    def test_main_and_embed_clients_have_explicit_defaults(self) -> None:
        with patch.object(config, "ai_api_key", SecretStr("test-key")), patch.object(
            config, "embed_api_key", SecretStr("test-key")
        ):
            for getter in (self._engine.get_ai_client, self._engine.get_embed_client):
                client = getter()
                assert client.timeout == 120.0, getter.__name__
                assert client.max_retries == 2, getter.__name__

    def test_alt_client_has_explicit_defaults(self) -> None:
        with patch.object(config, "ai_api_key", SecretStr("main-key")), patch.object(
            config, "ai_api_base", "https://main.invalid/v1"
        ):
            client = self._engine.get_alt_client("https://alt.invalid/v1", "alt-key")
        assert client.timeout == 120.0
        assert client.max_retries == 2


class TestChatTimeoutPassThrough:
    """判官类调用（锁内执行）经 chat 端口下传单请求短超时，
    限制存储锁的最坏持有时间；不传时不得附带 timeout（用客户端默认）。"""

    async def test_chat_forwards_per_request_timeout(self):
        client, create = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ):
            await chat([{"role": "user", "content": "x"}], timeout=45.0)
        assert create.call_args.kwargs.get("timeout") == 45.0

    async def test_chat_without_timeout_omits_kwarg(self):
        client, create = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ):
            await chat([{"role": "user", "content": "x"}])
        assert "timeout" not in create.call_args.kwargs


class TestClientLifecycle:
    """teardown 关闭三类惰性客户端并复位缓存/信号量。"""

    def setup_method(self):
        from briefdesk.plugins.ai_provider import engine

        self.engine = engine
        engine._client = None
        engine._embed_client = None
        engine._alt_clients.clear()
        engine._ai_semaphore = None

    async def test_close_clients_closes_all_and_resets(self):
        engine = self.engine
        main = SimpleNamespace(close=AsyncMock())
        embed = SimpleNamespace(close=AsyncMock())
        alt = SimpleNamespace(close=AsyncMock())
        engine._client = main
        engine._embed_client = embed
        engine._alt_clients[("https://alt.invalid/v1", "k")] = alt
        engine._ai_semaphore = asyncio.Semaphore(1)

        await engine.close_clients()

        for c in (main, embed, alt):
            c.close.assert_awaited_once()
        assert engine._client is None
        assert engine._embed_client is None
        assert engine._alt_clients == {}
        assert engine._ai_semaphore is None

    async def test_close_clients_dedups_same_instance(self):
        engine = self.engine
        main = SimpleNamespace(close=AsyncMock())
        engine._client = main
        # 备用通道缓存里放了与主客户端同一对象（默认 base/key 时即如此）
        engine._alt_clients[("https://main.invalid/v1", "k")] = main

        await engine.close_clients()

        main.close.assert_awaited_once()


class TestChatRetryOverride:
    """判官类调用的 SDK 重试覆盖：with_options(max_retries=0) 走独立客户端，
    默认调用不得引入 with_options（保持既有客户端直接调用路径）。"""

    async def test_max_retries_zero_uses_with_options(self):
        client, _ = _fake_client()
        client2, create2 = _fake_client()
        client.with_options = Mock(return_value=client2)
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ):
            await chat([{"role": "user", "content": "x"}], timeout=45.0, max_retries=0)
        client.with_options.assert_called_once_with(max_retries=0)
        assert create2.await_count == 1

    async def test_default_does_not_call_with_options(self):
        client, create = _fake_client()
        client.with_options = Mock()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ):
            await chat([{"role": "user", "content": "x"}])
        client.with_options.assert_not_called()
        assert create.await_count == 1


class TestChatSemaphoreWait:
    """判官类调用的许可等待计入 timeout：锁内最坏持有 = 排队 + 请求。"""

    async def test_acquire_bounded_by_timeout(self):
        client, create = _fake_client()
        sem = asyncio.Semaphore(1)
        await sem.acquire()  # 预先占满，后续 acquire 只能等待
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ), patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_semaphore", return_value=sem
        ), pytest.raises(TimeoutError):
            await chat([{"role": "user", "content": "x"}], timeout=0.05)
        assert create.await_count == 0

    async def test_release_after_create(self):
        client, create = _fake_client()
        sem = asyncio.Semaphore(1)
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client
        ), patch(
            "briefdesk.plugins.ai_provider.engine.get_ai_semaphore", return_value=sem
        ):
            await chat([{"role": "user", "content": "x"}], timeout=5.0)
        # 许可已归还：可立即再次 acquire
        assert await asyncio.wait_for(sem.acquire(), 0.1) is True
        sem.release()
        assert create.await_count == 1


class TestRagChatModelFallback:
    """rag_chat 的 model override：留空回退 ai_model，给值则原样使用。"""

    async def test_empty_model_falls_back_to_ai_model(self):
        client, create = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_alt_client", return_value=client
        ), patch.object(config, "ai_reasoning_effort", "auto"), patch.object(
            config, "ai_model", "deepseek-v4-flash"
        ):
            await rag_chat([], temperature=0.2, max_tokens=128)

        _, kwargs = create.call_args
        assert kwargs["model"] == "deepseek-v4-flash"

    async def test_explicit_model_is_used(self):
        client, create = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_alt_client", return_value=client
        ), patch.object(config, "ai_reasoning_effort", "auto"), patch.object(
            config, "ai_model", "deepseek-v4-flash"
        ), patch.object(config, "ai_json_mode", "auto"), patch.object(
            config, "ai_api_key", SecretStr("deepseek")
        ):
            await rag_chat([], temperature=0.2, max_tokens=128, model="qwen-plus")

        _, kwargs = create.call_args
        assert kwargs["model"] == "qwen-plus"
        # qwen-plus 不在 auto 启发式内，不传 response_format
        assert "response_format" not in kwargs


class TestRagChatJsonContract:
    """RAG 问答的 JSON 输出契约：与 chat 共用 _use_json_object 判定。"""

    async def _call(
        self,
        *,
        model: str,
        json_mode: str = "auto",
        model_override: str = "",
        api_key_override: str = "",
        base_override: str = "",
    ):
        client, create = _fake_client()
        with patch(
            "briefdesk.plugins.ai_provider.engine.get_alt_client",
            return_value=client,
        ), patch.object(config, "ai_json_mode", json_mode), patch.object(
            config, "ai_model", model
        ), patch.object(config, "ai_api_key", SecretStr("deepseek")), patch.object(
            config, "ai_api_base", "https://api.deepseek.com"
        ), patch.object(config, "ai_reasoning_effort", "auto"):
            await rag_chat(
                [],
                temperature=0.2,
                max_tokens=128,
                model=model_override,
                api_key=api_key_override,
                api_base=base_override,
            )
        return create.call_args.kwargs

    async def test_auto_heuristic_passes_response_format(self):
        kwargs = await self._call(model="deepseek-v4-flash")
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_auto_non_heuristic_does_not_pass_response_format(self):
        kwargs = await self._call(model="qwen3.5")
        assert "response_format" not in kwargs

    async def test_off_disables_response_format(self):
        kwargs = await self._call(model="deepseek-v4-flash", json_mode="off")
        assert "response_format" not in kwargs

    async def test_on_forces_response_format(self):
        kwargs = await self._call(model="qwen3.5", json_mode="on")
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_model_override_hits_auto_heuristic(self):
        kwargs = await self._call(
            model="qwen3.5", model_override="deepseek-v4-flash"
        )
        assert kwargs["model"] == "deepseek-v4-flash"
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_key_override_ollama_hits_auto_heuristic(self):
        kwargs = await self._call(model="qwen3.5", api_key_override="ollama")
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_local_base_does_not_enable_auto_heuristic(self):
        kwargs = await self._call(
            model="qwen3.5", base_override="http://127.0.0.1:11434/v1"
        )
        assert "response_format" not in kwargs


class TestChatJsonObject:
    """严格 JSON 输出开关：ollama api key / deepseek-v4 模型传 response_format。"""

    async def _call(self, *, api_key: str, model: str, reasoning_effort: str = "auto"):
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_reasoning_effort", reasoning_effort
        ), patch.object(config, "ai_api_key", SecretStr(api_key)), patch.object(
            config, "ai_model", model
        ):
            await chat([], temperature=0.1, max_tokens=64)
        return create.call_args.kwargs

    async def test_ollama_api_key_passes_response_format(self):
        kwargs = await self._call(
            api_key="ollama", model="qwen2.5:7b", reasoning_effort="auto"
        )
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_ollama_with_off_still_passes(self):
        kwargs = await self._call(
            api_key="ollama", model="qwen2.5:7b", reasoning_effort="off"
        )
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["reasoning_effort"] == "none"

    async def test_deepseek_v4_flash_passes_response_format(self):
        kwargs = await self._call(
            api_key="deepseek", model="deepseek-v4-flash", reasoning_effort="auto"
        )
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_vendor_prefixed_v4_model_passes(self):
        kwargs = await self._call(
            api_key="deepseek", model="vendor/deepseek-v4-pro", reasoning_effort="auto"
        )
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_other_model_does_not_pass_response_format(self):
        kwargs = await self._call(
            api_key="deepseek", model="qwen3.5", reasoning_effort="auto"
        )
        assert "response_format" not in kwargs


class TestChatJsonModeOverride:
    """AI_JSON_MODE 显式开关：on/off 优先于启发式，auto 回退启发式。"""

    async def _call(self, *, api_key: str, model: str, json_mode: str):
        client, create = _fake_client()
        with patch("briefdesk.plugins.ai_provider.engine.get_ai_client", return_value=client), patch.object(
            config, "ai_json_mode", json_mode
        ), patch.object(config, "ai_api_key", SecretStr(api_key)), patch.object(
            config, "ai_model", model
        ):
            await chat([], temperature=0.1, max_tokens=64)
        return create.call_args.kwargs

    async def test_on_forces_json_object_for_non_heuristic_model(self):
        # qwen3.5 不在启发式内，但 on 强制开启
        kwargs = await self._call(
            api_key="deepseek", model="qwen3.5", json_mode="on"
        )
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_off_disables_json_object_for_heuristic_model(self):
        # deepseek-v4-flash 在启发式内，但 off 强制关闭
        kwargs = await self._call(
            api_key="deepseek", model="deepseek-v4-flash", json_mode="off"
        )
        assert "response_format" not in kwargs

    async def test_auto_falls_back_to_heuristic(self):
        # auto 保持原启发式行为
        kwargs = await self._call(
            api_key="deepseek", model="deepseek-v4-flash", json_mode="auto"
        )
        assert kwargs["response_format"] == {"type": "json_object"}

    async def test_auto_disables_for_non_heuristic_model(self):
        kwargs = await self._call(
            api_key="deepseek", model="qwen3.5", json_mode="auto"
        )
        assert "response_format" not in kwargs


class TestEmbedBatchCount:
    """embed_texts 每 chunk 校验返回向量数量——供应商少返即抛错，
    绝不产生错位结果（错位向量会持久化进 item_embeddings，永久污染余弦通道）。"""

    def _client(self, data):
        create = AsyncMock(return_value=SimpleNamespace(data=data))
        client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
        return client, create

    def _patches(self, client):
        return (
            patch(
                "briefdesk.plugins.ai_provider.engine.get_embed_client",
                return_value=client,
            ),
            patch.object(config, "embed_batch_size", 10),
            patch.object(config, "ai_max_concurrency", 0),
        )

    async def test_short_return_raises_value_error(self):
        # 请求 2 条实返 1 条：必须抛 ValueError（调用方已有整批回退路径）
        client, create = self._client([SimpleNamespace(index=0, embedding=[0.1])])
        p_client, p_batch, p_sem = self._patches(client)
        with p_client, p_batch, p_sem, pytest.raises(ValueError):
            await embed_texts(["a", "b"])
        assert len(create.call_args.kwargs["input"]) == 2

    async def test_full_return_keeps_input_order(self):
        # 数量一致时按 index 排序还原输入顺序（既有防御性排序不受影响）
        client, _ = self._client(
            [
                SimpleNamespace(index=1, embedding=[0.2]),
                SimpleNamespace(index=0, embedding=[0.1]),
            ]
        )
        p_client, p_batch, p_sem = self._patches(client)
        with p_client, p_batch, p_sem:
            got = await embed_texts(["a", "b"])
        assert got == [[0.1], [0.2]]

    async def test_duplicate_index_raises_value_error(self):
        # 数量相符但 index 重复（如 [0,0,1]），排序后 index 序列
        # 非 0..n-1 连续，向量仍整体错位——必须整批失败防余弦通道污染。
        client, _ = self._client(
            [
                SimpleNamespace(index=0, embedding=[0.1]),
                SimpleNamespace(index=0, embedding=[0.2]),  # 重复 index
                SimpleNamespace(index=1, embedding=[0.3]),
            ]
        )
        p_client, p_batch, p_sem = self._patches(client)
        with p_client, p_batch, p_sem, pytest.raises(ValueError):
            await embed_texts(["a", "b", "c"])


class TestEmbedAnnouncement:
    """嵌入公告联动：失败置位 embedding_unreachable、成功撤销、未配置归 disabled。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        from briefdesk import announcements

        self.announcements = announcements
        announcements.reset_announcements()
        yield
        announcements.reset_announcements()
    def _embed_client(self, *, error: Exception | None = None):
        create = AsyncMock(
            return_value=SimpleNamespace(
                data=[SimpleNamespace(index=0, embedding=[0.1])]
            )
        )
        if error is not None:
            create.side_effect = error
        return SimpleNamespace(embeddings=SimpleNamespace(create=create))

    def _patches(self, client, *, embed_base: str):
        return (
            patch(
                "briefdesk.plugins.ai_provider.engine.get_embed_client",
                return_value=client,
            ),
            patch.object(config, "embed_batch_size", 10),
            patch.object(config, "ai_max_concurrency", 0),
            patch.object(config, "embed_api_base", embed_base),
            patch.object(config, "embed_model", "bge-m3"),
        )

    async def test_failure_announces_unreachable_and_reraises(self):
        client = self._embed_client(error=RuntimeError("connection refused"))
        p = self._patches(client, embed_base="http://embed.invalid/v1")
        with p[0], p[1], p[2], p[3], p[4], pytest.raises(RuntimeError):
            await embed_texts(["a"])
        items = self.announcements.get_announcements()
        assert [x["code"] for x in items] == ["embedding_unreachable"]
        assert items[0]["level"] == "warning"
        assert "http://embed.invalid/v1" in items[0]["message"]

    async def test_success_revokes_stale_announcement(self):
        client = self._embed_client()
        p = self._patches(client, embed_base="http://embed.invalid/v1")
        await self.announcements.announce("embedding_unreachable", "warning", "stale")
        with p[0], p[1], p[2], p[3], p[4]:
            await embed_texts(["a"])
        assert self.announcements.get_announcements() == []

    async def test_failure_when_disabled_announces_disabled_not_unreachable(self):
        client = self._embed_client(error=RuntimeError("boom"))
        p = self._patches(client, embed_base="")
        with p[0], p[1], p[2], p[3], p[4], pytest.raises(RuntimeError):
            await embed_texts(["a"])
        assert [x["code"] for x in self.announcements.get_announcements()] == ["embedding_disabled"]


class TestPluginSetupAnnouncement:
    """ai_provider setup：按嵌入配置置位/撤销 embedding_disabled 公告。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        from briefdesk import announcements

        self.announcements = announcements
        announcements.reset_announcements()
        yield
        announcements.reset_announcements()
    async def _setup_plugin(self, *, embed_base: str):
        from briefdesk.plugin.base import PluginContext
        from briefdesk.plugins.ai_provider.plugin import AiProviderPlugin

        plugin = AiProviderPlugin()
        try:
            with patch.object(config, "embed_api_base", embed_base):
                await plugin.setup(
                    PluginContext(
                        config=config,
                        publish_event=AsyncMock(),
                        subscribe_event=lambda *a, **k: None,
                        register_source=lambda *a, **k: None,
                        register_stage=lambda *a, **k: None,
                    )
                )
        except BaseException:
            await plugin.teardown()
            raise
        return plugin

    async def test_setup_without_embed_announces_disabled(self):
        plugin = await self._setup_plugin(embed_base="")
        try:
            assert [x["code"] for x in self.announcements.get_announcements()] == ["embedding_disabled"]
        finally:
            await plugin.teardown()

    async def test_setup_with_embed_does_not_announce_disabled(self):
        plugin = await self._setup_plugin(embed_base="http://embed.invalid/v1")
        try:
            assert self.announcements.get_announcements() == []
        finally:
            await plugin.teardown()


if __name__ == "__main__":
    unittest.main()
