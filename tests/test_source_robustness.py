"""消息源健壮性修复测试：翻页穷尽、SSE 读超时、注册拒绝不记忆化、事件去重等。

覆盖：
- qqflow fetch_sessions 大 limit（会话发现截断坑，对齐 weflow-legacy 同接口）
- 两源 SSE 读超时（config 字段 + 客户端 Timeout 构造）
- qqflow ensure_ready 被拒态不记忆化（下轮重试引导注册）
- 两源回查链路 _LOOKUP_LIMIT=200 且显式 retry_on_empty=False
- weflow-legacy SSE (event, rawid) FIFO 去重缓存
- 两源 stop()/aclose() 冲刷批缓冲并等待 in-flight 批任务收尾
- qqflow sync/ping 心跳不计入消息统计
- qqflow SSE 地址 URL.join 防拼接坏、weflow-legacy 错误体安全解码

全部用内存构造（mock 方法/假回调），不触碰网络与文件系统。
"""

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import qqflow_sdk

from briefdesk.config import config
from briefdesk.plugins.qqflow.client import (
    QqFlowAccountMismatchError,
    QqFlowClient,
    QqFlowNotReadyError,
)
from briefdesk.plugins.qqflow.config import QqFlowSettings
from briefdesk.plugins.qqflow.sse import QqFlowSseClient
from briefdesk.plugins.weflow.client import (
    WeFlowAccountMismatchError,
    WeFlowClient,
)
from briefdesk.plugins.weflow.config import WeFlowSettings
from briefdesk.plugins.weflow.sse import WeFlowSseClient
from briefdesk.plugins.weflow_legacy.client import WeFlowLegacyClient
from briefdesk.plugins.weflow_legacy.config import WeFlowLegacySettings
from briefdesk.plugins.weflow_legacy.sse import WeFlowLegacySseClient
from briefdesk.sources_base import (
    MAX_SSE_BUFFER_BYTES,
    BatchBuffer,
    DrainableListenerMixin,
    SourceError,
)


def _wf_event(rawid: str = "r1", content: str = "今天下午三点开会讨论") -> dict:
    """构造可通过 weflow-legacy pre_filter 的 SSE 事件（非图片、内容 >= 5 字）。"""
    return {
        "event": "message.new",
        "sessionType": "group",
        "sessionId": "12345@chatroom",
        "rawid": rawid,
        "sourceName": "张三",
        "groupName": "测试群",
        "content": content,
        "timestamp": 1760000123,
    }


def _qq_message_new_event(rawid: str = "r1") -> dict:
    """构造可通过 qqflow pre_filter 的 message.new 事件。"""
    return {
        "event": "message.new",
        "sessionId": "10001",
        "sessionType": "group",
        "groupName": "测试群",
        "rawid": rawid,
        "sourceName": "张三",
        "content": "今天下午三点开会讨论",
        "timestamp": 1760000123,
    }


class TestQqFlowFetchSessionsLimit:
    """fetch_sessions 必须按大页大小翻页取尽，否则被上游默认 100 截断。

    page_size=10000 = 上游 limit 硬上限：典型规模一个请求即取尽（与旧
    「显式大 limit」实现请求数相同）；旧上游若忽略 offset，共享「本页无
    新增」防御停在 10000 条——零回退。
    """

    async def test_fetch_sessions_pages_with_max_page_size(self):
        """断言落在真实请求上：首页带 limit=10000 与 offset=0。

        翻页与终止条件由 SDK 负责（该面没有 hasMore，以空页终止），因此这里
        只钉「请求形状」——它正是「被上游默认 100 截断」那个坑的入口。
        """
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200, json={"success": True, "count": 0, "sessions": []}
            )

        client = TestRegisterConflictHttp._client_with(handler)
        await client.fetch_sessions()
        assert str(seen[0].url).split("?")[0].endswith("/api/v1/sessions")
        assert seen[0].url.params["limit"] == "10000"
        assert seen[0].url.params["offset"] == "0"


class SseReadTimeoutTest(unittest.TestCase):
    """两源 SSE 读超时：config 字段默认值 + 客户端 Timeout 构造。

    默认值断言与进程环境隔离：patch.dict 下 pop 两个 READ_TIMEOUT 环境变量
    并以 `_env_file=None` 跳过 .env，只验证字段默认值；客户端级换算改为
    显式传参验证（不隐式依赖进程环境/.env 的当前值）。
    """

    def test_weflow_legacy_config_default(self):
        # weflow-legacy 上游无心跳：只能靠 5 分钟兜住半开连接
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEFLOW_LEGACY_SSE_READ_TIMEOUT_MS", None)
            os.environ.pop("QQFLOW_SSE_READ_TIMEOUT_MS", None)
            settings = WeFlowLegacySettings(_env_file=None)
        assert settings.sse_read_timeout_ms == 300000

    def test_weflow_config_default_matches_heartbeat(self):
        """weflow-server 每 25s 发 ping → 60s（≈2.4 周期），与 qqflow 同口径。

        这里曾经是 300000：从无心跳的 weflow-legacy 抄来的默认值，在有心跳
        的 weflow 上等于白等 4 分半才发现连接已死。
        """
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEFLOW_SSE_READ_TIMEOUT_MS", None)
            settings = WeFlowSettings(_env_file=None)
        assert settings.sse_read_timeout_ms == 60000

    def test_qqflow_config_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WEFLOW_LEGACY_SSE_READ_TIMEOUT_MS", None)
            os.environ.pop("QQFLOW_SSE_READ_TIMEOUT_MS", None)
            settings = QqFlowSettings(_env_file=None)
        assert settings.sse_read_timeout_ms == 60000

    def test_weflow_client_builds_timeout_with_read(self):
        client = WeFlowLegacyClient(
            "http://127.0.0.1:5031", "tok", sse_read_timeout_ms=300000
        )
        t = client.sse_timeout()
        assert t.read == 300.0
        assert t.connect == 10.0
        assert t.write is None
        assert t.pool is None

    def test_weflow_client_explicit_override(self):
        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok", sse_read_timeout_ms=1500)
        assert client.sse_timeout().read == 1.5

    def test_qqflow_client_builds_timeout_with_read(self):
        client = QqFlowClient(
            "http://127.0.0.1:5032",
            "tok",
            qq="1",
            key="k",
            sse_read_timeout_ms=60000,
        )
        t = client.sse_timeout()
        assert t.read == 60.0
        assert t.connect == 10.0
        assert t.write is None
        assert t.pool is None


