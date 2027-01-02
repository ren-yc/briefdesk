"""判官特征截断、底层证据流转、训练导出脱敏与跨任务防泄漏专项回归测试。"""

from __future__ import annotations

import importlib
import json
import sqlite3
from pathlib import Path
from string import ascii_letters
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from briefdesk import ai_ports, paths
from briefdesk import db as core_db
from briefdesk.config import Settings, config
from briefdesk.plugin.base import PluginContext
from briefdesk.plugins.benchmark import plugin as bench_plugin_mod
from briefdesk.plugins.benchmark import recorder as bench_recorder
from briefdesk.plugins.benchmark import store as bench_store
from briefdesk.plugins.benchmark.schema import (
    compute_session_cluster,
    compute_session_key,
)
from briefdesk.plugins.dedup import engine as dedup_engine_mod
from briefdesk.plugins.dedup.engine import CachedItem, DedupEngine
from briefdesk.plugins.dedup.plugin import DedupPlugin
from briefdesk.plugins.merge.plugin import MergePlugin
from briefdesk.server import routes_items
from briefdesk.types import (
    AttachCheck,
    BatchContext,
    BurstUnit,
    ClassifyObservation,
    ClassifyOutcome,
    ClassifyResult,
    InsertedRow,
    InternalMessage,
    MergeCard,
)
from scripts import eval_denominators as eval_denom
from scripts import export_filter_training as filter_export
from scripts import export_judge_training as judge_export
from scripts import mark_benchmark_manual as manual_tool


async def _init_temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_file = tmp_path / "app.sqlite"
    monkeypatch.setattr(config, "db_path", str(db_file))
    monkeypatch.setattr(core_db, "_db", None)
    monkeypatch.setattr(core_db, "_embed_db", None)
    monkeypatch.setattr(core_db, "_db_closed", False)
    await core_db.get_db()
    return db_file


async def _teardown_temp_db(monkeypatch: pytest.MonkeyPatch) -> None:
    await core_db.close_db()
    monkeypatch.setattr(core_db, "_db", None)
    monkeypatch.setattr(core_db, "_embed_db", None)
    monkeypatch.setattr(core_db, "_db_closed", False)


