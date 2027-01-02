"""主连接身份隔离的关联运行时与管道旁路编排。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field, replace
from itertools import islice
from types import MappingProxyType

import aiosqlite

from briefdesk import ai_ports, announcements, db, telemetry
from briefdesk.burst import burst_sender_key
from briefdesk.config import config
from briefdesk.context.embedding import prepare_embeddings
from briefdesk.context.invalidation import get_context_cache_epoch
from briefdesk.context.recall import (
    HEAD_CAPACITY,
    SESSION_CAPACITY,
    ContextNode,
    active_heads,
    display_token,
    extract_mentions,
    features,
    message_node,
    trim_history,
)
from briefdesk.context.shadow import append_records, build_records
from briefdesk.context.stats import STATS_FLUSH_INTERVAL_SECONDS, SessionStats
from briefdesk.context.types import (
    CARD_TEMPLATE_V1,
    BatchEmbeddingCache,
    MessageContextMeta,
    MessageKey,
    valid_vector,
)
from briefdesk.types import BatchContext, InternalMessage

logger = logging.getLogger(__name__)
STATE_SOFT_LIMIT = 8


@dataclass
class SessionCache:
    history: tuple[ContextNode, ...] = ()
    heads: tuple[ContextNode, ...] = ()


@dataclass(eq=False)
class RuntimeState:
    connection: aiosqlite.Connection | None
    boot_token: str = field(default_factory=lambda: uuid.uuid4().hex)
    epoch: int = 0
    active: bool = True
    batch_seq: int = 0
    active_handles: int = 0
    cache_epoch: int = -1
    caches: OrderedDict[tuple[str, str], SessionCache] = field(default_factory=OrderedDict)
    needs_reload: set[tuple[str, str]] = field(default_factory=set)
    stats: dict[tuple[str, str], SessionStats] = field(default_factory=dict)
    dimensions: dict[tuple[str, str], int] = field(default_factory=dict)
    dimension_mismatches: set[tuple[str, str]] = field(default_factory=set)
    stored_dimensions: frozenset[int] | None = None
    dimensions_model: str | None = None
    dimensions_epoch: int = -1
    owner: object = field(default_factory=object)
    flush_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_flush_attempt_monotonic: float = float("-inf")

    @property
    def dirty(self) -> bool:
        return any(s.dirty_seq > s.last_flushed_seq for s in self.stats.values())


@dataclass(eq=False)
class BatchHandle:
    state: RuntimeState
    connection: aiosqlite.Connection
    epoch: int
    boot_token: str
    batch_seq: int
    session: tuple[str, str]
    released: bool = False
    prepared: bool = False
    current: tuple[ContextNode, ...] = ()
    links: dict[MessageKey, str] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        s = self.state
        return (not self.released and s.active and s.epoch == self.epoch
                and s.boot_token == self.boot_token and s.connection is self.connection
                and _STATES.get(id(self.connection)) is s)

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.state.active_handles = max(0, self.state.active_handles - 1)


_STATES: OrderedDict[int, RuntimeState] = OrderedDict()


async def get_runtime_state(connection: aiosqlite.Connection) -> RuntimeState:
    key = id(connection)
    state = _STATES.get(key)
    if state is not None and state.connection is connection and state.active:
        _STATES.move_to_end(key)
        return state
    if len(_STATES) >= STATE_SOFT_LIMIT:
        for old in tuple(_STATES.values()):
            if not old.dirty and not old.flush_lock.locked() and old.active_handles == 0:
                await _retire(old)
                break
        else:
            telemetry.record("context.runtime_state_limit_exceeded")
            logger.warning("关联运行时软上限暂超：保留脏状态和在途批次")
    # 清理公告可能让另一个调用先安装同一连接。
    state = _STATES.get(key)
    if state is None:
        state = RuntimeState(connection)
        _STATES[key] = state
    return state


async def _retire(state: RuntimeState) -> None:
    state.active = False
    state.epoch += 1
    if state.connection is not None:
        _STATES.pop(id(state.connection), None)
    state.caches.clear()
    state.stats.clear()
    state.dimensions.clear()
    state.dimension_mismatches.clear()
    state.stored_dimensions = None
    state.dimensions_model = None
    state.dimensions_epoch = -1
    state.needs_reload.clear()
    state.active_handles = 0
    state.connection = None
    await announcements.cleanup_owner(state.owner)


async def reset_context_runtime_state(
    *, connection: aiosqlite.Connection | None = None, all_databases: bool = False,
) -> None:
    if all_databases:
        states = tuple(_STATES.values())
    else:
        conn = connection if connection is not None else await db.get_db()
        value = _STATES.get(id(conn))
        states = (value,) if value is not None and value.connection is conn else ()
    for state in states:
        async with state.flush_lock:
            await _retire(state)


def _message(row, *, content_key: str = "context_content") -> InternalMessage:
    return InternalMessage(
        source=row["source"], msg_id=row["msg_id"], session_id=row["session_id"],
        content=row[content_key], sender_id=row["sender_id"] or "",
        sender_name=row["sender_name"] or "", group_name="", timestamp=row["timestamp"],
        reply_to_msg_id=row["reply_to_msg_id"] if "reply_to_msg_id" in row.keys() else "",  # noqa: SIM118 — sqlite Row 的 in 比较值
    )


async def prepare_context(batch: BatchContext) -> None:
    """前置阶段：只观察输入，不发布历史，也不计算最终影子候选。"""
    if not batch.messages:
        return
    connection = await db.get_db()
    msg = batch.messages[0]
    session = (msg.source, msg.session_id)
    state = await get_runtime_state(connection)
    state.batch_seq += 1
    handle = BatchHandle(state, connection, state.epoch, state.boot_token, state.batch_seq, session)
    state.active_handles += 1
    batch.context_handle = handle
    async with db.storage_lock:
        if not handle.active:
            return
        row = await db._fetchone(connection,
            "SELECT enabled,is_group,is_official FROM sessions WHERE source=? AND session_id=?", session)
        if not handle.active:
            return
    if not row or not row["enabled"] or not row["is_group"] or row["is_official"]:
        batch.shared_embeddings = BatchEmbeddingCache(status="disabled")
        handle.release()
        batch.context_handle = None
        return
    max_ts = max((m.timestamp for m in batch.messages if m.timestamp > 0), default=0)
    seed_rows: list[aiosqlite.Row] = []
    stored_dims: set[int] = set()
    async with db.storage_lock:
        if not handle.active:
            return
        if session not in state.stats:
            seed_anchor, seed_rows = await db.load_context_seed(connection, *session, max_ts)
            if not handle.active:
                return
            stats = state.stats.setdefault(session, SessionStats(anchor=seed_anchor))
        else:
            stats = state.stats[session]
        if ai_ports.is_embedding_enabled():
            model = ai_ports.embed_model_name()
            dimensions_epoch = get_context_cache_epoch()
            if (state.stored_dimensions is None or state.dimensions_model != model
                    or state.dimensions_epoch != dimensions_epoch):
                stored_dims = await db.context_embedding_dimensions(connection, model)
                if not handle.active:
                    return
                state.stored_dimensions = frozenset(stored_dims)
                state.dimensions_model = model
                state.dimensions_epoch = dimensions_epoch
            else:
                stored_dims = set(state.stored_dimensions)
    for row in seed_rows:
        seed = _message(row)
        stats.observe((seed.source, seed.msg_id), seed.timestamp, burst_sender_key(seed),
                      len(seed.content.strip()), "seed_enriched" if row["has_enriched"] else "seed_raw")
    meta = {}
    for unit in batch.effective_units():
        for member in unit.member_msgs:
            if (member.source, member.session_id) != session:
                continue
            key = (member.source, member.msg_id)
            meta[key] = MessageContextMeta(
                *key, member.session_id, member.reply_to_msg_id, extract_mentions(member.content),
                unit.unit_id if len(unit.member_msgs) > 1 else "",
            )
            stats.observe(key, member.timestamp, burst_sender_key(member), len(member.content.strip()))
    batch.context_meta = MappingProxyType(meta)
    batch.context_policy = stats.policy()
    current_ids = {m.msg_id for m in batch.messages}
    has_recent = any(r["msg_id"] not in current_ids and max_ts - 1800 < r["timestamp"] <= max_ts
                     for r in seed_rows)
    if not seed_rows:
        # 已初始化统计也要检查未处理 raw 邻居；它们只决定送嵌，不进入影子历史。
        async with db.storage_lock:
            rows = await db._fetchall(connection,
                "SELECT msg_id,timestamp FROM raw_messages WHERE source=? AND session_id=? "
                "AND timestamp>? AND timestamp<=?", (*session, max_ts - 1800, max_ts))
            if not handle.active:
                return
        has_recent = any(r["msg_id"] not in current_ids for r in rows)
    cache = await prepare_embeddings(
        batch.messages, batch.context_policy, batch.context_meta, eligible=True, has_recent=has_recent,
        dimensions=state.dimensions, stored_dimensions=stored_dims, owner=state.owner,
        mismatches=state.dimension_mismatches,
        active=lambda: handle.active,
    )
    if not handle.active:
        return
    batch.shared_embeddings = cache
    model = ai_ports.embed_model_name()
    handle.current = tuple(message_node(
        m, burst_id=meta[(m.source, m.msg_id)].burst_id,
        vector=cache.lookup(m.content, model), model=model,
    ) for m in batch.messages if (m.source, m.msg_id) in meta)
    handle.prepared = True


def _decode_heads(rows, links, history: tuple[ContextNode, ...]) -> tuple[ContextNode, ...]:
    model = ai_ports.embed_model_name()
    messages = {n.raw_id: n for n in history}
    linked_messages: dict[str, set[str]] = defaultdict(set)
    for link in links:
        linked_messages[link["linked_item_id"]].add(link["msg_id"])
    nodes = []
    for r in rows:
        head = messages.get(r["source_msg_id"])
        vector = head.vector if head and head.model == model else None
        template = head.template_ver if vector and head else CARD_TEMPLATE_V1
        if vector is None and r["vector_model"] == model and r["vector_json"]:
            try:
                values = json.loads(r["vector_json"])
                if isinstance(values, list) and valid_vector(values):
                    vector = tuple(values)
            except (ValueError, TypeError):
                pass
        sender = None
        name = ""
        if r["raw_head_id"]:
            sender_id = (r["raw_sender_id"] or "").strip()
            name = ((r["raw_sender_name"] or "") if sender_id
                    else (r["sender_name"] or ""))
            identity = InternalMessage(r["source_msg_id"], "", name, sender_id, r["session_id"], "", 0)
            sender = burst_sender_key(identity)
            name = identity.sender_name
        text = "\n".join(r[k] or "" for k in ("title", "key_info", "source_quote"))
        nodes.append(ContextNode(
            r["source"], r["session_id"], r["id"], r["active_time"], sender,
            display_token(name), features(text), source_msg_id=r["source_msg_id"],
            linked_msg_ids=frozenset(linked_messages[r["id"]]),
            vector=vector, model=model, template_ver=template, kind="head",
        ))
    return tuple(nodes)


async def observe_context(batch: BatchContext) -> None:
    """顺序阶段：短存储锁取得一致事实，锁外打分与采集。"""
    handle = batch.context_handle
    if (handle is None or not handle.active or not handle.prepared
            or batch.context_policy is None):
        return
    state = handle.state
    shadow_enabled = config.context_shadow_enabled
    async with db.storage_lock:
        if not handle.active:
            return
        epoch = get_context_cache_epoch()
        reload_all = state.cache_epoch != epoch
        if reload_all:
            state.caches.clear()
        existing = state.caches.get(handle.session)
        anchor = max((n.timestamp for n in handle.current), default=0)
        sql_messages = await db.load_committed_context(handle.connection, *handle.session)
        if not handle.active:
            return
        heads, links = [], []
        if shadow_enabled:
            candidates = await db.load_context_head_candidates(handle.connection, *handle.session)
            if not handle.active:
                return
            ordered = sorted(candidates, key=lambda r: (r["active_time"], r["source_msg_id"], r["id"]),
                             reverse=True)
            head_times: dict[str, int] = {}
            for timestamp in {n.timestamp for n in handle.current if n.timestamp > 0}:
                eligible = (r for r in ordered if r["active_time"] > 0
                            and 0 <= timestamp - r["active_time"] < batch.context_policy.attach_window)
                head_times.update((r["id"], r["active_time"]) for r in islice(eligible, HEAD_CAPACITY))
            sql_heads, sql_links = await db.load_context_heads(
                handle.connection, *handle.session, sorted(head_times))
            if not handle.active:
                return
            heads = [dict(r, active_time=head_times[r["id"]]) for r in sql_heads]
            links = [dict(r) for r in sql_links]
        # SQL 行只在锁内复制；特征计算与向量解析在释放存储锁之后进行。
        rows = [dict(r) for r in sql_messages]
        batch.snapshot_epoch = epoch
        state.cache_epoch = epoch
    if existing is None or handle.session in state.needs_reload:
        history = trim_history([message_node(_message(r), burst_id=r["burst_id"],
                                            linked_item_id=r["linked_item_id"]) for r in rows])
    else:
        history = existing.history
    head_nodes = _decode_heads(heads, links, history) if shadow_enabled else ()
    if not handle.active:
        return
    state.caches[handle.session] = SessionCache(
        history, active_heads(head_nodes, anchor, batch.context_policy.attach_window))
    state.caches.move_to_end(handle.session)
    while len(state.caches) > SESSION_CAPACITY:
        state.caches.popitem(last=False)
    if shadow_enabled and batch.context_policy.group_kind != "announcement":
        records = build_records(
            handle.current, history, head_nodes, batch.context_policy, boot_token=handle.boot_token,
            batch_seq=handle.batch_seq,
            embedding_status=batch.shared_embeddings.status if batch.shared_embeddings else "empty",
            recall_threshold=config.context_recall_threshold, attach_threshold=config.context_attach_threshold,
        )
        if handle.active:
            # 同步追加不跨 await，reset 不能在句柄复核与写入之间穿插。
            append_records(records)


def invalidate_batch(batch: BatchContext, *, uncertain: bool = False) -> None:
    handle = batch.context_handle
    if handle is not None and handle.active:
        handle.state.needs_reload.add(handle.session)
        if uncertain:
            telemetry.record("context.stats.uncertain_commit")


def active_context_meta(batch: BatchContext):
    handle = batch.context_handle
    return batch.context_meta if handle is None or handle.active else None


def note_committed_card(batch: BatchContext, item_id: str, terminal_keys: tuple[MessageKey, ...],
                        event_ts: int) -> None:
    handle = batch.context_handle
    if handle is not None and handle.active:
        stats = handle.state.stats.get(handle.session)
        if stats is None:
            return
        stats.note_result("card", item_id, event_ts)
        handle.links.update((key, item_id) for key in terminal_keys)


def note_committed_merge(batch: BatchContext, absorb_id: str, event_ts: int) -> None:
    handle = batch.context_handle
    if handle is not None and handle.active:
        stats = handle.state.stats.get(handle.session)
        if stats is not None:
            stats.note_result("merge", absorb_id, event_ts)


async def publish_context(batch: BatchContext, *, complete: bool) -> None:
    handle = batch.context_handle
    if handle is None or not handle.active:
        return
    if not handle.prepared or not complete or batch.snapshot_epoch is None:
        invalidate_batch(batch)
        return
    async with db.storage_lock:
        if not handle.active:
            return
        confirmed: set[MessageKey] = set()
        for offset in range(0, len(handle.current), 200):
            chunk = handle.current[offset:offset + 200]
            pairs = ",".join("(?,?)" for _ in chunk)
            rows = await db._fetchall(
                handle.connection,
                f"SELECT source,msg_id FROM processed_messages WHERE (source,msg_id) IN ({pairs})",
                tuple(v for n in chunk for v in (n.source, n.raw_id)),
            )
            if not handle.active:
                return
            confirmed.update((r["source"], r["msg_id"]) for r in rows)
        if any((n.source, n.raw_id) not in confirmed for n in handle.current):
            invalidate_batch(batch)
            return
        if get_context_cache_epoch() != batch.snapshot_epoch:
            invalidate_batch(batch)
            return
        cache = handle.state.caches.get(handle.session)
        if cache is None:
            invalidate_batch(batch)
            return
        current = [replace(n, linked_item_id=handle.links.get((n.source, n.raw_id), n.linked_item_id))
                   for n in handle.current]
        cache.history = trim_history([*cache.history, *current])
        cache.heads = ()
        handle.state.needs_reload.discard(handle.session)


async def maybe_flush_context_stats(
    *, force: bool = False, connection: aiosqlite.Connection | None = None,
) -> None:
    states = tuple(_STATES.values()) if connection is None else tuple(
        s for s in _STATES.values() if s.connection is connection)
    for state in states:
        now = time.monotonic()
        if (not state.active or not state.dirty or state.flush_lock.locked()
                or not force and now - state.last_flush_attempt_monotonic < STATS_FLUSH_INTERVAL_SECONDS):
            continue
        async with state.flush_lock:
            state.last_flush_attempt_monotonic = now
            snapshots = [(key, s, s.dirty_seq, s.snapshot()) for key, s in state.stats.items()
                         if s.dirty_seq > s.last_flushed_seq]
            rows = [(*key, *(row[k] for k in ("msg_per_hour", "avg_len", "burst_rate",
                                            "card_rate", "merge_rate", "updated_at")))
                    for key, _s, _seq, row in snapshots if row is not None]
            async with db.storage_lock:
                if not state.active or state.connection is None:
                    continue
                await db.upsert_context_stats(state.connection, rows)
            for _key, stats, seq, _row in snapshots:
                if stats.dirty_seq == seq:
                    stats.last_flushed_seq = seq
