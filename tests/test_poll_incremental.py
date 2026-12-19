"""增量轮询测试（按会话水位完整版）。

覆盖：
- weflow-legacy：window_start_by_session 传入 → 各会话 start 参数透传、多页翻页至
  hasMore=False、窗口下界含边界（createTime == start 保留）、超窗口消息过滤；
  无窗口表/会话缺省 → 回退 BACKFILL_HOURS；-1 全量优先于窗口
- qqflow：window_start_by_session 传入 → start=窗口下界、早停与边界过滤
- poll_cycle._compute_session_windows：会话水位 / 未处理消息按会话钉窗 /
  回填起点 / overlap 组合计算（互不影响）
"""

import logging
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite
import pytest

from briefdesk.config import config
from briefdesk.db import (
    get_oldest_unprocessed_by_session,
    get_session_last_polls,
    init_schema,
    mark_message_processed,
    update_session_last_polls,
)
from briefdesk.plugins.qqflow.client import (
    QqFlowAccountMismatchError,
    QqFlowNotReadyError,
)
from briefdesk.plugins.qqflow.poller import poll as qq_poll
from briefdesk.plugins.weflow.poller import _PAGE_LIMIT as WF_PAGE_LIMIT
from briefdesk.plugins.weflow.poller import poll as wf_poll
from briefdesk.plugins.weflow_legacy.poller import _PAGE_LIMIT as WFL_PAGE_LIMIT
from briefdesk.plugins.weflow_legacy.poller import poll as we_poll
from briefdesk.poll_cycle import _compute_session_windows, run_poll_cycle
from briefdesk.types import PollResult, SessionInfo

_DAY = 86400


def _weflow_msg(msg_id: str, ts: int) -> dict:
    return {
        "serverId": msg_id,
        "localType": 1,
        "createTime": ts,
        "senderUsername": "u",
        "content": "hello world",
    }


def _qqflow_msg(msg_id: int, ts: int) -> dict:
    return {
        "localId": msg_id,
        "localType": 0,
        "createTime": ts,
        "senderUsername": "u",
        "content": "hello world",
    }


class _WeFlowLegacyClient:
    """按条数 offset 切页的假客户端（500 条/页，hasMore 语义与真实 API 一致）。"""

    name = "weflow-legacy"

    def __init__(self, messages: list[dict]):
        self._messages = messages
        self.calls: list[tuple[str, int | None, int, bool]] = []

    async def fetch_contacts(self) -> dict[str, str]:
        return {"u": "用户"}

    async def fetch_sessions(self) -> list[dict]:
        return [{"id": "g1", "name": "项目群", "type": "group"}]

    async def fetch_messages(
        self, talker: str, start_ts: int | None, limit: int = 500, offset: int = 0,
        media: bool = False, not_found_ok: bool = False,
        retry_on_empty: bool = True,
    ) -> dict:
        self.calls.append((talker, start_ts, offset, media))
        page = self._messages[offset : offset + limit]
        return {
            "messages": page,
            "hasMore": offset + len(page) < len(self._messages),
        }

    async def fetch_group_members(self, chatroom_id: str) -> dict[str, str]:
        return {"u": "用户"}


class _QqFlowClient:
    name = "qqflow"
    self_uid = ""  # IGNORE_SELF 自消息判定（fail-open，不启用）

    def __init__(self, messages: list[dict]):
        self._messages = messages
        self.calls: list[tuple[int | None, int]] = []

    async def ensure_ready(self) -> None:
        pass

    async def fetch_contacts(self) -> dict[str, str]:
        return {"u": "用户"}

    async def fetch_sessions(self) -> list[dict]:
        return [{"username": "g1", "displayName": "项目群", "type": 2}]

    async def fetch_messages(
        self,
        talker: str,
        start: int | None = None,
        limit: int = 500,
        offset: int = 0,
        not_found_ok: bool = False,
    ) -> dict:
        self.calls.append((start, offset))
        page = self._messages[offset : offset + limit]
        return {
            "messages": page,
            "hasMore": offset + len(page) < len(self._messages),
        }


class _WeFlowClient:
    """weflow(new) poller 桩：最小消息形状（serverId/createTime/localType）。"""

    name = "weflow"

    def __init__(self, messages: list[dict]):
        self._messages = messages
        self.calls: list[int] = []

    async def ensure_ready(self) -> None:
        pass

    async def fetch_contacts(self) -> dict[str, str]:
        return {}

    async def fetch_sessions(self) -> list[dict]:
        return [{"id": "g1", "name": "项目群", "type": "group"}]

    async def fetch_messages(
        self, talker: str, start_ts: int | None, limit: int = 500,
        offset: int = 0, media: bool = False, not_found_ok: bool = False,
    ) -> dict:
        self.calls.append(offset)
        page = self._messages[offset : offset + limit]
        return {
            "messages": page,
            "hasMore": offset + len(page) < len(self._messages),
        }


def _weflow_new_msg(msg_id: str, ts: int) -> dict:
    return {"serverId": msg_id, "localType": 1, "createTime": ts, "content": "x"}


def _weflow_article_msg(msg_id: str, ts: int, titles: list[str]) -> dict:
    """公众号文章卡片（appmsg XML，multi-item 拆条形态）。"""
    items = "".join(
        f"<item><title><![CDATA[{t}]]></title>"
        f"<url><![CDATA[https://example.com/a/{i}]]></url></item>"
        for i, t in enumerate(titles, start=1)
    )
    raw = f"<msg><appmsg>{items}</appmsg></msg>"
    return {
        "serverId": msg_id,
        "localType": 21474836529,
        "createTime": ts,
        "rawContent": raw,
        "content": raw,
    }


async def _no_processed(ids):
    return set()


def _enabled(source: str, *session_ids: str) -> list[SessionInfo]:
    return [
        SessionInfo(source=source, session_id=sid, name=sid, is_group=True)
        for sid in session_ids
    ]


