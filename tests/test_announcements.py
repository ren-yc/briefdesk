"""公告（announcements）功能测试：注册表语义、SSE 发布、/api/status 携带与前端接线。

公告表达"当前持续存在的条件"（如嵌入服务未启用/不可用），与
status.lastWarning（管道成功产出即清空的瞬态提示）互补：由发现方置位、
条件解除方撤销，撤销前常驻。前端经 /api/status 的 announcements 字段
轮询兜底 + announcements_updated SSE 事件即时刷新。
"""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest

from briefdesk.realtime import publish_announcements_updated, subscribe, unsubscribe
from briefdesk.status import get_status_info

_ROOT = Path(__file__).resolve().parents[1]


class TestAnnounceRegistry:
    """announce/revoke 注册表语义。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        from briefdesk import announcements

        self.announcements = announcements
        announcements.reset_announcements()
        yield
        announcements.reset_announcements()
    async def test_announce_sets_entry(self) -> None:
        changed = await self.announcements.announce(
            "embedding_unreachable", "warning", "嵌入服务不可用"
        )
        assert changed is True
        items = self.announcements.get_announcements()
        assert len(items) == 1
        assert items[0]["code"] == "embedding_unreachable"
        assert items[0]["level"] == "warning"
        assert items[0]["message"] == "嵌入服务不可用"
        assert items[0]["since"]

    async def test_announce_same_content_is_noop(self) -> None:
        await self.announcements.announce("c", "warning", "m")
        assert await self.announcements.announce("c", "warning", "m") is False
        assert len(self.announcements.get_announcements()) == 1

    async def test_announce_updated_message_changes(self) -> None:
        await self.announcements.announce("c", "warning", "old")
        assert await self.announcements.announce("c", "warning", "new") is True
        assert self.announcements.get_announcements()[0]["message"] == "new"

    async def test_revoke_missing_returns_false(self) -> None:
        assert await self.announcements.revoke("absent") is False

    async def test_revoke_removes_existing(self) -> None:
        await self.announcements.announce("c", "warning", "m")
        assert await self.announcements.revoke("c") is True
        assert self.announcements.get_announcements() == []

    async def test_list_stable_order(self) -> None:
        """since 升序；同秒并列时按 code 兜底，保证 /api/status 输出稳定。"""
        await self.announcements.announce("b", "warning", "m2")
        await self.announcements.announce("a", "warning", "m1")
        assert [x["code"] for x in self.announcements.get_announcements()] == ["a", "b"]


class TestAnnouncePublish:
    """仅状态变化时发布；快照随事件下发。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        from briefdesk import announcements

        self.announcements = announcements
        announcements.reset_announcements()
        self.published: list[dict] = []

        async def fake_publish(payload=None):
            self.published.append(payload or {})

        self._patcher = patch.object(
            announcements, "publish_announcements_updated", fake_publish
        )
        self._patcher.start()
        yield
        self._patcher.stop()
        announcements.reset_announcements()
    async def test_publishes_only_on_change(self) -> None:
        await self.announcements.announce("c", "warning", "m")
        await self.announcements.announce("c", "warning", "m")
        assert len(self.published) == 1
        assert self.published[0]["announcements"] == self.announcements.get_announcements()
        await self.announcements.revoke("c")
        assert len(self.published) == 2
        assert self.published[1]["announcements"] == []

    async def test_revoke_absent_does_not_publish(self) -> None:
        await self.announcements.revoke("absent")
        assert self.published == []


class TestAnnounceRealtimeEvent:
    """realtime 侧具名事件：announcements_updated 可经 /api/stream 派发。"""

    async def test_publish_announcements_updated_event_name(self) -> None:
        q = await subscribe()
        try:
            await publish_announcements_updated({"announcements": []})
            name, _data = q.get_nowait()
            assert name == "announcements_updated"
        finally:
            await unsubscribe(q)


class TestStatusCarriesAnnouncements:
    """/api/status 聚合携带公告快照（前端轮询兜底数据源）。"""

    @pytest.fixture(autouse=True)
    def _autouse_setup(self):
        from briefdesk import announcements

        announcements.reset_announcements()
        yield
        announcements.reset_announcements()

    async def test_get_status_info_includes_announcements(self) -> None:
        from briefdesk import announcements

        await announcements.announce("embedding_unreachable", "warning", "x")
        assert get_status_info()["announcements"] == announcements.get_announcements()


class UiWiringTest(unittest.TestCase):
    """前端接线静态守卫：容器、渲染函数、SSE 事件与状态轮询四个接点。"""

    def test_ui_wires_announcements(self) -> None:
        html = (_ROOT / "briefdesk" / "ui" / "index.html").read_text(encoding="utf-8")
        assert 'id="announcements"' in html
        app = (_ROOT / "briefdesk" / "ui" / "app.js").read_text(encoding="utf-8")
        assert "function renderAnnouncements" in app
        assert 'stream.addEventListener("announcements_updated"' in app
        assert "renderAnnouncements(data.status && data.status.announcements)" in app


