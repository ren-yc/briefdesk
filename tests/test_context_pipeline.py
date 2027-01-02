"""关联旁路的一致快照、发布屏障与运行时隔离回归。"""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import aiosqlite
import pytest

from briefdesk import ai_ports, announcements, db, pipeline, stages
from briefdesk.config import config
from briefdesk.context import reset_context_runtime_state
from briefdesk.context.calibration import validate_record
from briefdesk.context.invalidation import (
    bump_context_cache_epoch,
    get_context_cache_epoch,
)
from briefdesk.context.recall import recall_frame
from briefdesk.context.runtime import (
    _STATES,
    SessionCache,
    get_runtime_state,
    invalidate_batch,
    maybe_flush_context_stats,
    note_committed_card,
    observe_context,
    prepare_context,
    publish_context,
)
from briefdesk.context.shadow import boundary_hash
from briefdesk.context.stats import SessionStats
from briefdesk.context.types import SessionContextPolicy
from briefdesk.types import BatchContext, ClassifyOutcome, ClassifyResult, DedupResult
from tests._helpers import _pipeline_client
from tests.test_context_association import message
from tests.test_context_db import seed_card


def batch(mid="current", ts=1100):
    return BatchContext([message(mid, ts, sender=mid)], _pipeline_client())


@pytest.mark.parametrize("stored", [set(), {2}, {2, 3}])
async def test_stored_dimensions_cached_until_reset_model_or_epoch_change(context_db, monkeypatch, stored):
    for dim in sorted(stored):
        iid = await seed_card(context_db, f"dimension-{dim}")
        await context_db.execute("INSERT INTO item_embeddings VALUES (?,?,?,?)",
                                 (iid, "model", json.dumps([1.] * dim), "2027-01-01"))
    await context_db.commit()
    model = "model"
    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: model)
    monkeypatch.setattr(ai_ports, "embed_texts", AsyncMock(side_effect=lambda texts: [[1., 0.] for _ in texts]))
    query = AsyncMock(wraps=db.context_embedding_dimensions)
    monkeypatch.setattr(db, "context_embedding_dimensions", query)

    async def prepare(mid):
        state = await get_runtime_state(context_db)
        if not state.stats:
            stats = SessionStats()
            for i in range(5):
                stats.observe(("fiction", f"seed-{i}"), 900 + i, None, 10)
            state.stats[("fiction", "room")] = stats
        b = batch(mid)
        await prepare_context(b)
        b.context_handle.release()
        return b

    for mid in ("first", "second"):
        b = await prepare(mid)
        assert b.shared_embeddings.status == ("dim_mismatch" if len(stored) > 1 else "ok")
    state = b.context_handle.state
    assert query.await_count == 1 and state.stored_dimensions == frozenset(stored)
    await reset_context_runtime_state(connection=context_db)
    assert state.stored_dimensions is None
    await prepare("after-reset")
    assert query.await_count == 2
    model = "other-model"
    b = await prepare("other-model")
    assert query.await_count == 3 and not b.context_handle.state.stored_dimensions
    assert b.shared_embeddings.status == "ok"
    model = "model"
    await prepare("original-model")
    assert query.await_count == 4
    bump_context_cache_epoch()
    await prepare("after-invalidation")
    assert query.await_count == 5
    assert [call.args[1] for call in query.await_args_list] == ["model", "model", "other-model", "model", "model"]


async def test_cached_stored_dimensions_still_detect_response_drift(context_db, monkeypatch):
    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: "model")
    embedding = AsyncMock(side_effect=[[[1., 0.]], [[1., 0., 0.]]])
    monkeypatch.setattr(ai_ports, "embed_texts", embedding)
    query = AsyncMock(wraps=db.context_embedding_dimensions)
    monkeypatch.setattr(db, "context_embedding_dimensions", query)
    await seed_card(context_db)
    state = await get_runtime_state(context_db)
    stats = SessionStats()
    for i in range(5):
        stats.observe(("fiction", f"seed-{i}"), 900 + i, None, 10)
    state.stats[("fiction", "room")] = stats
    for i, status in enumerate(("ok", "dim_mismatch", "dim_mismatch")):
        b = batch(f"current-{i}")
        await prepare_context(b)
        assert b.shared_embeddings.status == status
        assert bool(b.shared_embeddings.vectors) is (status == "ok")
        b.context_handle.release()
    assert query.await_count == 1 and embedding.await_count == 2
    assert b.context_handle.state.dimensions[("model", "msg-content-v1")] == 2


async def test_shadow_off_skips_heads_but_preserves_history_epoch_and_publication(context_db, monkeypatch):
    from briefdesk.context import runtime

    await seed_card(context_db)
    candidates = AsyncMock(side_effect=AssertionError("unexpected head candidate query"))
    heads = AsyncMock(side_effect=AssertionError("unexpected head payload query"))
    decode = Mock(side_effect=AssertionError("unexpected head decoding"))
    monkeypatch.setattr(db, "load_context_head_candidates", candidates)
    monkeypatch.setattr(db, "load_context_heads", heads)
    monkeypatch.setattr(runtime, "_decode_heads", decode)
    b = batch()
    await prepare_context(b)
    await observe_context(b)
    state, session = b.context_handle.state, b.context_handle.session
    assert b.snapshot_epoch == state.cache_epoch == get_context_cache_epoch()
    assert [n.raw_id for n in state.caches[session].history] == ["head"]
    assert state.caches[session].heads == ()
    await db.mark_message_processed("fiction", "current", "虚构正文")
    await publish_context(b, complete=True)
    assert [n.raw_id for n in state.caches[session].history] == ["head", "current"]
    assert session not in state.needs_reload
    bump_context_cache_epoch()
    await observe_context(b)
    assert b.snapshot_epoch == state.cache_epoch == get_context_cache_epoch()
    assert [n.raw_id for n in state.caches[session].history] == ["head"]
    await publish_context(b, complete=True)
    assert [n.raw_id for n in state.caches[session].history] == ["head", "current"]
    candidates.assert_not_awaited()
    heads.assert_not_awaited()
    decode.assert_not_called()


