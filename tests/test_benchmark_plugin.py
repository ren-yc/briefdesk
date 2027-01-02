"""benchmark 插件测试：装配、用例文件导出/列举/清空、四类用例推导、处理记录、运行编排（不调用 AI）。

用例存储为**用户用例目录**下的 *.fromweb.json（文件态，不触碰数据库）；文件测试经
patch paths.benchmark_cases_dir 指向临时目录，导出读取 items 表经 patch("briefdesk.db.get_db")
指向内存连接（与基准环境补丁同机制）；运行测试用"零用例"路径（不触发任何 AI 调用）。
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, Mock, patch

import aiosqlite
import pytest

import briefdesk.db as briefdesk_db
from briefdesk import paths
from briefdesk.config import Settings, config
from briefdesk.db import init_schema, insert_item
from briefdesk.plugin.base import PluginContext
from briefdesk.plugin.manager import PluginManager
from briefdesk.plugins.benchmark import recorder as bench_recorder
from briefdesk.plugins.benchmark import router as bench_router
from briefdesk.plugins.benchmark import store as bench_store
from briefdesk.plugins.benchmark.plugin import BenchmarkPlugin
from briefdesk.plugins.benchmark.router import RecordBody, RunBody
from briefdesk.types import (
    BatchContext,
    ClassifyObservation,
    DedupCandidate,
    DedupCheck,
    InternalMessage,
    MergeCard,
    MergeCheck,
    MergeTitleCheck,
)


async def _noop_async(event, payload):
    return None


class _EmptyEPS(list):
    """空 entry point 列表桩：隔离本机已安装插件的发现（manager 只调 .select）。"""

    def select(self, *, group=None, name=None):
        return [e for e in self if e.group == group]


def _bare_ctx() -> PluginContext:
    """最小装配上下文：所有注册端口 noop（默认即静默丢弃）。"""
    return PluginContext(
        # 用环境变量名（alias）构造：pydantic mypy 插件对带 alias 字段按别名生成签名
        config=Settings(
            PLUGINS=[], PLUGINS_REQUIRED=[], PLUGIN_PATH=""
        ),
        publish_event=_noop_async,
        subscribe_event=lambda e, h: None,
        register_source=lambda r: None,
        register_stage=lambda s: None,
    )


class _AiProviderStub:
    """ai_provider 依赖桩（核心插件，恒装配）：benchmark 声明依赖它，装配测试需先注册。"""

    name = "ai_provider"
    version = "0"
    dependencies: tuple[str, ...] = ()
    conflicts: tuple[str, ...] = ()
    core = True

    async def setup(self, ctx: PluginContext) -> None: ...

    async def activate(self, ctx: PluginContext) -> None: ...

    async def teardown(self) -> None: ...


class TestDefaultDisabled:
    """可选插件语义：默认配置（PLUGINS=[]）下 PluginManager 不装配 benchmark，
    显式列名才启用（benchmark 无 core 声明，属可选插件）。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        self._eps_patch = patch(
            "importlib.metadata.entry_points", return_value=_EmptyEPS([])
        )
        self._eps_patch.start()
        yield
        self._eps_patch.stop()
    async def test_not_loaded_by_default(self):
        manager = PluginManager(
            Settings(
                plugins=[], plugins_required=[], plugin_path=""
            )
        )
        manager.register(BenchmarkPlugin())
        await manager.setup_all(_bare_ctx())
        assert manager.loaded == []
        rec = manager.records()["benchmark"]
        assert rec.status == "disabled"
        assert "未启用" in rec.reason  # /api/plugins 可见原因

    async def test_loaded_when_explicit(self):
        manager = PluginManager(
            Settings(
                plugins=["benchmark"],
                plugins_required=[],
                plugin_path="",
            )
        )
        manager.register(_AiProviderStub())  # benchmark 声明依赖 ai_provider
        manager.register(BenchmarkPlugin())
        await manager.setup_all(_bare_ctx())
        assert "benchmark" in manager.loaded
        assert manager.records()["benchmark"].status == "loaded"


class TestPluginSetup:
    async def test_benchmark_plugin_registers_router_and_assets(self):
        registered = []
        assets = []
        stages = []

        async def publish_event(event, payload):
            return None

        def subscribe_event(event, handler):
            return None

        ctx = PluginContext(
            config=Settings(
                plugins=[], plugins_required=[], plugin_path=""
            ),
            publish_event=publish_event,
            subscribe_event=subscribe_event,
            register_source=lambda r: None,
            register_stage=stages.append,
            register_router=registered.append,
            register_plugin_assets=lambda name, d: assets.append((name, d)),
        )
        await BenchmarkPlugin().setup(ctx)
        assert len(registered) == 1
        paths = {getattr(r, "path", "") for r in registered[0].routes}
        assert "/api/benchmark/cases" in paths
        assert "/api/benchmark/import-current" in paths
        assert "/api/benchmark/run" in paths
        assert "/api/benchmark/report" in paths
        assert "/api/benchmark/record" in paths
        assert "/api/benchmark/export-recorded" in paths
        assert assets == [("benchmark", str(BenchmarkPlugin().asset_dir()))]
        assert BenchmarkPlugin.dependencies == ("ai_provider",)
        # 同时注册为阶段插件（slot=post_insert，priority=100，排在全部业务后置阶段之后）
        assert len(stages) == 1
        assert stages[0].slot == "post_insert"
        assert stages[0].priority == 100