class EnsureReadyRejectedStateTest(unittest.IsolatedAsyncioTestCase):
    """ensure_ready 注册被拒（invalid_key 等）不得记忆化，下轮须重试。"""

    def _make_client(
        self,
        state: str,
        calls: list,
        phase: str = "unregistered",
        accounts: list | None = None,
    ):
        client = QqFlowClient(
            "http://127.0.0.1:5032", "tok", qq="123", key="bad-key"
        )

        async def fake_health():
            # 标量形状：/health 只给一个 account 阶段，不再列账号。
            return {"status": "starting", "version": "0.5.0", "account": phase}

        async def fake_register(qq, key, db_path):
            calls.append(state)
            return state

        async def fake_accounts():
            # error 阶段会走根因诊断；不打桩就会真发一次 HTTP 请求。
            return accounts or []

        client.fetch_health = fake_health  # type: ignore[method-assign]
        client.register_account = fake_register  # type: ignore[method-assign]
        client.fetch_accounts = fake_accounts  # type: ignore[method-assign]
        return client

    async def test_rejected_state_is_not_memoized(self):
        calls: list = []
        client = self._make_client("invalid_key", calls)
        await client.ensure_ready()
        await client.ensure_ready()
        assert len(calls) == 2, "被拒后必须再次尝试引导注册"

    async def test_benign_state_is_memoized(self):
        calls: list = []
        client = self._make_client("accepted", calls)
        await client.ensure_ready()
        await client.ensure_ready()
        assert len(calls) == 1, "良性状态应记忆化避免重复注册"

    async def test_account_conflict_propagates_from_register(self):
        """注册回 account_conflict：冒泡为账号不符，且不记忆化。

        取代旧的「不记忆化后正常返回」用例 —— 静默返回会让 poller 继续跑，
        而服务端绑的是别人的账号，继续跑就是在入库他人消息。

        注意这里只测**传播**：真正的抛出点在 register_account 内部
        （HTTP 层用例见 RegisterConflictHttpTest），本用例的桩自己抛。
        """
        calls: list = []
        client = self._make_client("account_conflict", calls)

        async def conflicting_register(qq, key, db_path):
            calls.append("account_conflict")
            raise QqFlowAccountMismatchError("服务端已绑定 999，本地配置为 123")

        client.register_account = conflicting_register  # type: ignore[method-assign]
        with pytest.raises(QqFlowAccountMismatchError):
            await client.ensure_ready()
        assert not client._ready_checked, "账号不符不得记忆化"
        with pytest.raises(QqFlowAccountMismatchError):
            await client.ensure_ready()
        assert len(calls) == 2, "未记忆化 → 下轮仍会重试（改配置后可自愈）"

    async def test_mismatch_error_is_not_a_not_ready_error(self):
        """最关键的防回归：账号不符**不能**被当成瞬态未就绪。

        QqFlowNotReadyError 会被 poller/runtime 静默跳过本轮（如 qqflow poller 的
        `except QqFlowNotReadyError` 分支），若不符错误继承了它，这个修复就完全失效
        —— 用户看不到 lastError，他人消息继续静默入库。
        """
        assert issubclass(QqFlowAccountMismatchError, SourceError)
        assert not issubclass(QqFlowAccountMismatchError, QqFlowNotReadyError), "不符是稳态故障，必须冒泡，不能走瞬态静默跳过的路径"

    async def test_indexing_phase_skips_registration(self):
        """服务端已在建索引：跳过注册并记忆化。

        回归防护：这条优化此前从未生效 —— 代码拿**注册结果**的词表
        (accepted/in_progress/...) 去比对 /health 的账号状态
        (awaiting_key/indexing/...)，两套枚举不相交，分支恒为假，
        于是索引期内每一轮 poll 都会重复注册一次。
        """
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="indexing",
            accounts=[{"qq": "123", "state": "indexing"}],
        )
        await client.ensure_ready()
        await client.ensure_ready()
        assert len(calls) == 0, "索引期不应发起注册"

    async def test_ready_phase_skips_registration(self):
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="ready",
            accounts=[{"qq": "123", "state": "ready"}],
        )
        await client.ensure_ready()
        assert len(calls) == 0, "已就绪不应发起注册"

    async def test_error_phase_retries_registration(self):
        """error 阶段仍要注册：服务端的 error 不释放绑定，但同一账号可重试恢复。"""
        calls: list = []
        client = self._make_client("accepted", calls, phase="error")
        await client.ensure_ready()
        assert len(calls) == 1, "error 阶段应尝试重新注册以恢复"

    async def test_error_phase_logs_root_cause_from_detail_endpoint(self):
        """error 阶段：/health 只给标量，根因须从需鉴权的明细接口捞出并告警。

        与 weflow 客户端同形（test_weflow_contract 有对应用例）：没有这一条，
        用户只能看到业务接口持续 503，看不到「密钥错误」这类真正的原因。
        """
        calls: list = []
        detail = [{"qq": "123", "state": "error", "error": "密钥校验失败"}]
        client = self._make_client(
            "accepted", calls, phase="error", accounts=detail
        )
        with self.assertLogs("briefdesk.plugins.qqflow.client", "WARNING") as logs:
            await client.ensure_ready()
        assert any("密钥校验失败" in m for m in logs.output)
        assert any("123" in m for m in logs.output)
        assert len(calls) == 1, "诊断不得挡住注册重试"

    async def test_detail_endpoint_failure_does_not_block_registration(self):
        """明细接口不可用（鉴权/网络）：仅降级为 debug，注册照常发起。"""
        calls: list = []
        client = self._make_client("accepted", calls, phase="error")

        async def boom():
            raise RuntimeError("401")

        client.fetch_accounts = boom  # type: ignore[method-assign]
        await client.ensure_ready()
        assert len(calls) == 1, "诊断失败不得挡住注册重试"

    # ── 身份闸门：/health 的标量阶段不含身份，短路前必须比对账号 ──

    async def test_ready_phase_with_foreign_account_raises(self):
        """服务端 ready 但绑的是别人的账号：抛错，不短路、不注册、不记忆化。

        这是本组用例的核心 —— 修复前 phase=="ready" 直接记忆化返回，poller
        随后就开始把他人的消息当自己的入库，全程无任何告警。
        """
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="ready",
            accounts=[{"qq": "999", "state": "ready"}],
        )
        with pytest.raises(QqFlowAccountMismatchError) as cm:
            await client.ensure_ready()
        assert "999" in str(cm.value)
        assert "123" in str(cm.value), "错误消息要同时给出本地配置值"
        assert len(calls) == 0, "快路已确认不符，不该再浪费一次注册"
        assert not client._ready_checked

    async def test_indexing_phase_with_foreign_account_raises(self):
        """indexing 阶段同样要比对身份（别人的账号正在建索引）。"""
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="indexing",
            accounts=[{"qq": "999", "state": "indexing"}],
        )
        with pytest.raises(QqFlowAccountMismatchError):
            await client.ensure_ready()
        assert len(calls) == 0

    async def test_error_phase_with_foreign_account_raises(self):
        """error 阶段也要比对：上游的 error 不释放绑定，占用仍然成立。"""
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="error",
            accounts=[{"qq": "999", "state": "error", "error": "密钥校验失败"}],
        )
        with pytest.raises(QqFlowAccountMismatchError):
            await client.ensure_ready()
        assert len(calls) == 0, "别人的账号出错不该由我们去重试注册"

    async def test_ready_phase_with_own_account_skips_registration(self):
        """绑的就是自有账号：行为与修复前一致（短路 + 记忆化）。"""
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="ready",
            accounts=[{"qq": "123", "state": "ready"}],
        )
        await client.ensure_ready()
        await client.ensure_ready()
        assert len(calls) == 0
        assert client._ready_checked

    async def test_awaiting_key_entry_is_not_treated_as_bound(self):
        """只有 awaiting_key 条目 = 无人绑定：不得据此判定不符。

        weflow 的明细会把启动扫描发现但未注册的账号也列进来；qqflow 侧同样
        按「排除 awaiting_key」判定，避免把扫描结果误当成占用方。
        """
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="ready",
            accounts=[{"qq": "999", "state": "awaiting_key"}],
        )
        await client.ensure_ready()  # 不抛
        assert len(calls) == 1, "无法确认身份 → 交给注册守卫定夺"

    async def test_detail_unavailable_falls_through_to_register(self):
        """明细端点取不到（401/抖动）：不硬失败，退化为由注册结果判定身份。"""
        calls: list = []
        client = self._make_client("accepted", calls, phase="ready")

        async def boom():
            raise RuntimeError("401")

        client.fetch_accounts = boom  # type: ignore[method-assign]
        with self.assertLogs("briefdesk.plugins.qqflow.client", "WARNING") as logs:
            await client.ensure_ready()
        assert len(calls) == 1, "兜底层必须仍然发起注册"
        assert any("账号明细不可用" in m for m in logs.output)

    async def test_version_logged_once_per_change(self):
        """/health 的 version 记入 _logged_version 并只在变化时打印。

        它有第二个用途：fetch_all_pages 的「上游可能不支持 offset」告警要靠
        upstream_version 补版本号（sources_base.py），而 qqflow 的两处调用
        此前都没传 —— 最需要版本号定位的场景反而拿不到。与 weflow 客户端同形。
        """
        calls: list = []
        client = self._make_client(
            "accepted",
            calls,
            phase="ready",
            accounts=[{"qq": "123", "state": "ready"}],
        )

        with self.assertLogs("briefdesk.plugins.qqflow.client", "INFO") as cm:
            await client.ensure_ready()
        assert client._logged_version == "0.5.0"
        version_lines = [ln for ln in cm.output if "qqflow-server 版本" in ln]
        assert len(version_lines) == 1, f"版本应恰好打印一行: {cm.output}"
        assert "0.5.0" in version_lines[0]

        # 同版本重检（force 绕过记忆化）不重复打印
        with self.assertNoLogs("briefdesk.plugins.qqflow.client", "INFO"):
            await client.ensure_ready(force=True)
        assert client._logged_version == "0.5.0"


