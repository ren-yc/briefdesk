"""影子观察与标注的严格校验及有效基础门限求解。"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from fractions import Fraction
from pathlib import Path
from typing import Any

from briefdesk.context.shadow import boundary_hash
from briefdesk.context.types import (
    CARD_TEMPLATE_V1,
    EMBEDDING_STATUSES,
    GROUP_MULTIPLIERS,
    HASH_SCHEME,
    MSG_CONTENT_TEMPLATE_V1,
    POLICY_VERSION,
    SCORING_VERSION,
    SIGNAL_NAMES,
    SessionContextPolicy,
    fusion_score,
)

RECORD_FIELDS = frozenset({
    "v", "record_kind", "obs_key", "task", "stratum", "msg_key", "session_key",
    "candidate_key", "candidate_kind", "candidate_count", "group_kind", "delta_seconds",
    "signals", "score", "embedding_status", "vector_source", "embedding_model",
    "embedding_dim", "msg_template_ver", "candidate_template_ver", "scoring_version",
    "policy_version", "threshold_multiplier", "base_threshold", "effective_threshold",
    "above_gate", "dual_head_competition", "no_anchor", "low_cosine_complement",
    "no_candidate_reason", "sample_weight", "hash_scheme",
})
COHORT_FIELDS = (
    "task", "candidate_kind", "vector_source", "embedding_model", "embedding_dim",
    "msg_template_ver", "candidate_template_ver", "scoring_version", "policy_version",
)
_HASH = re.compile(r"[0-9a-f]{24}\Z")
_SHADOW_FILE = re.compile(r"shadow-\d{8}\.jsonl\Z")
NOTICE = ("旧门限启用时可能存在选择偏差；按 cohort 与 group_kind 解读。"
          "权重只覆盖有界采样框，不覆盖容量或时间窗外对象；报告不修改配置。")


class CalibrationError(ValueError):
    """输入不可信时拒绝给出数值建议；错误信息不包含输入原值。"""


def _require(condition: bool, field: str) -> None:
    if not condition:
        raise CalibrationError(f"invalid {field}")


def _number(value: Any, low: float = 0, high: float = 1) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def _hash(value: Any) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def validate_record(r: Any) -> dict[str, Any]:
    _require(isinstance(r, dict) and set(r) == RECORD_FIELDS, "record fields")
    _require(type(r["v"]) is int and r["v"] == 1, "version")
    _require(r["scoring_version"] == SCORING_VERSION and r["policy_version"] == POLICY_VERSION
             and r["hash_scheme"] == HASH_SCHEME, "versions")
    _require(all(_hash(r[k]) for k in ("obs_key", "msg_key", "session_key")), "hashes")
    _require(r["task"] in ("recall", "attach"), "task")
    _require(r["record_kind"] in ("pair", "no_candidate"), "record_kind")
    _require(r["group_kind"] in GROUP_MULTIPLIERS, "group_kind")
    _require(r["embedding_status"] in EMBEDDING_STATUSES, "embedding_status")
    _require(_number(r["sample_weight"], 0, float("inf")) and r["sample_weight"] > 0, "weight")
    policy = SessionContextPolicy(r["group_kind"])
    _require(_number(r["threshold_multiplier"], 0, 2) and
             abs(r["threshold_multiplier"] - policy.threshold_multiplier) <= 1e-9, "multiplier")
    for name in ("dual_head_competition", "no_anchor", "low_cosine_complement"):
        _require(type(r[name]) is bool, name)
    _require(type(r["candidate_count"]) is int, "candidate_count")
    vector = r["vector_source"]
    _require(vector in ("msg_content", "card_fallback", "none"), "vector_source")
    if r["embedding_status"] != "ok":
        _require(vector == "none", "embedding_status provenance")
    fields = ("embedding_model", "embedding_dim", "msg_template_ver", "candidate_template_ver")
    if vector == "none":
        _require(all(r[k] is None for k in fields), "rule provenance")
    else:
        _require(isinstance(r["embedding_model"], str) and bool(r["embedding_model"].strip())
                 and type(r["embedding_dim"]) is int and r["embedding_dim"] > 0, "vector identity")
        _require(r["msg_template_ver"] == MSG_CONTENT_TEMPLATE_V1, "message template")
        _require(r["candidate_template_ver"] == (CARD_TEMPLATE_V1 if vector == "card_fallback"
                                                   else MSG_CONTENT_TEMPLATE_V1), "candidate template")
        if vector == "card_fallback":
            _require(r["task"] == "attach" and r["candidate_kind"] == "head", "card vector task")
    if r["record_kind"] == "no_candidate":
        _require(r["candidate_count"] == 0 and r["stratum"] == "no_candidate"
                 and r["no_anchor"] is True and r["dual_head_competition"] is False
                 and r["low_cosine_complement"] is False and vector == "none", "no_candidate")
        _require(all(r[k] is None for k in ("candidate_key", "candidate_kind", "signals", "score",
                                            "delta_seconds", "base_threshold", "effective_threshold",
                                            "above_gate")), "no_candidate null fields")
        reasons = ({"empty_history", "same_burst_only", "invalid_timestamp"} if r["task"] == "recall"
                   else {"no_active_head", "invalid_timestamp"})
        _require(r["no_candidate_reason"] in reasons, "no_candidate reason")
        return r
    _require(r["candidate_count"] >= 1 and _hash(r["candidate_key"])
             and r["candidate_kind"] == ("message" if r["task"] == "recall" else "head"), "pair candidate")
    _require(r["no_candidate_reason"] is None, "pair reason")
    _require(type(r["delta_seconds"]) is int and r["delta_seconds"] >= 0, "delta_seconds")
    _require(_number(r["score"]), "score")
    signals = r["signals"]
    _require(isinstance(signals, dict) and set(signals) == set(SIGNAL_NAMES), "signals")
    for name in SIGNAL_NAMES:
        _require((name == "cosine" and signals[name] is None) or _number(signals[name]), name)
    _require((signals["cosine"] is None) == (vector == "none"), "cosine provenance")
    _require(abs(fusion_score(r["task"], signals) - r["score"]) <= 1e-6, "fusion score")
    base, effective, above = r["base_threshold"], r["effective_threshold"], r["above_gate"]
    if base is None:
        _require(effective is None and above is None, "unconfigured gate")
    else:
        _require(_number(base) and _number(effective)
                 and abs(effective - policy.effective_threshold(base)) <= 1e-9
                 and type(above) is bool and above == (r["score"] >= effective), "gate")
    low = (signals["cosine"] is not None and signals["cosine"] < 0.35
           and any(signals[k] >= 0.30 for k in ("reply", "mention", "lexical_entity")))
    _require(r["low_cosine_complement"] == low, "complement flag")
    expected = ("dual_head" if r["dual_head_competition"] else
                "low_cosine_complement" if low else "no_anchor" if r["no_anchor"] else
                "below_gate" if above is False else "regular")
    _require(r["stratum"] == expected, "stratum")
    return r


def label_key(label: Any) -> tuple[tuple[str, str, str], bool]:
    _require(isinstance(label, dict) and set(label) ==
             {"task", "source", "session_id", "msg_id", "candidate", "label"}, "label fields")
    task = label["task"]
    _require(task in ("recall", "attach") and type(label["label"]) is bool, "label task or value")
    candidate = label["candidate"]
    _require(isinstance(candidate, dict) and set(candidate) == {"kind", "id"}, "label candidate")
    _require(candidate["kind"] == ("message" if task == "recall" else "head"), "label kind")
    _require(all(isinstance(v, str) and bool(v.strip()) for v in
                 (label["source"], label["session_id"], label["msg_id"], candidate["id"])), "label identifiers")
    source, session = label["source"], label["session_id"]
    return ((task, boundary_hash("msg", source, session, label["msg_id"]),
             boundary_hash("candidate" if task == "recall" else "head", source, session, candidate["id"])),
            label["label"])


def _pair(r: dict) -> tuple[str, str, str]:
    return r["task"], r["msg_key"], r["candidate_key"]


def solve_threshold(rows: list[tuple[dict, bool]], target_tpr: float) -> tuple[float, float, dict]:
    target = Fraction(str(target_tpr))
    positives = [(r, Fraction(str(r["sample_weight"]))) for r, label in rows if label]
    total = sum((w for _, w in positives), Fraction())
    _require(total > 0, "positive mass")
    candidates = {Fraction(0), Fraction(1)}
    for r, _ in positives:
        score = Fraction(str(r["score"]))
        multiplier = Fraction(str(GROUP_MULTIPLIERS[r["group_kind"]][2]))
        candidates.add(min(Fraction(1), score / multiplier) if score < 1 else Fraction(1))
    quantized = {Fraction(int(b * 10000), 10000) for b in candidates}
    # 浮点倍率可能把有效门限推到分数之上；相邻下界保留四位量化精度。
    quantized |= {max(Fraction(0), b - Fraction(1, 10000)) for b in quantized}

    def passed(r: dict, base: Fraction) -> bool:
        effective = SessionContextPolicy(r["group_kind"]).effective_threshold(float(base))
        return r["score"] >= effective

    for base in sorted(quantized, reverse=True):
        mass = sum((w for r, w in positives if passed(r, base)), Fraction())
        if mass / total >= target:
            groups = {}
            for group in sorted({r["group_kind"] for r, _ in positives}):
                subset = [(r, w) for r, w in positives if r["group_kind"] == group]
                denominator = sum((w for _, w in subset), Fraction())
                groups[group] = float(sum((w for r, w in subset if passed(r, base)), Fraction()) / denominator)
            return float(base), float(mass / total), groups
    raise CalibrationError("no conservative threshold")


def calibrate(
    records: list[Any], labels: list[Any], *, task: str = "both", target_tpr: float = 0.995,
    min_positives: int = 200, min_negatives: int = 200, allow_small_sample: bool = False,
    expected_embedding_model: str | None = None, expected_embedding_dim: int | None = None,
) -> tuple[dict[str, Any], int]:
    report: dict[str, Any] = {
        "cohorts": [], "coverage": [], "recommended_recall_threshold": None,
        "recommended_attach_threshold": None, "usable_for_production": False,
        "duplicate_observations": 0, "duplicate_labels": 0, "bad_rows": 0,
        "unmatched_labels": 0, "notice": NOTICE,
    }
    try:
        _require(task in ("recall", "attach", "both"), "task parameter")
        _require(_number(target_tpr) and target_tpr > 0, "target_tpr")
        _require(type(min_positives) is int and min_positives >= 1
                 and type(min_negatives) is int and min_negatives >= 1, "minimum sample")
        _require((expected_embedding_model is None) == (expected_embedding_dim is None), "expected identity pair")
        if expected_embedding_model is not None:
            _require(isinstance(expected_embedding_model, str) and bool(expected_embedding_model.strip())
                     and type(expected_embedding_dim) is int
                     and expected_embedding_dim > 0, "expected identity")
        unique: dict[str, dict] = {}
        for value in records:
            r = validate_record(value)
            if r["obs_key"] in unique:
                _require(unique[r["obs_key"]] == r, "conflicting observation")
                report["duplicate_observations"] += 1
            else:
                unique[r["obs_key"]] = r
        _require(math.isfinite(sum(r["sample_weight"] for r in unique.values())), "total sample mass")
        truth: dict[tuple[str, str, str], bool] = {}
        for label in labels:
            key, value = label_key(label)
            if key in truth:
                _require(truth[key] == value, "conflicting label")
                report["duplicate_labels"] += 1
            truth[key] = value
    except (CalibrationError, TypeError, ValueError, KeyError, OverflowError):
        report["bad_rows"] += 1
        report["error"] = "输入不可信或参数非法，拒绝数值建议"
        return report, 2
    tasks = ("recall", "attach") if task == "both" else (task,)
    groups = defaultdict(list)
    coverage: Counter = Counter()
    matched_keys = set()
    for r in sorted(unique.values(), key=lambda r: r["obs_key"]):
        if r["task"] not in tasks:
            continue
        if r["record_kind"] == "no_candidate":
            coverage[(r["task"], r["group_kind"], r["no_candidate_reason"])] += 1
        else:
            groups[tuple(r[k] for k in COHORT_FIELDS)].append(r)
            if _pair(r) in truth:
                matched_keys.add(_pair(r))
    report["coverage"] = [{"task": k[0], "group_kind": k[1], "reason": k[2], "count": n}
                          for k, n in sorted(coverage.items())]
    report["unmatched_labels"] = sum(k not in matched_keys for k in truth if k[0] in tasks)
    exit_code = 0
    for identity, population in sorted(groups.items(), key=lambda pair: repr(pair[0])):
        joined = [(r, truth[_pair(r)]) for r in population if _pair(r) in truth]
        positive_keys = {_pair(r) for r, label in joined if label}
        negative_keys = {_pair(r) for r, label in joined if not label}
        small = len(positive_keys) < min_positives or len(negative_keys) < min_negatives
        entry = dict(zip(COHORT_FIELDS, identity))
        entry.update({
            "observation_events": len(population), "matched_observations": len(joined),
            "unmatched_observations": len(population) - len(joined),
            "unique_labeled_pairs": len(positive_keys | negative_keys),
            "unique_positives": len(positive_keys), "unique_negatives": len(negative_keys),
            "weighted_positive_mass": sum(r["sample_weight"] for r, label in joined if label),
            "weighted_negative_mass": sum(r["sample_weight"] for r, label in joined if not label),
            "small_sample": small, "observed_threshold": None, "recommended_threshold": None,
            "usable_for_production": False, "weighted_tpr": None, "group_tpr": {},
            "duplicate_observations": report["duplicate_observations"],
            "duplicate_labels": report["duplicate_labels"], "bad_rows": 0,
        })
        if joined and (not positive_keys or not negative_keys):
            exit_code = 2
        elif joined:
            threshold, tpr, diagnostics = solve_threshold(joined, target_tpr)
            entry.update(observed_threshold=threshold, weighted_tpr=tpr, group_tpr=diagnostics)
            if small and not allow_small_sample:
                exit_code = 2
        report["cohorts"].append(entry)
    for requested in tasks:
        cohorts = [c for c in report["cohorts"] if c["task"] == requested]
        if not any(c["matched_observations"] for c in cohorts):
            exit_code = 2
        if expected_embedding_model is not None:
            matches = [c for c in cohorts if c["vector_source"] == "msg_content"
                       and c["embedding_model"] == expected_embedding_model
                       and c["embedding_dim"] == expected_embedding_dim]
            if len(matches) != 1:
                exit_code = 2
            elif not matches[0]["small_sample"] and matches[0]["observed_threshold"] is not None:
                c = matches[0]
                c["recommended_threshold"] = c["observed_threshold"]
                c["usable_for_production"] = True
                report[f"recommended_{requested}_threshold"] = c["recommended_threshold"]
    report["usable_for_production"] = all(report[f"recommended_{t}_threshold"] is not None for t in tasks)
    return report, exit_code


def read_jsonl(files: list[Path]) -> list[Any]:
    records = []
    for file in files:
        with file.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    raise CalibrationError("empty JSONL line")
                try:
                    records.append(json.loads(line))
                except RecursionError as exc:
                    raise CalibrationError("JSON nesting exceeds decoder limit") from exc
    return records


def shadow_files(inputs: list[Path]) -> list[Path]:
    result = []
    for path in inputs:
        if path.is_dir():
            result.extend(sorted(p for p in path.iterdir() if p.is_file() and _SHADOW_FILE.fullmatch(p.name)))
        else:
            result.append(path)
    return result