@pytest.mark.parametrize("reverse", [False, True])
async def test_head_payloads_limited_to_per_anchor_union_before_decoding(context_db, monkeypatch, reverse):
    from briefdesk.context import runtime

    specifications = ([(f"old-{i:02}", f"early-{i:02}", 900 + i) for i in range(14)]
                      + [(f"equal-{i:02}", f"middle-{13-i:02}", 1100) for i in range(14)]
                      + [(f"late-{i:02}", f"late-msg-{i:02}", 19000 + i) for i in range(14)]
                      + [("linked", "linked-head", 100), ("boundary", "boundary-msg", 9200),
                         ("future", "future-msg", 25000), ("zero", "zero-msg", 0),
                         ("verified", "verified-msg", 1199), ("reminder", "reminder-msg", 1199)])
    raw = [message(mid, timestamp) for _, mid, timestamp in specifications]
    raw += [message("linked-recent", 1190), message("linked-older", 1150), message("uncommitted", 90000)]
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source=m.source, msg_id=m.msg_id, session_id=m.session_id, group_name=m.group_name,
        sender_id=m.sender_id, sender_name=m.sender_name, content=m.content, timestamp=m.timestamp) for m in raw])
    await db.mark_messages_processed([(m.source, m.msg_id, m.content) for m in raw if m.msg_id != "uncommitted"])
    await context_db.executemany(
        "INSERT INTO items(id,category,title,source_quote,source_group,source,source_msg_id,session_id,msg_time,created_at) "
        "VALUES (?,'活动通知','虚构活动','虚构正文','虚构群','fiction',?,'room',?,'2027-01-01')",
        list(reversed(specifications)) if reverse else specifications)
    await context_db.executemany(
        "INSERT INTO item_embeddings VALUES (?,'model','[1,0]','2027-01-01')",
        [(iid,) for iid, _, _ in specifications])
    links = [(mid, iid) for iid, mid, _ in specifications]
    links += [(mid, "linked") for mid in ("linked-recent", "linked-older", "uncommitted")]
    await context_db.executemany(
        "INSERT INTO message_context_meta(source,msg_id,session_id,linked_item_id,updated_at) "
        "VALUES ('fiction',?,'room',?,0)", links)
    await context_db.execute("UPDATE items SET is_verified=1 WHERE id='verified'")
    await context_db.execute("UPDATE items SET remind_at='2027-01-01' WHERE id='reminder'")
    await context_db.commit()
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: "model")
    writer = Mock()
    monkeypatch.setattr(runtime, "append_records", writer)
    b = BatchContext([message("early", 1000), message("middle", 1200), message("last", 20000)], _pipeline_client())
    await prepare_context(b)
    b.context_policy = SessionContextPolicy()
    candidates = await db.load_context_head_candidates(context_db, "fiction", "room")
    assert all(set(r.keys()) == {"id", "source_msg_id", "active_time"} for r in candidates)
    activity = {r["id"]: r["active_time"] for r in candidates}
    assert activity["linked"] == 1190
    all_heads, all_links = await db.load_context_heads(context_db, "fiction", "room", sorted(activity))
    history_rows = await db.load_committed_context(context_db, "fiction", "room")
    from briefdesk.context.recall import message_node, trim_history
    history = trim_history([message_node(runtime._message(r), burst_id=r["burst_id"],
                                        linked_item_id=r["linked_item_id"]) for r in history_rows])
    reference_heads = runtime._decode_heads([dict(r, active_time=activity[r["id"]]) for r in all_heads], all_links, history)
    expected = ({f"old-{i:02}" for i in range(2, 14)} | {f"equal-{i:02}" for i in range(11)}
                | {"linked"} | {f"late-{i:02}" for i in range(2, 14)})
    loader = AsyncMock(wraps=db.load_context_heads)
    decode_heads = runtime._decode_heads
    decoder = Mock(wraps=decode_heads)
    monkeypatch.setattr(db, "load_context_heads", loader)
    monkeypatch.setattr(runtime, "_decode_heads", decoder)
    await observe_context(b)
    assert loader.await_count == decoder.call_count == 1
    assert set(loader.await_args.args[3]) == expected
    decoded_rows, decoded_links, actual_history = decoder.call_args.args
    assert {r["id"] for r in decoded_rows} == expected
    assert {r["linked_item_id"] for r in decoded_links} == expected
    assert "uncommitted" not in {r["msg_id"] for r in decoded_links}
    # 复用实际选中载荷重建节点，逐锚点比较完整 frame 与采样总体。
    actual_heads = decode_heads(decoded_rows, decoded_links, actual_history)
    for anchor in b.context_handle.current:
        for task in ("recall", "attach"):
            args = (anchor, history, b.context_handle.current)
            assert recall_frame(*args, actual_heads, b.context_policy, task=task) == recall_frame(
                *args, reference_heads, b.context_policy, task=task)
        frame, _ = recall_frame(anchor, history, b.context_handle.current, actual_heads, b.context_policy, task="attach")
        assert len(frame) == 12
    assert [n.raw_id for n in b.context_handle.state.caches[b.context_handle.session].heads] == [
        f"late-{i:02}" for i in range(13, 1, -1)]
    from briefdesk.context.shadow import build_records
    assert writer.call_args.args[0] == build_records(
        b.context_handle.current, history, reference_heads, b.context_policy,
        boot_token=b.context_handle.boot_token, batch_seq=b.context_handle.batch_seq,
        embedding_status=b.shared_embeddings.status, recall_threshold=config.context_recall_threshold,
        attach_threshold=config.context_attach_threshold)


@pytest.mark.parametrize("cache_path", ["warm", "reload", "empty"])
async def test_wide_batch_early_anchor_keeps_committed_candidates(context_db, monkeypatch, tmp_path, cache_path):
    from briefdesk import paths

    iid = await seed_card(context_db, "history")
    await context_db.execute("UPDATE raw_messages SET timestamp=999 WHERE msg_id='history'")
    await context_db.execute("UPDATE items SET msg_time=999 WHERE id=?", (iid,))
    await context_db.commit()
    warm = batch("history", 999)
    await prepare_context(warm)
    await observe_context(warm)
    await publish_context(warm, complete=True)
    state, session = warm.context_handle.state, warm.context_handle.session
    warm.context_handle.release()
    seeds = [message(f"seed-{i}", 19900 + i, sender=f"seed-{i}") for i in range(5)]
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source=m.source, msg_id=m.msg_id, session_id=m.session_id, group_name=m.group_name,
        sender_id=m.sender_id, sender_name=m.sender_name, content=m.content, timestamp=m.timestamp) for m in seeds])
    seed_batch = BatchContext(seeds, _pipeline_client())
    await prepare_context(seed_batch)
    seed_batch.context_handle.release()
    if cache_path == "reload":
        state.needs_reload.add(session)
    elif cache_path == "empty":
        state.caches.clear()
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path)
    current = BatchContext([message("early", 1000), message("late", 20000)], _pipeline_client())
    await prepare_context(current)
    assert current.context_policy.group_kind == "normal"
    await observe_context(current)
    records = [json.loads(line) for path in (tmp_path / "context_shadow").glob("shadow-*.jsonl")
               for line in path.read_text(encoding="utf-8").splitlines()]
    assert records and all(validate_record(r) for r in records)
    early = [r for r in records if r["msg_key"] == boundary_hash("msg", "fiction", "room", "early")]
    assert {(r["task"], r["candidate_key"]) for r in early} == {
        ("recall", boundary_hash("candidate", "fiction", "room", "history")),
        ("attach", boundary_hash("head", "fiction", "room", iid)),
    }
    assert all(r["record_kind"] == "pair" and r["candidate_count"] == 1
               and r["no_candidate_reason"] is None for r in early)
    late = [r for r in records if r["msg_key"] == boundary_hash("msg", "fiction", "room", "late")]
    assert {(r["task"], r["no_candidate_reason"]) for r in late} == {
        ("recall", "empty_history"), ("attach", "no_active_head"),
    }
    assert [n.raw_id for n in state.caches[session].history] == ["history"]


