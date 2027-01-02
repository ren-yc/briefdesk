"""标定的跨字段校验、观察去重、cohort 隔离与退出码。"""

import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from briefdesk.context.calibration import calibrate, solve_threshold, validate_record
from briefdesk.context.shadow import boundary_hash, build_records
from briefdesk.context.types import (
    CARD_TEMPLATE_V1,
    SIGNAL_NAMES,
    SessionContextPolicy,
    fusion_score,
)
from tests.test_context_association import message, message_node


def labeled_record(mid, *, positive=True, score=0.5, task="recall", vector="msg_content", group="normal", obs=""):
    prior = message_node(message("prior", 9999), vector=(1., 0.), model="model")
    anchor = message_node(message(mid), vector=(1., 0.), model="model")
    template = build_records((anchor,), (prior,), (), SessionContextPolicy(),
                             boot_token="boot", batch_seq=1, embedding_status="ok")
    record = next(r for r in template if r["record_kind"] == "pair")
    signals = {name: score for name in SIGNAL_NAMES}
    if vector == "none":
        signals["cosine"] = None
    record.update(
        task=task, candidate_kind="message" if task == "recall" else "head",
        candidate_key=boundary_hash("candidate" if task == "recall" else "head", "fiction", "room", "prior"),
        group_kind=group, threshold_multiplier=SessionContextPolicy(group).threshold_multiplier,
        obs_key=hashlib.sha256((mid + task + obs).encode()).hexdigest()[:24],
        signals=signals, score=fusion_score(task, signals), vector_source=vector, no_anchor=False,
        dual_head_competition=False, low_cosine_complement=False, stratum="regular")
    if vector == "none":
        for name in ("embedding_model", "embedding_dim", "msg_template_ver", "candidate_template_ver"):
            record[name] = None
    elif vector == "card_fallback":
        record["candidate_template_ver"] = CARD_TEMPLATE_V1
    label = {
        "task": task, "source": "fiction", "session_id": "room", "msg_id": mid,
        "candidate": {"kind": record["candidate_kind"], "id": "prior"}, "label": positive,
    }
    validate_record(record)
    return record, label


def dataset(**kwargs):
    a = labeled_record("positive", **kwargs)
    b = labeled_record("negative", positive=False, score=0.1, **kwargs)
    return [a[0], b[0]], [a[1], b[1]]


@pytest.mark.parametrize("vector,task", [("msg_content", "recall"), ("none", "recall"),
                                           ("card_fallback", "attach")])
def test_analysis_observed_threshold_is_never_production_scalar(vector, task):
    records, labels = dataset(vector=vector, task=task)
    report, code = calibrate(records, labels, task=task, min_positives=1, min_negatives=1)
    assert code == 0
    cohort = report["cohorts"][0]
    assert cohort["observed_threshold"] is not None
    assert cohort["recommended_threshold"] is None and not cohort["usable_for_production"]
    assert report[f"recommended_{task}_threshold"] is None


@pytest.mark.parametrize("allow,code", [(False, 2), (True, 0)])
def test_small_sample_uses_unique_pairs_and_preserves_events(allow, code):
    records, labels = dataset()
    for i in range(10):
        value = copy.deepcopy(records[0])
        value["obs_key"] = hashlib.sha256(str(i).encode()).hexdigest()[:24]
        value["sample_weight"] = i + 1
        records.append(value)
    report, actual = calibrate(records + records, labels + labels, task="recall",
                               min_positives=2, min_negatives=2, allow_small_sample=allow,
                               expected_embedding_model="model", expected_embedding_dim=2)
    assert actual == code
    assert report["duplicate_observations"] == len(records)
    assert report["duplicate_labels"] == 2
    cohort = report["cohorts"][0]
    assert cohort["observation_events"] == 12
    assert cohort["unique_positives"] == cohort["unique_negatives"] == 1
    assert cohort["weighted_positive_mass"] == 56
    assert cohort["observed_threshold"] is not None
    assert cohort["recommended_threshold"] is None and cohort["small_sample"]


@pytest.mark.parametrize("positive", [False, True])
def test_zero_denominator_never_yields_numeric_value(positive):
    record, label = labeled_record("one", positive=positive)
    report, code = calibrate([record], [label], task="recall", allow_small_sample=True)
    assert code == 2
    assert report["cohorts"][0]["observed_threshold"] is None
    assert report["cohorts"][0]["recommended_threshold"] is None


