"""基准测试插件单元测试（不调用 AI，不触碰应用库）。

覆盖：测试集 schema 校验、指标计算、dry-run 文件解析、临时 scratch 库的准备
（与 CLI 手工运行同口径）与 dedup 预筛跳过路径（离线可测部分）。
"""

import contextlib
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from briefdesk import telemetry
from briefdesk.config import config
from briefdesk.plugins.benchmark import cli, engine, store
from briefdesk.plugins.benchmark.metrics import (
    BinaryCaseEval,
    ClassifyCaseEval,
    TitleCaseEval,
    aggregate_binary,
    aggregate_classify,
    aggregate_title,
    evaluate_classify_case,
)
from briefdesk.plugins.benchmark.schema import (
    FEATURES,
    CategoryDef,
    ClassifyCase,
    ClassifyExpected,
    DatasetError,
    DatasetFile,
    DedupCase,
    MessageIn,
    SameExpected,
    TimePoint,
    TitleCase,
    TitleExpected,
    canonical_case_digest,
    card_fields,
    load_dataset_file,
    parse_cases,
)
from briefdesk.types import ClassifyOutcome, ClassifyResult
from tests._helpers import _scratch_db

PACKAGE_CASES_DIR = (
    Path(__file__).resolve().parents[1] / "briefdesk" / "plugins" / "benchmark" / "cases"
)


class MessageInTest(unittest.TestCase):
    def test_timestamp_string_converted_to_epoch(self):
        msg = MessageIn(msg_id="m1", content="活动", timestamp="2026-04-05 14:30")
        expected = int(time.mktime(time.strptime("2026-04-05 14:30", "%Y-%m-%d %H:%M")))
        assert msg.to_internal().timestamp == expected

    def test_timestamp_date_only(self):
        msg = MessageIn(msg_id="m1", content="活动", timestamp="2026-04-05")
        expected = int(time.mktime(time.strptime("2026-04-05", "%Y-%m-%d")))
        assert msg.to_internal().timestamp == expected

    def test_timestamp_int_passthrough(self):
        msg = MessageIn(msg_id="m1", content="活动", timestamp=12345)
        assert msg.to_internal().timestamp == 12345

    def test_bad_timestamp_rejected(self):
        with pytest.raises(ValidationError):
            MessageIn(msg_id="m1", content="活动", timestamp="下周三")

    def test_required_fields(self):
        with pytest.raises(ValidationError):
            MessageIn(content="没有 msg_id")

    def test_content_masked_on_convert(self):
        # InternalMessage 构造即脱敏：手机号不应出现在转换结果中
        msg = MessageIn(msg_id="m1", content="联系我 13800138000", sender_name="张三")
        internal = msg.to_internal()
        assert "13800138000" not in internal.content

    def test_card_fields_fallback_title(self):
        msg = MessageIn(msg_id="m1", content="摄影社招新面试，周三下午3点，体育馆")
        title, desc = card_fields(msg)
        assert title == msg.content
        assert desc == msg.content

    def test_card_fields_explicit_title(self):
        msg = MessageIn(msg_id="m1", content="正文", title="摄影社招新面试")
        title, _ = card_fields(msg)
        assert title == "摄影社招新面试"


class ParseCasesTest(unittest.TestCase):
    def test_classify_case_valid(self):
        ds = DatasetFile(
            feature="classify",
            cases=[
                {
                    "id": "c1",
                    "messages": [{"msg_id": "m1", "content": "活动"}],
                    "expected": [{"index": 0, "category": "活动通知"}],
                }
            ],
        )
        cases = parse_cases(ds)
        assert len(cases) == 1
        assert isinstance(cases[0], ClassifyCase)

    def test_duplicate_case_id_rejected(self):
        ds = DatasetFile(
            feature="merge",
            cases=[
                {
                    "id": "c1",
                    "head": {"msg_id": "h", "content": "a"},
                    "tail": {"msg_id": "t", "content": "b"},
                    "expected": {"merge": True},
                },
                {
                    "id": "c1",
                    "head": {"msg_id": "h2", "content": "a"},
                    "tail": {"msg_id": "t2", "content": "b"},
                    "expected": {"merge": False},
                },
            ],
        )
        with pytest.raises(DatasetError) as ctx:
            parse_cases(ds)
        assert "id 重复" in str(ctx.value)

    def test_classify_duplicate_expected_index_rejected(self):
        ds = DatasetFile(
            feature="classify",
            cases=[
                {
                    "id": "c1",
                    "messages": [
                        {"msg_id": "m1", "content": "a"},
                        {"msg_id": "m2", "content": "b"},
                    ],
                    "expected": [
                        {"index": 0, "category": "活动通知"},
                        {"index": 0, "category": "学术"},
                    ],
                }
            ],
        )
        with pytest.raises(DatasetError) as ctx:
            parse_cases(ds)
        assert "index 重复" in str(ctx.value)

    def test_case_validation_errors_collected(self):
        ds = DatasetFile(
            feature="dedup",
            cases=[
                {"id": "ok", "items": [{"msg_id": "i", "content": "a"}], "query": {"msg_id": "q", "content": "b"}, "expected": {"same": False}},
                {"items": []},  # 缺 id、items 为空、缺 query/expected
                {"id": "bad2", "query": {"msg_id": "q", "content": "b"}, "expected": {"same": False}},  # 缺 items
            ],
        )
        with pytest.raises(DatasetError) as ctx:
            parse_cases(ds)
        assert "cases[1]" in str(ctx.value)
        assert "cases[2]" in str(ctx.value)

    def test_title_expected_needs_title_or_keywords(self):
        with pytest.raises(ValidationError):
            TitleExpected()
        assert TitleExpected(title="标题") is not None
        assert TitleExpected(keywords=["a"]) is not None

    def test_categories_only_for_classify(self):
        with pytest.raises(ValidationError):
            DatasetFile(feature="dedup", cases=[], categories=[CategoryDef(name="x")])

    def test_dedup_query_required(self):
        ds = DatasetFile(
            feature="dedup",
            cases=[{"id": "c1", "items": [{"msg_id": "i", "content": "a"}], "expected": {"same": False}}],
        )
        with pytest.raises(DatasetError):
            parse_cases(ds)