async def test_normal_window_writes_both_zero_candidate_observations(context_db, monkeypatch, tmp_path):
    from briefdesk import paths

    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source="fiction", msg_id=f"raw-{i}", session_id="room", group_name="虚构群", sender_id=f"person-{i}",
        sender_name="甲", content="虚构活动正文", timestamp=1000 + i) for i in range(5)])
    monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    b = batch()
    await prepare_context(b)
    assert b.context_policy.group_kind == "normal"
    await observe_context(b)
    records = [json.loads(line) for path in (tmp_path / "context_shadow").glob("shadow-*.jsonl")
               for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2
    assert {(r["task"], r["no_candidate_reason"]) for r in records} == {
        ("recall", "empty_history"), ("attach", "no_active_head"),
    }
    for r in records:
        assert validate_record(r)
        assert r["record_kind"] == "no_candidate" and r["candidate_count"] == 0
        assert r["candidate_key"] is None and r["score"] is None and r["signals"] is None


@pytest.mark.parametrize("reverse", [False, True])
async def test_db_capacity_publish_reload_frames_and_samples_are_stable(context_db, monkeypatch, reverse):
    state = await get_runtime_state(context_db)
    state.boot_token = "capacity-boot"
    messages = [message(f"m{i:02}", 1000, sender=f"person-{i}") for i in range(65)]
    if reverse:
        messages.reverse()
    for offset in (0, 32):
        chunk = messages[offset:32 if offset == 0 else 65]
        await db.bulk_insert_raw_messages([db.RawMsgInput(
            source=m.source, msg_id=m.msg_id, session_id=m.session_id, group_name=m.group_name,
            sender_id=m.sender_id, sender_name=m.sender_name, content=m.content, timestamp=m.timestamp) for m in chunk])
        b = BatchContext(chunk, _pipeline_client())
        await prepare_context(b)
        await observe_context(b)
        await db.mark_messages_processed([(m.source, m.msg_id, m.content) for m in chunk])
        await publish_context(b, complete=True)
        b.context_handle.release()
    indices = list(range(13))
    if reverse:
        indices.reverse()
    await context_db.executemany(
        "INSERT INTO items(id,category,title,source_quote,source_group,source,source_msg_id,session_id,msg_time,created_at) "
        "VALUES (?,'活动通知','虚构活动','虚构正文','虚构群','fiction',?,'room',1000,'2027-01-01')",
        [(f"h{i:02}", f"m{i:02}") for i in indices])
    await context_db.commit()
    writer = Mock()
    monkeypatch.setattr("briefdesk.context.runtime.append_records", writer)
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    b = batch("z", 1200)
    await prepare_context(b)
    assert b.context_policy.group_kind == "active"
    snapshots = []
    for cache_path in ("warm", "reload", "empty"):
        if cache_path == "reload":
            state.needs_reload.add(b.context_handle.session)
        elif cache_path == "empty":
            state.caches.clear()
        await observe_context(b)
        cache = state.caches[b.context_handle.session]
        assert [n.raw_id for n in cache.history] == [f"m{i:02}" for i in range(1, 65)]
        assert [n.source_msg_id for n in cache.heads] == [f"m{i:02}" for i in range(12, 0, -1)]
        frames, tops = {}, {}
        for task, capacity in (("recall", 64), ("attach", 12)):
            args = (b.context_handle.current[0], cache.history, b.context_handle.current, cache.heads, b.context_policy)
            frames[task] = recall_frame(*args, task=task)[0]
            tops[task] = recall_frame(*args, task=task, top_k=True)[0]
            assert len(frames[task]) == capacity
            assert len(tops[task]) == (8 if task == "recall" else 4)
            assert tops[task] == frames[task][:len(tops[task])]
            prefix = "m" if task == "recall" else "h"
            assert [c.node.raw_id for c in frames[task]] == [f"{prefix}{i:02}" for i in range(1, capacity + 1)]
        records = writer.call_args.args[0]
        assert records and all(validate_record(r) for r in records)
        for task, capacity in (("recall", 64), ("attach", 12)):
            selected = [r for r in records if r["task"] == task]
            assert sum(r["sample_weight"] for r in selected) == capacity
            kind = "candidate" if task == "recall" else "head"
            excluded = boundary_hash(kind, "fiction", "room", "m00" if task == "recall" else "h00")
            assert excluded not in {r["candidate_key"] for r in selected}
            top_keys = {boundary_hash(kind, "fiction", "room", c.node.raw_id) for c in tops[task]}
            assert any(r["candidate_key"] not in top_keys for r in selected)
        def frame_values(scored):
            # 冷读无历史向量时节点可无模型名，比较实际评分及其可用 provenance。
            return {task: [(c.node.raw_id, c.delta_seconds, c.signals, c.score, c.vector_source,
                            c.embedding_model, c.embedding_dim, c.candidate_template_ver) for c in candidates]
                    for task, candidates in scored.items()}

        snapshots.append((frame_values(frames), frame_values(tops), records))
    assert snapshots[0] == snapshots[1] == snapshots[2]


async def test_partial_prepare_failure_keeps_warm_cache_and_recovers_next_batch(context_db, monkeypatch):
    await seed_card(context_db)
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source="fiction", msg_id=f"raw-{i}", session_id="room", group_name="虚构群", sender_id=f"person-{i}",
        sender_name="甲", content="虚构窗口正文", timestamp=900 + i) for i in range(5)])
    warm = batch("warm", 1100)
    await prepare_context(warm)
    await observe_context(warm)
    state, session = warm.context_handle.state, warm.context_handle.session
    old_cache = state.caches[session]
    assert [n.raw_id for n in old_cache.history] == ["head"]
    warm.context_handle.release()
    fetchall = db._fetchall
    failed_queries = 0

    async def fail_raw_neighbor_once(conn, sql, *args, **kwargs):
        nonlocal failed_queries
        if sql.startswith("SELECT msg_id,timestamp FROM raw_messages") and failed_queries == 0:
            failed_queries += 1
            raise RuntimeError("fictional raw neighbor failure")
        return await fetchall(conn, sql, *args, **kwargs)

    monkeypatch.setattr(db, "_fetchall", fail_raw_neighbor_once)
    writer = Mock()
    monkeypatch.setattr("briefdesk.context.runtime.append_records", writer)
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    captured = []
    before_history = []

    class Classifier:
        slot = "classify"
        priority = 0

        async def run(self, b, _ctx):
            captured.append(b)
            b.outcomes = ClassifyOutcome([], [])

    class Terminal:
        slot = "dedup"
        priority = 0

        async def before_run(self, b, _ctx):
            before_history.append({n.raw_id for n in state.caches[session].history})

        async def run(self, b, _ctx):
            pass

    stages.reset()
    stages.set_context(Mock())
    stages.register_stage(Classifier())
    stages.register_stage(Terminal())
    client = _pipeline_client()
    client.name = "fiction"
    try:
        assert await pipeline.process_all_batches([message("broken", 1200)], client) is True
        broken = captured[0]
        assert failed_queries == 1 and broken.context_policy.group_kind == "normal"
        assert not broken.context_handle.prepared and broken.context_handle.current == ()
        assert broken.snapshot_epoch is None and session in state.needs_reload
        assert state.caches[session] is old_cache and before_history == [{"head"}]
        writer.assert_not_called()
        assert await db.are_messages_processed("fiction", ["broken"]) == {"broken"}
        assert await pipeline.process_all_batches([message("following", 1201)], client) is True
        assert before_history[1] == {"head", "broken"}
        assert captured[1].context_handle.prepared
        assert {n.raw_id for n in state.caches[session].history} == {"head", "broken", "following"}
        assert session not in state.needs_reload and writer.call_count == 1
        assert await db.are_messages_processed("fiction", ["broken", "following"]) == {"broken", "following"}
        assert not pipeline._session_commit_tails
    finally:
        stages.reset()