def test_explicit_unique_main_cohort_is_required_and_sufficient():
    records, labels = dataset()
    kwargs = {"task": "recall", "min_positives": 1, "min_negatives": 1,
                  "expected_embedding_model": "model", "expected_embedding_dim": 2}
    report, code = calibrate(records, labels, **kwargs)
    assert code == 0 and report["usable_for_production"]
    assert report["recommended_recall_threshold"] == 0.5
    for changed in ({"expected_embedding_model": "other"}, {"expected_embedding_dim": 3},
                    {"expected_embedding_dim": None}):
        report, code = calibrate(records, labels, **(kwargs | changed))
        assert code == 2 and report["recommended_recall_threshold"] is None


@pytest.mark.parametrize("field,value", [
    ("score", 0.9), ("threshold_multiplier", 1.2), ("base_threshold", -1),
    ("effective_threshold", 0.3), ("above_gate", True), ("sample_weight", 0),
    ("sample_weight", float("nan")), ("embedding_status", "disabled"),
    ("vector_source", "none"), ("candidate_template_ver", "wrong"),
    ("embedding_dim", 0), ("scoring_version", "unknown"), ("policy_version", "unknown"),
    ("task", "unknown"), ("candidate_kind", "head"), ("candidate_count", True),
    ("vector_source", "card_fallback"), ("delta_seconds", -1), ("delta_seconds", 1.5),
    ("no_candidate_reason", "empty_history"), ("v", True), ("obs_key", "invalid"),
])
def test_illegal_or_inconsistent_records_fail_closed(field, value):
    records, labels = dataset()
    records[0][field] = value
    report, code = calibrate(records, labels, task="recall", min_positives=1, min_negatives=1)
    assert code == 2 and report["bad_rows"]
    assert report["cohorts"] == []
    assert report["recommended_recall_threshold"] is None


@pytest.mark.parametrize("signal", [k for k in SIGNAL_NAMES if k != "cosine"])
def test_missing_rule_signal_is_not_zero(signal):
    records, labels = dataset()
    records[0]["signals"][signal] = None
    assert calibrate(records, labels, task="recall")[1] == 2


def test_conflicting_observation_or_label_is_fatal_and_order_independent():
    records, labels = dataset()
    duplicate = copy.deepcopy(records[0])
    duplicate["sample_weight"] = 2
    assert calibrate([*records, duplicate], labels, task="recall")[1] == 2
    contradiction = copy.deepcopy(labels[0])
    contradiction["label"] = False
    assert calibrate(records, [*labels, contradiction], task="recall")[1] == 2
    options = {"task": "recall", "min_positives": 1, "min_negatives": 1}
    assert calibrate(records, labels, **options) == calibrate(list(reversed(records)), list(reversed(labels)), **options)


def test_effective_threshold_clamp_fraction_and_conservative_quantization():
    rows = []
    for i, (score, kind, weight) in enumerate([(0.550019, "active", 2), (0.6, "market", 1),
                                             (0.8, "normal", 1)]):
        r, _ = labeled_record(str(i), score=score, group=kind)
        r["sample_weight"] = weight
        rows.append((r, True))
    base, tpr, groups = solve_threshold(rows, 1.0)
    assert base == 0.5 and tpr == 1.0
    assert set(groups.values()) == {1.0}
    assert Fraction(str(base)) <= Fraction("0.550019") / Fraction("1.1")
    r, _ = labeled_record("clamped", score=1.0, group="active")
    assert solve_threshold([(r, True)], 1)[0] == 1


@pytest.mark.parametrize("allow_small,minimum,recommended", [(False, 1, True), (True, 2, False)])
def test_market_float_boundary_rechecks_runtime_tpr(allow_small, minimum, recommended):
    records, labels = dataset(group="market")
    positive = records[0]
    positive["signals"] = dict.fromkeys(SIGNAL_NAMES, 0.0)
    positive["signals"]["cosine"] = 0.315
    positive["score"] = fusion_score("recall", positive["signals"])
    assert positive["score"] == 0.063
    policy = SessionContextPolicy("market")
    assert policy.effective_threshold(0.07) > positive["score"]
    report, code = calibrate(
        records, labels, task="recall", target_tpr=1, min_positives=minimum, min_negatives=minimum,
        allow_small_sample=allow_small, expected_embedding_model="model", expected_embedding_dim=2,
    )
    assert code == 0
    cohort = report["cohorts"][0]
    assert cohort["observed_threshold"] == 0.0699
    assert cohort["weighted_tpr"] == cohort["group_tpr"]["market"] == 1.0
    assert positive["score"] >= policy.effective_threshold(cohort["observed_threshold"])
    assert report["usable_for_production"] is recommended
    assert report["recommended_recall_threshold"] == (0.0699 if recommended else None)


