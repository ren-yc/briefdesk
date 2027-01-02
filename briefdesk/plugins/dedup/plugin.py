"""语义去重阶段插件（slot=dedup）— 判重、入库与缓存维护。

- before_run（存储锁外）：行规划（标题/描述 + 批内预嵌入，每批最多一次
  嵌入 API 调用，避免在 _storage_lock 内 await 远程嵌入阻塞整条管道）；
- run（存储锁内，由骨架持有锁）：逐行判重 → 重复则标记 processed /
  否则入库 + 缓存追加；
- after_run（批尾；内部持 storage_lock 过滤已删条目后批量落库）：持久化
  本批待落库向量（一次 DB 调用）。

setup：构造 DedupEngine、预热缓存（HTTP 服务启动前、源启动前），
把引擎注册为 ctx.dedup 服务端口（供 merge 阶段与事件清理同步缓存），
并订阅 items_deleted 事件（核心删除卡片后同步清缓存）。
"""

import logging
from typing import TYPE_CHECKING, Any

from briefdesk import announcements
from briefdesk.burst import is_pure_image_text
from briefdesk.context.runtime import (
    active_context_meta,
    invalidate_batch,
    note_committed_card,
)
from briefdesk.context.types import InsertOutcome
from briefdesk.db import (
    insert_item_with_burst_markers,
    insert_item_with_marker,
    mark_message_processed,
    mark_messages_processed,
)
from briefdesk.events import EVENT_ITEMS_DELETED, EVENT_ITEMS_PURGED
from briefdesk.plugin.base import PluginContext, StagePlugin
from briefdesk.plugins.dedup.engine import build_item_input
from briefdesk.types import (
    BatchContext,
    ClassifyResult,
    DedupCheck,
    InsertedRow,
    InternalMessage,
)

if TYPE_CHECKING:
    from briefdesk.plugins.dedup.engine import DedupEngine

logger = logging.getLogger(__name__)