async def test_publish_after_lru_eviction_preserves_reload_and_committed_history(context_db, monkeypatch):
    from briefdesk.types import InternalMessage

    monkeypatch.setattr(config, "context_shadow_enabled", True)
    head_id = await seed_card(context_db, "head")
    current = message("current", 1100)
    await db.bulk_insert_raw_messages([db.RawMsgInput(
        source=current.source, msg_id=current.msg_id, session_id=current.session_id,
        group_name=current.group_name, sender_id=current.sender_id, sender_name=current.sender_name,
        content=current.content, timestamp=current.timestamp)])
    await db.mark_message_processed("fiction", "current", current.content)
    state = await get_runtime_state(context_db)
    room, other = ("fiction", "room"), ("fiction", "other")
    for session in (room, other):
        stats = SessionStats()
        for i in range(5):
            stats.observe(("fiction", f"seed-{i}"), 900 + i, None, 10)
        state.stats[session] = stats

    b = BatchContext([current], _pipeline_client("fiction"))
    await prepare_context(b)
    await observe_context(b)
    assert b.context_policy.group_kind != "announcement"
    assert {n.raw_id for n in state.caches[room].history} == {"head", "current"}
    assert room not in state.needs_reload

    monkeypatch.setattr("briefdesk.context.runtime.SESSION_CAPACITY", 1)
    await context_db.execute(
        "INSERT INTO sessions(source,session_id,name,is_group,enabled) VALUES ('fiction','other','虚构群',1,1)")
    await context_db.commit()
    other_message = InternalMessage(
        "other-current", "虚构社团消息", "乙", "other-person", "other", "虚构群", 1150, source="fiction")
    other_batch = BatchContext([other_message], _pipeline_client("fiction"))
    await prepare_context(other_batch)
    await observe_context(other_batch)
    assert other_batch.context_policy.group_kind != "announcement"
    assert room not in state.caches
    assert set(state.caches) == {other}
    other_batch.context_handle.release()

    await publish_context(b, complete=True)
    assert room not in state.caches
    assert room in state.needs_reload
    assert len(state.caches) <= 1
    b.context_handle.release()

    following = BatchContext([message("following", 1201)], _pipeline_client("fiction"))
    await prepare_context(following)
    await observe_context(following)
    history = {(n.source, n.raw_id) for n in state.caches[room].history}
    heads = {(n.source, n.raw_id) for n in state.caches[room].heads}
    assert history == {("fiction", "head"), ("fiction", "current")}
    assert heads == {("fiction", head_id)}
    assert len(state.caches) <= 1

    state.caches.pop(room)
    state.needs_reload.add(room)
    await observe_context(following)
    assert {(n.source, n.raw_id) for n in state.caches[room].history} == history
    assert {(n.source, n.raw_id) for n in state.caches[room].heads} == heads
    assert len(state.caches) <= 1
    following.context_handle.release()


async def test_prepare_is_private_and_publish_requires_original_epoch(context_db):
    b = batch()
    await prepare_context(b)
    h = b.context_handle
    assert h.active and h.current
    assert not h.state.caches
    await observe_context(b)
    assert not h.state.caches[h.session].history
    bump_context_cache_epoch()
    await publish_context(b, complete=True)
    assert h.session in h.state.needs_reload
    assert not h.state.caches[h.session].history
    await db.mark_message_processed("fiction", "current", "虚构正文")
    await observe_context(b)
    await publish_context(b, complete=True)
    assert [n.raw_id for n in h.state.caches[h.session].history] == ["current"]
    h.release()