class TestWeFlowIncremental:
    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        # 固定 BACKFILL_HOURS：增量窗口测试不依赖 .env 配置（本地 .env 可能为 -1 全量）
        self._hours = config.backfill_hours
        config.backfill_hours = 24
        yield
        config.backfill_hours = self._hours
    async def test_incremental_window_passes_start_and_pages_to_end(self):
        now = int(time.time())
        window = now - _DAY
        # 500 条窗口内 + 1 条恰好窗口下界 + 1 条超窗口 → 502 条共两页
        messages = [_weflow_msg(f"m{i}", now - i * 10) for i in range(500)]
        messages.append(_weflow_msg("edge", window))  # createTime == start：含边界保留
        messages.append(_weflow_msg("old", window - 1))  # 超窗口：过滤
        client = _WeFlowLegacyClient(messages)

        result = await we_poll(
            client,
            _enabled("weflow-legacy", "g1"),
            _no_processed,
            window_start_by_session={"g1": window},
        )

        # start 参数透传为该会话窗口下界；翻页直至 hasMore=False（无 500 条硬顶）
        assert client.calls[0][1] == window
        assert [c[2] for c in client.calls] == [0, 500]
        assert all(c[3] for c in client.calls)  # media=True 保持
        ids = {m.msg_id for m in result.messages}
        assert "edge" in ids, "窗口下界含边界：createTime == start 应保留"
        assert "old" not in ids, "超窗口消息应被过滤"
        assert len(ids) == 501

    async def test_incremental_respects_processed(self):
        now = int(time.time())
        window = now - 3600
        messages = [_weflow_msg("m1", now - 10), _weflow_msg("m2", now - 20)]
        client = _WeFlowLegacyClient(messages)

        async def processed(ids):
            return {"m1"}

        result = await we_poll(
            client,
            _enabled("weflow-legacy", "g1"),
            processed,
            window_start_by_session={"g1": window},
        )

        assert [m.msg_id for m in result.messages] == ["m2"]

    async def test_session_missing_from_windows_falls_back_to_backfill(self):
        # 会话缺省（无水位/新启用）→ 回退 BACKFILL_HOURS 窗口（启用即回填）
        original = config.backfill_hours
        config.backfill_hours = 24
        try:
            now = int(time.time())
            client = _WeFlowLegacyClient([_weflow_msg("m1", now - 10)])

            await we_poll(
                client,
                _enabled("weflow-legacy", "g1"),
                _no_processed,
                window_start_by_session={"other_session": now - 3600},
            )

            start_ts = client.calls[0][1]
            assert start_ts is not None
            assert abs(start_ts - (now - 24 * 3600)) <= 5
        finally:
            config.backfill_hours = original

    async def test_no_window_map_falls_back_to_backfill(self):
        original = config.backfill_hours
        config.backfill_hours = 24
        try:
            now = int(time.time())
            messages = [_weflow_msg("m1", now - 10)]
            client = _WeFlowLegacyClient(messages)

            await we_poll(client, _enabled("weflow-legacy", "g1"), _no_processed)

            start_ts = client.calls[0][1]
            assert start_ts is not None
            assert abs(start_ts - (now - 24 * 3600)) <= 5
        finally:
            config.backfill_hours = original

    async def test_none_window_value_falls_back_to_backfill(self):
        # 会话窗口值为 None（无水位/重新启用）→ 回退 BACKFILL_HOURS（启用即回填）
        original = config.backfill_hours
        config.backfill_hours = 24
        try:
            now = int(time.time())
            client = _WeFlowLegacyClient([_weflow_msg("m1", now - 10)])

            await we_poll(
                client,
                _enabled("weflow-legacy", "g1"),
                _no_processed,
                window_start_by_session={"g1": None},
            )

            start_ts = client.calls[0][1]
            assert start_ts is not None
            assert abs(start_ts - (now - 24 * 3600)) <= 5
        finally:
            config.backfill_hours = original

    async def test_pull_all_wins_over_window(self):
        original = config.backfill_hours
        config.backfill_hours = -1
        try:
            now = int(time.time())
            client = _WeFlowLegacyClient([_weflow_msg("m1", now - 10)])

            await we_poll(
                client,
                _enabled("weflow-legacy", "g1"),
                _no_processed,
                window_start_by_session={"g1": now - 3600},
            )

            assert client.calls[0][1] is None, "全量模式 start 不传"
        finally:
            config.backfill_hours = original


class TestWeFlowArticleSingleQuery:
    """文章卡片的已处理查询必须并入首轮批量查询。

    候选阶段的拆条 id（{serverId}_{i}）已随 msg_ids 批量查出
    （processed_set），不得对同一批拆条发起第二次 is_processed。
    """

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        self._hours = config.backfill_hours
        config.backfill_hours = 24
        yield
        config.backfill_hours = self._hours
    async def _poll_article(
        self, processed_ids: list[str]
    ) -> tuple[PollResult, list[list[str]]]:
        now = int(time.time())
        calls: list[list[str]] = []

        async def tracking_processed(ids):
            calls.append(list(ids))
            return set(processed_ids) & set(ids)

        client = _WeFlowClient(
            [_weflow_article_msg("m1", now, ["文章一", "文章二"])]
        )
        result = await wf_poll(
            client,  # type: ignore[arg-type]
            _enabled("weflow", "g1"),
            tracking_processed,
            window_start_by_session={"g1": now - _DAY},
        )
        return result, calls

    async def test_article_card_queried_once(self):
        """含文章卡片的单会话轮询：is_processed 仅批量调用一次，且拆条 id
        已包含在首轮查询里。"""
        _, calls = await self._poll_article([])
        assert len(calls) == 1, f"is_processed 应只批量查询一次，实际: {calls}"
        assert "m1" in calls[0]
        assert "m1_1" in calls[0]
        assert "m1_2" in calls[0]

    async def test_fully_processed_article_skipped(self):
        """拆条全部已处理（含卡片本体）→ 计已处理，不产出新消息。"""
        result, calls = await self._poll_article(["m1", "m1_1", "m1_2"])
        assert len(calls) == 1
        assert [m.msg_id for m in result.messages] == []

    async def test_partially_processed_article_keeps_candidate(self):
        """部分拆条已处理 → 卡片保留为候选（已处理拆条由 pipeline 入口过滤）。"""
        result, calls = await self._poll_article(["m1_1"])
        assert len(calls) == 1
        ids = [m.msg_id for m in result.messages]
        assert "m1_2" in ids, "未处理的拆条应作为新消息产出"


class TestQqFlowIncremental:
    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        # 固定 BACKFILL_HOURS：增量窗口测试不依赖 .env 配置（本地 .env 可能为 -1 全量）
        self._hours = config.backfill_hours
        config.backfill_hours = 24
        yield
        config.backfill_hours = self._hours
    async def test_incremental_window_passes_start_and_filters_old(self):
        now = int(time.time())
        window = now - _DAY
        messages = [
            _qqflow_msg(1, now),
            _qqflow_msg(2, window),  # 恰好窗口下界：保留
            _qqflow_msg(3, window - 1),  # 超窗口：早停过滤
        ]
        client = _QqFlowClient(messages)

        result = await qq_poll(
            client,
            _enabled("qqflow", "g1"),
            _no_processed,
            window_start_by_session={"g1": window},
        )

        assert client.calls[0][0] == window
        ids = {m.msg_id for m in result.messages}
        assert ids == {"1", "2"}

    async def test_no_watermark_falls_back_to_backfill_hours(self):
        original = config.backfill_hours
        config.backfill_hours = 24
        try:
            now = int(time.time())
            client = _QqFlowClient([_qqflow_msg(1, now - 10)])

            await qq_poll(client, _enabled("qqflow", "g1"), _no_processed)

            start = client.calls[0][0]
            assert start is not None
            assert abs(start - (now - 24 * 3600)) <= 5
        finally:
            config.backfill_hours = original


