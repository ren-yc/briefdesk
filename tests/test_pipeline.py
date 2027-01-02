"""pipeline 骨架与阶段插件测试：不触发真实 AI，DB 用内存库/桩。"""

import asyncio
import contextlib
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite
import pytest

from briefdesk import announcements, stages
from briefdesk import pipeline as pipeline_module
from briefdesk.config import Settings, config
from briefdesk.db import init_schema
from briefdesk.pipeline import (
    _check_vision_without_ocr,
    _mark_skipped,
    _split_batches,
    get_active_batches,
    process_all_batches,
    set_processing_paused,
)
from briefdesk.plugin.base import PluginContext
from briefdesk.plugins.dedup.engine import build_item_input
from briefdesk.plugins.dedup.plugin import DedupPlugin
from briefdesk.plugins.merge.engine import (
    _merge_image_urls,
    _merge_key_info,
    _merge_quote,
    _merge_time_points,
    _parse_extra_json,
)
from briefdesk.plugins.merge.plugin import MergePlugin
from briefdesk.plugins.ocr.plugin import OcrPlugin
from briefdesk.sources_base import MediaError
from briefdesk.types import (
    BatchContext,
    ClassifyOutcome,
    ClassifyResult,
    DedupResult,
    InsertedRow,
    InternalMessage,
)
from tests._helpers import _pipeline_client, _pipeline_msg


async def _noop_async(*args, **kwargs):
    return None


def _noop_sync(*args, **kwargs):
    return None


async def test_context_sidepath_failure_cannot_replace_pipeline_result(monkeypatch):
    flush = AsyncMock(side_effect=OSError("fictional stats failure"))
    monkeypatch.setattr(pipeline_module, "maybe_flush_context_stats", flush)

    @pipeline_module._track_active_batches
    async def success():
        return True

    @pipeline_module._track_active_batches
    async def failure():
        raise ValueError("production failure")

    assert await success() is True
    with pytest.raises(ValueError, match="production failure"):
        await failure()
    assert flush.await_count == 2


async def test_context_flush_does_not_wait_after_propagated_cancellation(monkeypatch):
    flush = AsyncMock()
    monkeypatch.setattr(pipeline_module, "maybe_flush_context_stats", flush)

    @pipeline_module._track_active_batches
    async def cancelled():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await cancelled()
    flush.assert_not_awaited()
    assert pipeline_module.get_active_batches() == 0


class _Stage:
    """最小 StagePlugin 假实现（结构化类型，无需继承）。"""

    def __init__(self, slot, run, priority=0, before=None, after=None):
        self.slot = slot
        self.priority = priority
        self._run_fn = run
        self._before = before
        self._after = after

    async def run(self, batch, ctx):
        await self._run_fn(batch, ctx)

    async def before_run(self, batch, ctx):
        if self._before is not None:
            await self._before(batch, ctx)

    async def after_run(self, batch, ctx):
        if self._after is not None:
            await self._after(batch, ctx)


def _classify_stage(fn):
    """包装 classify 函数（messages -> ClassifyOutcome）为 classify 槽位阶段。"""

    async def run(batch, ctx):
        batch.outcomes = await fn(batch.messages)

    return _Stage("classify", run)


def _install_dedup_stage(engine):
    """注册真实 DedupPlugin（可注入假引擎；None = 引擎未就绪路径）。"""
    plugin = DedupPlugin()
    plugin._engine = engine
    stages.register_stage(plugin)
    return plugin


def _install_merge_stage():
    plugin = MergePlugin()
    stages.register_stage(plugin)
    return plugin


def _dedup_engine_mock():
    """行为与 DedupEngine 端口一致的最小假引擎。"""
    return Mock(
        preembed_batch=AsyncMock(return_value=None),
        # 用真实契约类型而非 SimpleNamespace：假引擎缺字段应当在此暴露，
        # 不该由生产侧 getattr 兜住
        check_dedup=AsyncMock(return_value=DedupResult(is_duplicate=False)),
        add_to_cache=Mock(),
        flush_pending_embeddings=AsyncMock(),
    )