async def test_global_epoch_clears_all_sessions_but_not_other_database(context_db):
    await seed_card(context_db)
    b = batch()
    await prepare_context(b)
    await observe_context(b)
    state = b.context_handle.state
    other_key = ("fiction", "other-room")
    state.caches[other_key] = SessionCache(state.caches[("fiction", "room")].history)
    other_connection = await aiosqlite.connect(":memory:")
    try:
        other = await get_runtime_state(other_connection)
        other.caches[other_key] = SessionCache(state.caches[other_key].history)
        await db.delete_items([r["id"] for r in await db._fetchall(context_db, "SELECT id FROM items")])
        await observe_context(b)
        assert other_key not in state.caches
        assert not state.caches[("fiction", "room")].history
        assert other.caches[other_key].history
    finally:
        await reset_context_runtime_state(connection=other_connection)
        await other_connection.close()


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("mutation", ["delete", "keep", "merge"])
async def test_q_waits_for_storage_transaction_and_sees_only_committed_state(context_db, monkeypatch, rollback, mutation):
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    iid = await seed_card(context_db)
    survivor = await seed_card(context_db, "survivor") if mutation == "merge" else None
    b = batch()
    await prepare_context(b)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delete_transaction():
        async with db.storage_lock:
            try:
                async with db.atomic_transaction(context_db):
                    if mutation == "delete":
                        await context_db.execute("DELETE FROM message_context_meta WHERE linked_item_id=?", (iid,))
                    else:
                        await context_db.execute("UPDATE message_context_meta SET linked_item_id=? WHERE linked_item_id=?",
                                                 (survivor or "", iid))
                    entered.set()
                    await release.wait()
                    if mutation == "delete":
                        await context_db.execute("DELETE FROM raw_messages WHERE msg_id='head'")
                    await context_db.execute("DELETE FROM items WHERE id=?", (iid,))
                    if rollback:
                        raise ValueError("rollback")
            except ValueError:
                pass
            finally:
                bump_context_cache_epoch()

    mutation_task = asyncio.create_task(delete_transaction())
    await entered.wait()
    q = asyncio.create_task(observe_context(b))
    await asyncio.sleep(0)
    assert not q.done()
    release.set()
    await mutation_task
    await q
    raw = await db._fetchone(context_db, "SELECT msg_id FROM raw_messages WHERE msg_id='head'")
    meta = await db._fetchone(context_db,
        "SELECT linked_item_id FROM message_context_meta WHERE msg_id='head'")
    item = await db._fetchone(context_db, "SELECT id FROM items WHERE id=?", (iid,))
    assert (item is not None) is rollback
    if mutation == "delete" and not rollback:
        assert raw is None and meta is None
    else:
        assert raw is not None and meta is not None
        assert meta[0] == (iid if rollback else survivor or "")
    if survivor:
        assert await db._fetchone(context_db, "SELECT id FROM items WHERE id=?", (survivor,))
    cache = b.context_handle.state.caches[("fiction", "room")]
    history = {n.raw_id: n for n in cache.history}
    if rollback:
        assert history["head"].linked_item_id == iid
    elif mutation == "delete":
        assert "head" not in history
    else:
        assert history["head"].linked_item_id == (survivor or "")
    head_ids = {n.raw_id for n in cache.heads}
    assert (iid in head_ids) is rollback
    if survivor:
        assert survivor in head_ids


async def test_connection_identity_and_reset_drops_inflight_embedding(context_db, monkeypatch):
    # 足够的窗口输入避免冷启动公告策略跳过送嵌。
    state = await get_runtime_state(context_db)
    stats = SessionStats()
    for i in range(5):
        stats.observe(("fiction", f"seed{i}"), 1000 + i, None, 10)
    state.stats[("fiction", "room")] = stats
    entered = asyncio.Event()
    release = asyncio.Event()

    async def embed(_texts):
        entered.set()
        await release.wait()
        return [[1., 0., 0.]]

    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    monkeypatch.setattr(ai_ports, "embed_texts", embed)
    b = batch()
    task = asyncio.create_task(prepare_context(b))
    await entered.wait()
    monkeypatch.setattr(config, "db_path", "fictional-other-path.sqlite")
    assert await get_runtime_state(context_db) is state
    await reset_context_runtime_state(connection=context_db)
    fresh = await get_runtime_state(context_db)
    assert fresh is not state
    release.set()
    await task
    assert not b.context_handle.active
    assert b.shared_embeddings is None
    assert not fresh.dimensions and not state.dimensions
    assert announcements.get_announcements() == []


@pytest.mark.parametrize("phase", ["qualification", "seed", "committed"])
async def test_reset_during_core_read_cannot_install_old_batch(context_db, monkeypatch, phase):
    entered, release = asyncio.Event(), asyncio.Event()
    b = batch()
    if phase == "committed":
        await prepare_context(b)
    name = {"qualification": "_fetchone", "seed": "load_context_seed",
            "committed": "load_committed_context"}[phase]
    original = getattr(db, name)
    previous_cache = b.shared_embeddings

    async def delayed(*args, **kwargs):
        result = await original(*args, **kwargs)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(db, name, delayed)
    task = asyncio.create_task(observe_context(b) if phase == "committed" else prepare_context(b))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        old = b.context_handle.state
        await reset_context_runtime_state(connection=context_db)
        fresh = await get_runtime_state(context_db)
        release.set()
        await task
        assert old is not fresh and not old.active and old.active_handles == 0
        assert not b.context_handle.active
        assert not fresh.stats and not fresh.caches and not fresh.dimensions
        assert not old.stats and not old.caches and not old.dimensions
        assert b.shared_embeddings is previous_cache
        assert announcements.get_announcements() == []
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("enabled,is_group,is_official", [(0, 1, 0), (1, 0, 0), (1, 1, 1)])
async def test_scope_gate_skips_metadata_stats_embedding_and_shadow(context_db, monkeypatch,
                                                                 enabled, is_group, is_official):
    await context_db.execute("UPDATE sessions SET enabled=?,is_group=?,is_official=?",
                             (enabled, is_group, is_official))
    await context_db.commit()
    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    embedding = AsyncMock()
    shadow = Mock()
    monkeypatch.setattr(ai_ports, "embed_texts", embedding)
    monkeypatch.setattr("briefdesk.context.runtime.append_records", shadow)
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    b = batch()
    await prepare_context(b)
    await observe_context(b)
    b.outcomes = ClassifyOutcome([], [])
    await pipeline._mark_skipped(b, set())
    assert not b.context_meta and b.context_policy is None and b.context_handle is None
    assert not (await get_runtime_state(context_db)).stats
    embedding.assert_not_awaited()
    shadow.assert_not_called()
    assert not await db._fetchall(context_db, "SELECT * FROM message_context_meta")