class _QqScriptedClient:
    """按脚本逐页返回的假客户端（可造跨页重复与「短页 + hasMore=true」）。"""

    name = "qqflow"
    self_uid = ""

    def __init__(self, pages: list[dict]):
        self._pages = pages
        self.calls: list[tuple[int | None, int]] = []

    async def ensure_ready(self) -> None:
        pass

    async def fetch_contacts(self) -> dict[str, str]:
        return {"u": "用户"}

    async def fetch_sessions(self) -> list[dict]:
        return [{"username": "g1", "displayName": "项目群", "type": 2}]

    async def fetch_messages(
        self,
        talker: str,
        start: int | None = None,
        limit: int = 500,
        offset: int = 0,
        not_found_ok: bool = False,
    ) -> dict:
        self.calls.append((start, offset))
        idx = len(self.calls) - 1
        if idx < len(self._pages):
            return self._pages[idx]
        return {"messages": [], "hasMore": False}


class _LegacyScriptedClient:
    """weflow-legacy 版按脚本逐页返回的假客户端（可造跨页重复）。"""

    name = "weflow-legacy"

    def __init__(self, pages: list[dict]):
        self._pages = pages
        self.calls: list[int] = []

    async def fetch_contacts(self) -> dict[str, str]:
        return {"u": "用户"}

    async def fetch_sessions(self) -> list[dict]:
        return [{"id": "g1", "name": "项目群", "type": "group"}]

    async def fetch_messages(
        self, talker: str, start_ts: int | None, limit: int = 500,
        offset: int = 0, media: bool = False, not_found_ok: bool = False,
        retry_on_empty: bool = True,
    ) -> dict:
        self.calls.append(offset)
        idx = len(self.calls) - 1
        if idx < len(self._pages):
            return self._pages[idx]
        return {"messages": [], "hasMore": False}

    async def fetch_group_members(self, chatroom_id: str) -> dict[str, str]:
        return {"u": "用户"}


class QqFlowPagingGuardTest(unittest.IsolatedAsyncioTestCase):
    """qqflow 翻页两道守卫，与 weflow / weflow-legacy poller 同形。

    两者成因同一个：offset 分页期间上游插入新消息导致页窗漂移。
    """

    def setUp(self):
        self._hours = config.backfill_hours
        config.backfill_hours = 24

    def tearDown(self):
        config.backfill_hours = self._hours

    async def test_cross_page_duplicate_enters_pipeline_once(self):
        """同一 localId 跨页重复 → 只保留先到者。

        没有这道守卫，重复条目会各自过一遍 AI 分类（白烧 token）并在写库时
        撞 raw 唯一键。
        """
        now = int(time.time())
        client = _QqScriptedClient(
            [
                {"messages": [_qqflow_msg(1, now), _qqflow_msg(2, now)], "hasMore": True},
                # 第 2 页与第 1 页重叠 1 条（offset 漂移）
                {"messages": [_qqflow_msg(2, now), _qqflow_msg(3, now)], "hasMore": False},
            ]
        )

        result = await qq_poll(
            client,
            _enabled("qqflow", "g1"),
            _no_processed,
            window_start_by_session={"g1": now - _DAY},
        )

        ids = [m.msg_id for m in result.messages]
        assert len(ids) == len(set(ids)), f"无重复: {ids}"
        assert set(ids) == {"1", "2", "3"}

    async def test_short_page_with_has_more_does_not_skip_rows(self):
        """上游回短页却仍报 hasMore=true → offset 按实际条数步进，不跳行。

        定长步进（offset = page * 500）会把第 2 页定位到 500，短页后面那批
        行就永久取不到了。
        """
        now = int(time.time())
        client = _QqScriptedClient(
            [
                {"messages": [_qqflow_msg(1, now)], "hasMore": True},  # 短页
                {"messages": [_qqflow_msg(2, now)], "hasMore": False},
            ]
        )

        result = await qq_poll(
            client,
            _enabled("qqflow", "g1"),
            _no_processed,
            window_start_by_session={"g1": now - _DAY},
        )

        assert [o for _, o in client.calls] == [0, 1], "按实际条数步进"
        assert {m.msg_id for m in result.messages} == {"1", "2"}

    async def test_session_line_carries_filtered_count(self):
        """每会话 INFO 行带「过滤」计数：区分「预滤掉了」与「本来就没有」。"""
        now = int(time.time())
        client = _QqScriptedClient(
            [
                {
                    "messages": [
                        _qqflow_msg(1, now),
                        {**_qqflow_msg(2, now), "content": "好的"},  # 纯寒暄短句 → 预滤
                    ],
                    "hasMore": False,
                }
            ]
        )

        with self.assertLogs("briefdesk.plugins.qqflow.poller", level="INFO") as logs:
            await qq_poll(
                client,
                _enabled("qqflow", "g1"),
                _no_processed,
                window_start_by_session={"g1": now - _DAY},
            )

        assert any("1 过滤" in m for m in logs.output), f"会话行应带过滤计数: {logs.output}"
        # 汇总行的括号收在末尾，不能是 "...1.2s), 自己 4" 那种断裂形状
        summary = [m for m in logs.output if "poll 完成" in m]
        assert summary
        assert summary[0].endswith(")"), summary[0]