class TestRegisterConflictHttp:
    """register_account 就地抛账号不符 —— 在 HTTP 层验证（不打桩该方法）。

    必须走 MockTransport：EnsureReadyRejectedStateTest 的 _make_client 会把
    register_account 整体换成假实现，那条路径上永远碰不到方法内部的 raise。
    """

    @staticmethod
    def _client_with(handler) -> QqFlowClient:
        """把插件的 vendor SDK 客户端接到 MockTransport 上。

        HTTP 现在由 SDK 承载（插件不再自持 REST 客户端），注入点是 SDK 内部的
        httpx 客户端——那正是发出真实请求的一层；断言因此落在真实请求形状上。
        """
        client = QqFlowClient(
            "http://127.0.0.1:5032", "tok", qq="123", key="k" * 16
        )
        sdk = qqflow_sdk.Client("http://127.0.0.1:5032", "tok", timeout=30.0)
        sdk._http = httpx.AsyncClient(
            base_url="http://127.0.0.1:5032",
            transport=httpx.MockTransport(handler),
        )
        client._sdk = sdk
        return client

    async def test_register_conflict_raises_with_occupied_by(self):
        """account_conflict 响应 → 抛不符，且把占用方写进消息（便于排障）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "state": "account_conflict",
                    "occupied_by": "999",
                    "occupied_status": "ready",
                },
            )

        client = self._client_with(handler)
        try:
            with pytest.raises(QqFlowAccountMismatchError) as cm:
                await client.register_account("123", "k" * 16, "")
            assert "999" in str(cm.value)
            assert "123" in str(cm.value)
        finally:
            await client.close()

    async def test_benign_state_still_returned_plainly(self):
        """良性态返回值形状不变（只加抛出，不改签名）。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"state": "accepted"})

        client = self._client_with(handler)
        try:
            assert await client.register_account("123", "k" * 16, "") == "accepted"
        finally:
            await client.close()

    async def test_http_error_is_not_reported_as_mismatch(self):
        """非 2xx 仍是 RuntimeError —— 不得与账号不符混为一谈。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"error": "invalid key length"})

        client = self._client_with(handler)
        try:
            with pytest.raises(RuntimeError) as cm:
                await client.register_account("123", "bad", "")
            assert not isinstance(cm.value, QqFlowAccountMismatchError)
        finally:
            await client.close()


class TestLookupLimit:
    """回查链路 limit 提升为 _LOOKUP_LIMIT=200 且显式关闭空结果重试。"""

    async def test_weflow_lookup_uses_limit_and_no_retry(self):
        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        captured: dict = {}

        async def fake_fetch(talker, start_ts, limit=500, offset=0, media=False,
                             retry_on_empty=True):
            captured["limit"] = limit
            captured["retry_on_empty"] = retry_on_empty
            return {"messages": []}

        client.fetch_messages = fake_fetch  # type: ignore[method-assign]
        result = await client._lookup_message("wxid_x", "raw1", 1760000123, False)
        assert result is None
        assert captured["limit"] == 200
        assert captured["retry_on_empty"] is False

    async def test_qqflow_lookup_uses_limit(self):
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k")
        captured: dict = {}

        async def fake_fetch(talker, start=None, limit=500, offset=0):
            captured["limit"] = limit
            return {"messages": []}

        client.fetch_messages = fake_fetch  # type: ignore[method-assign]
        result = await client.lookup_message("u_x", "42", 1760000123)
        assert result is None
        assert captured["limit"] == 200


class TestWeflowSseDedup:
    """weflow-legacy 监听器按 (event, rawid) 去重：同一事件重投只消费一次。"""

    async def test_duplicate_event_consumed_once(self):
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        listener = WeFlowLegacySseClient(
            WeFlowLegacyClient("http://127.0.0.1:5031", "tok"), on_batch,
            settings=WeFlowLegacySettings(),
        )
        ev = _wf_event()
        with patch.object(config, "realtime_burst_debounce_seconds", 0):
            await listener._handle_event(ev)
            await listener._handle_event(ev)
        await asyncio.sleep(0)  # 让 fire-and-forget 的批刷新任务跑完
        assert len(received) == 1, "重复投递的事件只允许进管道一次"
        assert listener._stats_deduped == 1

    async def test_distinct_events_both_consumed(self):
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        listener = WeFlowLegacySseClient(
            WeFlowLegacyClient("http://127.0.0.1:5031", "tok"), on_batch,
            settings=WeFlowLegacySettings(),
        )
        with patch.object(config, "realtime_burst_debounce_seconds", 0):
            await listener._handle_event(_wf_event(rawid="a"))
            await listener._handle_event(_wf_event(rawid="b"))
        await asyncio.sleep(0)
        assert len(received) == 2


class QqFlowEmptySenderKeptTest(unittest.TestCase):
    """qqflow 空发送者不再入口丢弃（与 weflow/legacy
    统一）：归一化阶段回退 sender_name="未知"。"""

    def test_pre_filter_sse_keeps_empty_sender(self):
        from briefdesk.plugins.qqflow.normalize import pre_filter_sse

        ev = {
            "event": "message.new",
            "rawid": "r9",
            "sourceName": "",
            "content": "这条内容长度满足过滤阈值",
        }
        assert pre_filter_sse(ev)


class TestLegacyMessagesNotFound:
    """legacy fetch_messages 暴露 not_found_ok：404 → 空信封
    （对齐 weflow/qqflow 的脏会话容错），轮询路径传 True。"""

    async def test_not_found_ok_returns_empty_envelope_and_propagates(self):
        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        get_mock = AsyncMock(return_value=None)
        with patch.object(client, "_get", get_mock):
            resp = await client.fetch_messages("g1", None, not_found_ok=True)
        assert resp == {"messages": [], "hasMore": False}
        assert get_mock.call_args.kwargs.get("not_found_ok")

    async def test_retry_on_empty_404_with_not_found_ok_returns_none(self):
        """retry_on_empty 的重试分支遇 404 且 not_found_ok=True
        应降级返回 None（与主路径同口径），而非 raise 令整会话失败。"""

        class _Empty:
            status_code = 200
            is_success = True
            text = ""
            url = httpx.URL("http://127.0.0.1:5031/api/v1/messages")

            def json(self) -> dict:
                return {"messages": []}

        class _NotFound:
            status_code = 404
            is_success = False
            text = "not found"
            url = httpx.URL("http://127.0.0.1:5031/api/v1/messages")

            def json(self) -> dict:
                return {}

        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        # 首次返回空 messages（触发重试），重试返回 404
        with patch(
            "briefdesk.plugins.weflow_legacy.client.with_connect_retry",
            AsyncMock(side_effect=[_Empty(), _NotFound()]),
        ):
            resp = await client._get(
                "/api/v1/messages",
                retry_on_empty=True,
                not_found_ok=True,
                params={"talker": "g1"},
            )
        assert resp is None, "重试遇 404 且 not_found_ok=True 应降级 None"


class TestSseConnectLoopSurvivesGenericError:
    """_connect_loop 对非取消异常必须自愈：带栈记日志后退避重连。

    此前只捕 CancelledError，畸形事件（如 data 帧为合法 JSON 但非对象时
    event.get 抛 AttributeError）会穿透 _listen 终结监听任务——实时通道
    静默死亡且永不重连。三源同构，逐一回归。
    """

    async def _assert_survives(self, listener) -> None:
        calls = {"n": 0}

        async def fake_listen():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("模拟畸形事件引发的异常")
            raise asyncio.CancelledError()

        listener._running = True
        listener._listen = fake_listen
        await listener._connect_loop()
        assert calls["n"] == 2, "首次异常后退避重连，第二次取消才退出"
        assert listener._reconnect_attempt == 1

    async def test_weflow_connect_loop_survives(self):
        listener = WeFlowSseClient(
            Mock(),
            lambda batch: None,
            settings=WeFlowSettings(sse_reconnect_initial_ms=1, sse_reconnect_max_ms=2),
        )
        await self._assert_survives(listener)

    async def test_weflow_legacy_connect_loop_survives(self):
        listener = WeFlowLegacySseClient(
            Mock(),
            lambda batch: None,
            settings=WeFlowLegacySettings(
                sse_reconnect_initial_ms=1, sse_reconnect_max_ms=2
            ),
        )
        await self._assert_survives(listener)

    async def test_qqflow_connect_loop_survives(self):
        listener = QqFlowSseClient(
            Mock(),
            lambda batch: None,
            settings=QqFlowSettings(sse_reconnect_initial_ms=1, sse_reconnect_max_ms=2),
        )
        await self._assert_survives(listener)


class SseConnectLoopMismatchBackoffTest(unittest.IsolatedAsyncioTestCase):
    """账号不符走 _connect_loop 专属长退避，不走通用指数退避。

    mismatch 是配置/运营问题（server 已绑定其他账号），指数退避的快速重试
    只会每轮重复 /health+/accounts 并刷 ERROR 栈。专属分支固定长退避、
    WARNING 无栈、不递增重连计数；运营侧解除绑定后下一轮自动自愈。
    两源同构，逐一回归。
    """

    async def _assert_mismatch_backoff(
        self, listener, exc_cls, logger_name, expected_delay
    ) -> None:
        calls = {"n": 0}

        async def fake_listen():
            calls["n"] += 1
            if calls["n"] == 1:
                raise exc_cls("server 已绑定其他账号 999")
            raise asyncio.CancelledError()

        real_sleep = asyncio.sleep
        sleeps: list[float] = []

        async def fake_sleep(delay):
            sleeps.append(delay)
            await real_sleep(0)

        listener._running = True
        listener._listen = fake_listen
        with (
            patch("asyncio.sleep", new=fake_sleep),
            self.assertLogs(logger_name, level="WARNING") as captured,
        ):
            await listener._connect_loop()
        assert calls["n"] == 2, "mismatch 长退避后重连，第二次取消才退出"
        assert sleeps == [expected_delay], "固定长退避一次，其后不得再叠加普通重连退避"
        assert listener._reconnect_attempt == 0, "不递增网络抖动退避计数"
        assert any("账号不符" in ln for ln in captured.output), captured.output
        assert [ln for ln in captured.output if ln.startswith("ERROR")] == [], "mismatch 是主动中止，不得刷 ERROR 栈"

    async def test_weflow_mismatch_uses_long_backoff(self):
        from briefdesk.plugins.weflow import sse as weflow_sse

        listener = WeFlowSseClient(
            Mock(),
            lambda batch: None,
            settings=WeFlowSettings(),
        )
        await self._assert_mismatch_backoff(
            listener,
            WeFlowAccountMismatchError,
            "briefdesk.plugins.weflow.sse",
            weflow_sse._MISMATCH_RETRY_SECONDS,
        )

    async def test_qqflow_mismatch_uses_long_backoff(self):
        from briefdesk.plugins.qqflow import sse as qqflow_sse

        listener = QqFlowSseClient(
            Mock(),
            lambda batch: None,
            settings=QqFlowSettings(),
        )
        await self._assert_mismatch_backoff(
            listener,
            QqFlowAccountMismatchError,
            "briefdesk.plugins.qqflow.sse",
            qqflow_sse._MISMATCH_RETRY_SECONDS,
        )


class TestStopDrainsBuffer:
    """stop() 后冲刷批缓冲残余消息，aclose() 等待 in-flight 收尾。"""

    async def test_stop_flushes_buffered_message(self):
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        listener = WeFlowLegacySseClient(client, on_batch, settings=WeFlowLegacySettings())
        with patch.object(config, "realtime_batch_max_count", 5):
            await listener._handle_event(_wf_event())  # 攒在缓冲区不触发刷新
        assert len(received) == 0
        listener.stop()
        await listener.aclose()
        assert len(received) == 1, "停止时缓冲区内消息必须被冲刷"

    async def test_aclose_waits_inflight_flush(self):
        received: list = []
        release = asyncio.Event()

        async def slow_on_batch(batch):
            await release.wait()
            received.extend(batch)

        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        listener = WeFlowLegacySseClient(client, slow_on_batch, settings=WeFlowLegacySettings())
        with patch.object(config, "realtime_burst_debounce_seconds", 0):
            await listener._handle_event(_wf_event())  # 即时模式 max_count=1 → in-flight
        assert len(received) == 0
        listener.stop()
        release.set()
        await listener.aclose()
        assert len(received) == 1, "aclose 必须等待 in-flight 批处理收尾"

    async def test_qqflow_stop_flushes_buffered_message(self):
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k")
        listener = QqFlowSseClient(client, on_batch, settings=QqFlowSettings())
        with patch.object(config, "realtime_batch_max_count", 5):
            await listener._handle_event(_qq_message_new_event())
        assert len(received) == 0
        listener.stop()
        await listener.aclose()
        assert len(received) == 1


class TestDrainTaskReset:
    """二次生命周期（stop→start→stop）必须产生新的收尾冲刷任务。

    drain 任务完成后仍是非 None 的已完成 Task；start() 开头不复位会让
    第二次 stop() 静默跳过收尾冲刷。
    """

    async def test_mixin_reset_allows_second_drain(self):
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        class _MixinHost(DrainableListenerMixin):
            def __init__(self):
                self._batch_buffer = BatchBuffer(on_batch)

        host = _MixinHost()
        host._start_final_drain()
        drain1 = host._drain_task
        assert drain1 is not None
        await host.aclose()
        assert drain1.done()
        host._reset_final_drain()  # start() 开头的复位义务
        assert host._drain_task is None
        host._start_final_drain()
        drain2 = host._drain_task
        assert drain2 is not None, "复位后必须能创建第二个 drain 任务"
        assert drain1 is not drain2
        await host.aclose()

    async def test_three_sources_start_resets_drain_task(self):
        """三源 SSE 的 start() 均履行复位义务：两轮生命周期各含残余防抖消息与在途批，
        stop→aclose→start→stop→aclose 均产生新的 drain 任务且全部消息送达、桶与票据清空。"""
        from briefdesk.types import InternalMessage

        def _make_sample(src: str, mid: str) -> InternalMessage:
            return InternalMessage(
                msg_id=mid,
                content="二次启停防抖排空测试消息",
                sender_name="甲",
                sender_id="u1",
                session_id="g1",
                group_name="测试群",
                timestamp=1000,
                source=src,
            )

        weflow_client = Mock()
        weflow_client.name = "weflow"
        received_by_source: dict[str, list[str]] = {
            "weflow-legacy": [],
            "qqflow": [],
            "weflow": [],
        }
        inflight_gate = asyncio.Event()

        def _make_cb(src: str):
            async def _cb(batch):
                if any(m.msg_id.startswith("inflight_") for m in batch):
                    await inflight_gate.wait()
                received_by_source[src].extend(m.msg_id for m in batch)

            return _cb

        listeners = [
            ("weflow-legacy", WeFlowLegacySseClient(
                WeFlowLegacyClient("http://127.0.0.1:5031", "tok"),
                _make_cb("weflow-legacy"),
                settings=WeFlowLegacySettings(),
            )),
            ("qqflow", QqFlowSseClient(
                QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k"),
                _make_cb("qqflow"),
                settings=QqFlowSettings(),
            )),
            ("weflow", WeFlowSseClient(
                weflow_client,
                _make_cb("weflow"),
                settings=WeFlowSettings(),
            )),
        ]
        for name, listener in listeners:
            inflight_gate.clear()
            with (
                patch.object(listener, "_connect_loop", new=AsyncMock()),
                patch.object(listener, "_stats_loop", new=AsyncMock()),
                patch.object(config, "realtime_burst_debounce_seconds", 25),
            ):
                # 第一轮生命周期：塞入在途批（换人即刷）+ 残余防抖桶消息
                listener._batch_buffer.add(_make_sample(name, "inflight_1"))
                listener._batch_buffer.add(
                    InternalMessage(
                        msg_id="pending_1",
                        content="第一轮残余防抖消息",
                        sender_name="乙",
                        sender_id="u2",
                        session_id="g1",
                        group_name="测试群",
                        timestamp=1001,
                        source=name,
                    )
                )
                listener.stop()
                drain1 = listener._drain_task
                assert drain1 is not None
                inflight_gate.set()
                await listener.aclose()
                assert drain1.done()
                assert received_by_source[name] == ["inflight_1", "pending_1"]
                assert listener._batch_buffer.pending_messages == []
                assert listener._batch_buffer._buckets == {}
                assert listener._batch_buffer._flush_tails == {}

                # 第二轮生命周期：重启后再次塞入在途批 + 残余防抖桶消息并完整排空
                inflight_gate.clear()
                listener.start()
                assert listener._drain_task is None, "start() 应复位 drain 任务引用"
                listener._batch_buffer.add(_make_sample(name, "inflight_2"))
                listener._batch_buffer.add(
                    InternalMessage(
                        msg_id="pending_2",
                        content="第二轮残余防抖消息",
                        sender_name="乙",
                        sender_id="u2",
                        session_id="g1",
                        group_name="测试群",
                        timestamp=1002,
                        source=name,
                    )
                )
                listener.stop()
                drain2 = listener._drain_task
                assert drain2 is not None, "第二次 stop 必须启动新的 drain"
                assert drain1 is not drain2
                inflight_gate.set()
                await listener.aclose()
                assert received_by_source[name] == [
                    "inflight_1",
                    "pending_1",
                    "inflight_2",
                    "pending_2",
                ]
                assert listener._batch_buffer.pending_messages == []
                assert listener._batch_buffer._buckets == {}
                assert listener._batch_buffer._flush_tails == {}


class TestQqFlowControlEventStats:
    """sync/ping 心跳不计入事件数与预过滤丢弃数。"""

    async def test_sync_and_ping_not_counted_as_events(self):
        """ping 喂的是手工构造帧：上游保活为注释行 `:ping`，而
        client.stream_events 只解析 `data: ` 行，故心跳当前永不成为事件。
        这里守的是「上游改用 data 帧时不污染统计」这条前瞻契约（与 weflow
        监听器同形，见 test_weflow_contract.ControlEventStatsTest）。
        """
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k")
        client.lookup_message = AsyncMock(return_value=None)  # type: ignore[method-assign]
        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        listener = QqFlowSseClient(client, on_batch, settings=QqFlowSettings())
        sync_ev = {
            "event": "sync", "sessionId": "", "sessionType": "",
            "rawid": "", "content": "", "timestamp": 1,
        }
        await listener._handle_event(sync_ev)
        await listener._handle_event({"event": "ping"})
        assert listener._stats_events == 0
        assert listener._stats_filtered == 0

        with patch.object(config, "realtime_burst_debounce_seconds", 0):
            await listener._handle_event(_qq_message_new_event())
        await asyncio.sleep(0)
        assert listener._stats_events == 1
        assert len(received) == 1


class EndpointUrlPrefixTest(unittest.TestCase):
    """三源 SSE/媒体按 base_url 路径前缀拼接（与 REST 相对
    路径合并同源），保留 base 自带查询串。

    base_url 契约：服务根地址或反代子路径前缀，不得携带查询串、不得填
    完整端点路径。补注：带查询串的 base 下 REST 相对路径合并仍产出坏 URL
    （httpx 既有行为），由文档约束兜住，不在此修复范围。
    """

    def test_root_base_plain_path(self):
        # 无前缀 base：三源端点语义一致（共享助手 build_endpoint_url 保证）
        assert QqFlowClient("http://h:5032", "tok")._push_url() == "http://h:5032/api/v1/push/messages"
        assert WeFlowClient("http://h:5033", "tok")._push_url() == "http://h:5033/api/v1/push/messages"
        assert WeFlowLegacyClient("http://h:5031", "tok")._push_url() == "http://h:5031/api/v1/push/messages"

    def test_prefix_base_preserved_on_sse_and_media(self):
        client = QqFlowClient("http://h:5032/prefix", "tok")
        assert client._push_url() == "http://h:5032/prefix/api/v1/push/messages"
        assert client._build_media_url("abc123") == "http://h:5032/prefix/api/v1/media/abc123"

    def test_prefix_base_weflow_and_legacy(self):
        wf = WeFlowClient("http://h:5033/wf", "tok")
        assert wf._push_url() == "http://h:5033/wf/api/v1/push/messages"
        assert wf._build_media_url("chat@room/images/abc.jpg") == "http://h:5033/wf/api/v1/media/chat@room/images/abc.jpg"
        legacy = WeFlowLegacyClient("http://h:5031/wfl", "tok")
        assert legacy._push_url() == "http://h:5031/wfl/api/v1/push/messages"
        assert legacy._build_media_url("/api/v1/media/a.jpg") == "http://h:5031/wfl/api/v1/media/a.jpg"

    def test_query_on_base_preserved_not_absorbed(self):
        # base 自带查询串 → 原样保留（legacy SSE token-in-query 形态无害）；
        # API 路径不被拼进查询串
        client = QqFlowClient("http://h:5032?x=1", "tok")
        assert client._push_url() == "http://h:5032/api/v1/push/messages?x=1"
        assert client._build_media_url("abc123") == "http://h:5032/api/v1/media/abc123?x=1"


class TestWeflowErrorBodySafeDecode:
    """非 UTF-8 错误体不应让 UnicodeDecodeError 掩盖原始 API 错误。"""

    async def test_non_utf8_error_body_raises_runtime_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, content=b"\xff\xfe\xff binary")

        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        client._client = httpx.AsyncClient(
            base_url="http://127.0.0.1:5031", transport=httpx.MockTransport(handler)
        )
        with pytest.raises(RuntimeError):
            await client._get("/api/v1/contacts")


class _RecordingListener:
    """最小 RealtimeListener 形状：记录 stop/aclose 调用顺序（供关停顺序断言）。"""

    def __init__(self, events: list):
        self._events = events

    def start(self) -> None:
        return None

    def stop(self) -> None:
        self._events.append("stop")

    async def aclose(self) -> None:
        self._events.append("aclose")

    def invalidate_session_cache(self) -> None:
        return None


class TestRuntimeCloseOrdering:
    """runtime.close()：stop → await listener.aclose → client.close。"""

    async def test_weflow_close_ordering_and_idempotent(self):
        from briefdesk.plugins.weflow_legacy.runtime import WeFlowLegacySource

        events: list = []
        source = WeFlowLegacySource(base_url="http://127.0.0.1:5031", api_token="tok")
        closed = {"done": False}

        async def recording_close():  # 镜像真实 client.close 的幂等守卫
            if closed["done"]:
                return
            closed["done"] = True
            events.append("client_closed")

        source.client.close = recording_close  # type: ignore[method-assign]
        source.listener = _RecordingListener(events)
        await source.close()
        assert events == ["stop", "aclose", "client_closed"]
        assert source.listener is None
        await source.close()  # 幂等：第二次 close 无副作用
        assert events == ["stop", "aclose", "client_closed"]

    async def test_qqflow_close_ordering_and_idempotent(self):
        from briefdesk.plugins.qqflow.runtime import QqFlowSource

        events: list = []
        source = QqFlowSource(base_url="http://127.0.0.1:5032", api_token="tok")
        closed = {"done": False}

        async def recording_close():  # 镜像真实 client.close 的幂等守卫
            if closed["done"]:
                return
            closed["done"] = True
            events.append("client_closed")

        source.client.close = recording_close  # type: ignore[method-assign]
        source.listener = _RecordingListener(events)
        await source.close()
        assert events == ["stop", "aclose", "client_closed"]
        assert source.listener is None
        await source.close()
        assert events == ["stop", "aclose", "client_closed"]

    async def test_weflow_close_flushes_pending_batch_before_returning(self):
        """真实监听器接线：close 返回前必须完成缓冲消息冲刷（先于 client.close）。"""
        from briefdesk.plugins.weflow_legacy.runtime import WeFlowLegacySource

        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        source = WeFlowLegacySource(base_url="http://127.0.0.1:5031", api_token="tok")
        source.start(on_batch)
        with patch.object(config, "realtime_batch_max_count", 5):
            await source.listener._handle_event(_wf_event())  # 攒在缓冲区
        assert len(received) == 0
        await source.close()
        assert len(received) == 1, "close 返回前缓冲区内消息必须已冲刷交付"

    async def test_qqflow_close_flushes_pending_batch_before_returning(self):
        from briefdesk.plugins.qqflow.runtime import QqFlowSource

        received: list = []

        async def on_batch(batch):
            received.extend(batch)

        source = QqFlowSource(base_url="http://127.0.0.1:5032", api_token="tok")
        source.start(on_batch)
        with patch.object(config, "realtime_batch_max_count", 5), patch.object(
            config, "ignore_self", False
        ):
            await source.listener._handle_event(_qq_message_new_event())
        assert len(received) == 0
        await source.close()
        assert len(received) == 1




class SseRawidGuardTest(unittest.TestCase):
    """message.new 缺 rawid 的就地拦截。

    rawid/serverId 是 msg_id 与 processed 标记的根基：缺失消息放行只会在
    去重键 ("message.new","") 碰撞与回填间反复投递，必须在 pre_filter 拦下。"""

    def test_weflow_message_new_without_rawid_dropped(self):
        from briefdesk.plugins.weflow_legacy.normalize import pre_filter_sse

        ev = {"event": "message.new", "content": "正常内容长度超过五字"}
        assert not pre_filter_sse(ev)

    def test_weflow_with_rawid_still_passes_shape(self):
        from briefdesk.plugins.weflow_legacy.normalize import pre_filter_sse

        ev = {"event": "message.new", "rawid": "r1", "content": "正常内容长度超过五字"}
        assert pre_filter_sse(ev)

    def test_qqflow_message_new_without_rawid_dropped(self):
        from briefdesk.plugins.qqflow.normalize import pre_filter_sse

        ev = {"event": "message.new", "sourceName": "张三", "content": "这条内容长度肯定满足过滤阈值"}
        assert not pre_filter_sse(ev)

    def test_qqflow_with_rawid_still_passes_shape(self):
        from briefdesk.plugins.qqflow.normalize import pre_filter_sse

        ev = {
            "event": "message.new",
            "rawid": "r1",
            "sourceName": "张三",
            "content": "这条内容长度肯定满足过滤阈值",
        }
        assert pre_filter_sse(ev)


class TestSseSelfHealMismatch:
    """SSE 自愈检查遇账号不符时必须冒泡中止本轮监听。

    这里跑的是 stream_events 真身：它自建 AsyncClient，故按 MockTransport 注入
    一个假的构造器，才能覆盖到「HTTP 200 之后」那段自愈逻辑。
    """

    async def _collect(self, client: QqFlowClient) -> list:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"event":"message_new","rawid":"r1"}\n\n',
            )

        # 真身要提前抓住：patch 之后 httpx.AsyncClient 这个名字就是替身，
        # 在工厂里再引用它会无限递归。
        real_cls = httpx.AsyncClient

        with patch(
            "briefdesk.plugins.qqflow.client.httpx.AsyncClient",
            lambda **_kw: real_cls(transport=httpx.MockTransport(handler)),
        ):
            return [event async for event in client.stream_events()]

    async def test_mismatch_aborts_stream_instead_of_warning(self):
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="123", key="k" * 16)
        client.ensure_ready = AsyncMock(  # type: ignore[method-assign]
            side_effect=QqFlowAccountMismatchError("已绑定另一个账号 999")
        )
        with pytest.raises(QqFlowAccountMismatchError):
            await self._collect(client)
        # raise 绕过 stream_events 尾部收尾，状态必须已前置落 offline
        assert client.connection_status == "offline"

    async def test_other_self_heal_failure_still_swallowed(self):
        """反向断言：普通自愈失败仍降级为 WARNING，不得连坐掐断实时流。"""
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="123", key="k" * 16)
        client.ensure_ready = AsyncMock(  # type: ignore[method-assign]
            side_effect=QqFlowNotReadyError("索引中")
        )
        events = await self._collect(client)
        assert [e.get("rawid") for e in events] == ["r1"]


if __name__ == "__main__":
    unittest.main()


class SseBufferCapTest(unittest.IsolatedAsyncioTestCase):
    """（预防性）：畸形无换行流令缓冲超限 → 记 WARNING、生成器
    结束（交给既有重连退避），不无限膨胀。三源同构，参数化覆盖。"""

    async def _collect(self, module_name, client, ensure_ready=None):
        def handler(request: httpx.Request) -> httpx.Response:
            huge = "x" * (MAX_SSE_BUFFER_BYTES + 64)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                text='data: {"event":"message_new","rawid":"r1"}\n\n' + huge,
            )

        real_cls = httpx.AsyncClient
        patch_target = f"briefdesk.plugins.{module_name}.client.httpx.AsyncClient"
        if ensure_ready is not None:
            client.ensure_ready = AsyncMock()  # type: ignore[method-assign]
        with patch(
            patch_target,
            lambda **_kw: real_cls(transport=httpx.MockTransport(handler)),
        ):
            return [event async for event in client.stream_events()]

    async def test_oversized_line_ends_stream_with_warning(self):
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k" * 16)
        with self.assertLogs("briefdesk.plugins.qqflow.client", level="WARNING"):
            events = await self._collect("qqflow", client, ensure_ready=True)
        # 超限前的合法事件已产出，随后流被掐断（不再有后续事件、生成器结束）
        assert [e.get("rawid") for e in events] == ["r1"]

    async def test_weflow_and_legacy_share_cap_semantics(self):
        wf = WeFlowClient("http://127.0.0.1:5033", "tok", wxid="wx")
        legacy = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        for module_name, logger_name, client in (
            ("weflow", "briefdesk.plugins.weflow.client", wf),
            (
                "weflow_legacy",
                "briefdesk.plugins.weflow_legacy.client",
                legacy,
            ),
        ):
            with self.subTest(source=module_name):
                with self.assertLogs(logger_name, level="WARNING"):
                    events = await self._collect(module_name, client)
                # 超限前的合法事件照常产出，随后流被掐断
                assert [e.get("rawid") for e in events] == ["r1"]


class SseLineSeparatorRegressionTest(unittest.IsolatedAsyncioTestCase):
    """data 行内的 U+2028 不得拆断事件（三源共用 iter_sse_data_events）。

    httpx 的 aiter_lines 走 str.splitlines 语义（U+0085/U+2028/U+2029 均当换行），
    上游 serde_json 不转义非 ASCII——真库复现：两条事件只收到一条。
    """

    async def _collect(self, module_name, client, ensure_ready=None):
        def handler(request: httpx.Request) -> httpx.Response:
            frames = "".join(
                "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
                for payload in (
                    {"event": "message.new", "rawid": "r1", "content": "a\u2028b"},
                    {"event": "message.new", "rawid": "r2", "content": "c"},
                )
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=frames.encode("utf-8"),
            )

        real_cls = httpx.AsyncClient
        patch_target = f"briefdesk.plugins.{module_name}.client.httpx.AsyncClient"
        if ensure_ready is not None:
            client.ensure_ready = AsyncMock()  # type: ignore[method-assign]
        with patch(
            patch_target,
            lambda **_kw: real_cls(transport=httpx.MockTransport(handler)),
        ):
            return [event async for event in client.stream_events()]

    async def test_weflow_keeps_event_with_line_separator(self):
        client = WeFlowClient("http://127.0.0.1:5033", "tok", wxid="wx")
        events = await self._collect("weflow", client)
        self.assertEqual([e["rawid"] for e in events], ["r1", "r2"])

    async def test_legacy_keeps_event_with_line_separator(self):
        client = WeFlowLegacyClient("http://127.0.0.1:5031", "tok")
        events = await self._collect("weflow_legacy", client)
        self.assertEqual([e["rawid"] for e in events], ["r1", "r2"])

    async def test_qqflow_keeps_event_with_line_separator(self):
        client = QqFlowClient("http://127.0.0.1:5032", "tok", qq="1", key="k" * 16)
        events = await self._collect("qqflow", client, ensure_ready=True)
        self.assertEqual([e["rawid"] for e in events], ["r1", "r2"])