class TestStore:
    """用例文件存储：cases/*.fromweb.json 导出/列举/清空（临时目录）。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cases_dir = Path(self._tmp.name)
        patcher = patch.object(paths, "benchmark_cases_dir", return_value=self.cases_dir)
        patcher.start()
        yield
        patcher.stop()
        self._tmp.cleanup()
    async def test_export_list_delete(self):
        case = {
            "id": "bench-abc",
            "note": "测试",
            "messages": [{"msg_id": "m1", "content": "活动"}],
            "expected": [{"index": 0, "category": "活动通知"}],
        }
        path = await bench_store.export_fromweb("classify", [case])
        assert path == self.cases_dir / "classify.fromweb.json"
        assert path.exists()
        cases = await bench_store.list_fromweb("classify")
        assert len(cases) == 1
        assert cases[0]["id"] == "bench-abc"
        assert cases[0]["feature"] == "classify"
        assert await bench_store.list_fromweb("dedup") == []
        # 文件为 DatasetFile 顶层结构（与手写数据集同构）
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["feature"] == "classify"
        assert len(raw["cases"]) == 1
        # 用例来源单点盖章：网页导出统一 origin=cards + 批次指纹
        assert raw["cases"][0]["origin"] == "cards"
        assert raw["cases"][0]["batch_fingerprint"]

        # 合并导出（同 id 覆盖、不同 id 保留——旧覆盖式会静默丢用例）
        other = {**case, "id": "bench-xyz"}
        await bench_store.export_fromweb("classify", [other])
        cases = await bench_store.list_fromweb("classify")
        assert sorted(c["id"] for c in cases) == ["bench-abc", "bench-xyz"]
        # 同 id 重复导出 = 更新而非叠加
        updated = {**case, "note": "更新说明"}
        await bench_store.export_fromweb("classify", [updated])
        cases = await bench_store.list_fromweb("classify")
        assert sorted(c["id"] for c in cases) == ["bench-abc", "bench-xyz"]
        kept = next(c for c in cases if c["id"] == "bench-abc")
        assert kept["note"] == "更新说明"

        deleted = await bench_store.delete_all_fromweb("classify")
        assert deleted == 1
        assert not path.exists()
        assert await bench_store.list_fromweb() == []

    async def test_export_invalid_case_rejected(self):
        from briefdesk.plugins.benchmark.schema import DatasetError

        with pytest.raises(DatasetError):
            await bench_store.export_fromweb("classify", [{"messages": []}])
        assert not (self.cases_dir / "classify.fromweb.json").exists()

    async def test_export_empty_rejected(self):
        from briefdesk.plugins.benchmark.schema import DatasetError

        with pytest.raises(DatasetError):
            await bench_store.export_fromweb("classify", [])

    async def test_export_merges_and_stamps_single_point(self):
        # 合并写 + 来源盖章单点：同 id 覆盖、指纹内容派生、显式参数可换来源
        base = {
            "id": "s1",
            "messages": [{"msg_id": "m", "content": "活动"}],
            "expected": [{"index": 0, "category": "活动通知"}],
        }
        await bench_store.export_fromweb("classify", [base])
        path = self.cases_dir / "classify.fromweb.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        fp1 = raw["cases"][0]["batch_fingerprint"]
        assert raw["cases"][0]["origin"] == "cards"

        # 不同批（id 集不同）→ 不同指纹
        await bench_store.export_fromweb("classify", [{**base, "id": "s2"}])
        raw = json.loads(path.read_text(encoding="utf-8"))
        fps = {c["batch_fingerprint"] for c in raw["cases"]}
        assert len(fps) == 2
        assert fp1 in fps

        # 回归：同批内容重导**同指纹**（旧调用级 uuid4 每导一次换一个值，
        # 同源数据永不互斥，泄漏校验形同虚设）。键用 (origin, id)：合并键
        # 本身带来源，跨来源同 id 会共存（见下一条断言）
        def _fingerprints() -> dict[tuple[str, str], str]:
            return {
                (c["origin"], c["id"]): c["batch_fingerprint"]
                for c in json.loads(path.read_text(encoding="utf-8"))["cases"]
            }

        before = _fingerprints()
        await bench_store.export_fromweb("classify", [{**base, "id": "s2"}])
        assert _fingerprints() == before

        # 指纹材料不掺 origin：同 id 的同一批用例跨 origin 导出共享指纹。
        # 注意这只证明「同 id 集 ⇒ 同指纹」；跨构造器是否同 id 是另一层
        # 问题，由 TestCrossPathIdentity 按功能钉死（旧 uuid4 口径下本断言
        # 必红：同 dict 两次导出也会换指纹）
        cross = {**base, "id": "x1"}
        await bench_store.export_fromweb("classify", [cross], origin="recorder")
        fp_recorder = next(
            c["batch_fingerprint"]
            for c in json.loads(path.read_text(encoding="utf-8"))["cases"]
            if c["id"] == "x1" and c["origin"] == "recorder"
        )
        await bench_store.export_fromweb("classify", [cross], origin="cards")
        cases_now = json.loads(path.read_text(encoding="utf-8"))["cases"]
        same_id = [c for c in cases_now if c["id"] == "x1"]
        assert len(same_id) == 2, f"跨来源同 id 必须共存，实际 {len(same_id)} 条"
        assert {c["origin"] for c in same_id} == {"cards", "recorder"}
        fp_cards = next(c["batch_fingerprint"] for c in same_id if c["origin"] == "cards")
        assert fp_recorder == fp_cards

        # recorder 复用同一入口：显式声明来源与指纹（对照实验分母的载体）
        await bench_store.export_fromweb(
            "classify",
            [{**base, "id": "r1"}],
            origin="recorder",
            fingerprint="rec-fp-1",
        )
        raw = json.loads(path.read_text(encoding="utf-8"))
        rec = next(c for c in raw["cases"] if c["id"] == "r1")
        assert rec["origin"] == "recorder"
        assert rec["batch_fingerprint"] == "rec-fp-1"
        # cards 用例未被二次盖章
        assert next(c for c in raw["cases"] if c["id"] == "s1")["origin"] == "cards"

    async def test_export_rejects_unreadable_existing(self):
        from briefdesk.plugins.benchmark.schema import DatasetError

        base = {
            "id": "s1",
            "messages": [{"msg_id": "m", "content": "活动"}],
            "expected": [{"index": 0, "category": "活动通知"}],
        }
        path = self.cases_dir / "classify.fromweb.json"
        # 语法坏
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(DatasetError, match="不可读"):
            await bench_store.export_fromweb("classify", [base])
        # 结构非法（能解析但缺 cases 数组）——静默按空合并会换种方式丢数据
        path.write_text('{"feature": "classify"}', encoding="utf-8")
        with pytest.raises(DatasetError, match="结构非法"):
            await bench_store.export_fromweb("classify", [base])
        # 坏编码（非 UTF-8 字节：GBK 编码的中文 description）
        bad_bytes = '{"note": "中文描述"}'.encode("gbk")
        path.write_bytes(bad_bytes)
        with pytest.raises(DatasetError, match="不可读"):
            await bench_store.export_fromweb("classify", [base])
        assert not list(self.cases_dir.glob("*.tmp"))

    async def test_export_drops_unidentifiable_entries_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ):
        base = {
            "id": "s1",
            "messages": [{"msg_id": "m", "content": "活动"}],
            "expected": [{"index": 0, "category": "活动通知"}],
        }
        path = self.cases_dir / "classify.fromweb.json"
        path.write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {"note": "无 id 的历史条目"},
                        {"id": "keep-1", "messages": [{"msg_id": "k", "content": "x"}],
                         "expected": [{"index": 0, "category": "活动通知"}]},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with caplog.at_level("WARNING", logger="briefdesk.plugins.benchmark.store"):
            await bench_store.export_fromweb("classify", [base])
        assert any("无法识别的条目" in r.message for r in caplog.records)
        raw = json.loads(path.read_text(encoding="utf-8"))
        ids = {c["id"] for c in raw["cases"]}
        assert ids == {"s1", "keep-1"}

    async def test_export_rejects_invalid_origin(self):
        from briefdesk.plugins.benchmark.schema import DatasetError

        # origin 受控枚举在写入前校验：绕开它会让非法值落盘再被 parse 层丢弃
        with pytest.raises(DatasetError, match="非法 origin"):
            await bench_store.export_fromweb(
                "classify",
                [{"id": "x", "messages": [{"msg_id": "m", "content": "活动"}],
                  "expected": [{"index": 0, "category": "活动通知"}]}],
                origin="cardss",
            )

    async def test_stable_ids_make_repeated_export_idempotent(self):
        # 回归位（合并写缺陷）：导出 id 必须内容派生——随机 id 会让「同 id
        # 更新」分支永不命中，重复导出堆积内容相同的副本（AI 调用翻倍、
        # 过期期望残留）。同筛选二次导出后用例数必须不变。
        rows = [
            {
                "id": "it1", "title": "团购A", "key_info": "45元",
                "category": "交易", "session_id": "s1", "source_group": "群A",
                "sender_name": "甲", "msg_time": 1000, "source": "weflow",
                "source_msg_id": "m1", "source_quote": "内容1", "content_hash": "h1",
                "subject": "团购A", "is_verified": 0,
            },
            {
                "id": "it2", "title": "团购B", "key_info": "30元",
                "category": "交易", "session_id": "s1", "source_group": "群A",
                "sender_name": "乙", "msg_time": 2000, "source": "weflow",
                "source_msg_id": "m2", "source_quote": "内容2", "content_hash": "h2",
                "subject": "团购B", "is_verified": 0,
            },
        ]
        title_cases = bench_store.build_title_cases_from_rows(rows)
        assert all(c["id"].startswith("case-") for c in title_cases)
        assert title_cases[0]["id"] == bench_store.build_title_cases_from_rows(rows)[0]["id"]

        first = await bench_store.export_fromweb("title", title_cases)
        path = self.cases_dir / "title.fromweb.json"
        n_first = len(json.loads(path.read_text(encoding="utf-8"))["cases"])
        # 二次导出（同批数据重新构造 → 同 id）：文件内用例数不增长
        rebuilt = bench_store.build_title_cases_from_rows(rows)
        await bench_store.export_fromweb("title", rebuilt)
        n_second = len(json.loads(path.read_text(encoding="utf-8"))["cases"])
        assert n_second == n_first
        assert first == path

    async def test_read_fromweb_bad_encoding_skipped(self, caplog: pytest.LogCaptureFixture):
        # 读取侧兜底回归位：坏编码文件按空列表跳过（Web 运行与 CLI 回落的
        # 公共路径，一个坏文件不打崩整轮基准），而非抛 UnicodeDecodeError
        path = self.cases_dir / "dedup.fromweb.json"
        path.write_bytes('{"note": "中文"}'.encode("gbk"))
        with caplog.at_level("WARNING", logger="briefdesk.plugins.benchmark.store"):
            cases = await bench_store.list_fromweb("dedup")
        assert cases == []
        assert any("不可读" in r.message for r in caplog.records)

    async def test_export_empty_cases_list_rejected(self):
        from briefdesk.plugins.benchmark.schema import DatasetError

        (self.cases_dir / "classify.fromweb.json").write_text("[]", encoding="utf-8")
        with pytest.raises(DatasetError, match="结构非法"):
            await bench_store.export_fromweb(
                "classify",
                [{"id": "x", "messages": [{"msg_id": "m", "content": "活动"}],
                  "expected": [{"index": 0, "category": "活动通知"}]}],
            )

    async def test_delete_all_by_feature(self):
        # 各功能造一个合法用例
        await bench_store.export_fromweb(
            "classify",
            [{"id": "c-classify", "messages": [{"msg_id": "m", "content": "活动"}],
              "expected": [{"index": 0, "category": "活动通知"}]}],
        )
        await bench_store.export_fromweb(
            "dedup",
            [{"id": "c-dedup", "items": [{"msg_id": "a", "content": "x"}],
              "query": {"msg_id": "b", "content": "y"},
              "expected": {"same": False}}],
        )
        await bench_store.export_fromweb(
            "title",
            [{"id": "c-title", "message": {"msg_id": "t", "content": "z"},
              "expected": {"keywords": ["摄影社"]}}],
        )
        deleted = await bench_store.delete_all_fromweb("classify")
        assert deleted == 1
        remaining = await bench_store.list_fromweb()
        assert {c["feature"] for c in remaining} == {"dedup", "title"}
        assert await bench_store.delete_all_fromweb() == 2

    async def test_list_and_delete_all_schema_features(self):
        from briefdesk.plugins.benchmark.schema import FEATURES

        assert bench_store.FEATURES is FEATURES
        for feature in (*FEATURES, "replay"):
            bench_store.fromweb_path(feature).write_text(
                json.dumps({"feature": feature, "cases": [{"id": feature}]}), encoding="utf-8"
            )
        cases = await bench_store.list_fromweb()
        assert tuple(c["feature"] for c in cases) == FEATURES
        assert await bench_store.delete_all_fromweb() == len(FEATURES) == 5
        assert list(self.cases_dir.iterdir()) == [bench_store.fromweb_path("replay")]
        # 模拟枚举变化，避免另一份恰好同序的私有列表也能通过。
        with patch.object(bench_store, "FEATURES", ("replay",)):
            assert [c["feature"] for c in await bench_store.list_fromweb()] == ["replay"]
            assert await bench_store.delete_all_fromweb() == 1

    async def test_list_invalid_file_skipped(self):
        path = self.cases_dir / "classify.fromweb.json"
        path.write_text('{"no": "cases"}', encoding="utf-8")
        assert await bench_store.list_fromweb("classify") == []
        path.write_text("not json", encoding="utf-8")
        assert await bench_store.list_fromweb() == []

    async def test_parse_cases_with_errors_skips_bad(self):
        good = {"id": "g1", "messages": [{"msg_id": "m", "content": "x"}],
                "expected": [{"index": 0, "category": "活动通知"}]}
        bad = {"id": "b1", "messages": "not-a-list"}
        ok, errors = bench_store.parse_cases_with_errors("classify", [good, bad])
        assert len(ok) == 1
        assert len(errors) == 1
        assert "cases[1]" in errors[0]

    async def test_load_web_cases(self):
        from briefdesk.plugins.benchmark import engine as bench_engine
        from briefdesk.plugins.benchmark.schema import ClassifyCase

        await bench_store.export_fromweb(
            "classify",
            [{"id": "g1", "messages": [{"msg_id": "m", "content": "x"}],
              "expected": [{"index": 0, "category": "活动通知"}]}],
        )
        cases = await bench_engine.load_web_cases("classify")
        assert len(cases) == 1
        assert isinstance(cases[0], ClassifyCase)
        assert await bench_engine.load_web_cases("dedup") == []


class TestRecorder:
    """处理记录器：判定观察记录 → 用例累积/导出（纯内存 + 临时目录）。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        bench_recorder.reset()
        self._tmp = tempfile.TemporaryDirectory()
        store_patcher = patch.object(paths, "benchmark_cases_dir", return_value=Path(self._tmp.name))
        store_patcher.start()
        yield
        bench_recorder.reset()
        store_patcher.stop()
        self._tmp.cleanup()
    def _dedup_check(self, same: bool) -> DedupCheck:
        cand = DedupCandidate(
            item_id="i1", title="标题A", source_quote="内容A",
            source="weflow-legacy", image_urls=["a.jpg"],
        )
        msg = InternalMessage(
            msg_id="m2", content="内容B", sender_name="张三", sender_id="u2",
            session_id="s1", group_name="群1", timestamp=1000, source="weflow-legacy",
        )
        return DedupCheck(msg=msg, title="标题B", is_duplicate=same, candidate=cand)

    def _merge_check(self, same: bool, key_info: str = "价格, 运费") -> MergeCheck:
        head = MergeCard(
            title="团购", desc="团购 价格 运费", key_info="价格", subject="主体X",
            sender_name="张三", session_id="s1", group_name="群1", msg_time=1000,
            source="weflow-legacy", msg_id="m1", source_quote="团购",
        )
        tail = MergeCard(
            title="补充", desc="补充 45元", key_info="45元", subject="主体X",
            sender_name="张三", session_id="s1", group_name="群1", msg_time=1200,
            source="weflow-legacy", msg_id="m2", source_quote="补充",
        )
        check = MergeCheck(same=same, head=head, tail=tail)
        if same:
            check.title = MergeTitleCheck(
                old_title="团购", key_info=key_info, quote="团购\n补充"
            )
        return check

    def test_record_batch_builds_cases(self):
        batch = BatchContext(messages=[], client=Mock())
        batch.dedup_checks = [self._dedup_check(True), self._dedup_check(False)]
        batch.merge_checks = [
            self._merge_check(True),
            self._merge_check(False, key_info=""),  # 无 key_info → 不产 title 用例
        ]
        bench_recorder.record_batch(batch)
        st = bench_recorder.stats()
        assert st["counts"]["dedup"] == 2
        assert st["counts"]["merge"] == 2
        assert st["counts"]["title"] == 1
        assert st["counts"]["classify"] == 0
        # 命中/未命中的期望与判定结论一致
        dedup = bench_recorder._cases["dedup"]
        assert sorted(c["expected"]["same"] for c in dedup) == [False, True]
        assert dedup[0]["query"]["msg_id"] == "m2"
        assert dedup[0]["items"][0]["msg_id"] == "i1"
        merge = bench_recorder._cases["merge"]
        assert sorted(c["expected"]["merge"] for c in merge) == [False, True]
        # title 用例：期望 = 合并后 key_info 关键词，old_title = 重拟前标题
        title = bench_recorder._cases["title"]
        assert title[0]["expected"]["keywords"] == ["价格", "运费"]
        assert title[0]["old_title"] == "团购"
        assert title[0]["message"]["content"] == "团购\n补充"

    def test_dedup_no_candidate_skipped(self):
        msg = InternalMessage(
            msg_id="m", content="c", sender_name="A", sender_id="u",
            session_id="s", group_name="g", timestamp=1, source="weflow-legacy",
        )
        batch = BatchContext(messages=[], client=Mock())
        batch.dedup_checks = [
            DedupCheck(msg=msg, title="t", is_duplicate=False, candidate=None)
        ]
        bench_recorder.record_batch(batch)
        assert bench_recorder.stats()["total"] == 0

    def test_cap_drops_new_records(self):
        with patch.object(bench_recorder, "_MAX_CASES_PER_FEATURE", 2):
            for _ in range(3):
                batch = BatchContext(messages=[], client=Mock())
                batch.dedup_checks = [self._dedup_check(True)]
                bench_recorder.record_batch(batch)
        assert bench_recorder.stats()["counts"]["dedup"] == 2

    async def test_stage_run_records_only_when_enabled(self):
        plugin = BenchmarkPlugin()
        b = BatchContext(messages=[], client=Mock())
        b.dedup_checks = [self._dedup_check(True)]
        ctx = PluginContext(
            config=Settings(
                plugins=[], plugins_required=[], plugin_path=""
            ),
            publish_event=_noop_async,
            subscribe_event=lambda e, h: None,
            register_source=lambda r: None,
            register_stage=lambda s: None,
        )
        await plugin.run(b, ctx)
        assert bench_recorder.stats()["total"] == 0
        bench_recorder.set_enabled(True)
        await plugin.run(b, ctx)
        assert bench_recorder.stats()["total"] == 1

    async def test_export_recorded_writes_and_clears(self):
        batch = BatchContext(messages=[], client=Mock())
        batch.dedup_checks = [self._dedup_check(True)]
        bench_recorder.record_batch(batch)
        result = await bench_recorder.export_recorded()
        assert result["counts"]["dedup"] == 1
        assert result["total"] == 1
        assert set(result["paths"]) == {"dedup"}
        assert Path(result["paths"]["dedup"]).exists()
        # 导出后清空累积器
        assert bench_recorder.stats()["total"] == 0
        cases = await bench_store.list_fromweb("dedup")
        assert len(cases) == 1
        assert cases[0]["expected"]["same"]
        # recorder 复用 store 入口时必须声明自己的来源（对照实验分母的
        # 载体；删掉 recorder 的 origin=recorder 传参此断言即红）
        assert cases[0]["origin"] == "recorder"
        assert cases[0]["batch_fingerprint"]

    async def test_export_empty_keeps_existing_files(self):
        await bench_store.export_fromweb(
            "dedup",
            [{"id": "keep", "items": [{"msg_id": "a", "content": "x"}],
              "query": {"msg_id": "b", "content": "y"},
              "expected": {"same": False}}],
        )
        result = await bench_recorder.export_recorded()
        assert result["paths"] == {}
        assert result["total"] == 0
        cases = await bench_store.list_fromweb("dedup")
        assert [c["id"] for c in cases] == ["keep"]