def test_runtime_tpr_preserves_exact_weight_target_comparison():
    rows = [({"score": 0.063, "group_kind": "market", "sample_weight": 1}, True),
            ({"score": 0.8, "group_kind": "normal", "sample_weight": 199}, True)]
    base, tpr, groups = solve_threshold(rows, 0.995)
    assert base == 0.8 and tpr == 0.995 and groups == {"market": 0.0, "normal": 1.0}
    base, tpr, groups = solve_threshold(rows, 0.9950000000000001)
    assert base == 0.0699 and tpr == 1 and set(groups.values()) == {1.0}


def test_no_candidate_only_coverage_and_task_specific_reason():
    anchor = message_node(message())
    no_candidates = build_records((anchor,), (), (), SessionContextPolicy(),
                                  boot_token="boot", batch_seq=1, embedding_status="disabled")
    records, labels = dataset()
    report, code = calibrate(records + no_candidates, labels, task="recall", min_positives=1, min_negatives=1)
    assert code == 0 and report["coverage"][0]["count"] == 1
    assert report["cohorts"][0]["observation_events"] == 2
    no_candidates[1]["no_candidate_reason"] = "same_burst_only"
    assert calibrate(records + no_candidates, labels, task="recall")[1] == 2


@pytest.mark.parametrize("options", [{"target_tpr": 0}, {"target_tpr": 1.1},
    {"target_tpr": float("inf")}, {"min_positives": 0}, {"min_negatives": 0},
    {"expected_embedding_model": 42, "expected_embedding_dim": 2},
    {"expected_embedding_model": [], "expected_embedding_dim": 2},
    {"expected_embedding_model": "model", "expected_embedding_dim": "2"}])
def test_invalid_parameters_are_errors(options):
    records, labels = dataset()
    report, code = calibrate(records, labels, **options)
    assert code == 2 and report["bad_rows"] == 1 and report["error"]
    assert report["cohorts"] == [] and not report["usable_for_production"]
    assert report["recommended_recall_threshold"] is report["recommended_attach_threshold"] is None
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("exception", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_calibration_does_not_swallow_control_exceptions(exception):
    class InterruptedRecords:
        def __iter__(self):
            raise exception()

    with pytest.raises(exception):
        calibrate(InterruptedRecords(), [])


def test_aggregate_weight_overflow_is_untrusted_input():
    records, labels = dataset()
    for record in records:
        record["sample_weight"] = 1e308
    report, code = calibrate(records, labels, task="recall", min_positives=1, min_negatives=1)
    assert code == 2 and report["cohorts"] == []
    assert report["recommended_recall_threshold"] is None
    json.dumps(report, allow_nan=False)


def test_direct_cli_is_read_only_and_json_safe_without_pythonpath(tmp_path):
    records, labels = dataset()
    shadow = tmp_path / "shadow-20270101.jsonl"
    truth = tmp_path / "labels.jsonl"
    for file, values in ((shadow, records), (truth, labels)):
        file.write_text("".join(json.dumps(v) + "\n" for v in values), encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    script = Path(__file__).resolve().parents[1] / "scripts/calibrate_context_thresholds.py"
    cmd = [sys.executable, "-B", str(script), "--shadow", str(shadow), "--labels", str(truth),
           "--task", "recall", "--min-positives", "1", "--min-negatives", "1", "--json"]
    result = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["cohorts"][0]["observed_threshold"] == 0.5
    assert "Traceback" not in result.stderr
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


@pytest.mark.parametrize("contents", ["{invalid-private-input", "[" * 10000 + "0" + "]" * 10000])
@pytest.mark.parametrize("input_kind", ["shadow", "labels"])
def test_cli_invalid_json_reports_structured_failure_without_traceback(tmp_path, contents, input_kind):
    shadow = tmp_path / "shadow-20270101.jsonl"
    truth = tmp_path / "labels.jsonl"
    shadow.write_text("", encoding="utf-8")
    truth.write_text("", encoding="utf-8")
    (shadow if input_kind == "shadow" else truth).write_text(contents + "\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    script = Path(__file__).resolve().parents[1] / "scripts/calibrate_context_thresholds.py"
    result = subprocess.run([sys.executable, "-B", str(script), "--shadow", str(shadow),
                             "--labels", str(truth), "--json"],
                            cwd=tmp_path, env=env, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False)
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["bad_rows"] == 1 and report["error"]
    assert report.get("cohorts", []) == []
    assert report["recommended_recall_threshold"] is report["recommended_attach_threshold"] is None
    assert "Traceback" not in result.stdout + result.stderr
    assert "invalid-private-input" not in result.stdout + result.stderr
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