class DedupPlugin(StagePlugin):
    """去重阶段插件（显式实现 StagePlugin；入口见模块底部 `plugin` 实例）。"""

    name = "dedup"
    version = "1.0.0"
    dependencies: tuple[str, ...] = ("ai_provider",)  # 判重依赖 AI 供应商
    conflicts: tuple[str, ...] = ()
    core = True  # 核心插件：始终装配，不受 PLUGINS 过滤
    slot = "dedup"
    priority = 0

    def __init__(self) -> None:
        self._engine: DedupEngine | None = None
        self._ctx: PluginContext | None = None

    async def setup(self, ctx: PluginContext) -> None:
        # 延迟导入：仅加载本插件依赖，且便于测试替换
        from briefdesk.plugins.dedup import engine as dedup_engine

        engine = dedup_engine.DedupEngine()
        # 预热：全量加载历史条目 + 缺失向量嵌入（源监听启动前执行，
        # 避免首个批次在 _storage_lock 内触发全量嵌入阻塞整条管道）
        await engine.ensure_cache()
        self._engine = engine
        self._ctx = ctx
        ctx.dedup = engine  # 服务端口：merge 阶段 / 其它插件经此同步缓存
        # 事件订阅放注册序列最后（契约：可失败步骤先于全部注册）
        ctx.register_stage(self)
        ctx.subscribe_event(EVENT_ITEMS_DELETED, self._on_items_deleted)
        ctx.subscribe_event(EVENT_ITEMS_PURGED, self._on_items_deleted)

    def _on_items_deleted(self, item_ids: list[str]) -> None:
        """核心删除/清理卡片后同步清理缓存（同步处理器：发布方持锁时仍保持原子）。

        两个事件（路由删除 items_deleted、忽略态过期清理 items_purged）
        同载荷语义同口径处理：remove_items 内部统一挂钩负缓存失效。
        """
        if self._engine is not None:
            self._engine.remove_items(item_ids)

    async def before_run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """锁外：行规划（标题/描述）与批内预嵌入。"""
        if self._engine is None:
            return
        outcome = batch.outcomes
        if outcome is None or not outcome.results:
            return
        units = batch.effective_units()
        planned: list[tuple[InternalMessage, ClassifyResult, str]] = []
        for result in outcome.results:
            unit = (
                units[result.msg_index]
                if 0 <= result.msg_index < len(units)
                else None
            )
            if unit is None:
                continue
            msg = unit.classify_msg
            title = result.summary or unit.merged_content[:50]
            logger.info('[%s] "%s" — %s', result.category, title, msg.group_name)
            planned.append((msg, result, title))
        # 预嵌入文本用原文 msg.content（去重判定/入库/缓存统一口径，替代原 description）
        embs = await self._engine.preembed_batch(
            [(t, m.content) for m, _r, t in planned]
        )
        batch.rows = [
            (m, r, t, (embs[i] if embs is not None else None))
            for i, (m, r, t) in enumerate(planned)
        ]

    async def run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """锁内（骨架持有 _storage_lock）：判重 → 入库/标记重复 → 缓存追加。"""
        if self._engine is None:
            return
        units = batch.effective_units()
        blocked_units = batch.overlap_done_units | batch.overlap_partial_units
        for msg, result, title, q_emb in batch.rows:
            raw_idx = getattr(result, "msg_index", None)
            unit_idx = (
                raw_idx
                if isinstance(raw_idx, int)
                and not isinstance(raw_idx, bool)
                and 0 <= raw_idx < len(units)
                and units[raw_idx].head_msg.msg_id == msg.msg_id
                else None
            )
            if unit_idx is not None and unit_idx in blocked_units:
                continue
            unit = units[unit_idx] if unit_idx is not None else None
            member_rows = (
                [(m.source, m.msg_id, m.content) for m in unit.member_msgs]
                if unit is not None
                else [(msg.source, msg.msg_id, msg.content)]
            )
            query_member_ids = tuple(
                dict.fromkeys(mid for _source, mid, _content in member_rows if mid)
            )
            burst_id = unit.unit_id if unit is not None else msg.msg_id
            image_urls = (
                list(unit.merged_image_urls)
                if unit is not None
                else list(msg.image_urls)
            )
            allow_shortcut = (
                unit.is_pure_image_only
                if unit is not None
                else (bool(msg.image_urls) and is_pure_image_text(msg.content))
            )
            dedup_result = await self._engine.check_dedup(
                title,
                msg.group_name,
                q_emb=q_emb,
                image_urls=image_urls,
                source=msg.source,
                source_quote=msg.content,
                allow_image_shortcut=allow_shortcut,
            )
            # 判定观察记录：仅记录发生了实际比较的判定（命中候选或候选被判定
            # 为不同）；无候选（未比较）不记录——供观察型阶段插件（benchmark）
            # 在真实处理时点导出基准用例（如判重命中的 same=true 对）
            candidate = dedup_result.candidate
            if candidate is not None:
                batch.dedup_checks.append(
                    DedupCheck(
                        msg=msg,
                        title=title,
                        is_duplicate=dedup_result.is_duplicate,
                        candidate=candidate,
                        judgment_known=dedup_result.judgment_known,
                        query_member_msg_ids=query_member_ids,
                    )
                )
            context_meta = active_context_meta(batch)
            terminal_kwargs: dict[str, Any] = {"context_meta": context_meta} if context_meta else {}
            if dedup_result.is_duplicate:
                batch.dupes += 1
                try:
                    if len(member_rows) > 1:
                        await mark_messages_processed(
                            member_rows,
                            **terminal_kwargs,
                            burst_groups=[
                                (
                                    burst_id,
                                    "",
                                    [(s, mid) for s, mid, _c in member_rows],
                                )
                            ],
                        )
                    else:
                        await mark_message_processed(
                            msg.source, msg.msg_id, msg.content, **terminal_kwargs)
                except BaseException:
                    invalidate_batch(batch, uncertain=True)
                    raise
                continue
            confirmed: list[InsertOutcome] = []
            insert_kwargs: dict[str, Any] = ({"context_meta": context_meta, "outcome": confirmed}
                             if context_meta else {})
            try:
                if len(member_rows) > 1:
                    item_id, inserted_new = await insert_item_with_burst_markers(
                        build_item_input(msg, result, title),
                        member_rows,
                        burst_id=burst_id,
                        **insert_kwargs,
                    )
                    if not inserted_new:
                        logger.warning(
                            "聚合单元入库唯一键冲突（source=%s, msg_id=%s），保留既有卡片 %s 归属",
                            msg.source,
                            msg.msg_id,
                            item_id,
                        )
                        continue
                else:
                    item_id = await insert_item_with_marker(
                        build_item_input(msg, result, title),
                        msg.source,
                        msg.msg_id,
                        msg.content,
                        **insert_kwargs,
                    )
            except BaseException:
                invalidate_batch(batch, uncertain=True)
                raise
            for fact in confirmed:
                if fact.inserted_new:
                    note_committed_card(batch, fact.item_id, fact.terminal_keys, msg.timestamp)
            # 内存同步追加（含预计算向量、图片集合、源名、原文、纯图短路资格与底层证据）；向量落库由 after_run 批量完成
            self._engine.add_to_cache(
                item_id,
                title,
                embedding=q_emb,
                image_urls=image_urls,
                source=msg.source,
                source_quote=msg.content,
                allow_image_shortcut=allow_shortcut,
                source_msg_id=msg.msg_id,
                member_msg_ids=query_member_ids,
                session_id=msg.session_id,
                msg_time=msg.timestamp,
            )
            batch.inserted.append(
                InsertedRow(
                    item_id=item_id,
                    msg=msg,
                    result=result,
                    title=title,
                    member_msg_ids=query_member_ids,
                    is_pure_image_only=allow_shortcut,
                )
            )

    async def after_run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """持久化本批新增向量（内部持 storage_lock 过滤已删条目再 upsert，
        锁内代价说明见 engine.flush_pending_embeddings）。"""
        if self._engine is not None:
            await self._engine.flush_pending_embeddings()

    async def activate(self, ctx: PluginContext) -> None: ...

    async def teardown(self) -> None:
        if self._ctx is not None:
            # 清掉自己注册的服务端口（teardown 幂等回收义务）
            self._ctx.dedup = None
            self._ctx = None
        if self._engine is not None:
            await announcements.cleanup_owner(self._engine.context_announcement_owner)
        self._engine = None


plugin = DedupPlugin()
