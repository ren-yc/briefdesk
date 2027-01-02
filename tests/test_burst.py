"""分类前同人连发聚合、按会话隔离实时防抖与连带不变量回归测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from briefdesk import stages
from briefdesk.burst import (
    BURST_MAX_CHARS,
    BURST_MAX_MESSAGES,
    build_burst_units,
    burst_sender_key,
    can_participate_in_burst,
    is_article_message,
    is_pure_image_text,
)
from briefdesk.config import config
from briefdesk.db import (
    bulk_insert_raw_messages,
    delete_category,
    delete_items,
    get_all_item_texts,
    get_context_messages,
    get_oldest_unprocessed_by_session,
    init_schema,
    insert_item,
    insert_item_with_burst_markers,
    mark_message_processed,
    purge_expired_ignored,
)
from briefdesk.pipeline import process_all_batches
from briefdesk.plugin.base import PluginContext, StagePlugin
from briefdesk.plugins._common.article_parser import _article_messages
from briefdesk.plugins.benchmark import recorder as bench_recorder
from briefdesk.plugins.benchmark.engine import _ProbeDedupEngine
from briefdesk.plugins.benchmark.plugin import BenchmarkPlugin
from briefdesk.plugins.benchmark.store import stable_case_id
from briefdesk.plugins.dedup.engine import DedupEngine, build_item_input
from briefdesk.plugins.dedup.plugin import DedupPlugin
from briefdesk.plugins.merge.plugin import MergePlugin
from briefdesk.plugins.rag.config import RagSettings
from briefdesk.plugins.rag.db import fetch_all, fetch_one
from briefdesk.plugins.rag.engine import RagEngine
from briefdesk.plugins.rag.journal import RagJournal
from briefdesk.plugins.rag.plugin import RagPlugin
from briefdesk.plugins.rag.storage import RagStorage
from briefdesk.server.routes_items import _resync_dedup_cache
from briefdesk.sources_base import BatchBuffer
from briefdesk.types import (
    BatchContext,
    ClassifyObservation,
    ClassifyOutcome,
    ClassifyResult,
    InsertedRow,
    InternalMessage,
)
from tests._helpers import _pipeline_client


def _msg(
    mid: str,
    content: str = "虚构测试消息正文",
    *,
    sender_id: str = "u_alpha",
    sender_name: str = "甲同学",
    session_id: str = "g_demo",
    group_name: str = "测试群",
    ts: int = 1000,
    source: str = "weflow-legacy",
    image_urls: list[str] | None = None,
    article_url: str = "",
    is_article: bool = False,
    reply_to_msg_id: str = "",
    reply_quote: str = "",
) -> InternalMessage:
    return InternalMessage(
        msg_id=mid,
        content=content,
        sender_name=sender_name,
        sender_id=sender_id,
        session_id=session_id,
        group_name=group_name,
        timestamp=ts,
        source=source,
        image_urls=list(image_urls or []),
        article_url=article_url,
        is_article=is_article,
        reply_to_msg_id=reply_to_msg_id,
        reply_quote=reply_quote,
    )


async def _noop_async(*_args, **_kwargs) -> None:
    return None


def _noop_sync(*_args, **_kwargs) -> None:
    return None


class _FnStage(StagePlugin):
    dependencies: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    core: bool = False

    def __init__(self, slot: str, fn, *, priority: int = 0) -> None:
        self.name = f"stub_{slot}_{priority}"
        self.version = "1.0.0"
        self.slot = slot
        self.priority = priority
        self._fn = fn

    async def setup(self, ctx: PluginContext) -> None: ...
    async def activate(self, ctx: PluginContext) -> None: ...
    async def teardown(self) -> None: ...

    async def run(self, batch: BatchContext, ctx: PluginContext) -> None:
        await self._fn(batch, ctx)


def _make_plugin_ctx(dedup_engine: DedupEngine | None = None) -> PluginContext:
    ctx = PluginContext(
        config=config,
        publish_event=_noop_async,
        subscribe_event=_noop_sync,
        register_source=_noop_sync,
        register_stage=_noop_sync,
    )
    ctx.dedup = dedup_engine
    return ctx


async def test_context_metadata_preserves_all_burst_members(context_db):
    from briefdesk.context.runtime import prepare_context
    from tests._helpers import _pipeline_client
    from tests.test_context_association import message

    messages = [message("one", 1000), message("two", 1001)]
    batch = BatchContext(messages, _pipeline_client())
    batch.classify_units, _ = build_burst_units(messages)
    await prepare_context(batch)
    assert len(batch.context_meta) == 2
    assert {m.burst_id for m in batch.context_meta.values()} == {batch.classify_units[0].unit_id}
    assert batch.messages == messages
    assert batch.classify_skipped_indexes == set()


class TestBurstPureFunctions:
    """同人判定键、文章排除、纯图判定与完整成员边界切组纯函数测试。"""

    def test_sender_key_priority_and_unknown_blocked(self):
        assert burst_sender_key(_msg("1", sender_id="wx_1", sender_name="张三")) == (
            "id",
            "wx_1",
        )
        assert burst_sender_key(_msg("2", sender_id="", sender_name="张三")) == (
            "name",
            "张三",
        )
        assert burst_sender_key(_msg("3", sender_id="", sender_name="")) is None
        assert burst_sender_key(_msg("4", sender_id="", sender_name="未知")) is None
        assert not can_participate_in_burst(_msg("5", sender_id="", sender_name="未知"))
        assert burst_sender_key(_msg("6", sender_id="alice", sender_name="alice")) != (
            burst_sender_key(_msg("7", sender_id="", sender_name="alice"))
        )

    def test_article_split_excluded_even_without_url(self):
        articles = _article_messages(
            msg_id_base="art100",
            articles=[
                {"title": "第一篇通知", "summary": "概要甲", "url": ""},
                {"title": "第二篇通知", "summary": "概要乙", "url": "https://example.invalid/2"},
            ],
            sender_name="公众号甲",
            sender_id="gh_1",
            session_id="s_pub",
            group_name="公众号甲",
            timestamp=1000,
        )
        assert all(m.is_article for m in articles)
        assert all(is_article_message(m) for m in articles)
        assert all(not can_participate_in_burst(m) for m in articles)
        units, _ = build_burst_units(articles)
        assert len(units) == 2

    def test_pure_image_text_detection(self):
        assert is_pure_image_text("[图片]")
        assert is_pure_image_text("[image]")
        assert is_pure_image_text("[图片][图片]")
        assert is_pure_image_text("[OCR]\n社团招新海报")
        assert is_pure_image_text("[图片]\n[OCR]\n第二张海报")
        assert not is_pure_image_text("")
        assert not is_pure_image_text("降价急出\n[OCR]\n机械键盘")
        assert not is_pure_image_text("[图片] 附说明")

    def test_limits_member_boundaries_and_vision_images(self):
        # 条数上限 8 条按完整成员切组
        ten_msgs = [_msg(f"m{i}", f"第{i}条消息", ts=1000 + i) for i in range(10)]
        units, _ = build_burst_units(ten_msgs)
        assert [len(u.member_msgs) for u in units] == [BURST_MAX_MESSAGES, 2]

        # 字符上限 750 按完整成员边界切组，单条超限不截断且独占一组
        long_a = _msg("la", "字" * 400, ts=1000)
        long_b = _msg("lb", "词" * 400, ts=1001)
        huge = _msg("lg", "长" * (BURST_MAX_CHARS + 50), ts=1002)
        units_char, _ = build_burst_units([long_a, long_b, huge])
        assert [u.unit_id for u in units_char] == ["la", "lb", "lg"]
        assert len(units_char[2].merged_content) == BURST_MAX_CHARS + 50

        # 时间差/总跨度/零时间戳约束
        ts_msgs = [
            _msg("t0", "第一条", ts=0),
            _msg("t1", "第二条", ts=0),
            _msg("t2", "第三条", ts=1000),
            _msg("t3", "第四条", ts=1150),  # gap=150 > 120
            _msg("t4", "第五条", ts=1250),  # gap=100 <= 120
            _msg("t5", "第六条", ts=1350),  # span=200 <= 300
            _msg("t6", "第七条", ts=1460),  # span=310 > 300
        ]
        units_ts, _ = build_burst_units(ts_msgs, max_gap_seconds=120, max_span_seconds=300)
        assert [[m.msg_id for m in u.member_msgs] for u in units_ts] == [
            ["t0"],
            ["t1"],
            ["t2"],
            ["t3", "t4", "t5"],
            ["t6"],
        ]

        # vision_images 跨成员拼接到头消息键，超 AI_VISION_MAX_IMAGES 在成员边界切组
        v1 = _msg("v1", "出闲置键盘", ts=1000, image_urls=["1.jpg", "2.jpg"])
        v2 = _msg("v2", "[OCR]\n细节图", ts=1001, image_urls=["3.jpg", "4.jpg"])
        v3 = _msg("v3", "[OCR]\n配件图", ts=1002, image_urls=["5.jpg"])
        vmap = {
            ("weflow-legacy", "v1"): [b"a", b"b"],
            ("weflow-legacy", "v2"): [b"c", b"d"],
            ("weflow-legacy", "v3"): [b"e"],
        }
        v_units, unit_vmap = build_burst_units(
            [v1, v2, v3],
            vision_images=vmap,
            raw_pure_image_flags=[False, True, True],
            vision_max_images=4,
        )
        assert [[m.msg_id for m in u.member_msgs] for u in v_units] == [["v1", "v2"], ["v3"]]
        assert unit_vmap[("weflow-legacy", "v1")] == [b"a", b"b", b"c", b"d"]
        assert unit_vmap[("weflow-legacy", "v3")] == [b"e"]
        assert v_units[0].is_pure_image_only is False
        assert v_units[1].is_pure_image_only is True

    def test_reply_metadata_paired_from_same_member(self):
        """首成员带 reply_to_msg_id 但摘录为空时，不得从次成员混拼不同消息的 reply_quote。"""
        m1 = _msg("r1", "第一句回复", ts=1000, reply_to_msg_id="orig_A", reply_quote="")
        m2 = _msg("r2", "第二句补充", ts=1002, reply_to_msg_id="orig_B", reply_quote="B的正文")
        units, _ = build_burst_units([m1, m2])
        assert len(units) == 1
        assert units[0].classify_msg.reply_to_msg_id == "orig_A"
        assert units[0].classify_msg.reply_quote == ""

        # 首成员无引用、次成员完整引用：成对取次成员
        m3 = _msg("r3", "先发一句", ts=1000)
        m4 = _msg("r4", "再引用回复", ts=1002, reply_to_msg_id="orig_C", reply_quote="C的正文")
        units2, _ = build_burst_units([m3, m4])
        assert units2[0].classify_msg.reply_to_msg_id == "orig_C"
        assert units2[0].classify_msg.reply_quote == "C的正文"


class TestPerSessionDebounceBuffer:
    """按会话隔离的实时防抖状态机、硬上限与传递屏障回归测试。"""

    async def test_silence_reset_sender_switch_and_session_isolation(self):
        flushed: list[list[str]] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            flushed.append([m.msg_id for m in batch])

        buf = BatchBuffer(on_flush, source="weflow")
        with patch.object(config, "realtime_burst_debounce_seconds", 0.08):
            # 群 A 甲连发两条（重置静默定时），期间群 B 乙发一条互不干扰
            buf.add(_msg("a1", "出闲置", sender_id="", sender_name="甲", session_id="gA"))
            buf.add(_msg("b1", "群B通知", sender_id="", sender_name="乙", session_id="gB"))
            await asyncio.sleep(0.04)
            buf.add(_msg("a2", "50r", sender_id="", sender_name="甲", session_id="gA"))
            # 群 A 换人丙：立刻刷出 [a1, a2]，不影响群 B 的 [b1]
            buf.add(_msg("a3", "我要了", sender_id="", sender_name="丙", session_id="gA"))
            await asyncio.sleep(0.02)
            assert ["a1", "a2"] in flushed
            assert all("b1" not in b for b in flushed)
            # 等静默期满，群 B 与群 A 丙均刷出
            await asyncio.sleep(0.12)
            await buf.flush()
        assert flushed[0] == ["a1", "a2"]
        assert sorted(flushed[1:]) == [["a3"], ["b1"]]

    async def test_max_wait_timer_survives_continuous_followups(self):
        """续发只递增 idle_seq、绝不改动 bucket_gen，确保最长总等待定时器不失效。"""
        flushed: list[list[str]] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            flushed.append([m.msg_id for m in batch])

        buf = BatchBuffer(on_flush, source="weflow")
        with (
            patch.object(config, "realtime_burst_debounce_seconds", 0.14),
            patch("briefdesk.sources_base.BURST_MAX_WAIT_SECONDS", 0.24),
        ):
            buf.add(_msg("m1", "第一句"))
            await asyncio.sleep(0.07)
            buf.add(_msg("m2", "第二句"))
            await asyncio.sleep(0.07)
            buf.add(_msg("m3", "第三句"))
            # 此时仅过 ~0.14s（每次续发都重置了 0.14s idle），再等 0.15s 必由 max_wait(0.24s) 触发
            assert flushed == []
            await asyncio.sleep(0.07)
            buf.add(_msg("m4", "第四句"))
            await asyncio.sleep(0.09)
            assert flushed and flushed[0] == ["m1", "m2", "m3", "m4"]
            await buf.flush()

    async def test_non_aggregatable_message_flushes_bucket_then_immediate(self):
        flushed: list[list[str]] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            flushed.append([m.msg_id for m in batch])

        buf = BatchBuffer(on_flush, source="weflow")
        with patch.object(config, "realtime_burst_debounce_seconds", 25):
            buf.add(_msg("m1", "普通消息", sender_id="u1", sender_name="甲"))
            # 未知发送者与文章拆条均立即先刷旧桶再单条刷出，不空等 25s
            buf.add(_msg("unk", "匿名短句", sender_id="", sender_name="未知"))
            buf.add(_msg("art", "标题：公告", sender_id="u1", sender_name="甲", is_article=True))
            await asyncio.sleep(0.02)
            assert flushed == [["m1"], ["unk"], ["art"]]
            await buf.flush()

    async def test_debounce_zero_falls_back_to_legacy_max_count(self):
        flushed: list[list[str]] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            flushed.append([m.msg_id for m in batch])

        buf = BatchBuffer(on_flush, source="weflow")
        with (
            patch.object(config, "realtime_burst_debounce_seconds", 0),
            patch.object(config, "realtime_batch_max_count", 2),
            patch.object(config, "realtime_batch_timeout_ms", 60000),
        ):
            buf.add(_msg("m1", session_id="g1"))
            await asyncio.sleep(0)
            assert flushed == []
            assert [m.msg_id for m in buf.pending_messages] == ["m1"]
            buf.add(_msg("m2", session_id="g2"))
            await asyncio.sleep(0.01)
            assert flushed == [["m1", "m2"]]
            await buf.flush()

    async def test_flush_ticket_transitive_barrier_when_middle_cancelled(self):
        """A 慢执行、B 等 A 时被取消、C 排在 B 后：C 绝不能越过仍在执行的 A。"""
        gate_a = asyncio.Event()
        events: list[str] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            tag = batch[0].msg_id
            events.append(f"start:{tag}")
            if tag == "A":
                await gate_a.wait()
            events.append(f"end:{tag}")

        buf = BatchBuffer(on_flush, source="weflow")
        key = ("weflow", "s1")
        task_a = buf._schedule_batch(key, [_msg("A", session_id="s1")], started_at=None)
        task_b = buf._schedule_batch(key, [_msg("B", session_id="s1")], started_at=None)
        task_c = buf._schedule_batch(key, [_msg("C", session_id="s1")], started_at=None)

        await asyncio.sleep(0.01)
        assert events == ["start:A"]

        # 取消中间任务 B：必须保持传递屏障，C 不得提前进入 on_flush
        task_b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_b
        await asyncio.sleep(0.02)
        assert events == ["start:A"], "中间任务取消绝不得放行后继 C 越过未完成前驱 A"

        gate_a.set()
        await asyncio.gather(task_a, task_c)
        assert events == ["start:A", "end:A", "start:C", "end:C"]
        assert key not in buf._flush_tails

    async def test_cancel_flush_propagates_and_does_not_jam_next_flush(self):
        gate = asyncio.Event()
        started = asyncio.Event()
        seen: list[str] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            tag = batch[0].msg_id
            seen.append(tag)
            if tag == "first":
                started.set()
                await gate.wait()

        buf = BatchBuffer(on_flush, source="weflow")
        with patch.object(config, "realtime_burst_debounce_seconds", 25):
            buf.add(_msg("first", session_id="s1"))
            flush_task = asyncio.create_task(buf.flush())
            await started.wait()
            flush_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await flush_task
            gate.set()
            # 后续再次 add + flush 不被前次取消卡死
            buf.add(_msg("second", session_id="s1"))
            await buf.flush()
        assert seen == ["first", "second"]

    async def test_buffer_hard_limits_flush_immediately_on_count_and_chars(self):
        """BatchBuffer 触达 8 条或 750 字（按完整成员边界）即刷出，无需等防抖超时。"""
        flushed: list[list[str]] = []

        async def on_flush(batch: list[InternalMessage]) -> None:
            flushed.append([m.msg_id for m in batch])

        buf = BatchBuffer(on_flush, source="weflow")
        with patch.object(config, "realtime_burst_debounce_seconds", 25):
            # 1) 8 条上限立即刷出
            for i in range(BURST_MAX_MESSAGES):
                buf.add(_msg(f"c{i}", f"短句{i}", session_id="s_cnt"))
            await asyncio.sleep(0.02)
            assert flushed == [[f"c{i}" for i in range(BURST_MAX_MESSAGES)]]

            # 2) 字符上限 750 按完整成员边界切组刷出
            buf.add(_msg("ch1", "字" * 400, session_id="s_chr"))
            buf.add(_msg("ch2", "词" * 400, session_id="s_chr"))
            await asyncio.sleep(0.02)
            assert flushed[1] == ["ch1"]
            assert [m.msg_id for m in buf.pending_messages] == ["ch2"]
            await buf.flush()
        assert flushed[2] == ["ch2"]


class TestBurstPipelineEndToEnd:
    """双视图分离、组级原子提交、并发交叠复查与实时切批协同端到端测试。"""

    @pytest.fixture(autouse=True)
    def _clean_stages(self):
        stages.reset()
        yield
        stages.reset()

    async def _run_pipeline_with_real_db(
        self,
        db: aiosqlite.Connection,
        messages: list[InternalMessage],
        classify_fn,
        *,
        enrich_fn=None,
        dedup_engine: DedupEngine | None = None,
        extra_post_stages: list[StagePlugin] | None = None,
        batch_size: int = 10,
    ) -> bool:
        engine = dedup_engine or DedupEngine()
        engine._cache_loaded = True
        ctx = _make_plugin_ctx(engine)
        stages.set_context(ctx)
        if enrich_fn is not None:
            stages.register_stage(_FnStage("enrich", enrich_fn))

        async def _classify(bctx: BatchContext, _ctx: PluginContext) -> None:
            bctx.outcomes = await classify_fn(bctx)
            if bctx.outcomes is not None:
                bctx.classify_checks = list(bctx.outcomes.observations)

        stages.register_stage(_FnStage("classify", _classify))
        dedup_plugin = DedupPlugin()
        dedup_plugin._engine = engine
        dedup_plugin._ctx = ctx
        stages.register_stage(dedup_plugin)
        for st in extra_post_stages or []:
            stages.register_stage(st)

        with (
            patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "g_demo"}]),
            ),
            patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "交易"}, {"name": "活动通知"}]),
            ),
            patch("briefdesk.pipeline.publish_items_updated", new=AsyncMock()),
            patch("briefdesk.pipeline.publish_sync_progress", new=AsyncMock()),
            patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)),
            patch("briefdesk.plugins.dedup.engine.is_embedding_enabled", return_value=False),
        ):
            return await process_all_batches(
                messages,
                _pipeline_client(messages[0].source if messages else "weflow-legacy"),
                batch_size=batch_size,
                origin="test",
            )

    async def test_head_strong_tail_weak_and_all_weak_and_text_image_burst(
        self, tmp_path: Path
    ):
        """覆盖头强尾弱、全弱拼合与图文分离三类同人连发场景，并核对双视图与 RAG 单条粒度。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)

        rag_db_path = tmp_path / "rag_test.sqlite"
        rag_engine = RagEngine(RagSettings(group_only=False), db_factory=AsyncMock(return_value=db))
        rag_plugin = RagPlugin()
        rag_plugin._engine = rag_engine

        await db.execute(
            "INSERT INTO sessions(source, session_id, name, is_group, enabled, last_seen) "
            "VALUES ('weflow-legacy', 'g_demo', '测试群', 1, 1, '2026-01-01')"
        )
        await db.commit()

        seen_units: list[tuple[str, str, list[str], list[bytes]]] = []

        async def fake_enrich(bctx: BatchContext, _ctx: PluginContext) -> None:
            for m in bctx.messages:
                if m.msg_id == "c2":
                    m.content = "[OCR]\n九成新机械键盘青轴"
                    bctx.vision_images[(m.source, m.msg_id)] = [b"jpeg-bytes"]

        async def fake_classify(bctx: BatchContext) -> ClassifyOutcome:
            for m in bctx.messages:
                seen_units.append(
                    (
                        m.msg_id,
                        m.content,
                        list(m.image_urls),
                        list(bctx.vision_images.get((m.source, m.msg_id)) or []),
                    )
                )
            results = [
                ClassifyResult(msg_index=i, category="交易", summary=f"商品{i}", quote=m.content[:20])
                for i, m in enumerate(bctx.messages)
            ]
            obs = [
                ClassifyObservation(msg_index=i, outcome="include", category="交易", key="二手", quote="q")
                for i in range(len(bctx.messages))
            ]
            return ClassifyOutcome(results=results, failed=[], observations=obs)

        try:
            with (
                patch.object(config, "db_path", str(rag_db_path)),
                patch("briefdesk.ai_ports.is_embedding_enabled", return_value=False),
                patch("briefdesk.ai_ports.embed_model_name", return_value=""),
            ):
                rag_engine.storage = RagStorage(str(rag_db_path))
                await rag_engine.prepare()
                bench_recorder.reset()
                bench_recorder.set_enabled(True)
                msgs = [
                    # 头强尾弱（甲）
                    _msg("a1", "出二手显示器九成新", sender_id="u1", sender_name="甲", ts=1000),
                    _msg("a2", "500r", sender_id="u1", sender_name="甲", ts=1005),
                    # 全弱拼合（乙）：每条均 <5 字，合体后 >=5 字正常送审
                    _msg("b1", "27寸", sender_id="u2", sender_name="乙", ts=1010),
                    _msg("b2", "4K", sender_id="u2", sender_name="乙", ts=1012),
                    _msg("b3", "500r", sender_id="u2", sender_name="乙", ts=1014),
                    # 图文分离（丙）：文字 + 图片 OCR + vision_images 合体送审
                    _msg("c1", "降价急出", sender_id="u3", sender_name="丙", ts=1020),
                    _msg("c2", "[图片]", sender_id="u3", sender_name="丙", ts=1022, image_urls=["kb.jpg"]),
                ]
                ok = await self._run_pipeline_with_real_db(
                    db,
                    msgs,
                    fake_classify,
                    enrich_fn=fake_enrich,
                    extra_post_stages=[BenchmarkPlugin(), rag_plugin],
                )
            assert ok is True
            assert [u[0] for u in seen_units] == ["a1", "b1", "c1"]
            assert seen_units[0][1] == "出二手显示器九成新\n500r"
            assert seen_units[1][1] == "27寸\n4K\n500r"
            assert seen_units[2][1] == "降价急出\n[OCR]\n九成新机械键盘青轴"
            assert seen_units[2][2] == ["kb.jpg"]
            assert seen_units[2][3] == [b"jpeg-bytes"]

            # 单条 enriched_messages 保留各自单条正文（不混拼）
            cur = await db.execute("SELECT msg_id, content FROM enriched_messages ORDER BY msg_id")
            enriched = {r["msg_id"]: r["content"] for r in await cur.fetchall()}
            assert enriched["c1"] == "降价急出"
            assert enriched["c2"] == "[OCR]\n九成新机械键盘青轴"
            assert enriched["a2"] == "500r"

            # 全员已标 processed，无钉窗
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                assert await get_oldest_unprocessed_by_session("weflow-legacy") == {}

            # burst_members 记录全部三组 7 条成员并指向各自卡片
            cur = await db.execute("SELECT id, source_msg_id FROM items")
            item_by_head = {r["source_msg_id"]: r["id"] for r in await cur.fetchall()}
            assert set(item_by_head) == {"a1", "b1", "c1"}
            cur = await db.execute(
                "SELECT burst_id, item_id, msg_id FROM burst_members ORDER BY msg_id"
            )
            bm_rows = [dict(r) for r in await cur.fetchall()]
            assert len(bm_rows) == 7
            assert {r["msg_id"]: r["item_id"] for r in bm_rows}["c2"] == item_by_head["c1"]

            # RAG 保持单条 chunk 粒度，且图文两成员 item_id 均指向 c1 卡片
            assert rag_engine.storage is not None
            async with rag_engine.storage.read() as idx:
                chunks = await fetch_all(
                    idx, "SELECT msg_id, content, item_id FROM rag_chunks ORDER BY msg_id"
                )
            chunk_map = {r["msg_id"]: (r["content"], r["item_id"]) for r in chunks}
            assert chunk_map["c1"] == ("降价急出", item_by_head["c1"])
            assert chunk_map["c2"] == ("[OCR]\n九成新机械键盘青轴", item_by_head["c1"])

            # recorder 观察记录写入 burst_msg_ids
            obs_by_id = {o["msg_id"]: o for o in bench_recorder._observations}
            assert obs_by_id["a1"]["burst_msg_ids"] == ["a1", "a2"]
            assert obs_by_id["b1"]["burst_msg_ids"] == ["b1", "b2", "b3"]
            assert obs_by_id["c1"]["burst_msg_ids"] == ["c1", "c2"]
        finally:
            bench_recorder.reset()
            await rag_engine.teardown()
            await db.close()

    async def test_failed_burst_retains_all_members_and_isolated_short_burst_skips_classify(self):
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        called = 0

        async def fail_classify(bctx: BatchContext) -> ClassifyOutcome:
            nonlocal called
            called += 1
            return ClassifyOutcome(results=[], failed=[0])

        try:
            # 1) 失败的多成员单元：全员不标 processed、不落 burst_members，钉窗保留重试
            ok = await self._run_pipeline_with_real_db(
                db,
                [
                    _msg("f1", "二手显卡九成新", ts=100),
                    _msg("f2", "自提优惠50r", ts=105),
                ],
                fail_classify,
            )
            assert ok is False
            assert called == 1
            cur = await db.execute("SELECT COUNT(*) AS c FROM processed_messages")
            assert (await cur.fetchone())["c"] == 0
            cur = await db.execute("SELECT COUNT(*) AS c FROM burst_members")
            assert (await cur.fetchone())["c"] == 0
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                assert await get_oldest_unprocessed_by_session("weflow-legacy") == {
                    "g_demo": 100
                }

            # 2) 合体后仍 <5 字的短句连发（"已" + "出" → "已\n出" len=3）：跳过 classify，全员落终态
            stages.reset()
            called_short = 0

            async def spy_short(_bctx: BatchContext) -> ClassifyOutcome:
                nonlocal called_short
                called_short += 1
                return ClassifyOutcome([], [])

            bench_recorder.reset()
            bench_recorder.set_enabled(True)
            ok2 = await self._run_pipeline_with_real_db(
                db,
                [
                    _msg("s1", "已", sender_id="u_s", ts=200),
                    _msg("s2", "出", sender_id="u_s", ts=201),
                ],
                spy_short,
                extra_post_stages=[BenchmarkPlugin()],
            )
            assert ok2 is True
            assert called_short == 0
            assert bench_recorder.stats()["observations"] == 0
            cur = await db.execute(
                "SELECT msg_id FROM processed_messages WHERE msg_id IN ('s1', 's2') ORDER BY msg_id"
            )
            assert [r["msg_id"] for r in await cur.fetchall()] == ["s1", "s2"]
            cur = await db.execute(
                "SELECT msg_id, item_id FROM burst_members WHERE burst_id = 's1' ORDER BY msg_id"
            )
            assert [(r["msg_id"], r["item_id"]) for r in await cur.fetchall()] == [
                ("s1", ""),
                ("s2", ""),
            ]
        finally:
            bench_recorder.reset()
            await db.close()

    async def test_concurrent_overlap_exact_and_partial_and_head_collision(self):
        """覆盖提交前完全重复跳过、部分交叠 fail-closed 退让，以及同 head 唯一键冲突不抢占成员。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)

        try:
            # 先正常提交 (m1, m2) 成卡
            async def ok_classify(bctx: BatchContext) -> ClassifyOutcome:
                return ClassifyOutcome(
                    results=[
                        ClassifyResult(msg_index=0, category="交易", summary="出旧书", quote=bctx.messages[0].content)
                    ],
                    failed=[],
                )

            ok1 = await self._run_pipeline_with_real_db(
                db,
                [_msg("m1", "出高数课本九成新", ts=100), _msg("m2", "15r自提", ts=105)],
                ok_classify,
            )
            assert ok1 is True
            cur = await db.execute("SELECT id FROM items WHERE source_msg_id = 'm1'")
            item1_id = (await cur.fetchone())["id"]

            # 模拟并发交叠：入口查 processed 时 m1/m2 尚未提交，到锁内提交前 m1/m2 已由前驱完成
            stages.reset()
            bench_recorder.reset()
            bench_recorder.set_enabled(True)
            orig_are_processed = __import__(
                "briefdesk.db", fromlist=["are_messages_processed"]
            ).are_messages_processed
            call_count = 0

            async def stale_entry_then_fresh(source: str, msg_ids: list[str]) -> set[str]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return set()  # 模拟入口过时快照
                return await orig_are_processed(source, msg_ids)

            async def ok_classify_with_obs(bctx: BatchContext) -> ClassifyOutcome:
                return ClassifyOutcome(
                    results=[
                        ClassifyResult(msg_index=0, category="交易", summary="出旧书", quote=bctx.messages[0].content)
                    ],
                    failed=[],
                    observations=[
                        ClassifyObservation(msg_index=0, outcome="include", category="交易", key="课本", quote="q")
                    ],
                )

            # 部分交叠 (m2, m3)：fail-closed 退让，绝不抢占 m2、绝不标 m3 为 processed，且不记录训练观察/用例
            try:
                with patch(
                    "briefdesk.pipeline.are_messages_processed",
                    new=AsyncMock(side_effect=stale_entry_then_fresh),
                ):
                    ok_partial = await self._run_pipeline_with_real_db(
                        db,
                        [_msg("m2", "15r自提", ts=105), _msg("m3", "带全套习题册", ts=108)],
                        ok_classify_with_obs,
                        extra_post_stages=[BenchmarkPlugin()],
                    )
                assert ok_partial is False
                assert bench_recorder.stats()["observations"] == 0
                assert bench_recorder.stats()["total"] == 0
            finally:
                bench_recorder.reset()
            cur = await db.execute("SELECT item_id FROM burst_members WHERE msg_id = 'm2'")
            assert (await cur.fetchone())["item_id"] == item1_id
            cur = await db.execute("SELECT msg_id FROM processed_messages WHERE msg_id = 'm3'")
            assert await cur.fetchone() is None

            # 完全重复 (m1, m2)：幂等跳过，不重复建卡、不抢占归属、返回 True
            stages.reset()
            call_count = 0
            with patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(side_effect=stale_entry_then_fresh),
            ):
                ok_exact = await self._run_pipeline_with_real_db(
                    db,
                    [_msg("m1", "出高数课本九成新", ts=100), _msg("m2", "15r自提", ts=105)],
                    ok_classify,
                )
            assert ok_exact is True
            cur = await db.execute("SELECT COUNT(*) AS c FROM items")
            assert (await cur.fetchone())["c"] == 1

            # 同 head 不同成员集底层唯一键冲突：绝不覆盖既有归属且多余成员不标 processed
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                cid, inserted_new = await insert_item_with_burst_markers(
                    build_item_input(
                        _msg("m1", "出高数课本九成新\n冲突成员", ts=100),
                        ClassifyResult(msg_index=0, category="交易", summary="冲突"),
                        "冲突",
                    ),
                    [
                        ("weflow-legacy", "m1", "出高数课本九成新"),
                        ("weflow-legacy", "m_extra", "冲突成员"),
                    ],
                    burst_id="m1",
                )
            assert inserted_new is False
            assert cid == item1_id
            cur = await db.execute("SELECT msg_id FROM burst_members WHERE msg_id = 'm_extra'")
            assert await cur.fetchone() is None
            cur = await db.execute("SELECT msg_id FROM processed_messages WHERE msg_id = 'm_extra'")
            assert await cur.fetchone() is None
        finally:
            await db.close()

    async def test_realtime_listener_preserves_debounced_batch_size(self):
        """防抖开启且 REALTIME_BATCH_MAX_COUNT=1 时，实时入口不把防抖批拆回单条。"""
        from briefdesk.main import _start_listener

        captured_sizes: list[int | None] = []
        registered_cb = []

        class _FakeSource:
            name = "weflow"
            client = _pipeline_client("weflow")

            def start(self, on_batch):
                registered_cb.append(on_batch)

        async def spy_process(batch, client, batch_size=None, *, origin="unknown"):
            captured_sizes.append(batch_size)
            return True

        with (
            patch("briefdesk.main.process_all_batches", new=AsyncMock(side_effect=spy_process)),
            patch.object(config, "realtime_batch_max_count", 1),
            patch.object(config, "realtime_burst_debounce_seconds", 25),
        ):
            _start_listener(_FakeSource())  # type: ignore[arg-type]
            await registered_cb[0]([_msg("r1"), _msg("r2"), _msg("r3")])
        assert captured_sizes == [3]

    async def test_poll_cycle_defers_active_debounce_bucket_members(self):
        """历史同步须避让实时防抖桶中尚未关闭的成员，防拆散连发组。"""
        from briefdesk.poll_cycle import run_poll_cycle
        from briefdesk.sources_base import DrainableListenerMixin
        from briefdesk.types import PollResult

        class _FakeListener(DrainableListenerMixin):
            def __init__(self) -> None:
                self._batch_buffer = BatchBuffer(AsyncMock(), source="weflow")

        listener = _FakeListener()
        with patch.object(config, "realtime_burst_debounce_seconds", 25):
            listener._batch_buffer.add(_msg("deb1", "头句", source="weflow", session_id="g_demo", ts=1000))

            seen_history_ids: list[str] = []

            async def spy_process(msgs, _client, batch_size=None, *, origin="unknown"):
                seen_history_ids.extend(m.msg_id for m in msgs)
                return True

            class _FakeSource:
                name = "weflow"
                client = _pipeline_client("weflow")

                def __init__(self) -> None:
                    self.listener = listener

                async def fetch_history(self, enabled, is_processed, *, window_start_by_session=None):
                    return PollResult(
                        messages=[
                            _msg("old1", "更早历史消息", source="weflow", session_id="g_demo", ts=900),
                            _msg("deb1", "头句", source="weflow", session_id="g_demo", ts=1000),
                        ],
                        sessions=[],
                        contacts=[],
                        session_count=1,
                    )

            try:
                with (
                    patch(
                        "briefdesk.poll_cycle.get_enabled_sessions",
                        new=AsyncMock(return_value=[{"source": "weflow", "session_id": "g_demo", "name": "群", "is_group": 1}]),
                    ),
                    patch(
                        "briefdesk.poll_cycle._compute_session_windows",
                        new=AsyncMock(return_value={"g_demo": 0}),
                    ),
                    patch("briefdesk.poll_cycle.bulk_upsert_contacts", new=AsyncMock()),
                    patch("briefdesk.poll_cycle.upsert_sessions_from_infos", new=AsyncMock()),
                    patch("briefdesk.poll_cycle.update_session_last_polls", new=AsyncMock()),
                    patch("briefdesk.poll_cycle.process_all_batches", new=AsyncMock(side_effect=spy_process)),
                ):
                    await run_poll_cycle(_FakeSource())  # type: ignore[arg-type]
            finally:
                await listener._batch_buffer.flush()

        assert seen_history_ids == ["old1"], "活跃防抖桶内的 deb1 不得被历史同步抢先拆散提交"

    async def test_rag_core_item_map_propagates_non_missing_operational_error(self):
        """非「无 burst_members 表」的 OperationalError（如库锁繁忙）必须上抛，不得误判无归属。"""
        from briefdesk.plugins.rag.engine import (
            _all_core_item_map,
            _core_item_map_for_keys,
        )

        db = await aiosqlite.connect(":memory:")
        try:
            with (
                patch(
                    "briefdesk.plugins.rag.engine.fetch_all",
                    new=AsyncMock(side_effect=aiosqlite.OperationalError("database is locked")),
                ),
                pytest.raises(aiosqlite.OperationalError, match="database is locked"),
            ):
                await _core_item_map_for_keys(db, [("weflow", "m1")])
            with (
                patch(
                    "briefdesk.plugins.rag.engine.fetch_all",
                    new=AsyncMock(side_effect=aiosqlite.OperationalError("database is locked")),
                ),
                pytest.raises(aiosqlite.OperationalError, match="database is locked"),
            ):
                await _all_core_item_map(db)
        finally:
            await db.close()

class TestMergeRagRestartCascadeChain:
    """正/反向 Merge 成员归属转移、RAG 三入口与对账、重启图片短路与级联删除串联测试。"""

    @pytest.fixture(autouse=True)
    def _clean_stages(self):
        stages.reset()
        yield
        stages.reset()

    async def test_forward_merge_burst_into_pure_image_then_rag_restart_resync_and_delete(
        self, tmp_path: Path
    ):
        """新聚合卡 B 被既有纯图 OCR 卡 A 吸收 → RAG 归属 A → 重启与审核态回加均禁图片短路 → 删 A 全级联。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        rag_db_path = tmp_path / "rag_fwd.sqlite"
        rag_engine = RagEngine(RagSettings(group_only=False), db_factory=AsyncMock(return_value=db))
        rag_plugin = RagPlugin()
        rag_plugin._engine = rag_engine

        await db.execute(
            "INSERT INTO sessions(source, session_id, name, is_group, enabled, last_seen) "
            "VALUES ('weflow-legacy', 'g_demo', '测试群', 1, 1, '2026-01-01')"
        )
        await db.commit()

        dedup_engine = DedupEngine()
        dedup_engine._cache_loaded = True
        ctx = _make_plugin_ctx(dedup_engine)
        stages.set_context(ctx)

        try:
            with (
                patch.object(config, "db_path", str(rag_db_path)),
                patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)),
                patch("briefdesk.ai_ports.is_embedding_enabled", return_value=False),
                patch("briefdesk.ai_ports.embed_model_name", return_value=""),
            ):
                rag_engine.storage = RagStorage(str(rag_db_path))
                await rag_engine.prepare()
                # 1) 预置纯图 OCR 头卡 A（ts=1000）
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "img_a",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "[图片]",
                            "timestamp": 1000,
                        }
                    ]
                )
                item_a = await insert_item(
                    build_item_input(
                        _msg("img_a", "[OCR]\n二手自行车招领海报", ts=1000, image_urls=["poster.jpg"]),
                        ClassifyResult(msg_index=0, category="交易", summary="二手车海报"),
                        "二手车海报",
                    )
                )
                await mark_message_processed("weflow-legacy", "img_a", "[OCR]\n二手自行车招领海报")
                dedup_engine.add_to_cache(
                    item_a,
                    "二手车海报",
                    image_urls=["poster.jpg"],
                    source="weflow-legacy",
                    source_quote="[OCR]\n二手自行车招领海报",
                    allow_image_shortcut=True,
                )

                # 2) 新聚合卡 B（含人工文字 "降价50r" + 补充说明）经 MergePlugin 被 A 吸收，随后 RagPlugin 运行
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "b1",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "降价50r",
                            "timestamp": 1020,
                        },
                        {
                            "source": "weflow-legacy",
                            "msg_id": "b2",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "南门自提可小刀",
                            "timestamp": 1022,
                        },
                    ]
                )
                msg_b1 = _msg("b1", "降价50r", ts=1020)
                msg_b2 = _msg("b2", "南门自提可小刀", ts=1022)
                merged_b_msg = _msg("b1", "降价50r\n南门自提可小刀", ts=1020)
                res_b = ClassifyResult(msg_index=0, category="交易", summary="降价补充", key_info="50r")
                item_b, inserted_new = await insert_item_with_burst_markers(
                    build_item_input(merged_b_msg, res_b, "降价补充"),
                    [
                        ("weflow-legacy", "b1", "降价50r"),
                        ("weflow-legacy", "b2", "南门自提可小刀"),
                    ],
                    burst_id="b1",
                )
                assert inserted_new is True
                batch = BatchContext(
                    messages=[msg_b1, msg_b2],
                    client=_pipeline_client("weflow-legacy"),
                    inserted=[
                        InsertedRow(
                            item_id=item_b,
                            msg=merged_b_msg,
                            result=res_b,
                            title="降价补充",
                            member_msg_ids=("b1", "b2"),
                            is_pure_image_only=False,
                        )
                    ],
                )
                merge_plugin = MergePlugin()
                with (
                    patch("briefdesk.plugins.merge.plugin.judge_merge", new=AsyncMock(return_value=True)),
                    patch("briefdesk.plugins.merge.plugin.summarize_title", new=AsyncMock(return_value="二手车降价50r")),
                ):
                    await merge_plugin.run(batch, ctx)
                assert batch.merged == 1
                assert batch.item_redirects == {item_b: item_a}

                # 同批 RagPlugin.run 为 b1/b2 均写入存活卡 item_a
                await rag_plugin.run(batch, ctx)
                assert rag_engine.storage is not None
                async with rag_engine.storage.read() as idx:
                    rows = await fetch_all(
                        idx,
                        "SELECT msg_id, item_id FROM rag_chunks WHERE msg_id IN ('b1','b2') ORDER BY msg_id",
                    )
                assert [(r["msg_id"], r["item_id"]) for r in rows] == [
                    ("b1", item_a),
                    ("b2", item_a),
                ]

                # RAG _backfill_bodies 同样解析出存活卡 item_a
                bodies = await rag_engine._backfill_bodies(
                    db,
                    [
                        {"source": "weflow-legacy", "msg_id": "b1", "chunk_content": ""},
                        {"source": "weflow-legacy", "msg_id": "b2", "chunk_content": ""},
                    ],
                )
                assert {b["msg_id"]: b["item_id"] for b in bodies} == {
                    "b1": item_a,
                    "b2": item_a,
                }

                # 合并后内存缓存、重启全量装载与审核态 _resync_dedup_cache 均禁止对 A 走图片精确短路
                all_texts = await get_all_item_texts()
                by_id = {t["id"]: t for t in all_texts}
                assert by_id[item_a]["allow_image_shortcut"] is False

                reloaded = DedupEngine()
                with patch("briefdesk.plugins.dedup.engine.is_embedding_enabled", return_value=False):
                    await reloaded.ensure_cache()
                    with patch("briefdesk.plugins.dedup.engine.chat", new=AsyncMock()) as chat_mock:
                        dedup_res = await reloaded.check_dedup(
                            "不相关标题",
                            "其他群",
                            image_urls=["poster.jpg"],
                            source="weflow-legacy",
                            source_quote="[图片]",
                            allow_image_shortcut=True,
                        )
                    assert not dedup_res.is_duplicate
                    chat_mock.assert_not_awaited()

                # 忽略后恢复审核态回加缓存：仍携带 allow_image_shortcut=False，不误触短路
                reloaded.remove_items([item_a])
                ctx.dedup = reloaded
                with patch("briefdesk.server.routes_items._stage_context", return_value=ctx):
                    await _resync_dedup_cache([item_a], 0)
                with patch("briefdesk.plugins.dedup.engine.chat", new=AsyncMock()):
                    res_after_resync = await reloaded.check_dedup(
                        "不相关标题",
                        "其他群",
                        image_urls=["poster.jpg"],
                        source="weflow-legacy",
                        source_quote="[图片]",
                        allow_image_shortcut=True,
                    )
                assert not res_after_resync.is_duplicate

                # 删除存活卡 A：级联删除 img_a、b1、b2 全部 raw/enriched/burst_members，保留 processed
                deleted = await delete_items([item_a], keep_raw_messages=False)
                assert deleted == 1
                for table in ("raw_messages", "enriched_messages", "burst_members", "items"):
                    cur = await db.execute(f"SELECT COUNT(*) AS c FROM {table}")
                    cnt_row = await cur.fetchone()
                    assert cnt_row is not None and cnt_row["c"] == 0, f"{table} 应全部级联清理"
                cur = await db.execute("SELECT msg_id FROM processed_messages ORDER BY msg_id")
                assert [r["msg_id"] for r in await cur.fetchall()] == ["b1", "b2", "img_a"]
        finally:
            await rag_engine.teardown()
            await db.close()

    async def test_reverse_merge_immediate_redirect_reconcile_and_journal_recovery(
        self, tmp_path: Path
    ):
        """覆盖反向吸收既有 chunk 即时重定向、maintenance_gc 对账兜底、Case 1 重放与 journal 恢复。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        rag_db_path = tmp_path / "rag_rev.sqlite"
        journal = RagJournal(str(rag_db_path))
        rag_engine = RagEngine(
            RagSettings(group_only=False),
            db_factory=AsyncMock(return_value=db),
            journal=journal,
        )

        await db.execute(
            "INSERT INTO sessions(source, session_id, name, is_group, enabled, last_seen) "
            "VALUES ('weflow-legacy', 'g_demo', '测试群', 1, 1, '2026-01-01')"
        )
        await db.commit()

        try:
            with (
                patch.object(config, "db_path", str(rag_db_path)),
                patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)),
                patch("briefdesk.ai_ports.is_embedding_enabled", return_value=False),
                patch("briefdesk.ai_ports.embed_model_name", return_value=""),
            ):
                rag_engine.storage = RagStorage(str(rag_db_path))
                await rag_engine.prepare()
                # 1) 旧聚合卡 B（ts=2000）先建立完整 RAG chunk
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "b1",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "周六社团招新面试地点二教",
                            "timestamp": 2000,
                        },
                        {
                            "source": "weflow-legacy",
                            "msg_id": "b2",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "记得带上学生证报名表",
                            "timestamp": 2002,
                        },
                    ]
                )
                msg_b1 = _msg("b1", "周六社团招新面试地点二教", ts=2000)
                msg_b2 = _msg("b2", "记得带上学生证报名表", ts=2002)
                item_b, _ = await insert_item_with_burst_markers(
                    build_item_input(
                        _msg("b1", "周六社团招新面试地点二教\n记得带上学生证报名表", ts=2000),
                        ClassifyResult(msg_index=0, category="活动通知", summary="招新面试"),
                        "招新面试",
                    ),
                    [
                        ("weflow-legacy", "b1", msg_b1.content),
                        ("weflow-legacy", "b2", msg_b2.content),
                    ],
                    burst_id="b1",
                )
                await rag_engine.run(
                    BatchContext(messages=[msg_b1, msg_b2], client=_pipeline_client("weflow-legacy"))
                )

                # 2) 反向吸收：更早回填新卡 A（ts=1500）吸收旧卡 B → Merge 写 redirects，RAG.run 即时改写既有 chunk
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "a1",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "摄影社本周六下午招新通知",
                            "timestamp": 1500,
                        }
                    ]
                )
                msg_a1 = _msg("a1", "摄影社本周六下午招新通知", ts=1500)
                res_a = ClassifyResult(msg_index=0, category="活动通知", summary="摄影社招新")
                item_a = await insert_item(build_item_input(msg_a1, res_a, "摄影社招新"))
                await mark_message_processed("weflow-legacy", "a1", msg_a1.content)
                batch_a = BatchContext(
                    messages=[msg_a1],
                    client=_pipeline_client("weflow-legacy"),
                    inserted=[InsertedRow(item_id=item_a, msg=msg_a1, result=res_a, title="摄影社招新")],
                )
                ctx = _make_plugin_ctx()
                with (
                    patch("briefdesk.plugins.merge.plugin.judge_merge", new=AsyncMock(return_value=True)),
                    patch("briefdesk.plugins.merge.plugin.summarize_title", new=AsyncMock(return_value="摄影社周六招新面试")),
                ):
                    await MergePlugin().run(batch_a, ctx)
                assert batch_a.item_redirects == {item_b: item_a}
                # 2a) 真实注入 redirect_chunk_item_ids 失败：校验登记全量刷新且旧 UUID 保留，
                #     随后由 maintenance_gc() 权威对账真正修复并触发刷新。
                rag_engine._vec_full_retry = False
                with (
                    patch(
                        "briefdesk.plugins.rag.engine.redirect_chunk_item_ids",
                        new=AsyncMock(side_effect=RuntimeError("injected redirect fail")),
                    ),
                    pytest.raises(RuntimeError, match="injected redirect fail"),
                ):
                    await rag_engine.run(batch_a)
                assert rag_engine._vec_full_retry is True
                assert rag_engine.storage is not None
                async with rag_engine.storage.read() as idx:
                    stale_row = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'b2'"
                    )
                assert stale_row is not None and stale_row["item_id"] == item_b

                rag_engine._vec_full_retry = False
                prev_obligation = rag_engine._vec_full_obligation
                await rag_engine.maintenance_gc()
                assert rag_engine._vec_full_retry is True
                assert rag_engine._vec_full_obligation > prev_obligation
                async with rag_engine.storage.read() as idx:
                    row_b2 = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'b2'"
                    )
                assert row_b2 is not None and row_b2["item_id"] == item_a

                # 2b) 正常反向吸收即时重定向路径：再次把 b1 改为旧 UUID，走真实 rag_engine.run(batch_a)
                async with rag_engine.storage.transaction() as idx:
                    await idx.execute(
                        "UPDATE rag_chunks SET item_id = ? WHERE msg_id = 'b1'",
                        (item_b,),
                    )
                await rag_engine.run(batch_a)
                async with rag_engine.storage.read() as idx:
                    rows = await fetch_all(
                        idx, "SELECT msg_id, item_id FROM rag_chunks ORDER BY msg_id"
                    )
                assert [(r["msg_id"], r["item_id"]) for r in rows] == [
                    ("a1", item_a),
                    ("b1", item_a),
                    ("b2", item_a),
                ]

                # 4) Case 1 重放（batch.inserted 为空，而 b2 chunk 丢失）与 journal 恢复 _pending_content 均从核心权威恢复 item_a
                async with rag_engine.storage.transaction() as idx:
                    await idx.execute("DELETE FROM rag_chunks WHERE msg_id = 'b2'")
                await rag_engine.run(
                    BatchContext(messages=[msg_b2], client=_pipeline_client("weflow-legacy"))
                )
                async with rag_engine.storage.read() as idx:
                    replayed = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'b2'"
                    )
                assert replayed is not None and replayed["item_id"] == item_a

                # 5) 真实 recover_pending() journal 恢复：从核心权威恢复 b2 → item_a
                async with rag_engine.storage.transaction() as idx:
                    await idx.execute("DELETE FROM rag_chunks WHERE msg_id = 'b2'")
                journal.append([("weflow-legacy", "b2")])
                with patch(
                    "briefdesk.ai_ports.embed_texts",
                    new=AsyncMock(side_effect=lambda texts: [[0.1, 0.2] for _ in texts]),
                ):
                    await rag_engine.recover_pending()
                assert rag_engine.recovery_ready is True
                async with rag_engine.storage.read() as idx:
                    recovered = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'b2'"
                    )
                assert recovered is not None and recovered["item_id"] == item_a

                # 6) 核心删卡（keep_raw_messages=True）后真实 recover_pending() 落库必须清空旧 chunk UUID 为 ""
                await delete_items([item_a], keep_raw_messages=True)
                pending_row_cleared, hosted_cleared = await rag_engine._pending_content(
                    db, ("weflow-legacy", "b2"), {("weflow-legacy", "g_demo")}
                )
                assert hosted_cleared is True
                assert pending_row_cleared is not None and pending_row_cleared.item_id == ""
                journal.append([("weflow-legacy", "b2")])
                with patch(
                    "briefdesk.ai_ports.embed_texts",
                    new=AsyncMock(side_effect=lambda texts: [[0.3, 0.4] for _ in texts]),
                ):
                    await rag_engine.recover_pending()
                assert rag_engine.recovery_ready is True
                async with rag_engine.storage.read() as idx:
                    persisted_cleared = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'b2'"
                    )
                assert persisted_cleared is not None and persisted_cleared["item_id"] == ""
        finally:
            await rag_engine.teardown()
            await db.close()

    async def test_backfill_step_rechecks_core_item_id_after_concurrent_merge(
        self, tmp_path: Path
    ):
        """回填锁外嵌入期间若实时合并完成 B→A，持锁落库前重查核心归属不得反写旧 UUID B。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        rag_db_path = tmp_path / "rag_bf_race.sqlite"
        rag_engine = RagEngine(
            RagSettings(group_only=False, backfill_days=-1),
            db_factory=AsyncMock(return_value=db),
        )
        await db.execute(
            "INSERT INTO sessions(source, session_id, name, is_group, enabled, last_seen) "
            "VALUES ('weflow-legacy', 'g_demo', '测试群', 1, 1, '2026-01-01')"
        )
        await db.commit()
        try:
            with (
                patch.object(config, "db_path", str(rag_db_path)),
                patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)),
                patch("briefdesk.ai_ports.is_embedding_enabled", return_value=True),
                patch("briefdesk.ai_ports.embed_model_name", return_value="m-test"),
            ):
                rag_engine.storage = RagStorage(str(rag_db_path))
                await rag_engine.prepare()
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "m_a",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "摄影社周六招新通知头句",
                            "timestamp": 1000,
                        },
                        {
                            "source": "weflow-legacy",
                            "msg_id": "m_b",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u2",
                            "sender_name": "乙",
                            "content": "摄影社招新面试地点二教",
                            "timestamp": 1010,
                        },
                    ]
                )
                msg_a = _msg("m_a", "摄影社周六招新通知头句", sender_id="u1", ts=1000)
                msg_b = _msg("m_b", "摄影社招新面试地点二教", sender_id="u2", ts=1010)
                res_a = ClassifyResult(msg_index=0, category="活动通知", summary="招新甲")
                res_b = ClassifyResult(msg_index=0, category="活动通知", summary="招新乙")
                item_a = await insert_item(build_item_input(msg_a, res_a, "招新甲"))
                item_b = await insert_item(build_item_input(msg_b, res_b, "招新乙"))
                await mark_message_processed("weflow-legacy", "m_a", msg_a.content)
                await mark_message_processed("weflow-legacy", "m_b", msg_b.content)

                embed_started = asyncio.Event()
                release_embed = asyncio.Event()

                async def slow_embed(texts: list[str]) -> list[list[float]]:
                    embed_started.set()
                    await release_embed.wait()
                    return [[0.2, 0.8] for _ in texts]

                with patch("briefdesk.ai_ports.embed_texts", new=AsyncMock(side_effect=slow_embed)):
                    bf_task = asyncio.create_task(rag_engine.backfill_step(2000))
                    await embed_started.wait()
                    # 锁外等待嵌入期间，实时合并把 item_b 吸收进 item_a
                    merge_batch = BatchContext(
                        messages=[msg_b],
                        client=_pipeline_client("weflow-legacy"),
                        inserted=[InsertedRow(item_id=item_b, msg=msg_b, result=res_b, title="招新乙")],
                    )
                    with (
                        patch("briefdesk.plugins.merge.plugin.judge_merge", new=AsyncMock(return_value=True)),
                        patch("briefdesk.plugins.merge.plugin.summarize_title", new=AsyncMock(return_value="招新合并")),
                    ):
                        await MergePlugin().run(merge_batch, _make_plugin_ctx())
                    release_embed.set()
                    await bf_task

                assert rag_engine.storage is not None
                async with rag_engine.storage.read() as idx:
                    row_b = await fetch_one(
                        idx, "SELECT item_id FROM rag_chunks WHERE msg_id = 'm_b'"
                    )
                assert row_b is not None and row_b["item_id"] == item_a, (
                    "回填持锁写回前必须重查核心权威归属，不得反写已吸收的旧 UUID"
                )
        finally:
            await rag_engine.teardown()
            await db.close()

    async def test_same_second_three_card_survivor_refresh_preserves_all_content(self):
        """同秒三卡 A/B/C（不同发送者，时间 100/100/101）：A 合入 B 后，后续遍历 B 再与 C 合并须重读 DB 快照，绝不覆盖 A。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        dedup_engine = DedupEngine()
        dedup_engine._cache_loaded = True
        ctx = _make_plugin_ctx(dedup_engine)
        try:
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                m_a = _msg(
                    "m_a",
                    "A句正文：周六下午两点讲座",
                    sender_id="u_a",
                    sender_name="甲",
                    ts=100,
                    image_urls=["a.jpg"],
                )
                m_b = _msg(
                    "m_b",
                    "B句正文：地点在二教报告厅",
                    sender_id="u_b",
                    sender_name="乙",
                    ts=100,
                    image_urls=["b.jpg"],
                )
                m_c = _msg(
                    "m_c",
                    "C句正文：扫码报名领学时",
                    sender_id="u_c",
                    sender_name="丙",
                    ts=101,
                    image_urls=["c.jpg"],
                )
                r_a = ClassifyResult(
                    msg_index=0, category="活动通知", summary="讲座A", key_info="周六两点", start="2026-05-02 14:00"
                )
                r_b = ClassifyResult(
                    msg_index=1, category="活动通知", summary="讲座B", key_info="二教报告厅"
                )
                r_c = ClassifyResult(
                    msg_index=2, category="活动通知", summary="讲座C", key_info="扫码报名", end="2026-05-01 23:59"
                )
                id_a = await insert_item(build_item_input(m_a, r_a, "讲座A"))
                id_b = await insert_item(build_item_input(m_b, r_b, "讲座B"))
                id_c = await insert_item(build_item_input(m_c, r_c, "讲座C"))
                dedup_engine.add_to_cache(id_a, "讲座A", image_urls=["a.jpg"], source="weflow-legacy", source_quote=m_a.content, allow_image_shortcut=False)
                dedup_engine.add_to_cache(id_b, "讲座B", image_urls=["b.jpg"], source="weflow-legacy", source_quote=m_b.content, allow_image_shortcut=False)
                dedup_engine.add_to_cache(id_c, "讲座C", image_urls=["c.jpg"], source="weflow-legacy", source_quote=m_c.content, allow_image_shortcut=False)

                batch = BatchContext(
                    messages=[m_a, m_b, m_c],
                    client=_pipeline_client("weflow-legacy"),
                    inserted=[
                        InsertedRow(item_id=id_a, msg=m_a, result=r_a, title="讲座A"),
                        InsertedRow(item_id=id_b, msg=m_b, result=r_b, title="讲座B"),
                        InsertedRow(item_id=id_c, msg=m_c, result=r_c, title="讲座C"),
                    ],
                )
                with (
                    patch("briefdesk.plugins.merge.plugin.judge_merge", new=AsyncMock(return_value=True)),
                    patch("briefdesk.plugins.merge.plugin.summarize_title", new=AsyncMock(return_value="讲座汇总")),
                ):
                    await MergePlugin().run(batch, ctx)

                # 三卡全部收敛到存活卡 B，A/B/C 的正文、图片、关键信息、主时间点与成员归属全部保留
                cur = await db.execute("SELECT * FROM items")
                items = [dict(r) for r in await cur.fetchall()]
                assert len(items) == 1
                survivor = items[0]
                assert survivor["id"] == id_b
                assert "A句正文：周六下午两点讲座" in survivor["source_quote"]
                assert "B句正文：地点在二教报告厅" in survivor["source_quote"]
                assert "C句正文：扫码报名领学时" in survivor["source_quote"]
                assert set(json.loads(survivor["image_urls"])) == {"a.jpg", "b.jpg", "c.jpg"}
                assert survivor["start"] == "2026-05-02 14:00"
                assert survivor["end"] == "2026-05-01 23:59"
                cur = await db.execute(
                    "SELECT msg_id, item_id FROM burst_members WHERE msg_id IN ('m_a', 'm_c') ORDER BY msg_id"
                )
                assert [(r["msg_id"], r["item_id"]) for r in await cur.fetchall()] == [
                    ("m_a", id_b),
                    ("m_c", id_b),
                ]
        finally:
            await db.close()

    async def test_merge_same_batch_skips_already_absorbed_row_and_cleans_queues(self):
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                m1 = _msg("m1", "第一段活动通知内容", ts=1000)
                m2 = _msg("m2", "第二段活动通知补充", ts=1010)
                r1 = ClassifyResult(msg_index=0, category="活动通知", summary="通知甲")
                r2 = ClassifyResult(msg_index=1, category="活动通知", summary="通知乙")
                id1 = await insert_item(build_item_input(m1, r1, "通知甲"))
                id2 = await insert_item(build_item_input(m2, r2, "通知乙"))
                batch = BatchContext(
                    messages=[m1, m2],
                    client=_pipeline_client("weflow-legacy"),
                    inserted=[
                        InsertedRow(item_id=id1, msg=m1, result=r1, title="通知甲"),
                        InsertedRow(item_id=id2, msg=m2, result=r2, title="通知乙"),
                    ],
                )
                batch.reembed_queue.append((id2, "旧", "旧", None, "weflow-legacy"))
                judge_calls = 0

                async def fake_judge(*_args, **_kwargs) -> bool:
                    nonlocal judge_calls
                    judge_calls += 1
                    return True

                with (
                    patch("briefdesk.plugins.merge.plugin.judge_merge", new=AsyncMock(side_effect=fake_judge)),
                    patch("briefdesk.plugins.merge.plugin.summarize_title", new=AsyncMock(return_value="合并通知")),
                ):
                    await MergePlugin().run(batch, _make_plugin_ctx())
                assert batch.merged == 1
                assert judge_calls == 1, "已被同批前序吸收的 id2 不得再次触发合并判定"
                assert batch.item_redirects == {id2: id1}
                assert all(e[0] != id2 for e in batch.reembed_queue)
        finally:
            await db.close()

    async def test_merge_after_run_without_title_job_rechecks_snapshot_under_lock(self):
        """无标题待办的补嵌返回时，若等待期间卡片已被删或忽略，绝不复活幽灵缓存或覆写资格。"""
        from types import SimpleNamespace

        engine = DedupEngine()
        engine._embed_cache_ok = True
        batch = BatchContext(messages=[], client=_pipeline_client("weflow-legacy"))
        batch.reembed_queue.append(
            ("deleted-id", "旧标题", "[OCR]\n海报", ["a.jpg"], "weflow-legacy", True)
        )
        batch.reembed_queue.append(
            ("ignored-id", "旧标题2", "[OCR]\n海报2", ["b.jpg"], "weflow-legacy", True)
        )

        async def fake_snapshot(item_id: str):
            if item_id == "deleted-id":
                return None  # 嵌入期间被删除
            return ("旧标题2", "", "[OCR]\n海报2", '["b.jpg"]', -1)  # 嵌入期间被忽略

        with (
            patch("briefdesk.ai_ports.is_embedding_enabled", return_value=True),
            patch(
                "briefdesk.ai_ports.embed_texts",
                new=AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]]),
            ),
            patch(
                "briefdesk.db.get_existing_item_ids",
                new=AsyncMock(return_value={"deleted-id", "ignored-id"}),
            ),
            patch(
                "briefdesk.db.get_item_title_snapshot",
                new=AsyncMock(side_effect=fake_snapshot),
            ),
        ):
            await MergePlugin().after_run(batch, SimpleNamespace(dedup=engine))  # type: ignore[arg-type]
        assert engine._cache == [], "嵌入等待期间被删或忽略的卡片不得复活进缓存"


class TestImageShortcutContextCascadeAndExport:
    """Benchmark 探针签名、上下文多段图 OCR 回填、三处级联清理与训练导出防错配测试。"""

    async def test_probe_dedup_engine_accepts_allow_image_shortcut(self):
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            with (
                patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)),
                patch("briefdesk.plugins.dedup.engine.is_embedding_enabled", return_value=False),
                patch("briefdesk.plugins.dedup.engine.merge_source_group", new=AsyncMock()),
                patch("briefdesk.plugins.dedup.engine.chat", new=AsyncMock()),
            ):
                iid = await insert_item(
                    build_item_input(
                        _msg("p1", "[OCR]\n社团招新海报", image_urls=["a.jpg"]),
                        ClassifyResult(msg_index=0, category="活动通知", summary="招新"),
                        "招新",
                    )
                )
                probe = _ProbeDedupEngine([iid])
                hit = await probe.check_dedup(
                    "招新",
                    "群",
                    image_urls=["a.jpg"],
                    source="weflow-legacy",
                    source_quote="[图片]",
                    allow_image_shortcut=True,
                )
                assert hit.is_duplicate is True
                assert probe.channel == "exact"

                probe2 = _ProbeDedupEngine([iid])
                miss = await probe2.check_dedup(
                    "不相关标题",
                    "群",
                    image_urls=["a.jpg"],
                    source="weflow-legacy",
                    source_quote="[OCR]\n海报\n降价50r",
                    allow_image_shortcut=False,
                )
                assert miss.is_duplicate is False
                assert probe2.channel != "exact"
        finally:
            await db.close()

    async def test_context_prefers_enriched_for_single_and_multi_image_placeholder(self):
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                await bulk_insert_raw_messages(
                    [
                        {
                            "source": "weflow-legacy",
                            "msg_id": "img_single",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "[图片]",
                            "timestamp": 1000,
                        },
                        {
                            "source": "weflow-legacy",
                            "msg_id": "img_multi",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u1",
                            "sender_name": "甲",
                            "content": "[图片][图片]",
                            "timestamp": 1001,
                        },
                        {
                            "source": "weflow-legacy",
                            "msg_id": "img_legacy",
                            "session_id": "g_demo",
                            "group_name": "测试群",
                            "sender_id": "u2",
                            "sender_name": "乙",
                            "content": "[图片]",
                            "timestamp": 1002,
                        },
                    ]
                )
                # 无独立 items 行，仅通过 enriched_messages 回填单条 OCR
                await mark_message_processed(
                    "weflow-legacy", "img_single", "[OCR]\n[图片 1 OCR 结果]\n单图真实正文"
                )
                await mark_message_processed(
                    "weflow-legacy", "img_multi", "[OCR]\n多图真实正文"
                )
                # 历史旧卡无 enriched_messages，回退 items.source_quote
                await insert_item(
                    build_item_input(
                        _msg("img_legacy", "[OCR]\n旧卡回退正文", ts=1002, image_urls=["old.jpg"]),
                        ClassifyResult(msg_index=0, category="活动通知", summary="旧卡"),
                        "旧卡",
                    )
                )
                msgs = await get_context_messages("weflow-legacy", "g_demo", 1001)
            by_id = {m["msg_id"]: m["content"] for m in msgs}
            assert by_id["img_single"] == "单图真实正文"
            assert by_id["img_multi"] == "多图真实正文"
            assert by_id["img_legacy"] == "旧卡回退正文"
        finally:
            await db.close()

    async def test_cascade_cleanup_across_delete_purge_and_delete_category(self):
        """覆盖 delete_items(False/True)、purge_expired_ignored 与 delete_category(purge_items=True)。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)

        async def _seed_burst(prefix: str, category: str) -> str:
            await bulk_insert_raw_messages(
                [
                    {
                        "source": "weflow-legacy",
                        "msg_id": f"{prefix}_1",
                        "session_id": "g_demo",
                        "group_name": "测试群",
                        "sender_id": "u1",
                        "sender_name": "甲",
                        "content": f"{prefix}第一句",
                        "timestamp": 1000,
                    },
                    {
                        "source": "weflow-legacy",
                        "msg_id": f"{prefix}_2",
                        "session_id": "g_demo",
                        "group_name": "测试群",
                        "sender_id": "u1",
                        "sender_name": "甲",
                        "content": f"{prefix}第二句",
                        "timestamp": 1001,
                    },
                ]
            )
            item_id, inserted = await insert_item_with_burst_markers(
                build_item_input(
                    _msg(f"{prefix}_1", f"{prefix}第一句\n{prefix}第二句"),
                    ClassifyResult(msg_index=0, category=category, summary=prefix),
                    prefix,
                ),
                [
                    ("weflow-legacy", f"{prefix}_1", f"{prefix}第一句"),
                    ("weflow-legacy", f"{prefix}_2", f"{prefix}第二句"),
                ],
                burst_id=f"{prefix}_1",
            )
            assert inserted is True
            return item_id

        try:
            with patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                # 另插一条 item_id="" 的排除/判重记录，任何删除路径均不得误删
                await db.execute(
                    "INSERT INTO burst_members(burst_id, item_id, source, msg_id, member_idx, created_at) "
                    "VALUES ('excl_1', '', 'weflow-legacy', 'excl_1', 0, '2026-01-01')"
                )
                await db.commit()

                # 1) delete_items(keep_raw_messages=True)：保留 raw/enriched，清理 burst_members
                id_keep = await _seed_burst("keep", "交易")
                assert await delete_items([id_keep], keep_raw_messages=True) == 1
                cur = await db.execute("SELECT COUNT(*) AS c FROM raw_messages WHERE msg_id LIKE 'keep_%'")
                assert (await cur.fetchone())["c"] == 2
                cur = await db.execute("SELECT COUNT(*) AS c FROM burst_members WHERE item_id = ?", (id_keep,))
                assert (await cur.fetchone())["c"] == 0

                # 2) purge_expired_ignored：删除全部成员 raw/enriched/burst_members，保留 processed
                id_purge = await _seed_burst("purge", "交易")
                await db.execute(
                    "UPDATE items SET is_verified = -1, verified_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
                    (id_purge,),
                )
                await db.commit()
                with patch("briefdesk.events.event_bus.publish", new=AsyncMock()):
                    assert await purge_expired_ignored(24) == 1
                for tbl in ("raw_messages", "enriched_messages", "burst_members"):
                    cur = await db.execute(f"SELECT COUNT(*) AS c FROM {tbl} WHERE msg_id LIKE 'purge_%'")
                    assert (await cur.fetchone())["c"] == 0
                cur = await db.execute("SELECT COUNT(*) AS c FROM processed_messages WHERE msg_id LIKE 'purge_%'")
                assert (await cur.fetchone())["c"] == 2

                # 3) delete_category(purge_items=True)：同步清理全部成员 raw/enriched/burst_members
                cur = await db.execute("SELECT id FROM categories WHERE name = '交易'")
                cat_id = (await cur.fetchone())["id"]
                id_cat = await _seed_burst("cat", "交易")
                row, deleted_ids = await delete_category(cat_id, purge_items=True)
                assert row is not None and id_cat in deleted_ids
                for tbl in ("raw_messages", "enriched_messages", "burst_members"):
                    cur = await db.execute(f"SELECT COUNT(*) AS c FROM {tbl} WHERE msg_id LIKE 'cat_%'")
                    assert (await cur.fetchone())["c"] == 0
                cur = await db.execute("SELECT COUNT(*) AS c FROM processed_messages WHERE msg_id LIKE 'cat_%'")
                assert (await cur.fetchone())["c"] == 2

                # item_id="" 排除记录完好无损
                cur = await db.execute("SELECT COUNT(*) AS c FROM burst_members WHERE msg_id = 'excl_1'")
                assert (await cur.fetchone())["c"] == 1
        finally:
            await db.close()

    async def test_export_filter_training_burst_recovery_and_fail_closed(self, tmp_path: Path):
        """训练导出：完整多成员观察恢复 enriched+raw 拼接；坏形态/缺成员/残缺历史观察 fail-closed 且不压 both 用例。"""
        import scripts.export_filter_training as exporter

        db_path = tmp_path / "source.sqlite"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE raw_messages (
                source TEXT, msg_id TEXT, session_id TEXT, group_name TEXT,
                sender_id TEXT, sender_name TEXT, content TEXT, timestamp INTEGER
            );
            CREATE TABLE enriched_messages (
                source TEXT, msg_id TEXT, content TEXT, created_at TEXT
            );
            CREATE TABLE burst_members (
                burst_id TEXT, item_id TEXT, source TEXT, msg_id TEXT,
                member_idx INTEGER, created_at TEXT, PRIMARY KEY(source, msg_id)
            );
            """
        )
        conn.executemany(
            "INSERT INTO raw_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("weflow", "m1", "g1", "测试群", "u1", "甲", "降价急出", 1000),
                ("weflow", "m2", "g1", "测试群", "u1", "甲", "[图片]", 1002),
                ("weflow", "m_other_sess", "g2", "别群", "u1", "甲", "跨会话", 1003),
                ("weflow", "no_grp1", "g1", "", "u1", "甲", "无群名头句", 1010),
                ("weflow", "no_grp2", "g1", "", "u1", "甲", "无群名尾句", 1011),
                ("weflow", "no_ts1", "g1", "测试群", "u1", "甲", "零时间头句", 0),
                ("weflow", "no_ts2", "g1", "测试群", "u1", "甲", "零时间尾句", 1012),
                ("weflow", "leg1", "g1", "测试群", "u2", "乙", "历史头句", 2000),
                ("weflow", "leg2", "g1", "测试群", "u2", "乙", "历史尾句", 2001),
            ],
        )
        conn.execute(
            "INSERT INTO enriched_messages VALUES ('weflow', 'm2', '[OCR]\n机械键盘海报', '2026-01-01')"
        )
        conn.executemany(
            "INSERT INTO burst_members VALUES (?, '', 'weflow', ?, ?, '2026-01-01')",
            [("leg1", "leg1", 0), ("leg1", "leg2", 1)],
        )
        conn.commit()
        conn.close()

        fp = "a1b2c3d4e5f6a7b8"
        cid_ok = stable_case_id("classify", ["m1"])
        cid_bad = stable_case_id("classify", ["leg1"])
        cid_no_meta = stable_case_id("classify", ["no_grp1"])
        observations: list[dict[str, Any]] = [
            # 0) 同 dedupe_key 前置坏记录：不得抢占 seen_keys 挡掉紧随其后的合法观察 (1)
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_ok,
                "outcome": "include",
                "category": "交易",
                "key": "键盘",
                "quote": "降价急出",
                "batch_fingerprint": fp,
                "burst_msg_ids": [],
            },
            # 1) 合法多成员观察：恢复 m1 + enriched(m2)
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_ok,
                "outcome": "include",
                "category": "交易",
                "key": "键盘",
                "quote": "降价急出",
                "batch_fingerprint": fp,
                "burst_msg_ids": ["m1", "m2"],
            },
            # 2) 显式空数组：绝不降级单条
            {
                "source": "weflow",
                "msg_id": "leg1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "fedcba987654abcd",
                "burst_msg_ids": [],
            },
            # 3) 重复成员
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "aaaaaaaaaaaaaaaa",
                "burst_msg_ids": ["m1", "m1"],
            },
            # 4) 错头成员
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "bbbbbbbbbbbbbbbb",
                "burst_msg_ids": ["m2", "m1"],
            },
            # 5) 跨会话成员
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "cccccccccccccccc",
                "burst_msg_ids": ["m1", "m_other_sess"],
            },
            # 6) 缺失成员
            {
                "source": "weflow",
                "msg_id": "m1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "dddddddddddddddd",
                "burst_msg_ids": ["m1", "missing_id"],
            },
            # 7) 无 burst_msg_ids 但库内 burst_members 显示为多成员：拒导
            {
                "source": "weflow",
                "msg_id": "leg1",
                "case_id": cid_bad,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "eeeeeeeeeeeeeeee",
            },
            # 8) 缺 group_name 基础元数据：fail-closed 拒导且不占 identities
            {
                "source": "weflow",
                "msg_id": "no_grp1",
                "case_id": cid_no_meta,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "1234567890abcdef",
                "burst_msg_ids": ["no_grp1", "no_grp2"],
            },
            # 9) 缺有效 timestamp（timestamp=0）：fail-closed 拒导
            {
                "source": "weflow",
                "msg_id": "no_ts1",
                "case_id": cid_no_meta,
                "outcome": "include",
                "category": "交易",
                "key": "k",
                "quote": "q",
                "batch_fingerprint": "2345678901abcdef",
                "burst_msg_ids": ["no_ts1", "no_ts2"],
            },
        ]

        reader = exporter.RawMessageReader(db_path)
        sanitizer = exporter.TrainingSanitizer()
        skipped: dict[str, int] = {}
        try:
            records, _trusted, identities = await exporter.build_observation_records(
                observations, reader, sanitizer, skipped
            )
        finally:
            reader.close()

        assert len(records) == 1
        assert records[0]["input"]["content"] == "降价急出\n[OCR]\n机械键盘海报"
        assert identities == [(cid_ok, "weflow", "m1")]
        assert skipped["invalid_burst_members"] == 7
        assert skipped["missing_content"] == 1
        assert skipped["incomplete_burst_observation"] == 1
        # cid_bad 的全部坏观察均未占 identities，确保 --source both 不会压掉对应的 case 样本
        assert all(ident[0] not in {cid_bad, cid_no_meta} for ident in identities)

        # 端到端验证 --source both：合法聚合观察压掉同身份 case，坏聚合观察不压掉完整 case
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        (cases_dir / "classify.fromweb.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": cid_ok,
                            "origin": "recorder",
                            "batch_fingerprint": fp,
                            "messages": [
                                {
                                    "msg_id": "m1",
                                    "content": "降价急出\n[OCR]\n机械键盘海报",
                                    "sender_name": "甲",
                                    "group_name": "测试群",
                                    "timestamp": 1000,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [{"index": 0, "category": "交易"}],
                        },
                        {
                            "id": cid_bad,
                            "origin": "recorder",
                            "batch_fingerprint": "fedcba987654abcd",
                            "messages": [
                                {
                                    "msg_id": "leg1",
                                    "content": "完整用例正文应被保留",
                                    "sender_name": "甲",
                                    "group_name": "测试群",
                                    "timestamp": 1000,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [{"index": 0, "category": "交易"}],
                        },
                        {
                            "id": cid_no_meta,
                            "origin": "recorder",
                            "batch_fingerprint": "1234567890abcdef",
                            "messages": [
                                {
                                    "msg_id": "no_grp1",
                                    "content": "元数据完整的用例应保留",
                                    "sender_name": "甲",
                                    "group_name": "测试群",
                                    "timestamp": 1010,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [{"index": 0, "category": "交易"}],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        library = exporter.load_cases([cases_dir], features=("classify",))
        reader2 = exporter.RawMessageReader(db_path)
        skipped_both: dict[str, int] = {}
        try:
            both_records, _counts, _trusted2 = await exporter.build_records(
                library=library,
                observations=observations,
                reader=reader2,
                sanitizer=exporter.TrainingSanitizer(),
                skipped=skipped_both,
            )
        finally:
            reader2.close()
        by_cid = {r["provenance"]["case_id"]: r for r in both_records}
        assert set(by_cid) == {cid_ok, cid_bad, cid_no_meta}
        assert by_cid[cid_ok]["label"]["key"] == "键盘", "合法聚合观察优先于无 key 的 case 记录"
        assert by_cid[cid_bad]["input"]["content"] == "完整用例正文应被保留", "坏聚合观察不得压掉完整 case"
        assert by_cid[cid_no_meta]["input"]["content"] == "元数据完整的用例应保留", "缺元数据观察不得压掉完整 case"
