"""关联元数据事务交点、确认通道与删除合并保守失效。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from briefdesk import db
from briefdesk.context.invalidation import get_context_cache_epoch
from briefdesk.context.types import MessageContextMeta


def metadata(*ids):
    return {("fiction", mid): MessageContextMeta(
        "fiction", mid, "room", "reply", ("甲",), "burst") for mid in ids}


async def seed_card(conn, mid="head", *, members=None):
    ids = members or [mid]
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source="fiction", msg_id=m, session_id="room", group_name="虚构群", sender_id="person",
        sender_name="甲", content="虚构社团消息", timestamp=1000 + i, article_url="")
        for i, m in enumerate(ids)])
    item = db.ItemInput(source="fiction", source_msg_id=mid, session_id="room",
                        category="活动通知", title="虚构活动", msg_time=1000, source_quote="虚构正文", source_group="虚构群")
    if len(ids) > 1:
        return (await db.insert_item_with_burst_markers(
            item, [("fiction", m, "富化正文") for m in ids],
            burst_id="burst", context_meta=metadata(*ids)))[0]
    return await db.insert_item_with_marker(item, "fiction", mid, "富化正文", context_meta=metadata(mid))


async def test_optional_schema_and_indexes_are_idempotent(context_db):
    before = {table: [tuple(r) for r in await db._fetchall(context_db, f"PRAGMA table_info({table})")]
              for table in db.EXPECTED_SCHEMA}
    await db.init_schema(context_db)
    assert "message_context_meta" not in db.EXPECTED_SCHEMA
    assert "session_context_stats" not in db.EXPECTED_SCHEMA
    indexes = await db._fetchall(context_db, "PRAGMA index_list(message_context_meta)")
    assert {"idx_message_context_meta_session", "idx_message_context_meta_item"} <= {r["name"] for r in indexes}
    for table, columns in before.items():
        assert [tuple(r) for r in await db._fetchall(context_db, f"PRAGMA table_info({table})")] == columns


async def test_terminal_helpers_intersect_metadata_and_preserve_link(context_db):
    meta = metadata("single", "bulk", "excluded", "never")
    await db.mark_message_processed("fiction", "single", "正文", context_meta=meta)
    await db.mark_messages_processed([("fiction", "bulk", "正文")], context_meta=meta)
    rows = await db._fetchall(context_db, "SELECT * FROM message_context_meta ORDER BY msg_id")
    assert {r["msg_id"] for r in rows} == {"single", "bulk"}
    assert all(r["linked_item_id"] == "" for r in rows)
    iid = await seed_card(context_db, "linked")
    await db.mark_message_processed("fiction", "linked", "重复正文", context_meta=metadata("linked"))
    row = await db._fetchone(context_db, "SELECT linked_item_id FROM message_context_meta WHERE msg_id='linked'")
    assert row[0] == iid


async def test_conflict_reports_only_head_and_never_claims_extra_members(context_db):
    iid = await seed_card(context_db)
    facts = []
    item = db.ItemInput(source="fiction", source_msg_id="head", category="活动通知", title="冲突", source_quote="虚构正文", source_group="虚构群")
    returned, inserted = await db.insert_item_with_burst_markers(
        item, [("fiction", "head", "头"), ("fiction", "extra", "余")],
        burst_id="other", context_meta=metadata("head", "extra"), outcome=facts)
    assert (returned, inserted) == (iid, False)
    assert facts[0].terminal_keys == (("fiction", "head"),)
    assert await db.are_messages_processed("fiction", ["extra"]) == set()
    assert await db._fetchone(context_db, "SELECT 1 FROM message_context_meta WHERE msg_id='extra'") is None
    facts.clear()
    assert await db.insert_item_with_marker(item, "fiction", "head", "正文",
                                           context_meta=metadata("head"), outcome=facts) == iid
    assert facts[0].inserted_new is False


@pytest.mark.parametrize("committed", [False, True])
async def test_outcome_is_published_only_after_commit_confirmation(context_db, monkeypatch, committed):
    facts = []
    commit = context_db.commit

    async def uncertain():
        if committed:
            await commit()
        raise asyncio.CancelledError()

    monkeypatch.setattr(context_db, "commit", uncertain)
    item = db.ItemInput(source="fiction", source_msg_id="x", category="活动通知", title="虚构", source_quote="虚构正文", source_group="虚构群")
    with pytest.raises(asyncio.CancelledError):
        await db.insert_item_with_marker(item, "fiction", "x", "正文",
                                         context_meta=metadata("x"), outcome=facts)
    assert facts == []
    assert bool(await db._fetchone(context_db, "SELECT 1 FROM items")) is committed
    assert bool(await db._fetchone(context_db, "SELECT 1 FROM message_context_meta")) is committed
    assert not context_db.in_transaction


async def test_failed_second_unit_keeps_first_committed_metadata(context_db, monkeypatch):
    first = await seed_card(context_db, "first")
    original = db._write_context_meta

    async def fail(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("fictional failure")

    monkeypatch.setattr(db, "_write_context_meta", fail)
    with pytest.raises(RuntimeError):
        await seed_card(context_db, "second")
    rows = await db._fetchall(context_db, "SELECT linked_item_id FROM message_context_meta")
    assert [r[0] for r in rows] == [first]
    assert await db.are_messages_processed("fiction", ["first", "second"]) == {"first"}


@pytest.mark.parametrize("keep_raw", [False, True])
async def test_delete_cascades_linked_only_members_and_keeps_markers(context_db, keep_raw):
    iid = await seed_card(context_db, members=["head", "member"])
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source="fiction", msg_id="linked-only", session_id="room", group_name="群",
        sender_id="person", sender_name="甲", content="虚构正文", timestamp=1002)])
    await db.mark_message_processed("fiction", "linked-only", "正文", context_meta=metadata("linked-only"))
    await context_db.execute("UPDATE message_context_meta SET linked_item_id=?", (iid,))
    await context_db.commit()
    before = get_context_cache_epoch()
    assert await db.delete_items([iid], keep_raw_messages=keep_raw) == 1
    assert get_context_cache_epoch() > before
    for table in ("raw_messages", "enriched_messages", "message_context_meta"):
        rows = await db._fetchall(context_db, f"SELECT * FROM {table}")
        assert len(rows) == (3 if keep_raw else 0)
        if keep_raw and table == "message_context_meta":
            assert all(r["linked_item_id"] == "" for r in rows)
    assert len(await db._fetchall(context_db, "SELECT * FROM processed_messages")) == 3


async def merge_cards(survive, absorb):
    await db.merge_absorbed_item(survive, absorb, absorb_source="fiction", absorb_msg_id="absorb",
        title="合并", key_info="", source_quote="虚构正文", subject="", start="", end="",
        msg_time=1000, image_urls="")


@pytest.mark.parametrize("operation", ["delete", "keep", "purge", "category", "merge"])
@pytest.mark.parametrize("failure,committed", [("cancel", True), ("error", True), ("error", False)])
async def test_mutation_epoch_bumps_even_when_commit_ack_is_lost(context_db, monkeypatch, operation, failure, committed):
    iid = await seed_card(context_db, "absorb")
    survivor = await seed_card(context_db, "survivor")
    if operation == "purge":
        await context_db.execute("UPDATE items SET is_verified=-1,verified_at='2000-01-01' WHERE id=?", (iid,))
        await context_db.commit()
    category = await db._fetchone(context_db, "SELECT id FROM categories WHERE name='活动通知'")
    commit = context_db.commit

    async def fail_commit():
        if committed:
            await commit()
        if failure == "cancel":
            raise asyncio.CancelledError()
        raise OSError("fictional failure")

    monkeypatch.setattr(context_db, "commit", fail_commit)
    before = get_context_cache_epoch()
    actions = {
        "delete": lambda: db.delete_items([iid]),
        "keep": lambda: db.delete_items([iid], keep_raw_messages=True),
        "purge": lambda: db.purge_expired_ignored(1),
        "category": lambda: db.delete_category(category[0], True),
        "merge": lambda: merge_cards(survivor, iid),
    }
    with pytest.raises(asyncio.CancelledError if failure == "cancel" else OSError):
        await actions[operation]()
    assert get_context_cache_epoch() > before
    exists = await db._fetchone(context_db, "SELECT 1 FROM items WHERE id=?", (iid,))
    assert bool(exists) is not committed
    row = await db._fetchone(context_db, "SELECT linked_item_id FROM message_context_meta WHERE msg_id='absorb'")
    if not committed:
        assert row[0] == iid
    elif operation == "keep":
        assert row[0] == ""
    elif operation == "merge":
        assert row[0] == survivor
    else:
        assert row is None


async def test_stats_upsert_rejects_old_anchor_and_uses_one_transaction(context_db, monkeypatch):
    commit = AsyncMock(wraps=context_db.commit)
    monkeypatch.setattr(context_db, "commit", commit)
    await db.upsert_context_stats(context_db, [("fiction", "room", 10, 5, 0, 0, 0, 2000)])
    await db.upsert_context_stats(context_db, [("fiction", "room", 2, 1, 0, 0, 0, 1000)])
    row = await db._fetchone(context_db, "SELECT * FROM session_context_stats")
    assert row["updated_at"] == 2000 and row["msg_per_hour"] == 10
    assert commit.await_count == 2