class TestSessionWindowComputation:
    """_compute_session_windows：会话水位 / 未处理消息按会话钉窗 / 回填起点。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await init_schema(self.db)
        self._db_patch = patch("briefdesk.db.get_db", new=AsyncMock(return_value=self.db))
        self._db_patch.start()
        self._overlap = config.poll_overlap_seconds
        self._hours = config.backfill_hours
        config.poll_overlap_seconds = 300
        config.backfill_hours = 24
        # 建两个启用会话
        for sid in ("g1", "g2"):
            await self.db.execute(
                "INSERT INTO sessions (source, session_id, name, is_group, enabled) "
                "VALUES ('weflow-legacy', ?, ?, 1, 1)",
                (sid, sid),
            )
        await self.db.commit()
        yield
        self._db_patch.stop()
        config.poll_overlap_seconds = self._overlap
        config.backfill_hours = self._hours
        await self.db.close()
    async def _seed_raw(self, session_id: str, msg_id: str, ts: int) -> None:
        await self.db.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, "
            "sender_id, sender_name, content, timestamp) "
            "VALUES ('weflow-legacy', ?, ?, '群', 'u', 'n', 'x', ?)",
            (msg_id, session_id, ts),
        )
        await self.db.commit()

    def _enabled(self) -> list[SessionInfo]:
        return _enabled("weflow-legacy", "g1", "g2")

    async def test_no_state_all_sessions_backfill(self):
        # 无水位会话 → 值 None（源按 BACKFILL_HOURS 回填）
        windows = await _compute_session_windows("weflow-legacy", self._enabled())
        assert windows == {"g1": None, "g2": None}

    async def test_watermark_minus_overlap_per_session(self):
        now = int(time.time())
        await update_session_last_polls("weflow-legacy", [("g1", now - _DAY), ("g2", now - 7200)])
        windows = await _compute_session_windows("weflow-legacy", self._enabled())
        assert windows["g1"] == now - _DAY - 300
        assert windows["g2"] == now - 7200 - 300

    async def test_unprocessed_pins_only_its_own_session(self):
        # g1 有更旧的未处理消息 → 仅 g1 窗口被钉住；g2 水位不受影响
        now = int(time.time())
        await update_session_last_polls("weflow-legacy", [("g1", now - 3600), ("g2", now - 3600)])
        await self._seed_raw("g1", "f1", now - 7200)
        windows = await _compute_session_windows("weflow-legacy", self._enabled())
        assert windows["g1"] == now - 7200 - 300, "有未处理消息的会话以其最久远未处理消息为下界"
        assert windows["g2"] == now - 3600 - 300, "完整处理后的会话水位不受影响"

    async def test_unprocessed_resolved_stops_pinning(self):
        now = int(time.time())
        await update_session_last_polls("weflow-legacy", [("g1", now - 3600)])
        await self._seed_raw("g1", "f1", now - 7200)
        await mark_message_processed("weflow-legacy", "f1", "x")
        windows = await _compute_session_windows("weflow-legacy", self._enabled())
        assert windows["g1"] == now - 3600 - 300

    async def test_pull_all_returns_none(self):
        config.backfill_hours = -1
        assert await _compute_session_windows("weflow-legacy", self._enabled()) is None

    async def test_empty_enabled_returns_empty_dict(self):
        assert await _compute_session_windows("weflow-legacy", []) == {}

    async def test_db_functions_roundtrip(self):
        now = int(time.time())
        assert await get_session_last_polls("weflow-legacy", ["g1", "g2"]) == {"g1": None, "g2": None}
        await update_session_last_polls("weflow-legacy", [("g1", now)])
        assert await get_session_last_polls("weflow-legacy", ["g1", "g2"]) == {"g1": now, "g2": None}
        await self._seed_raw("g1", "f1", now - 100)
        assert await get_oldest_unprocessed_by_session("weflow-legacy") == {"g1": now - 100}


class TestPollCycleWatermark:
    """run_poll_cycle 仅在管道正常完成时推进会话水位；
    管道早退（无启用类别/阶段缺失）时跳过推进，防消息永久丢失。"""

    def _source(self) -> Mock:
        source = Mock()
        source.name = "weflow-legacy"
        source.client = Mock()
        source.fetch_history = AsyncMock(
            return_value=SimpleNamespace(
                contacts=[],
                sessions=[],
                messages=[_weflow_msg("m1", 100)],
                failed_sessions=set(),
            )
        )
        return source

    async def _run(self, pipeline_ok: bool):
        source = self._source()
        with patch(
            "briefdesk.poll_cycle.get_enabled_sessions",
            new=AsyncMock(
                return_value=[
                    {
                        "source": "weflow-legacy",
                        "session_id": "g1",
                        "name": "g",
                        "is_group": 1,
                        "is_official": 0,
                    }
                ]
            ),
        ), patch(
            "briefdesk.poll_cycle._compute_session_windows",
            new=AsyncMock(return_value={"g1": 0}),
        ), patch(
            "briefdesk.poll_cycle.process_all_batches",
            new=AsyncMock(return_value=pipeline_ok),
        ), patch(
            "briefdesk.poll_cycle.update_session_last_polls",
            new=AsyncMock(),
        ) as upd:
            await run_poll_cycle(source)
        return upd

    async def test_early_return_skips_watermark(self):
        upd = await self._run(pipeline_ok=False)
        upd.assert_not_awaited()  # 早退：不推进水位

    async def test_success_advances_watermark(self):
        upd = await self._run(pipeline_ok=True)
        upd.assert_awaited_once()  # 正常完成：推进水位


class TestPollCyclePartialFailure:
    """源侧静默跳过的会话（PollResult.failed_sessions）不推进水位。

    qqflow 索引期 503 等瞬态失败若照常推进会话水位，被跳会话窗口内的消息
    既未落 raw 也未标 processed，钉窗机制看不到它们 → 永久漏拉。
    """

    async def _run(self, failed_sessions):
        source = Mock()
        source.name = "qqflow"
        source.client = Mock()
        source.fetch_history = AsyncMock(
            return_value=SimpleNamespace(
                contacts=[],
                sessions=[],
                messages=[_weflow_msg("m1", 100)],
                failed_sessions=failed_sessions,
            )
        )
        with patch(
            "briefdesk.poll_cycle.get_enabled_sessions",
            new=AsyncMock(
                return_value=[
                    {
                        "source": "qqflow",
                        "session_id": sid,
                        "name": sid,
                        "is_group": 1,
                        "is_official": 0,
                    }
                    for sid in ("g1", "g2")
                ]
            ),
        ), patch(
            "briefdesk.poll_cycle._compute_session_windows",
            new=AsyncMock(return_value={"g1": 0, "g2": 0}),
        ), patch(
            "briefdesk.poll_cycle.process_all_batches",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.poll_cycle.update_session_last_polls",
            new=AsyncMock(),
        ) as upd:
            await run_poll_cycle(source)
        return upd

    async def test_partial_failed_advances_only_success(self):
        # g2 拉取失败（如索引期 503 静默跳过）→ 仅 g1 推进水位
        upd = await self._run({"g2"})
        upd.assert_awaited_once()
        advanced = [sid for sid, _ts in upd.await_args.args[1]]
        assert advanced == ["g1"], "仅成功拉取的会话推进水位"

    async def test_all_failed_skips_watermark(self):
        # 全部启用会话失败 → 完全不调用 update_session_last_polls
        upd = await self._run({"g1", "g2"})
        upd.assert_not_awaited()


class TestQqFlowNotReadyFailure:
    """qqflow poller 在 503 静默跳过时把对应会话记入 failed_sessions。"""

    async def test_discovery_notready_marks_all_enabled_failed(self):
        # 发现阶段 503 早退：全部传入的启用会话视为未成功拉取
        client = _QqFlowClient([])
        client.fetch_sessions = AsyncMock(side_effect=QqFlowNotReadyError("indexing"))
        result = await qq_poll(client, _enabled("qqflow", "g1", "g2"), _no_processed)
        assert result.failed_sessions == {"g1", "g2"}

    async def test_session_fetch_notready_marks_session_failed(self):
        # 单会话翻页期 503：仅该会话记入 failed_sessions
        client = _QqFlowClient([])
        client.fetch_messages = AsyncMock(side_effect=QqFlowNotReadyError("indexing"))
        result = await qq_poll(client, _enabled("qqflow", "g1"), _no_processed)
        assert result.failed_sessions == {"g1"}

    async def test_success_has_empty_failed_sessions(self):
        now = int(time.time())
        client = _QqFlowClient([_qqflow_msg(1, now - 10)])
        result = await qq_poll(client, _enabled("qqflow", "g1"), _no_processed)
        assert result.failed_sessions == set()


class TestPagingCapMarksSessionFailed:
    """翻页触顶必须记入 failed_sessions，让 poll_cycle 跳过该会话水位推进。

    只告警不记失败时，窗口内未拉到的更早消息会因水位照常推进而永久漏拉。
    已收集的消息仍照常返回（processed 去重保证不重复处理）。
    """

    async def test_qqflow_paging_cap_marks_failed(self):
        now = int(time.time())
        msgs = [_qqflow_msg(i, now - 10) for i in range(501)]
        client = _QqFlowClient(msgs)
        with patch("briefdesk.plugins.qqflow.poller._MAX_PAGES", 1):
            result = await qq_poll(
                client, _enabled("qqflow", "g1"), _no_processed,
                window_start_by_session={"g1": now - _DAY},
            )
        assert result.failed_sessions == {"g1"}
        assert "g1" in result.session_errors
        assert "翻页" in result.session_errors["g1"]
        # 触顶不会自愈：文案必须给出解法，poll_cycle 会把它带进 lastWarning
        assert "不会自愈" in result.session_errors["g1"]
        assert "调大" in result.session_errors["g1"]
        assert len(result.messages) == 500  # 部分结果照常返回

    async def test_weflow_paging_cap_marks_failed(self):
        now = int(time.time())
        msgs = [_weflow_msg(f"m{i}", now - 10) for i in range(WF_PAGE_LIMIT + 1)]
        client = _WeFlowClient(msgs)
        with patch("briefdesk.plugins.weflow.poller._MAX_PAGES", 1):
            result = await wf_poll(
                client, _enabled("weflow", "g1"), _no_processed,
                window_start_by_session={"g1": now - _DAY},
            )
        assert result.failed_sessions == {"g1"}
        assert len(result.messages) == WF_PAGE_LIMIT

    async def test_legacy_paging_cap_marks_failed(self):
        now = int(time.time())
        msgs = [_weflow_msg(f"m{i}", now - 10) for i in range(501)]
        client = _WeFlowLegacyClient(msgs)
        with patch("briefdesk.plugins.weflow_legacy.poller._MAX_PAGES", 1):
            result = await we_poll(
                client, _enabled("weflow-legacy", "g1"), _no_processed,
                window_start_by_session={"g1": now - _DAY},
            )
        assert result.failed_sessions == {"g1"}
        assert len(result.messages) == 500


class TestAccountMismatchCycle:
    """账号不符必须走「整轮中止 + lastError + 不推水位」，与 503 的静默跳过相反。

    这条守的是修复的最终收益：不符错误得真正抵达 lastError（前端可见）。
    poller 只 `except *NotReadyError`，不符不继承它（见
    test_source_robustness.test_mismatch_error_is_not_a_not_ready_error），
    因此会穿到 run_poll_cycle 的兜底出口——这里端到端钉住整条链路。
    """

    async def _run(self, exc: BaseException):
        # 关键：fetch_history 走**真** poller（只桩掉 client 的 ensure_ready），
        # 否则测不到「poller 的 except 子句没把不符一起吞掉」这一层——
        # 直接桩 fetch_history 等于从 poller 边界之外注入异常，形同空转。
        client = _QqFlowClient([])
        client.ensure_ready = AsyncMock(side_effect=exc)  # type: ignore[method-assign]
        source = Mock()
        source.name = "qqflow"
        source.client = client
        # client 是本文件通用的轻量桩，非真 QqFlowClient
        source.fetch_history = lambda enabled, is_processed, **kw: qq_poll(
            client,  # type: ignore[arg-type]
            enabled,
            is_processed,
            **kw,
        )
        status: list[dict] = []
        with patch(
            "briefdesk.poll_cycle.get_enabled_sessions",
            new=AsyncMock(
                return_value=[
                    {
                        "source": "qqflow",
                        "session_id": "g1",
                        "name": "g",
                        "is_group": 1,
                        "is_official": 0,
                    }
                ]
            ),
        ), patch(
            "briefdesk.poll_cycle._compute_session_windows",
            new=AsyncMock(return_value={"g1": 0}),
        ), patch(
            "briefdesk.poll_cycle.set_status", side_effect=status.append
        ), patch(
            "briefdesk.poll_cycle.update_session_last_polls", new=AsyncMock()
        ) as upd:
            await run_poll_cycle(source)
        return status, upd

    async def test_mismatch_lands_in_last_error_and_blocks_watermark(self):
        status, upd = await self._run(
            QqFlowAccountMismatchError("qqflow-server 已绑定另一个账号 999")
        )
        upd.assert_not_awaited()  # 水位不推进
        errors = [d["lastError"] for d in status if "lastError" in d]
        assert len(errors) == 1, "必须恰好写一次 lastError"
        assert "999" in errors[0], "前端要能看到占用方账号"

    async def test_cycle_does_not_crash_out(self):
        """兜底出口吞掉异常本身：不符不该让调度协程整个死掉。"""
        await self._run(QqFlowAccountMismatchError("绑定不符"))  # 不抛即通过


class TestPagingCapReasonReachesUi:
    """翻页触顶的原因文案必须抵达 lastWarning：该状态不会自愈，一律写
    「下轮自动重试」会让用户等一个不会来的恢复。端到端走真 poller +
    run_poll_cycle，同时钉住水位不推进。"""

    async def test_cap_reason_in_last_warning_and_watermark_held(self):
        now = int(time.time())
        client = _QqFlowClient([_qqflow_msg(i, now - 10) for i in range(501)])
        client.ensure_ready = AsyncMock()  # type: ignore[method-assign]
        source = Mock()
        source.name = "qqflow"
        source.client = client
        source.fetch_history = lambda enabled, is_processed, **kw: qq_poll(
            client,  # type: ignore[arg-type]
            enabled,
            is_processed,
            **kw,
        )
        status: list[dict] = []
        with patch("briefdesk.plugins.qqflow.poller._MAX_PAGES", 1), patch(
            "briefdesk.poll_cycle.get_enabled_sessions",
            new=AsyncMock(
                return_value=[
                    {
                        "source": "qqflow",
                        "session_id": "g1",
                        "name": "g",
                        "is_group": 1,
                        "is_official": 0,
                    }
                ]
            ),
        ), patch(
            "briefdesk.poll_cycle._compute_session_windows",
            new=AsyncMock(return_value={"g1": now - _DAY}),
        ), patch(
            "briefdesk.poll_cycle.are_messages_processed",
            new=AsyncMock(return_value=set()),
        ), patch(
            "briefdesk.poll_cycle.bulk_upsert_contacts", new=AsyncMock()
        ), patch(
            "briefdesk.poll_cycle.upsert_sessions_from_infos", new=AsyncMock()
        ), patch(
            "briefdesk.poll_cycle.process_all_batches",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.poll_cycle.set_status", side_effect=status.append
        ), patch(
            "briefdesk.poll_cycle.update_session_last_polls", new=AsyncMock()
        ) as upd:
            await run_poll_cycle(source)
        upd.assert_not_awaited()  # 唯一会话触顶 → 无可推进的水位
        warnings = [d["lastWarning"] for d in status if "lastWarning" in d]
        assert warnings, "触顶必须写 lastWarning"
        assert "不会自愈" in warnings[-1]
        assert "自动重试" not in warnings[-1]


class TestSessionFailureIsolation:
    """单会话拉取失败不再中止整轮：记入 failed_sessions 与
    session_errors，其余会话照常处理（此前整轮 raise 会让一个持续失败的
    坏会话饿死同源所有会话——已收集消息作废、全部水位不推进）。"""

    async def test_session_failure_does_not_abort_round(self):
        now = int(time.time())

        class _PartialFailClient(_WeFlowLegacyClient):
            async def fetch_messages(
                self, talker, start_ts, limit=500, offset=0, media=False,
                not_found_ok=False, retry_on_empty=True,
            ):
                if talker == "g2":
                    raise RuntimeError("上游对该会话稳定 5xx")
                return await super().fetch_messages(
                    talker, start_ts, limit, offset, media, not_found_ok,
                    retry_on_empty,
                )

        client = _PartialFailClient([_weflow_msg("m1", now - 10)])
        window = now - 3600
        result = await we_poll(
            client,
            _enabled("weflow-legacy", "g1", "g2"),
            _no_processed,
            window_start_by_session={"g1": window, "g2": window},
        )
        assert [m.msg_id for m in result.messages] == ["m1"], "坏会话不得拖垮好会话"
        assert result.failed_sessions == {"g2"}
        assert "g2" in result.session_errors

    async def test_same_name_sessions_keep_both_errors(self):
        """同名群（如多个「通知群」）同轮失败：session_errors 以
        session_id 为键互不覆盖（此前以显示名为键，后者覆盖前者，令应用层
        len(session_errors) 的 lastWarning 计数报少、首个失败原因丢失）。"""
        now = int(time.time())

        class _FailAllClient(_WeFlowLegacyClient):
            async def fetch_messages(
                self, talker, start_ts, limit=500, offset=0, media=False,
                not_found_ok=False, retry_on_empty=True,
            ):
                raise RuntimeError(f"fail {talker}")

        client = _FailAllClient([])
        window = now - 3600
        sessions = [
            SessionInfo(
                source="weflow-legacy", session_id="g1", name="同名群",
                is_group=True,
            ),
            SessionInfo(
                source="weflow-legacy", session_id="g2", name="同名群",
                is_group=True,
            ),
        ]
        result = await we_poll(
            client,
            sessions,
            _no_processed,
            window_start_by_session={"g1": window, "g2": window},
        )
        assert result.failed_sessions == {"g1", "g2"}
        assert set(result.session_errors) == {"g1", "g2"}, "同名群不得互相覆盖"


class LegacyPagingGuardTest(unittest.IsolatedAsyncioTestCase):
    """weflow-legacy 翻页去重与超窗计数的页内守卫。"""

    def setUp(self):
        self._hours = config.backfill_hours
        config.backfill_hours = 24

    def tearDown(self):
        config.backfill_hours = self._hours

    async def test_cross_page_duplicate_dropped_in_page(self):
        """同一 serverId 跨页重复 → 页内即滤（对齐 qqflow）：重复条目不得
        驻留 messages、不得重复进入 is_processed 查询（白烧查询与文章 XML
        解析）。"""
        now = int(time.time())
        client = _LegacyScriptedClient(
            [
                {
                    "messages": [_weflow_msg("m1", now), _weflow_msg("m2", now)],
                    "hasMore": True,
                },
                # 第 2 页与第 1 页重叠 1 条（offset 漂移）
                {
                    "messages": [_weflow_msg("m2", now), _weflow_msg("m3", now)],
                    "hasMore": False,
                },
            ]
        )
        seen_queries: list[list[str]] = []

        async def tracking_processed(ids):
            seen_queries.append(list(ids))
            return set()

        result = await we_poll(
            client,
            _enabled("weflow-legacy", "g1"),
            tracking_processed,
            window_start_by_session={"g1": now - _DAY},
        )
        ids = [m.msg_id for m in result.messages]
        assert len(ids) == len(set(ids)), f"无重复: {ids}"
        assert set(ids) == {"m1", "m2", "m3"}
        assert seen_queries, "应发生过已处理查询"
        assert all(len(q) == len(set(q)) for q in seen_queries), f"is_processed 查询不应含重复 id: {seen_queries}"

    async def test_old_count_includes_full_page_tail(self):
        """超窗消息同页多条：session_old 全数计入（此前仅首个触窗条计入/
        候选循环恒 0，INFO「超窗口」计数误导回填诊断）。"""
        now = int(time.time())
        window = now - 3600
        # 3 条窗口内 + 5 条超窗（同页触边后整页尾部全计）
        messages = [_weflow_msg(f"m{i}", now - 10) for i in range(3)]
        messages.extend(
            _weflow_msg(f"o{i}", window - 1 - i) for i in range(5)
        )
        client = _WeFlowLegacyClient(messages)
        with self.assertLogs(
            "briefdesk.plugins.weflow_legacy.poller", level="INFO"
        ) as logs:
            await we_poll(
                client,
                _enabled("weflow-legacy", "g1"),
                _no_processed,
                window_start_by_session={"g1": window},
            )
        assert any("5 超窗口" in m for m in logs.output), f"会话行应含完整超窗计数: {logs.output}"

    async def test_qqflow_old_count_includes_full_page_tail(self):
        """qqflow 同款计数（改动与 legacy 同构）。"""
        now = int(time.time())
        window = now - 3600
        messages = [_qqflow_msg(i, now - 10) for i in range(1, 4)]
        messages.extend(
            _qqflow_msg(10 + i, window - 1 - i) for i in range(5)
        )
        client = _QqFlowClient(messages)
        with self.assertLogs(
            "briefdesk.plugins.qqflow.poller", level="INFO"
        ) as logs:
            await qq_poll(
                client,
                _enabled("qqflow", "g1"),
                _no_processed,
                window_start_by_session={"g1": window},
            )
        assert any("5 超窗口" in m for m in logs.output), f"会话行应含完整超窗计数: {logs.output}"


class TestPagingAgeEarlyStop:
    """页内碰到早于窗口的消息即止（响应按时间倒序），不再
    深翻后续页——防御上游无视 start 参数返回历史全量（weflow 上限 40 万条、
    legacy 100 万条全量驻留内存）。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        # 固定 BACKFILL_HOURS：本机 .env 可能设 -1（全量模式 start=None、
        # cutoff=0，早停天然不触发），与现有增量测试同一隔离手法
        self._hours = config.backfill_hours
        config.backfill_hours = 24
        yield
        config.backfill_hours = self._hours
    @staticmethod
    def _mixed_messages(make_msg, now: int, window: int, page_limit: int) -> list[dict]:
        # page_limit 条窗口内 + 1 条超窗 + page_limit+100 条更旧：naive 翻页
        # 恰好 3 页；早停后第 2 页首条即超窗 → 恰好 2 页（页大小取自被测模块
        # 的 _PAGE_LIMIT，避免硬编码页尺寸随实现漂移）
        messages = [make_msg(f"m{i}", now - 10) for i in range(page_limit)]
        messages.append(make_msg("old", window - 1))
        messages.extend(
            make_msg(f"o{i}", window - 2 - i) for i in range(page_limit + 100)
        )
        return messages

    @staticmethod
    async def _all_processed(ids):
        return set(ids)

    async def test_legacy_paging_stops_at_window_edge(self):
        now = int(time.time())
        window = now - 3600
        client = _WeFlowLegacyClient(
            self._mixed_messages(_weflow_msg, now, window, WFL_PAGE_LIMIT)
        )
        await we_poll(
            client,
            _enabled("weflow-legacy", "g1"),
            self._all_processed,
            window_start_by_session={"g1": window},
        )
        assert len(client.calls) == 2, "第二页碰到超窗消息后不得再翻第三页"

    async def test_weflow_paging_stops_at_window_edge(self):
        now = int(time.time())
        window = now - 3600
        client = _WeFlowClient(
            self._mixed_messages(_weflow_new_msg, now, window, WF_PAGE_LIMIT)
        )
        await wf_poll(
            client,
            _enabled("weflow", "g1"),
            self._all_processed,
            window_start_by_session={"g1": window},
        )
        assert len(client.calls) == 2, "第二页碰到超窗消息后不得再翻第三页"


