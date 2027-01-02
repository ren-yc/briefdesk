"""五功能 attach 三层评测、历史 4-feature 报告兼容与独立隔离 replay 回归测试。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path, PureWindowsPath
from typing import Any
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest
from pydantic import ValidationError

from briefdesk import db as core_db
from briefdesk.config import config
from briefdesk.plugins.benchmark import cli as bench_cli
from briefdesk.plugins.benchmark import engine as bench_engine
from briefdesk.plugins.benchmark import html_report, report
from briefdesk.plugins.benchmark import store as bench_store
from briefdesk.plugins.benchmark.metrics import AttachCaseEval, aggregate_attach
from briefdesk.plugins.benchmark.schema import (
    FEATURES,
    KNOWN_CLASSIFY_MODES,
    AttachCase,
    ClassifyCase,
    DatasetError,
    ReplayDatasetFile,
    ReplaySessionCase,
    canonical_case_digest,
    load_dataset_file,
    parse_cases,
)


class TestFiveFeatureSchemaAndGate:
    def test_features_and_modes_and_source_kind_default(self) -> None:
        assert FEATURES == ("classify", "dedup", "merge", "attach", "title")
        assert {"standalone", "burst", "ctx_rescue", "ctx_distractor"}.issubset(
            KNOWN_CLASSIFY_MODES
        )
        # 历史数据缺 source_kind 时绝不缺省视为 real
        c = ClassifyCase.model_validate(
            {
                "id": "c1",
                "messages": [{"msg_id": "m1", "content": "活动通知"}],
                "expected": [],
            }
        )
        assert c.source_kind == "unknown"
        with pytest.raises(ValidationError):
            ClassifyCase.model_validate(
                {
                    "id": "c2",
                    "source_kind": "fabricated",
                    "messages": [{"msg_id": "m1", "content": "活动通知"}],
                }
            )

    def test_classify_context_changes_stable_case_id(self) -> None:
        msgs = [{"msg_id": "m1", "content": "周五前去二食堂扫表"}]
        id_no_ctx = bench_store.stable_case_id(
            "classify", bench_store.classify_case_identity(msgs)
        )
        id_legacy = bench_store.stable_case_id("classify", ["m1"])
        assert id_no_ctx == id_legacy

        id_ctx_a = bench_store.stable_case_id(
            "classify",
            bench_store.classify_case_identity(
                msgs, [{"msg_id": "ctx-1", "content": "请问素拓表怎么交"}]
            ),
        )
        id_ctx_b = bench_store.stable_case_id(
            "classify",
            bench_store.classify_case_identity(
                msgs, [{"msg_id": "ctx-2", "content": "另一个前文"}]
            ),
        )
        assert id_ctx_a != id_no_ctx
        assert id_ctx_a != id_ctx_b

    def test_attach_case_invariants_reject_invalid(self) -> None:
        base = {
            "id": "a1",
            "head": {
                "msg_id": "h1",
                "content": "团购",
                "source": "weflow",
                "session_id": "s1",
                "timestamp": 200,
            },
            "candidate": {
                "msg_id": "c1",
                "content": "补充价格",
                "source": "weflow",
                "session_id": "s1",
                "timestamp": 260,
            },
            "expected": {"attach": True},
        }
        assert AttachCase.model_validate(base).id == "a1"

        # 不同源拒绝
        bad_src = json.loads(json.dumps(base))
        bad_src["candidate"]["source"] = "qqflow"
        with pytest.raises(ValidationError):
            AttachCase.model_validate(bad_src)

        # 不同会话拒绝
        bad_sid = json.loads(json.dumps(base))
        bad_sid["candidate"]["session_id"] = "s2"
        with pytest.raises(ValidationError):
            AttachCase.model_validate(bad_sid)

        # 时序倒挂拒绝
        bad_ts = json.loads(json.dumps(base))
        bad_ts["candidate"]["timestamp"] = 100
        with pytest.raises(ValidationError):
            AttachCase.model_validate(bad_ts)

        # 矛盾 is_reply_to_head 拒绝
        bad_reply = json.loads(json.dumps(base))
        bad_reply["is_reply_to_head"] = True
        bad_reply["candidate"]["reply_to_msg_id"] = "other-msg"
        with pytest.raises(ValidationError):
            AttachCase.model_validate(bad_reply)

        # candidate_pool 同键冲突拒绝
        bad_pool = json.loads(json.dumps(base))
        bad_pool["candidate_pool"] = [
            {"msg_id": "h1", "content": "完全不同的另一张卡", "source": "weflow"}
        ]
        with pytest.raises(ValidationError):
            AttachCase.model_validate(bad_pool)

    def test_attach_example_dataset_validates(self) -> None:
        ds_path = bench_store.PACKAGE_CASES_DIR / "attach.example.json"
        ds = load_dataset_file(ds_path)
        cases = parse_cases(ds)
        assert len(cases) == 4
        assert all(c.source_kind == "synthetic" for c in cases)
        assert all(c.origin == "synthetic" for c in cases)

    @pytest.mark.parametrize("dry_run", [True, False])
    @pytest.mark.parametrize("source", ["explicit", "renamed", "multiple"])
    def test_cli_rejects_mismatched_feature_before_isolation(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool, source: str
    ) -> None:
        merge = bench_store.PACKAGE_CASES_DIR / "merge.example.json"
        if source == "explicit":
            args = ["--feature", "attach", "--dataset", str(merge)]
        else:
            (tmp_path / "attach.json").write_bytes(merge.read_bytes())
            features = ["attach"]
            if source == "multiple":
                (tmp_path / "merge.json").write_bytes(merge.read_bytes())
                features.insert(0, "merge")
            args = ["--feature", *features, "--cases-dir", str(tmp_path)]
        if dry_run:
            args.append("--dry-run")
        with patch.object(bench_cli, "_run_isolated") as run:
            assert bench_cli.main(args) == 1
            run.assert_not_called()
        output = capsys.readouterr()
        assert "请求功能 'attach'" in output.err and "声明的功能 'merge'" in output.err
        assert "校验通过" not in output.out

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_cli_loads_matching_attach_once(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
    ) -> None:
        path = bench_store.PACKAGE_CASES_DIR / "attach.example.json"
        out = tmp_path / "reports"
        args = ["--feature", "attach", "--dataset", str(path), "--out", str(out)]
        args.append("--dry-run" if dry_run else "--charts")
        payload: dict[str, Any] = {"run_id": "sample", "features": {}}
        with (
            patch.object(bench_engine, "load_dataset_file", wraps=load_dataset_file) as load,
            patch.object(bench_cli, "_run_isolated", return_value=(payload, {})) as run,
        ):
            assert bench_cli.main(args) == 0
            load.assert_called_once_with(path)
            if dry_run:
                run.assert_not_called()
                assert "attach（校验通过）" in capsys.readouterr().out
                assert not out.exists()
            else:
                run.assert_awaited_once()
                cases = run.call_args.args[0]["attach"]
                assert cases and all(isinstance(case, AttachCase) for case in cases)
                assert {p.name for p in out.iterdir()} == {"run-sample.json", "run-sample.html"}

    async def test_export_fromweb_does_not_launder_source_kind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bench_store, "user_cases_dir", lambda: tmp_path)
        # 未传 source_kind 时：保留原值（缺省 unknown），绝不洗白成 real
        syn_case = {
            "id": "att-syn",
            "source_kind": "synthetic",
            "head": {"msg_id": "h1", "content": "头"},
            "candidate": {"msg_id": "c1", "content": "补"},
            "expected": {"attach": True},
        }
        unk_case = {
            "id": "att-unk",
            "head": {"msg_id": "h2", "content": "头2"},
            "candidate": {"msg_id": "c2", "content": "补2"},
            "expected": {"attach": False},
        }
        out = await bench_store.export_fromweb("attach", [syn_case, unk_case])
        saved = json.loads(out.read_text(encoding="utf-8"))["cases"]
        by_id = {c["id"]: c for c in saved}
        assert by_id["att-syn"]["source_kind"] == "synthetic"
        assert by_id["att-unk"]["source_kind"] == "unknown"


class TestAttachThreeLayerMetricsAndCompat:
    async def test_attach_writeback_keeps_all_times_and_deduplicates_in_order(self) -> None:
        old_times = {
            ("start", "2026-04-10"), ("end", "2026-04-11"),
            ("start", "2026-04-12"), ("end", "2026-04-13"),
        }
        expected_times = old_times | {("start", "2026-04-15")}
        case = AttachCase.model_validate({
            "id": "attach-writeback",
            "head": {
                "msg_id": "head", "content": "摄影社招新\n自带相机",
                "start": "2026-04-10", "end": "2026-04-11",
                "extra_times": [
                    {"type": "start", "time": "2026-04-12"},
                    {"type": "end", "time": "2026-04-13"},
                ],
                "image_urls": ["poster.png", "map.png"],
            },
            "candidate": {
                "msg_id": "follow-up", "timestamp": "2026-04-01 10:20",
                "content": "自带相机\n4月15日集合\n\n带好水杯\n带好水杯",
                "image_urls": ["map.png", "route.png", "poster.png", "route.png"],
            },
            "expected": {
                "attach": True, "expected_append_quote": "4月15日集合\n带好水杯",
                "expected_times": [
                    {"type": kind, "time": date} for kind, date in sorted(expected_times)
                ],
            },
        })
        wb = bench_engine._simulate_attach_writeback(case.head, case.candidate)
        assert wb["old_times"] == old_times
        assert wb["merged_times"] == expected_times
        assert wb["quote"] == "摄影社招新\n自带相机\n4月15日集合\n带好水杯"
        assert wb["image_urls"] == ["poster.png", "map.png", "route.png"]
        repeated = bench_engine._append_quote_lines(wb["quote"], case.candidate.content)
        assert repeated.encode("utf-8") == wb["quote"].encode("utf-8")
        with patch.object(bench_engine, "judge_attach", return_value=True):
            ev = await bench_engine._run_attach(case)
        assert ev.error is None and ev.predicted is True
        assert ev.writeback_tested is True and ev.writeback_ok is True

    async def test_attach_writeback_rejects_duplicate_on_second_append(self) -> None:
        case = AttachCase.model_validate({
            "id": "attach-repeat",
            "head": {"msg_id": "head", "content": "摄影社招新"},
            "candidate": {"msg_id": "follow-up", "content": "自带相机"},
            "expected": {"attach": True, "expected_append_quote": "自带相机"},
        })
        # 首次追加正确，只有以写回后的引文为起点再追加才会出现重复行。
        with (
            patch.object(bench_engine, "judge_attach", return_value=True),
            patch.object(
                bench_engine, "_append_quote_lines", side_effect=lambda quote, text: f"{quote}\n{text}"
            ) as append,
        ):
            ev = await bench_engine._run_attach(case)
        append.assert_called_with("摄影社招新\n自带相机", "自带相机")
        assert ev.error is None and ev.predicted is True
        assert ev.writeback_tested is True and ev.writeback_ok is False

    async def test_attach_layer1_no_pool_patching_and_layer3_old_time_preserved(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) 正例头卡缺失于 candidate_pool → 严禁自动补池，必须记检索 miss
        async def always_true(*_args: Any, **_kwargs: Any) -> bool:
            return True

        monkeypatch.setattr(bench_engine, "judge_attach", always_true)
        miss_case = AttachCase.model_validate(
            {
                "id": "att-miss",
                "head": {
                    "msg_id": "h-real",
                    "content": "4月10日摄影社招新",
                    "source": "bench",
                    "session_id": "s1",
                    "timestamp": "2026-04-01 10:00",
                    "start": "2026-04-10",
                },
                "candidate": {
                    "msg_id": "c1",
                    "content": "补充4月15日截止",
                    "source": "bench",
                    "session_id": "s1",
                    "timestamp": "2026-04-01 10:20",
                },
                "candidate_pool": [
                    {
                        "msg_id": "h-other",
                        "content": "别的通知",
                        "source": "bench",
                        "session_id": "s1",
                        "timestamp": "2026-04-01 09:00",
                    }
                ],
                "expected": {
                    "attach": True,
                    "expected_candidate_recalled": True,
                    "expected_append_quote": "4月15日截止",
                    "expected_times": [
                        {"type": "start", "time": "2026-04-10"},  # 头卡旧时间保留
                        {"type": "start", "time": "2026-04-15"},  # rules_zh.parse 补齐
                    ],
                },
            }
        )
        ev_miss = await bench_engine._run_attach(miss_case)
        assert ev_miss.error is None
        assert ev_miss.retrieval_positive_tested is True
        assert ev_miss.retrieval_positive_hit is False  # 绝不自动修补缺失头卡
        assert ev_miss.retrieval_decision_tested is True
        assert ev_miss.retrieval_decision_hit is False
        assert ev_miss.writeback_tested is True
        assert ev_miss.writeback_ok is True

        # 2) 负向正确不召回仅影响 decision_accuracy，不抬高 positive_recall
        neg_pool_case = AttachCase.model_validate(
            {
                "id": "att-neg",
                "head": {
                    "msg_id": "h-neg",
                    "content": "二手书",
                    "source": "bench",
                    "session_id": "s1",
                    "timestamp": "2026-04-01 10:00",
                },
                "candidate": {
                    "msg_id": "c-neg",
                    "content": "今天天气真好",
                    "source": "bench",
                    "session_id": "s1",
                    "timestamp": "2026-04-01 12:00",
                },
                "candidate_pool": [
                    {
                        "msg_id": "h-other-2",
                        "content": "完全无关",
                        "source": "bench",
                        "session_id": "s1",
                        "timestamp": "2026-04-01 09:00",
                    }
                ],
                "expected": {"attach": False, "expected_candidate_recalled": False},
            }
        )
        ev_neg = await bench_engine._run_attach(neg_pool_case)
        assert ev_neg.retrieval_positive_tested is False
        assert ev_neg.retrieval_decision_tested is True
        assert ev_neg.retrieval_decision_hit is True

        agg = aggregate_attach([ev_miss, ev_neg])
        assert agg["retrieval_positive_recall"] == 0.0
        assert agg["retrieval_decision_accuracy"] == 0.5
        assert agg["writeback_accuracy"] == 1.0

    async def test_attach_unknown_judge_recorded_as_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def returns_none(*_args: Any, **_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(bench_engine, "judge_attach", returns_none)
        case = AttachCase.model_validate(
            {
                "id": "att-err",
                "head": {"msg_id": "h1", "content": "头卡"},
                "candidate": {"msg_id": "c1", "content": "后续"},
                "expected": {"attach": True},
            }
        )
        ev = await bench_engine._run_attach(case)
        assert ev.error is not None
        agg = aggregate_attach([ev])
        assert agg["error_cases"] == 1
        assert agg["tp"] == 0 and agg["fn"] == 0

    def test_legacy_4_feature_report_renders_without_regression(self) -> None:
        legacy_payload = {
            "run_id": "legacy-4f",
            "generated_at": "2026-04-01T10:00:00Z",
            "model": "demo",
            "concurrency": 1,
            "elapsed_sec": 1.2,
            "features": {
                "dedup": {
                    "dataset": "cases/dedup.example.json",
                    "elapsed_sec": 0.6,
                    "summary": {
                        "cases": 2,
                        "error_cases": 0,
                        "accuracy": 1.0,
                        "precision": 1.0,
                        "recall": 1.0,
                        "f1": 1.0,
                        "tp": 1,
                        "fp": 0,
                        "tn": 1,
                        "fn": 0,
                    },
                    "cases": [
                        {"case_id": "d1", "predicted": True, "expected": True}
                    ],
                }
            },
        }
        html_out = html_report.build_html_report(legacy_payload)
        assert "去重" in html_out
        assert "附着" not in html_out
        # 新增 attach 报告同样可正常渲染
        attach_eval = AttachCaseEval(
            case_id="a1",
            predicted=True,
            expected=True,
            retrieval_positive_tested=True,
            retrieval_positive_hit=True,
            retrieval_decision_tested=True,
            retrieval_decision_hit=True,
            writeback_tested=True,
            writeback_ok=True,
        )
        lines = report.render_feature_block(
            "attach", [attach_eval], aggregate_attach([attach_eval]), elapsed_sec=0.2
        )
        text = "\n".join(lines)
        assert "附着" in text
        assert "候选正例召回率" in text
        assert "写回正确率" in text


class TestAttachFailureLayersAndReport:
    @pytest.mark.parametrize("failure", ["unknown", "judge", "writeback"])
    async def test_actual_attach_preserves_completed_layers_and_serializes_unknown(
        self, failure: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dataclasses

        case = AttachCase.model_validate({
            "id": "layers", "head": {"msg_id": "head", "content": "校园讲座通知"},
            "candidate": {"msg_id": "tail", "content": "周五五点集合", "reply_to_msg_id": "head"},
            "candidate_pool": [{"msg_id": "head", "content": "校园讲座通知"}],
            "expected": {"attach": True, "expected_candidate_recalled": True},
        })

        async def judge(*_args: Any, **_kwargs: Any) -> bool | None:
            if failure == "judge":
                raise RuntimeError("虚构判官异常")
            return None if failure == "unknown" else True

        def writeback(*_args: Any) -> dict[str, Any]:
            raise RuntimeError("虚构写回异常")

        monkeypatch.setattr(bench_engine, "judge_attach", judge)
        monkeypatch.setattr(bench_engine, "_simulate_attach_writeback", writeback)
        evs = await bench_engine._run_feature("attach", [case], 1)
        ev = evs[0]
        assert ev.error
        assert ev.retrieval_positive_tested and ev.retrieval_positive_hit
        assert ev.retrieval_decision_tested and ev.retrieval_decision_hit
        assert ev.predicted is (True if failure == "writeback" else None)
        summary = aggregate_attach(evs)
        assert summary["error_cases"] == 1
        assert summary["retrieval_positive_recall"] == 1.0
        assert summary["retrieval_decision_accuracy"] == 1.0
        if failure == "writeback":
            assert summary["tp"] == 1
            assert summary["writeback_tested"] == 1
            assert summary["writeback_accuracy"] == 0.0
        else:
            assert summary["tp"] == 0
        serialized = json.dumps(dataclasses.asdict(ev))
        html = html_report._case_rows("attach", [dataclasses.asdict(ev)])
        if failure != "writeback":
            assert '"predicted": null' in serialized
            assert "<td>-</td>" in html
            assert "False" not in html

    def test_feature_lists_and_both_retrieval_bars_with_missing_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from briefdesk.plugins.benchmark.runner import _StubProvider
        from scripts import mark_benchmark_manual

        assert "五个功能" in (_StubProvider.__doc__ or "")
        assert html_report.FEATURES is FEATURES
        assert mark_benchmark_manual._FEATURES is FEATURES
        captured: list[tuple[str, float]] = []

        def chart(_title: str, items: list[Any], **_kwargs: Any) -> str:
            captured.extend((item[0], item[1]) for item in items)
            return "bars"

        monkeypatch.setattr(html_report, "bar_chart_svg", chart)
        html_report._feature_charts("attach", {"retrieval_positive_recall": 0.5, "retrieval_decision_accuracy": 0.75})
        assert ("候选正例召回", 0.5) in captured
        assert ("候选决策准确率", 0.75) in captured
        captured.clear()
        html_report._feature_charts("attach", {"retrieval_positive_recall": None})
        assert captured == []
        legacy = {"features": {feature: {"summary": {"cases": 1}, "cases": []} for feature in ("classify", "dedup", "merge", "title")}}
        html = html_report.build_html_report(legacy)
        assert "附着判定" not in html
        assert all(html_report._FEATURE_TITLES[feature] in html for feature in legacy["features"])


def _assert_replay_env_paths(env: dict[str, str]) -> None:
    root = Path(env["BRIEFDESK_REPLAY_ROOT"]).resolve(strict=True)
    for key, name in (
        ("BRIEFDESK_DATA_DIR", "data"),
        ("BRIEFDESK_CACHE_DIR", "cache"),
        ("BRIEFDESK_SETTINGS_FILE", "settings.env"),
    ):
        assert Path(env[key]).resolve(strict=True) == root / name


@pytest.mark.parametrize(
    ("parent", "contained"),
    [
        ("C:/Users/REPLAY~1/AppData/Local/Temp/bench-replay", True),
        ("c:/users/replayrunner/appdata/local/temp/BENCH-REPLAY", True),
        ("C:/Users/ReplayRunner/AppData/Local/Temp/bench-replay-other", False),
    ],
    ids=["short-alias", "case-alias", "sibling-prefix"],
)
def test_replay_env_paths_resolve_windows_aliases(
    parent: str, contained: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = PureWindowsPath("C:/Users/ReplayRunner/AppData/Local/Temp/bench-replay")
    env = {"BRIEFDESK_REPLAY_ROOT": str(root)}
    resolved = {Path(str(root)): root}
    canonical_parent = PureWindowsPath(str(root).lower()) if contained else root.with_name("bench-replay-other")
    for key, name in (
        ("BRIEFDESK_DATA_DIR", "data"),
        ("BRIEFDESK_CACHE_DIR", "cache"),
        ("BRIEFDESK_SETTINGS_FILE", "settings.env"),
    ):
        env[key] = str(PureWindowsPath(parent) / name)
        resolved[Path(env[key])] = canonical_parent / name

    # 模拟系统解析短名的结果，在任何平台都不依赖真实的 Windows 短名设置。
    def resolve_alias(path: Path, strict: bool = False) -> PureWindowsPath:
        return resolved[path]

    monkeypatch.setattr(Path, "resolve", resolve_alias)
    if contained:
        _assert_replay_env_paths(env)
    else:
        with pytest.raises(AssertionError):
            _assert_replay_env_paths(env)


def _authorize_replay_worker(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root.mkdir()
    (root / "data").mkdir()
    (root / "cache").mkdir()
    (root / "settings.env").touch()
    (root / ".replay_owned").write_text("owned-token", encoding="utf-8")
    for key, value in {
        "BRIEFDESK_REPLAY_ROOT": str(root), "BRIEFDESK_REPLAY_TOKEN": "owned-token",
        "BRIEFDESK_DATA_DIR": str(root / "data"), "BRIEFDESK_CACHE_DIR": str(root / "cache"),
        "BRIEFDESK_SETTINGS_FILE": str(root / "settings.env"), "PLUGINS": "[]",
        "PLUGINS_REQUIRED": "[]", "AI_PSEUDONYMIZE_NAMES": "off",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(config, "db_path", str(root / "scratch.sqlite"))
    monkeypatch.setattr(config, "ai_pseudonymize_names", "off")
    monkeypatch.setattr(config, "plugins", [])
    monkeypatch.setattr(config, "plugins_required", [])
    for setting_name, setting_value in {
        "embed_api_base": "", "embed_model": "", "context_shadow_enabled": False,
        "context_recall_threshold": -1.0, "context_attach_threshold": -1.0,
    }.items():
        monkeypatch.setattr(config, setting_name, setting_value)


@pytest.fixture
async def replay_process(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """隔离进程级状态，主连接与向量连接都走正常的打开和关闭路径。"""
    from briefdesk import ai_ports, pipeline, stages
    from briefdesk.plugins.benchmark.runner import _StubProvider

    old_ai = ai_ports.get_ai()
    old_stages = stages._stages
    old_context = stages._context
    old_paused = pipeline._processing_paused
    old_paused_logged_once = pipeline._paused_logged_once
    monkeypatch.setattr(core_db, "_db", None)
    monkeypatch.setattr(core_db, "_embed_db", None)
    monkeypatch.setattr(core_db, "_db_closed", False)
    monkeypatch.setattr(stages, "_stages", {})
    monkeypatch.setattr(stages, "_context", None)
    monkeypatch.setattr(pipeline, "_processing_paused", False)
    monkeypatch.setattr(pipeline, "_paused_logged_once", False)
    monkeypatch.setattr(ai_ports, "_ai", _StubProvider())
    try:
        yield
    finally:
        await core_db.close_db()
        ai_ports.set_ai(old_ai)
        stages._stages = old_stages
        stages._context = old_context
        pipeline._processing_paused = old_paused
        pipeline._paused_logged_once = old_paused_logged_once


@pytest.fixture
async def worker_conn(
    replay_process: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> aiosqlite.Connection:
    from briefdesk.plugins.benchmark import replay

    _authorize_replay_worker(tmp_path / "owned", monkeypatch)
    return await replay._open_worker_connection()


class TestReplayIsolationAndPipeline:
    @pytest.mark.parametrize("damage", [None, "setting", "setting_type", "missing_evidence", "case_order", "digest"])
    def test_parent_requires_frozen_values_and_native_evidence(self, tmp_path, monkeypatch, damage):
        import subprocess

        from briefdesk.plugins.benchmark import replay

        dataset = tmp_path / "replay.json"
        dataset.write_text(json.dumps({"feature": "replay", "cases": [{
            "id": "fiction", "messages": [{"msg_id": "m", "content": "虚构正文"}]}]}), encoding="utf-8")
        digest = "a" * 24
        evidence = [{"case_id": "fiction", "actual_card_digests": [digest, digest]}]

        def worker(cmd, **kwargs):
            for key, value in replay._REPLAY_FORCED_ENV.items():
                assert kwargs["env"][key] == value
            settings = {"context_shadow_enabled": False,
                        "realtime_burst_debounce_seconds": config.realtime_burst_debounce_seconds,
                        "ignore_self": config.ignore_self, "merge_window_minutes": config.merge_window_minutes,
                        "merge_max_candidates": config.merge_max_candidates}
            payload = {"model": "fiction", "reasoning_effort": "auto", "ai_roles": {},
                       "pipeline_settings": settings, "cases": [{"case_id": "fiction", "actual_cards": 2}],
                       "card_evidence": json.loads(json.dumps(evidence))}
            if damage == "setting":
                settings["ignore_self"] = not config.ignore_self
            elif damage == "setting_type":
                settings["merge_max_candidates"] = float(config.merge_max_candidates)
            elif damage == "missing_evidence":
                payload.pop("card_evidence")
            elif damage == "case_order":
                payload["card_evidence"][0]["case_id"] = "other"
            elif damage == "digest":
                payload["card_evidence"][0]["actual_card_digests"] = ["invalid"]
            Path(cmd[cmd.index("--out-json") + 1]).write_text(json.dumps(payload), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(replay.subprocess, "run", worker)
        if damage is None:
            result = replay.run_replay_dataset_isolated(dataset, ai_provider="stub")
            assert result["card_evidence"] == evidence
            assert result["cases"] == [{"case_id": "fiction", "actual_cards": 2}]
        else:
            with pytest.raises(RuntimeError, match="冻结请求|终态卡片证据"):
                replay.run_replay_dataset_isolated(dataset, ai_provider="stub")

    async def test_worker_disables_embedding_with_fake_keyring_and_dotenv(self, worker_conn, tmp_path, monkeypatch):
        import keyring

        from briefdesk import ai_ports
        from briefdesk.config import Settings
        from briefdesk.plugins.benchmark import replay

        project = tmp_path / "fiction.env"
        project.write_text("EMBED_API_BASE=https://fiction.invalid/v1\nEMBED_MODEL=fiction\n"
                           "CONTEXT_SHADOW_ENABLED=true\nCONTEXT_RECALL_THRESHOLD=0.7\n", encoding="utf-8")
        monkeypatch.setenv("BRIEFDESK_KEYRING", "1")
        monkeypatch.setattr(keyring, "get_password", lambda _service, name: "fictional-keyring-value"
                            if name in {"EMBED_API_KEY", "AI_API_KEY", "AI_JUDGE_API_KEY", "AI_GEN_API_KEY"} else None)
        for key in replay._REPLAY_FORCED_ENV:
            monkeypatch.setenv(key, "true" if key == "CONTEXT_SHADOW_ENABLED" else "fiction")
        for key, value in replay._REPLAY_FORCED_ENV.items():
            monkeypatch.setenv(key, value)
        settings = Settings(_env_file=project)
        assert settings.embed_api_key.get_secret_value() == "fictional-keyring-value"
        for field in ("ai_api_key", "ai_judge_api_key", "ai_gen_api_key"):
            assert getattr(settings, field).get_secret_value() == "fictional-keyring-value"
        for field in ("embed_api_base", "embed_model", "embed_api_key", "context_shadow_enabled",
                      "context_recall_threshold", "context_attach_threshold"):
            monkeypatch.setattr(config, field, getattr(settings, field))
        replay._validate_worker_config()
        embedding = AsyncMock(side_effect=AssertionError("回放不得嵌入"))
        monkeypatch.setattr(ai_ports, "embed_texts", embedding)
        dataset = tmp_path / "replay.json"
        dataset.write_text(json.dumps({"feature": "replay", "cases": [{
            "id": "fiction", "messages": [{"msg_id": "m", "content": "虚构社团活动通知",
                                               "session_id": "room", "timestamp": 1000}]}]}), encoding="utf-8")
        result = await replay._run_replay_worker(dataset, ai_provider="stub")
        assert result["summary"]["error_cases"] == 0
        assert result["pipeline_settings"]["context_shadow_enabled"] is False
        assert result["card_evidence"][0]["case_id"] == "fiction"
        embedding.assert_not_awaited()
        assert not list(tmp_path.rglob("shadow-*.jsonl"))

    def test_worker_embedding_validation_accepts_keyring_credentials(self, monkeypatch):
        from pydantic import SecretStr

        from briefdesk.plugins.benchmark import replay

        for key, value in {
            "ai_pseudonymize_names": "off", "plugins": [], "plugins_required": [],
            "embed_api_base": "", "embed_model": "", "context_shadow_enabled": False,
            "context_recall_threshold": -1.0, "context_attach_threshold": -1.0,
            "embed_api_key": SecretStr("fictional-keyring-value"),
        }.items():
            monkeypatch.setattr(config, key, value)
        replay._validate_worker_config()
        monkeypatch.setattr(config, "embed_model", "unexpected-model")
        with pytest.raises(RuntimeError, match="实际配置"):
            replay._validate_worker_config()

    def test_card_projection_retains_types_text_and_duplicate_digests(self):
        import hashlib

        from briefdesk.plugins.benchmark.replay import (
            _CARD_TEXT_COLUMNS,
            card_projection_digest,
        )

        row = {k: "" for k in _CARD_TEXT_COLUMNS}
        row.update(source="fiction", source_msg_id="message", title="虚构标题",
                   key_info=None, msg_time=0, is_verified=1, image_urls='["图"]', extra_times="[ ]")
        projected = {k: row[k] if row[k] is not None else "" for k in _CARD_TEXT_COLUMNS}
        projected.update(msg_time=0, is_verified=1, member_msg_ids=["a", "b"])
        expected = hashlib.sha256(json.dumps(projected, ensure_ascii=False, sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()[:24]
        digest = card_projection_digest(row, ["b", "a", "a"])
        assert digest == expected
        assert sorted([digest, digest]) == [digest, digest]
        assert card_projection_digest(row | {"id": "random", "created_at": "random"}, ["a", "b"]) == digest
        for changed in ({"title": "另一个标题"}, {"msg_time": 7}, {"msg_time": "0"}, {"extra_times": "[]"}):
            assert card_projection_digest(row | changed, ["a", "b"]) != digest
        assert card_projection_digest(row, ["a"]) != digest

    async def test_case_finally_resets_context_even_on_failure(self, worker_conn, monkeypatch):
        from briefdesk.context.runtime import _STATES, get_runtime_state
        from briefdesk.plugins.benchmark import replay

        await get_runtime_state(worker_conn)

        async def fail(*_args, **_kwargs):
            raise RuntimeError("fictional failure")

        monkeypatch.setattr(replay, "_run_single_replay_case_inner", fail)
        with pytest.raises(RuntimeError):
            await replay._run_single_replay_case(
                ReplaySessionCase(id="fiction", messages=[{"msg_id": "m", "content": "虚构正文"}], expected_cards=[]),
                ReplayDatasetFile(), worker_conn=worker_conn)
        assert id(worker_conn) not in _STATES

    def test_stub_replay_cards_with_optional_timestamps(self, tmp_path: Path) -> None:
        from briefdesk.plugins.benchmark import replay

        untimed: dict[str, Any] = {
            "msg_id": "photo", "session_id": "flow", "content": "校园摄影社招新报名通知",
        }
        timed: dict[str, Any] = {
            "msg_id": "library", "session_id": "flow", "content": "图书馆开放时间调整公告",
            "timestamp": 1770000000,
        }
        cases = [
            {
                "id": label,
                "messages": messages,
                "expected_cards": [
                    {
                        "category": "活动通知",
                        "required_msg_ids": [m["msg_id"]],
                        "keywords": [m["content"]],
                    }
                    for m in messages
                ],
            }
            for label, messages in (
                ("timed", [timed]), ("untimed", [untimed]), ("mixed", [untimed, timed]),
            )
        ]
        separator_bodies = (
            "校园摄影社招新报名通知",
            "迎新晚会安排: 报名后请到礼堂签到",
            "[公告]: 图书馆开放时间调整为上午九点至下午五点，请提前预约",
        )
        for i, body in enumerate(separator_bodies):
            cases.append({
                "id": f"untimed-name-separator-{i}",
                "messages": [{
                    **untimed, "sender_name": "值班: " + "Z" * 30, "content": body,
                }],
                "expected_cards": [{
                    "category": "活动通知", "required_msg_ids": ["photo"],
                    "keywords": [body],
                }],
            })
        cases.append({
            "id": "untimed-date-name-separator",
            "messages": [{
                **untimed, "sender_name": "值班 [2026-04-01 09:00]: " + "Z" * 30,
            }],
            "expected_cards": [{
                "category": "活动通知", "required_msg_ids": ["photo"],
                "keywords": [untimed["content"]],
            }],
        })
        ds = tmp_path / "replay.json"
        ds.write_text(json.dumps({"feature": "replay", "cases": cases}), encoding="utf-8")
        result = replay.run_replay_dataset_isolated(ds, ai_provider="stub")
        assert [
            (c["case_id"], c["actual_cards"], c["matched_cards"], c["error"])
            for c in result["cases"]
        ] == [
            ("timed", 1, 1, None), ("untimed", 1, 1, None), ("mixed", 2, 2, None),
            *((f"untimed-name-separator-{i}", 1, 1, None) for i in range(3)),
            ("untimed-date-name-separator", 1, 1, None),
        ]
        assert result["summary"]["error_cases"] == 0

    @pytest.mark.usefixtures("replay_process")
    async def test_live_singleton_is_untouched_and_worker_direct_call_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from briefdesk import pipeline, stages
        from briefdesk.plugins.benchmark import replay
        from briefdesk.plugins.classify.plugin import ClassifyPlugin

        prod = tmp_path / "production.sqlite"
        monkeypatch.setattr(config, "db_path", str(prod))
        conn = await core_db.get_db()
        embed = await core_db.get_embed_db()
        pipeline.set_processing_paused(True)
        stage = ClassifyPlugin()
        stages.register_stage(stage)
        context = object()
        monkeypatch.setattr(stages, "_context", context)
        await conn.executescript("""
            INSERT INTO items (id,category,title,source_quote,source_group,source_msg_id,created_at)
                VALUES ('seed','活动通知','虚构标题','虚构正文','虚构群','seed-msg','2026-01-01');
            INSERT INTO sessions (source,session_id,name,is_group,enabled)
                VALUES ('bench','seed-session','虚构群',1,1);
            INSERT INTO raw_messages (source,msg_id,session_id,group_name,sender_id,content,timestamp)
                VALUES ('bench','seed-msg','seed-session','虚构群','sender','虚构正文',100);
            INSERT INTO processed_messages VALUES ('bench','seed-msg','2026-01-01');
            INSERT INTO enriched_messages VALUES ('bench','seed-msg','虚构正文','2026-01-01');
            INSERT INTO burst_members VALUES ('burst','seed','bench','seed-msg',0,'2026-01-01');
            INSERT INTO item_embeddings VALUES ('seed','stub','[0]','2026-01-01');
            INSERT INTO message_context_meta VALUES
                ('bench','seed-msg','seed-session','','[]','burst','seed',100);
            INSERT INTO session_context_stats VALUES ('bench','seed-session',2,4,0,0,0,100);
        """)
        await conn.commit()

        async def snapshot() -> dict[str, list[tuple[Any, ...]]]:
            tables = await core_db._fetchall(conn, "SELECT name FROM sqlite_master WHERE type='table'")
            return {
                str(row[0]): [tuple(r) for r in await core_db._fetchall(conn, f'SELECT * FROM "{row[0]}" ORDER BY rowid')]
                for row in tables
            }

        ds = tmp_path / "replay.json"
        ds.write_text(json.dumps({"feature": "replay", "cases": [
            {"id": "live-flow", "messages": [{"msg_id": "m1", "content": "校园摄影社招新报名通知", "session_id": "flow", "timestamp": 1770000000}],
             "expected_cards": [{"category": "活动通知", "required_msg_ids": ["m1"]}]},
            {"id": "live-filtered", "messages": [{"msg_id": "m2", "content": "收到", "session_id": "flow", "timestamp": 1770000010}]},
        ]}), encoding="utf-8")
        dataset = replay.load_replay_dataset_file(ds)
        case = replay.parse_replay_cases(dataset)[0]
        before = await snapshot()
        assert all(before[table] for table in replay._REPLAY_TABLES_TO_CLEAR)
        from briefdesk import announcements
        from briefdesk.context.runtime import _STATES, get_runtime_state

        runtime = await get_runtime_state(conn)
        await announcements.announce_reason(
            "embedding_dim_mismatch", runtime.owner, "warning", "虚构运行时原因")
        announcement_snapshot = announcements.get_announcements()
        changes = conn.total_changes, embed.total_changes
        registry = stages._stages

        async def assert_untouched() -> None:
            assert await core_db.get_db() is conn
            assert await core_db.get_embed_db() is embed
            assert (conn.total_changes, embed.total_changes) == changes
            assert await snapshot() == before
            assert pipeline._processing_paused is True
            assert stages._stages is registry and registry == {stage.slot: [stage]}
            assert stages.get_context() is context
            assert _STATES.get(id(conn)) is runtime and runtime.active
            assert announcements.get_announcements() == announcement_snapshot

        monkeypatch.delenv("BRIEFDESK_REPLAY_ROOT", raising=False)
        with pytest.raises(RuntimeError, match="worker 连接"):
            await replay._run_single_replay_case(case, dataset)
        await assert_untouched()
        with pytest.raises(RuntimeError, match="授权上下文"):
            await replay._run_single_replay_case(case, dataset, worker_conn=conn)
        await assert_untouched()
        with pytest.raises(RuntimeError, match="授权上下文"):
            await replay._run_replay_worker(ds, ai_provider="stub")
        await assert_untouched()

        # 合法临时授权和配置也不能把已存活生产单例伪装成 scratch 连接。
        _authorize_replay_worker(tmp_path / "owned", monkeypatch)
        with pytest.raises(RuntimeError, match="非隔离数据库连接"):
            await replay._run_single_replay_case(case, dataset, worker_conn=conn)
        await assert_untouched()
        with pytest.raises(RuntimeError, match="非隔离数据库连接"):
            await replay._clear_replay_tables(conn)
        await assert_untouched()
        with pytest.raises(RuntimeError, match="非隔离数据库连接"):
            await replay._run_replay_worker(ds, ai_provider="stub")
        await assert_untouched()
        assert not Path(config.db_path).exists()
        monkeypatch.setattr(config, "db_path", str(prod))
        result = replay.run_replay_dataset_isolated(ds, ai_provider="stub")
        assert result["summary"]["cases"] == 2
        assert result["summary"]["matched_cards"] == 1
        assert result["summary"]["error_cases"] == 0
        await assert_untouched()

    @pytest.mark.parametrize("replace_main", [True, False], ids=["main", "embed"])
    async def test_single_case_rechecks_worker_connections_before_clear(
        self, worker_conn: aiosqlite.Connection, tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch, replace_main: bool,
    ) -> None:
        from briefdesk.plugins.benchmark import replay

        case = ReplaySessionCase.model_validate({
            "id": "changed-connection", "messages": [{"msg_id": "seed", "content": "收到"}],
        })
        # 换成同一临时文件的另一主连接，或在启动后混入外部向量连接，均须在清表前拒绝。
        path = Path(config.db_path) if replace_main else tmp_path / "external.sqlite"
        error = "被替换" if replace_main else "非隔离数据库连接"
        changes = worker_conn.total_changes
        async with aiosqlite.connect(path) as replacement:
            with monkeypatch.context() as patch:
                patch.setattr(core_db, "_db" if replace_main else "_embed_db", replacement)
                with pytest.raises(RuntimeError, match=error):
                    await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
                assert replacement.total_changes == 0
                assert worker_conn.total_changes == changes

    @pytest.mark.parametrize("drift", ["token", "config"])
    async def test_single_case_rechecks_worker_authorization_before_clear(
        self, worker_conn: aiosqlite.Connection, monkeypatch: pytest.MonkeyPatch, drift: str,
    ) -> None:
        from briefdesk.plugins.benchmark import replay

        case = ReplaySessionCase.model_validate({
            "id": "changed-authorization", "messages": [{"msg_id": "seed", "content": "收到"}],
        })
        if drift == "token":
            monkeypatch.delenv("BRIEFDESK_REPLAY_TOKEN")
            error = "授权上下文"
        else:
            monkeypatch.setattr(config, "ai_pseudonymize_names", "on")
            error = "实际配置"
        changes = worker_conn.total_changes
        with pytest.raises(RuntimeError, match=error):
            await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert worker_conn.total_changes == changes

    def test_directory_categories_and_large_burst_window_are_independent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from briefdesk.plugins.benchmark import replay

        directory = tmp_path / "datasets"
        directory.mkdir()
        for filename, category, custom in (("a.json", "虚构类别", True), ("b.json", "活动通知", False)):
            data: dict[str, Any] = {"feature": "replay", "cases": [{
                "id": filename, "messages": [
                    {"msg_id": "one", "content": "校园摄影社招新报名通知", "sender_id": "person", "session_id": "flow", "timestamp": 1770000000},
                    {"msg_id": "two", "content": "五点集合", "sender_id": "person", "session_id": "flow", "timestamp": 1770000150},
                ], "expected_cards": [{"category": category, "required_msg_ids": ["one", "two"]}],
            }]}
            if custom:
                data["categories"] = [{"name": category}]
            (directory / filename).write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(config, "realtime_burst_debounce_seconds", 180)
        together = replay.run_replay_dataset_isolated(directory, ai_provider="stub")
        alone = replay.run_replay_dataset_isolated(directory / "b.json", ai_provider="stub")
        assert together["summary"]["matched_cards"] == 2
        assert together["cases"][1] == alone["cases"][0]
        assert together["realtime_burst_debounce_seconds"] == 180
        assert together["summary"]["burst_integrity_rate"] == 1.0

    def test_replay_freezes_self_and_merge_settings_and_skips_own_reports(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        from briefdesk.plugins.benchmark import replay

        case = {"id": "self", "messages": [{"msg_id": "self-message", "content": "校园摄影社招新报名通知", "is_self": True, "session_id": "session", "timestamp": 1770000000}], "expected_cards": [{"category": "活动通知", "required_msg_ids": ["self-message"]}]}
        (tmp_path / "dataset.json").write_text(json.dumps({"feature": "replay", "cases": [case]}), encoding="utf-8")
        monkeypatch.setattr(config, "ignore_self", False)
        monkeypatch.setattr(config, "merge_window_minutes", 0)
        monkeypatch.setattr(config, "merge_max_candidates", 1)
        captured_env: dict[str, str] = {}
        real_run = subprocess.run

        def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_env.update(kwargs["env"])
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(replay.subprocess, "run", capture_run)
        first = replay.run_replay_dataset_isolated(tmp_path, ai_provider="stub", out_dir=tmp_path)
        second = replay.run_replay_dataset_isolated(tmp_path, ai_provider="stub", out_dir=tmp_path)
        assert first["summary"]["matched_cards"] == second["summary"]["matched_cards"] == 1
        assert second["summary"]["cases"] == 1
        assert captured_env["MERGE_WINDOW_MINUTES"] == "0"
        assert captured_env["MERGE_MAX_CANDIDATES"] == "1"
        assert first["pipeline_settings"]["ignore_self"] is False
        assert first["pipeline_settings"]["merge_window_minutes"] == 0
        assert first["pipeline_settings"]["merge_max_candidates"] == 1
        assert first["schema"] == "replay-report-v1"
        legacy = {key: value for key, value in first.items() if key != "schema"}
        (tmp_path / "legacy-report.json").write_text(json.dumps(legacy), encoding="utf-8")
        assert replay._resolve_replay_files(tmp_path) == [tmp_path / "dataset.json"]

    async def test_replay_disabled_merge_matches_actual_pipeline_setting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        import importlib

        from briefdesk.plugins.benchmark import replay

        merge_plugin = importlib.import_module("briefdesk.plugins.merge.plugin")
        calls: list[str] = []

        async def merge(*_args: Any, **_kwargs: Any) -> bool:
            calls.append("judge")
            return True

        monkeypatch.setattr(merge_plugin, "judge_merge", merge)
        case = ReplaySessionCase.model_validate({"id": "merge-setting", "messages": [
            {"msg_id": "one", "content": "校园摄影社招新报名通知", "sender_id": "one-person", "session_id": "session", "timestamp": 1770000000},
            {"msg_id": "two", "content": "校园摄影社报名补充材料说明", "sender_id": "two-person", "session_id": "session", "timestamp": 1770000030},
        ]})
        monkeypatch.setattr(config, "merge_window_minutes", 0)
        disabled = await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert disabled.actual_cards == 2 and calls == []
        monkeypatch.setattr(config, "merge_window_minutes", 10)
        enabled = await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert enabled.actual_cards == 1 and calls

        # 让三个独立卡片都保留，观察真实 worker 传给查询层的候选上限；同时取一次
        # 未限流结果证明候选池确实超过上限，避免只断言配置回显。
        monkeypatch.setattr(config, "merge_max_candidates", 1)
        async def no_merge(*_args: Any, **_kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(merge_plugin, "judge_merge", no_merge)
        original_candidates = merge_plugin.get_merge_candidates
        observed: list[tuple[int, int, int]] = []

        async def tracked_candidates(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            limit = int(kwargs["limit"])
            limited = await original_candidates(*args, **kwargs)
            unlimited_kwargs = dict(kwargs)
            unlimited_kwargs["limit"] = 99
            unlimited = await original_candidates(*args, **unlimited_kwargs)
            observed.append((limit, len(limited), len(unlimited)))
            return limited

        monkeypatch.setattr(merge_plugin, "get_merge_candidates", tracked_candidates)
        many = tmp_path / "many-candidates.json"
        many.write_text(json.dumps({"feature": "replay", "cases": [{
            "id": "many-candidates",
            "messages": [
                {"msg_id": "one", "content": "校园摄影社招新报名通知", "sender_id": "one-person", "session_id": "session", "timestamp": 1770000000},
                {"msg_id": "two", "content": "校园摄影社报名补充材料说明", "sender_id": "two-person", "session_id": "session", "timestamp": 1770000030},
                {"msg_id": "three", "content": "校园摄影社面试地点调整说明", "sender_id": "three-person", "session_id": "session", "timestamp": 1770000060},
            ],
        }]}), encoding="utf-8")
        report = await replay._run_replay_worker(many, ai_provider="stub")
        assert report["pipeline_settings"]["merge_max_candidates"] == 1
        assert any(unlimited > limit for limit, _limited, unlimited in observed)
        assert all(limited <= limit for limit, limited, _unlimited in observed)

    async def test_pipeline_failure_is_error_but_filtering_is_success(
        self, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk.plugins.benchmark import replay

        case = ReplaySessionCase.model_validate({"id": "failure", "messages": [
            {"msg_id": "m", "content": "校园摄影社招新报名通知", "session_id": "flow", "timestamp": 1770000000}
        ]})

        async def failed(*_args: Any, **_kwargs: Any) -> bool:
            return False

        monkeypatch.setattr(replay, "process_all_batches", failed)
        with pytest.raises(RuntimeError, match="明确返回失败"):
            await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        case.messages[0].content = "收到"
        ev = await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert ev.error is None
        assert ev.actual_cards == 0

    async def test_actual_pipeline_classification_failure_and_disabled_session_contrast(
        self, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk.plugins.benchmark import replay
        from briefdesk.plugins.classify import engine as classify_engine
        from briefdesk.types import ClassifyOutcome

        case = ReplaySessionCase.model_validate({"id": "pipeline", "messages": [
            {"msg_id": "message", "content": "校园摄影社招新报名通知", "session_id": "flow", "timestamp": 1770000000}
        ], "expected_cards": [{"category": "活动通知", "required_msg_ids": ["message"]}]})
        successful = await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert successful.matched_cards == 1 and successful.error is None

        async def all_failed(messages: list[Any], **_kwargs: Any) -> ClassifyOutcome:
            return ClassifyOutcome(results=[], failed=list(range(len(messages))))

        monkeypatch.setattr(classify_engine, "classify_batch", all_failed)
        with pytest.raises(RuntimeError, match="明确返回失败"):
            await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)

        original_seed = replay._seed_replay_sessions

        async def disabled(conn: aiosqlite.Connection, messages: list[Any]) -> None:
            await original_seed(conn, messages)
            await conn.execute("UPDATE sessions SET enabled=0")
            await conn.commit()

        monkeypatch.setattr(replay, "_seed_replay_sessions", disabled)
        filtered = await replay._run_single_replay_case(case, ReplayDatasetFile(), worker_conn=worker_conn)
        assert filtered.actual_cards == 0 and filtered.error is None

    async def test_replay_classify_batches_preserve_result_and_failure_indexes(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from briefdesk.plugins.benchmark import replay
        from briefdesk.plugins.classify import engine as classify_engine
        from briefdesk.types import ClassifyObservation, ClassifyOutcome, ClassifyResult

        case = ReplaySessionCase.model_validate({
            "id": "batch-indexes", "messages": [
                {"msg_id": str(i), "session_id": "flow", "content": "校园摄影社招新报名通知"}
                for i in range(52)
            ],
        })
        outcomes: list[ClassifyOutcome] = []

        async def classified(messages: list[Any], **_kwargs: Any) -> ClassifyOutcome:
            last = len(messages) - 1
            outcome = ClassifyOutcome(
                [ClassifyResult(msg_index=0, category="活动通知")], [last], [0],
                [ClassifyObservation(msg_index=0, outcome="include"),
                 ClassifyObservation(msg_index=last, outcome="error")],
            )
            outcomes.append(outcome)
            return outcome

        monkeypatch.setattr(classify_engine, "classify_batch", classified)
        result = await replay._classify_replay_batch([m.to_internal() for m in case.messages])
        assert [row.msg_index for row in result.results] == [0, 50]
        assert result.failed == [49, 51] and result.time_indexes == [0, 50]
        assert [row.msg_index for row in result.observations] == [0, 49, 50, 51]
        assert [row.results[0].msg_index for row in outcomes] == [0, 0]

    async def test_replay_long_source_finishes_budgeted_batches_without_splitting_bursts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection,
    ) -> None:
        from briefdesk.plugins.benchmark import replay
        from briefdesk.plugins.classify import engine as classify_engine

        messages: list[dict[str, Any]] = [{
            "msg_id": str(i), "session_id": "flow", "sender_id": str(i),
            "timestamp": 1770000000 + i,
            "content": f"校园活动报名通知{i}号".ljust(800, "文"),
        } for i in range(60)]
        # 原始条数切在这里会把两条同人补充分开；分类切批必须在聚合之后。
        burst: list[dict[str, Any]] = [{
            "msg_id": f"burst-{i}", "session_id": "flow", "sender_id": "burst-person",
            "timestamp": 1770000049, "content": content,
        } for i, content in enumerate(("校园摄影社报名材料补充说明", "签到地点在图书馆门口"))]
        messages[49:49] = burst
        expected: list[dict[str, Any]] = [{
            "category": "活动通知", "required_msg_ids": [str(i)],
            "keywords": [f"校园活动报名通知{i}号"],
        } for i in range(60)]
        expected.append({
            "category": "活动通知", "required_msg_ids": ["burst-0", "burst-1"],
            "keywords": [m["content"] for m in burst],
        })
        dataset = ReplayDatasetFile.model_validate({
            "feature": "replay", "cases": [{"id": "long-flow", "messages": messages, "expected_cards": expected}],
        })
        parsed = ReplaySessionCase.model_validate(dataset.cases[0])
        internal = [m.to_internal() for m in parsed.messages]
        assert classify_engine._build_user_message_ex(classify_engine._group_messages(internal))[1]
        path = tmp_path / "long-replay.json"
        path.write_text(dataset.model_dump_json(), encoding="utf-8")
        classify = classify_engine.classify_batch
        calls: list[list[Any]] = []

        async def tracked(messages: list[Any], **kwargs: Any) -> Any:
            calls.append(messages)
            return await classify(messages, **kwargs)

        monkeypatch.setattr(classify_engine, "classify_batch", tracked)
        monkeypatch.setattr(config, "merge_window_minutes", 0)
        report = await replay._run_replay_worker(path, ai_provider="stub")
        (case,) = report["cases"]
        assert case["error"] is None
        assert case["actual_cards"] == case["matched_cards"] == 61
        assert report["summary"]["error_cases"] == 0
        assert report["summary"]["burst_integrity_rate"] == 1.0
        assert len(calls) >= 2 and sum(map(len, calls)) == 61
        assert all(len(batch) <= 50 for batch in calls)
        assert all(not classify_engine._build_user_message_ex(classify_engine._group_messages(batch))[1] for batch in calls)
        combined = [m for batch in calls for m in batch if m.msg_id == "burst-0"]
        assert len(combined) == 1 and all(m["content"] in combined[0].content for m in burst)

    async def test_replay_incomplete_classification_excluded_from_scores(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk.plugins.benchmark import replay
        from briefdesk.plugins.classify import engine as classify_engine
        from briefdesk.types import ClassifyOutcome

        def message(mid: str, source: str = "bench") -> dict[str, Any]:
            return {"msg_id": mid, "source": source, "session_id": "flow", "sender_id": mid,
                    "timestamp": 1770000000, "content": f"校园摄影社招新报名通知 {mid}"}

        # 同源同会话、不同发送者，不能被连发聚合缩短；走真实字符预算。
        large = [{**message(str(i)), "content": f"活动通知{i}".ljust(800, "文")} for i in range(60)]
        cases = [
            {"id": "partial", "messages": [message("first", "weflow"), message("failed", "weflow"),
                                           message("other-source")],
             "expected_cards": [{"category": "活动通知", "required_msg_ids": ["first", "failed"]}]},
            {"id": "budget", "messages": large,
             "expected_cards": [{"category": "活动通知", "required_msg_ids": [str(i)]} for i in range(60)]},
            {"id": "filtered", "messages": [message("filtered")], "expected_excluded_msg_ids": ["filtered"]},
            {"id": "complete", "messages": [message("ok")],
             "expected_cards": [{"category": "活动通知", "required_msg_ids": ["ok"]}]},
        ]
        path = tmp_path / "replay.json"
        path.write_text(json.dumps({"feature": "replay", "cases": cases}), encoding="utf-8")
        classify = classify_engine.classify_batch
        outcomes: dict[str, ClassifyOutcome] = {}

        async def controlled(messages: list[Any], **kwargs: Any) -> ClassifyOutcome:
            mid = messages[0].msg_id
            if mid == "first":
                result = await classify(messages[:1], **kwargs)
                result.failed.append(1)
            elif mid == "filtered":
                result = ClassifyOutcome(results=[], failed=[])
            else:
                result = await classify(messages, **kwargs)
            outcomes[mid] = result
            return result

        monkeypatch.setattr(classify_engine, "classify_batch", controlled)
        monkeypatch.setattr(config, "merge_window_minutes", 0)
        report = await replay._run_replay_worker(path, ai_provider="stub")
        partial, budget, filtered, complete = report["cases"]
        assert outcomes["first"].results and outcomes["first"].failed == [1]
        assert outcomes["0"].results and not outcomes["0"].failed
        assert "回放不完整" in partial["error"]
        assert budget["error"] is None and budget["actual_cards"] == budget["matched_cards"] == 60
        assert "filtered" in outcomes and filtered["error"] is None and filtered["actual_cards"] == 0
        assert complete["error"] is None and complete["matched_cards"] == 1
        summary = report["summary"]
        assert summary["cases"] == 4 and summary["error_cases"] == 1
        assert summary["expected_cards"] == summary["actual_cards"] == summary["matched_cards"] == 61
        assert summary["burst_expected"] == 0 and summary["burst_integrity_rate"] is None

    @pytest.mark.parametrize("failure", ["timeout", "interrupt", "exit"])
    def test_owned_worker_is_reaped_and_temp_directory_removed(
        self, failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import subprocess

        from briefdesk.plugins.benchmark import replay

        ds = tmp_path / "empty.json"
        ds.write_text('{"feature":"replay","cases":[]}', encoding="utf-8")
        if failure == "exit":
            ds.write_text("invalid replay dataset", encoding="utf-8")
        real_run = subprocess.run
        real_popen = subprocess.Popen
        children: list[Any] = []
        roots: list[Path] = []

        def track(*args: Any, **kwargs: Any) -> Any:
            child = real_popen(*args, **kwargs)
            children.append(child)
            return child

        def run(cmd: list[str], **kwargs: Any) -> Any:
            roots.append(Path(kwargs["env"]["BRIEFDESK_REPLAY_ROOT"]))
            if failure == "exit":
                return real_run(cmd, **kwargs)
            kwargs["timeout"] = 0.01
            if failure == "interrupt":
                original = subprocess.Popen.communicate

                def interrupted(child: Any, *args: Any, **kw: Any) -> Any:
                    monkeypatch.setattr(subprocess.Popen, "communicate", original)
                    raise KeyboardInterrupt

                monkeypatch.setattr(subprocess.Popen, "communicate", interrupted)
            return real_run(cmd, **kwargs)

        # 保留真实 Popen 类型，只包装构造以便检查拥有的句柄终态。
        monkeypatch.setattr(replay.subprocess, "run", run)
        if failure == "interrupt":
            original_enter = real_popen.__enter__

            def entered(child: Any) -> Any:
                children.append(child)
                return original_enter(child)

            monkeypatch.setattr(real_popen, "__enter__", entered)
        else:
            monkeypatch.setattr(subprocess, "Popen", track)
        expected = {"timeout": subprocess.TimeoutExpired, "interrupt": KeyboardInterrupt, "exit": RuntimeError}[failure]
        with pytest.raises(expected):
            replay.run_replay_dataset_isolated(ds, ai_provider="stub")
        assert children and all(child.poll() is not None for child in children)
        assert roots and all(not root.exists() for root in roots)

    def test_non_replay_stub_never_reaches_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def forbidden(*_args: Any, **_kwargs: Any) -> None:
            pytest.fail("真实 Provider 不应被触达")

        monkeypatch.setattr(bench_cli, "run_benchmark", forbidden)
        assert bench_cli.main(["--feature", "attach", "--ai-provider", "stub"]) == 2

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_replay_cli_rejects_charts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], dry_run: bool
    ) -> None:
        path = tmp_path / "replay.json"
        path.write_text(json.dumps({"feature": "replay", "cases": []}), encoding="utf-8")
        out = tmp_path / "reports"
        args = ["--replay", str(path), "--charts", "--ai-provider", "stub", "--out", str(out)]
        if dry_run:
            args.append("--dry-run")
        with patch("briefdesk.plugins.benchmark.replay.run_replay_dataset_isolated") as run:
            assert bench_cli.main(args) == 2
            run.assert_not_called()
        assert "--replay 不支持 --charts" in capsys.readouterr().err
        assert not out.exists()

    def test_replay_schema_rejects_out_of_order_and_overlap(self) -> None:
        with pytest.raises(ValidationError):
            ReplaySessionCase.model_validate(
                {
                    "id": "rp-bad-order",
                    "messages": [
                        {"msg_id": "m1", "content": "晚", "timestamp": 200},
                        {"msg_id": "m2", "content": "早", "timestamp": 100},
                    ],
                }
            )
        with pytest.raises(ValidationError):
            ReplaySessionCase.model_validate(
                {
                    "id": "rp-bad-card",
                    "messages": [{"msg_id": "m1", "content": "正文", "timestamp": 100}],
                    "expected_cards": [
                        {
                            "category": "活动通知",
                            "required_msg_ids": ["m1"],
                            "forbidden_msg_ids": ["m1"],
                        }
                    ],
                }
            )

    @pytest.mark.parametrize("required,forbidden,excluded,reason", [
        (["m", "m"], [], [], "重复"), (["m"], ["n", "n"], [], "重复"),
        (["m"], [], ["n", "n"], "重复"), ([" "], [], [], "空消息"),
        (["m"], [""], [], "空消息"), (["m"], [], [" "], "空消息"),
        (["missing"], [], [], "本例"), (["m"], ["missing"], [], "本例"),
        (["m"], [], ["missing"], "本例"), (["m"], [], ["m"], "交叠"),
    ])
    def test_replay_invalid_references_rejected_by_schema_and_dry_run(
        self, required: list[str], forbidden: list[str], excluded: list[str], reason: str,
        tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        case = {"id": "invalid", "messages": [{"msg_id": mid, "content": "正文"} for mid in ("m", "n")],
                "expected_cards": [{"category": "活动通知", "required_msg_ids": required,
                                    "forbidden_msg_ids": forbidden}], "expected_excluded_msg_ids": excluded}
        with pytest.raises(ValidationError, match=reason):
            ReplaySessionCase.model_validate(case)
        path = tmp_path / "replay.json"
        path.write_text(json.dumps({"feature": "replay", "cases": [case]}), encoding="utf-8")
        assert bench_cli.main(["--replay", str(path), "--dry-run"]) == 1
        assert reason in capsys.readouterr().err

    def test_replay_counts_unique_members_and_one_real_leak(self) -> None:
        from briefdesk.plugins.benchmark import replay

        case = ReplaySessionCase.model_validate({
            "id": "leak", "messages": [{"msg_id": mid, "content": "正文"} for mid in ("m", "n")],
            "expected_cards": [{"category": "活动通知", "required_msg_ids": ["m"]}],
            "expected_excluded_msg_ids": ["n"],
        })
        card = replay._ActualReplayCard("item", "活动通知", "", "", "", "", frozenset({"m", "n"}))
        ev = replay.evaluate_replay_case(case, [card])
        assert ev.matched_cards == 1 and ev.noise_leak_count == 1
        assert ev.burst_expected == ev.burst_intact == 0
        # 即使调用方在校验后修改列表，度量也只按唯一 ID 计数。
        case.expected_cards[0].required_msg_ids.append("m")
        case.expected_excluded_msg_ids.append("n")
        assert replay.evaluate_replay_case(case, [card]) == ev

    def test_replay_isolated_subprocess_with_prod_file_and_multi_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 模拟父进程已存在并写入生产库：replay 经独立子进程跑至少两条会话与混合 source，
        # 绝不修改父进程生产库，且支持分类前同人连发聚合与噪声硬预滤
        prod_db = tmp_path / "prod.sqlite"
        conn = sqlite3.connect(prod_db)
        conn.execute("CREATE TABLE sentinel (k TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO sentinel VALUES ('untouched')")
        conn.commit()
        conn.close()
        before_bytes = prod_db.read_bytes()
        monkeypatch.setattr(config, "db_path", str(prod_db))

        replay_file = tmp_path / "replay.json"
        replay_file.write_text(
            json.dumps(
                {
                    "feature": "replay",
                    "cases": [
                        {
                            "id": "rp-burst-and-noise",
                            "origin": "manual",
                            "source_kind": "synthetic",
                            "messages": [
                                {
                                    "msg_id": "b1",
                                    "content": "出校园二手台灯，护眼款九成新",
                                    "sender_name": "张三",
                                    "sender_id": "u1",
                                    "session_id": "s-trade",
                                    "group_name": "二手群",
                                    "timestamp": 1770000100,
                                    "source": "weflow",
                                },
                                {
                                    "msg_id": "b2",
                                    "content": "35元自提",
                                    "sender_name": "张三",
                                    "sender_id": "u1",
                                    "session_id": "s-trade",
                                    "group_name": "二手群",
                                    "timestamp": 1770000110,
                                    "source": "weflow",
                                },
                                {
                                    "msg_id": "noise-hi",
                                    "content": "收到",
                                    "sender_name": "路人",
                                    "sender_id": "u9",
                                    "session_id": "s-trade",
                                    "group_name": "二手群",
                                    "timestamp": 1770000120,
                                    "source": "weflow",
                                },
                            ],
                            "expected_cards": [
                                {
                                    "category": "活动通知",  # stub 默认归第一启用类
                                    "required_msg_ids": ["b1", "b2"],
                                    "forbidden_msg_ids": ["noise-hi"],
                                    "keywords": ["台灯", "35元"],
                                }
                            ],
                            "expected_excluded_msg_ids": ["noise-hi"],
                        },
                        {
                            "id": "rp-multi-source",
                            "origin": "manual",
                            "source_kind": "synthetic",
                            "messages": [
                                {
                                    "msg_id": "wf-1",
                                    "content": "摄影社周六下午三点招新面试，体育馆门口集合",
                                    "sender_name": "甲",
                                    "sender_id": "u10",
                                    "session_id": "s-a",
                                    "group_name": "群A",
                                    "timestamp": 1770001000,
                                    "source": "weflow",
                                },
                                {
                                    "msg_id": "qq-1",
                                    "content": "计算机学院周五晚七点讲座，主楼报告厅欢迎参加",
                                    "sender_name": "乙",
                                    "sender_id": "u20",
                                    "session_id": "s-b",
                                    "group_name": "群B",
                                    "timestamp": 1770001010,
                                    "source": "qqflow",
                                },
                            ],
                            "expected_cards": [
                                {
                                    "category": "活动通知",
                                    "required_msg_ids": ["wf-1"],
                                },
                                {
                                    "category": "活动通知",
                                    "required_msg_ids": ["qq-1"],
                                },
                            ],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_dir = tmp_path / "reports"
        rc = bench_cli.main(
            [
                "--replay",
                str(replay_file),
                "--ai-provider",
                "stub",
                "--out",
                str(out_dir),
            ]
        )
        assert rc == 0
        reports = list(out_dir.glob("replay-*.json"))
        assert len(reports) == 1
        assert list(out_dir.iterdir()) == reports
        payload = json.loads(reports[0].read_text(encoding="utf-8"))
        summary = payload["summary"]
        assert summary["cases"] == 2
        assert summary["error_cases"] == 0
        assert summary["matched_cards"] == 3
        assert summary["burst_integrity_rate"] == 1.0
        assert summary["noise_leak_count"] == 0
        # 父进程生产库字节与状态完全未受触碰
        assert prod_db.read_bytes() == before_bytes
        assert core_db._db_closed is False

    def test_canonical_case_digest_strips_injected_metadata(self) -> None:
        raw_case = {
            "id": "att-d1",
            "origin": "manual",
            "source_kind": "real",
            "head": {"msg_id": "h1", "content": "头"},
            "candidate": {"msg_id": "c1", "content": "补"},
            "expected": {"attach": True},
        }
        injected = {**raw_case, "_file": "attach.json", "feature": "attach"}
        assert canonical_case_digest("attach", raw_case) == canonical_case_digest(
            "attach", injected
        )
        with pytest.raises(DatasetError):
            canonical_case_digest("unknown_feature", raw_case)

    def test_replay_worker_rejects_unowned_or_external_db_and_forged_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import os

        from briefdesk.plugins.benchmark import replay as replay_mod

        ds = tmp_path / "replay.json"
        ds.write_text(json.dumps({"feature": "replay", "cases": []}), encoding="utf-8")
        out_json = tmp_path / "out.json"
        called: list[str] = []

        async def _fake_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            called.append("ran")
            return {}

        monkeypatch.setattr(replay_mod, "_run_replay_worker", _fake_run)
        monkeypatch.delenv("BRIEFDESK_REPLAY_ROOT", raising=False)
        monkeypatch.delenv("BRIEFDESK_REPLAY_TOKEN", raising=False)

        # 1) 无授权上下文直接调 worker → 拒绝
        rc1 = replay_mod.main(
            ["--dataset", str(ds), "--db", str(tmp_path / "ext.sqlite"), "--out-json", str(out_json)]
        )
        assert rc1 == 2
        assert called == []

        # 2) 伪造环境变量但令牌不匹配 → 拒绝
        owned = tmp_path / "owned"
        owned.mkdir()
        (owned / ".replay_owned").write_text("real-token", encoding="utf-8")
        monkeypatch.setenv("BRIEFDESK_REPLAY_ROOT", str(owned))
        monkeypatch.setenv("BRIEFDESK_REPLAY_TOKEN", "wrong-token")
        rc2 = replay_mod.main(
            ["--dataset", str(ds), "--db", str(owned / "replay.sqlite"), "--out-json", str(out_json)]
        )
        assert rc2 == 2
        assert called == []

        # 3) 合法令牌但 --db 指向根目录之外（即使 DB_PATH 与 --db 相同）→ 拒绝
        monkeypatch.setenv("BRIEFDESK_REPLAY_TOKEN", "real-token")
        ext_db = tmp_path / "prod.sqlite"
        monkeypatch.setenv("DB_PATH", str(ext_db))
        rc3 = replay_mod.main(
            ["--dataset", str(ds), "--db", str(ext_db), "--out-json", str(out_json)]
        )
        assert rc3 == 2
        assert called == []

        # 4) 授权根目录内通过硬链接别名指向生产库 → 文件实体校验拒绝
        prod_db = tmp_path / "production.sqlite"
        prod_db.write_bytes(b"prod-sentinel")
        hardlink_db = owned / "replay.sqlite"
        os.link(prod_db, hardlink_db)
        assert os.path.samefile(prod_db, hardlink_db)
        monkeypatch.setattr(replay_mod.config, "db_path", str(prod_db))
        monkeypatch.setattr(replay_mod.paths, "database_path", lambda: prod_db)
        rc4 = replay_mod.main(
            ["--dataset", str(ds), "--db", str(hardlink_db), "--out-json", str(out_json)]
        )
        assert rc4 == 2
        assert called == []
        assert prod_db.read_bytes() == b"prod-sentinel"

    @pytest.mark.parametrize(("overrides", "model", "effort"), [
        ([], "custom-eval-model", "high"),
        (["--model", "replay-model"], "replay-model", "high"),
        (["--reasoning-effort", "low"], "custom-eval-model", "low"),
        (["--model", "replay-model", "--reasoning-effort", "low"], "replay-model", "low"),
    ])
    def test_replay_cli_overrides_reach_isolated_worker_and_preserve_roles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        overrides: list[str], model: str, effort: str,
    ) -> None:
        import subprocess

        from briefdesk.config import Settings
        from briefdesk.plugins.benchmark import replay as replay_mod
        from briefdesk.plugins.benchmark import supervisor as bench_sup

        # 空数据集走默认供应商的真实 worker 初始化，但不发起任何 AI 请求。
        ds = tmp_path / "replay.json"
        ds.write_text(json.dumps({"feature": "replay", "cases": []}), encoding="utf-8")
        out = tmp_path / "reports"
        monkeypatch.setenv("BRIEFDESK_KEYRING", "0")
        monkeypatch.setenv("AI_API_KEY", "replay-key-sentinel")
        monkeypatch.setenv("AI_JUDGE_API_KEY", "")
        monkeypatch.setenv("AI_GEN_API_KEY", "")
        parent = Settings(
            _env_file=None, AI_MODEL="custom-eval-model", AI_REASONING_EFFORT="high",
            AI_API_BASE="http://127.0.0.1:11434/v1", AI_JUDGE_MODEL="judge-model",
            AI_JUDGE_REASONING_EFFORT="medium",
        )
        for module in (bench_cli, replay_mod, bench_sup):
            monkeypatch.setattr(module, "config", parent)
        captured_env: dict[str, str] = {}
        real_run = subprocess.run

        def capture_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_env.update(kwargs["env"])
            # 临时目录仍存在时解析短名；回放返回后目录已被清理，无法再可靠解析。
            _assert_replay_env_paths(captured_env)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr(replay_mod.subprocess, "run", capture_run)
        assert bench_cli.main(["--replay", str(ds), "--out", str(out), *overrides]) == 0
        assert (parent.ai_model, parent.ai_reasoning_effort) == ("custom-eval-model", "high")
        assert captured_env["AI_MODEL"] == model
        assert captured_env["AI_REASONING_EFFORT"] == effort
        assert captured_env["AI_GEN_MODEL"] == captured_env["AI_GEN_REASONING_EFFORT"] == ""
        assert captured_env["AI_API_BASE"] == "http://127.0.0.1:11434/v1"
        assert captured_env["AI_PSEUDONYMIZE_NAMES"] == "off"
        assert "DB_PATH" not in captured_env
        assert "BRIEFDESK_BENCH_AI_PROFILE" in captured_env
        (report_path,) = out.glob("replay-*.json")
        raw = report_path.read_text(encoding="utf-8")
        assert "replay-key-sentinel" not in raw and "api_key" not in raw.lower()
        assert parent.ai_api_base not in raw
        payload = json.loads(raw)
        assert (payload["model"], payload["reasoning_effort"]) == (model, effort)
        judge, gen = payload["ai_roles"]["judge"], payload["ai_roles"]["gen"]
        assert (judge["model"], judge["reasoning_effort"]) == ("judge-model", "medium")
        assert (gen["model"], gen["reasoning_effort"]) == (model, effort)
        assert judge["active"] is True and gen["active"] is False

    async def test_replay_worker_applies_bench_ai_profile_before_provider(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk import ai_roles
        from briefdesk.config import Settings
        from briefdesk.plugins.benchmark import replay as replay_mod
        from briefdesk.plugins.benchmark import runner as bench_runner
        from briefdesk.plugins.benchmark import supervisor as bench_sup

        ds = tmp_path / "empty_replay.json"
        ds.write_text(json.dumps({"feature": "replay", "cases": []}), encoding="utf-8")
        default_cfg = Settings.model_validate({})
        monkeypatch.setattr(bench_sup, "config", default_cfg)
        child_env = bench_sup._child_env()
        # 模拟子进程从 _child_env() 的非密钥角色 env 重新构造 Settings：
        # 应用档案前，显式环境变量会使未启用角色误漂移为 active=True。
        child_cfg = Settings.model_validate(
            {
                "AI_JUDGE_MAX_CONCURRENCY": child_env["AI_JUDGE_MAX_CONCURRENCY"],
                "AI_GEN_MAX_CONCURRENCY": child_env["AI_GEN_MAX_CONCURRENCY"],
            }
        )
        assert ai_roles.resolve_role(child_cfg, "judge").active is True
        assert ai_roles.resolve_role(child_cfg, "gen").active is True

        monkeypatch.setattr(bench_runner, "config", child_cfg)
        monkeypatch.setenv(
            "BRIEFDESK_BENCH_AI_PROFILE", child_env["BRIEFDESK_BENCH_AI_PROFILE"]
        )
        applied_calls: list[str] = []
        orig_apply = bench_runner._apply_ai_profile

        def _tracked_apply() -> None:
            applied_calls.append("applied")
            orig_apply()

        monkeypatch.setattr(replay_mod, "_apply_ai_profile", _tracked_apply)
        await replay_mod._run_replay_worker(ds, ai_provider="stub")
        assert await core_db.get_db() is worker_conn
        assert applied_calls == ["applied"]
        assert ai_roles.resolve_role(child_cfg, "judge").active is False
        assert ai_roles.resolve_role(child_cfg, "gen").active is False

    async def test_replay_worker_restores_ai_singleton_after_success_and_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk import ai_ports
        from briefdesk.plugins.benchmark import replay as replay_mod

        sentinel = object()
        ai_ports.set_ai(sentinel)  # type: ignore[arg-type]
        installed: list[Any] = []
        real_set_ai = ai_ports.set_ai

        def track_set_ai(provider: Any) -> None:
            installed.append(provider)
            real_set_ai(provider)

        monkeypatch.setattr(ai_ports, "set_ai", track_set_ai)
        empty = tmp_path / "empty-replay.json"
        empty.write_text(json.dumps({"feature": "replay", "cases": []}), encoding="utf-8")

        await replay_mod._run_replay_worker(empty, ai_provider="stub")
        assert any(provider is not sentinel for provider in installed)
        assert ai_ports.get_ai() is sentinel

        def fail_snapshot(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("snapshot failed")

        monkeypatch.setattr(replay_mod.ai_roles, "role_report_snapshot", fail_snapshot)
        with pytest.raises(RuntimeError, match="snapshot failed"):
            await replay_mod._run_replay_worker(empty, ai_provider="stub")
        assert ai_ports.get_ai() is sentinel

    @pytest.mark.usefixtures("replay_process")
    async def test_worker_rejects_actual_config_drift_before_opening_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from briefdesk.plugins.benchmark import replay

        _authorize_replay_worker(tmp_path / "owned", monkeypatch)
        monkeypatch.setattr(config, "ai_pseudonymize_names", "on")
        with pytest.raises(RuntimeError, match="实际配置"):
            await replay._run_replay_worker(tmp_path / "unused.json", ai_provider="stub")
        assert core_db._db is None and core_db._embed_db is None
        assert not Path(config.db_path).exists()

    async def test_replay_clear_tables_propagates_sql_error(
        self, worker_conn: aiosqlite.Connection
    ) -> None:
        from briefdesk.plugins.benchmark import replay as replay_mod

        await worker_conn.execute("PRAGMA busy_timeout = 0")
        async with aiosqlite.connect(config.db_path) as writer:
            await writer.execute("BEGIN IMMEDIATE")
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                await replay_mod._clear_replay_tables(worker_conn)

    async def test_replay_clear_never_falls_back_to_an_attached_database(
        self, worker_conn: aiosqlite.Connection, tmp_path: Path
    ) -> None:
        from briefdesk.plugins.benchmark import replay as replay_mod

        await worker_conn.execute("ATTACH DATABASE ? AS other", (str(tmp_path / "other.sqlite"),))
        await worker_conn.executescript("""
            CREATE TABLE other.burst_members (id TEXT);
            INSERT INTO other.burst_members VALUES ('seed');
            DROP TABLE main.burst_members;
        """)
        changes = worker_conn.total_changes
        with pytest.raises(sqlite3.OperationalError, match=r"no such table: main\.burst_members"):
            await replay_mod._clear_replay_tables(worker_conn)
        assert worker_conn.total_changes == changes

    def test_replay_cli_dry_run_validates_without_running_worker_or_ai(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from briefdesk.plugins.benchmark import replay as replay_mod

        replay_file = tmp_path / "replay.json"
        replay_file.write_text(
            json.dumps(
                {
                    "feature": "replay",
                    "cases": [
                        {
                            "id": "rp-dry-1",
                            "origin": "cards",
                            "source_kind": "real",
                            "messages": [
                                {
                                    "msg_id": "m1",
                                    "content": "周五讲座",
                                    "sender_id": "u1",
                                    "sender_name": "甲",
                                    "session_id": "s1",
                                    "group_name": "群1",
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
        called: list[str] = []

        def _forbidden_run(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            called.append("should-not-run")
            return {}

        monkeypatch.setattr(replay_mod, "run_replay_dataset_isolated", _forbidden_run)
        rc = bench_cli.main(["--replay", str(replay_file), "--dry-run"])
        assert rc == 0
        assert called == []
        out = capsys.readouterr().out
        assert "dry-run" in out
        assert "real=1" in out

    def test_attach_layer1_retrieval_independent_of_layer2_judge_unknown(self) -> None:
        from briefdesk.plugins.benchmark.metrics import AttachCaseEval, aggregate_attach

        summary = aggregate_attach(
            [
                AttachCaseEval(
                    case_id="a1",
                    predicted=True,
                    expected=True,
                    retrieval_positive_tested=True,
                    retrieval_positive_hit=True,
                    retrieval_decision_tested=True,
                    retrieval_decision_hit=True,
                ),
                AttachCaseEval(
                    case_id="a2",
                    predicted=False,
                    expected=True,
                    retrieval_positive_tested=True,
                    retrieval_positive_hit=False,
                    retrieval_decision_tested=True,
                    retrieval_decision_hit=False,
                    error="附着判官失败（未知判定结论）",
                ),
            ]
        )
        assert summary["error_cases"] == 1
        assert summary["retrieval_positive_tested"] == 2
        assert summary["retrieval_positive_hits"] == 1
        assert summary["retrieval_positive_recall"] == pytest.approx(0.5)
        assert summary["retrieval_decision_tested"] == 2
        assert summary["retrieval_decision_hits"] == 1
        assert summary["retrieval_decision_accuracy"] == pytest.approx(0.5)

    def test_attach_retrieval_ignores_future_card_time_bonus(self) -> None:
        from briefdesk.plugins.benchmark.schema import MessageIn

        cand = MessageIn(
            msg_id="c1",
            content="补充说明",
            sender_id="u1",
            sender_name="甲",
            session_id="s1",
            timestamp=1770000100,
            source="weflow",
        )
        past_card = MessageIn(
            msg_id="h-past",
            title="讲座通知",
            content="本周讲座",
            sender_id="u1",
            sender_name="甲",
            session_id="s1",
            timestamp=1770000000,
            source="weflow",
        )
        future_card = MessageIn(
            msg_id="h-future",
            title="讲座通知",
            content="本周讲座",
            sender_id="u1",
            sender_name="甲",
            session_id="s1",
            timestamp=1770000110,
            source="weflow",
        )
        retrieved = bench_engine._retrieve_attach_candidates(cand, [future_card, past_card], top_k=2)
        assert retrieved == [("weflow", "h-past")]

    async def test_merge_partial_explicit_meta_falls_back_independently(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from briefdesk.plugins.benchmark.schema import MergeCase

        seen: list[tuple[bool | None, int | None]] = []

        async def _fake_judge_merge(
            *_args: Any,
            same_sender: bool | None = None,
            delta_seconds: int | None = None,
            **_kwargs: Any,
        ) -> bool:
            seen.append((same_sender, delta_seconds))
            return True

        monkeypatch.setattr(bench_engine, "judge_merge", _fake_judge_merge)
        case = MergeCase.model_validate(
            {
                "id": "mg-partial-1",
                "head": {
                    "msg_id": "h1",
                    "content": "团购第一条",
                    "sender_id": "u1",
                    "sender_name": "甲",
                    "session_id": "s1",
                    "timestamp": 1770000000,
                },
                "tail": {
                    "msg_id": "t1",
                    "content": "团购第二条",
                    "sender_id": "u1",
                    "sender_name": "甲",
                    "session_id": "s1",
                    "timestamp": 1770000050,
                },
                "delta_seconds": 120,
                "expected": {"merge": True},
            }
        )
        ev = await bench_engine._run_merge(case)
        assert ev.error is None
        assert seen == [(True, 120)]