@pytest.mark.parametrize("operation", ["delete", "keep", "purge", "category", "merge"])
@pytest.mark.parametrize("committed", [True, False])
async def test_q_reloads_real_state_after_mutation_ack_failure(context_db, monkeypatch, operation, committed):
    from tests.test_context_db import merge_cards

    monkeypatch.setattr(config, "context_shadow_enabled", True)
    absorb = await seed_card(context_db, "absorb")
    survivor = await seed_card(context_db, "survivor")
    if operation == "purge":
        await context_db.execute("UPDATE items SET is_verified=-1,verified_at='2000-01-01' WHERE id=?", (absorb,))
        await context_db.commit()
    b = batch()
    await prepare_context(b)
    await observe_context(b)
    state, session = b.context_handle.state, b.context_handle.session
    assert next(n for n in state.caches[session].history if n.raw_id == "absorb").linked_item_id == absorb
    category = await db._fetchone(context_db, "SELECT id FROM categories WHERE name='活动通知'")
    commit = context_db.commit

    async def lost_ack():
        if committed:
            await commit()
        raise asyncio.CancelledError()

    action = {
        "delete": lambda: db.delete_items([absorb]),
        "keep": lambda: db.delete_items([absorb], keep_raw_messages=True),
        "purge": lambda: db.purge_expired_ignored(1),
        "category": lambda: db.delete_category(category[0], True),
        "merge": lambda: merge_cards(survivor, absorb),
    }[operation]
    with monkeypatch.context() as patcher:
        patcher.setattr(context_db, "commit", lost_ack)
        async with db.storage_lock:
            with pytest.raises(asyncio.CancelledError):
                await action()
    await observe_context(b)
    history = {n.raw_id: n for n in state.caches[session].history}
    if not committed:
        assert history["absorb"].linked_item_id == absorb
    elif operation in ("delete", "purge", "category"):
        assert "absorb" not in history
    else:
        assert history["absorb"].linked_item_id == (survivor if operation == "merge" else "")
    head_ids = {n.raw_id for n in state.caches[session].heads}
    if committed or operation == "purge":
        assert absorb not in head_ids
    else:
        assert absorb in head_ids


async def test_state_soft_limit_protects_dirty_and_active_work(context_db):
    protected = await get_runtime_state(context_db)
    protected.active_handles = 1
    connections = []
    try:
        for i in range(8):
            conn = await aiosqlite.connect(":memory:")
            connections.append(conn)
            state = await get_runtime_state(conn)
            stats = SessionStats()
            stats.observe(("fiction", str(i)), 1000, None, 5)
            state.stats[("fiction", "room")] = stats
        assert len(_STATES) == 9
        assert protected.active and protected.connection is context_db
        assert await get_runtime_state(context_db) is protected
    finally:
        await reset_context_runtime_state(all_databases=True)
        for conn in connections:
            await conn.close()


async def test_flush_singleflight_dirty_sequence_failure_and_policy(context_db, monkeypatch):
    b = batch()
    await prepare_context(b)
    state = b.context_handle.state
    stats = state.stats[b.context_handle.session]
    policy = stats.policy()
    original = db.upsert_context_stats
    entered = asyncio.Event()
    release = asyncio.Event()
    count = 0

    async def delayed(*args):
        nonlocal count
        count += 1
        entered.set()
        await release.wait()
        await original(*args)

    monkeypatch.setattr(db, "upsert_context_stats", delayed)
    flushing = asyncio.create_task(maybe_flush_context_stats(force=True))
    await entered.wait()
    await maybe_flush_context_stats(force=True)
    assert count == 1
    note_committed_card(b, "card", (("fiction", "current"),), 1100)
    release.set()
    await flushing
    assert stats.last_flushed_seq < stats.dirty_seq
    monkeypatch.setattr(db, "upsert_context_stats", original)
    await maybe_flush_context_stats(force=True)
    assert stats.last_flushed_seq == stats.dirty_seq
    assert stats.policy() == policy
    stats.observe(("fiction", "new"), 1110, None, 5)
    monkeypatch.setattr(db, "upsert_context_stats", AsyncMock(side_effect=OSError()))
    with pytest.raises(OSError):
        await maybe_flush_context_stats(force=True)
    assert state.dirty and not state.flush_lock.locked()


async def test_cold_seed_uses_storage_boundary_and_batch_attribute_priority(context_db):
    anchor = 5000
    await db.upsert_context_stats(context_db, [("fiction", "room", 99, 99, 0, 0, 0, anchor)])
    for mid, ts, sender in (("outside", 3170, "person"), ("lookback", 3171, "person"),
                            ("edge", 3200, "person"), ("inside", 3201, "person"),
                            ("anchor", 5000, "other")):
        await db.bulk_insert_raw_messages([db.RawMsgInput(
            source="fiction", msg_id=mid, session_id="room", group_name="群", sender_id=sender,
            sender_name="甲", content="原文", timestamp=ts)])
    await db.mark_message_processed("fiction", "inside", "种子富化正文")
    msg = message("inside", 3201, text="本批最终富化正文优先")
    b = BatchContext([msg], _pipeline_client())
    await prepare_context(b)
    stats = b.context_handle.state.stats[("fiction", "room")]
    assert stats.anchor == anchor
    assert {k[1] for k in stats.observed} == {"lookback", "edge", "inside", "anchor"}
    assert stats.observed[("fiction", "inside")].attrs_source == "batch_enriched"
    assert stats.snapshot()["msg_per_hour"] == 4
    assert stats.snapshot()["avg_len"] == (len(msg.content) + 2) / 2
    assert stats.snapshot()["burst_rate"] == 0.5
    assert b.context_policy.anchor == anchor
    assert b.context_policy.group_kind == "announcement"


async def test_reset_waits_for_inflight_flush_and_cancelled_flush_keeps_dirty(context_db, monkeypatch):
    b = batch()
    await prepare_context(b)
    state = b.context_handle.state
    original = db.upsert_context_stats
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        entered.set()
        await release.wait()
        await original(*args)

    with monkeypatch.context() as patcher:
        patcher.setattr(db, "upsert_context_stats", delayed)
        flushing = asyncio.create_task(maybe_flush_context_stats(force=True))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            flushing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await flushing
            assert state.dirty and not state.flush_lock.locked()
        finally:
            release.set()
            await asyncio.gather(flushing, return_exceptions=True)
        entered.clear()
        release.clear()
        flushing = asyncio.create_task(maybe_flush_context_stats(force=True))
        reset = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            reset = asyncio.create_task(reset_context_runtime_state(connection=context_db))
            await asyncio.sleep(0)
            assert not reset.done() and state.active
            release.set()
            await flushing
            await reset
            assert not state.active and not state.stats
            assert id(context_db) not in _STATES
            assert await db._fetchone(context_db, "SELECT 1 FROM session_context_stats")
        finally:
            release.set()
            await asyncio.gather(flushing, *([reset] if reset else []), return_exceptions=True)