class TestPollFlagReset:
    """（预防性）：poll 结束（正常/异常路径）后 _polling 复位 False，
    且复位与置位持同一把 _poll_lock——互斥语义不依赖单线程假设。"""

    def _source(self) -> Mock:
        source = Mock()
        source.name = "weflow-legacy"
        source.client = Mock()
        source.fetch_history = AsyncMock(
            return_value=SimpleNamespace(
                contacts=[],
                sessions=[],
                messages=[],
                failed_sessions=set(),
            )
        )
        return source

    def _patches(self, pipeline_return=True, pipeline_side_effect=None):
        pipeline = AsyncMock(return_value=pipeline_return)
        if pipeline_side_effect is not None:
            pipeline.side_effect = pipeline_side_effect
        return (
            patch(
                "briefdesk.poll_cycle.get_enabled_sessions",
                new=AsyncMock(return_value=[]),
            ),
            patch("briefdesk.poll_cycle.set_status", new=Mock()),
            patch(
                "briefdesk.poll_cycle.process_all_batches",
                new=pipeline,
            ),
            patch(
                "briefdesk.poll_cycle.update_session_last_polls",
                new=AsyncMock(),
            ),
        )

    async def test_poll_cycle_resets_flag_after_success(self):
        import briefdesk.poll_cycle as pc

        source = self._source()
        patches = self._patches()
        with patches[0], patches[1], patches[2], patches[3]:
            await run_poll_cycle(source)
        assert not pc._polling

    async def test_poll_cycle_resets_flag_after_failure(self):
        import briefdesk.poll_cycle as pc

        source = self._source()
        patches = self._patches(
            pipeline_side_effect=RuntimeError("boom")
        )
        with patches[0], patches[1], patches[2], patches[3]:
            await run_poll_cycle(source)
        assert not pc._polling