class TestDedupAndMergeEvidenceChain:
    async def test_dedup_clip_quote_and_negcache_key_alignment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        engine = DedupEngine()
        engine._cache_loaded = True
        long_prefix = "校园摄影社春季招新面试通知" * 35  # > 400 字符
        engine._cache = [
            CachedItem(
                id="item-1",
                source="weflow",
                title="校园摄影社春季招新面试通知",
                source_quote=long_prefix + "候选尾部A",
                source_msg_id="raw-1",
                member_msg_ids=("raw-1", "raw-2"),
                session_id="sess-b",
                msg_time=1770000100,
            )
        ]

        ai_calls: list[str] = []

        async def fake_chat(**kwargs: Any) -> SimpleNamespace:
            ai_calls.append(kwargs["messages"][1]["content"])
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"same": false}'),
                        finish_reason="stop",
                    )
                ]
            )

        monkeypatch.setattr(dedup_engine_mod, "chat", fake_chat)

        r1 = await engine.check_dedup(
            "校园摄影社春季招新面试通知",
            "群A",
            source="weflow",
            source_quote=long_prefix + "尾部甲111",
        )
        assert r1.is_duplicate is False
        assert len(ai_calls) == 1
        # 判官实际所见已被截断到 400 字（尾部甲111 与 候选尾部A 均不送入）
        assert "尾部甲111" not in ai_calls[0]
        assert "候选尾部A" not in ai_calls[0]
        # 候选快照完整携带底层原始消息与会话证据
        assert r1.candidate is not None
        assert r1.candidate.source_msg_id == "raw-1"
        assert r1.candidate.member_msg_ids == ("raw-1", "raw-2")
        assert r1.candidate.session_id == "sess-b"
        assert r1.candidate.msg_time == 1770000100

        # 前 400 字相同、尾部不同 → 命中负向缓存，不再二次调用 AI
        r2 = await engine.check_dedup(
            "校园摄影社春季招新面试通知",
            "群A",
            source="weflow",
            source_quote=long_prefix + "尾部乙222",
        )
        assert r2.is_duplicate is False
        assert len(ai_calls) == 1

    def test_add_to_cache_omit_preserves_and_explicit_replaces(self) -> None:
        engine = DedupEngine()
        engine.add_to_cache(
            "it-1",
            "原标题",
            source="weflow",
            source_quote="原正文",
            source_msg_id="raw-head",
            member_msg_ids=("raw-head", "raw-tail"),
            session_id="sess-1",
            msg_time=1770000100,
        )
        # 省略证据参数时保留已有值
        engine.add_to_cache("it-1", "新标题", source="weflow", source_quote="新正文")
        it = engine._cache[0]
        assert it.title == "新标题"
        assert it.source_msg_id == "raw-head"
        assert it.member_msg_ids == ("raw-head", "raw-tail")
        assert it.session_id == "sess-1"
        assert it.msg_time == 1770000100

        # 显式传入时按新值替换
        engine.add_to_cache(
            "it-1",
            "合并后标题",
            source="weflow",
            source_quote="合并正文",
            member_msg_ids=("raw-head", "raw-tail", "raw-3"),
            msg_time=1770000200,
        )
        assert it.member_msg_ids == ("raw-head", "raw-tail", "raw-3")
        assert it.msg_time == 1770000200

    async def test_burst_query_dedup_hit_and_verify_restore_preserve_members(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _init_temp_db(tmp_path, monkeypatch)
        try:
            # 先入库一张双成员连发卡（来自会话 B）
            m_b1 = InternalMessage(
                msg_id="b1",
                content="摄影社周六招新",
                sender_name="甲",
                sender_id="u1",
                session_id="sess-b",
                group_name="群B",
                timestamp=1770000100,
                source="weflow",
            )
            m_b2 = InternalMessage(
                msg_id="b2",
                content="体育馆门口集合",
                sender_name="甲",
                sender_id="u1",
                session_id="sess-b",
                group_name="群B",
                timestamp=1770000110,
                source="weflow",
            )
            item_id, inserted_new = await core_db.insert_item_with_burst_markers(
                dedup_engine_mod.build_item_input(
                    m_b1,
                    ClassifyResult(msg_index=0, category="活动通知", summary="摄影社招新"),
                    "摄影社招新",
                ),
                [("weflow", "b1", m_b1.content), ("weflow", "b2", m_b2.content)],
                burst_id="burst-b",
            )
            assert inserted_new is True

            engine = DedupEngine()
            await engine.ensure_cache()
            assert engine._cache[0].source_msg_id == "b1"
            assert engine._cache[0].member_msg_ids == ("b1", "b2")
            assert engine._cache[0].session_id == "sess-b"
            assert engine._cache[0].msg_time == 1770000100

            # 模拟忽略(-1)删缓存 → 恢复(0)由 _resync_dedup_cache 重建缓存条：成员与会话证据不丢
            engine.remove_items([item_id])
            assert engine._cache == []

            async def _noop_pub(_e: str, _p: Any) -> None:
                return None

            pctx = PluginContext(
                config=config,
                publish_event=_noop_pub,
                subscribe_event=lambda _e, _h: None,
                register_source=lambda _r: None,
                register_stage=lambda _s: None,
                dedup=engine,
            )
            monkeypatch.setattr(routes_items, "_stage_context", lambda: pctx)
            await routes_items._resync_dedup_cache([item_id], verified=0)
            assert len(engine._cache) == 1
            assert engine._cache[0].member_msg_ids == ("b1", "b2")
            assert engine._cache[0].session_id == "sess-b"

            # 多成员连发 query（来自会话 A）命中原文短路判重（无 InsertedRow）：
            # DedupCheck 仍保留全部 query_member_msg_ids，recorder 保持 legacy case ID
            q1 = InternalMessage(
                msg_id="a1",
                content="摄影社周六招新",
                sender_name="乙",
                sender_id="u2",
                session_id="sess-a",
                group_name="群A",
                timestamp=1770000500,
                source="weflow",
            )
            q2 = InternalMessage(
                msg_id="a2",
                content="体育馆门口集合",
                sender_name="乙",
                sender_id="u2",
                session_id="sess-a",
                group_name="群A",
                timestamp=1770000510,
                source="weflow",
            )
            unit = BurstUnit(
                unit_id="burst-a",
                head_msg=q1,
                member_msgs=(q1, q2),
                member_indexes=(0, 1),
                merged_content="摄影社周六招新",
                merged_image_urls=(),
                is_pure_image_only=False,
                classify_msg=q1,
            )
            bctx = BatchContext(
                messages=[q1, q2],
                client=None,  # type: ignore[arg-type]
                classify_units=[unit],
                rows=[
                    (
                        q1,
                        ClassifyResult(msg_index=0, category="活动通知", summary="摄影社招新"),
                        "摄影社招新",
                        None,
                    )
                ],
            )
            plugin = DedupPlugin()
            plugin._engine = engine
            await plugin.run(bctx, pctx)
            assert bctx.inserted == []
            assert bctx.dupes == 1
            assert len(bctx.dedup_checks) == 1
            dcheck = bctx.dedup_checks[0]
            assert dcheck.is_duplicate is True
            assert dcheck.query_member_msg_ids == ("a1", "a2")

            dcase = bench_recorder.build_dedup_case(dcheck)
            assert dcase is not None
            assert dcase["id"] == bench_store.stable_case_id("dedup", [item_id, "a1"])
            assert dcase["source_kind"] == "real"
            assert dcase["items"][0]["source_msg_id"] == "b1"
            assert dcase["items"][0]["member_msg_ids"] == ["b1", "b2"]
            assert dcase["items"][0]["session_id"] == "sess-b"
            assert dcase["items"][0]["timestamp"] == 1770000100
            assert dcase["query"]["member_msg_ids"] == ["a1", "a2"]
            assert dcase["query"]["burst_msg_ids"] == ["a1", "a2"]
        finally:
            await _teardown_temp_db(monkeypatch)

    @pytest.mark.parametrize("defer_title", [True, False], ids=["deferred", "no-title-job"])
    async def test_merge_three_cards_and_after_run_preserves_members_and_latest_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defer_title: bool
    ) -> None:
        await _init_temp_db(tmp_path, monkeypatch)
        try:
            merge_plugin_mod = importlib.import_module("briefdesk.plugins.merge.plugin")
            settings = Settings.model_construct(
                db_path=config.db_path,
                merge_window_minutes=30,
                ai_gen_model="stub-gen" if defer_title else "",
            )
            monkeypatch.setattr(merge_plugin_mod, "config", settings)
            monkeypatch.setattr(dedup_engine_mod, "config", settings)
            vector = [1.0, 0.0]
            embed_calls: list[tuple[bool, list[str]]] = []

            async def fake_embed(texts: list[str]) -> list[list[float]]:
                embed_calls.append((core_db.storage_lock.locked(), texts))
                return [vector]

            # 预热和锁外补嵌走同一供应商；不手工置位引擎的向量就绪标志。
            provider = SimpleNamespace(
                is_embedding_enabled=lambda: True,
                embed_model_name=lambda: "stub-embed",
                embed_texts=fake_embed,
            )
            monkeypatch.setattr(ai_ports, "_ai", provider)
            engine = DedupEngine()
            await engine.ensure_cache()

            async def _noop_pub(_e: str, _p: Any) -> None:
                return None

            pctx = PluginContext(
                config=settings,
                publish_event=_noop_pub,
                subscribe_event=lambda _e, _h: None,
                register_source=lambda _r: None,
                register_stage=lambda _s: None,
                dedup=engine,
            )

            msgs = [
                InternalMessage(
                    msg_id=f"m{i}",
                    content=f"笔记本团购片段{i}",
                    sender_name="孙悦",
                    sender_id="u1",
                    session_id="sess-m",
                    group_name="拼单群",
                    timestamp=1770000000 + i * 60,
                    source="weflow",
                )
                for i in (1, 2, 3)
            ]
            inserted_rows: list[InsertedRow] = []
            for idx, m in enumerate(msgs):
                res = ClassifyResult(
                    msg_index=idx,
                    category="交易",
                    summary=f"团购{idx + 1}",
                    key_info=f"关键词{idx + 1}",
                )
                iid = await core_db.insert_item_with_marker(
                    dedup_engine_mod.build_item_input(m, res, res.summary),
                    m.source,
                    m.msg_id,
                    m.content,
                )
                engine.add_to_cache(
                    iid,
                    res.summary,
                    source=m.source,
                    source_quote=m.content,
                    source_msg_id=m.msg_id,
                    member_msg_ids=(m.msg_id,),
                    session_id=m.session_id,
                    msg_time=m.timestamp,
                )
                inserted_rows.append(
                    InsertedRow(
                        item_id=iid,
                        msg=m,
                        result=res,
                        title=res.summary,
                        member_msg_ids=(m.msg_id,),
                    )
                )

            judge_calls: list[tuple[bool | None, int | None]] = []

            async def fake_judge_merge(
                *_args: Any,
                same_sender: bool | None = None,
                delta_seconds: int | None = None,
                **_kwargs: Any,
            ) -> bool:
                judge_calls.append((same_sender, delta_seconds))
                return True

            final_title = "笔记本团购完整标题"
            title_calls: list[tuple[bool, str]] = []

            async def fake_title(old: str, key: str, quote: str, *, source: str) -> str:
                title_calls.append((core_db.storage_lock.locked(), quote))
                return final_title

            monkeypatch.setattr(merge_plugin_mod, "judge_merge", fake_judge_merge)
            monkeypatch.setattr(merge_plugin_mod, "summarize_title", fake_title)

            bctx = BatchContext(
                messages=msgs,
                client=None,  # type: ignore[arg-type]
                inserted=inserted_rows,
            )
            merge_plugin = MergePlugin()
            async with core_db.storage_lock:
                await merge_plugin.run(bctx, pctx)
            head_id = inserted_rows[0].item_id
            quote = "\n".join(m.content for m in msgs)
            assert [job.item_id for job in bctx.title_rewrite_queue] == (
                [head_id] if defer_title else []
            )
            assert [entry[0] for entry in bctx.reembed_queue] == [head_id]
            assert embed_calls == []
            if defer_title:
                assert title_calls == []
            await merge_plugin.after_run(bctx, pctx)

            if defer_title:
                assert title_calls == [(False, quote)]
            else:
                first_quote = f"{msgs[0].content}\n{msgs[1].content}"
                assert title_calls == [(True, first_quote), (True, quote)]
            expected_text = dedup_engine_mod._embedding_text(final_title, quote)
            assert embed_calls == [(False, [expected_text])]
            assert bctx.merged == 2
            assert all(same is True for same, _d in judge_calls)
            assert all(d is not None and d > 0 for _s, d in judge_calls)
            assert judge_calls == [(True, 60), (True, 120)]
            # MergeCheck 落盘实测元特征
            assert len(bctx.merge_checks) == 2
            assert bctx.merge_checks[0].same_sender is True
            assert bctx.merge_checks[0].delta_seconds == 60
            assert bctx.merge_checks[1].same_sender is True
            assert bctx.merge_checks[1].delta_seconds == 120
            # 最终存活卡在缓存中保留全部 3 条成员与会话证据
            assert len(engine._cache) == 1
            survivor = engine._cache[0]
            assert survivor.id == head_id
            assert survivor.title == final_title
            assert survivor.source_quote == quote
            assert survivor.embedding == vector
            assert survivor.source_msg_id == "m1"
            assert set(survivor.member_msg_ids) == {"m1", "m2", "m3"}
            assert survivor.session_id == "sess-m"
            assert survivor.msg_time == 1770000060
            await self._check_merged_candidate(engine, pctx, head_id, monkeypatch)
        finally:
            await _teardown_temp_db(monkeypatch)

    @staticmethod
    async def _check_merged_candidate(
        engine: DedupEngine, pctx: PluginContext, head_id: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 原文不同、标题无重叠，只有补嵌成功才会召回存活卡。由去重阶段产生真实观察记录。
        query = InternalMessage(
            msg_id="query",
            content="这批文具可以一起下单了",
            sender_name="乙",
            sender_id="other",
            session_id="sess-query",
            group_name="文具群",
            timestamp=1770000500,
            source="weflow",
        )
        res = ClassifyResult(msg_index=0, category="交易", summary="文具集采")
        batch = BatchContext(
            messages=[query],
            client=None,  # type: ignore[arg-type]
            rows=[(query, res, res.summary, [1.0, 0.0])],
        )
        judge = AsyncMock(return_value=True)
        monkeypatch.setattr(engine, "_ask_ai", judge)
        dedup = DedupPlugin()
        dedup._engine = engine
        async with core_db.storage_lock:
            await dedup.run(batch, pctx)
        judge.assert_awaited_once_with(engine._cache[0], res.summary, query.content)
        assert batch.dupes == 1 and not batch.inserted
        (check,) = batch.dedup_checks
        assert check.is_duplicate is True
        candidate = check.candidate
        assert candidate is not None
        assert candidate.item_id == head_id
        assert candidate.title == "笔记本团购完整标题"
        assert candidate.source_msg_id == "m1"
        assert candidate.member_msg_ids == ("m1", "m2", "m3")
        assert candidate.session_id == "sess-m"
        assert candidate.msg_time == 1770000060

        case = bench_recorder.build_dedup_case(check)
        assert case is not None
        assert case["id"] == bench_store.stable_case_id("dedup", [head_id, "query"])
        assert case["expected"] == {"same": True}
        (item,) = case["items"]
        assert item["msg_id"] == head_id
        assert item["title"] == candidate.title
        assert item["source_msg_id"] == "m1"
        assert item["member_msg_ids"] == ["m1", "m2", "m3"]
        assert item["session_id"] == "sess-m"
        assert item["timestamp"] == 1770000060
        assert case["query"]["source_msg_id"] == "query"
        assert case["query"]["member_msg_ids"] == ["query"]
        assert case["query"]["session_id"] == "sess-query"
        assert case["query"]["timestamp"] == 1770000500


class TestBenchmarkPluginAfterRunAndRecorder:
    async def test_after_run_records_attach_and_context_msg_ids(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        bench_recorder.reset()
        bench_recorder.set_enabled(True)

        m1 = InternalMessage(
            msg_id="c1",
            content="明晚8点截止",
            sender_name="孙悦",
            sender_id="u1",
            session_id="sess-1",
            group_name="通知群",
            timestamp=1770000100,
            source="weflow",
        )
        m2 = InternalMessage(
            msg_id="c2",
            content="运费aa",
            sender_name="孙悦",
            sender_id="u1",
            session_id="sess-1",
            group_name="通知群",
            timestamp=1770000105,
            source="weflow",
        )
        unit = BurstUnit(
            unit_id="u-c1",
            head_msg=m1,
            member_msgs=(m1, m2),
            member_indexes=(0, 1),
            merged_content="明晚8点截止\n运费aa",
            merged_image_urls=(),
            is_pure_image_only=False,
            classify_msg=m1,
        )
        head_card = MergeCard(
            title="笔记本团购",
            desc="A6方格笔记本团购",
            sender_name="孙悦",
            session_id="sess-1",
            group_name="通知群",
            msg_time=1770000000,
            source="weflow",
            msg_id="h1",
            member_msg_ids=("h1", "h2"),
        )
        bctx = BatchContext(
            messages=[m1, m2],
            client=None,  # type: ignore[arg-type]
            classify_units=[unit],
            outcomes=ClassifyOutcome(results=[], failed=[], observations=[]),
            classify_checks=[
                ClassifyObservation(
                    msg_index=0,
                    outcome="include",
                    category="交易",
                    key="截团",
                    quote="明晚8点截止",
                    context_msg_ids=["ctx-0"],
                )
            ],
            attach_checks=[
                AttachCheck(
                    head=head_card,
                    candidate=m1,
                    attached=True,
                    judgment_known=True,
                    is_reply_to_head=True,
                ),
                AttachCheck(
                    head=head_card,
                    candidate=m2,
                    attached=False,
                    judgment_known=False,  # 未知判定不得导出
                ),
            ],
        )

        plugin = bench_plugin_mod.BenchmarkPlugin()
        assert plugin.priority == 100

        async def _noop_pub(_e: str, _p: Any) -> None:
            return None

        pctx = PluginContext(
            config=config,
            publish_event=_noop_pub,
            subscribe_event=lambda _e, _h: None,
            register_source=lambda _r: None,
            register_stage=lambda _s: None,
        )
        await plugin.run(bctx, pctx)
        await plugin.after_run(bctx, pctx)
        res = await bench_recorder.export_recorded()
        assert res["counts"]["classify"] == 1
        assert res["counts"]["attach"] == 1

        # 检查 classify 用例携带 session_id、全成员、session_cluster 与 source_kind="real"
        cls_file = paths.benchmark_cases_dir() / "classify.fromweb.json"
        cls_case = json.loads(cls_file.read_text(encoding="utf-8"))["cases"][0]
        assert cls_case["source_kind"] == "real"
        assert cls_case["session_cluster"]
        assert cls_case["messages"][0]["session_id"] == "sess-1"
        assert cls_case["messages"][0]["member_msg_ids"] == ["c1", "c2"]

        # 检查观察 JSONL 落盘 context_msg_ids 与 burst_msg_ids，不落正文
        obs_files = list((paths.user_data_dir() / "training").glob("classify_observations-*.jsonl"))
        assert len(obs_files) == 1
        obs_row = json.loads(obs_files[0].read_text(encoding="utf-8").splitlines()[0])
        assert obs_row["context_msg_ids"] == ["ctx-0"]
        assert obs_row["burst_msg_ids"] == ["c1", "c2"]
        assert "content" not in obs_row

        # 检查 attach 用例带 source_kind="real" 与头卡全成员
        att_file = paths.benchmark_cases_dir() / "attach.fromweb.json"
        att_case = json.loads(att_file.read_text(encoding="utf-8"))["cases"][0]
        assert att_case["source_kind"] == "real"
        assert att_case["head"]["member_msg_ids"] == ["h1", "h2"]
        assert att_case["expected"]["attach"] is True
        bench_recorder.reset()


class TestTrainingExportBoundaryRepairs:
    @staticmethod
    def case(feature: str, **updates: Any) -> dict[str, Any]:
        msg = {"msg_id": "head", "content": "校园摄影社招新通知", "session_id": "session", "timestamp": 1770000000}
        other = {**msg, "msg_id": "query", "content": "周五五点集合"}
        base: dict[str, Any] = {"id": "sample", "origin": "cards", "source_kind": "real", "batch_fingerprint": "abcdefabcdefabcd"}
        if feature == "classify":
            base.update(messages=[msg], expected=[{"index": 0, "category": "活动通知"}])
        elif feature == "dedup":
            base.update(items=[msg], query=other, expected={"same": False})
        elif feature == "merge":
            base.update(head=msg, tail=other, expected={"merge": False})
        else:
            base.update(head=msg, candidate=other, expected={"attach": False})
        return {**base, **updates}

    @staticmethod
    def write_cases(directory: Path, filename: str, feature: str, cases: list[dict[str, Any]]) -> None:
        directory.mkdir(exist_ok=True)
        (directory / filename).write_text(json.dumps({"feature": feature, "cases": cases}, ensure_ascii=False), encoding="utf-8")

    @pytest.mark.parametrize("feature", ["dedup", "attach"])
    @pytest.mark.parametrize("fmt", ["sft", "canonical"])
    @pytest.mark.parametrize("ambiguous", [False, True])
    def test_all_candidate_entities_are_scrubbed_before_title_fallback(
        self, feature: str, fmt: str, ambiguous: bool, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import TrainingSanitizer, load_cases

        case = self.case(feature)
        token = "".join(chr(65 + index % 26) for index in range(64))
        query = case["query" if feature == "dedup" else "candidate"]
        query.update(content="文" * 40 + token + " 请找虚构姓名和虚构群名", title="@虚构姓名", reply_quote="虚构姓名来自虚构群名")
        entity = {"msg_id": "pool-only", "content": "另一张候选", "sender_name": "虚构姓名", "sender_id": "person-a", "group_name": "虚构群名", "session_id": "session"}
        primary = case["items"][0] if feature == "dedup" else case["head"]
        primary["content"] = "文" * 40 + token + " 虚构姓名"
        if feature == "dedup":
            case["items"].append(entity)
            if ambiguous:
                case["items"].append({**entity, "msg_id": "third", "sender_id": "person-b"})
        else:
            case["candidate_pool"] = [entity]
            if ambiguous:
                case["candidate_pool"].append({**entity, "msg_id": "third", "sender_id": "person-b"})
        self.write_cases(tmp_path, feature + ".json", feature, [case])
        records, counts, skipped, trusted = judge_export.build_records(load_cases([tmp_path]), fmt=fmt, sanitizer=TrainingSanitizer(registry_dir=tmp_path / "pseudonym"))
        assert counts[feature] == 1
        assert skipped.get("multi_item_positive_ambiguous", 0) == 0
        serialized = json.dumps(records, ensure_ascii=False)
        assert "虚构姓名" not in serialized and "虚构群名" not in serialized
        assert token[:10] not in serialized
        assert "[TOKEN]" in serialized
        if ambiguous:
            assert "[PERSON]" in serialized
        from scripts.export_training_common import assert_no_pii

        assert_no_pii(records, trusted=trusted)

    @pytest.mark.parametrize("feature", ["dedup", "merge", "attach"])
    @pytest.mark.parametrize("fmt", ["canonical", "sft"])
    def test_judge_long_content_is_scrubbed_in_full_before_sft_clipping(
        self, feature: str, fmt: str, tmp_path: Path
    ) -> None:
        case = self.case(feature)
        first = case["items"][0] if feature == "dedup" else case["head"]
        second = case[{"dedup": "query", "merge": "tail", "attach": "candidate"}[feature]]
        # 首个长串跨过原文截断线；替换后「界内字」恰好占满前 400 字，尾标仍在界外。
        for msg, side in ((first, "甲"), (second, "乙")):
            msg["content"] = side * 390 + ascii_letters + f"界内字{side}侧尾标" + ascii_letters
        cases = tmp_path / "cases"
        self.write_cases(cases, feature + ".json", feature, [case])
        out = tmp_path / f"{fmt}.jsonl"
        assert judge_export.main([
            "--cases-dir", str(cases), "--format", fmt, "--out", str(out),
        ]) == 0
        text = out.read_text(encoding="utf-8")
        assert ascii_letters[:10] not in text
        record = json.loads(text)
        assert record["task"] == feature
        clean = [side * 390 + f"[TOKEN]界内字{side}侧尾标[TOKEN]" for side in ("甲", "乙")]
        if fmt == "canonical":
            keys = {
                "dedup": ("item_a", "item_b"), "merge": ("head", "tail"),
                "attach": ("head", "candidate"),
            }[feature]
            assert [record["input"][key]["content"] for key in keys] == clean
        else:
            lines = record["messages"][1]["content"].splitlines()
            assert [line for line in lines if line.startswith("内容：")] == [
                f"内容：{content[:400]}" for content in clean
            ]
            assert "侧尾标" not in text

    @pytest.mark.parametrize("feature", ["dedup", "merge", "attach"])
    async def test_judge_alias_prefix_is_not_replaced_twice(
        self, feature: str, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import (
            TrainingSanitizer,
            assert_no_pii,
            load_cases,
        )

        case = self.case(feature)
        first = case["items"][0] if feature == "dedup" else case["head"]
        second = case[{"dedup": "query", "merge": "tail", "attach": "candidate"}[feature]]
        first.update(
            sender_name="同学", sender_id="author-a", group_name="虚构群组",
            title="同学与虚构乙", content="虚构乙通知同学", key_info="同学",
        )
        second.update(
            sender_name="虚构乙", sender_id="author-b", group_name="虚构群组",
            content="同学回复虚构乙", reply_quote="虚构乙通知同学",
        )
        self.write_cases(tmp_path, feature + ".json", feature, [case])
        library = load_cases([tmp_path])
        registry = tmp_path / "pseudonym"
        # 独立实例查注册表真值；若直接用记录反推，元字段和正文一起被改坏也会通过。
        lookup = TrainingSanitizer(registry_dir=registry)
        a, b = [
            await lookup.sender_alias(
                source="bench", session_id="session",
                sender_id=msg["sender_id"], display_name=msg["sender_name"],
            )
            for msg in (first, second)
        ]
        group = await lookup.group_alias(source="bench", session_id="session", display_name="虚构群组")
        assert a != b and a.startswith("同学") and b.startswith("同学")
        title, content, reply = f"{a}与{b}", f"{b}通知{a}", f"{a}回复{b}"
        for fmt in ("sft", "canonical"):
            records, counts, skipped, trusted = await judge_export.build_records_async(
                library, fmt=fmt, sanitizer=TrainingSanitizer(registry_dir=registry)
            )
            assert counts[feature] == 1 and not skipped
            assert_no_pii(records, trusted=trusted)
            if fmt == "sft":
                lines = records[0]["messages"][1]["content"].splitlines()
                expected = [f"标题：{title}", f"内容：{content}"]
                if feature != "attach":
                    expected.append(f"标题：{reply}")  # 缺省标题从已净化正文派生
                expected.append(f"内容：{reply}")
                assert [line for line in lines if line.startswith(("标题：", "内容："))] == expected
                continue
            inputs = records[0]["input"]
            left = inputs["item_a" if feature == "dedup" else "head"]
            right = inputs[{"dedup": "item_b", "merge": "tail", "attach": "candidate"}[feature]]
            assert (left["sender_name"], right["sender_name"]) == (a, b)
            assert left["group_name"] == right["group_name"] == group
            assert (left["title"], left["content"], right["content"]) == (title, content, reply)
            if feature != "dedup":
                assert left["key_info"] == a
            if feature == "attach":
                assert right["reply_quote"] == content
            else:
                assert right["title"] == reply

    @pytest.mark.parametrize("feature", ["classify", "dedup", "merge", "attach"])
    @pytest.mark.parametrize("field,value,reason", [
        ("session_cluster", "普通会话簇", "unsafe_session_cluster"),
        ("parent_case_ids", ["普通父标识"], "unsafe_parent_case_id"),
        ("parent_fingerprints", ["plain-fingerprint"], "unsafe_parent_fingerprint"),
    ])
    async def test_explicit_invalid_provenance_rejects_entire_case(
        self, feature: str, field: str, value: Any, reason: str, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import TrainingSanitizer, load_cases

        self.write_cases(tmp_path, feature + ".json", feature, [self.case(feature, **{field: value})])
        library = load_cases([tmp_path])
        if feature == "classify":
            skipped: dict[str, int] = {}
            records, _, _ = await filter_export.build_case_records(library, TrainingSanitizer(pseudonymize_names=False), skipped)
        else:
            records, _, skipped, _ = judge_export.build_records(library)
        assert records == []
        assert skipped[reason] == 1

    @pytest.mark.parametrize("feature", ["classify", "attach"])
    @pytest.mark.parametrize("same_id", [False, True])
    def test_pending_candidates_do_not_occupy_training_dedup_keys(
        self, feature: str, same_id: bool, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import load_cases

        candidate = self.case(feature)
        valid = self.case(feature, id="sample" if same_id else "valid")
        self.write_cases(tmp_path, feature + ".candidates.json", feature, [candidate])
        library = load_cases([tmp_path], features=(feature,))
        assert library.total == 0
        assert library.skipped["pending_candidate_forbidden"] == 1
        valid["expected"] = [{"index": 0, "category": "活动通知"}] if feature == "classify" else {"attach": True}
        self.write_cases(tmp_path, feature + ".fromweb.json", feature, [valid])
        library = load_cases([tmp_path], features=(feature,))
        assert library.total == 1 and library.duplicates == 0
        assert library.cases[0].case.id == valid["id"]
        assert library.cases[0].source.path.name.endswith(".fromweb.json")
        assert library.skipped["pending_candidate_forbidden"] == 1

    @pytest.mark.parametrize("mode", ["observations", "both"])
    def test_observation_manual_and_conflicting_sources_never_relabel_or_hide_valid(
        self, mode: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        case = self.case("classify", origin="recorder")
        case["id"] = bench_store.stable_case_id("classify", ["head"])
        cases = tmp_path / "cases"
        self.write_cases(cases, "classify.json", "classify", [case])
        observation = {"source": "bench", "msg_id": "head", "case_id": case["id"], "batch_fingerprint": case["batch_fingerprint"], "outcome": "include", "category": "活动通知"}
        obs_dir = tmp_path / "observations"
        obs_dir.mkdir()
        rows = [{**observation, "origin": "manual"}, {**observation, "origin": "cards"}, {**observation, "source_kind": "synthetic"}, observation]
        (obs_dir / "classify_observations-20260101.jsonl").write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        database = tmp_path / "raw.sqlite"
        with sqlite3.connect(database) as conn:
            conn.execute("CREATE TABLE raw_messages (source,msg_id,content,sender_name,sender_id,session_id,group_name,timestamp)")
            conn.execute("INSERT INTO raw_messages VALUES ('bench','head','校园摄影社招新通知','虚构人','person','session','虚构群',1770000000)")
        output = tmp_path / "training.jsonl"
        assert filter_export.main(["--source", mode, "--cases-dir", str(cases), "--observations-dir", str(obs_dir), "--db-path", str(database), "--out", str(output)]) == 0
        records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        assert len(records) == 1 and records[0]["provenance"]["origin"] == "recorder"
        assert records[0]["provenance"]["source_kind"] == "real"
        manifest = json.loads(Path(str(output) + ".manifest.json").read_text(encoding="utf-8"))
        assert manifest["skipped"]["acceptance_case_forbidden"] == 1
        assert manifest["skipped"]["invalid_observation_source"] == 2
        assert "acceptance_case_forbidden 1" in capsys.readouterr().out

    def test_missing_default_source_keeps_audit_and_all_evidence_identical(self) -> None:
        from briefdesk.plugins.benchmark.schema import (
            canonical_case_digest,
            extract_case_evidence,
        )

        implicit = self.case("attach")
        explicit = self.case("attach")
        explicit["head"]["source"] = "bench"
        explicit["candidate"]["source"] = "bench"
        assert canonical_case_digest("attach", implicit) == canonical_case_digest("attach", explicit)
        assert extract_case_evidence("attach", implicit) == extract_case_evidence("attach", explicit)
        other = self.case("classify", id="evaluation", batch_fingerprint="dcbaabcdefabcdef")
        other["messages"][0]["msg_id"] = "independent"
        ev = extract_case_evidence("attach", explicit)
        training = eval_denom.TrainingEvidence(session_keys=set(ev.session_keys))
        assert eval_denom.check_disjoint([{**other, "feature": "classify"}], set(), training_evidence=training)
        other["messages"][0]["source"] = ""
        assert not eval_denom.check_disjoint([{**other, "feature": "classify"}], set(), training_evidence=training)

    @pytest.mark.parametrize("feature", ["classify", "attach"])
    @pytest.mark.parametrize("parent_field", ["parent_case_ids", "parent_fingerprints"])
    def test_manifest_alone_retains_parent_lineage_conflict(
        self, feature: str, parent_field: str, tmp_path: Path
    ) -> None:
        parent = "parent-sample" if parent_field == "parent_case_ids" else "abcdabcdabcdabcd"
        case = self.case(feature, **{parent_field: [parent]})
        cases = tmp_path / "cases"
        self.write_cases(cases, feature + ".json", feature, [case])
        output = tmp_path / "training.jsonl"
        args = ["--cases-dir", str(cases), "--out", str(output)]
        if feature == "classify":
            args.extend(["--source", "cases"])
        assert (filter_export.main(args) if feature == "classify" else judge_export.main(args)) == 0
        manifest_path = Path(str(output) + ".manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest[parent_field] == [parent]
        training = eval_denom.load_training_manifest(manifest_path)
        assert training.incomplete_manifests == 0
        independent = self.case("classify", id="independent", batch_fingerprint="dcbaabcdefabcdef")
        independent["messages"][0].update(msg_id="another", session_id="another-session")
        independent["id" if parent_field == "parent_case_ids" else "batch_fingerprint"] = parent
        assert eval_denom.check_disjoint([{**independent, "feature": "classify"}], set(), training_evidence=training)

    def test_masking_policy_is_independent_of_evidence_version(self, tmp_path: Path) -> None:
        cases = tmp_path / "cases"
        self.write_cases(cases, "attach.json", "attach", [self.case("attach")])
        output = tmp_path / "training.jsonl"
        assert judge_export.main(["--cases-dir", str(cases), "--out", str(output)]) == 0
        path = tmp_path / "training.jsonl.manifest.json"
        current = json.loads(path.read_bytes())
        assert current["masking_policy_version"] == "training-export-v2"
        evidence = eval_denom.load_training_manifest(path)
        assert evidence.incomplete_manifests == 0
        # 旧策略的证据仍可核对，但只读核对不升级脱敏承诺；新策略也不能补足旧证据。
        legacy = {**current, "masking_policy_version": "training-export-v1"}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        assert eval_denom.load_training_manifest(path) == evidence
        assert json.loads(path.read_bytes()) == legacy
        del current["evidence_version"]
        path.write_text(json.dumps(current), encoding="utf-8")
        assert eval_denom.load_training_manifest(path).incomplete_manifests == 1

    @pytest.mark.parametrize("bad", ["not-an-array", [42], None])
    def test_manifest_bad_dimension_is_rejected_and_old_manifest_degrades(self, bad: Any, tmp_path: Path) -> None:
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps({"case_ids": ["okay"], "session_keys": bad}), encoding="utf-8")
        with pytest.raises(TypeError, match="session_keys"):
            eval_denom.load_training_manifest(path)
        path.write_text('{"case_ids":["okay"]}', encoding="utf-8")
        assert eval_denom.load_training_manifest(path).incomplete_manifests == 1


class TestManualReviewBoundaryRepairs:
    @staticmethod
    def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        cases = tmp_path / "cases"
        cases.mkdir()
        manual = tmp_path / "manual"
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path)
        return cases, manual

    @pytest.mark.parametrize("explicit", [True, False])
    def test_wrong_feature_is_rejected_before_any_audit_write(self, explicit: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cases, manual = self.setup(tmp_path, monkeypatch)
        case = TestTrainingExportBoundaryRepairs.case("classify")
        path = cases / ("replay.candidates.json" if explicit else "classify.candidates.json")
        path.write_text(json.dumps({"feature": "classify" if explicit else "dedup", "cases": [case]}), encoding="utf-8")
        ids = tmp_path / "ids.txt"
        ids.write_text("sample", encoding="utf-8")
        args = ["--manual-dir", str(manual), "--approve", str(ids)]
        args.extend(["--replay-candidates", str(path)] if explicit else ["--cases-dir", str(cases)])
        assert manual_tool.main(args) == 2
        assert not manual.exists()
        assert "expected" in json.loads(path.read_text(encoding="utf-8"))["cases"][0]

    def test_details_show_complete_replay_and_attach_truth_and_original_times(self) -> None:
        case = TestTrainingExportBoundaryRepairs.case("attach")
        case["head"].update(start="2026-04-01", end="2026-04-02", extra_times=[{"type": "end", "time": "2026-04-03", "label": "原截止"}])
        quote = "完整追加引文" * 15
        case["expected"] = {"attach": True, "expected_candidate_recalled": False, "expected_append_quote": quote, "expected_times": [{"type": "start", "time": "2026-04-05"}]}
        detail = manual_tool.render_case_detail("attach", case)
        assert quote in detail and '"expected_candidate_recalled": false' in detail
        assert all(value in detail for value in ("2026-04-01", "2026-04-02", "2026-04-03", "2026-04-05", "原截止"))
        replay = {"id": "replay", "messages": case["candidate_pool"] if "candidate_pool" in case else [case["candidate"]],
                  "expected_cards": [{"category": "虚构类别", "required_msg_ids": ["must"], "forbidden_msg_ids": ["never"], "keywords": ["关键"], "start": "2026-05-01", "end": "2026-05-02"}],
                  "expected_excluded_msg_ids": ["excluded"]}
        detail = manual_tool.render_case_detail("replay", replay)
        assert all(value in detail for value in ("虚构类别", "must", "never", "关键", "2026-05-01", "2026-05-02", "excluded"))

    @pytest.mark.parametrize("feature", ["classify", "attach"])
    def test_two_round_review_uses_source_digest_and_preserves_edits(
        self, feature: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import copy

        cases, manual = self.setup(tmp_path, monkeypatch)
        original = TestTrainingExportBoundaryRepairs.case(feature)
        TestTrainingExportBoundaryRepairs.write_cases(cases, feature + ".candidates.json", feature, [original])
        edited = copy.deepcopy(original)
        if feature == "classify":
            edited["expected"] = []
        else:
            edited["head"] = {**edited["head"], "msg_id": "new-head"}
            edited["id"] = bench_store.stable_case_id("attach", ["new-head", "query"])
            edited["parent_case_ids"] = [original["id"]]
            edited["expected"]["attach"] = True
        monkeypatch.setattr(manual_tool, "_prompt_edit_case", lambda *_args: edited)
        answers = iter(["e", "y"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
        assert manual_tool.main(args) == 0
        before = (manual / (feature + ".json")).read_bytes()

        def forbidden(_prompt: str = "") -> str:
            pytest.fail("未变源候选与已核定最终摘要应跳过，不应反复入队")

        monkeypatch.setattr("builtins.input", forbidden)
        assert manual_tool.main(args) == 0
        assert (manual / (feature + ".json")).read_bytes() == before
        answers = iter(["y"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        assert manual_tool.main([*args, "--include-approved"]) == 0
        assert (manual / (feature + ".json")).read_bytes() == before
        saved = json.loads(before)["cases"][0]
        assert saved["id"] == edited["id"] and saved["expected"] == manual_tool.build_manual_case(feature, edited)["expected"]
        original["note"] = "源候选发生变更"
        TestTrainingExportBoundaryRepairs.write_cases(cases, feature + ".candidates.json", feature, [original])
        answers = iter(["s"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        assert manual_tool.main(args) == 0
        assert (manual / (feature + ".json")).read_bytes() == before

    def test_edited_target_collision_is_rejected_without_changing_existing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cases, manual = self.setup(tmp_path, monkeypatch)
        source = TestTrainingExportBoundaryRepairs.case("attach")
        edited = TestTrainingExportBoundaryRepairs.case("attach", id="existing", expected={"attach": True}, parent_case_ids=[source["id"]])
        manual.mkdir()
        prior = manual_tool.build_manual_case("attach", TestTrainingExportBoundaryRepairs.case("attach", id="existing"))
        TestTrainingExportBoundaryRepairs.write_cases(manual, "attach.json", "attach", [prior])
        before = (manual / "attach.json").read_bytes()
        assert manual_tool._approve_entries([(source["id"], None)], candidates={source["id"]: ("attach", source)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False, edited_cases={source["id"]: edited}) == 1
        assert (manual / "attach.json").read_bytes() == before
        assert not (manual / "annotations.log").exists()

    def test_selected_actual_source_and_categories_drive_audit_and_rejection(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cases, manual = self.setup(tmp_path, monkeypatch)
        first = TestTrainingExportBoundaryRepairs.case("classify", id="first")
        second = TestTrainingExportBoundaryRepairs.case("classify", id="second")
        for filename, case, name in (("classify.fromweb.json", first, "类别甲"), ("classify.candidates.json", second, "类别乙")):
            (cases / filename).write_text(json.dumps({"feature": "classify", "categories": [{"name": name}], "cases": [case]}), encoding="utf-8")
        ids = tmp_path / "ids.txt"
        ids.write_text("second", encoding="utf-8")
        args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--approve", str(ids)]
        assert manual_tool.main(args) == 0
        audit = json.loads((manual / "annotations.log").read_text(encoding="utf-8").strip())
        assert audit["sources"] == ["classify.candidates.json"]
        assert json.loads((manual / "classify.json").read_text(encoding="utf-8"))["categories"] == [{"name": "类别乙"}]
        before = (manual / "annotations.log").read_bytes()
        ids.write_text("first\nsecond", encoding="utf-8")
        assert manual_tool.main(args) == 2
        assert (manual / "annotations.log").read_bytes() == before
        # 为交互拒绝统一类别配置；仅第二来源包含 second，拒绝记录必须绑定它。
        (cases / "classify.fromweb.json").write_text(json.dumps({"feature": "classify", "categories": [{"name": "类别乙"}], "cases": [first]}), encoding="utf-8")
        answers = iter(["s", "n", "51", "虚构备注"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        assert manual_tool.main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive", "--include-approved"]) == 0
        rejection = json.loads((manual / "rejections.jsonl").read_text(encoding="utf-8").strip())
        assert rejection["id"] == "second" and rejection["source"] == "classify.candidates.json"

    @pytest.mark.parametrize("link_kind", ["hard", "symbolic"])
    def test_implicit_replay_candidate_alias_is_protected_even_when_bad(self, link_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import os

        cases, manual = self.setup(tmp_path, monkeypatch)
        TestTrainingExportBoundaryRepairs.write_cases(cases, "classify.candidates.json", "classify", [TestTrainingExportBoundaryRepairs.case("classify")])
        target = tmp_path / "review.md"
        target.write_text("不可修改的虚构源内容", encoding="utf-8")
        try:
            if link_kind == "hard":
                os.link(target, cases / "replay.candidates.json")
            else:
                (cases / "replay.candidates.json").symlink_to(target)
        except OSError:
            pytest.skip("平台未授权创建符号链接")
        assert manual_tool.main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--review-sheet", str(target)]) == 2
        assert target.read_text(encoding="utf-8") == "不可修改的虚构源内容"

    def test_title_evidence_contains_both_heads_absorbed_members_and_day_buckets(self) -> None:
        from briefdesk.plugins.benchmark.schema import extract_case_evidence
        from briefdesk.types import MergeCheck, MergeTitleCheck

        head = MergeCard(title="头", desc="头正文", source="bench", msg_id="head", member_msg_ids=("head", "absorbed"), session_id="session", msg_time=1770000000)
        tail = MergeCard(title="尾", desc="尾正文", source="bench", msg_id="tail", member_msg_ids=("tail",), session_id="session", msg_time=1770000000 + 86400)
        case = bench_recorder.build_title_case(MergeCheck(same=True, head=head, tail=tail, title=MergeTitleCheck(old_title="旧", key_info="关键", quote="合并正文")))
        assert case is not None
        assert case["id"] == bench_store.stable_case_id("title", ["tail", "旧"])
        assert set(case["message"]["member_msg_ids"]) == {"head", "tail", "absorbed"}
        evidence = extract_case_evidence("title", case)
        assert len(evidence.session_clusters) == 2
        train = TestTrainingExportBoundaryRepairs.case("classify", id="training")
        train["messages"][0].update(msg_id="head", timestamp=head.msg_time)
        training_evidence = extract_case_evidence("classify", train)
        training = eval_denom.TrainingEvidence(message_keys=set(training_evidence.message_keys), session_clusters=set(training_evidence.session_clusters))
        violations = eval_denom.check_disjoint([{**case, "feature": "title"}], set(), training_evidence=training, cluster_granularity="day")
        assert violations and "message_key" in violations[0] and "session_cluster" in violations[0]


class TestReviewReapprovalAndCompleteness:
    @staticmethod
    def approved_changed_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
        import copy

        cases, manual = TestManualReviewBoundaryRepairs.setup(tmp_path, monkeypatch)
        source = TestTrainingExportBoundaryRepairs.case("attach")
        edited = copy.deepcopy(source)
        edited["head"]["msg_id"] = "corrected-head"
        edited["id"] = bench_store.stable_case_id("attach", ["corrected-head", "query"])
        edited["parent_case_ids"] = [source["id"]]
        edited["expected"]["attach"] = True
        TestTrainingExportBoundaryRepairs.write_cases(cases, "attach.candidates.json", "attach", [source])
        assert manual_tool._approve_entries([(source["id"], None)], candidates={source["id"]: ("attach", source)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False, edited_cases={source["id"]: edited}) == 0
        return cases, manual, source, edited

    @staticmethod
    def approved_inherited_head(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
        cases, manual = TestManualReviewBoundaryRepairs.setup(tmp_path, monkeypatch)
        source = TestTrainingExportBoundaryRepairs.case("attach", parent_case_ids=["earlier"])
        source["candidate_pool"] = [{**source["head"], "msg_id": "corrected-head"}]
        TestTrainingExportBoundaryRepairs.write_cases(cases, "attach.candidates.json", "attach", [source])
        answers = iter(["e", "0", "y", "", "", "", "", "y"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        assert manual_tool.main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]) == 0
        target = json.loads((manual / "attach.json").read_bytes())["cases"][0]
        assert target["id"] == bench_store.stable_case_id("attach", ["corrected-head", "query"])
        assert target["parent_case_ids"] == ["earlier", source["id"]]
        row = json.loads((manual / "annotations.log").read_bytes())
        assert row["original_ids"] == {target["id"]: source["id"]}
        assert row["source_digests"] == {target["id"]: manual_tool.case_content_digest(source)}
        return cases, manual, source, target

    @staticmethod
    def snapshot(directory: Path) -> dict[str, bytes]:
        return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    @pytest.mark.parametrize("route", ["interactive-y", "interactive-edit", "batch"])
    def test_reapproval_cannot_create_second_audited_final_id(
        self, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        import copy

        cases, manual, source, edited = self.approved_changed_head(tmp_path, monkeypatch)
        source["note"] = "源候选再次变化"
        TestTrainingExportBoundaryRepairs.write_cases(cases, "attach.candidates.json", "attach", [source])
        before = self.snapshot(manual)
        if route == "batch":
            other = TestTrainingExportBoundaryRepairs.case("attach", id="another-source")
            result = manual_tool._approve_entries([(other["id"], None), (source["id"], None)], candidates={source["id"]: ("attach", source), other["id"]: ("attach", other)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False)
        else:
            answers = iter(["y"] if route == "interactive-y" else ["e", "y"])
            monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
            if route == "interactive-edit":
                third = copy.deepcopy(source)
                third["head"]["msg_id"] = "third-head"
                third["id"] = bench_store.stable_case_id("attach", ["third-head", "query"])
                third["parent_case_ids"] = [source["id"]]
                monkeypatch.setattr(manual_tool, "_prompt_edit_case", lambda *_args: third)
            result = manual_tool.main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"])
        assert result == 1 and self.snapshot(manual) == before
        error = capsys.readouterr().err
        assert "不支持自动迁移" in error and edited["id"] in error
        if route == "interactive-edit":
            assert third["id"] in error
        cases_read, _, _ = eval_denom.collect_cases([manual])
        accepted, stats = eval_denom.acceptance_denominator_detailed(cases_read, verify_audit=True)
        assert [case["id"] for case in accepted] == [edited["id"]]
        assert stats["audit_digest_mismatch"] == 0

    @pytest.mark.parametrize("damage", ["blank", "leading", "trailing", "wrong-key", "wrong-parent"])
    @pytest.mark.parametrize("route", ["interactive", "batch"])
    def test_damaged_original_id_mapping_rejects_reapproval_without_second_truth(
        self, damage: str, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cases, manual, source, edited = self.approved_changed_head(tmp_path, monkeypatch)
        audit = json.loads((manual / "annotations.log").read_text(encoding="utf-8"))
        values = {"blank": " ", "leading": " " + source["id"], "trailing": source["id"] + " ", "wrong-parent": "unrelated-source"}
        audit["original_ids"] = {"not-a-final-id": source["id"]} if damage == "wrong-key" else {edited["id"]: values[damage]}
        (manual / "annotations.log").write_text(json.dumps(audit), encoding="utf-8")
        source["note"] = "新候选内容"
        TestTrainingExportBoundaryRepairs.write_cases(cases, "attach.candidates.json", "attach", [source])
        before = self.snapshot(manual)
        if route == "batch":
            result = manual_tool._approve_entries([(source["id"], None)], candidates={source["id"]: ("attach", source)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False)
        else:
            def forbidden(_prompt: str = "") -> str:
                pytest.fail("损坏的原始映射须在展示与审批前拒绝")

            monkeypatch.setattr("builtins.input", forbidden)
            result = manual_tool.main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"])
        assert result == 2 and self.snapshot(manual) == before
        collected, _, _ = eval_denom.collect_cases([manual])
        accepted, _ = eval_denom.acceptance_denominator_detailed(collected, verify_audit=True)
        assert [case["id"] for case in accepted] == [edited["id"]]

    def test_latest_valid_original_mapping_supersedes_damaged_older_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cases, manual, source, edited = self.approved_changed_head(tmp_path, monkeypatch)
        good = json.loads((manual / "annotations.log").read_text(encoding="utf-8"))
        bad = {**good, "original_ids": {edited["id"]: " "}}
        (manual / "annotations.log").write_text(json.dumps(bad) + "\n" + json.dumps(good) + "\n", encoding="utf-8")
        source["note"] = "源发生变化"
        before = self.snapshot(manual)
        assert manual_tool._approve_entries([(source["id"], None)], candidates={source["id"]: ("attach", source)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False) == 1
        assert self.snapshot(manual) == before

    def test_multiple_active_final_claims_for_one_source_are_not_automatically_chosen(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        import copy

        cases, manual, source, edited = self.approved_changed_head(tmp_path, monkeypatch)
        other = copy.deepcopy(edited)
        other["id"] = "another-final"
        payload = json.loads((manual / "attach.json").read_text(encoding="utf-8"))
        final_other = manual_tool.build_manual_case("attach", other)
        payload["cases"].append(final_other)
        (manual / "attach.json").write_text(json.dumps(payload), encoding="utf-8")
        audit = json.loads((manual / "annotations.log").read_text(encoding="utf-8"))
        from briefdesk.plugins.benchmark.schema import canonical_case_digest

        duplicate = {
            **audit, "ids": [other["id"]], "case_features": {other["id"]: "attach"},
            "content_digests": {other["id"]: canonical_case_digest("attach", final_other)},
            "source_digests": {other["id"]: manual_tool.case_content_digest(source)},
            "source_kinds": {other["id"]: "real"}, "actions": {other["id"]: "edit_approve"},
            "original_ids": {other["id"]: source["id"]},
        }
        (manual / "annotations.log").write_text(json.dumps(audit) + "\n" + json.dumps(duplicate) + "\n", encoding="utf-8")
        before = self.snapshot(manual)
        assert manual_tool._approve_entries([(source["id"], None)], candidates={source["id"]: ("attach", source)}, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False, edited_cases={source["id"]: edited}) == 2
        assert self.snapshot(manual) == before
        assert "同一源存在多份有效最终核定记录" in capsys.readouterr().err
        collected, _, _ = eval_denom.collect_cases([manual])
        assert {case["id"] for case in collected} == {edited["id"], other["id"]}
        accepted, stats = eval_denom.acceptance_denominator_detailed(collected, verify_audit=True)
        assert accepted == [] and stats["lineage_conflicts"] == 2
        assert stats["audit_digest_mismatch"] == stats["unaudited_manual"] == 0
        assert eval_denom.main(["--cases-dir", str(manual), "--acceptance-only"]) == 2
        assert "隔离 2 条" in capsys.readouterr().out

    @pytest.mark.parametrize("condition", ["valid", "tampered", "other-owner", "rollback", "bad-lineage"])
    def test_same_final_update_requires_matching_audit_unique_owner_and_atomic_write(
        self, condition: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ) -> None:
        cases, manual, source, edited = self.approved_changed_head(tmp_path, monkeypatch)
        candidates = {source["id"]: ("attach", source)}
        source["note"] = "新候选备注"
        edited["note"] = "重新核定备注"
        if condition == "tampered":
            payload = json.loads((manual / "attach.json").read_text(encoding="utf-8"))
            payload["cases"][0]["note"] = "未审计手改"
            (manual / "attach.json").write_text(json.dumps(payload), encoding="utf-8")
        if condition == "other-owner":
            source = {**source, "id": "another-origin"}
            candidates[source["id"]] = ("attach", source)
            edited["parent_case_ids"] = [source["id"]]
        if condition == "bad-lineage":
            audit = json.loads((manual / "annotations.log").read_text(encoding="utf-8"))
            audit["source_digests"] = {}
            (manual / "annotations.log").write_text(json.dumps(audit), encoding="utf-8")
        if condition == "rollback":
            original_replace = manual_tool.os.replace
            failures: list[str] = []

            def fail_once(src: Any, dst: Any) -> None:
                if Path(dst).name == "annotations.log" and not failures:
                    failures.append("audit")
                    raise OSError("虚构审计替换失败")
                original_replace(src, dst)

            monkeypatch.setattr(manual_tool.os, "replace", fail_once)
        before = self.snapshot(manual)
        result = manual_tool._approve_entries([(source["id"], None)], candidates=candidates, sources={}, ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False, edited_cases={source["id"]: edited})
        if condition == "valid":
            assert result == 0
            cases_read, _, _ = eval_denom.collect_cases([manual])
            accepted, _ = eval_denom.acceptance_denominator_detailed(cases_read, verify_audit=True)
            assert len(accepted) == 1 and accepted[0]["id"] == edited["id"]
            assert accepted[0]["note"] == "重新核定备注"
        else:
            assert result == (2 if condition in ("rollback", "bad-lineage") else 1)
            assert self.snapshot(manual) == before
            if condition == "other-owner":
                assert "最终核定目标由其它源占有" in capsys.readouterr().err

    @pytest.mark.parametrize("limited", [False, True])
    def test_interactive_categories_only_consider_actual_review_queue(
        self, limited: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cases, manual = TestManualReviewBoundaryRepairs.setup(tmp_path, monkeypatch)
        first = TestTrainingExportBoundaryRepairs.case("classify", id="first", source_kind="real" if limited else "synthetic")
        second = TestTrainingExportBoundaryRepairs.case("classify", id="second")
        for filename, case, category in (("classify.fromweb.json", first, "类别甲"), ("classify.candidates.json", second, "类别乙")):
            (cases / filename).write_text(json.dumps({"feature": "classify", "categories": [{"name": category}], "cases": [case]}), encoding="utf-8")
        answers = iter(["y"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
        if limited:
            args.extend(["--limit", "1"])
        assert manual_tool.main(args) == 0
        saved = json.loads((manual / "classify.json").read_text(encoding="utf-8"))
        assert saved["cases"][0]["id"] == ("first" if limited else "second")
        assert saved["categories"] == [{"name": "类别甲" if limited else "类别乙"}]

    @pytest.mark.parametrize("feature,fmt", [("classify", "canonical"), ("dedup", "sft"), ("dedup", "canonical")])
    def test_incomplete_training_evidence_survives_jsonl_manifest_and_degrades_certification(
        self, feature: str, fmt: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        case = TestTrainingExportBoundaryRepairs.case(feature)
        if feature == "classify":
            case["messages"][0]["session_id"] = ""
        else:
            case["items"][0]["session_id"] = ""
        directory = tmp_path / "training-cases"
        TestTrainingExportBoundaryRepairs.write_cases(directory, feature + ".json", feature, [case])
        output = tmp_path / "training.jsonl"
        args = ["--cases-dir", str(directory), "--out", str(output)]
        assert (filter_export.main([*args, "--source", "cases"]) if feature == "classify" else judge_export.main([*args, "--format", fmt])) == 0
        row = json.loads(output.read_text(encoding="utf-8").strip())
        assert row["provenance"]["incomplete_evidence"] is True
        manifest_path = Path(str(output) + ".manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["incomplete_evidence_records"] == 1
        assert eval_denom.load_training_jsonl(output).incomplete_evidence_records == 1
        assert eval_denom.load_training_manifest(manifest_path).incomplete_evidence_records == 1
        evaluation = TestTrainingExportBoundaryRepairs.case("classify", id="evaluation", batch_fingerprint="dcbaabcdefabcdef")
        evaluation["messages"][0].update(msg_id="independent", session_id="different")
        eval_dir = tmp_path / "evaluation"
        TestTrainingExportBoundaryRepairs.write_cases(eval_dir, "classify.json", "classify", [evaluation])
        for option, path in (("--training-jsonl", output), ("--training-manifest", manifest_path)):
            capsys.readouterr()
            assert eval_denom.main(["--cases-dir", str(eval_dir), option, str(path)]) == 0
            text = capsys.readouterr().out
            assert "认证降级" in text and "全证据防泄漏互斥校验通过" not in text

    def test_legacy_single_cluster_does_not_claim_complete_cluster_array(self, tmp_path: Path) -> None:
        path = tmp_path / "legacy.jsonl"
        cluster = compute_session_cluster("bench", "session", 1770000000)
        path.write_text(json.dumps({"provenance": {"session_keys": [compute_session_key("bench", "session")], "session_cluster": cluster, "incomplete_evidence": False}}), encoding="utf-8")
        evidence = eval_denom.load_training_jsonl(path)
        assert evidence.session_clusters == {cluster}
        assert evidence.legacy_jsonl_missing_session_clusters == 1

    @pytest.mark.parametrize("value", ["1", -1, True])
    def test_manifest_completeness_counter_rejects_invalid_type_or_value(self, value: Any, tmp_path: Path) -> None:
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps({"incomplete_evidence_records": value}), encoding="utf-8")
        with pytest.raises(TypeError, match="incomplete_evidence_records"):
            eval_denom.load_training_manifest(path)

    def test_empty_dimensions_cannot_claim_complete_evidence_and_unknown_day_is_incomplete(self, tmp_path: Path) -> None:
        from briefdesk.plugins.benchmark.schema import extract_case_evidence

        path = tmp_path / "empty.jsonl"
        path.write_text(json.dumps({"provenance": {"incomplete_evidence": False, "evidence_keys": [], "session_keys": [], "session_clusters": []}}), encoding="utf-8")
        assert eval_denom.load_training_jsonl(path).incomplete_evidence_records == 1
        case = TestTrainingExportBoundaryRepairs.case("classify")
        case["messages"][0]["timestamp"] = 0
        assert extract_case_evidence("classify", case).incomplete_evidence is True

    @pytest.mark.parametrize("missing", ["message-id", "burst-members", "duplicate-members"])
    def test_each_message_and_declared_burst_require_their_own_evidence(
        self, missing: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        case = TestTrainingExportBoundaryRepairs.case("classify")
        primary = case["messages"][0]
        case["context"] = [{**primary, "msg_id": "context", "content": "正常前文证据"}]
        if missing == "message-id":
            primary["msg_id"] = ""
        else:
            primary["is_burst"] = True
            if missing == "duplicate-members":
                primary["member_msg_ids"] = ["head", "head"]
        directory = tmp_path / "training"
        TestTrainingExportBoundaryRepairs.write_cases(directory, "classify.json", "classify", [case])
        output = tmp_path / "training.jsonl"
        assert filter_export.main(["--source", "cases", "--cases-dir", str(directory), "--out", str(output)]) == 0
        record = json.loads(output.read_text(encoding="utf-8"))
        assert record["provenance"]["evidence_keys"] and record["provenance"]["incomplete_evidence"] is True
        manifest = Path(str(output) + ".manifest.json")
        assert json.loads(manifest.read_text(encoding="utf-8"))["incomplete_evidence_records"] == 1
        evaluation = TestTrainingExportBoundaryRepairs.case("classify", id="evaluation", batch_fingerprint="dcbaabcdefabcdef")
        evaluation["messages"][0].update(msg_id="independent", session_id="independent")
        eval_dir = tmp_path / "evaluation"
        TestTrainingExportBoundaryRepairs.write_cases(eval_dir, "classify.json", "classify", [evaluation])
        for option, path in (("--training-jsonl", output), ("--training-manifest", manifest)):
            capsys.readouterr()
            assert eval_denom.main(["--cases-dir", str(eval_dir), option, str(path)]) == 0
            text = capsys.readouterr().out
            assert "认证降级" in text and "全证据防泄漏互斥校验通过" not in text

    @pytest.mark.parametrize("fmt", ["sft", "canonical"])
    async def test_default_programmatic_judge_builders_use_nonpersistent_neutral_names(
        self, fmt: str, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import assert_no_pii, load_cases

        case = TestTrainingExportBoundaryRepairs.case("dedup")
        for message in (*case["items"], case["query"]):
            message.update(sender_name="虚构姓名", sender_id="person", group_name="虚构群名", content="@虚构姓名，请到虚构群名集合")
        TestTrainingExportBoundaryRepairs.write_cases(tmp_path, "dedup.json", "dedup", [case])
        library = load_cases([tmp_path])
        sync_records, _, _, trusted = judge_export.build_records(library, fmt=fmt)
        async_records, _, _, _ = await judge_export.build_records_async(library, fmt=fmt)
        assert sync_records == async_records
        text = json.dumps(sync_records, ensure_ascii=False)
        assert "虚构姓名" not in text and "虚构群名" not in text
        assert "[PERSON]" in text and "[GROUP]" in text
        assert_no_pii(sync_records, trusted=trusted)
        assert [path.name for path in tmp_path.iterdir()] == ["dedup.json"]

    @pytest.mark.parametrize("mixed", [False, True])
    @pytest.mark.parametrize("mode", ["observations", "both"])
    def test_source_rejection_counts_survive_early_exit_and_empty_case_library(
        self, mixed: bool, mode: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cases = tmp_path / "cases"
        manual = TestTrainingExportBoundaryRepairs.case("classify", origin="manual")
        TestTrainingExportBoundaryRepairs.write_cases(cases, "classify.json", "classify", [manual])
        observation = {"source": "bench", "msg_id": "head", "case_id": bench_store.stable_case_id("classify", ["head"]), "batch_fingerprint": "abcdefabcdefabcd", "outcome": "include", "origin": "manual", "category": "活动通知"}
        rows = [observation]
        if mixed:
            rows.append({**observation, "origin": "recorder"})
        obs = tmp_path / "observations"
        obs.mkdir()
        (obs / "classify_observations-20260101.jsonl").write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
        database = tmp_path / "raw.sqlite"
        if mixed:
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE raw_messages (source,msg_id,content,sender_name,sender_id,session_id,group_name,timestamp)")
                conn.execute("INSERT INTO raw_messages VALUES ('bench','head','校园摄影社招新通知','','person','session','',1770000000)")
        output = tmp_path / "training.jsonl"
        assert filter_export.main(["--source", mode, "--cases-dir", str(cases), "--observations-dir", str(obs), "--db-path", str(database), "--out", str(output)]) == (0 if mixed else 2)
        rejected = 2 if mode == "both" else 1
        assert f"acceptance_case_forbidden {rejected}" in capsys.readouterr().out
        if mixed:
            manifest = json.loads(Path(str(output) + ".manifest.json").read_text(encoding="utf-8"))
            assert manifest["skipped"]["acceptance_case_forbidden"] == rejected
        else:
            assert not output.exists() and not database.exists()


class TestTrainingExportV2AndAntiLeakage:
    def test_manual_origin_forbidden_across_filter_and_judge_formats(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        cases_dir = tmp_path / "manual-cases"
        cases_dir.mkdir()
        (cases_dir / "classify.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": bench_store.stable_case_id("classify", ["m1"]),
                            "origin": "manual",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "messages": [{"msg_id": "m1", "content": "活动通知"}],
                            "expected": [{"index": 0, "category": "活动通知"}],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (cases_dir / "attach.json").write_text(
            json.dumps(
                {
                    "feature": "attach",
                    "cases": [
                        {
                            "id": bench_store.stable_case_id("attach", ["h1", "c1"]),
                            "origin": "manual",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "head": {"msg_id": "h1", "content": "团购"},
                            "candidate": {"msg_id": "c1", "content": "运费aa"},
                            "expected": {"attach": True},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # 三条导出路径均硬拒黄金 manual（返回 2 且不写文件）
        out_f = tmp_path / "out_f"
        assert (
            filter_export.main(
                ["--out", str(out_f), "--cases-dir", str(cases_dir), "--source", "cases"]
            )
            == 2
        )
        assert not (out_f / "filter_training.jsonl").exists()

        for fmt in ("sft", "canonical"):
            out_j = tmp_path / f"out_j_{fmt}"
            assert (
                judge_export.main(
                    ["--out", str(out_j), "--cases-dir", str(cases_dir), "--format", fmt]
                )
                == 2
            )
            assert not (out_j / "judge_training.jsonl").exists()

    def test_case_name_alignment_and_ambiguous_person_placeholder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        # 1) classify: 主消息有 sender_id，context 无 sender_id 但同名 → 应共享同一假名，且正文 @姓名 替换一致
        cls_id = bench_store.stable_case_id(
            "classify",
            bench_store.classify_case_identity(
                [{"msg_id": "m2"}], [{"msg_id": "m1"}]
            ),
        )
        (cases_dir / "classify.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": cls_id,
                            "origin": "cards",
                            "source_kind": "real",
                            "mode": "ctx_rescue",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "context": [
                                {
                                    "msg_id": "m1",
                                    "content": "请问素拓表去哪交？",
                                    "sender_name": "王小明",
                                    "sender_id": "",
                                    "session_id": "s1",
                                    "group_name": "年级通知群",
                                    "timestamp": 1770000100,
                                    "source": "weflow",
                                }
                            ],
                            "messages": [
                                {
                                    "msg_id": "m2",
                                    "content": "@王小明 周五前去二食堂门口扫表，年级通知群已发",
                                    "sender_name": "王小明",
                                    "sender_id": "u-ming",
                                    "session_id": "s1",
                                    "group_name": "年级通知群",
                                    "timestamp": 1770000130,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [{"index": 0, "category": "活动通知"}],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_f = tmp_path / "out_f"
        rc = filter_export.main(
            ["--out", str(out_f), "--cases-dir", str(cases_dir), "--source", "cases"]
        )
        assert rc == 0
        rec = json.loads((out_f / "filter_training.jsonl").read_text(encoding="utf-8"))
        assert rec["schema"] == "filter-record-v2"
        assert rec["input"]["mode"] == "ctx_rescue"
        main_alias = rec["input"]["sender_name"]
        ctx_alias = rec["input"]["context"][0]["sender_name"]
        assert main_alias == ctx_alias
        assert "王小明" not in rec["input"]["content"]
        assert "年级通知群" not in rec["input"]["content"]
        assert f"@{main_alias}" in rec["input"]["content"]

        # 2) attach canonical: 同名不同 sender_id（歧义）→ 元字段分开、正文与 reply_quote 替换成 [PERSON] 零残留真实姓名
        att_id = bench_store.stable_case_id("attach", ["h1", "c1"])
        (cases_dir / "attach.json").write_text(
            json.dumps(
                {
                    "feature": "attach",
                    "cases": [
                        {
                            "id": att_id,
                            "origin": "recorder",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "head": {
                                "msg_id": "h1",
                                "content": "出二手教材，联系陈大伟",
                                "sender_name": "陈大伟",
                                "sender_id": "uid-1",
                                "session_id": "s2",
                                "group_name": "交易群",
                                "timestamp": 1770000100,
                                "source": "weflow",
                            },
                            "candidate": {
                                "msg_id": "c1",
                                "content": "@陈大伟 补价格50元",
                                "sender_name": "陈大伟",
                                "sender_id": "uid-2",
                                "session_id": "s2",
                                "group_name": "交易群",
                                "timestamp": 1770000200,
                                "source": "weflow",
                                "reply_quote": "陈大伟发出的教材帖",
                            },
                            "expected": {"attach": True},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_j = tmp_path / "out_j"
        rc_j = judge_export.main(
            [
                "--out",
                str(out_j),
                "--cases-dir",
                str(cases_dir),
                "--format",
                "canonical",
            ]
        )
        assert rc_j == 0
        jrec = json.loads((out_j / "judge_training.jsonl").read_text(encoding="utf-8"))
        assert jrec["schema"] == "judge-canonical-v1"
        assert jrec["task"] == "attach"
        assert (
            jrec["input"]["head"]["sender_name"]
            != jrec["input"]["candidate"]["sender_name"]
        )
        dumped = json.dumps(jrec, ensure_ascii=False)
        assert "陈大伟" not in dumped
        assert "[PERSON]" in jrec["input"]["candidate"]["content"]
        assert "[PERSON]" in jrec["input"]["candidate"]["reply_quote"]

    def test_cross_session_dedup_jsonl_multi_day_buckets_and_granularity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        train_dir = tmp_path / "train_cases"
        train_dir.mkdir()
        day1_ts = 1770000000  # 第一天日期桶
        day2_ts = day1_ts + 86400 * 3  # 第二天日期桶（不同日）
        dedup_id = bench_store.stable_case_id("dedup", ["item-uuid-b1", "a1"])
        (train_dir / "dedup.json").write_text(
            json.dumps(
                {
                    "feature": "dedup",
                    "cases": [
                        {
                            "id": dedup_id,
                            "origin": "recorder",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d411112222",
                            "items": [
                                {
                                    "msg_id": "item-uuid-b1",
                                    "source_msg_id": "b1",
                                    "member_msg_ids": ["b1", "b1-tail"],
                                    "content": "摄影社招新通知",
                                    "session_id": "sess-B",
                                    "timestamp": day1_ts,
                                    "source": "weflow",
                                }
                            ],
                            "query": {
                                "msg_id": "a1",
                                "content": "摄影社招新转发",
                                "session_id": "sess-A",
                                "timestamp": day1_ts + 600,
                                "source": "weflow",
                            },
                            "expected": {"same": True},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_train = tmp_path / "train_out"
        assert (
            judge_export.main(
                ["--out", str(out_train), "--cases-dir", str(train_dir)]
            )
            == 0
        )
        train_jsonl = out_train / "judge_training.jsonl"
        jrec = json.loads(train_jsonl.read_text(encoding="utf-8").splitlines()[0])

        # 直接断言跨会话 dedup 训练 JSONL 同时落盘会话 A 与会话 B 的双日桶与双 session_keys
        sc_a = compute_session_cluster("weflow", "sess-A", day1_ts + 600)
        sc_b = compute_session_cluster("weflow", "sess-B", day1_ts)
        sk_a = compute_session_key("weflow", "sess-A")
        sk_b = compute_session_key("weflow", "sess-B")
        assert set(jrec["provenance"]["session_clusters"]) == {sc_a, sc_b}
        assert set(jrec["provenance"]["session_keys"]) == {sk_a, sk_b}

        # 验收例 1：会话 B 同日另一消息 b2（不同 id、不同指纹、不共享底层消息）
        eval_same_day = tmp_path / "eval_same_day"
        eval_same_day.mkdir()
        (eval_same_day / "classify.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": "eval-b-same-day",
                            "origin": "manual",
                            "source_kind": "real",
                            "batch_fingerprint": "aaaa1111bbbb2222",
                            "messages": [
                                {
                                    "msg_id": "b2",
                                    "content": "同群同日另一件事",
                                    "session_id": "sess-B",
                                    "timestamp": day1_ts + 120,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 仅传 --training-jsonl：session 粒度与 day 粒度都必须拦截会话 B 同日消息
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(eval_same_day),
                    "--acceptance-only",
                    "--no-audit-check",
                    "--training-jsonl",
                    str(train_jsonl),
                ]
            )
            == 1
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(eval_same_day),
                    "--acceptance-only",
                    "--no-audit-check",
                    "--cluster-granularity",
                    "day",
                    "--training-jsonl",
                    str(train_jsonl),
                ]
            )
            == 1
        )

        # 验收例 2：会话 B 不同日另一消息 b3（无共享消息）→ session 粒度拦截，day 粒度不误报
        eval_diff_day = tmp_path / "eval_diff_day"
        eval_diff_day.mkdir()
        (eval_diff_day / "classify.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": "eval-b-diff-day",
                            "origin": "manual",
                            "source_kind": "real",
                            "batch_fingerprint": "cccc1111dddd2222",
                            "messages": [
                                {
                                    "msg_id": "b3",
                                    "content": "三天后的新话题",
                                    "session_id": "sess-B",
                                    "timestamp": day2_ts,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(eval_diff_day),
                    "--acceptance-only",
                    "--no-audit-check",
                    "--training-jsonl",
                    str(train_jsonl),
                ]
            )
            == 1
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(eval_diff_day),
                    "--acceptance-only",
                    "--no-audit-check",
                    "--cluster-granularity",
                    "day",
                    "--training-jsonl",
                    str(train_jsonl),
                ]
            )
            == 0
        )

        # 验收例 3：不同会话但共享连发尾成员 b1-tail → 跨任务精确拦截
        eval_tail_share = tmp_path / "eval_tail_share"
        eval_tail_share.mkdir()
        (eval_tail_share / "classify.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": "eval-tail-only",
                            "origin": "manual",
                            "source_kind": "real",
                            "batch_fingerprint": "eeee1111ffff2222",
                            "messages": [
                                {
                                    "msg_id": "b1-tail",
                                    "content": "共享尾成员",
                                    "session_id": "sess-C",
                                    "timestamp": day2_ts,
                                    "source": "weflow",
                                }
                            ],
                            "expected": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(eval_tail_share),
                    "--acceptance-only",
                    "--no-audit-check",
                    "--cluster-granularity",
                    "day",
                    "--training-jsonl",
                    str(train_jsonl),
                ]
            )
            == 1
        )

    def test_manual_interactive_edit_rederives_attach_id_and_audit_blocks_tampering(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "data"))
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        manual_dir = tmp_path / "data" / "manual"

        # 1) 硬拒 synthetic / unknown 候选
        bad_file = cases_dir / "attach.candidates.json"
        orig_id = bench_store.stable_case_id("attach", ["h1", "c1"])
        bad_file.write_text(
            json.dumps(
                {
                    "feature": "attach",
                    "cases": [
                        {
                            "id": "att-syn",
                            "origin": "cards",
                            "source_kind": "synthetic",
                            "head": {"msg_id": "h1", "content": "头1"},
                            "candidate": {"msg_id": "c1", "content": "补1"},
                            "expected": {"attach": False},
                        },
                        {
                            "id": orig_id,
                            "origin": "cards",
                            "source_kind": "real",
                            "head": {
                                "msg_id": "h1",
                                "content": "头卡1",
                                "source": "weflow",
                                "session_id": "s1",
                                "timestamp": 100,
                            },
                            "candidate": {
                                "msg_id": "c1",
                                "content": "4月15日截止，50元",
                                "source": "weflow",
                                "session_id": "s1",
                                "timestamp": 200,
                                "reply_to_msg_id": "h2",
                            },
                            "candidate_pool": [
                                {
                                    "msg_id": "h1",
                                    "content": "头卡1",
                                    "source": "weflow",
                                    "session_id": "s1",
                                    "timestamp": 100,
                                },
                                {
                                    "msg_id": "h2",
                                    "content": "正确头卡2",
                                    "source": "weflow",
                                    "session_id": "s1",
                                    "timestamp": 110,
                                },
                            ],
                            "is_reply_to_head": False,
                            "expected": {"attach": False},
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 尝试审批 synthetic ID 整批拒绝返回 1
        ids_bad = tmp_path / "bad.txt"
        ids_bad.write_text("att-syn\n", encoding="utf-8")
        assert (
            manual_tool.main(
                [
                    "--cases-dir",
                    str(cases_dir),
                    "--manual-dir",
                    str(manual_dir),
                    "--approve",
                    str(ids_bad),
                ]
            )
            == 1
        )
        assert not (manual_dir / "attach.json").exists()

        # 2) 交互 e 键替换 head 为 pool[1]（h2），改为 attach=True，自动重派生 final_id + parent_case_ids
        answers = iter(["e", "1", "y", "y", "50元", "start=2026-04-15", "人工纠偏目标头卡", "y"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
        rc = manual_tool.main(
            [
                "--cases-dir",
                str(cases_dir),
                "--manual-dir",
                str(manual_dir),
                "--interactive",
            ]
        )
        assert rc == 0
        saved = json.loads((manual_dir / "attach.json").read_text(encoding="utf-8"))
        assert len(saved["cases"]) == 1
        c = saved["cases"][0]
        expected_new_id = bench_store.stable_case_id("attach", ["h2", "c1"])
        assert c["id"] == expected_new_id
        assert orig_id in c["parent_case_ids"]
        assert c["is_reply_to_head"] is True
        assert c["expected"]["attach"] is True
        assert c["origin"] == "manual"
        assert c["source_kind"] == "real"

        # 3) eval_denominators --acceptance-only（开启完整审计核验）必须通过
        assert (
            eval_denom.main(["--cases-dir", str(manual_dir), "--acceptance-only"]) == 0
        )

        # 4) 手工篡改落盘 manual-cases/attach.json 后，审计摘要校验必须拦截（退码 2，验收分母为空）
        saved["cases"][0]["expected"]["attach"] = False
        (manual_dir / "attach.json").write_text(
            json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        assert (
            eval_denom.main(["--cases-dir", str(manual_dir), "--acceptance-only"]) == 2
        )

    def test_observation_context_msg_ids_replay_and_fail_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        db_path = tmp_path / "raw.sqlite"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE raw_messages ("
            "source TEXT NOT NULL, msg_id TEXT NOT NULL, session_id TEXT NOT NULL,"
            "group_name TEXT NOT NULL, sender_id TEXT NOT NULL,"
            "sender_name TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,"
            "timestamp INTEGER NOT NULL, article_url TEXT NOT NULL DEFAULT '',"
            "PRIMARY KEY (source, msg_id))"
        )
        conn.executemany(
            "INSERT INTO raw_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')",
            [
                ("weflow", "ctx1", "s1", "学习群", "u1", "王明", "高数作业什么时候交？", 100),
                ("weflow", "m1", "s1", "学习群", "u2", "李红", "@王明 周五前交到三教201", 120),
                ("weflow", "other_sess", "s2", "别的群", "u3", "赵六", "无关内容", 90),
            ],
        )
        conn.commit()
        conn.close()

        obs_dir = tmp_path / "obs"
        obs_dir.mkdir()
        (obs_dir / "classify_observations-20260401.jsonl").write_text(
            "\n".join(
                [
                    # 合法带 context_msg_ids
                    json.dumps(
                        {
                            "ts": 1000,
                            "source": "weflow",
                            "msg_id": "m1",
                            "case_id": "case-0123456789abcdef",
                            "outcome": "include",
                            "category": "学术",
                            "key": "周五前",
                            "quote": "周五前交到三教201",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "context_msg_ids": ["ctx1"],
                        },
                        ensure_ascii=False,
                    ),
                    # 跨会话上下文：fail-closed 拒绝
                    json.dumps(
                        {
                            "ts": 1001,
                            "source": "weflow",
                            "msg_id": "m1",
                            "case_id": "case-abcdef0123456789",
                            "outcome": "include",
                            "category": "学术",
                            "key": "",
                            "quote": "",
                            "batch_fingerprint": "1111aaaa2222bbbb",
                            "context_msg_ids": ["other_sess"],
                        },
                        ensure_ascii=False,
                    ),
                    # 缺失上下文成员：fail-closed 拒绝
                    json.dumps(
                        {
                            "ts": 1002,
                            "source": "weflow",
                            "msg_id": "m1",
                            "case_id": "case-fedcba9876543210",
                            "outcome": "include",
                            "category": "学术",
                            "key": "",
                            "quote": "",
                            "batch_fingerprint": "3333cccc4444dddd",
                            "context_msg_ids": ["missing-ctx"],
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(obs_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        recs = [
            json.loads(line)
            for line in (out / "filter_training.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert len(recs) == 1
        assert recs[0]["schema"] == "filter-record-v2"
        assert recs[0]["input"]["mode"] == "ctx_rescue"
        assert len(recs[0]["input"]["context"]) == 1
        ctx_alias = recs[0]["input"]["context"][0]["sender_name"]
        assert "王明" not in recs[0]["input"]["content"]
        assert f"@{ctx_alias}" in recs[0]["input"]["content"]
        manifest = json.loads(
            (out / "filter_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"]["invalid_context_members"] == 1
        assert manifest["skipped"]["missing_context_content"] == 1

    def test_replay_candidates_approval_and_dedup_boundary_secret(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "data")
        # 1) --replay-candidates 闭合人工审批 + eval_denominators 审计核验
        rp_file = tmp_path / "replay.candidates.json"
        rp_file.write_text(
            json.dumps(
                {
                    "feature": "replay",
                    "cases": [
                        {
                            "id": "rp-1",
                            "origin": "cards",
                            "source_kind": "real",
                            "messages": [
                                {
                                    "msg_id": "m1",
                                    "content": "摄影社周六招新面试",
                                    "session_id": "s1",
                                    "timestamp": 1770000100,
                                    "source": "weflow",
                                }
                            ],
                            "expected_cards": [
                                {"category": "活动通知", "required_msg_ids": ["m1"]}
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ids_file = tmp_path / "rp_ids.txt"
        ids_file.write_text("rp-1\n", encoding="utf-8")
        manual_dir = tmp_path / "data" / "manual"
        assert (
            manual_tool.main(
                [
                    "--replay-candidates",
                    str(rp_file),
                    "--manual-dir",
                    str(manual_dir),
                    "--approve",
                    str(ids_file),
                ]
            )
            == 0
        )
        assert (manual_dir / "replay.json").is_file()
        assert (
            eval_denom.main(["--cases-dir", str(manual_dir), "--acceptance-only"]) == 0
        )

        # 2) dedup 与 attach 跨 400 字边界密钥先脱敏再截断
        token = "9fK2mQ7xR4tY8pL1zN6wB3vC5dH0jS2gA7eU4iO9kM"
        cases_dir = tmp_path / "judge_cases"
        cases_dir.mkdir()
        (cases_dir / "dedup.json").write_text(
            json.dumps(
                {
                    "feature": "dedup",
                    "cases": [
                        {
                            "id": bench_store.stable_case_id("dedup", ["i1", "q1"]),
                            "origin": "cards",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "items": [
                                {"msg_id": "i1", "content": "甲" * 390 + token + "尾"}
                            ],
                            "query": {"msg_id": "q1", "content": "查询内容"},
                            "expected": {"same": False},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (cases_dir / "attach.json").write_text(
            json.dumps(
                {
                    "feature": "attach",
                    "cases": [
                        {
                            "id": bench_store.stable_case_id("attach", ["h1", "c1"]),
                            "origin": "cards",
                            "source_kind": "real",
                            "batch_fingerprint": "a1b2c3d4e5f60718",
                            "head": {"msg_id": "h1", "content": "头卡内容"},
                            "candidate": {
                                "msg_id": "c1",
                                "content": "乙" * 390 + token + "尾",
                            },
                            "expected": {"attach": False},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_j = tmp_path / "judge_out"
        assert (
            judge_export.main(["--out", str(out_j), "--cases-dir", str(cases_dir)])
            == 0
        )
        text = (out_j / "judge_training.jsonl").read_text(encoding="utf-8")
        assert "[TOKEN]" in text
        assert token[:10] not in text

    async def test_burst_observation_all_members_scrub_tail_nickname_and_cross_midnight_day_buckets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts.export_training_common import TrainingSanitizer

        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        db_path = tmp_path / "obs_burst.sqlite"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE raw_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT, msg_id TEXT, session_id TEXT, group_name TEXT,
                sender_id TEXT, sender_name TEXT, content TEXT, timestamp INTEGER
            );
            CREATE TABLE burst_members (
                item_id TEXT, source TEXT, msg_id TEXT, member_idx INTEGER, burst_id TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("weflow", "m1", "room-midnight", "测试群", "u1", "虚构甲名", "第一段通知", 86399),
        )
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("weflow", "m2", "room-midnight", "测试群", "u1", "虚构乙名", "请找@虚构乙名核对材料", 86401),
        )
        conn.commit()
        conn.close()

        obs_dir = tmp_path / "obs"
        obs_dir.mkdir()
        (obs_dir / "classify_observations-20260410.jsonl").write_text(
            json.dumps(
                {
                    "source": "weflow",
                    "msg_id": "m1",
                    "outcome": "include",
                    "category": "活动通知",
                    "key": "核对材料",
                    "quote": "请找@虚构乙名核对材料",
                    "case_id": bench_store.stable_case_id("classify", ["m1"]),
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "burst_msg_ids": ["m1", "m2"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        sanitizer = TrainingSanitizer(registry_dir=tmp_path / "reg", pseudonymize_names=True)
        obs_list, _files, _obs_skip = filter_export.load_observations([obs_dir])
        skipped: dict[str, int] = {}
        reader = filter_export.RawMessageReader(db_path)
        try:
            records, _trusted, _ids = await filter_export.build_observation_records(
                obs_list, reader, sanitizer, skipped
            )
        finally:
            reader.close()
        assert len(records) == 1
        rec = records[0]
        assert "虚构乙名" not in rec["input"]["content"]
        assert "虚构乙名" not in rec["label"]["quote"]
        day1 = compute_session_cluster("weflow", "room-midnight", 86399)
        day2 = compute_session_cluster("weflow", "room-midnight", 86401)
        assert day1 != day2
        assert day1 in rec["provenance"]["session_clusters"]
        assert day2 in rec["provenance"]["session_clusters"]

    async def test_observation_empty_main_session_with_context_fails_closed(
        self, tmp_path: Path
    ) -> None:
        from scripts.export_training_common import TrainingSanitizer

        db_path = tmp_path / "obs_empty_sid.sqlite"
        conn = sqlite3.connect(db_path)
        conn.executescript(
            """
            CREATE TABLE raw_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT, msg_id TEXT, session_id TEXT, group_name TEXT,
                sender_id TEXT, sender_name TEXT, content TEXT, timestamp INTEGER
            );
            CREATE TABLE burst_members (
                item_id TEXT, source TEXT, msg_id TEXT, member_idx INTEGER, burst_id TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("weflow", "m1", "", "群A", "u1", "甲", "明晚截止", 1770000100),
        )
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("weflow", "c1", "another-room", "群B", "u2", "乙", "无关上下文", 1770000050),
        )
        conn.commit()
        conn.close()

        obs_dir = tmp_path / "obs"
        obs_dir.mkdir()
        (obs_dir / "classify_observations-20260410.jsonl").write_text(
            json.dumps(
                {
                    "source": "weflow",
                    "msg_id": "m1",
                    "outcome": "include",
                    "category": "活动通知",
                    "key": "明晚截止",
                    "quote": "明晚截止",
                    "case_id": bench_store.stable_case_id("classify", ["m1"]),
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "context_msg_ids": ["c1"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        sanitizer = TrainingSanitizer(registry_dir=tmp_path / "reg", pseudonymize_names=True)
        obs_list, _files, _obs_skip = filter_export.load_observations([obs_dir])
        skipped: dict[str, int] = {}
        reader = filter_export.RawMessageReader(db_path)
        try:
            records, _trusted, _ids = await filter_export.build_observation_records(
                obs_list, reader, sanitizer, skipped
            )
        finally:
            reader.close()
        assert records == []
        assert skipped.get("invalid_context_members", 0) == 1

    def test_single_pass_scrub_safe_case_id_replay_skip_and_incomplete_evidence(
        self, tmp_path: Path
    ) -> None:
        from briefdesk.plugins.benchmark.schema import extract_case_evidence
        from scripts.export_training_common import (
            CaseSanitizeContext,
            load_cases,
            manual_case_id_is_safe,
            scrub_text_with_context,
        )

        # 1) 单遍替换不破坏 [TOKEN]/[PERSON]，不触发链式二次替换
        ctx = CaseSanitizeContext(
            text_replacements=(
                ("TOKEN", "别名甲"),
                ("别名甲", "误替换乙"),
                ("live", "路人甲"),
                ("[TOKEN]X", "恶意昵称"),
            )
        )
        secret = "ghp_" + "A" * 24
        sk_secret = "sk-" + "live" + "1234567890abcdef"
        out = scrub_text_with_context(
            f"密钥 {secret} 与 {sk_secret}X 联系 TOKEN 同学", ctx
        )
        assert "[TOKEN]" in out
        assert "sk-" not in out
        assert "路人甲" not in out
        assert "恶意昵称" not in out
        assert "别名甲" in out
        assert "误替换乙" not in out
        # 紧贴字母前缀的 sk- 密钥在昵称替换前即被整体脱敏，且残片兜底可拦截
        attached_sk = "x" + "sk-" + "aB3dE6gH9jK2mN5pQ8rS"
        attached_ctx = CaseSanitizeContext(text_replacements=(("aB3d", "路人甲"),))
        attached_out = scrub_text_with_context(attached_sk, attached_ctx)
        assert attached_out == "x[TOKEN]"
        assert "路人甲" not in attached_out
        # _pii_kinds 拦截被切碎的 sk- 密钥残片
        from scripts.export_training_common import _pii_kinds

        assert "token-residue" in _pii_kinds("key is sk-路人甲1234567890abcdef")
        assert "token-residue" in _pii_kinds("xsk-路人甲E6gH9jK2mN5pQ8rS")

        # 2) manual_case_id_is_safe 与 _pii_kinds/_is_high_entropy 保持严格同口径不变量：
        #    放行常规短手写 ID，拒绝全部密钥前缀、高熵整串及分段 hex/base32 随机串
        assert manual_case_id_is_safe("manual_classify_01") is True
        assert manual_case_id_is_safe("cls-001") is True
        assert manual_case_id_is_safe("OCR-bench-2026-04-10-v2") is True
        assert manual_case_id_is_safe("sk-class-01") is True
        assert manual_case_id_is_safe("AKIA" + "0" * 16) is False
        assert manual_case_id_is_safe("ghp_" + "A" * 24) is False
        assert manual_case_id_is_safe("sk-" + "live" + "1234567890abcd") is False
        assert manual_case_id_is_safe("aB3dE6gH9jK2mN5pQ8rS1tU4vW7xY0zC9fG2") is False
        assert manual_case_id_is_safe("aB3dE6gH9jK2mN5pQ8rS-1tU4vW7xY0zC9fG2") is False
        assert manual_case_id_is_safe("a1b2c3d4e5f60789-ab12cd34ef567890") is False
        assert manual_case_id_is_safe("a1b2c3d4_e5f60789_ab12cd34_ef567890") is False
        assert manual_case_id_is_safe("a1b2c3d4e5f60789.ab12cd34ef567890") is False
        assert manual_case_id_is_safe("mzxw6ytb-oijbswy3-dpehk3tm-uq4567ab") is False
        assert manual_case_id_is_safe("rfnabqpr-eapovtcy-zjypaatf-cpsaizqs") is False
        assert manual_case_id_is_safe("xbuibjis-eagqluel-ysvridp4-fisbnaih") is False

        # 2b) builder 端到端回归：分段小写 hex 与随机 base32 高熵手写 ID 均被拒绝入训，
        #     不进入 TrustedIdentifiers
        for idx, bad_id in enumerate(
            (
                "a1b2c3d4e5f60789-ab12cd34ef567890",
                "rfnabqpr-eapovtcy-zjypaatf-cpsaizqs",
                "xbuibjis-eagqluel-ysvridp4-fisbnaih",
            )
        ):
            bad_cases_dir = tmp_path / f"bad_id_cases_{idx}"
            bad_cases_dir.mkdir()
            (bad_cases_dir / "classify.json").write_text(
                json.dumps(
                    {
                        "feature": "classify",
                        "cases": [
                            {
                                "id": bad_id,
                                "origin": "cards",
                                "source_kind": "real",
                                "batch_fingerprint": "a1b2c3d4e5f60718",
                                "messages": [
                                    {
                                        "msg_id": "m1",
                                        "content": "周五讲座通知",
                                        "session_id": "s1",
                                        "timestamp": 1770000100,
                                    }
                                ],
                                "expected": [{"index": 0, "category": "活动通知"}],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            out_bad = tmp_path / f"bad_out_{idx}"
            assert (
                filter_export.main(
                    [
                        "--source",
                        "cases",
                        "--cases-dir",
                        str(bad_cases_dir),
                        "--out",
                        str(out_bad),
                    ]
                )
                != 0
            )

        # 3) load_cases 跳过 replay.candidates.json 不误报 bad_files
        cdir = tmp_path / "cases"
        cdir.mkdir()
        (cdir / "replay.candidates.json").write_text(
            json.dumps({"feature": "replay", "cases": []}), encoding="utf-8"
        )
        lib = load_cases([cdir], features=("classify",))
        assert lib.bad_files == 0

        # 4) 主消息缺 session_id、context 有 session_id → incomplete_evidence=True
        ev = extract_case_evidence(
            "classify",
            {
                "id": "c-missing-main-sid",
                "messages": [{"msg_id": "m1", "content": "正文", "session_id": ""}],
                "context": [{"msg_id": "ctx1", "content": "上文", "session_id": "s1"}],
                "expected": [],
            },
        )
        assert ev.incomplete_evidence is True

    def test_eval_denominators_blocks_audit_rollback_and_corrupted_jsonl(
        self, tmp_path: Path
    ) -> None:
        from briefdesk.plugins.benchmark.schema import canonical_case_digest

        old_case = {
            "id": "att-rb-1",
            "origin": "manual",
            "source_kind": "real",
            "head": {"msg_id": "h1", "content": "头", "session_id": "s1", "timestamp": 1770000000},
            "candidate": {"msg_id": "c1", "content": "补", "session_id": "s1", "timestamp": 1770000050},
            "expected": {"attach": False},
        }
        new_case = {**old_case, "expected": {"attach": True}}
        d_old = canonical_case_digest("attach", old_case)
        d_new = canonical_case_digest("attach", new_case)
        assert d_old != d_new

        audit_log = tmp_path / "annotations.log"
        audit_log.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "digest_version": 2,
                            "features": ["attach"],
                            "case_features": {"att-rb-1": "attach"},
                            "content_digests": {"att-rb-1": d_old},
                        }
                    ),
                    json.dumps(
                        {
                            "digest_version": 2,
                            "features": ["attach"],
                            "case_features": {"att-rb-1": "attach"},
                            "content_digests": {"att-rb-1": d_new},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        kept_old, stats_old = eval_denom.acceptance_denominator_detailed(
            [{**old_case, "feature": "attach"}],
            audit_paths=[audit_log],
            verify_audit=True,
        )
        assert kept_old == []
        assert stats_old["audit_digest_mismatch"] == 1
        kept_new, stats_new = eval_denom.acceptance_denominator_detailed(
            [{**new_case, "feature": "attach"}],
            audit_paths=[audit_log],
            verify_audit=True,
        )
        assert len(kept_new) == 1
        assert stats_new["audit_digest_mismatch"] == 0

        bad_jsonl = tmp_path / "corrupt.jsonl"
        bad_jsonl.write_text("{not valid json\n", encoding="utf-8")
        with pytest.raises(ValueError):
            eval_denom.load_training_jsonl(bad_jsonl)
        # provenance 字段类型损坏（如 evidence_keys 为字符串、case_id/列表元素为数字）必须报错
        bad_prov_jsonl = tmp_path / "bad_prov.jsonl"
        bad_prov_jsonl.write_text(
            json.dumps(
                {
                    "provenance": {
                        "case_id": 123,
                        "evidence_keys": "mid-abcdefabcdefabcd",
                        "session_keys": [17],
                        "session_clusters": [17],
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )
        with pytest.raises(TypeError):
            eval_denom.load_training_jsonl(bad_prov_jsonl)
        # 审计日志含截断损坏行时整份拒绝采信，不静默回退旧版摘要
        corrupt_audit = tmp_path / "corrupt_annotations.log"
        corrupt_audit.write_text(
            json.dumps(
                {
                    "digest_version": 2,
                    "features": ["attach"],
                    "case_features": {"att-rb-1": "attach"},
                    "content_digests": {"att-rb-1": d_old},
                }
            )
            + "\n{truncated-line\n",
            encoding="utf-8",
        )
        kept_corrupt, stats_corrupt = eval_denom.acceptance_denominator_detailed(
            [{**old_case, "feature": "attach"}],
            audit_paths=[corrupt_audit],
            verify_audit=True,
        )
        assert kept_corrupt == []
        assert stats_corrupt["corrupted_audit_rows"] == 1
        # 合法 JSON 但结构损坏的 v2 审计行（如 digest=None）同样整份拒绝、不回退旧摘要
        malformed_v2_audit = tmp_path / "malformed_v2_annotations.log"
        malformed_v2_audit.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "digest_version": 2,
                            "features": ["attach"],
                            "case_features": {"att-rb-1": "attach"},
                            "content_digests": {"att-rb-1": d_old},
                        }
                    ),
                    json.dumps(
                        {
                            "digest_version": 2,
                            "features": ["attach"],
                            "case_features": {"att-rb-1": "attach"},
                            "content_digests": {"att-rb-1": None},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        kept_m2, stats_m2 = eval_denom.acceptance_denominator_detailed(
            [{**old_case, "feature": "attach"}],
            audit_paths=[malformed_v2_audit],
            verify_audit=True,
        )
        assert kept_m2 == []
        assert stats_m2["corrupted_audit_rows"] == 1
        cases_dir = tmp_path / "mcases"
        cases_dir.mkdir()
        (cases_dir / "attach.json").write_text(
            json.dumps({"feature": "attach", "cases": [new_case]}), encoding="utf-8"
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(cases_dir),
                    "--training-jsonl",
                    str(bad_jsonl),
                ]
            )
            == 2
        )
        assert (
            eval_denom.main(
                [
                    "--cases-dir",
                    str(cases_dir),
                    "--training-jsonl",
                    str(bad_prov_jsonl),
                ]
            )
            == 2
        )

    def test_mark_manual_replay_inventory_rejection_categories_and_edits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(paths, "user_data_dir", lambda: tmp_path / "user-data")
        replay_cand = tmp_path / "replay.candidates.json"
        manual_dir = tmp_path / "user-data" / "benchmark" / "manual-cases"
        custom_cats = [{"name": "教务通知", "prompt": "课程与考试通知"}]
        replay_cand.write_text(
            json.dumps(
                {
                    "feature": "replay",
                    "categories": custom_cats,
                    "cases": [
                        {
                            "id": "rp-cat-1",
                            "origin": "cards",
                            "source_kind": "real",
                            "messages": [
                                {
                                    "msg_id": "m1",
                                    "content": "周五考试通知",
                                    "sender_id": "u1",
                                    "sender_name": "教务",
                                    "session_id": "s1",
                                    "group_name": "通知群",
                                    "timestamp": 1770000100,
                                    "source": "weflow",
                                }
                            ],
                            "expected_cards": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 1) --replay-candidates 默认只读盘点不抛 KeyError
        assert (
            manual_tool.main(
                ["--replay-candidates", str(replay_cand), "--manual-dir", str(manual_dir)]
            )
            == 0
        )
        # 2) 交互拒绝 replay 后，--list-rejections 不锁死且记录真实候选文件名
        answers_rej = iter(["n", "61", "回放样本噪声", "q"])
        monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers_rej))
        assert (
            manual_tool.main(
                [
                    "--replay-candidates",
                    str(replay_cand),
                    "--manual-dir",
                    str(manual_dir),
                    "--interactive",
                ]
            )
            == 0
        )
        rejs = manual_tool.load_rejections(manual_dir)
        assert len(rejs) == 1
        assert rejs[0]["feature"] == "replay"
        assert rejs[0]["source"] == "replay.candidates.json"
        assert manual_tool.main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0

        # 3) 批准 replay 保留自定义 categories
        ids_file = tmp_path / "ids.txt"
        ids_file.write_text("rp-cat-1\n", encoding="utf-8")
        assert (
            manual_tool.main(
                [
                    "--replay-candidates",
                    str(replay_cand),
                    "--manual-dir",
                    str(manual_dir),
                    "--approve",
                    str(ids_file),
                ]
            )
            == 0
        )
        saved_replay = json.loads((manual_dir / "replay.json").read_text(encoding="utf-8"))
        assert saved_replay.get("categories") == custom_cats

        # 4) 交互编辑覆盖 classify 删除指定项/times、title 精确标题、attach 单元素池换头
        cls_case = {
            "id": "cls-ed-1",
            "origin": "cards",
            "source_kind": "real",
            "messages": [{"msg_id": "m1", "content": "活动通知"}, {"msg_id": "m2", "content": "闲聊"}],
            "expected": [{"index": 0, "category": "活动通知"}, {"index": 1, "category": "交易"}],
        }
        ans_del = iter(["", "d", "1", ""])
        monkeypatch.setattr("builtins.input", lambda _p="": next(ans_del))
        edited_cls = manual_tool._prompt_edit_case("classify", cls_case)
        assert edited_cls is not None
        assert [e["index"] for e in edited_cls["expected"]] == [0]

        ans_add_times = iter(["", "a", "0", "活动通知", "", "", "", "start=2026-04-15", ""])
        monkeypatch.setattr("builtins.input", lambda _p="": next(ans_add_times))
        edited_cls2 = manual_tool._prompt_edit_case("classify", edited_cls)
        assert edited_cls2 is not None
        assert edited_cls2["expected"][0]["times"] == [{"type": "start", "time": "2026-04-15"}]

        title_case = {
            "id": "ttl-ed-1",
            "origin": "cards",
            "source_kind": "real",
            "message": {"msg_id": "m1", "content": "正文"},
            "expected": {"title": "旧标题", "keywords": ["旧"]},
        }
        ans_title = iter(["新精确标题", "新词", ""])
        monkeypatch.setattr("builtins.input", lambda _p="": next(ans_title))
        edited_title = manual_tool._prompt_edit_case("title", title_case)
        assert edited_title is not None
        assert edited_title["expected"]["title"] == "新精确标题"
        assert edited_title["expected"]["keywords"] == ["新词"]

        att_case = {
            "id": bench_store.stable_case_id("attach", ["h_old", "c1"]),
            "origin": "cards",
            "source_kind": "real",
            "head": {"msg_id": "h_old", "content": "旧头卡"},
            "candidate": {"msg_id": "c1", "content": "补充"},
            "candidate_pool": [{"msg_id": "h_pool_only", "content": "池中唯一真头卡"}],
            "expected": {"attach": False},
        }
        ans_att = iter(["0", "y", "y", "", "", ""])
        monkeypatch.setattr("builtins.input", lambda _p="": next(ans_att))
        edited_att = manual_tool._prompt_edit_case("attach", att_case)
        assert edited_att is not None
        assert edited_att["expected"]["expected_candidate_recalled"] is True
        assert edited_att["head"]["msg_id"] == "h_pool_only"
        assert edited_att["id"] == bench_store.stable_case_id("attach", ["h_pool_only", "c1"])
        assert att_case["id"] in edited_att["parent_case_ids"]