class TestCrossPathIdentity:
    """跨构造路径的指纹共享边界（纯按 dict 传的断言覆盖不到这一层）。

    指纹是本批用例 id 集的哈希：同一构造路径同批重导必然同指纹；而
    recorder 构造与 cards 构造对**同一底层数据**是否同 id，按功能分界——
    classify/merge 两侧材料都是消息 id 集 → 对齐、跨路径共享；dedup 候选侧
    recorder 用卡片 DB id 而 cards 用 source_msg_id，title 材料形状两侧
    不同（[msg_id, old_title] vs msg_id）→ 不共享，这两类的跨路径同源
    互斥必须由消费侧用入训 id 清单对撞（scripts/eval_denominators.py）。
    各侧材料公式在此钉死：有人改动任一侧 id 口径，本测试即红，强制同步
    store.batch_fingerprint 文档串与架构文档口径——避免「跨路径共享」被
    无声地当成既成事实。
    """

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        bench_recorder.reset()
        yield
        bench_recorder.reset()

    def _row(self, item_id: str, category: str, content: str, **extra: Any) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": item_id,
            "category": category,
            "title": f"标题-{item_id}",
            "source_quote": content,
            "source": "bench",
            "source_msg_id": f"msg-{item_id}",
            "session_id": "s1",
            "source_group": "测试群",
            "msg_time": 1000,
            "start": "2026-04-20 19:00",
            "end": "",
            "extra_times": "",
            "image_urls": "",
            "article_url": "",
            "sender_name": "张三",
            "key_info": "k",
            "subject": "主体",
        }
        row.update(extra)
        return row

    def _msg(self, msg_id: str, content: str) -> InternalMessage:
        return InternalMessage(
            msg_id=msg_id, content=content, sender_name="张三", sender_id="u1",
            session_id="s1", group_name="测试群", timestamp=1000, source="bench",
        )

    def test_classify_identity_aligned_across_builders(self):
        rows = [self._row("db1", "活动通知", "内容一"), self._row("db2", "交易", "内容二")]
        cards_cases = bench_store.build_classify_cases_from_rows(rows)
        assert cards_cases
        batch = BatchContext(
            messages=[self._msg("msg-db1", "内容一"), self._msg("msg-db2", "内容二")],
            client=Mock(),
        )
        batch.classify_checks = [
            ClassifyObservation(msg_index=0, outcome="include", category="活动通知"),
            ClassifyObservation(msg_index=1, outcome="include", category="交易"),
        ]
        assert bench_recorder.build_classify_cases(batch) == 2
        rec_cases = bench_recorder._cases["classify"]
        assert sorted(c["id"] for c in rec_cases) == sorted(c["id"] for c in cards_cases)
        assert bench_store.batch_fingerprint(rec_cases) == bench_store.batch_fingerprint(
            cards_cases
        )

    def test_dedup_candidate_identity_diverges(self):
        row_a = self._row("db1", "活动通知", "内容", content_hash="h1")
        row_b = self._row("db2", "活动通知", "内容", content_hash="h1")
        cards_cases = bench_store.build_dedup_cases_from_rows([row_a, row_b])
        assert cards_cases
        cand = DedupCandidate(
            item_id="db1", title="标题-db1", source_quote="内容",
            source="bench", image_urls=[],
        )
        check = DedupCheck(
            msg=self._msg("msg-db2", "内容"), title="标题-db2",
            is_duplicate=True, candidate=cand,
        )
        rec_case = bench_recorder.build_dedup_case(check)
        assert rec_case is not None
        assert rec_case["id"] == bench_store.stable_case_id("dedup", ["db1", "msg-db2"])
        assert cards_cases[0]["id"] == bench_store.stable_case_id(
            "dedup", ["msg-db1", "msg-db2"]
        )
        assert rec_case["id"] != cards_cases[0]["id"]

    def test_unknown_dedup_judgment_not_exported(self):
        """判官结论未知（judgment_known=False）不得导出为 expected.same=false。

        管道在判官票全部失败时保守判「不重复」，但这是未知结论而非确定负例；
        导出成负例会把未知当训练真值（回归见本用例）。
        """
        cand = DedupCandidate(
            item_id="db1", title="标题-db1", source_quote="内容",
            source="bench", image_urls=[],
        )
        unknown = DedupCheck(
            msg=self._msg("msg-db2", "内容"), title="标题-db2",
            is_duplicate=False, candidate=cand, judgment_known=False,
        )
        assert bench_recorder.build_dedup_case(unknown) is None
        known = DedupCheck(
            msg=self._msg("msg-db2", "内容"), title="标题-db2",
            is_duplicate=False, candidate=cand,
        )
        assert bench_recorder.build_dedup_case(known) is not None

    def test_title_identity_diverges_across_builders(self):
        row = self._row("db2", "活动通知", "内容", key_info="价格, 运费")
        cards_cases = bench_store.build_title_cases_from_rows([row])
        assert cards_cases
        head = MergeCard(
            title="旧标题", desc="旧标题 内容", key_info="价格", subject="主体X",
            sender_name="张三", session_id="s1", group_name="群1", msg_time=1000,
            source="bench", msg_id="msg-db1", source_quote="内容一",
        )
        tail = MergeCard(
            title="补充", desc="补充 内容", key_info="价格, 运费", subject="主体X",
            sender_name="张三", session_id="s1", group_name="群1", msg_time=1200,
            source="bench", msg_id="msg-db2", source_quote="内容二",
        )
        check = MergeCheck(same=True, head=head, tail=tail)
        check.title = MergeTitleCheck(old_title="旧标题", key_info="价格, 运费", quote="旧标题\n补充")
        rec_case = bench_recorder.build_title_case(check)
        assert rec_case is not None
        assert rec_case["id"] == bench_store.stable_case_id("title", ["msg-db2", "旧标题"])
        assert cards_cases[0]["id"] == bench_store.stable_case_id("title", "msg-db2")
        assert rec_case["id"] != cards_cases[0]["id"]