async def test_ninth_state_keeps_active_embedding_handle_working(context_db, monkeypatch):
    state = await get_runtime_state(context_db)
    stats = SessionStats()
    for i in range(5):
        stats.observe(("fiction", f"seed-{i}"), 1000 + i, None, 10)
    state.stats[("fiction", "room")] = stats
    entered, release = asyncio.Event(), asyncio.Event()

    async def embed(_texts):
        entered.set()
        await release.wait()
        return [[1., 0.]]

    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: "model")
    monkeypatch.setattr(ai_ports, "embed_texts", embed)
    b = batch()
    preparing = asyncio.create_task(prepare_context(b))
    connections = []
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for i in range(8):
            conn = await aiosqlite.connect(":memory:")
            connections.append(conn)
            other = await get_runtime_state(conn)
            other.active_handles = 1
        assert len(_STATES) == 9 and b.context_handle.active
        release.set()
        await preparing
        assert b.shared_embeddings.lookup(b.messages[0].content, "model") == (1., 0.)
        assert state.dimensions[("model", "msg-content-v1")] == 2
        note_committed_card(b, "fiction-card", (("fiction", "current"),), 1100)
        assert state.stats[("fiction", "room")].events
    finally:
        release.set()
        await asyncio.gather(preparing, return_exceptions=True)
        await reset_context_runtime_state(all_databases=True)
        for conn in connections:
            await conn.close()


@pytest.mark.parametrize("after_result", ["success", "failure", "cancel"])
async def test_ordered_pipeline_publishes_after_after_run_only(context_db, monkeypatch, after_result):
    stages.reset()
    stages.set_context(Mock())
    entered = asyncio.Event()
    release = asyncio.Event()
    seen = []
    batches = []

    class Classifier:
        slot = "classify"
        priority = 0

        async def run(self, b, _ctx):
            assert b.context_handle is not None
            b.outcomes = ClassifyOutcome([], [])

    class Terminal:
        slot = "dedup"
        priority = 0

        async def before_run(self, b, _ctx):
            batches.append(b)
            state = b.context_handle.state
            seen.append([n.raw_id for n in state.caches[("fiction", "room")].history])

        async def run(self, _b, _ctx):
            pass

        async def after_run(self, b, _ctx):
            if b.messages[0].msg_id == "a":
                entered.set()
                await release.wait()
                if after_result == "failure":
                    raise RuntimeError("fictional after failure")
                if after_result == "cancel":
                    raise asyncio.CancelledError()

    stages.register_stage(Classifier())
    stages.register_stage(Terminal())
    monkeypatch.setattr(pipeline, "get_enabled_sessions", AsyncMock(return_value=[{"session_id": "room"}]))
    client = _pipeline_client()
    client.name = "fiction"
    a = asyncio.create_task(pipeline.process_all_batches([message("a", 1000)], client))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        b = asyncio.create_task(pipeline.process_all_batches([message("b", 1001)], client))
        await asyncio.sleep(0)
        assert len(seen) == 1 and seen[0] == []
        assert batches[0].context_handle.state.caches[("fiction", "room")].history == ()
        release.set()
        results = await asyncio.gather(a, b, return_exceptions=True)
        if after_result == "success":
            assert results[0] is True
        else:
            assert isinstance(results[0], asyncio.CancelledError if after_result == "cancel" else RuntimeError)
        assert results[1] is True
        assert seen[1] == ["a"]
        assert all(not b.context_handle.active for b in batches)
    finally:
        release.set()
        await asyncio.gather(a, return_exceptions=True)
        stages.reset()


async def test_unknown_commit_diagnostic_does_not_count_confirmed_results(context_db):
    b = batch()
    await prepare_context(b)
    invalidate_batch(b, uncertain=True)
    stats = b.context_handle.state.stats[("fiction", "room")]
    assert stats.snapshot()["card_rate"] == 0
    assert ("fiction", "room") in b.context_handle.state.needs_reload


@pytest.mark.parametrize("failure", ["none", "prepare", "observe", "shadow", "embedding_timeout"])
@pytest.mark.parametrize("shadow_enabled", [False, True])
async def test_context_sidepath_does_not_change_cards_or_notifications(context_db, monkeypatch, failure, shadow_enabled):
    from briefdesk.plugins.dedup.plugin import DedupPlugin

    state = await get_runtime_state(context_db)
    stats = SessionStats()
    for i in range(5):
        stats.observe(("fiction", f"seed{i}"), 900 + i, None, 10)
    state.stats[("fiction", "room")] = stats
    monkeypatch.setattr(config, "context_shadow_enabled", shadow_enabled)
    notification = AsyncMock()
    monkeypatch.setattr(pipeline, "publish_items_updated", notification)
    writer = Mock(side_effect=OSError("fictional shadow failure") if failure == "shadow" else None)
    monkeypatch.setattr("briefdesk.context.runtime.append_records", writer)
    if failure == "embedding_timeout":
        async def pending(_texts):
            await asyncio.Event().wait()

        monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
        monkeypatch.setattr(ai_ports, "embed_texts", pending)
        monkeypatch.setattr("briefdesk.context.embedding.PREEMBED_TIMEOUT_SECONDS", 0.01)
    if failure in ("prepare", "observe"):
        monkeypatch.setattr(pipeline, f"{failure}_context", AsyncMock(side_effect=RuntimeError("fictional sidepath failure")))

    class Classifier:
        slot = "classify"
        priority = 0

        async def run(self, b, _ctx):
            if failure == "embedding_timeout":
                assert b.shared_embeddings.status == "unavailable" and not b.shared_embeddings.vectors
            b.outcomes = ClassifyOutcome([ClassifyResult(0, category="活动通知", summary="虚构标题", quote="虚构正文")], [])

    terminal = DedupPlugin()
    terminal._engine = Mock(preembed_batch=AsyncMock(return_value=None),
                            check_dedup=AsyncMock(return_value=DedupResult(False)),
                            flush_pending_embeddings=AsyncMock())
    stages.reset()
    stages.set_context(Mock())
    stages.register_stage(Classifier())
    stages.register_stage(terminal)
    client = _pipeline_client()
    client.name = "fiction"
    try:
        assert await asyncio.wait_for(pipeline.process_all_batches([message("current", 1000)], client), 5) is True
        row = await db._fetchone(context_db, "SELECT title,category,source_quote,source_msg_id FROM items")
        assert tuple(row) == ("虚构标题", "活动通知", "虚构社团招募志愿者", "current")
        assert await db.are_messages_processed("fiction", ["current"]) == {"current"}
        assert notification.await_count == 1
        assert notification.await_args.args[0]["inserted"] == 1
        assert bool(writer.call_count) is (shadow_enabled and failure not in ("prepare", "observe"))
        assert not pipeline._session_commit_tails
    finally:
        stages.reset()