@pytest.mark.parametrize("indexes", [[-1], [2], [0, 0], [False], [True], [0.0], ["0"]])
async def test_invalid_classify_indexes_block_validation_digest_and_export(
    indexes: list[object], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "user_cases_dir", lambda: tmp_path)
    valid = {
        "id": "valid",
        "messages": [{"msg_id": "first", "content": "活动"}, {"msg_id": "last", "content": "讲座"}],
        "context": [{"msg_id": "context", "content": "上文"}],
        "expected": [{"index": 0, "category": "活动通知"}],
    }
    invalid = {**valid, "id": "bad", "expected": [{"index": i, "category": "学术"} for i in indexes]}
    with pytest.raises(ValidationError, match="index"):
        ClassifyCase.model_validate(invalid)
    with pytest.raises(DatasetError, match="index"):
        store.validate_case("classify", invalid)
    with pytest.raises(DatasetError, match="index"):
        canonical_case_digest("classify", invalid)

    target = await store.export_fromweb("classify", [valid])
    before = target.read_bytes()
    with pytest.raises(DatasetError, match="index"):
        await store.export_fromweb("classify", [{**valid, "id": "other"}, invalid])
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == before


@pytest.mark.parametrize("indexes", [[1], [False], [0, 0]])
def test_classify_digest_revalidates_mutated_expectations(indexes: list[int]) -> None:
    expected = ClassifyExpected(index=0, category="活动通知")
    case = ClassifyCase(
        id="sample", messages=[MessageIn(msg_id="first", content="活动")],
        expected=[expected],
    )
    assert canonical_case_digest("classify", case) == canonical_case_digest("classify", case.model_dump())
    case.expected = [expected.model_copy(update={"index": i}) for i in indexes]
    with pytest.raises(DatasetError, match="index"):
        canonical_case_digest("classify", case)


class DatasetFileTest(unittest.TestCase):
    def test_example_datasets_load(self):
        for feature in FEATURES:
            path = PACKAGE_CASES_DIR / f"{feature}.example.json"
            ds = load_dataset_file(path)
            assert ds.feature == feature
            cases = parse_cases(ds)
            assert len(cases) > 0, feature

    def test_missing_file(self):
        with pytest.raises(FileNotFoundError):
            load_dataset_file(PACKAGE_CASES_DIR / "不存在.json")


class BinaryMetricsTest(unittest.TestCase):
    def test_binary_metrics_math(self):
        evals = [
            BinaryCaseEval(case_id="a", predicted=True, expected=True),   # TP
            BinaryCaseEval(case_id="b", predicted=False, expected=True),  # FN
            BinaryCaseEval(case_id="c", predicted=True, expected=False),  # FP
            BinaryCaseEval(case_id="d", predicted=False, expected=False),  # TN
        ]
        s = aggregate_binary(evals)
        assert (s["tp"], s["fp"], s["tn"], s["fn"]) == (1, 1, 1, 1)
        assert s["accuracy"] == 0.5
        assert s["precision"] == 0.5
        assert s["recall"] == 0.5
        assert s["f1"] == 0.5

    def test_binary_metrics_all_correct(self):
        s = aggregate_binary(
            [BinaryCaseEval(case_id="a", predicted=True, expected=True),
             BinaryCaseEval(case_id="b", predicted=False, expected=False)]
        )
        assert s["accuracy"] == 1.0
        assert s["precision"] == 1.0

    def test_binary_metrics_empty(self):
        s = aggregate_binary([])
        assert s["accuracy"] == 0.0
        assert s["f1"] == 0.0

    def test_skipped_and_error_counted(self):
        s = aggregate_binary(
            [
                BinaryCaseEval(case_id="a", predicted=False, expected=False, skipped=True),
                BinaryCaseEval(case_id="b", predicted=True, expected=True, error="boom"),
            ]
        )
        assert s["skipped"] == 1
        assert s["error_cases"] == 1
        assert s["cases"] == 2