async def test_reason_owners_preserve_since_and_publish_only_visible_changes(monkeypatch):
    from unittest.mock import AsyncMock

    from briefdesk import announcements as a

    publish = AsyncMock()
    monkeypatch.setattr(a, "publish_announcements_updated", publish)
    first, second = object(), object()
    code = "embedding_dim_mismatch"
    assert await a.announce_reason(code, first, "WARNING", "关联原因")
    since = a.get_announcements()[0]["since"]
    assert not await a.announce_reason(code, first, "warning", "关联原因")
    assert not await a.announce_reason(code, second, "info", "去重原因")
    assert not await a.revoke(code)
    assert publish.await_count == 1
    assert await a.announce(code, "error", "兼容原因")
    assert a.get_announcements()[0]["since"] == since
    assert await a.revoke(code)
    assert a.get_announcements()[0]["message"] == "关联原因"
    assert await a.cleanup_owner(first)
    assert a.get_announcements()[0]["message"] == "去重原因"
    assert a.get_announcements()[0]["since"] == since
    assert await a.cleanup_owner(second)
    assert a.get_announcements() == []


async def test_legacy_clock_and_aggregate_clock_are_independent(monkeypatch):
    from datetime import UTC, datetime

    from briefdesk import announcements as a

    class Clock:
        value = datetime(2027, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, _tz):
            return cls.value

    monkeypatch.setattr(a, "datetime", Clock)
    await a.announce("legacy-only", "ERROR", "旧")
    assert a.get_announcements()[0]["level"] == "ERROR"
    await a.announce_reason("embedding_dim_mismatch", "a", "warning", "关联")
    before = {r["code"]: r["since"] for r in a.get_announcements()}
    Clock.value = datetime(2027, 1, 2, tzinfo=UTC)
    await a.announce("legacy-only", "ERROR", "新")
    await a.announce_reason("embedding_dim_mismatch", "b", "critical", "更严重")
    after = {r["code"]: r["since"] for r in a.get_announcements()}
    assert after["legacy-only"] != before["legacy-only"]
    assert after["embedding_dim_mismatch"] == before["embedding_dim_mismatch"]
    assert next(r for r in a.get_announcements() if r["code"] == "legacy-only")["level"] == "ERROR"


@pytest.mark.parametrize("level", ["ERROR", "CRITICAL"])
async def test_legacy_promotion_normalizes_severity_and_preserves_owner_order_and_sse(monkeypatch, level):
    from datetime import UTC, datetime

    from briefdesk import announcements as a

    class Clock:
        value = datetime(2027, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, _tz):
            return cls.value

    monkeypatch.setattr(a, "datetime", Clock)
    queue = await subscribe()
    code = "compat-code"
    warning, first, second = object(), object(), object()
    try:
        assert await a.announce(code, level, "旧错误")
        since = a.get_announcements()[0]["since"]
        Clock.value = datetime(2027, 1, 2, tzinfo=UTC)
        assert await a.announce_reason(code, warning, "warning", "新警告")
        assert a.get_announcements()[0] == {
            "code": code, "level": level.lower(), "message": "旧错误", "since": since,
        }
        assert queue.qsize() == 2
        assert not await a.announce_reason(code, first, level.lower(), "同级先注册")
        assert not await a.announce_reason(code, second, level, "同级后注册")
        assert not await a.announce_reason(code, first, level, "先注册更新")
        assert queue.qsize() == 2
        assert await a.revoke(code)
        assert a.get_announcements()[0]["message"] == "先注册更新"
        assert not await a.revoke_reason(code, second)
        assert not await a.announce_reason(code, second, level, "同级后注册")
        assert queue.qsize() == 3
        assert await a.revoke_reason(code, first)
        assert a.get_announcements()[0]["message"] == "同级后注册"
        assert await a.revoke_reason(code, second)
        assert a.get_announcements()[0]["message"] == "新警告"
        assert a.get_announcements()[0]["since"] == since
        assert queue.qsize() == 5
        assert await a.cleanup_owner(warning)
        assert not a.get_announcements() and queue.qsize() == 6
        assert await a.announce_reason(code, first, "info", "重新出现")
        assert a.get_announcements()[0]["since"] != since and queue.qsize() == 7
        events = [queue.get_nowait() for _ in range(7)]
        assert all(name == "announcements_updated" for name, _ in events)
        snapshots = [json.loads(payload)["announcements"] for _, payload in events]
        assert [s[0]["message"] if s else None for s in snapshots] == [
            "旧错误", "旧错误", "先注册更新", "同级后注册", "新警告", None, "重新出现",
        ]
        assert all(s[0]["since"] == since for s in snapshots[:5])
    finally:
        await unsubscribe(queue)


if __name__ == "__main__":
    unittest.main()