@pytest.mark.parametrize("failed", [False, True])
async def test_short_or_failed_batch_respects_terminal_metadata(context_db, monkeypatch, failed):
    seen = []

    class Classifier:
        slot = "classify"
        priority = 0

        async def run(self, b, _ctx):
            assert failed
            b.outcomes = ClassifyOutcome([], [0])

    class Terminal:
        slot = "dedup"
        priority = 0

        async def before_run(self, b, _ctx):
            seen.append(b)
            assert b.context_handle is not None and b.snapshot_epoch is not None

        async def run(self, b, _ctx):
            pass

    stages.reset()
    stages.set_context(Mock())
    stages.register_stage(Classifier())
    stages.register_stage(Terminal())
    client = _pipeline_client()
    client.name = "fiction"
    try:
        result = await pipeline.process_all_batches([message("current", 1000, text="分类失败的虚构正文" if failed else "改明晚")], client)
        assert result is not failed
        assert bool(await db._fetchone(context_db, "SELECT 1 FROM processed_messages")) is not failed
        assert bool(await db._fetchone(context_db, "SELECT 1 FROM message_context_meta")) is not failed
        assert len(seen) == 1
        if not failed:
            assert seen[0].classify_skipped_indexes == {0}
    finally:
        stages.reset()


@pytest.mark.parametrize("sender_id,raw_name,item_name,expected", [
    ("  person  ", "甲", "乙", ("id", "person")),
    ("", "甲", " 乙 ", ("name", "乙")),
    ("  ", "甲", "乙", ("name", "乙")),
    ("", "甲", "未知", None), ("", "甲", "", None),
])
async def test_head_sender_evidence_uses_burst_identity_rules(context_db, monkeypatch, sender_id, raw_name, item_name, expected):
    monkeypatch.setattr(config, "context_shadow_enabled", True)
    iid = await seed_card(context_db)
    await context_db.execute("UPDATE raw_messages SET sender_id=?,sender_name=?", (sender_id, raw_name))
    await context_db.execute("UPDATE items SET sender_name=? WHERE id=?", (item_name, iid))
    await context_db.commit()
    b = batch()
    await prepare_context(b)
    await observe_context(b)
    assert b.context_handle.state.caches[("fiction", "room")].heads[0].sender_key == expected
    # 头消息不在同一会话时，卡片显示名不得单独冒充发送者证据。
    await context_db.execute("UPDATE raw_messages SET session_id='elsewhere' WHERE msg_id='head'")
    await context_db.commit()
    await observe_context(b)
    assert b.context_handle.state.caches[("fiction", "room")].heads[0].sender_key is None


@pytest.mark.parametrize("point", ["q", "before", "storage", "after"])
@pytest.mark.parametrize("operation", ["delete", "keep", "merge"])
async def test_mutation_anywhere_after_q_forces_reload_before_publication(context_db, monkeypatch, point, operation):
    from tests.test_context_db import merge_cards

    monkeypatch.setattr(config, "context_shadow_enabled", True)
    absorb = await seed_card(context_db, "absorb")
    survivor = await seed_card(context_db, "survivor")
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: "model")
    await context_db.executemany(
        "INSERT INTO item_embeddings VALUES (?,?,?,?)",
        [(iid, "model", "[1,0]", "2027-01-01") for iid in (absorb, survivor)])
    await context_db.commit()
    entered, release = asyncio.Event(), asyncio.Event()
    captured = []

    async def mutate():
        async def action():
            if operation == "merge":
                await merge_cards(survivor, absorb)
            else:
                await db.delete_items([absorb], keep_raw_messages=operation == "keep")
        if point == "storage":
            assert db.storage_lock.locked()
            await action()
        else:
            async with db.storage_lock:
                await action()

    class Classifier:
        slot = "classify"
        priority = 0

        async def run(self, b, _ctx):
            b.outcomes = ClassifyOutcome([], [])

    class Terminal:
        slot = "dedup"
        priority = 0

        async def before_run(self, b, _ctx):
            captured.append(b)
            if point == "before":
                await mutate()

        async def run(self, b, _ctx):
            if point == "storage":
                await mutate()

        async def after_run(self, b, _ctx):
            if point == "after":
                entered.set()
                await release.wait()

    original_q = pipeline.observe_context

    async def observe_then_mutate(b):
        await original_q(b)
        assert b.snapshot_epoch == get_context_cache_epoch()
        if point == "q":
            await mutate()

    monkeypatch.setattr(pipeline, "observe_context", observe_then_mutate)
    stages.reset()
    stages.set_context(Mock())
    stages.register_stage(Classifier())
    stages.register_stage(Terminal())
    client = _pipeline_client()
    client.name = "fiction"
    task = asyncio.create_task(pipeline.process_all_batches([message("current", 1100)], client))
    try:
        if point == "after":
            await asyncio.wait_for(entered.wait(), 5)
            await mutate()
            release.set()
        assert await task is True
        b = captured[0]
        state, session = b.context_handle.state, b.context_handle.session
        assert b.snapshot_epoch != get_context_cache_epoch()
        assert session in state.needs_reload
        assert "current" not in {n.raw_id for n in state.caches[session].history}
        following = batch("following", 1101)
        await prepare_context(following)
        await observe_context(following)
        history = {n.raw_id: n for n in state.caches[session].history}
        assert "current" in history
        if operation == "delete":
            assert "absorb" not in history
        else:
            assert history["absorb"].linked_item_id == (survivor if operation == "merge" else "")
        heads = {h.raw_id: h for h in state.caches[session].heads}
        assert absorb not in heads
        assert heads[survivor].vector == (None if operation == "merge" else (1., 0.))
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        stages.reset()