class TestPollCycleTelemetryFlush:
    """遥测落盘必须在所有退出路径执行。

    失败模式：flush 原先只在 try 尾部调用，而整轮轮询抛异常时 except 分支
    只更新状态——失败轮次里已记录的 AI/管道指标不会落盘，进程随后退出即丢，
    恰好丢掉最需要诊断的样本。
    """

    def _source(self) -> Mock:
        source = Mock()
        source.name = "weflow-legacy"
        source.client = Mock()
        source.fetch_history = AsyncMock(
            # 形状与 types.PollResult 一致：轮询周期会读 session_errors 置
            # lastWarning，缺这个属性会在收尾前抛 AttributeError，把「成功
            # 路径」的断言都变成走失败分支
            return_value=SimpleNamespace(
                contacts=[],
                sessions=[],
                messages=[],
                failed_sessions=set(),
                session_errors={},
            )
        )
        return source

    def _stack(self, pipeline_side_effect=None):
        from contextlib import ExitStack

        stack = ExitStack()
        pipeline = AsyncMock(return_value=True)
        if pipeline_side_effect is not None:
            pipeline.side_effect = pipeline_side_effect
        stack.enter_context(
            patch("briefdesk.poll_cycle.get_enabled_sessions", new=AsyncMock(return_value=[]))
        )
        stack.enter_context(patch("briefdesk.poll_cycle.set_status", new=Mock()))
        stack.enter_context(patch("briefdesk.poll_cycle.process_all_batches", new=pipeline))
        stack.enter_context(
            patch("briefdesk.poll_cycle.update_session_last_polls", new=AsyncMock())
        )
        flush = stack.enter_context(patch("briefdesk.poll_cycle.telemetry_flush"))
        return stack, flush

    async def test_flush_runs_on_success(self):
        source = self._source()
        stack, flush = self._stack()
        with stack:
            await run_poll_cycle(source)
        assert flush.call_count == 1, "成功路径必须落盘一次"

    async def test_flush_runs_on_failure(self):
        """失败轮次同样落盘——本用例的核心断言（旧实现在此路径不 flush）。"""
        source = self._source()
        stack, flush = self._stack(pipeline_side_effect=RuntimeError("boom"))
        with stack:
            await run_poll_cycle(source)
        assert flush.call_count == 1, "失败路径也必须落盘（否则失败样本全丢）"

    async def test_flush_failure_does_not_break_reset(self):
        """落盘自身抛错不得影响 _polling 复位（遥测绝不连坐轮询收尾）。"""
        import briefdesk.poll_cycle as pc

        source = self._source()
        stack, flush = self._stack()
        with stack:
            flush.side_effect = OSError("disk full")
            await run_poll_cycle(source)
        assert not pc._polling

    async def test_summary_logs_at_debug_only(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ):
        """汇总行走 DEBUG：默认 INFO 下每轮一行近千字符会把业务行冲散，而
        验收读数是落盘的 latest.json，终端里不必再重复一遍。"""
        monkeypatch.setattr(
            "briefdesk.poll_cycle.telemetry_summary",
            lambda: "遥测 judge.call|weflow-legacy=1",
        )
        source = self._source()
        stack, _flush = self._stack()
        with stack:
            with caplog.at_level(logging.INFO, logger="briefdesk.poll_cycle"):
                await run_poll_cycle(source)
            assert not [
                r for r in caplog.records if str(r.message).startswith("遥测")
            ], "INFO 下不得出现遥测汇总行"
            caplog.clear()
            with caplog.at_level(logging.DEBUG, logger="briefdesk.poll_cycle"):
                await run_poll_cycle(source)
            assert [
                r for r in caplog.records if str(r.message).startswith("遥测")
            ], "DEBUG 下必须能看到遥测汇总行"