class ClassifyMetricsTest(unittest.TestCase):
    def _case(self) -> ClassifyCase:
        return ClassifyCase(
            id="c1",
            messages=[
                MessageIn(msg_id="m0", content="活动"),
                MessageIn(msg_id="m1", content="闲聊"),
                MessageIn(msg_id="m2", content="讲座"),
            ],
            expected=[
                ClassifyExpected(index=0, category="活动通知", start="2026-04-20 19:00"),
                ClassifyExpected(
                    index=2,
                    category="学术",
                    end="2026-04-15",
                    times=[TimePoint(type="end", time="2026-04-16", label="补交")],
                ),
            ],
        )

    def test_evaluate_classify_case(self):
        case = self._case()
        outcome = ClassifyOutcome(
            results=[
                ClassifyResult(msg_index=0, category="活动通知", start="2026-04-20 19:00", summary="十佳歌手"),
                ClassifyResult(
                    msg_index=2,
                    category="学术",
                    end="2026-04-15",
                    extra_times=[{"type": "end", "time": "2026-04-16", "label": "补交"}],
                    summary="高数考试",
                ),
                ClassifyResult(msg_index=1, category="活动通知"),  # 误报：闲聊被分类
            ],
            failed=[3],
            time_indexes=[0, 2],
        )
        ev = evaluate_classify_case(case, outcome)
        assert ev.hits == 2
        assert ev.expected_count == 2
        assert ev.model_count == 3
        assert ev.false_positives == 1
        assert ev.time_msgs_expected == 2
        assert ev.time_msgs_ok == 2
        assert ev.time_points_expected == 3
        assert ev.time_points_ok == 3
        assert ev.time_points_model == 3
        assert ev.failed == 1
        assert ev.summary_filled == 2

    def test_evaluate_miss_and_time_mismatch(self):
        case = self._case()
        outcome = ClassifyOutcome(
            results=[
                # index 0 缺分类（漏检）；index 2 类别错 + 时间点缺失
                ClassifyResult(msg_index=2, category="活动通知", end="2026-04-15"),
            ],
            failed=[],
        )
        ev = evaluate_classify_case(case, outcome)
        assert ev.hits == 0
        assert ev.model_count == 1
        assert ev.false_positives == 0  # index 2 在期望集合内，只是类别错
        assert ev.time_msgs_ok == 0
        assert ev.time_points_ok == 1  # 只有 end=04-15 命中
        assert ev.time_points_expected == 3

    def test_aggregate_classify_math(self):
        ev1 = ClassifyCaseEval(
            case_id="a", messages_total=3, expected_count=2, hits=2, model_count=2,
            time_msgs_expected=2, time_msgs_ok=2, time_points_expected=3,
            time_points_ok=3, time_points_model=3, summary_filled=2, summary_total=2,
        )
        ev2 = ClassifyCaseEval(
            case_id="b", messages_total=1, expected_count=1, hits=0, model_count=0,
            time_msgs_expected=1, time_msgs_ok=0, time_points_expected=1,
            time_points_ok=0, time_points_model=0, summary_filled=0, summary_total=0,
            failed=1,
        )
        s = aggregate_classify([ev1, ev2])
        assert s["category_accuracy"] == 2 / 3
        assert s["category_precision"] == 1.0
        assert s["category_recall"] == 2 / 3
        assert s["time_msg_accuracy"] == 2 / 3
        assert s["failure_rate"] == 0.25
        assert s["summary_fill_rate"] == 1.0

    def test_aggregate_classify_error_case_excluded(self):
        bad = ClassifyCaseEval(case_id="x", messages_total=2, error="boom")
        s = aggregate_classify([bad])
        assert s["error_cases"] == 1
        assert s["category_accuracy"] == 0.0