class TestRecordEndpoints:
    """记录端点：开关/状态/清空/导出（临时目录，不触碰应用库）。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        bench_recorder.reset()
        self._tmp = tempfile.TemporaryDirectory()
        store_patcher = patch.object(paths, "benchmark_cases_dir", return_value=Path(self._tmp.name))
        store_patcher.start()
        yield
        bench_recorder.reset()
        store_patcher.stop()
        self._tmp.cleanup()
    def _batch_with_dedup(self) -> BatchContext:
        cand = DedupCandidate(item_id="i1", title="标题A", source_quote="内容A")
        msg = InternalMessage(
            msg_id="m2", content="内容B", sender_name="张三", sender_id="u2",
            session_id="s1", group_name="群1", timestamp=1000, source="weflow-legacy",
        )
        batch = BatchContext(messages=[], client=Mock())
        batch.dedup_checks = [
            DedupCheck(msg=msg, title="标题B", is_duplicate=True, candidate=cand)
        ]
        return batch

    async def test_record_toggle_status_and_clear(self):
        st = await bench_router.record_status()
        assert not st["enabled"]
        st = await bench_router.set_record(RecordBody(enabled=True))
        assert st["enabled"]
        assert st["total"] == 0
        bench_recorder.record_batch(self._batch_with_dedup())
        st = await bench_router.record_status()
        assert st["counts"]["dedup"] == 1
        res = await bench_router.clear_record()
        assert res["cleared"] == 1
        assert (await bench_router.record_status())["total"] == 0

    async def test_export_recorded_endpoint(self):
        bench_recorder.record_batch(self._batch_with_dedup())
        result = await bench_router.export_recorded()
        assert result["total"] == 1
        assert "dedup" in result["paths"]
        assert (await bench_router.record_status())["total"] == 0


class BuildCasesTest(unittest.TestCase):
    """设置导出：items 行 → 四类用例（纯函数）。"""

    def _row(self, item_id: str, category: str, content: str, **extra: Any) -> dict:
        row: dict[str, Any] = {
            "id": item_id,
            "category": category,
            "title": f"标题-{item_id}",
            "source_quote": content,
            "source": "bench",
            "source_msg_id": f"msg-{item_id}",
            "session_id": "s1",
            "source_group": "测试群",
            "msg_time": 1000,
            "start": "2026-04-20 19:00",
            "end": "",
            "extra_times": "",
            "image_urls": "",
            "article_url": "",
            "sender_name": "张三",
            "key_info": "k",
            "subject": "主体",
        }
        row.update(extra)
        return row

    def test_basic_batch(self):
        rows = [
            self._row("i1", "活动通知", "活动内容一"),
            self._row("i2", "交易", "交易内容二"),
            self._row("i3", "", "无类别应跳过"),
        ]
        cases = bench_store.build_classify_cases_from_rows(rows)
        assert len(cases) == 1
        case = cases[0]
        assert len(case["messages"]) == 2
        assert len(case["expected"]) == 2
        assert case["expected"][0]["index"] == 0
        assert case["expected"][0]["category"] == "活动通知"
        assert case["expected"][0]["start"] == "2026-04-20 19:00"
        assert case["expected"][1]["index"] == 1
        assert case["expected"][1]["category"] == "交易"
        assert case["messages"][0]["content"] == "活动内容一"
        assert "由设置导出" in case["note"]

    def test_batch_split_over_cap(self):
        rows = [self._row(f"i{i}", "活动通知", f"内容{i}") for i in range(105)]
        cases = bench_store.build_classify_cases_from_rows(rows)
        assert len(cases) == 2
        assert len(cases[0]["messages"]) == 100
        assert len(cases[1]["messages"]) == 5
        # 第二用例的期望 index 重新从 0 计
        assert cases[1]["expected"][0]["index"] == 0

    def test_empty_rows(self):
        assert bench_store.build_classify_cases_from_rows([]) == []

    def test_classify_ignored_as_noise(self):
        # 已忽略卡片 = AI 误分类的闲聊（人工标记应丢弃）：进入 messages、
        # 不写期望（模型不应输出分类结果）；无类别/有类别均一样
        rows = [
            self._row("i1", "活动通知", "活动内容一"),
            self._row("i2", "活动通知", "闲聊内容", is_verified=-1),
            self._row("i3", "", "无类别闲聊", is_verified=-1),
        ]
        cases = bench_store.build_classify_cases_from_rows(rows)
        assert len(cases) == 1
        case = cases[0]
        assert len(case["messages"]) == 3
        assert [m["msg_id"] for m in case["messages"]] == ["msg-i1", "msg-i2", "msg-i3"]
        assert len(case["expected"]) == 1
        assert case["expected"][0]["index"] == 0
        assert case["expected"][0]["category"] == "活动通知"
        assert "含 2 条噪声（已忽略）" in case["note"]

    def test_ignored_excluded_from_title_dedup_merge(self):
        # 噪声（已忽略）不作 title/dedup/merge 期望：仅有效卡片参与配对
        rows = [
            self._row("i1", "活动通知", "内容A", content_hash="ha", msg_time=1000,
                      session_id="s1", subject="主体X", sender_name="张三"),
            self._row("i2", "活动通知", "内容B", content_hash="ha", msg_time=1100,
                      session_id="s1", subject="主体X", sender_name="张三",
                      is_verified=-1),
            self._row("i3", "活动通知", "内容C", content_hash="hb", msg_time=1200,
                      session_id="s1", subject="主体X", sender_name="张三"),
        ]
        # title：i1 与 i3（均有默认 key_info="k" → 关键词用例）；i2 排除
        titles = bench_store.build_title_cases_from_rows(rows)
        assert len(titles) == 2
        assert "msg-i2" not in [t["message"]["msg_id"] for t in titles]
        # dedup：同 hash 共存对只有 i1/i3 之一（i2 被排除）→ 无 same=true 对
        dedups = bench_store.build_dedup_cases_from_rows(rows)
        assert dedups == []
        # merge：同会话同主体相邻对只有 i1/i3（时间窗内）→ i2 被排除
        merges = bench_store.build_merge_cases_from_rows(rows)
        assert len(merges) == 1
        assert merges[0]["head"]["msg_id"] == "msg-i1"
        assert merges[0]["tail"]["msg_id"] == "msg-i3"

    def test_title_cases(self):
        rows = [
            self._row("i1", "活动通知", "内容一", key_info="十佳歌手, 报名"),
            self._row("i2", "交易", "内容二", key_info=""),  # 无 key_info → 期望标题
            self._row("i3", "", "无类别跳过", key_info="x"),
        ]
        cases = bench_store.build_title_cases_from_rows(rows)
        assert len(cases) == 2
        kw_case = next(c for c in cases if "keywords" in c["expected"])
        assert kw_case["expected"]["keywords"] == ["十佳歌手", "报名"]
        assert kw_case["old_title"] == "标题-i1"
        assert kw_case["key_info"] == "十佳歌手, 报名"
        title_case = next(c for c in cases if "title" in c["expected"])
        assert title_case["expected"]["title"] == "标题-i2"

    def test_dedup_cases(self):
        rows = [
            self._row("a", "活动通知", "内容A", content_hash="ha", msg_time=1000),
            self._row("b", "活动通知", "内容B", content_hash="ha", msg_time=1100),
            self._row("c", "交易", "内容C", content_hash="hc", msg_time=1200),
            self._row("d", "", "无类别跳过", content_hash="hd", msg_time=1300),
        ]
        cases = bench_store.build_dedup_cases_from_rows(rows)
        trues = [c for c in cases if c["expected"]["same"]]
        falses = [c for c in cases if not c["expected"]["same"]]
        # 同 content_hash 共存对 → same=true（首条为 items，其余为 query）
        assert len(trues) == 1
        assert trues[0]["items"][0]["msg_id"] == "msg-a"
        assert trues[0]["query"]["msg_id"] == "msg-b"
        # 时间相邻且类别不同（b-活动 与 c-交易）→ same=false；同类别对跳过
        assert len(falses) == 1
        assert falses[0]["items"][0]["msg_id"] == "msg-b"
        assert falses[0]["query"]["msg_id"] == "msg-c"

    def test_dedup_same_hash_pair_not_conflicting(self):
        # 同 hash 但类别不同：true 对导出，false 对跳过（不产生矛盾期望）
        rows = [
            self._row("a", "活动通知", "内容A", content_hash="hx", msg_time=1000),
            self._row("b", "交易", "内容B", content_hash="hx", msg_time=1100),
        ]
        cases = bench_store.build_dedup_cases_from_rows(rows)
        assert len(cases) == 1
        assert cases[0]["expected"]["same"]

    def test_merge_cases(self):
        rows = [
            # 同会话同类别同主体同发送者、窗内 → merge=true
            self._row("h1", "活动通知", "片段一", session_id="s1", subject="主体X",
                      sender_name="张三", msg_time=1000, content_hash="x1"),
            self._row("t1", "活动通知", "片段二", session_id="s1", subject="主体X",
                      sender_name="张三", msg_time=1500, content_hash="x2"),
            # 同会话同类别、主体均非空且不同 → merge=false
            self._row("h2", "交易", "甲物", session_id="s1", subject="甲",
                      sender_name="李四", msg_time=1000, content_hash="x3"),
            self._row("t2", "交易", "乙物", session_id="s1", subject="乙",
                      sender_name="李四", msg_time=1500, content_hash="x4"),
            # 同 content_hash 对（去重场景，非合并场景）→ 跳过
            self._row("h3", "学术", "同hash一", session_id="s2", subject="丙",
                      sender_name="王五", msg_time=1000, content_hash="x5"),
            self._row("t3", "学术", "同hash二", session_id="s2", subject="丙",
                      sender_name="王五", msg_time=1500, content_hash="x5"),
            # 主体缺失的歧义对 → 跳过
            self._row("h4", "实习", "无主体一", session_id="s3", subject="",
                      sender_name="赵六", msg_time=1000, content_hash="x7"),
            self._row("t4", "实习", "无主体二", session_id="s3", subject="",
                      sender_name="赵六", msg_time=1500, content_hash="x8"),
            # 时间窗外（>10 分钟）→ 跳过
            self._row("h5", "活动通知", "窗外一", session_id="s4", subject="丁",
                      sender_name="钱七", msg_time=1000, content_hash="x9"),
            self._row("t5", "活动通知", "窗外二", session_id="s4", subject="丁",
                      sender_name="钱七", msg_time=1000 + 601, content_hash="x10"),
            # 同主体不同发送者（一买一卖歧义）→ 跳过
            self._row("h6", "交易", "买", session_id="s5", subject="书",
                      sender_name="甲A", msg_time=1000, content_hash="x11"),
            self._row("t6", "交易", "卖", session_id="s5", subject="书",
                      sender_name="乙B", msg_time=1200, content_hash="x12"),
        ]
        with patch.object(config, "merge_window_minutes", 10):
            cases = bench_store.build_merge_cases_from_rows(rows)
        trues = [c for c in cases if c["expected"]["merge"]]
        falses = [c for c in cases if not c["expected"]["merge"]]
        assert len(trues) == 1
        assert trues[0]["head"]["msg_id"] == "msg-h1"
        assert trues[0]["tail"]["msg_id"] == "msg-t1"
        assert len(falses) == 1
        assert falses[0]["head"]["msg_id"] == "msg-h2"
        assert falses[0]["tail"]["msg_id"] == "msg-t2"


def test_recorded_export_toast_includes_classification_count() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("JavaScript 运行时不可用")
    source = (Path(__file__).resolve().parent.parent / "briefdesk/plugins/benchmark/ui/ui.js").read_text(encoding="utf-8")
    assert "recordedCountsText(data.counts || {})" in source
    start = source.index("  function recordedCountsText(c)")
    end = source.index("\n  }", start) + len("\n  }")
    code = source[start:end] + "\nprocess.stdout.write(recordedCountsText({classify:3}));"
    result = subprocess.run([node, "-e", code], capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    assert result.stdout == "分类3 / 去重0 / 合并0 / 附着0 / 标题0"


class TestImportCurrent:
    """POST /api/benchmark/import-current：导出四类 cases/*.fromweb.json（内存连接）。"""

    # 夹具覆盖四类用例的全部推导路径（详见各断言）：
    # r1 活动通知；r2 无类别（跳过）；r3/r4 同 content_hash 共存（dedup=true）；
    # r5/r6 同会话同主体同发送者相邻片段（merge=true，r6 无 key_info）；
    # r7/r8 同会话不同主体相邻卡片（merge=false）；
    # r9 已忽略（is_verified=-1，AI 误分类的闲聊）→ classify 噪声样本，
    #    title/dedup/merge 全部排除。
    _FIXTURE: ClassVar[list[dict[str, Any]]] = [
        {"category": "活动通知", "title": "十佳歌手大赛报名",
         "key_info": "十佳歌手, 报名", "sender_name": "张三",
         "source_quote": "十佳歌手大赛报名啦", "source_group": "群1", "subject": "主体A",
         "source": "bench", "source_msg_id": "m1", "session_id": "s1", "msg_time": 1000,
         "is_verified": 0, "content_hash": "h1"},
        {"category": "", "title": "无类别",
         "key_info": "", "sender_name": "B", "source_quote": "闲聊",
         "source_group": "群1", "subject": "", "source": "bench",
         "source_msg_id": "m2", "session_id": "s1", "msg_time": 1100,
         "is_verified": 0, "content_hash": "h2"},
        {"category": "交易", "title": "出二手自行车",
         "key_info": "自行车, 二手", "sender_name": "李四",
         "source_quote": "出二手自行车八成新", "source_group": "群1", "subject": "主体B",
         "source": "bench", "source_msg_id": "m3", "session_id": "s1", "msg_time": 1200,
         "is_verified": 0, "content_hash": "h3"},
        {"category": "交易", "title": "出二手自行车",
         "key_info": "自行车, 二手", "sender_name": "李四",
         "source_quote": "出二手自行车八成新", "source_group": "群1", "subject": "主体B",
         "source": "bench", "source_msg_id": "m4", "session_id": "s1", "msg_time": 1250,
         "is_verified": 0, "content_hash": "h3"},
        {"category": "活动通知", "title": "十佳歌手大赛报名",
         "key_info": "十佳歌手, 报名", "sender_name": "王五",
         "source_quote": "十佳歌手大赛开始报名", "source_group": "群2",
         "subject": "校园十佳歌手大赛", "source": "bench",
         "source_msg_id": "m5", "session_id": "s2", "msg_time": 2000,
         "is_verified": 0, "content_hash": "h5"},
        {"category": "活动通知", "title": "十佳歌手报名截止",
         "key_info": "", "sender_name": "王五",
         "source_quote": "补充：报名截止4月15日", "source_group": "群2",
         "subject": "校园十佳歌手大赛", "source": "bench",
         "source_msg_id": "m6", "session_id": "s2", "msg_time": 2300,
         "is_verified": 0, "content_hash": "h6"},
        {"category": "交易", "title": "出二手自行车",
         "key_info": "自行车", "sender_name": "赵六",
         "source_quote": "出自行车150元", "source_group": "群3", "subject": "自行车",
         "source": "bench", "source_msg_id": "m7", "session_id": "s3", "msg_time": 3000,
         "is_verified": 0, "content_hash": "h7"},
        {"category": "交易", "title": "收考研数学书",
         "key_info": "考研数学", "sender_name": "钱七",
         "source_quote": "收考研数学复习全书", "source_group": "群3", "subject": "考研书",
         "source": "bench", "source_msg_id": "m8", "session_id": "s3", "msg_time": 3500,
         "is_verified": 0, "content_hash": "h8"},
        {"category": "活动通知", "title": "闲聊误分类",
         "key_info": "", "sender_name": "C", "source_quote": "今天天气不错",
         "source_group": "群1", "subject": "", "source": "bench",
         "source_msg_id": "m9", "session_id": "s1", "msg_time": 1050,
         "is_verified": -1, "content_hash": "h9"},
    ]

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cases_dir = Path(self._tmp.name)
        store_patcher = patch.object(paths, "benchmark_cases_dir", return_value=self.cases_dir)
        store_patcher.start()
        self.conn = await aiosqlite.connect(":memory:")
        self.conn.row_factory = aiosqlite.Row
        await init_schema(self.conn)
        self.patcher = patch.object(briefdesk_db, "get_db", new=AsyncMock(return_value=self.conn))
        self.patcher.start()
        for row in self._FIXTURE:
            await insert_item(row)
        yield
        self.patcher.stop()
        await self.conn.close()
        store_patcher.stop()
        self._tmp.cleanup()

    async def test_import_current_preserves_non_head_and_absorbed_members(self, monkeypatch):
        row = await briefdesk_db._fetchone(self.conn, "SELECT id FROM items WHERE source_msg_id='m5'")
        assert row is not None
        await self.conn.executemany(
            "INSERT INTO burst_members (burst_id,item_id,source,msg_id,member_idx,created_at) VALUES (?,?,?,?,?,?)",
            [("fixture-burst", row["id"], "bench", mid, index, "2026-01-01") for index, mid in enumerate(("m5-tail", "absorbed-message"), 1)],
        )
        await self.conn.commit()

        def build_classify(rows):
            assert not briefdesk_db.storage_lock.locked()
            return bench_store.build_classify_cases_from_rows(rows)

        monkeypatch.setitem(bench_store.CASE_BUILDERS, "classify", build_classify)
        with patch.object(config, "merge_window_minutes", 10):
            result = await bench_router.import_current_list(
                category=None, verified="unverified", q=None, source_group=None,
                min_msg_time=None, hide_expired=False, filter_now=None,
            )
        features = ("classify", "dedup", "merge", "title")
        assert set(result["paths"]) == set(features)
        for feature in features:
            path = self.cases_dir / f"{feature}.fromweb.json"
            assert Path(result["paths"][feature]) == path
            payload = json.loads(path.read_text(encoding="utf-8"))
            assert payload["feature"] == feature
            found = []
            for case in payload["cases"]:
                assert case["source_kind"] == "real" and case["origin"] == "cards"
                messages = case.get("messages", []) if feature == "classify" else case.get("items", []) + ([case["query"]] if "query" in case else []) if feature == "dedup" else [case["head"], case["tail"]] if feature == "merge" else [case["message"]]
                found.extend(message for message in messages if message.get("source_msg_id") == "m5")
            assert found, feature
            for message in found:
                assert set(message["member_msg_ids"]) == {"m5", "m5-tail", "absorbed-message"}
                assert message["session_id"] == "s2" and message["source"] == "bench"

    @pytest.mark.parametrize(
        "merge_expected", [True, False], ids=["same-subject", "different-subject"]
    )
    async def test_import_current_pairs_merge_only_within_source(self, merge_expected):
        templates = self._FIXTURE[4:6] if merge_expected else self._FIXTURE[6:8]
        sources = ("qqflow", "weflow")
        expected_contents = {}
        # 时间交错时，漏掉来源的分组会把跨源卡配在一起，并漏掉合法同源对。
        for source_index, source in enumerate(sources):
            for part, template in enumerate(templates):
                msg_id = f"{source}-part-{part}"
                content = f"{source} 示例：{template['source_quote']}"
                expected_contents[msg_id] = content
                item_id = await insert_item({
                    **template, "source": source, "source_msg_id": msg_id,
                    "session_id": "shared-session", "source_group": "配对测试群",
                    "msg_time": 4000 + part * 200 + source_index * 100,
                    "source_quote": content, "content_hash": f"{source}-hash-{part}",
                })
                await self.conn.executemany(
                    "INSERT INTO burst_members (burst_id,item_id,source,msg_id,member_idx,created_at) VALUES (?,?,?,?,?,?)",
                    [(msg_id, item_id, source, f"{msg_id}-{suffix}", index, "2026-01-01")
                     for index, suffix in enumerate(("burst", "absorbed"), 1)],
                )
        await self.conn.commit()

        with patch.object(config, "merge_window_minutes", 10):
            result = await bench_router.import_current_list(
                category=None, verified="unverified", q=None, source_group="配对测试群",
                min_msg_time=None, hide_expired=False, filter_now=None,
            )
        payload = json.loads(Path(result["paths"]["merge"]).read_text(encoding="utf-8"))
        cases = payload["cases"]
        for case in cases:
            assert case["head"]["source"] == case["tail"]["source"]
            assert case["expected"] == {"merge": merge_expected}
            assert case["source_kind"] == "real" and case["origin"] == "cards"
            for message in (case["head"], case["tail"]):
                msg_id = message["source_msg_id"]
                assert message["content"] == expected_contents[msg_id]
                assert message["session_id"] == "shared-session"
                assert message["member_msg_ids"] == [msg_id, f"{msg_id}-burst", f"{msg_id}-absorbed"]
                assert message["burst_msg_ids"] == message["member_msg_ids"]
                assert message["is_burst"] is True
        assert result["cards"] == 4 and result["counts"]["merge"] == len(cases) == 2
        assert {(case["head"]["source_msg_id"], case["tail"]["source_msg_id"]) for case in cases} == {
            (f"{source}-part-0", f"{source}-part-1") for source in sources
        }

    async def test_import_current_keeps_snapshot_during_absorption(self, monkeypatch):
        common = {
            "source": "bench", "session_id": "demo", "source_group": "示例群",
            "category": "活动通知",
        }
        survivor = await insert_item({
            **common, "source_msg_id": "original", "title": "读书会", "msg_time": 4000,
            "source_quote": "读书会报名",
        })
        quote = "地点调整\n改在图书馆"
        absorbed, inserted = await briefdesk_db.insert_item_with_burst_markers(
            {**common, "source_msg_id": "head", "title": "地点调整", "msg_time": 4100,
             "source_quote": quote},
            [("bench", "head", "地点调整"), ("bench", "tail", "改在图书馆")],
            burst_id="head",
        )
        assert inserted
        lock = briefdesk_db.storage_lock
        # 竞争会把全局锁绑定到当前测试的事件循环，结束时还原。
        monkeypatch.setattr(lock, "_loop", None)
        ready = asyncio.Event()

        async def absorb():
            # 持锁时让导出继续读；未持锁时先完成吸收，确定性复现旧正文配空成员。
            if lock.locked():
                ready.set()
            async with lock:
                await briefdesk_db.merge_absorbed_item(
                    survivor, absorbed, absorb_source="bench", absorb_msg_id="head",
                    title="读书会地点调整", key_info="", source_quote="读书会报名\n" + quote,
                    subject="", start="", end="", msg_time=4100, image_urls="",
                )
            ready.set()

        async def read_page(**kwargs):
            kwargs["limit"] = 2  # 首页恰好读到两张待合并卡，后续仍须翻页并查询忽略视图。
            page = await briefdesk_db.get_items_page(**kwargs)
            if kwargs["verified"] == "unverified" and kwargs["offset"] == 0:
                assert page["items"][0]["id"] == absorbed
                writers.create_task(absorb())
                await ready.wait()
            return page

        monkeypatch.setattr(bench_router, "get_items_page", read_page)
        async with asyncio.TaskGroup() as writers:
            result = await bench_router.import_current_list(
                category=None, verified="unverified", q=None, source_group=None,
                min_msg_time=None, hide_expired=False, filter_now=None,
            )
        members = await briefdesk_db.get_item_member_msg_ids([absorbed, survivor])
        assert members[absorbed] == ()
        assert set(members[survivor]) == {"original", "head", "tail"}
        assert result["cards"] == 10 and result["noise"] == 1
        titles = json.loads(Path(result["paths"]["title"]).read_text(encoding="utf-8"))
        messages = {c["message"]["source_msg_id"]: c["message"] for c in titles["cases"]}
        assert messages["head"]["content"] == quote
        assert messages["head"]["member_msg_ids"] == ["head", "tail"]
        assert messages["head"]["is_burst"] is True
        assert messages["original"]["content"] == "读书会报名"
        assert messages["original"]["member_msg_ids"] == ["original"]

    async def test_import_current_rejects_vanished_card_before_export(self, monkeypatch):
        from fastapi import HTTPException

        # 模拟绕过应用锁的删除，真实查询仍会为已消失的忽略卡返回空元组。
        async def delete_before_lookup(item_ids):
            ignored = await briefdesk_db.get_items(verified="ignored")
            assert await briefdesk_db.delete_items([ignored[0]["id"]]) == 1
            return await briefdesk_db.get_item_member_msg_ids(item_ids)

        monkeypatch.setattr(bench_router, "get_item_member_msg_ids", delete_before_lookup)
        with pytest.raises(HTTPException) as exc:
            await bench_router.import_current_list(
                category=None, verified="unverified", q=None, source_group=None,
                min_msg_time=None, hide_expired=False, filter_now=None,
            )
        assert exc.value.status_code == 409
        assert not briefdesk_db.storage_lock.locked()
        assert not list(self.cases_dir.iterdir())

    async def test_import_current_exports_four_features(self):
        # 直接调用 handler：Query 默认值需显式传 None（FastAPI 层会注入真实值）
        # 合并配对窗固定 10 分钟（m5→m6 差 300s、m7→m8 差 500s，均在窗内）
        with patch.object(config, "merge_window_minutes", 10):
            result = await bench_router.import_current_list(
                category=None, verified="unverified", q=None, source_group=None,
                min_msg_time=None, hide_expired=False, filter_now=None,
            )
        assert result["counts"] == {"classify": 1, "dedup": 4, "merge": 2, "title": 7}
        assert result["total"] == 14
        assert result["cards"] == 8  # 有效卡片（忽略行不计入）
        assert result["messages"] == 8  # classify 消息数（7 正样本 + 1 噪声）
        assert result["noise"] == 1  # 已忽略卡片 → classify 噪声样本
        assert result["skipped_no_category"] == 1
        # 四个文件全部导出且计数一致
        assert set(result["paths"]) == {"classify", "dedup", "merge", "title"}
        for f in ("classify", "dedup", "merge", "title"):
            path = self.cases_dir / f"{f}.fromweb.json"
            assert Path(result["paths"][f]) == path
            raw = json.loads(path.read_text(encoding="utf-8"))
            assert raw["feature"] == f
            assert len(raw["cases"]) == result["counts"][f]
        # 抽查各功能期望推导（items 分页为 msg_time DESC，首条消息是 m8 交易卡）
        cls = json.loads((self.cases_dir / "classify.fromweb.json").read_text(encoding="utf-8"))
        assert len(cls["cases"][0]["messages"]) == 8
        cats = sorted(e["category"] for e in cls["cases"][0]["expected"])
        assert cats == ["交易"] * 4 + ["活动通知"] * 3
        # 已忽略卡片（m9 闲聊）进入 messages 但无期望（噪声样本，模型不应分类）
        noise_msgs = [
            m for m in cls["cases"][0]["messages"] if m["msg_id"] == "m9"
        ]
        assert len(noise_msgs) == 1
        expected_indexes = [e["index"] for e in cls["cases"][0]["expected"]]
        noise_index = cls["cases"][0]["messages"].index(noise_msgs[0])
        assert noise_index not in expected_indexes
        assert "含 1 条噪声（已忽略）" in cls["cases"][0]["note"]
        # title/dedup/merge 排除噪声行：m9 不出现
        tt2 = json.loads((self.cases_dir / "title.fromweb.json").read_text(encoding="utf-8"))
        assert "m9" not in [c["message"]["msg_id"] for c in tt2["cases"]]
        dd2 = json.loads((self.cases_dir / "dedup.fromweb.json").read_text(encoding="utf-8"))
        assert "m9" not in [m["msg_id"] for c in dd2["cases"] for m in c["items"] + [c["query"]]]
        mg2 = json.loads((self.cases_dir / "merge.fromweb.json").read_text(encoding="utf-8"))
        assert "m9" not in [m["msg_id"] for c in mg2["cases"] for m in (c["head"], c["tail"])]
        dd = json.loads((self.cases_dir / "dedup.fromweb.json").read_text(encoding="utf-8"))
        assert sorted(c["expected"]["same"] for c in dd["cases"]) == [False, False, False, True]
        mg = json.loads((self.cases_dir / "merge.fromweb.json").read_text(encoding="utf-8"))
        assert sorted(c["expected"]["merge"] for c in mg["cases"]) == [False, True]
        tt = json.loads((self.cases_dir / "title.fromweb.json").read_text(encoding="utf-8"))
        title_only = [c["expected"] for c in tt["cases"] if "title" in c["expected"]]
        assert title_only == [{"title": "十佳歌手报名截止"}]  # r6 无 key_info
        all_kw = [tuple(c["expected"]["keywords"]) for c in tt["cases"] if "keywords" in c["expected"]]
        assert len(all_kw) == 6
        assert ("自行车", "二手") in all_kw
        assert ("十佳歌手", "报名") in all_kw
        assert ("考研数学",) in all_kw

    async def test_import_current_no_cases_skips_export(self):
        # 预置一份用例文件；空结果导出不得覆盖它
        await bench_store.export_fromweb(
            "classify",
            [{"id": "keep", "messages": [{"msg_id": "m", "content": "活动"}],
              "expected": [{"index": 0, "category": "活动通知"}]}],
        )
        result = await bench_router.import_current_list(
            category=None, verified="unverified", q="绝无匹配的关键词",
            source_group=None, min_msg_time=None, hide_expired=False, filter_now=None,
        )
        assert result["counts"] == {"classify": 0, "dedup": 0, "merge": 0, "title": 0}
        assert result["total"] == 0
        assert result["paths"] == {}
        cases = await bench_store.list_fromweb("classify")
        assert [c["id"] for c in cases] == ["keep"]


class TestRunFlow:
    """运行编排：零用例路径不触发 AI、状态/报告端点可用。"""

    @pytest.fixture(autouse=True)
    async def _autouse_setup(self):
        from types import SimpleNamespace

        from briefdesk.plugins.benchmark import supervisor

        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cases_dir = Path(self._tmp.name) / "cases"
        cases_dir.mkdir()
        run_root = Path(self._tmp.name) / "runs"
        run_root.mkdir()
        store_patcher = patch.object(paths, "benchmark_cases_dir", return_value=cases_dir)
        store_patcher.start()
        # 快照源与运行根都必须钉住：默认值分别指向用户用例目录与用户缓存目录，
        # 前者会快照用户导出的真实用例（真发 AI 请求），后者会把产物写进真实用户目录
        cases_patcher = patch.object(supervisor, "_cases_sources", return_value=(cases_dir,))
        run_root_patcher = patch.object(supervisor, "_runs_root", return_value=run_root)
        cases_patcher.start()
        run_root_patcher.start()
        settings_patcher = patch.object(
            supervisor,
            "_settings",
            lambda: SimpleNamespace(
                pause_pipeline=False,
                keep_runs=5,
                run_timeout_seconds=0,
                run_stall_seconds=600,
            ),
        )
        settings_patcher.start()
        self.supervisor = supervisor
        supervisor._current = None
        supervisor._last = None
        self.conn = await aiosqlite.connect(":memory:")
        self.conn.row_factory = aiosqlite.Row
        await init_schema(self.conn)
        self.patcher = patch.object(briefdesk_db, "get_db", new=AsyncMock(return_value=self.conn))
        self.patcher.start()
        yield
        await supervisor.stop_all()
        supervisor._current = None
        supervisor._last = None
        self.patcher.stop()
        await self.conn.close()
        settings_patcher.stop()
        run_root_patcher.stop()
        cases_patcher.stop()
        store_patcher.stop()
        self._tmp.cleanup()
    async def test_start_run_with_no_cases_completes(self):
        from fastapi import HTTPException

        resp = await bench_router.start_run(None)
        assert resp["started"]
        assert resp["run_id"]
        # 等待子进程跑完（零用例 → 无 AI 调用，只剩启动开销）
        for _ in range(400):
            state = await bench_router.run_status()
            if not state["running"]:
                break
            await asyncio.sleep(0.05)
        assert not state["running"]
        assert "run_id" in state
        assert isinstance(state["elapsed_sec"], float)
        # 子进程运行天然落盘：零用例也产出报告（features 为空），/report 可读
        report = await bench_router.latest_json_report()
        assert json.loads(report.body)["features"] == {}
        # 取消是幂等的：没在跑就如实说没在跑
        assert await bench_router.cancel_run() == {
            "cancelled": False,
            "reason": "not_running",
        }
        # 未知功能拒绝
        with pytest.raises(HTTPException):
            await bench_router.start_run(RunBody(features=["nope"]))


class TestCasesEndpoint:
    """用例端点参数校验（?feature= 未知值拒绝）。"""

    async def test_unknown_feature_rejected(self):
        from fastapi import HTTPException

        with pytest.raises(HTTPException):
            await bench_router.list_cases(feature="nope")
        with pytest.raises(HTTPException):
            await bench_router.remove_all_cases(feature="nope")


class _FakeProc:
    """假子进程句柄：只提供监控与取消会用到的成员（terminate 后立刻置退出码）。"""

    def __init__(self) -> None:
        self.returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = 1

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int | None:
        return self.returncode


class TestTeardownStopsRun:
    """关闭期收口：插件 teardown 必须把运行先停下来（两种模式都要管）。

    Web benchmark 由 supervisor 管理独立 runner 子进程；CLI benchmark 则在自身进程
    内使用临时库。两条路径共享 benchmark engine，但隔离机制不同。
    """

    async def test_teardown_stops_running_benchmark(self):
        """teardown → stop_all → cancel → 等收尾。

        运行用假句柄钉在「已起、未退出」上：空用例的真子进程不到一秒就跑完，
        等不到 teardown 就已经不在跑了，断言会退化成恒真。
        """
        from types import SimpleNamespace

        from briefdesk.plugins.benchmark import supervisor

        plugin = BenchmarkPlugin()

        async def _spawn(run) -> None:
            run.proc = _FakeProc()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            settings = patch.object(
                supervisor,
                "_settings",
                lambda: SimpleNamespace(
                    pause_pipeline=False,
                    keep_runs=5,
                    run_timeout_seconds=0,
                    run_stall_seconds=600,
                ),
            )
            root = patch.object(supervisor, "_runs_root", return_value=Path(tmp))
            spawn = patch.object(supervisor, "_spawn", new=_spawn)
            with settings, root, spawn:
                supervisor._current = None
                await supervisor.start(["dedup"])
                assert supervisor.is_running()
                await plugin.teardown()
                assert not supervisor.is_running(), "teardown 必须取消并等待运行终结"
    async def test_teardown_is_noop_without_running_benchmark(self):
        from briefdesk.plugins.benchmark import supervisor

        supervisor._current = None
        await BenchmarkPlugin().teardown()  # 不得抛错


class TestAutoRecordPersistence:
    """BENCHMARK_AUTO_RECORD 启动初始化、teardown 保留缓冲与设置快照契约。"""

    async def test_setup_applies_auto_record_true_and_false_and_teardown_keeps_buffer(
        self, monkeypatch
    ):
        from briefdesk.plugin.manager import PluginManager
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark import supervisor

        bench_recorder.reset()
        supervisor._current = None
        try:
            # 1) BENCHMARK_AUTO_RECORD=true -> setup() 开启录制并在快照呈现启动采用值
            monkeypatch.setenv("BENCHMARK_AUTO_RECORD", "true")
            plugin = BenchmarkPlugin()
            ctx = _bare_ctx()
            await plugin.setup(ctx)
            assert bench_recorder.is_enabled() is True
            assert plugin.settings_snapshot().get("auto_record") is True

            # 经 PluginManager 暴露：BENCHMARK_AUTO_RECORD 有 current=True/running=True，
            # 其余动态运行字段（BENCHMARK_KEEP_RUNS）空闲仍无 current
            manager = PluginManager()
            manager.register(plugin)
            manager._mark(plugin.name, "loaded")
            manager._capture_settings(plugin.name, plugin)
            items = {i["key"]: i for i in manager.settings_schema() if i.get("plugin") == "benchmark"}
            assert items["BENCHMARK_AUTO_RECORD"]["applyWhen"] == "restart"
            assert items["BENCHMARK_AUTO_RECORD"]["current"] is True
            assert items["BENCHMARK_AUTO_RECORD"]["running"] is True
            assert "current" not in items["BENCHMARK_KEEP_RUNS"]

            # 写入一条内存缓冲，teardown 只关开关不丢缓冲，且撤销快照采用值
            bench_recorder._add(
                "title",
                {
                    "id": "t1",
                    "old_title": "旧标题",
                    "key_info": "关键信息",
                    "quote": "原文",
                    "expected_contains": ["关键信息"],
                },
            )
            await plugin.teardown()
            assert bench_recorder.is_enabled() is False
            assert "auto_record" not in plugin.settings_snapshot()
            assert bench_recorder.stats()["total"] == 1

            # 2) BENCHMARK_AUTO_RECORD=false -> 即使此前手动开过，再次 setup 显式置 False
            bench_recorder.set_enabled(True)
            monkeypatch.setenv("BENCHMARK_AUTO_RECORD", "false")
            plugin2 = BenchmarkPlugin()
            await plugin2.setup(_bare_ctx())
            assert bench_recorder.is_enabled() is False
            assert plugin2.settings_snapshot().get("auto_record") is False
            await plugin2.teardown()
        finally:
            bench_recorder.reset()

    async def test_auto_record_default_false_and_settings_env_endpoint(
        self, monkeypatch, tmp_path
    ):
        """未配置时默认 False；GET /api/settings/env 准确呈现已 setup 的 current/running 与 teardown 复位。"""
        from fastapi.testclient import TestClient

        from briefdesk import paths, settings_env
        from briefdesk.plugin.manager import PluginManager
        from briefdesk.plugins.benchmark import recorder as bench_recorder
        from briefdesk.plugins.benchmark import supervisor
        from briefdesk.server import app
        from briefdesk.server import routes_settings_env as settings_routes

        monkeypatch.delenv("BENCHMARK_AUTO_RECORD", raising=False)
        monkeypatch.setenv("BRIEFDESK_SETTINGS_FILE", str(tmp_path / "settings.env"))
        bench_recorder.reset()
        supervisor._current = None
        plugin = BenchmarkPlugin()
        manager = PluginManager()
        manager.register(plugin)
        manager._mark(plugin.name, "loaded")
        manager._capture_settings(plugin.name, plugin)
        try:
            with patch.object(
                paths, "project_dotenv_path", return_value=tmp_path / ".env"
            ), patch.object(
                settings_env, "dotenv_layers", return_value=[]
            ):
                await plugin.setup(_bare_ctx())
                assert bench_recorder.is_enabled() is False
                with patch.object(
                    settings_routes,
                    "get_settings_schema",
                    side_effect=manager.settings_schema,
                ):
                    client = TestClient(app, base_url="http://localhost:3000")
                    resp = client.get("/api/settings/env")
                    assert resp.status_code == 200
                    items = {i["key"]: i for i in resp.json()["items"]}
                item = items["BENCHMARK_AUTO_RECORD"]
                assert item["applyWhen"] == "restart"
                assert item["current"] is False
                assert item["running"] is True
                assert item["expected_value"] is False
                assert "current" not in items["BENCHMARK_KEEP_RUNS"]

                await plugin.teardown()
                with patch.object(
                    settings_routes,
                    "get_settings_schema",
                    side_effect=manager.settings_schema,
                ):
                    client = TestClient(app, base_url="http://localhost:3000")
                    resp_after = client.get("/api/settings/env")
                    assert resp_after.status_code == 200
                    items_after = {i["key"]: i for i in resp_after.json()["items"]}
                item_after = items_after["BENCHMARK_AUTO_RECORD"]
                assert "current" not in item_after
                assert item_after["running"] is False
        finally:
            bench_recorder.reset()


if __name__ == "__main__":
    unittest.main()