class TestChronologicalBackfillAndQqReplyMapping:
    """三源 REST 回填正序重排（含同秒数值 tie-breaker、文章拆条文档序）与 qqflow 引用翻译。"""

    async def test_weflow_chronological_and_tiebreaker_and_appmsg_order(self):
        from briefdesk.plugins.weflow.poller import poll as weflow_new_poll

        now = int(time.time())
        article_xml = (
            "<msg><appmsg><mmreader><category>"
            "<item><title>第一篇通知</title><summary>摘要一</summary><url>https://example.com/1</url></item>"
            "<item><title>第二篇通知</title><summary>摘要二</summary><url>https://example.com/2</url></item>"
            "</category></mmreader></appmsg></msg>"
        )
        pages = [
            {
                "messages": [
                    # 同秒 sortSeq=20 / localId=10 / serverId="10"（最新）
                    {
                        "serverId": "10",
                        "localId": 10,
                        "localType": 1,
                        "createTime": now,
                        "sortSeq": 20,
                        "isSend": 0,
                        "senderUsername": "u1",
                        "senderName": "甲",
                        "content": "这是同秒较新的消息",
                        "rawContent": "",
                        "parsedContent": "",
                        "media": None,
                    },
                    # 同秒 sortSeq=9 / localId=9 / serverId="9"（验证数值 9 < 10，非字典序）
                    {
                        "serverId": "9",
                        "localId": 9,
                        "localType": 1,
                        "createTime": now,
                        "sortSeq": 9,
                        "isSend": 0,
                        "senderUsername": "u1",
                        "senderName": "甲",
                        "content": "这是同秒较旧的消息",
                        "rawContent": "",
                        "parsedContent": "",
                        "media": None,
                    },
                ],
                "hasMore": True,
            },
            {
                "messages": [
                    # 更早一秒的文章卡片：拆条后必须保持 _1 先于 _2
                    {
                        "serverId": "5",
                        "localId": 5,
                        "localType": 21474836529,
                        "createTime": now - 10,
                        "sortSeq": 1,
                        "isSend": 0,
                        "senderUsername": "gh_1",
                        "senderName": "公众号",
                        "content": "[消息]",
                        "rawContent": article_xml,
                        "parsedContent": "",
                        "media": None,
                    }
                ],
                "hasMore": False,
            },
        ]

        class _Client:
            name = "weflow"

            async def ensure_ready(self):
                pass

            async def fetch_contacts(self):
                return {}

            async def fetch_sessions(self):
                return [{"username": "g1", "displayName": "群一", "type": 2}]

            async def fetch_messages(
                self, talker, start_ts=None, limit=200, offset=0, media=True, not_found_ok=True
            ):
                return pages[0] if offset == 0 else pages[1]

        result = await weflow_new_poll(
            _Client(),
            _enabled("weflow", "g1"),
            _no_processed,
            window_start_by_session={"g1": now - _DAY},
        )
        assert [m.msg_id for m in result.messages] == ["5_1", "5_2", "9", "10"]

    async def test_weflow_legacy_chronological_and_same_second_reverse_order(self):
        now = int(time.time())
        pages = [
            {
                "messages": [
                    # 上游倒序：同秒 newer 在前、older 在后
                    {
                        "serverId": "20",
                        "localType": 1,
                        "createTime": now,
                        "isSend": 0,
                        "senderUsername": "u1",
                        "content": "同秒后发的消息内容",
                    },
                    {
                        "serverId": "10",
                        "localType": 1,
                        "createTime": now,
                        "isSend": 0,
                        "senderUsername": "u1",
                        "content": "同秒先发的消息内容",
                    },
                ],
                "hasMore": True,
            },
            {
                "messages": [
                    {
                        "serverId": "3",
                        "localType": 1,
                        "createTime": now - 60,
                        "isSend": 0,
                        "senderUsername": "u1",
                        "content": "一分钟前的历史消息",
                    }
                ],
                "hasMore": False,
            },
        ]

        class _Client:
            name = "weflow-legacy"

            async def fetch_contacts(self):
                return {}

            async def fetch_sessions(self):
                return [{"id": "g1", "name": "群一", "type": "group"}]

            async def fetch_group_members(self, talker):
                return {}

            async def fetch_messages(
                self,
                talker,
                start_ts=None,
                limit=500,
                offset=0,
                media=True,
                not_found_ok=True,
                retry_on_empty=True,
            ):
                return pages[0] if offset == 0 else pages[1]

        result = await we_poll(
            _Client(),
            _enabled("weflow-legacy", "g1"),
            _no_processed,
            window_start_by_session={"g1": now - _DAY},
        )
        assert [m.msg_id for m in result.messages] == ["3", "10", "20"]

    async def test_qqflow_chronological_numeric_local_id_and_reply_seq_mapping(self):
        now = int(time.time())
        # 构造倒序双页：含同秒 localId 9 vs 10、自消息目标(被 IGNORE_SELF 过滤但 seq 应可解析)、
        # 已处理目标(seq 应可解析)、歧义 seq、以及窗口外未命中 seq
        client = _QqScriptedClient(
            [
                {
                    "messages": [
                        {
                            **_qqflow_msg(10, now),
                            "serverId": "seq_10",
                            "content": "同秒较新的回复消息",
                            "replyToMessageId": "seq_self",
                        },
                        {
                            **_qqflow_msg(9, now),
                            "serverId": "seq_9",
                            "content": "同秒较旧的回复消息",
                            "replyToMessageId": "seq_done",
                        },
                        {
                            **_qqflow_msg(8, now - 5),
                            "serverId": "seq_8",
                            "content": "回复歧义目标的消息",
                            "replyToMessageId": "seq_dup",
                        },
                        {
                            **_qqflow_msg(7, now - 10),
                            "serverId": "seq_7",
                            "content": "回复窗口外目标消息",
                            "replyToMessageId": "seq_missing",
                        },
                    ],
                    "hasMore": True,
                },
                {
                    "messages": [
                        # 自己发送的消息（IGNORE_SELF 开启时不产出，但仍建立 seq_self -> "6" 映射）
                        {
                            **_qqflow_msg(6, now - 20),
                            "serverId": "seq_self",
                            "isSend": 1,
                            "content": "自己发出的原始提问",
                        },
                        # 已处理消息（不产出，但建立 seq_done -> "5" 映射）
                        {
                            **_qqflow_msg(5, now - 30),
                            "serverId": "seq_done",
                            "content": "已经处理过的通知消息",
                        },
                        # 两个不同 localId 共享同一 seq_dup -> 标歧义，不得猜测
                        {
                            **_qqflow_msg(4, now - 40),
                            "serverId": "seq_dup",
                            "content": "歧义目标二号消息",
                        },
                        {
                            **_qqflow_msg(3, now - 50),
                            "serverId": "seq_dup",
                            "content": "歧义目标一号消息",
                        },
                    ],
                    "hasMore": False,
                },
            ]
        )

        async def _processed(ids: list[str]) -> set[str]:
            return {"5"} & set(ids)

        with patch.object(config, "ignore_self", True):
            result = await qq_poll(
                client,
                _enabled("qqflow", "g1"),
                _processed,
                window_start_by_session={"g1": now - _DAY},
            )

        # 顺序按 (createTime, localId) 数值升序：3, 4, 7, 8, 9, 10（9 在 10 之前）
        assert [m.msg_id for m in result.messages] == ["3", "4", "7", "8", "9", "10"]
        by_id = {m.msg_id: m for m in result.messages}
        assert by_id["10"].reply_to_msg_id == "6", "被 IGNORE_SELF 过滤的原始消息仍应可解析引用"
        assert by_id["9"].reply_to_msg_id == "5", "已处理过的原始消息仍应可解析引用"
        assert by_id["8"].reply_to_msg_id == "", "歧义 serverId 必须留空不得猜测"
        assert by_id["7"].reply_to_msg_id == "", "窗口外未命中 serverId 必须留空，绝不原样写入 seq"