class TitleMetricsTest(unittest.TestCase):
    def test_aggregate_title(self):
        from briefdesk.plugins.benchmark.metrics import title_char_similarity

        def _ev(case_id, output, expected_title=None, keywords=()):
            return TitleCaseEval(
                case_id=case_id,
                output=output,
                expected_title=expected_title,
                expected_keywords=list(keywords),
                char_similarity=title_char_similarity(output, expected_title),
            )

        evals = [
            _ev(
                "a",
                "塔卡沙a6方格40页团购（5本45元）",
                "塔卡沙a6方格40页团购（5本45元）",
                ["塔卡沙", "团购"],
            ),
            _ev("b", "摄影社招新", None, ["摄影社", "面试"]),
            _ev("c", None, None, ["a"]),
        ]
        s = aggregate_title(evals)
        assert s["keyword_hit_rate"] == 1 / 3
        assert s["keyword_hit_cases"] == 3
        assert s["avg_len"] == (len("塔卡沙a6方格40页团购（5本45元）") + len("摄影社招新")) / 2
        assert s["fallback_count"] == 1
        assert s["too_long_count"] == 0
        # 字符相似只统计「有期望标题可比」的用例：无期望标题（b）与无输出（c）
        # 都不能算 0 分——前者没有比较对象，后者由 fallback_count 单独计量
        assert s["char_similarity_cases"] == 1
        assert s["char_similarity_mean"] == 1.0
        assert s["char_similarity_p50"] == 1.0
        assert s["title_only_cases"] == 0
        # 精确匹配率已撤除：开放生成任务里逐字相等衡量的是抄写不是质量
        assert "exact_match_rate" not in s
        assert "exact_match_cases" not in s

    def test_title_only_case_uses_soft_pass(self):
        """只有标题期望的用例：关键词无从判起，按字符相似给软判定。"""
        from briefdesk.plugins.benchmark.metrics import (
            TITLE_SOFT_RATIO,
            title_char_similarity,
        )

        near = title_char_similarity("摄影社周五招新面试", "摄影社招新面试")
        assert near is not None and near >= TITLE_SOFT_RATIO
        far = title_char_similarity("二手自行车出售", "摄影社招新面试")
        assert far is not None and far < TITLE_SOFT_RATIO
        s = aggregate_title(
            [
                TitleCaseEval(
                    case_id="a",
                    output="摄影社周五招新面试",
                    expected_title="摄影社招新面试",
                    char_similarity=near,
                ),
                TitleCaseEval(
                    case_id="b",
                    output="二手自行车出售",
                    expected_title="摄影社招新面试",
                    char_similarity=far,
                ),
            ]
        )
        assert s["title_only_cases"] == 2
        assert s["title_only_soft_pass"] == 1
        assert s["keyword_hit_cases"] == 0

    def test_keyword_present_excludes_soft_pass(self):
        """关键词期望存在时软判定不越权：软通过只属于「仅标题期望」的用例。"""
        ev = TitleCaseEval(
            case_id="a",
            output="摄影社招新面试",
            expected_title="摄影社招新面试",
            expected_keywords=["面试"],
            char_similarity=1.0,
        )
        assert ev.keyword_hit
        assert not ev.soft_hit

    def test_too_long(self):
        output = "这是一个非常非常非常长的标题已经远远超过了三十个字的限制要求长度"
        assert len(output) > 30
        ev = TitleCaseEval(case_id="a", output=output, expected_keywords=["标题"])
        assert ev.too_long


class CliReasoningEffortTest(unittest.TestCase):
    """CLI 的 --reasoning-effort：给了才覆盖配置，不给不动（与 --model 同风格）。"""

    def _args(self, *, model=None, reasoning_effort=None):
        from types import SimpleNamespace

        return SimpleNamespace(model=model, reasoning_effort=reasoning_effort)

    def test_flag_overrides_config(self):
        with patch.object(config, "ai_reasoning_effort", "auto"):
            cli._apply_ai_overrides(self._args(reasoning_effort="low"))
            assert config.ai_reasoning_effort == "low"

    def test_absent_flag_keeps_config(self):
        with patch.object(config, "ai_reasoning_effort", "auto"):
            cli._apply_ai_overrides(self._args())
            assert config.ai_reasoning_effort == "auto"

    def test_model_flag_still_applies(self):
        with patch.object(config, "ai_model", "old-model"):
            cli._apply_ai_overrides(self._args(model="new-model"))
            assert config.ai_model == "new-model"

    def test_unknown_value_rejected_by_argparse(self):
        """取值清单与配置共用：非法值由 argparse 以用法错误（退出码 2）拒绝。"""
        with self.assertRaises(SystemExit) as ctx:
            cli.main(["--reasoning-effort", "bogus"])
        assert ctx.exception.code == 2