class _StageTestBase:
    """阶段测试基座：注册表隔离 + 装配期上下文。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        stages.reset()
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=stages.register_stage,
        )
        stages.set_context(self.ctx)
        yield
        stages.reset()


class TestBuildItemInput(unittest.TestCase):
    def _msg(self):
        return InternalMessage(
            msg_id="m1",
            content="原始内容",
            sender_name="Alice",
            sender_id="uid1",
            session_id="s1",
            group_name="group",
            timestamp=123456,
            source="weflow-legacy",
            image_urls=["a.jpg"],
        )

    def test_content_hash_stable_and_nonempty(self):
        result = ClassifyResult(
            msg_index=0, category="学术", summary="标题", quote="内容"
        )
        item = build_item_input(self._msg(), result, "标题")
        assert item["content_hash"]
        assert len(item["content_hash"]) == 16
        assert item["content_hash"] == build_item_input(self._msg(), result, "标题")["content_hash"]

    def test_image_urls_serialized(self):
        result = ClassifyResult(msg_index=0, category="学术")
        item = build_item_input(self._msg(), result, "标题")
        assert item["image_urls"] == '["a.jpg"]'

    def test_sender_fields_preserved(self):
        result = ClassifyResult(msg_index=0, category="学术")
        item = build_item_input(self._msg(), result, "标题")
        assert item["sender_name"] == "Alice"
        assert item["source_msg_id"] == "m1"

    def test_extra_times_serialized(self):
        # 多时间点以 JSON 存储（单条消息含多个截止日，如工作提醒）
        result = ClassifyResult(
            msg_index=0, category="活动通知", end="2026-07-31",
            extra_times=[
                {"type": "end", "time": "2026-08-15", "label": "部门宣传视频"},
                {"type": "end", "time": "2026-08-20", "label": "部门文字宣传稿"},
            ],
        )
        item = build_item_input(self._msg(), result, "标题")
        import json as _json
        assert _json.loads(item["extra_times"]) == [
            {"type": "end", "time": "2026-08-15", "label": "部门宣传视频"},
            {"type": "end", "time": "2026-08-20", "label": "部门文字宣传稿"},
        ]
        # 无多时间点时存空串
        item2 = build_item_input(self._msg(), ClassifyResult(msg_index=0, category="学术"), "t")
        assert item2["extra_times"] == ""

    def test_subject_normalized_at_write(self):
        # subject 写时归一化（NFKC+小写+空白折叠），展示与时间线匹配共用
        result = ClassifyResult(msg_index=0, category="学术", subject="ＡＣＭ社 ")
        item = build_item_input(self._msg(), result, "标题")
        assert item["subject"] == "acm社"

    def test_subject_none_stays_none(self):
        result = ClassifyResult(msg_index=0, category="学术", subject="")
        item = build_item_input(self._msg(), result, "标题")
        assert item["subject"] is None

    def test_source_quote_uses_full_content_not_ai_quote(self):
        # 原文引用展示完整原文（含 [OCR] 前缀的识别文本），而非 AI 摘要式 quote
        result = ClassifyResult(msg_index=0, category="学术", quote="截断的摘要")
        item = build_item_input(self._msg(), result, "标题")
        assert item["source_quote"] == "原始内容"


class TestSplitBatches(unittest.TestCase):
    def test_empty(self):
        assert _split_batches([], 2) == []

    def test_exact(self):
        msgs = [_pipeline_msg(f"m{i}", session_id="s1") for i in range(4)]
        assert [len(b) for b in _split_batches(msgs, 2)] == [2, 2]

    def test_remainder(self):
        msgs = [_pipeline_msg(f"m{i}", session_id="s1") for i in range(3)]
        assert [len(b) for b in _split_batches(msgs, 2)] == [2, 1]

    def test_respects_source_and_session_boundaries(self):
        """多会话交叉输入按 (source, session_id) 分组保序切批，每批仅含单会话。"""
        m1 = _pipeline_msg("m1", session_id="s1")
        m2 = _pipeline_msg("m2", session_id="s2")
        m3 = _pipeline_msg("m3", session_id="s1")
        m4 = _pipeline_msg("m4", session_id="s1")
        m5 = _pipeline_msg("m5", session_id="s2")
        m6 = _pipeline_msg("m6", session_id="s1")
        m6.source = "qqflow"
        batches = _split_batches([m1, m2, m3, m4, m5, m6], 2)
        assert [[m.msg_id for m in b] for b in batches] == [
            ["m1", "m3"],
            ["m4"],
            ["m2", "m5"],
            ["m6"],
        ]


class TestOcrEnrich:
    """OCR 阶段（OcrPlugin.run）的异常隔离：单条 OCR 失败不拖垮整批。"""

    def _msg(self, msg_id="m1"):
        return InternalMessage(
            msg_id=msg_id,
            content="原文内容",
            sender_name="Alice",
            sender_id="uid1",
            session_id="s1",
            group_name="group",
            timestamp=123456,
            source="weflow-legacy",
            image_urls=["a.jpg"],
        )

    def _client(self, media: bytes = b"img"):
        client = Mock()
        client.download_media = AsyncMock(return_value=media)
        return client

    async def _run(self, msg, client, ocr_mock):
        plugin = OcrPlugin()
        plugin._ocr_image_bytes = ocr_mock
        bctx = BatchContext(messages=[msg], client=client)
        ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
        )
        await plugin.run(bctx, ctx)

    async def test_ocr_failure_keeps_original_content(self):
        # OCR 引擎异常只跳过该条，不抛出、不改变原文
        msg = self._msg()
        await self._run(
            msg,
            self._client(),
            AsyncMock(side_effect=RuntimeError("engine broken")),
        )
        assert msg.content == "原文内容"

    async def test_media_error_keeps_original_content(self):
        # 图片下载失败（MediaError）同样只跳过 OCR
        msg = self._msg()
        client = Mock()
        client.download_media = AsyncMock(side_effect=MediaError("404"))
        await self._run(msg, client, AsyncMock(return_value="识别文字"))
        assert msg.content == "原文内容"

    async def test_ocr_mixed_message_appends_ocr_section(self):
        # 图+文混合消息：人工原文保留（信息密度更高），OCR 文本
        # 作为附加段追加——此前整段替换会丢掉原文，分类/去重也失去该上下文
        msg = self._msg()
        await self._run(msg, self._client(), AsyncMock(return_value="识别文字"))
        assert msg.content == "原文内容\n[OCR]\n识别文字"

    async def test_ocr_placeholder_content_replaced(self):
        # 纯占位符消息（content 为附件占位符）：维持整段替换语义
        msg = self._msg()
        msg.content = "[图片]"
        await self._run(msg, self._client(), AsyncMock(return_value="识别文字"))
        assert msg.content == "[OCR]\n识别文字"

    async def test_no_images_skips_download(self):
        msg = self._msg()
        msg.image_urls = []
        client = self._client()
        await self._run(msg, client, AsyncMock(return_value="识别文字"))
        client.download_media.assert_not_called()


@contextlib.contextmanager
def _pipeline_patches(
    *,
    dedup_mark=None,
    bulk_mark=None,
    insert_item=None,
    merge_candidates=None,
    enabled_sessions=None,
    enabled_categories=None,
    processed=None,
    raw_insert=None,
    publish=None,
):
    """process_all_batches 全链路打桩的 9 个 patch 目标集中一处。

    原三处测试各自内联同一组 patch；断言需要观测的替身由调用方构造后
    经关键字参数传入（dedup_mark/bulk_mark/raw_insert/probe 等），其余
    用标准缺省替身。patch 顺序与原内联版本保持一致。
    """
    with patch(
        "briefdesk.plugins.dedup.plugin.mark_message_processed",
        new=dedup_mark if dedup_mark is not None else AsyncMock(),
    ), patch(
        "briefdesk.pipeline.mark_messages_processed",
        new=bulk_mark if bulk_mark is not None else AsyncMock(),
    ), patch(
        "briefdesk.plugins.dedup.plugin.insert_item_with_marker",
        new=insert_item if insert_item is not None else AsyncMock(return_value="new-id"),
    ), patch(
        "briefdesk.plugins.merge.plugin.get_merge_candidates",
        new=merge_candidates if merge_candidates is not None else AsyncMock(return_value=[]),
    ), patch(
        "briefdesk.pipeline.get_enabled_sessions",
        new=enabled_sessions if enabled_sessions is not None else AsyncMock(return_value=[{"session_id": "s"}]),
    ), patch(
        "briefdesk.pipeline.get_enabled_categories",
        new=enabled_categories if enabled_categories is not None else AsyncMock(return_value=[{"name": "x"}]),
    ), patch(
        "briefdesk.pipeline.are_messages_processed",
        new=processed if processed is not None else AsyncMock(return_value=set()),
    ), patch(
        "briefdesk.pipeline.bulk_insert_raw_messages",
        new=raw_insert if raw_insert is not None else AsyncMock(),
    ), patch(
        "briefdesk.pipeline.publish_items_updated",
        new=publish if publish is not None else AsyncMock(),
    ):
        yield


class TestDedupMarking(_StageTestBase):
    @pytest.mark.parametrize("cancelled", [False, True], ids=["archive-error", "cancelled"])
    async def test_new_card_archive_failure_rolls_back_and_retries(self, memory_db, cancelled):
        import asyncio

        failure = asyncio.CancelledError if cancelled else RuntimeError
        message = _pipeline_msg("atomic-new", content="虚构富化通知")
        batch = BatchContext(messages=[message], client=_pipeline_client())
        batch.outcomes = ClassifyOutcome(
            results=[ClassifyResult(msg_index=0, category="x", summary="通知标题")], failed=[]
        )
        engine = _dedup_engine_mock()
        plugin = DedupPlugin()
        plugin._engine = engine
        await plugin.before_run(batch, self.ctx)
        execute = memory_db.execute

        async def reject_archive(sql, params=()):
            if "INSERT OR IGNORE INTO enriched_messages" in sql:
                raise failure("虚构档案失败")
            return await execute(sql, params)

        with patch("briefdesk.db.get_db", new=AsyncMock(return_value=memory_db)):
            with (
                patch.object(memory_db, "execute", new=reject_archive),
                pytest.raises(failure, match="虚构档案失败"),
            ):
                await plugin.run(batch, self.ctx)
            assert not memory_db.in_transaction
            for table in ("items", "processed_messages", "enriched_messages"):
                async with memory_db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                    assert (await cursor.fetchone())[0] == 0
            engine.add_to_cache.assert_not_called()
            assert batch.inserted == []
            await plugin.run(batch, self.ctx)
        assert len(batch.inserted) == 1
        engine.add_to_cache.assert_called_once()
        for table in ("items", "processed_messages", "enriched_messages"):
            async with memory_db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                assert (await cursor.fetchone())[0] == 1

    @pytest.mark.parametrize("is_duplicate", [True, False], ids=["duplicate", "inserted"])
    async def test_dedup_marking_archives_enriched_content(self, is_duplicate):
        message = _pipeline_msg("enriched", content="[图片]")
        message.content = "[OCR]\n虚构活动通知的富化正文"
        batch = BatchContext(messages=[message], client=_pipeline_client())
        batch.outcomes = ClassifyOutcome(
            results=[ClassifyResult(msg_index=0, category="x", summary="通知标题")], failed=[]
        )
        engine = _dedup_engine_mock()
        engine.check_dedup.return_value = DedupResult(is_duplicate=is_duplicate)
        plugin = DedupPlugin()
        plugin._engine = engine
        await plugin.before_run(batch, self.ctx)
        with patch(
            "briefdesk.plugins.dedup.plugin.mark_message_processed", new=AsyncMock()
        ) as mark, patch(
            "briefdesk.plugins.dedup.plugin.insert_item_with_marker", new=AsyncMock(return_value="new-id")
        ) as insert:
            await plugin.run(batch, self.ctx)
        if is_duplicate:
            mark.assert_awaited_once_with(message.source, message.msg_id, message.content)
            insert.assert_not_awaited()
            assert batch.dupes == 1
            assert batch.inserted == []
        else:
            mark.assert_not_awaited()
            insert.assert_awaited_once_with(
                build_item_input(message, batch.outcomes.results[0], "通知标题"),
                message.source, message.msg_id, message.content,
            )
            assert batch.dupes == 0
            assert [row.item_id for row in batch.inserted] == ["new-id"]


class TestStoreBatchFailed(_StageTestBase):
    """骨架 + dedup 阶段：failed index 的消息不标记 processed（本轮抛弃、下轮回填）。"""

    async def _store(self, results, failed):
        batch = [
            _pipeline_msg("m0", sender_id="u0", sender_name="甲"),
            _pipeline_msg("m1", sender_id="u1", sender_name="乙"),
            _pipeline_msg("m2", sender_id="u2", sender_name="丙"),
        ]
        processed: list[str] = []

        async def fake_mark(source, msg_id, content):
            processed.append(msg_id)

        async def fake_bulk(rows):
            processed.extend(msg_id for _source, msg_id, _content in rows)

        async def fake_insert(item, source, msg_id, content):
            await fake_mark(source, msg_id, content)
            return "new-id"

        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(_classify_stage(_outcome_fn(results, failed)))

        # 骨架 _mark_skipped 走批量标记
        with _pipeline_patches(
            dedup_mark=AsyncMock(side_effect=fake_mark),
            bulk_mark=AsyncMock(side_effect=fake_bulk),
            insert_item=AsyncMock(side_effect=fake_insert),
        ):
            await process_all_batches(
                batch, _pipeline_client(), batch_size=10, origin="test"
            )
        return processed

    async def test_failed_not_marked_with_partial_results(self):
        r = ClassifyResult(msg_index=0, category="活动通知", summary="s", quote="q")
        processed = await self._store([r], [1])
        assert processed == ["m0", "m2"]  # m1 未标记 processed

    async def test_failed_not_marked_when_results_empty(self):
        processed = await self._store([], [1])
        assert processed == ["m0", "m2"]


class TestRawInsertHoldsStorageLock(_StageTestBase):
    """raw 落库必须持有 storage_lock，锁外 commit 会击穿
    「单连接 + 隐式事务 + 存储锁」不变量（把锁内多步写提前提交）。"""

    async def test_bulk_insert_raw_messages_called_under_lock(self):
        from briefdesk.pipeline import _storage_lock

        batch = [_pipeline_msg("m0")]
        held: list[bool] = []

        async def fake_bulk(rows):
            held.append(_storage_lock.locked())

        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(_classify_stage(
            _outcome_fn([ClassifyResult(msg_index=0, category="活动通知", summary="s", quote="q")], [])
        ))

        with _pipeline_patches(raw_insert=AsyncMock(side_effect=fake_bulk)):
            await process_all_batches(
                batch, _pipeline_client(), batch_size=10, origin="test"
            )

        assert held == [True], "raw 落库必须在 storage_lock 内执行"


class TestActiveBatchTracking(_StageTestBase):
    """process_all_batches 执行期间 active_batches 计数为 1，
    退出后归 0（benchmark 排空门闸据此捕捉「已过暂停检查、尚未计数」的批次）。"""

    async def test_active_batches_tracks_process_lifetime(self):
        batch = [_pipeline_msg("m0")]
        seen_during: list[int] = []

        async def probe(rows):
            seen_during.append(get_active_batches())

        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(_classify_stage(
            _outcome_fn([ClassifyResult(msg_index=0, category="活动通知", summary="s", quote="q")], [])
        ))

        with _pipeline_patches(raw_insert=AsyncMock(side_effect=probe)):
            await process_all_batches(
                batch, _pipeline_client(), batch_size=10, origin="test"
            )

        assert get_active_batches() == 0, "执行结束后计数必须归 0"
        assert all(v == 1 for v in seen_during), "执行期间计数必须为 1"
        assert seen_during, "应至少探测到一次执行期间的状态"


class TestMissingStageGuard(_StageTestBase):
    """分类/去重阶段缺失（插件被禁用）时整批保留：不标记 processed（防永久丢失）。"""

    async def _run(self, install_stages):
        processed: list[str] = []

        install_stages()
        with patch(
            "briefdesk.pipeline.get_enabled_sessions",
            new=AsyncMock(return_value=[{"session_id": "s"}]),
        ), patch(
            "briefdesk.pipeline.get_enabled_categories",
            new=AsyncMock(return_value=[{"name": "x"}]),
        ), patch(
            "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
        ), patch(
            "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
        ), patch(
            "briefdesk.pipeline.mark_messages_processed",
            new=AsyncMock(),
        ), patch("briefdesk.pipeline.publish_items_updated", new=AsyncMock()):
            await process_all_batches(
                [_pipeline_msg("m1")], _pipeline_client(), batch_size=10, origin="test"
            )
        return processed

    async def test_no_classify_stage_keeps_batch(self):
        def install():
            _install_dedup_stage(_dedup_engine_mock())
            _install_merge_stage()

        processed = await self._run(install)
        assert processed == []  # 未标记：回填窗口内自动重试

    async def test_no_dedup_stage_keeps_batch(self):
        def install():
            stages.register_stage(
                _classify_stage(
                    _outcome_fn(
                        [ClassifyResult(msg_index=0, category="x", summary="t")], []
                    )
                )
            )

        processed = await self._run(install)
        assert processed == []


class TestProcessAllBatchesReturn(_StageTestBase):
    """process_all_batches 返回标志——早退（未落 raw）返回 False，
    调用方（poll_cycle）据此跳过水位推进，防消息永久丢失。"""

    async def _run(self, categories, install_stages=None):
        install_stages = install_stages or (lambda: None)
        install_stages()
        # 正常路径 merge 阶段会查询 items（get_merge_candidates）：注入可用内存库，
        # 避免触碰应用库/被前序测试关闭的 get_db 单例
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=categories),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.plugins.dedup.plugin.insert_item_with_marker",
                new=AsyncMock(return_value="fake-id"),
            ), patch(
                "briefdesk.plugins.dedup.plugin.mark_message_processed", new=AsyncMock()
            ), patch(
                "briefdesk.db.get_db", new=AsyncMock(return_value=db)
            ):
                return await process_all_batches(
                    [_pipeline_msg("m1")],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
        finally:
            await db.close()

    async def test_no_categories_returns_false(self):
        # 无启用类别 → 早退（不落 raw、不标 processed）→ 返回 False
        ok = await self._run(categories=[])
        assert not ok

    async def test_missing_stages_returns_false(self):
        # 阶段插件缺失 → 早退 → 返回 False
        ok = await self._run(categories=[{"name": "x"}])
        assert not ok

    async def test_normal_path_returns_true(self):
        # 正常处理（dedup 判非重复入库）→ 返回 True（可推进水位）
        def install():
            _install_dedup_stage(_dedup_engine_mock())
            _install_merge_stage()
            stages.register_stage(
                _classify_stage(
                    _outcome_fn(
                        [ClassifyResult(msg_index=0, category="x", summary="t")], []
                    )
                )
            )

        ok = await self._run(categories=[{"name": "x"}], install_stages=install)
        assert ok


def _outcome_fn(results, failed):
    async def classify(messages):
        return ClassifyOutcome(list(results), list(failed))

    return classify


class TestZeroOutputStatus(_StageTestBase):
    """零产出（全部失败）不刷新 lastSync/lastError，避免前端误报同步成功。"""

    @pytest.fixture(autouse=True)
    async def _sub_setup(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await init_schema(self.db)
        yield
        await self.db.close()

    async def _run(self, classify):
        status_calls = []
        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(_classify_stage(classify))
        with patch("briefdesk.db.get_db", new=AsyncMock(side_effect=lambda: self.db)), patch(
            "briefdesk.pipeline.get_enabled_sessions",
            new=AsyncMock(return_value=[{"session_id": "s1"}]),
        ), patch(
            "briefdesk.pipeline.get_enabled_categories",
            new=AsyncMock(return_value=[{"name": "x"}]),
        ), patch(
            "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
        ), patch(
            "briefdesk.plugins.merge.plugin.get_merge_candidates",
            new=AsyncMock(return_value=[]),
        ), patch(
            "briefdesk.pipeline.set_status", side_effect=lambda d: status_calls.append(d)
        ), patch("briefdesk.pipeline.publish_items_updated", new=AsyncMock()):
            await process_all_batches(
                [
                    _pipeline_msg("m1", session_id="s1", ts=1),
                    _pipeline_msg("m2", session_id="s1", ts=2),
                ],
                _pipeline_client(),
                origin="test",
            )
        return status_calls

    async def test_zero_output_keeps_status(self):
        async def classify_all_failed(messages):
            return ClassifyOutcome([], list(range(len(messages))))

        status_calls = await self._run(classify_all_failed)
        assert status_calls == []  # 不刷新 lastSync、不清 lastError

    async def test_all_skipped_refreshes_status(self):
        # 全部识别为闲聊（results/failed 均空）属正常成功：应刷新 lastSync，
        # 不误报"零产出"
        async def classify_all_skipped(messages):
            return ClassifyOutcome([], [])

        status_calls = await self._run(classify_all_skipped)
        assert len(status_calls) == 1
        assert status_calls[0]["lastSync"]
        assert status_calls[0]["lastError"] == ""

    async def test_partial_output_refreshes_status(self):
        async def classify_one_ok(messages):
            return ClassifyOutcome(
                [ClassifyResult(msg_index=0, category="活动通知", summary="t", quote="q")],
                [1],
            )

        status_calls = await self._run(classify_one_ok)
        assert len(status_calls) == 1
        assert status_calls[0]["lastSync"]
        assert status_calls[0]["lastError"] == ""


class TestPostInsertHookProbe(_StageTestBase):
    """骨架对 post_insert 槽同样探测 before_run/after_run——rag 等后置
    阶段的锁外预嵌入/向量落库依赖此契约（回归：曾只遍历 dedup_stages）。"""

    async def test_post_insert_stage_hooks_invoked(self):
        calls: list[str] = []

        async def classify_all_skipped(messages):
            return ClassifyOutcome([], [])

        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(_classify_stage(classify_all_skipped))
        async def _rec_before(batch, ctx):
            calls.append("before")

        async def _rec_after(batch, ctx):
            calls.append("after")

        async def _noop_run(batch, ctx):
            return None

        stages.register_stage(
            _Stage(
                "post_insert",
                _noop_run,
                priority=10,
                before=_rec_before,
                after=_rec_after,
            )
        )
        db = await aiosqlite.connect(":memory:")
        try:
            db.row_factory = aiosqlite.Row
            await init_schema(db)
            with patch("briefdesk.db.get_db", new=AsyncMock(side_effect=lambda: db)), patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "x"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
            ), patch(
                "briefdesk.plugins.merge.plugin.get_merge_candidates",
                new=AsyncMock(return_value=[]),
            ), patch(
                "briefdesk.pipeline.set_status", side_effect=lambda d: None
            ), patch("briefdesk.pipeline.publish_items_updated", new=AsyncMock()):
                await process_all_batches(
                    [_pipeline_msg("m1", session_id="s1", ts=1)],
                    _pipeline_client(),
                    origin="test",
                )
        finally:
            await db.close()
        assert calls == ["before", "after"]


class TestIgnoreSelfFilter(_StageTestBase):
    """IGNORE_SELF 入口过滤：is_self 消息在管道入口被丢弃，不进分类也不落 raw。"""

    @pytest.fixture(autouse=True)
    async def _sub_setup(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await init_schema(self.db)
        yield
        await self.db.close()

    async def _run(self, messages, classify, raw_rows):
        _install_dedup_stage(None)  # 引擎未就绪路径：结果为空时全程无副作用
        stages.register_stage(_classify_stage(classify))
        with patch("briefdesk.db.get_db", new=AsyncMock(side_effect=lambda: self.db)), patch(
            "briefdesk.pipeline.get_enabled_sessions",
            new=AsyncMock(return_value=[{"session_id": "s1"}]),
        ), patch(
            "briefdesk.pipeline.get_enabled_categories",
            new=AsyncMock(return_value=[{"name": "x"}]),
        ), patch(
            "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
        ), patch(
            "briefdesk.pipeline.bulk_insert_raw_messages",
            new=AsyncMock(
                side_effect=lambda rows: raw_rows.extend(r["msg_id"] for r in rows)
            ),
        ), patch("briefdesk.pipeline.set_status"), patch(
            "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
        ):
            await process_all_batches(messages, _pipeline_client(), origin="test")

    async def test_ignore_self_on_drops_self_messages(self):
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        with patch.object(config, "ignore_self", True), patch.object(
            config, "realtime_batch_max_count", 10
        ):
            await self._run(
                [
                    _pipeline_msg("m1", session_id="s1", is_self=True),
                    _pipeline_msg("m2", session_id="s1"),
                ],
                classify,
                raw_rows,
            )
        assert seen == [["m2"]], "自消息不进分类"
        assert raw_rows == ["m2"], "自消息不落 raw"

    async def test_ignore_self_off_keeps_all(self):
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        with patch.object(config, "ignore_self", False), patch.object(
            config, "realtime_batch_max_count", 10
        ):
            await self._run(
                [
                    _pipeline_msg("m1", session_id="s1", is_self=True, sender_id="u_self", sender_name="己"),
                    _pipeline_msg("m2", session_id="s1", sender_id="u_other", sender_name="他"),
                ],
                classify,
                raw_rows,
            )
        assert seen == [["m1", "m2"]]
        assert raw_rows == ["m1", "m2"]

    async def test_all_self_short_circuits(self):
        classify = AsyncMock()
        raw_rows = []
        with patch.object(config, "ignore_self", True):
            await self._run(
                [_pipeline_msg("m1", session_id="s1", is_self=True)],
                classify,
                raw_rows,
            )
        classify.assert_not_called()
        assert raw_rows == []


class TestEmptyEnabledSessionsFilter(_StageTestBase):
    """空启用集 → 全滤（保持原监听器语义）：无任何启用会话时所有消息在
    入口被过滤——不落 raw、不进分类、不标 processed，水位照常推进
    （return True）。upsert_session 默认 enabled=0 写入，全新安装或用户
    停用全部会话时 get_enabled_sessions 返回空集是常态路径。"""

    @pytest.fixture(autouse=True)
    async def _sub_setup(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await init_schema(self.db)
        yield
        await self.db.close()

    async def _run(self, messages, classify, raw_rows):
        _install_dedup_stage(None)  # 引擎未就绪路径：结果为空时全程无副作用
        stages.register_stage(_classify_stage(classify))
        with patch("briefdesk.db.get_db", new=AsyncMock(side_effect=lambda: self.db)), patch(
            "briefdesk.pipeline.get_enabled_sessions",
            new=AsyncMock(return_value=[]),
        ), patch(
            "briefdesk.pipeline.get_enabled_categories",
            new=AsyncMock(return_value=[{"name": "x"}]),
        ), patch(
            "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
        ), patch(
            "briefdesk.pipeline.bulk_insert_raw_messages",
            new=AsyncMock(
                side_effect=lambda rows: raw_rows.extend(r["msg_id"] for r in rows)
            ),
        ), patch("briefdesk.pipeline.set_status"), patch(
            "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
        ):
            return await process_all_batches(messages, _pipeline_client(), origin="test")

    async def test_empty_enabled_sessions_filter_all(self):
        classify = AsyncMock(return_value=ClassifyOutcome([], []))
        raw_rows = []
        result = await self._run(
            [_pipeline_msg("m1", session_id="s9"), _pipeline_msg("m2", session_id="s9")],
            classify,
            raw_rows,
        )
        classify.assert_not_called()
        assert raw_rows == [], "空启用集下消息不落 raw"
        assert result, "空启用集全滤应走「过滤后无消息 return True」路径（水位照常推进）"


class TestImageFilterWhenNoEnrich(_StageTestBase):
    """OCR 未启用（enrich 槽位为空）时，纯占位符图片消息在入口被屏蔽：
    不落 raw、不进分类、不标记 processed；图片+文字混合消息（content 非
    占位符）与启用 OCR 时（enrich 非空）不受影响。"""

    @pytest.fixture(autouse=True)
    async def _sub_setup(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await init_schema(self.db)
        yield
        await self.db.close()

    async def _run(self, messages, classify, raw_rows, install_enrich=False):
        if install_enrich:
            async def _noop_stage_run(batch, ctx):
                return None

            stages.register_stage(_Stage("enrich", _noop_stage_run))
        _install_dedup_stage(None)  # 引擎未就绪路径：结果为空时全程无副作用
        stages.register_stage(_classify_stage(classify))
        with patch("briefdesk.db.get_db", new=AsyncMock(side_effect=lambda: self.db)), patch(
            "briefdesk.pipeline.get_enabled_sessions",
            new=AsyncMock(return_value=[{"session_id": "s1"}]),
        ), patch(
            "briefdesk.pipeline.get_enabled_categories",
            new=AsyncMock(return_value=[{"name": "x"}]),
        ), patch(
            "briefdesk.pipeline.are_messages_processed", new=AsyncMock(return_value=set())
        ), patch(
            "briefdesk.pipeline.bulk_insert_raw_messages",
            new=AsyncMock(
                side_effect=lambda rows: raw_rows.extend(r["msg_id"] for r in rows)
            ),
        ), patch("briefdesk.pipeline.set_status"), patch(
            "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
        ):
            return await process_all_batches(
                messages, _pipeline_client(), origin="test"
            )

    @staticmethod
    def _img_msg(mid, content="[图片]", **kw):
        m = _pipeline_msg(mid, content=content, session_id="s1", **kw)
        m.image_urls = ["a.jpg"]
        return m

    async def test_placeholder_image_filtered_without_enrich(self):
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        await self._run(
            [self._img_msg("m1"), _pipeline_msg("m2", session_id="s1")],
            classify,
            raw_rows,
        )
        assert seen == [["m2"]], "纯占位符图片消息不进分类"
        assert raw_rows == ["m2"], "纯占位符图片消息不落 raw"

    async def test_mixed_image_text_kept_without_enrich(self):
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        with patch.object(config, "realtime_batch_max_count", 10):
            await self._run(
                [
                    self._img_msg("m1", content="123"),
                    _pipeline_msg("m2", session_id="s1", sender_id="u2", sender_name="乙"),
                ],
                classify,
                raw_rows,
            )
        assert seen == [["m1", "m2"]], "图片+文字混合消息照常处理"
        assert raw_rows == ["m1", "m2"]

    async def test_multi_placeholder_image_filtered_without_enrich(self):
        # "[图片][图片]" 多片段占位拼接同样视为纯占位符图片消息（正则重复形）
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        await self._run(
            [
                self._img_msg("m1", content="[图片][图片]"),
                _pipeline_msg("m2", session_id="s1"),
            ],
            classify,
            raw_rows,
        )
        assert seen == [["m2"]], "多片段占位图片消息不进分类"
        assert raw_rows == ["m2"], "多片段占位图片消息不落 raw"

    async def test_mixed_placeholder_text_kept_without_enrich(self):
        # "[图片] 说明文字" 混合消息不受屏蔽（文字仍有信息价值）
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        with patch.object(config, "realtime_batch_max_count", 10):
            await self._run(
                [
                    self._img_msg("m1", content="[图片] 这是说明"),
                    _pipeline_msg("m2", session_id="s1", sender_id="u2", sender_name="乙"),
                ],
                classify,
                raw_rows,
            )
        assert seen == [["m1", "m2"]], "占位符+文字混合消息照常处理"
        assert raw_rows == ["m1", "m2"]

    async def test_placeholder_image_kept_with_enrich(self):
        # OCR 启用（enrich 槽位非空）时纯占位符图片消息不屏蔽：交由 OCR 阶段识别
        seen = []

        async def classify(messages):
            seen.append([m.msg_id for m in messages])
            return ClassifyOutcome([], [])

        raw_rows = []
        await self._run(
            [self._img_msg("m1")], classify, raw_rows, install_enrich=True
        )
        assert seen == [["m1"]]
        assert raw_rows == ["m1"]

    async def test_all_images_filtered_short_circuits(self):
        classify = AsyncMock()
        raw_rows = []
        await self._run([self._img_msg("m1")], classify, raw_rows)
        classify.assert_not_called()
        assert raw_rows == []

    async def test_all_images_filtered_returns_true(self):
        """【核验 C1】全滤（纯占位符图片、OCR 未启用）时返回 True——**有意**
        语义：被滤消息不落 raw、钉窗不可见，推进水位即「终态过滤」（重新启用
        OCR 不会自动重拉）；与「零产出 return False 保留待回填」语义相反。
        钉住该契约，防后续重构误改为 False 令水位永不前进。"""
        classify = AsyncMock()
        raw_rows = []
        ok = await self._run([self._img_msg("m1")], classify, raw_rows)
        assert ok
        classify.assert_not_called()
        assert raw_rows == []


class TestMergeFieldHelpers(unittest.TestCase):
    """合并字段拼接纯函数：quote 按行去重、key 去重、图片并集。"""

    def test_merge_quote_dedupes_lines(self):
        q = _merge_quote(["塔卡沙团购", "45元\n塔卡沙团购", "", "面交"])
        assert q == "塔卡沙团购\n45元\n面交"

    def test_merge_key_info_case_insensitive_dedupe(self):
        k = _merge_key_info(["45, 运费AA", "运费aa, 面交"])
        assert k == "45, 运费AA, 面交"

    def test_merge_image_urls_union(self):
        u = _merge_image_urls(['["a.jpg", "b.jpg"]', '["b.jpg", "c.jpg"]', ""])
        assert u == '["a.jpg", "b.jpg", "c.jpg"]'
        assert _merge_image_urls(["", ""]) == ""

    def test_merge_time_points_earliest_primary_others_structured(self):
        # 两个截止日：主值取最早，第二个以结构化条目进 extra_times（防丢失）
        start, end, rest = _merge_time_points(
            [("end", "2026-08-25"), ("end", "2026-08-24")], []
        )
        assert (start, end) == ("", "2026-08-24")
        assert rest == [{"type": "end", "time": "2026-08-25", "label": ""}]
        # 两个开始时间同理
        start, end, rest = _merge_time_points(
            [("start", "2026-08-26 19:00"), ("start", "2026-08-25 14:00")], []
        )
        assert (start, end) == ("2026-08-25 14:00", "")
        assert rest == [{"type": "start", "time": "2026-08-26 19:00", "label": ""}]

    def test_merge_time_points_dedupe_and_mixed_format_order(self):
        # date-only 视为当日 00:00：字典序即时间序；重复 (type,time) 去重
        start, end, rest = _merge_time_points(
            [("end", "2026-08-25"), ("end", "2026-08-24 23:00")],
            [{"type": "end", "time": "2026-08-25", "label": "部门宣传视频"}],
        )
        assert end == "2026-08-24 23:00"
        assert rest == [{"type": "end", "time": "2026-08-25", "label": "部门宣传视频"}]
        # 全空
        start, end, rest = _merge_time_points([("start", ""), ("end", "")], [])
        assert (start, end, rest) == ("", "", [])

    def test_merge_time_points_combines_extras_from_both_cards(self):
        # 两卡各自带 extra_times：合并后全部保留（跨卡去重，label 保留首现）
        start, end, rest = _merge_time_points(
            [("end", "2026-07-31")],
            [
                {"type": "end", "time": "2026-08-15", "label": "部门宣传视频"},
                {"type": "end", "time": "2026-08-17", "label": "部门宣传海报"},
            ],
        )
        assert (start, end) == ("", "2026-07-31")
        assert rest == [
            {"type": "end", "time": "2026-08-15", "label": "部门宣传视频"},
            {"type": "end", "time": "2026-08-17", "label": "部门宣传海报"},
        ]

    def test_parse_extra_json_tolerates_raw_and_dirty(self):
        raw = '[{"type":"end","time":"2026-08-15","label":"视频"}]'
        assert _parse_extra_json(raw) == [
            {"type": "end", "time": "2026-08-15", "label": "视频"},
        ]
        assert _parse_extra_json([{"type": "start", "time": "2026-08-01", "label": None}]) == [
            {"type": "start", "time": "2026-08-01", "label": ""},
        ]
        assert _parse_extra_json("not json") == []
        assert _parse_extra_json(None) == []
        assert _parse_extra_json([{"type": "bad", "time": "x"}]) == []


class TestConversationMergeStage:
    """merge 阶段插件（内存 DB + mock 判官）：
    片段折入最早头卡、无关话题保留、提醒卡不参与、窗口/开关语义、缓存同步。
    """

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        # 生成通道的本地 .env 不是测试输入：把 ai_gen_* 压回未配置态，连同
        # 显式来源集合一起还原（pydantic setattr 会把字段记进 model_fields_set）。
        gen_fields = (
            "ai_gen_model",
            "ai_gen_api_base",
            "ai_gen_api_key",
            "ai_gen_json_mode",
            "ai_gen_reasoning_effort",
            "ai_gen_max_concurrency",
        )
        self._saved_gen_values = {name: getattr(config, name) for name in gen_fields}
        self._saved_fields_set = set(config.model_fields_set)
        for name in gen_fields:
            setattr(config, name, Settings.model_fields[name].default)
        config.__pydantic_fields_set__ = self._saved_fields_set - set(gen_fields)

        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        await self.db.execute("PRAGMA foreign_keys = ON")
        await init_schema(self.db)
        self._db_patch = patch("briefdesk.db.get_db", new=AsyncMock(return_value=self.db))
        self._db_patch.start()
        self.dedup_calls: list = []
        self.dedup = Mock()
        self.dedup.remove_items.side_effect = lambda ids: self.dedup_calls.append(
            ("remove", list(ids))
        )
        self.dedup.add_to_cache.side_effect = lambda *a, **k: self.dedup_calls.append(
            ("add", a[0])
        )
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
            dedup=self.dedup,
        )
        yield
        for name, value in self._saved_gen_values.items():
            setattr(config, name, value)
        config.__pydantic_fields_set__ = self._saved_fields_set
        self._db_patch.stop()
        await self.db.close()

    @contextlib.contextmanager
    def _gen_channel_active(self):
        """临时激活生成通道；退出时连 model_fields_set 来源标记一并还原。"""
        before = set(config.model_fields_set)
        try:
            with patch.object(config, "ai_gen_model", "qwen3.5-4b"):
                yield
        finally:
            config.__pydantic_fields_set__ = before
    @staticmethod
    def _msg(mid, ts, content):
        return InternalMessage(
            msg_id=mid,
            content=content,
            sender_name="A",
            sender_id="u",
            session_id="s1",
            group_name="g",
            timestamp=ts,
            source="weflow-legacy",
        )

    async def _seed_cand(
        self,
        id,
        ts,
        *,
        title,
        key_info=None,
        quote=None,
        remind_at=None,
        end=None,
        start=None,
        extra_times=None,
        category="交易",
    ):
        await self.db.execute(
            "INSERT INTO items (id, category, title, key_info, source_quote, "
            "source_group, subject, source, source_msg_id, session_id, msg_time, "
            "is_verified, remind_at, end, start, extra_times, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'g', NULL, 'weflow-legacy', ?, 's1', ?, 0, ?, ?, ?, ?, '2026-08-01')",
            (id, category, title, key_info, quote or "", id, ts, remind_at, end, start, extra_times or ""),
        )
        # 候选卡的原文行（验证合并删除时保留：片段仍属对话上下文）
        await self.db.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, "
            "sender_id, sender_name, content, timestamp) "
            "VALUES ('weflow-legacy', ?, 's1', 'g', 'u', 'A', ?, ?)",
            (id, quote or "", ts),
        )
        await self.db.commit()

    async def _insert_new(self, msg, result, title):
        """真实插入新卡（与旧流程 insert_item 一致），返回 item_id。"""
        item_id = f"new-{msg.msg_id}"
        await self.db.execute(
            "INSERT INTO items (id, category, title, key_info, "
            "source_quote, source_group, subject, source, source_msg_id, session_id, "
            "msg_time, is_verified, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'g', NULL, 'weflow-legacy', ?, 's1', ?, 0, '2026-08-01')",
            (
                item_id,
                result.category,
                title,
                result.key_info or "",
                result.quote or msg.content,
                msg.msg_id,
                msg.timestamp,
            ),
        )
        await self.db.commit()
        return item_id

    async def _store(self, msg, result, judge_result, patch_judge=None, new_title=None):
        judge_mock = patch_judge or AsyncMock(return_value=judge_result)
        plugin = MergePlugin()
        title = result.summary or msg.content[:50]
        item_id = await self._insert_new(msg, result, title)
        bctx = BatchContext(
            messages=[msg],
            client=Mock(),
            inserted=[
                InsertedRow(
                    item_id=item_id,
                    msg=msg,
                    result=result,
                    title=title,
                )
            ],
        )
        with patch("briefdesk.plugins.merge.plugin.judge_merge", new=judge_mock), patch(
            "briefdesk.plugins.merge.plugin.summarize_title",
            new=AsyncMock(return_value=new_title),
        ):
            await plugin.run(bctx, self.ctx)
        return bctx.merged, judge_mock

    async def _make_merge_batch(self, msg, result, title):
        """建一张新卡并返回待跑的 BatchContext（不触发 judge/title）。"""
        item_id = await self._insert_new(msg, result, title)
        return BatchContext(
            messages=[msg],
            client=Mock(),
            inserted=[
                InsertedRow(
                    item_id=item_id, msg=msg, result=result, title=title
                )
            ],
        )

    def _assert_survivor_writes(self, expected_titles):
        # 每次回写都核对，避免最终补嵌修正了标题回写期间短暂丢失的证据。
        writes = self.dedup.add_to_cache.call_args_list
        assert [c.args for c in writes] == [("c1", title) for title in expected_titles]
        for write in writes:
            assert write.kwargs["source_msg_id"] == "c1"
            assert write.kwargs["member_msg_ids"] == ("c1", "m2")
            assert write.kwargs["session_id"] == "s1"
            assert write.kwargs["msg_time"] == 100

    async def test_gen_channel_active_defers_title_to_after_run(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        summarize = AsyncMock(return_value="合并后标题")
        plugin = MergePlugin()
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch("briefdesk.plugins.merge.plugin.summarize_title", new=summarize), patch(
            "briefdesk.ai_ports.is_embedding_enabled", return_value=False
        ):
            await plugin.run(bctx, self.ctx)
            summarize.assert_not_awaited()
            assert bctx.merged == 1
            assert len(bctx.title_rewrite_queue) == 1
            cursor = await self.db.execute("SELECT title FROM items WHERE id = 'c1'")
            assert (await cursor.fetchone())["title"] == "旧标题"
            await plugin.after_run(bctx, self.ctx)
        assert summarize.await_count == 1
        cursor = await self.db.execute(
            "SELECT title, source_quote FROM items WHERE id = 'c1'"
        )
        row = await cursor.fetchone()
        assert row["title"] == "合并后标题"
        # 嵌入禁用时，标题更新也要把最终标题与完整字段写回缓存（无 vector）。
        self._assert_survivor_writes(["旧标题", "合并后标题"])
        add_call = self.dedup.add_to_cache.call_args_list[-1]
        assert add_call.args[1] == "合并后标题"
        assert add_call.kwargs["source_quote"] == row["source_quote"]
        assert add_call.kwargs["image_urls"] is None
        assert "embedding" not in add_call.kwargs

    async def test_gen_channel_inactive_rewrites_title_in_run(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        summarize = AsyncMock(return_value="锁内新标题")
        with patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch("briefdesk.plugins.merge.plugin.summarize_title", new=summarize):
            await MergePlugin().run(bctx, self.ctx)
        assert summarize.await_count == 1
        assert bctx.title_rewrite_queue == []
        cursor = await self.db.execute("SELECT title FROM items WHERE id = 'c1'")
        assert (await cursor.fetchone())["title"] == "锁内新标题"

    async def test_after_run_title_rewrite_is_under_lock_and_feeds_final_title_to_embedding(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        plugin = MergePlugin()
        state = {"locked": False}
        events: list[str] = []

        class _TrackingLock:
            async def __aenter__(self):
                state["locked"] = True
                return self

            async def __aexit__(self, *exc):
                state["locked"] = False
                return False

        async def _summary(*args, **kwargs):
            assert state["locked"] is False, "summarize_title 必须在存储锁外调用"
            events.append("summary")
            return "最终标题"

        from briefdesk.plugins.merge.plugin import update_item_title as real_update

        seen_update_locked: list[bool] = []

        async def _checked_update(*args, **kwargs):
            events.append("update")
            seen_update_locked.append(state["locked"])
            return await real_update(*args, **kwargs)

        vec = [0.2, 0.3]

        async def _embed(texts):
            assert state["locked"] is False, "embed_texts 必须在存储锁外调用"
            events.append("embed")
            return [vec]

        neg_states: list[bool] = []
        self.dedup.invalidate_negcache.side_effect = lambda ids: neg_states.append(
            state["locked"]
        )
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch("briefdesk.plugins.merge.plugin.summarize_title", new=_summary), patch(
            "briefdesk.plugins.merge.plugin.update_item_title", new=_checked_update
        ), patch("briefdesk.db.storage_lock", new=_TrackingLock()), patch(
            "briefdesk.ai_ports.is_embedding_enabled", return_value=True
        ), patch(
            "briefdesk.ai_ports.embed_texts", new=AsyncMock(side_effect=_embed)
        ) as embed:
            await plugin.run(bctx, self.ctx)
            await plugin.after_run(bctx, self.ctx)
        assert events == ["summary", "update", "embed"]
        assert neg_states == [True]
        assert seen_update_locked == [True]
        assert embed.await_count == 1
        from briefdesk.plugins.dedup.engine import _embedding_text
        cursor = await self.db.execute(
            "SELECT source_quote FROM items WHERE id = 'c1'"
        )
        merged_quote = (await cursor.fetchone())["source_quote"]
        assert embed.await_args.args[0] == [_embedding_text("最终标题", merged_quote)]
        self._assert_survivor_writes(["旧标题", "最终标题", "最终标题"])
        add_call = self.dedup.add_to_cache.call_args_list[-1]
        assert add_call.args[0] == "c1"
        assert add_call.args[1] == "最终标题"
        assert add_call.kwargs["embedding"] == vec
        assert add_call.kwargs["source_quote"] == merged_quote
        assert add_call.kwargs["source"] == "weflow-legacy"

    async def test_after_run_title_none_keeps_old_title(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        plugin = MergePlugin()
        vec = [0.1, 0.2]
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.plugins.merge.plugin.summarize_title",
            new=AsyncMock(return_value=None),
        ), patch("briefdesk.ai_ports.is_embedding_enabled", return_value=True), patch(
            "briefdesk.ai_ports.embed_texts", new=AsyncMock(return_value=[vec])
        ) as embed:
            await plugin.run(bctx, self.ctx)
            await plugin.after_run(bctx, self.ctx)
        cursor = await self.db.execute(
            "SELECT title, source_quote FROM items WHERE id = 'c1'"
        )
        row = await cursor.fetchone()
        assert row["title"] == "旧标题"
        from briefdesk.plugins.dedup.engine import _embedding_text
        assert embed.await_args.args[0] == [_embedding_text("旧标题", row["source_quote"])]
        self._assert_survivor_writes(["旧标题", "旧标题"])
        assert self.dedup.add_to_cache.call_args_list[-1].args[1] == "旧标题"

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("source_quote", "并发改写后的原文"),
            ("key_info", "并发改写"),
            ("is_verified", -1),
        ],
    )
    async def test_after_run_title_stale_snapshot_does_not_override(self, column, value):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        plugin = MergePlugin()
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.plugins.merge.plugin.summarize_title",
            new=AsyncMock(return_value="过期标题"),
        ), patch("briefdesk.ai_ports.is_embedding_enabled", return_value=True), patch(
            "briefdesk.ai_ports.embed_texts", new=AsyncMock()
        ) as embed:
            await plugin.run(bctx, self.ctx)
            # 模拟等待标题期间并发合并/忽略改写了快照：旧快照不得覆盖
            await self.db.execute(
                f"UPDATE items SET {column} = ? WHERE id = 'c1'",
                (value,),
            )
            await self.db.commit()
            await plugin.after_run(bctx, self.ctx)
        cursor = await self.db.execute("SELECT title FROM items WHERE id = 'c1'")
        assert (await cursor.fetchone())["title"] == "旧标题"
        embed.assert_not_awaited()

    async def test_after_run_title_rewrite_skips_deleted_item(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        plugin = MergePlugin()
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.plugins.merge.plugin.summarize_title",
            new=AsyncMock(return_value="新标题"),
        ) as summarize, patch(
            "briefdesk.ai_ports.is_embedding_enabled", return_value=True
        ), patch("briefdesk.ai_ports.embed_texts", new=AsyncMock()) as embed:
            await plugin.run(bctx, self.ctx)
            await self.db.execute("DELETE FROM items WHERE id = 'c1'")
            await self.db.commit()
            self.dedup.add_to_cache.reset_mock()
            await plugin.after_run(bctx, self.ctx)
        summarize.assert_not_awaited()
        embed.assert_not_awaited()
        self.dedup.add_to_cache.assert_not_called()

    async def test_after_run_title_rewrite_deleted_during_summary_not_resurrected(self):
        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        plugin = MergePlugin()

        async def _summary(*args, **kwargs):
            await self.db.execute("DELETE FROM items WHERE id = 'c1'")
            await self.db.commit()
            return "新标题"

        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.plugins.merge.plugin.summarize_title", new=_summary
        ), patch("briefdesk.ai_ports.is_embedding_enabled", return_value=True), patch(
            "briefdesk.ai_ports.embed_texts", new=AsyncMock()
        ) as embed:
            await plugin.run(bctx, self.ctx)
            self.dedup.add_to_cache.reset_mock()
            await plugin.after_run(bctx, self.ctx)
        embed.assert_not_awaited()
        self.dedup.add_to_cache.assert_not_called()

    async def test_after_run_title_rewrite_without_dedup_service(self):
        from dataclasses import replace

        await self._seed_cand("c1", 100, title="旧标题", quote="旧标题")
        msg = self._msg("m2", 180, "新片段")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="新片段",
            key_info="45", quote="新片段",
        )
        bctx = await self._make_merge_batch(msg, result, "新片段")
        ctx = replace(self.ctx, dedup=None)
        plugin = MergePlugin()
        with self._gen_channel_active(), patch(
            "briefdesk.plugins.merge.plugin.judge_merge",
            new=AsyncMock(return_value=True),
        ), patch(
            "briefdesk.plugins.merge.plugin.summarize_title",
            new=AsyncMock(return_value="无缓存也更新"),
        ):
            await plugin.run(bctx, ctx)
            await plugin.after_run(bctx, ctx)
        cursor = await self.db.execute("SELECT title FROM items WHERE id = 'c1'")
        assert (await cursor.fetchone())["title"] == "无缓存也更新"

    async def test_folds_new_card_into_earlier_head(self):
        await self._seed_cand(
            "c1", 100, title="塔卡沙a6方格40页团购", quote="塔卡沙a6方格40页团购"
        )
        msg = self._msg("m2", 180, "5本小红书现拍，45，按照你买的数量算钱")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45, 按数量算钱", quote="5本小红书现拍，45，按照你买的数量算钱",
        )
        merged, _ = await self._store(
            msg, result, True, new_title="塔卡沙a6方格40页团购（5本45元）"
        )
        assert merged == 1
        cursor = await self.db.execute("SELECT * FROM items")
        rows = await cursor.fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] == "c1"  # 存活 = 最早头卡
        assert rows[0]["title"] == "塔卡沙a6方格40页团购（5本45元）"  # 重拟标题
        assert "45" in rows[0]["key_info"]
        assert "5本小红书现拍" in rows[0]["source_quote"]
        assert rows[0]["msg_time"] == 100
        cursor = await self.db.execute("SELECT COUNT(*) AS cnt FROM raw_messages")
        assert (await cursor.fetchone())["cnt"] == 1  # 片段 raw 行保留
        # 去重缓存经 ctx.dedup 同步：删两张、按合并文本重加存活卡
        assert ("remove", ["c1", "new-m2"]) in self.dedup_calls
        add_calls = [c for c in self.dedup_calls if c[0] == "add"]
        assert add_calls[0][1] == "c1"

    async def test_updated_survivor_uses_db_session_and_judge_evidence(self):
        from dataclasses import replace
        from unittest.mock import call

        from briefdesk.db import insert_item, storage_lock
        from briefdesk.plugins.benchmark.recorder import build_merge_case

        # 同源消息键冲突会复用已有卡 id，批次行的会话、时间与发送者可能已过期。
        head = self._msg("head", 100, "团购原文")
        part = self._msg("part", 160, "含运费")
        other = replace(self._msg("other", 387, "另一笔交易"), sender_name="B")
        stale = replace(head, session_id="old", timestamp=5000, sender_name="B", content="旧原文")
        result = ClassifyResult(msg_index=0, category="交易", summary="团购")
        head_id = await insert_item(build_item_input(head, result, "团购"))
        await insert_item(build_item_input(other, result, "另售"))
        batch = BatchContext(messages=[part, stale], client=Mock())
        for msg, title in [(part, "运费"), (stale, "旧标题")]:
            item_id = await insert_item(build_item_input(msg, result, title))
            batch.inserted.append(InsertedRow(item_id, msg, result, title))
        assert batch.inserted[1].item_id == head_id

        # 先让头卡吸收片段，再遍历到头卡本身；另一笔交易只在库中，不能反向触发判定。
        judge = AsyncMock(side_effect=[True, False])
        with (
            patch.object(config, "merge_window_minutes", 10),
            patch("briefdesk.plugins.merge.plugin.judge_merge", new=judge),
            patch(
                "briefdesk.plugins.merge.plugin.summarize_title",
                new=AsyncMock(return_value="含邮团购"),
            ),
        ):
            async with storage_lock:
                await MergePlugin().run(batch, self.ctx)

        assert batch.item_redirects == {batch.inserted[0].item_id: head_id}
        assert judge.await_args_list == [
            call(
                "团购", "团购 团购原文", "运费", "运费 含运费",
                same_sender=True, delta_seconds=60, source="weflow-legacy",
            ),
            call(
                "另售", "另售 另一笔交易", "含邮团购", "含邮团购 团购原文\n含运费",
                same_sender=False, delta_seconds=287, source="weflow-legacy",
            ),
        ]
        first, second = batch.merge_checks
        assert (first.same, first.same_sender, first.delta_seconds) == (True, True, 60)
        assert (second.same, second.same_sender, second.delta_seconds) == (False, False, 287)
        assert (second.head.msg_id, second.head.sender_name, second.head.msg_time) == ("other", "B", 387)
        assert (second.tail.msg_id, second.tail.sender_name, second.tail.msg_time) == ("head", "A", 100)
        assert second.head.session_id == second.tail.session_id == "s1"
        assert second.tail.member_msg_ids == ("head", "part")
        assert second.tail.desc == judge.await_args_list[1].args[3]
        case = build_merge_case(second)
        assert case["same_sender"] is False and case["delta_seconds"] == 287
        assert case["tail"]["source_msg_id"] == "head"
        assert case["tail"]["member_msg_ids"] == ["head", "part"]
        assert case["tail"]["session_id"] == "s1"
        assert case["tail"]["timestamp"] == 100

    async def test_judge_new_desc_uses_msg_content_not_quote(self):
        # 新卡判官证据须用 msg.content（完整原文），与头卡
        # source_quote 对称；此前用 result.quote（AI 摘录），与观察记录
        # tail.source_quote 记的 msg.content 不一致。
        await self._seed_cand("c1", 100, title="塔卡沙团购", quote="塔卡沙团购")
        msg = self._msg("m2", 180, "完整原文内容，包含价格45元")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="塔卡沙团购",
            key_info="45", quote="摘要：仅45元",  # quote 与 content 不同
        )
        _merged, judge_mock = await self._store(msg, result, True, new_title="塔卡沙团购（45元）")
        # judge_merge(title_a, desc_a, title_b, desc_b)：desc_b 是第 4 个位置参数
        args = judge_mock.call_args.args
        assert "完整原文内容，包含价格45元" in args[3], "new_desc 须用 msg.content"
        assert "摘要：仅45元" not in args[3], "new_desc 不得用 result.quote"

    async def test_folds_earlier_cand_into_newer_head(self):
        # 乱序：候选比新卡晚 → 新卡成为头卡，候选被吸收
        await self._seed_cand(
            "c1", 500, title="运费aa", quote="运费aa", key_info="运费AA"
        )
        msg = self._msg("m1", 180, "塔卡沙a6方格40页团购")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="塔卡沙a6方格40页团购",
            key_info="", quote="塔卡沙a6方格40页团购",
        )
        merged, _ = await self._store(msg, result, True, new_title="塔卡沙团购（含运费）")
        assert merged == 1
        cursor = await self.db.execute("SELECT * FROM items")
        rows = await cursor.fetchall()
        assert len(rows) == 1
        assert rows[0]["id"] != "c1"  # 存活 = 新卡
        assert rows[0]["title"] == "塔卡沙团购（含运费）"  # 重拟标题
        assert "运费AA" in rows[0]["key_info"]
        assert "运费aa" in rows[0]["source_quote"]
        assert rows[0]["msg_time"] == 180

    async def test_merge_inherits_article_url_from_absorbed_card(self):
        # 回归防线：被吸收卡的原文链接不得随合并消失（存活卡无链接时继承）
        await self._seed_cand("c1", 100, title="讲座预告", quote="讲座预告")
        msg = InternalMessage(
            msg_id="m2",
            content="讲座地点在B栋",
            sender_name="A",
            sender_id="u",
            session_id="s1",
            group_name="g",
            timestamp=180,
            source="weflow-legacy",
            article_url="https://example.com/b",
        )
        result = ClassifyResult(
            msg_index=0, category="交易", summary="讲座地点",
            key_info="", quote="讲座地点在B栋",
        )
        merged, _ = await self._store(msg, result, True)
        assert merged == 1
        cursor = await self.db.execute("SELECT id, article_url FROM items")
        rows = await cursor.fetchall()
        assert len(rows) == 1
        # 存活卡 = 最早头卡 c1；其自身无链接时继承被吸收卡的链接
        assert rows[0]["id"] == "c1"
        assert rows[0]["article_url"] == "https://example.com/b"

    async def test_judge_false_keeps_both(self):
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        merged, _ = await self._store(msg, result, False)
        assert merged == 0
        cursor = await self.db.execute("SELECT COUNT(*) AS cnt FROM items")
        assert (await cursor.fetchone())["cnt"] == 2

    async def test_cand_with_reminder_skipped(self):
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购", remind_at="2026-08-02 09:00")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        merged, judge_mock = await self._store(msg, result, True)
        assert merged == 0
        judge_mock.assert_not_called()  # 有提醒的卡不参与合并

    async def test_out_of_window_not_merged(self):
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 100 + 3600 * 2, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        merged, judge_mock = await self._store(msg, result, True)
        assert merged == 0
        judge_mock.assert_not_called()  # 窗口外无候选

    async def test_merge_keeps_second_end_in_extra_times(self):
        # 回归：多片段携带不同截止日（如「下周一前私信我 / 下周二前私信王亦群」），
        # 合并后主 end 取最早，第二个截止日保留在结构化 extra_times，不丢失
        await self._seed_cand(
            "c1",
            100,
            title="出王亦群《论位育中学》一套",
            quote="出王亦群《论位育中学》一套",
            end="2026-08-25",
        )
        msg = self._msg("m2", 180, "谁想要的在下周一之前私信我")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="下周一前私信我",
            key_info="2026-08-24 前私信", quote="谁想要的在下周一之前私信我",
            end="2026-08-24",
        )
        merged, _ = await self._store(msg, result, True)
        assert merged == 1
        cursor = await self.db.execute("SELECT * FROM items")
        row = await cursor.fetchone()
        assert row["end"] == "2026-08-24"  # 主值取最早
        import json as _json
        extras = _json.loads(row["extra_times"])
        assert extras == [
            {"type": "end", "time": "2026-08-25", "label": ""},
        ]
        assert "2026-08-24 前私信" in row["key_info"]

    async def test_merge_preserves_labeled_extra_times(self):
        # 候选卡带多个带标签的时间点（工作提醒场景），合并后全部保留且标签不丢
        await self._seed_cand(
            "c1",
            100,
            title="部门工作提醒",
            quote="部门工作提醒",
            end="2026-07-31",
            category="活动通知",
            extra_times='[{"type":"end","time":"2026-08-15","label":"部门宣传视频"},'
                "{\"type\":\"end\",\"time\":\"2026-08-17\",\"label\":\"部门宣传海报\"}]",
        )
        msg = self._msg("m2", 180, "部门文字宣传稿截止8月20日")
        result = ClassifyResult(
            msg_index=0, category="活动通知", summary="部门文字宣传稿截止",
            key_info="200字内, 填收集表", quote="部门文字宣传稿截止8月20日",
            end="2026-08-20",
        )
        merged, _ = await self._store(msg, result, True)
        assert merged == 1
        cursor = await self.db.execute("SELECT * FROM items")
        row = await cursor.fetchone()
        assert row["end"] == "2026-07-31"  # 最早为主值
        import json as _json
        extras = _json.loads(row["extra_times"])
        assert extras == [
            {"type": "end", "time": "2026-08-15", "label": "部门宣传视频"},
            {"type": "end", "time": "2026-08-17", "label": "部门宣传海报"},
            {"type": "end", "time": "2026-08-20", "label": ""},
        ]

    async def test_title_regeneration_failure_falls_back_to_head_title(self):
        # 重拟标题失败（None）时保守回退原标题（头句），不丢标题
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        merged, _ = await self._store(msg, result, True, new_title=None)
        assert merged == 1
        cursor = await self.db.execute("SELECT * FROM items")
        row = await cursor.fetchone()
        assert row["title"] == "塔卡沙a6方格40页团购"

    async def test_merge_disabled_when_window_zero(self):
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        with patch.object(config, "merge_window_minutes", 0):
            merged, judge_mock = await self._store(msg, result, True)
        assert merged == 0
        judge_mock.assert_not_called()

    # ── 余弦预筛门（判官减负；默认关闭，门开后按余弦跳过判官） ──

    def _dedup_with_vectors(self, vectors: dict[str, list[float]]):
        stub = Mock(
            remove_items=Mock(),
            add_to_cache=Mock(),
        )
        stub.cached_embedding = lambda item_id: vectors.get(item_id)
        return stub

    async def test_prefilter_closed_by_default_calls_judge(self):
        """阈值未标定（默认 -1）时门不生效：有向量也照常走判官。"""
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        self.dedup = self._dedup_with_vectors(
            {"c1": [0.0, 1.0], "new-m2": [1.0, 0.0]}  # 余弦 0，远低于任何正阈值
        )
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
            dedup=self.dedup,
        )
        merged, judge_mock = await self._store(msg, result, True)
        assert merged == 1, "默认关闭时余弦 0 也必须走判官"
        judge_mock.assert_awaited_once()

    async def test_prefilter_skips_low_cosine_candidate(self):
        """门开后：低于阈值的候选不经判官直接跳过，不产生合并。"""
        await self._seed_cand("c1", 100, title="完全无关的话题标题")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        self.dedup = self._dedup_with_vectors(
            {"c1": [0.0, 1.0], "new-m2": [1.0, 0.0]}  # 正交向量 → 余弦 0
        )
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
            dedup=self.dedup,
        )
        with patch.object(config, "merge_prefilter_threshold", 0.3):
            merged, judge_mock = await self._store(msg, result, True)
        assert merged == 0
        judge_mock.assert_not_called(), "低于门限的候选不得触达判官"

    async def test_prefilter_passes_high_cosine_candidate(self):
        """门开后：高于阈值的候选照常走判官，判定结果照常生效。"""
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        vec = [1.0, 0.0]
        self.dedup = self._dedup_with_vectors({"c1": vec, "new-m2": vec})  # 余弦 1
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
            dedup=self.dedup,
        )
        with patch.object(config, "merge_prefilter_threshold", 0.3):
            merged, judge_mock = await self._store(msg, result, True, new_title="新标题")
        assert merged == 1
        judge_mock.assert_awaited_once()

    async def test_prefilter_skips_when_vectors_missing(self):
        """任一侧无向量（嵌入未启用/缓存未就绪）时门不拦：照常走判官。"""
        await self._seed_cand("c1", 100, title="塔卡沙a6方格40页团购")
        msg = self._msg("m2", 180, "5本小红书现拍，45")
        result = ClassifyResult(
            msg_index=0, category="交易", summary="5本小红书现拍",
            key_info="45", quote="5本小红书现拍，45",
        )
        self.dedup = self._dedup_with_vectors({})  # 无任何向量
        self.ctx = PluginContext(
            config=config,
            publish_event=_noop_async,
            subscribe_event=_noop_sync,
            register_source=_noop_sync,
            register_stage=_noop_sync,
            dedup=self.dedup,
        )
        with patch.object(config, "merge_prefilter_threshold", 0.99):
            merged, judge_mock = await self._store(msg, result, True)
        assert merged == 1, "向量缺失必须跳过预筛（与生产降级语义一致）"
        judge_mock.assert_awaited_once()


class TestProcessingPausedGate:
    """benchmark 门闸（契约 E）：set_processing_paused(True) 后
    process_all_batches 直接返回 False，不触 DB/AI，批次保留待回填；
    恢复后行为复原。"""

    @pytest.fixture(autouse=True)
    async def _autouse_teardown(self):
        yield
        set_processing_paused(False)
    async def test_paused_returns_false_and_stays_paused(self):
        set_processing_paused(True)
        # 空批在未暂停时本应返回 True；暂停门闸优先，且状态不被消费（连续两次均 False）
        ok1 = await process_all_batches([], _pipeline_client(), origin="test")
        ok2 = await process_all_batches([], _pipeline_client(), origin="test")
        assert not ok1
        assert not ok2, "暂停中不应被空批调用自动恢复"

    async def test_resume_restores_true_for_empty_batch(self):
        set_processing_paused(False)
        ok = await process_all_batches([], _pipeline_client(), origin="test")
        assert ok, "恢复后空批应回到默认快速路径"


class TestProcessAllBatchesAllFailedReturn(_StageTestBase):
    """零产出（全部分类失败）→ 返回 False：调用方不推进水位，
    失败消息由"最早未处理消息钉窗"在后续轮次找回。"""

    async def test_all_failed_returns_false(self):
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            _install_dedup_stage(_dedup_engine_mock())
            _install_merge_stage()
            stages.register_stage(_classify_stage(_outcome_fn([], [0])))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "x"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.plugins.dedup.plugin.insert_item_with_marker",
                new=AsyncMock(return_value="fake-id"),
            ), patch(
                "briefdesk.plugins.dedup.plugin.mark_message_processed", new=AsyncMock()
            ), patch(
                "briefdesk.db.get_db", new=AsyncMock(return_value=db)
            ):
                ok = await process_all_batches(
                    [_pipeline_msg("m1")],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
        finally:
            await db.close()
        assert not ok


class TestMarkSkippedContract:
    """outcome is None（classify 契约违约）不得当全批闲聊：
    整批不标记，零产出路径使 poll_cycle 跳过水位推进；模型显式全排除
    （outcome.results 为空但 outcome 非 None）才标记 processed。"""

    async def test_outcome_none_marks_nothing(self):
        bctx = BatchContext(
            messages=[_pipeline_msg("m1"), _pipeline_msg("m2")],
            client=_pipeline_client(),
        )
        await _mark_skipped(bctx, failed_set=set())
        assert bctx.skipped == 0, "契约违约时不得把消息当闲聊标记"

    async def test_explicit_all_excluded_marks_all(self):
        bctx = BatchContext(
            messages=[
                _pipeline_msg("m1", content="c"),
                _pipeline_msg("m2", content="c"),
            ],
            client=_pipeline_client(),
        )
        bctx.outcomes = ClassifyOutcome(results=[], failed=[])
        with patch(
            "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
        ) as bulk:
            await _mark_skipped(bctx, failed_set=set())
        assert bctx.skipped == 2
        bulk.assert_awaited_once_with(
            [("weflow-legacy", "m1", "c"), ("weflow-legacy", "m2", "c")]
        )

    @pytest.mark.parametrize("has_selection", [False, True], ids=["all-skipped", "selected"])
    async def test_skip_outcome_archives_enriched_content(self, has_selection):
        messages = [_pipeline_msg(msg_id, content="[图片]") for msg_id in ("m1", "m2", "m3")]
        for message in messages:
            message.content = "OCR 富化正文 " + message.msg_id
        batch = BatchContext(messages=messages, client=_pipeline_client())
        batch.outcomes = ClassifyOutcome(
            results=[ClassifyResult(msg_index=0)] if has_selection else [], failed=[]
        )
        skipped_messages = messages[1:2] if has_selection else messages[:2]
        expected = [
            (message.source, message.msg_id, message.content) for message in skipped_messages
        ]
        with patch("briefdesk.pipeline.mark_messages_processed", new=AsyncMock()) as bulk:
            await _mark_skipped(batch, failed_set={2})
        bulk.assert_awaited_once_with(expected)
        assert batch.skipped == len(expected)


class TestVisionWithoutOcrAnnouncement(unittest.IsolatedAsyncioTestCase):
    """_check_vision_without_ocr 契约：announce 幂等 → 置位期间
    WARNING 仅一条；条件解除方撤销；撤销后复发重新告警。"""

    def setUp(self):
        announcements.reset_announcements()
        self.addCleanup(announcements.reset_announcements)
        self.published: list[dict] = []

        async def fake_publish(payload=None):
            self.published.append(payload or {})

        self._pub_patcher = patch.object(
            announcements, "publish_announcements_updated", fake_publish
        )
        self._pub_patcher.start()
        self.addCleanup(self._pub_patcher.stop)
        self._vision_patcher = patch.object(config, "ai_vision_enabled", True)
        self._vision_patcher.start()
        self.addCleanup(self._vision_patcher.stop)

    async def test_warning_and_event_only_on_first_announce(self):
        """连续 3 次触发条件：WARNING 仅 1 条，公告仅置位一次。"""
        with self.assertLogs("briefdesk.pipeline", level="WARNING") as captured:
            for _ in range(3):
                await _check_vision_without_ocr([])
        assert len(captured.records) == 1
        assert len(self.published) == 1
        assert [a["code"] for a in announcements.get_announcements()] == ["vision_without_ocr"]

    async def test_condition_cleared_revokes_announcement(self):
        """OCR 启用（enrich 阶段非空）→ 公告被撤销且无新 WARNING。"""
        await _check_vision_without_ocr([])
        assert len(announcements.get_announcements()) == 1
        with self.assertNoLogs("briefdesk.pipeline", level="WARNING"):
            await _check_vision_without_ocr([Mock()])
        assert "vision_without_ocr" not in {a["code"] for a in announcements.get_announcements()}

    async def test_revoke_then_retrigger_warns_again(self):
        """撤销后复发 → announce 重新置位（返回 True）且 WARNING 再现，
        无需模块级复位标志。"""
        await _check_vision_without_ocr([])
        await _check_vision_without_ocr([Mock()])
        assert announcements.get_announcements() == []
        with self.assertLogs("briefdesk.pipeline", level="WARNING") as captured:
            await _check_vision_without_ocr([])
        assert len(captured.records) == 1
        # 置位(1) + 撤销(1) + 重新置位(1)——revoke 同样发布事件
        assert len(self.published) == 3
        assert [a["code"] for a in announcements.get_announcements()] == ["vision_without_ocr"]

    async def test_vision_disabled_never_announces(self):
        """vision 关闭即条件不成立：不置位、不发事件、不告警。"""
        with patch.object(config, "ai_vision_enabled", False):
            await _check_vision_without_ocr([])
        assert announcements.get_announcements() == []
        assert self.published == []


class TestEnrichStagesSingleFetch(_StageTestBase):
    """process_all_batches 对 enrich 槽位仅获取一次（运行期阶段
    集不变——register_stage 仅发生在装配期 setup_all）。"""

    async def test_enrich_stage_fetched_once(self):
        calls: list[str] = []
        original = pipeline_module.get_stages

        def counting_get_stages(slot):
            calls.append(slot)
            return original(slot)

        with (
            patch.object(pipeline_module, "get_stages", counting_get_stages),
            patch.object(config, "ai_vision_enabled", False),
            patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s"}]),
            ),
            patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "x"}]),
            ),
            patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ),
            patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ),
        ):
            # classify/dedup 未注册 → 骨架在阶段守卫处早退（整批保留）；
            # enrich 的获取点（入口 OCR 检查）仍应只发生一次
            result = await process_all_batches(
                [_pipeline_msg("m1")],
                _pipeline_client(),
                batch_size=10,
                origin="test",
            )
        assert not result, "阶段缺失应整批保留（早退 False）"
        assert calls.count("enrich") == 1, f"enrich 应仅获取一次: {calls}"


class TestPseudonymRestoreReachesItems(_StageTestBase):
    """还原后的展示字段真的进了 items 插入，原始消息的身份列仍是真名。

    为什么在管道层再验一次：classify 单测只能证明 outcome 里的字段已还原，
    下游 dedup 用的是自己的 title 回退与 build_item_input 口径——若还原发生在
    入库之后（或只改了内部副本），卡片标题与关键词会长期停在化名上。

    内存库 + 真实 insert_item：断言读回的行，而不是替身收到的参数。
    """

    async def test_restored_fields_land_in_inserted_item(self, tmp_path, monkeypatch):
        import json as _json
        from types import SimpleNamespace

        from briefdesk import pseudonym
        from briefdesk.db import insert_item_with_marker as real_insert_item
        from briefdesk.plugins.classify import engine as classify_engine

        registry = pseudonym.Pseudonymizer(tmp_path / "pseudonym", flush_window=0.0)
        monkeypatch.setattr(pseudonym, "get_pseudonymizer", lambda: registry)
        monkeypatch.setattr(config, "ai_pseudonymize_names", "on")
        monkeypatch.setattr(config, "ai_api_base", "https://api.example.invalid/v1")

        msg = InternalMessage(
            msg_id="m1",
            content="活动通知：周五截止报名",
            sender_name="张三",
            sender_id="u1",
            session_id="s",
            group_name="社团群",
            timestamp=1750000000,
            source="weflow-legacy",
        )
        names = await classify_engine.prepare_name_context([msg])
        sender_alias = names.senders[("id", "weflow-legacy", "u1")]

        def _resp(content: str):
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        message=SimpleNamespace(content=content),
                    )
                ]
            )

        async def fake_chat(*, messages, telemetry_kind, **_kwargs):
            if telemetry_kind == "classify.sysb":
                return _resp(
                    _json.dumps(
                        {
                            "task": "classify",
                            "data": [
                                {
                                    "index": 0,
                                    "category": "活动通知",
                                    "time": True,
                                    "quote": f"{sender_alias}发布活动通知",
                                    "key": [sender_alias],
                                }
                            ],
                        }
                    )
                )
            if telemetry_kind == "classify.sysc":
                return _resp(
                    _json.dumps(
                        {
                            "task": "times",
                            "data": [
                                {
                                    "index": 0,
                                    "times": [
                                        {
                                            "type": "end",
                                            "time": "2026-08-15",
                                            "label": sender_alias,
                                        },
                                        {
                                            "type": "end",
                                            "time": "2026-08-20",
                                            "label": f"{sender_alias}二批",
                                        },
                                    ],
                                }
                            ],
                        }
                    )
                )
            return _resp(
                _json.dumps(
                    {
                        "task": "summarize",
                        "data": [
                            {
                                "index": 0,
                                "summary": f"{sender_alias}招新",
                                "subject": sender_alias,
                            }
                        ],
                    }
                )
            )

        _install_dedup_stage(_dedup_engine_mock())
        _install_merge_stage()
        stages.register_stage(
            _classify_stage(lambda msgs: classify_engine.classify_batch(msgs))
        )
        raw_insert = AsyncMock()

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        try:
            await init_schema(db)
            with _pipeline_patches(
                raw_insert=raw_insert, insert_item=real_insert_item
            ), patch(
                "briefdesk.plugins.classify.engine.chat",
                new=AsyncMock(side_effect=fake_chat),
            ), patch(
                "briefdesk.plugins.classify.engine.get_enabled_categories",
                new=AsyncMock(
                    return_value=[
                        {
                            "name": "活动通知",
                            "prompt": "",
                            "color": "",
                            "enabled": 1,
                        }
                    ]
                ),
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                ok = await process_all_batches(
                    [msg], _pipeline_client(), batch_size=10, origin="test"
                )
            cursor = await db.execute(
                "SELECT title, key_info, subject, sender_name, source_group,"
                " source_msg_id, extra_times FROM items"
            )
            rows = await cursor.fetchall()
        finally:
            await db.close()

        assert ok
        assert len(rows) == 1
        item = rows[0]
        # 展示字段：真名，且没有化名残留
        assert item["title"] == "张三招新"
        assert item["key_info"] == "张三"
        assert item["subject"] == "张三"
        assert _json.loads(item["extra_times"]) == [
            {"type": "end", "time": "2026-08-20", "label": "张三二批"}
        ]
        assert sender_alias not in _json.dumps(dict(item), ensure_ascii=False)
        # 身份列仍是真名（假名只改出站副本）
        assert item["sender_name"] == "张三"
        assert item["source_group"] == "社团群"
        assert item["source_msg_id"] == "m1"
        # raw 落库与内存里的消息对象都没有被化名覆盖
        raw_rows = raw_insert.await_args.args[0]
        assert [r["sender_name"] for r in raw_rows] == ["张三"]
        assert [r["group_name"] for r in raw_rows] == ["社团群"]
        assert msg.sender_name == "张三"
        assert msg.group_name == "社团群"
        assert msg.sender_id == "u1"
        assert msg.session_id == "s"


class TestSessionOrderedCommit:
    """同会话跨批与跨调用的传递屏障有序提交回归。"""

    @pytest.fixture(autouse=True)
    def _setup_stages(self):
        stages.reset()
        stages.set_context(
            PluginContext(
                config=config,
                publish_event=_noop_async,
                subscribe_event=_noop_sync,
                register_source=_noop_sync,
                register_stage=_noop_sync,
            )
        )
        yield
        stages.reset()

    async def test_single_call_same_session_ordered_cross_session_unblocked(self):
        """同会话批0慢/批1快：前端并发，跨会话抢先入锁，同会话批0严格先于批1提交与收尾。"""
        import briefdesk.pipeline as pipeline_mod

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        events: list[str] = []
        s1_b0_started = asyncio.Event()
        s1_b1_started = asyncio.Event()
        release_s1_b0 = asyncio.Event()

        async def fake_classify(msgs):
            first = msgs[0].msg_id
            events.append(f"classify_start:{first}")
            if first == "s1_0":
                s1_b0_started.set()
                await release_s1_b0.wait()
            elif first == "s1_1":
                s1_b1_started.set()
            events.append(f"classify_end:{first}")
            return ClassifyOutcome([], [])

        async def dedup_run(bctx, ctx):
            events.append(f"dedup:{bctx.messages[0].msg_id}")

        async def merge_after(bctx, ctx):
            events.append(f"after:{bctx.messages[0].msg_id}")

        try:
            stages.register_stage(_classify_stage(fake_classify))
            stages.register_stage(_Stage("dedup", dedup_run))
            stages.register_stage(_Stage("post_insert", _noop_async, after=merge_after))

            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}, {"session_id": "s2"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                task = asyncio.create_task(
                    process_all_batches(
                        [
                            _pipeline_msg("s1_0", session_id="s1", ts=1),
                            _pipeline_msg("s1_1", session_id="s1", ts=2),
                            _pipeline_msg("s2_0", session_id="s2", ts=3),
                        ],
                        _pipeline_client(),
                        batch_size=1,
                        origin="test",
                    )
                )
                try:
                    await asyncio.wait_for(s1_b0_started.wait(), timeout=2.0)
                    await asyncio.wait_for(s1_b1_started.wait(), timeout=2.0)
                    # s1_1 已完成 classify，且 s2_0 应在 s1_0 放行前就完成 dedup + after
                    for _ in range(30):
                        if "after:s2_0" in events:
                            break
                        await asyncio.sleep(0.01)
                    assert "after:s2_0" in events, "不同会话不得被 s1_0 阻塞"
                    assert "dedup:s1_1" not in events, "同会话批1不得越过未完成的批0入锁"
                    release_s1_b0.set()
                    ok = await task
                finally:
                    release_s1_b0.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert ok
            assert events.index("after:s1_0") < events.index("dedup:s1_1")
            assert not pipeline_mod._session_commit_tails
        finally:
            await db.close()

    async def test_cross_call_entry_query_blocked_still_commits_first(self):
        """入口查询阻塞反例：调用 A 卡在 get_enabled_sessions，后调用 B 仍不得抢先提交。"""
        import briefdesk.pipeline as pipeline_mod

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        order: list[str] = []
        a_in_entry = asyncio.Event()
        release_a_entry = asyncio.Event()
        b_classified = asyncio.Event()
        entry_call_no = 0

        async def gated_enabled_sessions(source):
            nonlocal entry_call_no
            entry_call_no += 1
            if entry_call_no == 1:
                a_in_entry.set()
                await release_a_entry.wait()
            return [{"session_id": "s1"}]

        async def fake_classify(msgs):
            if msgs[0].msg_id == "b1":
                b_classified.set()
            return ClassifyOutcome([], [])

        async def dedup_run(bctx, ctx):
            order.append(f"dedup:{bctx.messages[0].msg_id}")

        async def merge_after(bctx, ctx):
            order.append(f"after:{bctx.messages[0].msg_id}")

        try:
            stages.register_stage(_classify_stage(fake_classify))
            stages.register_stage(_Stage("dedup", dedup_run))
            stages.register_stage(_Stage("post_insert", _noop_async, after=merge_after))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=gated_enabled_sessions,
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                task_a = asyncio.create_task(
                    process_all_batches(
                        [_pipeline_msg("a1", session_id="s1", ts=1)],
                        _pipeline_client(),
                        batch_size=10,
                        origin="backfill",
                    )
                )
                started = [task_a]
                try:
                    await asyncio.wait_for(a_in_entry.wait(), timeout=2.0)
                    task_b = asyncio.create_task(
                        process_all_batches(
                            [_pipeline_msg("b1", session_id="s1", ts=2)],
                            _pipeline_client(),
                            batch_size=10,
                            origin="realtime",
                        )
                    )
                    started.append(task_b)
                    await asyncio.wait_for(b_classified.wait(), timeout=2.0)
                    await asyncio.sleep(0.02)
                    assert order == [], "A 仍在入口查询，B 绝不得抢先入锁提交"
                    release_a_entry.set()
                    ok_a, ok_b = await asyncio.gather(task_a, task_b)
                finally:
                    release_a_entry.set()
                    for t in started:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*started, return_exceptions=True)
            assert ok_a and ok_b
            assert order == ["dedup:a1", "after:a1", "dedup:b1", "after:b1"]
            assert not pipeline_mod._session_commit_tails
        finally:
            await db.close()

    async def test_cancel_middle_calls_preserves_transitive_barrier_and_drains(self):
        """传递屏障反例：前驱慢收尾，两个中间调用（多批与单批）连续取消，末尾调用仍须等待前驱完整收尾且字典排空。"""
        import briefdesk.pipeline as pipeline_mod
        from briefdesk.status import get_sync_progress

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        events: list[str] = []
        a_in_after = asyncio.Event()
        release_a_after = asyncio.Event()
        c_classified = asyncio.Event()

        async def fake_classify(msgs):
            if msgs[0].msg_id == "c1":
                c_classified.set()
            return ClassifyOutcome([], [])

        async def dedup_run(bctx, ctx):
            events.append(f"dedup:{bctx.messages[0].msg_id}")

        async def merge_after(bctx, ctx):
            mid = bctx.messages[0].msg_id
            events.append(f"after_start:{mid}")
            if mid == "a1":
                a_in_after.set()
                await release_a_after.wait()
            events.append(f"after_end:{mid}")

        try:
            stages.register_stage(_classify_stage(fake_classify))
            stages.register_stage(_Stage("dedup", dedup_run))
            stages.register_stage(_Stage("post_insert", _noop_async, after=merge_after))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                task_a = asyncio.create_task(
                    process_all_batches(
                        [_pipeline_msg("a1", session_id="s1", ts=1)],
                        _pipeline_client(),
                        batch_size=1,
                        origin="test",
                    )
                )
                started = [task_a]
                try:
                    await asyncio.wait_for(a_in_after.wait(), timeout=2.0)

                    # 两个中间调用（先多批、后单批）先后入队等待前驱
                    task_b = asyncio.create_task(
                        process_all_batches(
                            [
                                _pipeline_msg("b1", session_id="s1", ts=2),
                                _pipeline_msg("b2", session_id="s1", ts=3),
                            ],
                            _pipeline_client(),
                            batch_size=1,
                            origin="test",
                        )
                    )
                    task_b2 = asyncio.create_task(
                        process_all_batches(
                            [_pipeline_msg("b3", session_id="s1", ts=4)],
                            _pipeline_client(),
                            batch_size=1,
                            origin="test",
                        )
                    )
                    task_c = asyncio.create_task(
                        process_all_batches(
                            [_pipeline_msg("c1", session_id="s1", ts=5)],
                            _pipeline_client(),
                            batch_size=1,
                            origin="test",
                        )
                    )
                    started.extend([task_b, task_b2, task_c])
                    await asyncio.wait_for(c_classified.wait(), timeout=2.0)

                    # 连续取消两个中间调用：必须立刻取消完毕不阻塞等待前驱
                    task_b.cancel()
                    task_b2.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task_b, timeout=1.0)
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task_b2, timeout=1.0)

                    await asyncio.sleep(0.02)
                    assert "dedup:c1" not in events, "取消中间调用绝不得切断前驱屏障让末尾调用抢跑"
                    release_a_after.set()
                    ok_a, ok_c = await asyncio.gather(task_a, task_c)
                finally:
                    release_a_after.set()
                    for t in started:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*started, return_exceptions=True)

            assert ok_a and ok_c
            assert events.index("after_end:a1") < events.index("dedup:c1")
            assert not pipeline_mod._session_commit_tails, "全部完成后尾字典必须排空"
            assert get_sync_progress()["pendingCount"] == 0, "取消与正常混合收尾后进度必须归零"
        finally:
            await db.close()

    async def test_after_run_failure_reaps_progress_and_releases_ticket(self):
        """after_run 抛错时同步进度精确归零且释放屏障，不阻塞后续调用。"""
        import briefdesk.pipeline as pipeline_mod
        from briefdesk.status import get_sync_progress

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        fail_once = True

        async def flaky_after(bctx, ctx):
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RuntimeError("after_run boom")

        try:
            stages.register_stage(_classify_stage(_outcome_fn([], [])))
            stages.register_stage(_Stage("dedup", _noop_async))
            stages.register_stage(_Stage("post_insert", _noop_async, after=flaky_after))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                with pytest.raises(RuntimeError, match="after_run boom"):
                    await process_all_batches(
                        [_pipeline_msg("m1", session_id="s1")],
                        _pipeline_client(),
                        batch_size=10,
                        origin="test",
                    )
                assert get_sync_progress()["pendingCount"] == 0
                assert not pipeline_mod._session_commit_tails
                ok = await process_all_batches(
                    [_pipeline_msg("m2", session_id="s1")],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
                assert ok
                assert get_sync_progress()["pendingCount"] == 0
                assert not pipeline_mod._session_commit_tails
        finally:
            await db.close()

    async def test_notification_failure_and_active_consumer_cancel_reap_cleanly(self):
        """通知抛错与取消活动消费者时：任务回收、进度归零、后继释放且尾字典排空。"""
        import briefdesk.pipeline as pipeline_mod
        from briefdesk.status import get_sync_progress

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        try:
            # 1) publish_sync_progress 在批完成后抛错：进度已扣且屏障释放，后继可继续
            stages.register_stage(_classify_stage(_outcome_fn([], [])))
            stages.register_stage(_Stage("dedup", _noop_async))
            progress_calls = 0

            async def flaky_progress(_snap):
                nonlocal progress_calls
                progress_calls += 1
                if progress_calls == 2:
                    raise RuntimeError("notify boom")

            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=flaky_progress
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                with pytest.raises(RuntimeError, match="notify boom"):
                    await process_all_batches(
                        [_pipeline_msg("n1", session_id="s1")],
                        _pipeline_client(),
                        batch_size=10,
                        origin="test",
                    )
                assert get_sync_progress()["pendingCount"] == 0
                assert not pipeline_mod._session_commit_tails
                ok_next = await process_all_batches(
                    [_pipeline_msg("n2", session_id="s1")],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
                assert ok_next

            # 2) 取消正在 after_run 中的活动消费者：任务回收、进度归零、后继立即放行
            stages.reset()
            stages.set_context(
                PluginContext(
                    config=config,
                    publish_event=_noop_async,
                    subscribe_event=_noop_sync,
                    register_source=_noop_sync,
                    register_stage=_noop_sync,
                )
            )
            in_after = asyncio.Event()
            never = asyncio.Event()
            done_ids: list[str] = []

            async def blocking_after(bctx, ctx):
                mid = bctx.messages[0].msg_id
                if mid == "active1":
                    in_after.set()
                    await never.wait()
                done_ids.append(mid)

            stages.register_stage(_classify_stage(_outcome_fn([], [])))
            stages.register_stage(_Stage("dedup", _noop_async))
            stages.register_stage(_Stage("post_insert", _noop_async, after=blocking_after))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.are_messages_processed",
                new=AsyncMock(return_value=set()),
            ), patch(
                "briefdesk.pipeline.bulk_insert_raw_messages", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.mark_messages_processed", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                t_active = asyncio.create_task(
                    process_all_batches(
                        [_pipeline_msg("active1", session_id="s1")],
                        _pipeline_client(),
                        batch_size=10,
                        origin="test",
                    )
                )
                started = [t_active]
                try:
                    await asyncio.wait_for(in_after.wait(), timeout=2.0)
                    t_succ = asyncio.create_task(
                        process_all_batches(
                            [_pipeline_msg("succ1", session_id="s1")],
                            _pipeline_client(),
                            batch_size=10,
                            origin="test",
                        )
                    )
                    started.append(t_succ)
                    t_active.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(t_active, timeout=1.0)
                    ok_succ = await asyncio.wait_for(t_succ, timeout=2.0)
                finally:
                    never.set()
                    for t in started:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*started, return_exceptions=True)
            assert ok_succ
            assert done_ids == ["succ1"]
            assert get_sync_progress()["pendingCount"] == 0
            assert not pipeline_mod._session_commit_tails
        finally:
            await db.close()

    async def test_other_session_failure_does_not_cancel_committed_session_tail(self):
        """另一会话前端失败时，已入库会话仍完成 after_run 与 items_updated 通知后再上抛异常。"""
        import briefdesk.pipeline as pipeline_mod
        from briefdesk.status import get_sync_progress

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        s1_in_after = asyncio.Event()
        s2_can_fail = asyncio.Event()
        notified: list[dict] = []

        async def fake_classify(msgs):
            if msgs[0].session_id == "s2":
                await s2_can_fail.wait()
                raise RuntimeError("s2 classify boom")
            return ClassifyOutcome(
                results=[
                    ClassifyResult(
                        msg_index=0,
                        category="活动通知",
                        summary="s1卡片",
                        quote=msgs[0].content,
                    )
                ],
                failed=[],
            )

        async def slow_after(bctx, ctx):
            if bctx.messages[0].session_id == "s1":
                s1_in_after.set()
                await asyncio.sleep(0.03)

        async def record_notify(payload):
            notified.append(payload)

        try:
            stages.register_stage(_classify_stage(fake_classify))
            _install_dedup_stage(_dedup_engine_mock())
            stages.register_stage(_Stage("post_insert", _noop_async, after=slow_after))
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}, {"session_id": "s2"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=record_notify
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                task = asyncio.create_task(
                    process_all_batches(
                        [
                            _pipeline_msg("s1_m1", content="第一会话通知消息", session_id="s1"),
                            _pipeline_msg("s2_m1", content="第二会话通知消息", session_id="s2"),
                        ],
                        _pipeline_client(),
                        batch_size=1,
                        origin="test",
                    )
                )
                try:
                    await asyncio.wait_for(s1_in_after.wait(), timeout=2.0)
                    s2_can_fail.set()
                    with pytest.raises(RuntimeError, match="s2 classify boom"):
                        await task
                finally:
                    s2_can_fail.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            assert len(notified) == 1 and notified[0]["inserted"] == 1
            assert get_sync_progress()["pendingCount"] == 0
            assert not pipeline_mod._session_commit_tails
        finally:
            await db.close()


class TestIsolatedShortMessageSkip:
    """孤立短句跳过 classify、终态防钉窗、非幂等浅拷贝重映射、子集越界防御与 recorder 零污染。"""

    @pytest.fixture(autouse=True)
    def _setup_stages(self):
        stages.reset()
        stages.set_context(
            PluginContext(
                config=config,
                publish_event=_noop_async,
                subscribe_event=_noop_sync,
                register_source=_noop_sync,
                register_stage=_noop_sync,
            )
        )
        yield
        stages.reset()

    async def test_all_short_batch_skips_classify_marks_processed_no_pinning_no_recorder(
        self,
    ):
        from briefdesk.db import get_oldest_unprocessed_by_session
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark.plugin import BenchmarkPlugin

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        classify_called = 0

        async def spy_classify(msgs):
            nonlocal classify_called
            classify_called += 1
            return ClassifyOutcome([], [])

        bench_recorder.reset()
        bench_recorder.set_enabled(True)
        try:
            stages.register_stage(_classify_stage(spy_classify))
            stages.register_stage(_Stage("dedup", _noop_async))
            stages.register_stage(BenchmarkPlugin())
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                ok = await process_all_batches(
                    [
                        _pipeline_msg("short1", content="已出", session_id="s1", ts=100, sender_id="u1", sender_name="甲"),
                        _pipeline_msg("short2", content="50r", session_id="s1", ts=101, sender_id="u2", sender_name="乙"),
                    ],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
                oldest = await get_oldest_unprocessed_by_session("weflow-legacy")
            assert ok is True
            assert classify_called == 0, "全批孤立短句不得调用 classify"
            assert oldest == {}, "孤立短句已标 processed，绝不触发钉窗"

            cur = await db.execute("SELECT msg_id FROM raw_messages ORDER BY msg_id")
            assert [r["msg_id"] for r in await cur.fetchall()] == ["short1", "short2"]
            cur = await db.execute("SELECT msg_id FROM processed_messages ORDER BY msg_id")
            assert [r["msg_id"] for r in await cur.fetchall()] == ["short1", "short2"]
            cur = await db.execute(
                "SELECT msg_id, content FROM enriched_messages ORDER BY msg_id"
            )
            assert [(r["msg_id"], r["content"]) for r in await cur.fetchall()] == [
                ("short1", "已出"),
                ("short2", "50r"),
            ]
            assert bench_recorder.stats()["total"] == 0, "不得产生 classify 用例"
            assert bench_recorder.stats()["observations"] == 0, "不得产生 exclude 观察"
        finally:
            bench_recorder.reset()
            await db.close()

    async def test_mixed_batch_non_idempotent_remap_shallow_copy_and_recorder_compaction(
        self,
    ):
        """非幂等 index_map=[1, 2] + 真实 ClassifyPlugin 浅拷贝：严禁二次映射到 2，recorder 压缩对齐。"""
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark.plugin import BenchmarkPlugin
        from briefdesk.plugins.classify.plugin import ClassifyPlugin
        from briefdesk.types import ClassifyObservation

        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        seen_sub_ids: list[str] = []
        recorded_bctx: list[BatchContext] = []

        async def fake_classify_batch(messages, *, vision_images=None):
            seen_sub_ids.extend(m.msg_id for m in messages)
            # 子集坐标：0 -> longA(include), 1 -> longB(exclude)
            obs0 = ClassifyObservation(
                msg_index=0, outcome="include", category="活动通知", key="讲座"
            )
            obs1 = ClassifyObservation(msg_index=1, outcome="exclude")
            return ClassifyOutcome(
                results=[
                    ClassifyResult(
                        msg_index=0, category="活动通知", summary="讲座通知", quote=messages[0].content
                    )
                ],
                failed=[],
                time_indexes=[0],
                observations=[obs0, obs1],
            )

        classify_plugin = ClassifyPlugin()
        classify_plugin._classify_batch = fake_classify_batch

        async def probe_post(bctx, ctx):
            recorded_bctx.append(bctx)

        bench_recorder.reset()
        bench_recorder.set_enabled(True)
        try:
            stages.register_stage(classify_plugin)
            _install_dedup_stage(_dedup_engine_mock())
            stages.register_stage(_Stage("post_insert", probe_post, priority=0))
            stages.register_stage(BenchmarkPlugin())
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                ok = await process_all_batches(
                    [
                        _pipeline_msg("short0", content="已出", session_id="s1", ts=1, sender_id="u0", sender_name="甲"),
                        _pipeline_msg(
                            "longA", content="明晚七点学术报告厅有讲座", session_id="s1", ts=2, sender_id="u1", sender_name="乙"
                        ),
                        _pipeline_msg(
                            "longB", content="今天食堂新开了窗口挺好吃", session_id="s1", ts=3, sender_id="u2", sender_name="丙"
                        ),
                    ],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
            assert ok is True
            assert seen_sub_ids == ["longA", "longB"], "只有长消息进入 classify"
            assert len(recorded_bctx) == 1
            bctx = recorded_bctx[0]
            assert bctx.classify_skipped_indexes == {0}
            assert bctx.outcomes is not None
            assert [r.msg_index for r in bctx.outcomes.results] == [1]
            assert bctx.outcomes.time_indexes == [1]
            # 关键断言：浅拷贝下绝不发生 0->1->2 二次映射
            assert [o.msg_index for o in bctx.outcomes.observations] == [1, 2]
            assert [o.msg_index for o in bctx.classify_checks] == [1, 2]

            # recorder 导出的 classify 用例必须排除短句并压缩 expected index 为 0
            cases = bench_recorder._cases["classify"]
            assert len(cases) == 1
            assert [m["msg_id"] for m in cases[0]["messages"]] == ["longA", "longB"]
            assert cases[0]["expected"] == [{"index": 0, "category": "活动通知"}]
            assert [o["msg_id"] for o in bench_recorder._observations] == [
                "longA",
                "longB",
            ]
        finally:
            bench_recorder.reset()
            await db.close()

    async def test_subset_out_of_bounds_index_dropped_cannot_insert_short_message(self):
        """子集越界反例：[长A, 长B, 短句]，违约分类返回 msg_index=2 不得把短句入卡。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)

        async def buggy_classify(sub_msgs):
            assert len(sub_msgs) == 2
            # 2 对子集越界，但在完整批恰好指向 short2
            return ClassifyOutcome(
                results=[
                    ClassifyResult(
                        msg_index=2, category="活动通知", summary="误入卡", quote="已出"
                    )
                ],
                failed=[],
            )

        try:
            stages.register_stage(_classify_stage(buggy_classify))
            _install_dedup_stage(_dedup_engine_mock())
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                ok = await process_all_batches(
                    [
                        _pipeline_msg("longA", content="第一条普通长消息内容", session_id="s1", sender_id="u1", sender_name="甲"),
                        _pipeline_msg("longB", content="第二条普通长消息内容", session_id="s1", sender_id="u2", sender_name="乙"),
                        _pipeline_msg("short2", content="已出", session_id="s1", sender_id="u3", sender_name="丙"),
                    ],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
            assert ok is True
            cur = await db.execute("SELECT COUNT(*) AS cnt FROM items")
            assert (await cur.fetchone())["cnt"] == 0, "越界下标绝不得把未分类短句误入卡"
            cur = await db.execute("SELECT msg_id FROM processed_messages ORDER BY msg_id")
            assert [r["msg_id"] for r in await cur.fetchall()] == [
                "longA",
                "longB",
                "short2",
            ]
        finally:
            await db.close()

    async def test_short_image_after_ocr_or_vision_not_skipped_and_none_outcome_preserved(
        self,
    ):
        """独立验证 OCR 变长（无图）、vision_images（无 image_urls）、带图未富化三个判据；违约 outcomes=None 整批不标 processed。"""
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await init_schema(db)
        seen_ids: list[str] = []

        async def fake_enrich(bctx, ctx):
            for m in bctx.messages:
                if m.msg_id == "img_ocr":
                    # 无 image_urls 但富化后变长 -> 仅靠正文长度判据进入 classify
                    m.content = "[OCR]\n周五晚七点二教举办讲座"
                elif m.msg_id == "img_vis":
                    # 无 image_urls 且正文仍短，但存在 vision_images -> 仅靠 vision_images 判据进入 classify
                    bctx.vision_images[(m.source, m.msg_id)] = [b"jpeg"]

        async def none_outcome_classify(bctx, ctx):
            seen_ids.extend(m.msg_id for m in bctx.messages)
            # 故意不写 bctx.outcomes（模拟插件契约违约）

        try:
            stages.register_stage(_Stage("enrich", fake_enrich))
            stages.register_stage(_Stage("classify", none_outcome_classify))
            stages.register_stage(_Stage("dedup", _noop_async))
            m_ocr = _pipeline_msg("img_ocr", content="图", session_id="s1", sender_id="u1", sender_name="甲")
            m_vis = _pipeline_msg("img_vis", content="图", session_id="s1", sender_id="u2", sender_name="乙")
            # 带图但 OCR 失败保留原短文且无 vision_images -> 仅靠 image_urls 判据进入 classify
            m_img_fail = _pipeline_msg("img_fail", content="图", session_id="s1", sender_id="u3", sender_name="丙")
            m_img_fail.image_urls = ["c.jpg"]
            m_short = _pipeline_msg("pure_short", content="已出", session_id="s1", sender_id="u4", sender_name="丁")
            with patch(
                "briefdesk.pipeline.get_enabled_sessions",
                new=AsyncMock(return_value=[{"session_id": "s1"}]),
            ), patch(
                "briefdesk.pipeline.get_enabled_categories",
                new=AsyncMock(return_value=[{"name": "活动通知"}]),
            ), patch(
                "briefdesk.pipeline.publish_items_updated", new=AsyncMock()
            ), patch(
                "briefdesk.pipeline.publish_sync_progress", new=AsyncMock()
            ), patch("briefdesk.db.get_db", new=AsyncMock(return_value=db)):
                ok = await process_all_batches(
                    [m_ocr, m_vis, m_img_fail, m_short],
                    _pipeline_client(),
                    batch_size=10,
                    origin="test",
                )
            assert seen_ids == ["img_ocr", "img_vis", "img_fail"], (
                "富化变长、vision_images 与带图短句各自独立不跳过 classify"
            )
            assert ok is False, "存在待分类消息且 outcomes is None 时必须暴露契约违约返回 False"
            cur = await db.execute("SELECT COUNT(*) AS cnt FROM processed_messages")
            assert (await cur.fetchone())["cnt"] == 0, "违约整批不得标记 processed"
        finally:
            await db.close()


if __name__ == "__main__":
    unittest.main()