class DryRunTest(unittest.TestCase):
    def test_dry_run_example_datasets(self):
        # 隔离到只含示例文件的临时目录，避免本机网页导出的 *.fromweb.json 干扰
        with tempfile.TemporaryDirectory() as tmp:
            cases_dir = Path(tmp)
            for f in FEATURES:
                shutil.copyfile(
                    PACKAGE_CASES_DIR / f"{f}.example.json", cases_dir / f"{f}.example.json"
                )
            payload = cli.run_dry_run(list(FEATURES), [cases_dir], None)
            assert set(payload["features"]) == set(FEATURES)
            for f in FEATURES:
                assert "cases" in payload["features"][f]

    def test_resolve_dataset_falls_back_to_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases_dir = Path(tmp)
            shutil.copyfile(
                PACKAGE_CASES_DIR / "classify.example.json", cases_dir / "classify.example.json"
            )
            path = cli._resolve_dataset("classify", [cases_dir], None)
            assert path.name == "classify.example.json"

    def test_resolve_dataset_falls_back_to_fromweb(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases_dir = Path(tmp)
            (cases_dir / "classify.fromweb.json").write_text(
                json.dumps({"feature": "classify", "cases": []}), encoding="utf-8"
            )
            path = cli._resolve_dataset("classify", [cases_dir], None)
            assert path.name == "classify.fromweb.json"
            # fromweb 优先于示例数据集
            (cases_dir / "classify.example.json").write_text(
                json.dumps({"feature": "classify", "cases": []}), encoding="utf-8"
            )
            path = cli._resolve_dataset("classify", [cases_dir], None)
            assert path.name == "classify.fromweb.json"


class TestScratchPreparation:
    async def test_prepare_scratch_replaces_categories(self):
        """scratch 库准备：建表 + 按数据集声明替换类别（默认类别被整份换掉）。"""
        import briefdesk.db as briefdesk_db

        async with _scratch_db([CategoryDef(name="自定义类别", prompt="测试说明")]):
            conn = await briefdesk_db.get_db()
            cursor = await conn.execute("SELECT name FROM categories ORDER BY id")
            rows = await cursor.fetchall()
            await cursor.close()
            assert [r["name"] for r in rows] == ["自定义类别"]

    async def test_prepare_scratch_keeps_default_categories_without_dataset(self):
        """数据集没声明类别时保留 init_schema 播下的默认类别（空表会让分类直接抛错）。"""
        import briefdesk.db as briefdesk_db

        async with _scratch_db():
            conn = await briefdesk_db.get_db()
            cursor = await conn.execute("SELECT COUNT(*) FROM categories")
            row = await cursor.fetchone()
            await cursor.close()
            assert row[0] > 0

    async def test_dedup_disjoint_pair_skips_ai_offline(self):
        """预筛跳过路径离线可测：标题无重叠 → 不触发 AI，保守判 false。"""
        case = DedupCase(
            id="d1",
            items=[MessageIn(msg_id="i1", content="出二手自行车", title="出二手自行车")],
            query=MessageIn(msg_id="q1", content="求购考研数学书", title="求购考研数学书"),
            expected=SameExpected(same=False),
        )
        async with _scratch_db():
            ev = await engine._run_dedup(case)
        assert not ev.predicted
        assert ev.skipped

    async def test_run_benchmark_cases_empty_records_elapsed(self):
        """零用例运行不触发 AI，但 payload 仍带测试用时（顶层 + 逐功能）。"""
        async with _scratch_db():
            payload, evals = await engine.run_benchmark_cases({})
        assert payload["features"] == {}
        assert evals == {}
        assert isinstance(payload["elapsed_sec"], float)
        assert payload["elapsed_sec"] >= 0
        # 报告自描述：推理强度与模型同级落盘，便于对账同一模型的不同强度
        assert payload["reasoning_effort"] == config.ai_reasoning_effort
        assert payload["config"]["reasoning_effort"] == config.ai_reasoning_effort
        assert "ai_api_base" not in payload
        assert "api_base" not in payload["config"]
        assert "api_key" not in json.dumps(payload)


class TestEgressSummary:
    @pytest.fixture
    def egress_history(self, monkeypatch, tmp_path):
        telemetry.reset_for_tests()
        monkeypatch.setattr(config, "telemetry_enabled", True)
        monkeypatch.setattr(telemetry, "telemetry_dir", lambda: tmp_path / "tel")
        history = {
            "ai.egress.remote_attempt.chat.main": 5,
            "ai.egress.sdk_retry.chat.main": 3,
            "ai.egress.retry_observed.chat.main": 2,
            "ai.local.attempt.embed.main": 4,
            "ai.local.sdk_retry.embed.main": 2,
            "ai.local.retry_observed.embed.main": 1,
            "pipeline.kept": 2,
        }
        for metric, count in history.items():
            for _index in range(count):
                telemetry.record(metric)
        yield telemetry.snapshot()["counters"]
        telemetry.reset_for_tests()

    async def test_empty_run_excludes_historical_egress(self, egress_history):
        """空基准不能继承历史发送与观测状态，也不能清空共享遥测来伪造差量。"""
        payload, evals = await engine.run_benchmark_cases({})
        assert payload["egress_summary"] == {
            "attempt_total": 0,
            "remote_attempt_total": 0,
            "local_attempt_total": 0,
            "sdk_retry_total": 0,
            "sdk_retry_observed": False,
            "observed_total": 0,
        }
        assert evals == {}
        assert telemetry.snapshot()["counters"] == egress_history

    async def test_consecutive_runs_report_per_key_egress_deltas(
        self, monkeypatch, egress_history,
    ):
        """每轮重取基线；只遍历基线会漏掉新键，历史观测也不能补齐本轮重试。"""
        assert "ai.egress.remote_attempt.rag.main|" not in egress_history
        round_index = 0

        async def _run_feature(*_args, **_kwargs):
            nonlocal round_index
            round_index += 1
            telemetry.record("ai.egress.remote_attempt.chat.main")
            if round_index == 1:
                telemetry.record("ai.egress.sdk_retry.chat.main")
                telemetry.record("ai.egress.retry_observed.chat.main")
            else:
                telemetry.record("ai.egress.remote_attempt.rag.main")
                for _index in range(2):
                    telemetry.record("ai.local.attempt.embed.main")
                    telemetry.record("ai.local.sdk_retry.embed.main")
            return []

        monkeypatch.setattr(engine, "_run_feature", _run_feature)
        case = TitleCase(
            id="demo-title",
            message=MessageIn(msg_id="demo-message", content="虚构活动"),
            expected=TitleExpected(title="虚构活动"),
        )
        first, _first_evals = await engine.run_benchmark_cases({"title": [case]})
        second, _second_evals = await engine.run_benchmark_cases({"title": [case]})
        assert first["egress_summary"] == {
            "attempt_total": 1,
            "remote_attempt_total": 1,
            "local_attempt_total": 0,
            "sdk_retry_total": 1,
            "sdk_retry_observed": True,
            "observed_total": 1,
        }
        assert second["egress_summary"] == {
            "attempt_total": 4,
            "remote_attempt_total": 2,
            "local_attempt_total": 2,
            "sdk_retry_total": 2,
            "sdk_retry_observed": False,
            "observed_total": 0,
        }
        expected = egress_history.copy()
        expected["ai.egress.remote_attempt.chat.main|"] += 2
        expected["ai.egress.remote_attempt.rag.main|"] = 1
        expected["ai.egress.sdk_retry.chat.main|"] += 1
        expected["ai.egress.retry_observed.chat.main|"] += 1
        expected["ai.local.attempt.embed.main|"] += 2
        expected["ai.local.sdk_retry.embed.main|"] += 2
        assert telemetry.snapshot()["counters"] == expected


class TestProgress:
    """评估进度回调：逐条事件序列 + run_benchmark_cases 透传（离线可测）。"""

    def _dedup_case(self, cid: str) -> DedupCase:
        return DedupCase(
            id=cid,
            items=[MessageIn(msg_id="i", content="a")],
            query=MessageIn(msg_id="q", content="b"),
            expected=SameExpected(same=False),
        )

    async def test_run_feature_progress_events_sequence(self):
        """每条用例 settle 回调一次；done 严格递增、failed 累计正确。"""
        cases = [self._dedup_case(f"d{i}") for i in range(6)]
        events: list[engine.CaseProgress] = []
        seen_recycle: list[bool] = []

        async def _flaky(case: DedupCase, *, recycle: bool = True) -> BinaryCaseEval:
            # recycle 是 dedup worker 的契约参数（整批算一次、下发到每条用例），
            # 这里顺手收下并断言，防止以后改动把它悄悄丢掉
            seen_recycle.append(recycle)
            if case.id in {"d1", "d4"}:
                raise RuntimeError("模拟失败")
            return BinaryCaseEval(case_id=case.id, predicted=True, expected=True)

        with patch.object(engine, "_RUNNERS", {"dedup": _flaky}):
            evals = await engine._run_feature("dedup", cases, 2, progress=events.append)
        assert len(events) == 6
        assert [e.done for e in events] == [1, 2, 3, 4, 5, 6]
        assert [e.total for e in events] == [6] * 6
        assert [e.failed for e in events] == [0, 1, 1, 1, 2, 2]
        assert events[-1].feature == "dedup"
        assert [e.case_id for e in events] == [f"d{i}" for i in range(6)]
        # 失败用例以 error eval 落位，不拖垮整轮
        assert len(evals) == 6
        assert sum(1 for e in evals if e.error) == 2
        # 契约参数确实下发到每条用例（取值语义由 tests/test_benchmark_measurement.py
        # 的共享卡片用例负责，这里不重复断言）
        assert len(seen_recycle) == 6
        assert all(isinstance(flag, bool) for flag in seen_recycle)

    async def test_run_benchmark_cases_forwards_progress(self):
        """run_benchmark_cases 透传进度回调（离线判重用例：预筛跳过，不触发 AI）。"""
        case = DedupCase(
            id="d1",
            items=[MessageIn(msg_id="i1", content="出二手自行车", title="出二手自行车")],
            query=MessageIn(msg_id="q1", content="求购考研数学书", title="求购考研数学书"),
            expected=SameExpected(same=False),
        )
        events: list[engine.CaseProgress] = []
        # 判重引擎会经 get_db 惰性建缓存：没有 scratch 库就会打到真实生产库
        # （进程内运行时由已删的 bench_environment 兜着，现在必须自带）
        async with _scratch_db():
            payload, evals = await engine.run_benchmark_cases(
                {"dedup": [case]}, progress=events.append
            )
        assert len(events) == 1
        assert events[0].feature == "dedup"
        assert (events[0].done, events[0].total, events[0].failed) == (1, 1, 0)
        assert "dedup" in payload["features"]
        assert evals["dedup"][0].skipped  # 预筛跳过路径仍生效


class CliProgressTest(unittest.TestCase):
    """CLI 进度打印器：每 5 条一行（最后一条恒输出）、失败数非零才标注。"""

    def _printer(self):
        return cli._progress_printer(time.monotonic())

    def test_every_five_and_final_line(self):
        out = io.StringIO()
        printer = self._printer()
        with contextlib.redirect_stdout(out):
            for i in range(1, 13):
                printer(
                    engine.CaseProgress(feature="classify", done=i, total=12, failed=0)
                )
        lines = out.getvalue().splitlines()
        assert len(lines) == 3  # 5/12、10/12、12/12
        assert "classify 5/12" in lines[0]
        assert "classify 10/12" in lines[1]
        assert "classify 12/12" in lines[2]
        assert "失败" not in out.getvalue()  # 失败 0 不标注

    def test_small_total_still_prints_last(self):
        out = io.StringIO()
        printer = self._printer()
        with contextlib.redirect_stdout(out):
            for i in range(1, 4):
                printer(engine.CaseProgress(feature="title", done=i, total=3, failed=0))
        lines = out.getvalue().splitlines()
        assert len(lines) == 1
        assert "title 3/3" in lines[0]

    def test_failure_count_annotated(self):
        out = io.StringIO()
        printer = self._printer()
        with contextlib.redirect_stdout(out):
            printer(engine.CaseProgress(feature="dedup", done=5, total=9, failed=2))
        assert "（失败 2）" in out.getvalue()


class ChartsTest(unittest.TestCase):
    """SVG 图表与 HTML 报告（纯函数，无 AI/DB）。"""

    def test_bar_chart_svg_contains_labels_and_values(self):
        from briefdesk.plugins.benchmark.charts import bar_chart_svg

        svg = bar_chart_svg(
            "测试指标", [("类别准确率", 0.875), ("类别 F1", 0.5)]
        )
        assert svg.startswith("<svg")
        assert "类别准确率" in svg
        assert "87.5%" in svg
        assert "50.0%" in svg
        assert "</svg>" in svg

    def test_bar_chart_svg_escapes_label(self):
        from briefdesk.plugins.benchmark.charts import bar_chart_svg

        svg = bar_chart_svg("标题", [("<b>注入</b>", 1.0)])
        assert "&lt;b&gt;注入&lt;/b&gt;" in svg
        assert "<b>注入</b>" not in svg

    def test_bar_chart_svg_empty(self):
        from briefdesk.plugins.benchmark.charts import bar_chart_svg

        svg = bar_chart_svg("空", [])
        assert "<svg" in svg
        assert "无数据" in svg

    def test_confusion_svg_counts(self):
        from briefdesk.plugins.benchmark.charts import confusion_svg

        svg = confusion_svg("混淆矩阵", tp=2, fp=1, tn=3, fn=0)
        for text in ("TP", "FP", "TN", "FN", "2", "3"):
            assert text in svg
        assert "期望是" in svg
        assert "预测否" in svg

    def _payload(self) -> dict:
        return {
            "run_id": "20260821-000000",
            "generated_at": "2026-08-21 00:00:00",
            "model": "test-model",
            "concurrency": 1,
            "reasoning_effort": "auto",
            "config": {
                "max_concurrency": 1,
                "reasoning_effort": "auto",
                "json_mode": "auto",
                "max_classify_tokens": 8192,
                "vision_enabled": False,
                "vision_max_images": 4,
                "embedding_enabled": False,
                "embedding_model": "",
                "embedding_batch_size": 20,
                "dedup_similarity_threshold": 0.07,
                "dedup_embed_threshold": 0.8,
                "dedup_embed_top_k": 3,
                "dedup_embed_fallback_threshold": 0.65,
                "dedup_strong_threshold": 0.99,
            },
            "features": {
                "classify": {
                    "dataset": "cases/classify.json",
                    "summary": {
                        "cases": 1, "error_cases": 0, "expected": 2, "model_classified": 2,
                        "category_accuracy": 1.0, "category_precision": 1.0,
                        "category_recall": 1.0, "category_f1": 1.0,
                        "time_msg_accuracy": 1.0, "time_point_recall": 1.0,
                        "time_point_precision": 1.0, "failure_rate": 0.0,
                        "summary_fill_rate": 1.0, "false_positives": 0,
                    },
                    "cases": [
                        {
                            "case_id": "cls-001",
                            "hits": 2, "expected_count": 2, "model_count": 2,
                            "false_positives": 0, "time_msgs_ok": 1,
                            "time_msgs_expected": 1, "failed": 0,
                            "summary_filled": 2, "summary_total": 2, "error": None,
                        }
                    ],
                },
                "dedup": {
                    "dataset": "cases/dedup.json",
                    "summary": {
                        "cases": 1, "error_cases": 0, "accuracy": 1.0,
                        "precision": 1.0, "recall": 1.0, "f1": 1.0,
                        "tp": 1, "fp": 0, "tn": 0, "fn": 0, "skipped": 0,
                    },
                    "cases": [
                        {"case_id": "dd-001", "predicted": True, "expected": True, "skipped": False, "error": None}
                    ],
                },
            },
        }

    def test_build_html_report(self):
        from briefdesk.plugins.benchmark.html_report import build_html_report

        html_text = build_html_report(self._payload())
        assert "<!DOCTYPE html>" in html_text
        assert "<h2>分类</h2>" in html_text
        # 精确到图表标题本身：只查子串的话，旧标题「混淆矩阵（行=预测，列=期望）」
        # 也能通过，锁不住标题精简
        assert ">混淆矩阵</text>" in html_text
        assert "混淆矩阵（" not in html_text
        assert "100.0%" in html_text
        assert "dd-001" in html_text
        assert "JSON 模式" in html_text
        assert "分类最大输出" in html_text
        assert "API" not in html_text
        assert "</html>" in html_text
        # 用例 id 注入应被转义
        payload = self._payload()
        payload["features"]["title"] = {
            "dataset": "cases/title.json",
            "summary": {"cases": 1, "error_cases": 0,
                        "keyword_hit_rate": 1.0, "avg_len": 6.0,
                        "too_long_count": 0, "fallback_count": 0,
                        "keyword_hit_cases": 1, "char_similarity_cases": 0,
                        "char_similarity_mean": 0.0, "char_similarity_p50": 0.0,
                        "title_only_cases": 0, "title_only_soft_pass": 0},
            "cases": [{"case_id": "<script>alert(1)</script>", "output": "摄影社招新",
                       "expected_title": None, "expected_keywords": ["摄影社"], "error": None}],
        }
        html_text = build_html_report(payload)
        assert "&lt;script&gt;" in html_text
        assert "<script>alert(1)</script>" not in html_text

    def test_html_report_shows_elapsed(self):
        """HTML 报告头部含总用时、每功能段首 meta 行含该功能用时。"""
        from briefdesk.plugins.benchmark.html_report import build_html_report

        payload = self._payload()
        payload["elapsed_sec"] = 12.34
        payload["features"]["classify"]["elapsed_sec"] = 5.67
        payload["features"]["dedup"]["elapsed_sec"] = 0.45
        html_text = build_html_report(payload)
        assert "总用时" in html_text
        assert "12.3s" in html_text
        assert "测试用时 5.7s" in html_text
        assert "测试用时 450ms" in html_text
        # 用时挪到段首 meta 行后不再占指标表的一行
        assert "<td>测试用时</td>" not in html_text
        # 缺省时显示 '-' 而非报错
        html_text = build_html_report(self._payload())
        assert "总用时" in html_text
        assert "<b>总用时</b> -" in html_text
        assert "测试用时" not in html_text.split("<h2>分类</h2>")[1].split("</p>")[0]

    def test_build_payload_includes_elapsed(self):
        """payload 顶层 elapsed_sec + 每功能 elapsed_sec 由 _build_payload 写入。"""
        payload = engine._build_payload(
            {"classify": {"cases": 1}},
            {"classify": [ClassifyCaseEval(case_id="c1")]},
            1,
            "cases/classify.json",
            elapsed={"classify": 1.234},
            total_elapsed=2.5,
        )
        assert payload["elapsed_sec"] == 2.5
        assert payload["features"]["classify"]["elapsed_sec"] == 1.234
        # 缺省参数（旧调用方）不写入用时
        payload = engine._build_payload({}, {}, 1, "x")
        assert payload["elapsed_sec"] is None
        assert payload["features"] == {}

    def test_render_feature_block_shows_elapsed(self):
        from briefdesk.plugins.benchmark.report import render_feature_block

        summary = aggregate_binary(
            [BinaryCaseEval(case_id="c1", predicted=True, expected=True)]
        )
        lines = render_feature_block("dedup", [], summary, 12.34)
        assert any("测试用时" in ln and "12.3s" in ln for ln in lines)
        # 未传用时（旧调用方）不输出该行
        lines = render_feature_block("dedup", [], summary)
        assert not any("测试用时" in ln for ln in lines)

    def test_title_metrics_render_avg_len_as_length_not_ratio(self):
        """平均长度是**字数**，不是比例。

        按比例渲染会把它乘 100 再加百分号：实测一轮真实基准里 avg_len=23.79
        被打印成「平均长度(字) 2379.0%」。同一张表里的比例项（命中率/准确率）
        必须照旧带百分号，所以两者要走同一个格式化入口、用键名分流。
        """
        from briefdesk.plugins.benchmark.report import render_metrics

        lines = render_metrics(
            "title",
            {
                "cases": 63,
                "error_cases": 0,
                "keyword_hit_rate": 0.6607,
                "keyword_hit_cases": 56,
                "char_similarity_cases": 63,
                "char_similarity_mean": 0.741,
                "char_similarity_p50": 0.762,
                "title_only_cases": 7,
                "title_only_soft_pass": 5,
                "avg_len": 23.79,
                "too_long_count": 9,
                "fallback_count": 1,
            },
        )
        text = "\n".join(lines)
        assert "23.8 字" in text, text
        assert "2379" not in text, text
        assert "66.1%" in text, text
        assert "平均长度(字)" in text, text
        # 字符相似是 0~1 的比值，按百分比渲染才与同表的其它比率可比
        assert "74.1%" in text, text

    def test_save_html_report(self):
        from briefdesk.plugins.benchmark.html_report import save_html_report

        with tempfile.TemporaryDirectory() as tmp:
            path = save_html_report(Path(tmp), "test-run-1", "<html></html>")
            assert path.exists()
            assert path.read_text(encoding="utf-8") == "<html></html>"


if __name__ == "__main__":
    unittest.main()
