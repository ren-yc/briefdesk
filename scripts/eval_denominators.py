"""评测分母双口径工具 — 验收分母三重校验、对照分母隔离与跨任务全证据防泄漏。

双口径约定（两套口径不可混用）：
- 验收分母（`--acceptance-only`）：必须同时满足三重门槛：
  1. `origin == "manual"`；
  2. `source_kind == "real"`（`unknown` / `synthetic` 一律踢出，绝不静默视作 real）；
  3. 审计留痕核验：读取 `annotations.log`（仅认可 `digest_version >= 2` 最终落盘摘要），
     使用 `schema.canonical_case_digest` 与当前落盘纯字典逐字节比对，拦截手工篡改或未核定数据。
- 对照实验分母（`--comparison-only`）：仅取 `origin == "recorder"` 且 `source_kind == "real"`
  的子集，按全证据维度剔除入训同源，仅供联合 vs 独立 adapter 对照实验，绝不混入验收分母。

跨任务防泄漏互斥：
- 复用包内单点 `briefdesk.plugins.benchmark.schema.extract_case_evidence`，覆盖
  `fingerprint` / `case_id` / `message_key`（全成员 + `source_msg_id` + `burst_msg_ids` +
  `member_msg_ids` + `context` + `candidate_pool`）以及会话级 `session_key`（默认
  `--cluster-granularity session`）或日桶级 `session_clusters`（`--cluster-granularity day`，
  不以 `session_key` 兜底覆盖日桶）；
- `--training-manifest` 与 `--training-jsonl` 可提供全证据；单独的指纹、ID 清单仅供只读排查；
- 严格「先校验、后写盘」：任何互斥违规立即返回退出码 1，绝不写残缺 `--out` 文件。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk.plugins.benchmark.schema import (
    CaseEvidence,
    DatasetError,
    canonical_case_digest,
    extract_case_evidence,
)
from scripts.export_training_common import (
    OutputLocationError,
    TrainingExportError,
    configure_stdio,
    evidence_key_is_safe,
    fingerprint_is_safe,
    resolve_output_path,
    safe_case_id_for_provenance,
    session_cluster_is_safe,
    session_key_is_safe,
    write_jsonl,
)


@dataclass
class TrainingEvidence:
    """入训数据集合并后的全维度防泄漏证据。"""

    fingerprints: set[str] = field(default_factory=set)
    case_ids: set[str] = field(default_factory=set)
    message_keys: set[str] = field(default_factory=set)
    session_keys: set[str] = field(default_factory=set)
    session_clusters: set[str] = field(default_factory=set)
    legacy_jsonl_missing_session_keys: int = 0
    legacy_jsonl_missing_session_clusters: int = 0
    incomplete_manifests: int = 0
    incomplete_evidence_records: int = 0
    legacy_jsonl_missing_completeness: int = 0

    def is_empty(self) -> bool:
        return not (
            self.fingerprints
            or self.case_ids
            or self.message_keys
            or self.session_keys
            or self.session_clusters
        )

    def merge(self, other: TrainingEvidence) -> None:
        self.fingerprints.update(other.fingerprints)
        self.case_ids.update(other.case_ids)
        self.message_keys.update(other.message_keys)
        self.session_keys.update(other.session_keys)
        self.session_clusters.update(other.session_clusters)
        self.legacy_jsonl_missing_session_keys += (
            other.legacy_jsonl_missing_session_keys
        )
        self.legacy_jsonl_missing_session_clusters += (
            other.legacy_jsonl_missing_session_clusters
        )
        self.incomplete_manifests += other.incomplete_manifests
        self.incomplete_evidence_records += other.incomplete_evidence_records
        self.legacy_jsonl_missing_completeness += other.legacy_jsonl_missing_completeness


def collect_cases(
    cases_dirs: list[Path],
    *,
    keep_origins: bool = False,
    read_files: set[Path] | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """扫描目录下全部 *.json 数据集，展平为用例列表并保留原始纯字典 `_raw_case`。"""
    cases: list[dict[str, Any]] = []
    seen_files = 0
    bad_files = 0
    seen: set[Path] = set()
    for base in cases_dirs:
        if not base.is_dir() or base in seen:
            continue
        seen.add(base)
        for path in sorted(base.glob("*.json")):
            if path.name.endswith(".manifest.json"):
                continue
            seen_files += 1
            if read_files is not None:
                read_files.add(path)
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                bad_files += 1
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
                bad_files += 1
                continue
            stem = path.name[: -len(".json")]
            is_export_like = stem.endswith((".fromweb", ".candidates"))
            inferred_feature = (
                stem.removesuffix(".fromweb")
                .removesuffix(".candidates")
                .removesuffix(".example")
            )
            feature = str(raw.get("feature") or inferred_feature)
            default_origin = "cards" if is_export_like else "unmarked"
            for entry in raw["cases"]:
                if not isinstance(entry, dict):
                    continue
                # 原始落盘纯字典单独存放，绝不混入扫描元字段，供 canonical_case_digest 审计比对
                raw_copy = dict(entry)
                item = dict(entry)
                item.setdefault("feature", feature)
                item.setdefault("origin", default_origin)
                item.setdefault("source_kind", "unknown")
                item["_file"] = path.name
                item["_dir"] = str(path.parent)
                item["_raw_case"] = raw_copy
                cases.append(item)

    deduped: dict[tuple[object, ...], dict[str, Any]] = {}
    for case in cases:
        feature = str(case.get("feature", "?"))
        case_id = case.get("id")
        if keep_origins:
            key: tuple[object, ...] = (feature, case_id, str(case.get("origin", "?")))
        else:
            key = (feature, case_id)
        deduped.setdefault(key, case)
    return list(deduped.values()), seen_files, bad_files


def summarize(
    cases: list[dict[str, Any]],
) -> list[tuple[str, str, str, int]]:
    """按 (feature, origin, fingerprint) 分组计数，排序返回。"""
    counts: dict[tuple[str, str, str], int] = {}
    for case in cases:
        feature = str(case.get("feature", "?"))
        origin = str(case.get("origin", "manual"))
        fingerprint = str(case.get("batch_fingerprint", ""))
        key = (feature, origin, fingerprint)
        counts[key] = counts.get(key, 0) + 1
    return sorted((k[0], k[1], k[2], n) for k, n in counts.items())


def _matching_final_ids(row: dict[str, Any]) -> bool:
    """旧行可只用最终摘要键声明 ID；显式 ids 必须逐一对应，不能重复。"""
    if "ids" not in row:
        return True
    ids = row["ids"]
    final_ids = row["content_digests"].keys()
    return (
        isinstance(ids, list)
        and all(isinstance(cid, str) for cid in ids)
        and len(ids) == len(final_ids)
        and set(ids) == final_ids
    )


def load_audit_digests(
    audit_paths: list[Path],
    *,
    latest_rows: dict[tuple[str, str, str], dict[str, Any]] | None = None,
) -> tuple[dict[tuple[str, str], set[str]], int, int]:
    """读取 annotations.log，返回 `({(feature, id): {final_digest}}, legacy_rows, corrupted_rows)`。

    仅认可 `digest_version >= 2` 的最终落盘规范摘要行；旧版候选摘要行计数记入
    `legacy_rows` 而不放行（要求重新人工核对）。若某份审计日志存在截断/损坏行，
    整份文件视为不可信（不回退到损坏行之前的旧摘要），计数记入 `corrupted_rows`。
    需要核对血缘时，按 (feature, id, digest) 同步返回对应最新行，避免二次读取漂移。
    """
    digests: dict[tuple[str, str], set[str]] = {}
    legacy_rows = 0
    corrupted_rows = 0
    seen_paths: set[Path] = set()
    for path in audit_paths:
        resolved = path.resolve()
        if resolved in seen_paths or not resolved.is_file():
            continue
        seen_paths.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            corrupted_rows += 1
            continue
        # 同一份审计日志内按行序以最后一次 digest_version>=2 审批覆盖旧摘要，
        # 防止已修正的黄金用例被回滚/篡改回废弃旧版仍通过校验；跨多份日志取并集。
        latest_in_file: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        file_corrupted = False
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                entry = json.loads(stripped)
            except json.JSONDecodeError:
                corrupted_rows += 1
                file_corrupted = True
                continue
            if not isinstance(entry, dict):
                corrupted_rows += 1
                file_corrupted = True
                continue
            version = entry.get("digest_version")
            if not isinstance(version, int) or isinstance(version, bool) or version < 2:
                legacy_rows += 1
                continue
            case_features = entry.get("case_features")
            features_list = entry.get("features")
            content_digests = entry.get("content_digests")
            if (
                not isinstance(content_digests, dict)
                or not content_digests
                or (case_features is not None and not isinstance(case_features, dict))
                or (
                    features_list is not None
                    and (
                        not isinstance(features_list, list)
                        or not all(isinstance(f, str) for f in features_list)
                    )
                )
            ):
                corrupted_rows += 1
                file_corrupted = True
                continue
            fallback_feat = (
                features_list[0]
                if isinstance(features_list, list)
                and len(features_list) == 1
                and isinstance(features_list[0], str)
                else ""
            )
            for cid, digest in content_digests.items():
                if (
                    not isinstance(cid, str)
                    or not cid
                    or cid != cid.strip()
                    or not isinstance(digest, str)
                    or not digest.strip()
                ):
                    corrupted_rows += 1
                    file_corrupted = True
                    break
                feat = (
                    case_features.get(cid)
                    if isinstance(case_features, dict)
                    else fallback_feat
                )
                if not isinstance(feat, str) or not feat.strip():
                    corrupted_rows += 1
                    file_corrupted = True
                    break
                # 重新插入，保留各最终 ID 最后一次核定的行序。
                latest_in_file.pop((feat, cid), None)
                latest_in_file[(feat, cid)] = (digest, entry)
        # 同一批有多个目标时只核验一次，已被全部替代的旧行不参与身份判断。
        latest_batches = {id(row): row for _, row in latest_in_file.values()}
        for row in latest_batches.values():
            if not _matching_final_ids(row):
                corrupted_rows += 1
                file_corrupted = True
        if not file_corrupted:
            for key, (digest, entry) in latest_in_file.items():
                digests.setdefault(key, set()).add(digest)
                if latest_rows is not None:
                    latest_rows[(*key, digest)] = entry
    return digests, legacy_rows, corrupted_rows


def _attach_lineage_exclusions(
    verified: dict[str, tuple[Mapping[str, Any], dict[str, Any]]],
) -> tuple[set[str], set[str]]:
    """只在最终摘要已核验的目标间找冲突，不让扫描次序或父列表次序决定去留。"""
    superseded: set[str] = set()
    conflicts: set[str] = set()
    claims: dict[str, set[str]] = {}
    children: dict[tuple[str, str, str], set[str]] = {}
    messages = {
        cid: (case["candidate"].get("source", "bench"), case["candidate"]["msg_id"])
        for cid, (case, _) in verified.items()
    }
    for cid, (case, row) in verified.items():
        parents = set(case.get("parent_case_ids", [])) - {cid}
        originals = row.get("original_ids")
        original = originals.get(cid) if isinstance(originals, dict) else None
        if isinstance(original, str) and original in parents:
            claims.setdefault(original, set()).add(cid)
        else:
            original = None
        actions = row.get("actions")
        action = actions.get(cid) if isinstance(actions, dict) else None
        if original is None and action == "approve":
            continue
        # 映射本身不在最终摘要中，不能据此跳过其他父项。换头保留候选消息，
        # 因而只与同消息的父项或兄弟目标冲突，继承的其他消息血缘不受影响。
        for parent in parents:
            children.setdefault((parent, *messages[cid]), set()).add(cid)
            if messages.get(parent) != messages[cid]:
                continue
            if len(parents) == 1 and original is None and action == "edit_approve":
                # 兼容旧工具漏记映射后重复批准的唯一父记录。
                superseded.add(parent)
            else:
                conflicts.update((cid, parent))
    for targets in chain(claims.values(), children.values()):
        if len(targets) > 1:
            conflicts.update(targets)
    return superseded - conflicts, conflicts


def acceptance_denominator_detailed(
    cases: list[dict[str, Any]],
    *,
    audit_paths: list[Path] | None = None,
    verify_audit: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """验收分母三重强校验：origin==manual + source_kind==real + 最终规范摘要审计留痕。"""
    stats = {
        "rejected_origin": 0,
        "rejected_source_kind": 0,
        "unaudited_manual": 0,
        "audit_digest_mismatch": 0,
        "superseded_parents": 0,
        "lineage_conflicts": 0,
        "legacy_audit_rows": 0,
        "corrupted_audit_rows": 0,
    }
    audited: dict[tuple[str, str], set[str]] = {}
    latest_rows: dict[tuple[str, str, str], dict[str, Any]] = {}
    verified_attach: dict[str, tuple[Mapping[str, Any], dict[str, Any]]] = {}
    if verify_audit:
        paths_to_read: list[Path] = list(audit_paths or [])
        if not paths_to_read:
            dirs = {
                Path(str(c["_dir"]))
                for c in cases
                if c.get("_dir")
            }
            paths_to_read = [d / "annotations.log" for d in sorted(dirs)]
        audited, legacy_rows, corrupted_rows = load_audit_digests(paths_to_read, latest_rows=latest_rows)
        stats["legacy_audit_rows"] = legacy_rows
        stats["corrupted_audit_rows"] = corrupted_rows

    kept: list[dict[str, Any]] = []
    for case in cases:
        if case.get("origin") != "manual":
            stats["rejected_origin"] += 1
            continue
        if case.get("source_kind") != "real":
            stats["rejected_source_kind"] += 1
            continue
        if verify_audit:
            feature = str(case.get("feature") or "")
            cid = str(case.get("id") or "")
            expected_digests = audited.get((feature, cid))
            if not expected_digests:
                stats["unaudited_manual"] += 1
                continue
            raw_case = case.get("_raw_case")
            payload = raw_case if isinstance(raw_case, Mapping) else case
            try:
                actual_digest = canonical_case_digest(feature, payload)
            except DatasetError:
                stats["audit_digest_mismatch"] += 1
                continue
            if actual_digest not in expected_digests:
                stats["audit_digest_mismatch"] += 1
                continue
            if feature == "attach":
                verified_attach[cid] = payload, latest_rows[feature, cid, actual_digest]
        kept.append(case)
    superseded, conflicts = _attach_lineage_exclusions(verified_attach)
    excluded = superseded | conflicts
    if excluded:
        kept = [
            case for case in kept
            if case.get("feature") != "attach" or case["id"] not in excluded
        ]
        stats["superseded_parents"] = len(superseded)
        stats["lineage_conflicts"] = len(conflicts)
    return kept, stats


def acceptance_denominator(
    cases: list[dict[str, Any]],
    *,
    audit_paths: list[Path] | None = None,
    verify_audit: bool = False,
) -> list[dict[str, Any]]:
    """验收分母：仅保留 origin=manual 且 source_kind=real（开启 verify_audit 时再核验审计摘要）。"""
    kept, _stats = acceptance_denominator_detailed(
        cases, audit_paths=audit_paths, verify_audit=verify_audit
    )
    return kept


def _case_evidence_for(case: Mapping[str, Any]) -> CaseEvidence:
    feature = str(case.get("feature") or "")
    raw_case = case.get("_raw_case")
    payload = raw_case if isinstance(raw_case, Mapping) else case
    return extract_case_evidence(feature, payload)


def _case_evidence_complete(case: Mapping[str, Any]) -> bool:
    ev = _case_evidence_for(case)
    # 提取结果已合并父项，主标识必须直接从用例核对。
    return bool(
        not ev.incomplete_evidence
        and safe_case_id_for_provenance(case.get("id"))
        and fingerprint_is_safe(case.get("batch_fingerprint"))
        and ev.message_keys and ev.session_keys and ev.session_clusters
    )


def _evidence_conflict_reasons(
    case: Mapping[str, Any],
    training: TrainingEvidence,
    *,
    cluster_granularity: str = "session",
) -> list[str]:
    ev = _case_evidence_for(case)
    reasons: list[str] = []
    fp_hit = sorted(ev.fingerprints & training.fingerprints)
    if fp_hit:
        reasons.append(f"fingerprint={','.join(fp_hit)}")
    id_hit = sorted(ev.case_ids & training.case_ids)
    if id_hit:
        reasons.append(f"case_id={','.join(id_hit)}")
    msg_hit = sorted(ev.message_keys & training.message_keys)
    if msg_hit:
        reasons.append(f"message_key={','.join(msg_hit[:3])}")
    if cluster_granularity == "day":
        # day 粒度严格使用多日桶 session_clusters，绝不用 session_keys 兜底覆盖
        sc_hit = sorted(ev.session_clusters & training.session_clusters)
        if sc_hit:
            reasons.append(f"session_cluster={','.join(sc_hit[:3])}")
    else:
        sk_hit = sorted(ev.session_keys & training.session_keys)
        if sk_hit:
            reasons.append(f"session_key={','.join(sk_hit[:3])}")
    return reasons


def comparison_denominator(
    cases: list[dict[str, Any]],
    *,
    exclude_fingerprints: set[str] | None = None,
    exclude_ids: set[str] | None = None,
    training_evidence: TrainingEvidence | None = None,
    cluster_granularity: str = "session",
) -> list[dict[str, Any]]:
    """对照实验分母 = origin=recorder 且 source_kind=real，按全证据维度剔除入训同源。"""
    combined = TrainingEvidence(
        fingerprints=set(exclude_fingerprints or set()),
        case_ids=set(exclude_ids or set()),
    )
    if training_evidence is not None:
        combined.merge(training_evidence)

    kept: list[dict[str, Any]] = []
    for case in cases:
        if case.get("origin") != "recorder":
            continue
        if case.get("source_kind") != "real":
            continue
        if not combined.is_empty() and _evidence_conflict_reasons(
            case, combined, cluster_granularity=cluster_granularity
        ):
            continue
        kept.append(case)
    return kept


def load_training_fingerprints(raw: str) -> set[str]:
    """解析入训批次指纹：逗号分隔清单，或 `@文件`（每行一个）。"""
    if not raw.startswith("@"):
        return {item.strip() for item in raw.split(",") if item.strip()}
    path = Path(raw[1:])
    lines = path.read_text(encoding="utf-8").split("\n")
    return {line.strip() for line in lines if line.strip()}


def load_training_ids(raw: str) -> set[str]:
    """解析入训 id 清单：逗号分隔，或 `@文件`（纯 id 行或训练记录 JSONL）。"""
    if not raw.startswith("@"):
        return {item.strip() for item in raw.split(",") if item.strip()}
    path = Path(raw[1:])
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            ids.add(line)
            continue
        if isinstance(payload, str):
            ids.add(payload)
        elif isinstance(payload, dict):
            direct = payload.get("id")
            if isinstance(direct, str) and direct:
                ids.add(direct)
                continue
            provenance = payload.get("provenance")
            if isinstance(provenance, dict):
                case_id = provenance.get("case_id")
                if isinstance(case_id, str) and case_id:
                    ids.add(case_id)
        else:
            ids.add(line)
    return ids


def _merge_training_dimensions(
    ev: TrainingEvidence, raw: dict[str, Any], location: str, *, manifest: bool, strict: bool,
) -> bool:
    """按单份清单或单行判定完整性，父项和其他记录只能补充碰撞键，不能补齐主维度。"""
    complete = True
    for key, target, valid in (
        ("case_ids" if manifest else "case_id", ev.case_ids, safe_case_id_for_provenance),
        ("fingerprints" if manifest else "batch_fingerprint", ev.fingerprints, fingerprint_is_safe),
        ("evidence_keys", ev.message_keys, evidence_key_is_safe),
        ("session_keys", ev.session_keys, session_key_is_safe),
        ("session_clusters", ev.session_clusters, session_cluster_is_safe),
        ("parent_case_ids", ev.case_ids, safe_case_id_for_provenance),
        ("parent_fingerprints", ev.fingerprints, fingerprint_is_safe),
    ):
        parent = key in ("parent_case_ids", "parent_fingerprints")
        if key not in raw:
            # JSONL 只在有父项时才写父数组；清单始终声明两个数组。
            if manifest or not parent:
                complete = False
            continue
        values = raw[key]
        if key in ("case_id", "batch_fingerprint"):
            if not isinstance(values, str):
                raise TypeError(f"{location}.{key} 必须为字符串")
            values = [values]
        elif not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise TypeError(f"{location}.{key} 必须为字符串列表")
        if not values and not parent:
            if strict and key in ("case_ids", "fingerprints") and raw.get("records") != 0:
                raise ValueError(f"{location}.{key} 不能为空")
            complete = False
        for value in values:
            if not value.strip() or (strict and not valid(value)):
                raise ValueError(f"{location}.{key} 包含空白或非法标识")
            target.add(value.strip())
    return complete


def load_training_manifest(path: Path) -> TrainingEvidence:
    """从训练导出 `*.manifest.json` 读取全维度防泄漏证据。"""
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise TypeError(f"manifest 不是 JSON 对象: {path}")
    ev = TrainingEvidence()
    for key in ("evidence_version", "records", "incomplete_evidence_records"):
        if key in raw and (type(raw[key]) is not int or raw[key] < 0):
            raise TypeError(f"manifest {key} 必须为非负整数：{path}")
    current = raw.get("evidence_version") == 2
    complete = _merge_training_dimensions(ev, raw, f"manifest {path}", manifest=True, strict=current)
    if not current or not complete or not raw.get("records") or "incomplete_evidence_records" not in raw:
        ev.incomplete_manifests += 1
    ev.incomplete_evidence_records = raw.get("incomplete_evidence_records", 0)
    return ev


def load_training_jsonl(path: Path) -> TrainingEvidence:
    """从训练导出 JSONL 读取每条记录 `provenance` 的全维度防泄漏证据。"""
    ev = TrainingEvidence()
    has_records = False
    for lineno, line in enumerate(
        path.read_text(encoding="utf-8").split("\n"), start=1
    ):
        stripped = line.strip()
        if not stripped:
            continue
        has_records = True
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"训练 JSONL 第 {lineno} 行不是合法 JSON：{path}（{exc}）"
            ) from exc
        if not isinstance(record, dict):
            raise TypeError(f"训练 JSONL 第 {lineno} 行不是 JSON 对象：{path}")
        prov = record.get("provenance")
        if not isinstance(prov, dict):
            raise TypeError(
                f"训练 JSONL 第 {lineno} 行缺少合法 provenance 对象：{path}"
            )
        current = "incomplete_evidence" in prov
        if not current:
            ev.legacy_jsonl_missing_completeness += 1
        elif not isinstance(prov["incomplete_evidence"], bool):
            raise TypeError(f"训练 JSONL 第 {lineno} 行 incomplete_evidence 必须为布尔值：{path}")
        location = f"训练 JSONL 第 {lineno} 行 provenance"
        complete = _merge_training_dimensions(ev, prov, location, manifest=False, strict=current)
        if "session_keys" not in prov:
            ev.legacy_jsonl_missing_session_keys += 1
        if "session_clusters" not in prov:
            ev.legacy_jsonl_missing_session_clusters += 1
        # 导出器在没有日桶时将兼容单值写为空串；单值不能替代多日桶数组。
        single_cluster = prov.get("session_cluster", "")
        if not isinstance(single_cluster, str):
            raise TypeError(f"{location}.session_cluster 必须为字符串")
        if single_cluster:
            if not single_cluster.strip() or (current and not session_cluster_is_safe(single_cluster)):
                raise ValueError(f"{location}.session_cluster 非法")
            ev.session_clusters.add(single_cluster.strip())
        if current and (prov["incomplete_evidence"] or not complete):
            ev.incomplete_evidence_records += 1
    if not has_records:
        raise ValueError(f"训练 JSONL 不含记录：{path}")
    return ev


def check_disjoint(
    cases: list[dict[str, Any]],
    training_fingerprints: set[str],
    *,
    training_evidence: TrainingEvidence | None = None,
    cluster_granularity: str = "session",
) -> list[str]:
    """跨任务全证据互斥校验：返回违规描述列表（空 = 无泄漏）。"""
    combined = TrainingEvidence(fingerprints=set(training_fingerprints))
    if training_evidence is not None:
        combined.merge(training_evidence)
    if combined.is_empty():
        return []
    violations: list[str] = []
    for case in cases:
        reasons = _evidence_conflict_reasons(
            case, combined, cluster_granularity=cluster_granularity
        )
        if reasons:
            violations.append(
                f"泄漏: 用例 {case.get('id', '?')}（feature={case.get('feature', '?')}，"
                f"origin={case.get('origin', 'manual')}，"
                f"文件 {case.get('_file', '?')}）命中入训同源 [{'; '.join(reasons)}]"
            )
    return violations


def _comparison_output_path(out: str, read_files: set[Path]) -> Path:
    """先解析目录默认文件名与符号链接，再核对文件实体，避免硬链接绕过路径比较。"""
    target = resolve_output_path(out, "comparison_denominator.jsonl")
    exists = target.exists()
    for source in read_files:
        if target == source.resolve() or (exists and target.samefile(source)):
            raise OutputLocationError(f"输出目标与本次读入的输入文件重合，拒绝覆盖原始数据：{source}")
    return target


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--cases-dir",
        action="append",
        default=None,
        help="用例目录（可多次）；缺省 = 用户数据目录 + 包内示例目录",
    )
    parser.add_argument(
        "--training-fingerprints",
        help="入训记录的批次指纹（逗号分隔清单或 @文件路径，仅供只读排查）",
    )
    parser.add_argument(
        "--training-ids",
        help="入训记录 id 清单（逗号分隔或 @文件；纯 id 行或训练记录 JSONL，仅供只读排查）",
    )
    parser.add_argument(
        "--training-manifest",
        action="append",
        default=None,
        help="训练导出 manifest 文件路径（可多次，自动汇入全证据防泄漏键）",
    )
    parser.add_argument(
        "--training-jsonl",
        action="append",
        default=None,
        help="训练导出 JSONL 文件路径（可多次，自动汇入每条 provenance 全证据防泄漏键）",
    )
    parser.add_argument(
        "--cluster-granularity",
        choices=("session", "day"),
        default="session",
        help="会话簇互斥粒度：session（默认保守会话级）或 day（按固定日桶，不以会话键兜底）",
    )
    parser.add_argument(
        "--acceptance-only",
        action="store_true",
        help="只看验收分母（强校验 origin=manual + source_kind=real + 审计留痕）",
    )
    parser.add_argument(
        "--audit-log",
        action="append",
        default=None,
        help="显式指定 annotations.log 路径（可多次；缺省读取用例目录下的 annotations.log）",
    )
    parser.add_argument(
        "--no-audit-check",
        action="store_true",
        help="关闭 --acceptance-only 的 annotations.log 摘要校验（仅限只读诊断）",
    )
    parser.add_argument(
        "--comparison-only",
        action="store_true",
        help="只看对照实验分母（origin=recorder 且 source_kind=real，剔除入训同源）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="对照实验分母 JSONL 清单输出路径（文件或目录；认证降级时不写，禁止写进仓库或覆盖输入）",
    )
    args = parser.parse_args(argv)

    if args.acceptance_only and args.comparison_only:
        print(
            "验收分母与对照实验分母是两套口径，不能同时筛选——"
            "验收只认人工核对用例，对照实验只认观察导出用例"
        )
        return 2
    if args.out and not args.comparison_only:
        print("--out 只用于导出对照实验分母清单，必须与 --comparison-only 同时使用")
        return 2
    if (
        args.training_ids
        and not args.comparison_only
        and not args.acceptance_only
        and not args.training_manifest
        and not args.training_jsonl
    ):
        print("--training-ids 需配合 --comparison-only 或 --acceptance-only 使用")
        return 2

    if args.cases_dir:
        dirs = [Path(p) for p in args.cases_dir]
    else:
        from briefdesk import paths
        from briefdesk.plugins.benchmark.store import PACKAGE_CASES_DIR

        dirs = [paths.benchmark_cases_dir(), PACKAGE_CASES_DIR]

    read_files: set[Path] = set()
    cases, seen_files, bad_files = collect_cases(
        dirs, keep_origins=args.comparison_only, read_files=read_files
    )
    existing_dirs = [d for d in dirs if d.is_dir()]
    if not cases:
        print(
            f"未扫描到任何用例（目录 {len(dirs)} 个、存在 {len(existing_dirs)} 个、"
            f"扫描文件 {seen_files} 个、坏文件 {bad_files} 个）——"
            "请核对 --cases-dir 或确认用例文件是否存在"
        )
        return 2
    unmarked = sum(1 for c in cases if c.get("origin") == "unmarked")
    if unmarked:
        print(
            f"警告：{unmarked} 条用例无 origin 标注（unmarked），不入验收分母——"
            "人工核对数据集请显式标注 origin=manual"
        )

    training = TrainingEvidence()
    partial = args.training_ids is not None or args.training_fingerprints is not None
    for raw in (args.training_ids, args.training_fingerprints):
        if raw and raw.startswith("@"):
            read_files.add(Path(raw[1:]))
    if args.training_fingerprints:
        try:
            training.fingerprints.update(
                load_training_fingerprints(args.training_fingerprints)
            )
        except (OSError, UnicodeDecodeError) as e:
            print(f"指纹清单不可读：{args.training_fingerprints[1:]}（{e}）")
            return 2
    if args.training_ids:
        try:
            training.case_ids.update(load_training_ids(args.training_ids))
        except (OSError, UnicodeDecodeError) as e:
            print(f"id 清单不可读：{args.training_ids[1:]}（{e}）")
            return 2
    for m_path in args.training_manifest or ():
        read_files.add(Path(m_path))
        try:
            training.merge(load_training_manifest(Path(m_path)))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as e:
            print(f"训练 manifest 不可读：{m_path}（{e}）")
            return 2
    for j_path in args.training_jsonl or ():
        read_files.add(Path(j_path))
        try:
            training.merge(load_training_jsonl(Path(j_path)))
        except (OSError, UnicodeDecodeError, TypeError, ValueError, json.JSONDecodeError) as e:
            print(f"训练 JSONL 不可读：{j_path}（{e}）")
            return 2

    out_path = None
    if args.out:
        try:
            out_path = _comparison_output_path(args.out, read_files)
        except (OSError, RuntimeError, TrainingExportError) as error:
            print(f"对照实验分母清单路径校验失败：{error}")
            return 2

    if partial:
        print("警告：ID 或指纹清单仅提供局部证据，认证降级；完整校验请使用 --training-manifest 或 --training-jsonl")
    if training.legacy_jsonl_missing_session_keys:
        print(
            f"警告：入训 JSONL 中有 {training.legacy_jsonl_missing_session_keys} 条旧记录缺失 "
            "provenance.session_keys，无法提供完整会话级防泄漏认证（建议重导训练数据）"
        )
    if training.incomplete_manifests:
        print(f"警告：{training.incomplete_manifests} 份训练 manifest 为旧版本或缺失证据维度，认证降级，请重新导出")
    if training.incomplete_evidence_records or training.legacy_jsonl_missing_completeness:
        print(
            f"警告：训练证据含 {training.incomplete_evidence_records} 条残缺记录、"
            f"{training.legacy_jsonl_missing_completeness} 条缺少完整性标记的旧记录，认证降级"
        )
    if (
        args.cluster_granularity == "day"
        and training.legacy_jsonl_missing_session_clusters
    ):
        print(
            f"警告：入训 JSONL 中有 {training.legacy_jsonl_missing_session_clusters} 条旧记录缺失 "
            "provenance.session_clusters，day 粒度认证降级（建议重导训练数据）"
        )

    if args.acceptance_only:
        audit_paths = [Path(p) for p in args.audit_log] if args.audit_log else None
        if args.no_audit_check:
            print("警告：已显式关闭 --acceptance-only 审计留痕校验（仅限只读诊断）")
        cases, acc_stats = acceptance_denominator_detailed(
            cases,
            audit_paths=audit_paths,
            verify_audit=not args.no_audit_check,
        )
        if acc_stats["rejected_source_kind"]:
            print(
                f"警告：剔除 {acc_stats['rejected_source_kind']} 条非真实来源用例"
                "（source_kind != real，禁止进入验收分母）"
            )
        if acc_stats["unaudited_manual"]:
            print(
                f"警告：剔除 {acc_stats['unaudited_manual']} 条缺少 annotations.log "
                "最终审计留痕的 manual 用例（请经 mark_benchmark_manual.py 核对）"
            )
        if acc_stats["audit_digest_mismatch"]:
            print(
                f"警告：剔除 {acc_stats['audit_digest_mismatch']} 条摘要不匹配的 manual 用例"
                "（可能被手工篡改或仅含旧版候选摘要，需重新核对）"
            )
        if acc_stats["superseded_parents"]:
            print(f"警告：剔除 {acc_stats['superseded_parents']} 条与已核定附着目标重复的父用例")
        if acc_stats["lineage_conflicts"]:
            print(f"警告：隔离 {acc_stats['lineage_conflicts']} 条同源多目标或父血缘冲突的附着用例，请人工核对")
        if acc_stats["corrupted_audit_rows"]:
            print(
                f"警告：annotations.log 存在 {acc_stats['corrupted_audit_rows']} 行损坏记录，"
                "已拒绝采信对应审计文件（防止损坏截断导致回退旧版摘要）"
            )
        if not cases:
            print(
                "验收分母为空（同时满足 origin=manual、source_kind=real 且审计留痕的用例为 0 条）"
            )
            return 2
    elif args.comparison_only:
        cases = comparison_denominator(
            cases,
            training_evidence=training,
            cluster_granularity=args.cluster_granularity,
        )
        if not cases:
            print(
                "对照实验分母为空（origin=recorder 且 source_kind=real 按已有证据剔除后为 0 条）——"
                "空集不写文件"
            )
            return 2
        if training.is_empty():
            print(
                "警告：未提供任何入训证据（--training-fingerprints/--training-ids/"
                "--training-manifest/--training-jsonl），对照实验分母未剔除入训同源数据"
            )

    incomplete_count = sum(1 for c in cases if not _case_evidence_complete(c))
    if incomplete_count:
        print(
            f"警告：{incomplete_count} 条用例的主 ID、指纹、消息或会话证据残缺，"
            "无法保证完整防泄漏认证"
        )

    groups = summarize(cases)
    if args.acceptance_only:
        scope = "验收分母（origin=manual, source_kind=real）"
    elif args.comparison_only:
        filtering = "未剔除入训同源" if training.is_empty() else "按已有证据剔除入训同源"
        scope = f"对照实验分母（origin=recorder, source_kind=real，{filtering}）"
    else:
        scope = "全部用例"
    print(f"{scope}合计：{len(cases)}（扫描文件 {seen_files}，坏文件 {bad_files}）")
    for feature, origin, fingerprint, count in groups:
        print(
            f"  feature={feature}  origin={origin}  fp={fingerprint or '-'}  n={count}"
        )
    if bad_files:
        print(f"警告：{bad_files} 个文件损坏/结构非法被跳过（不影响本次统计）")

    degraded = bool(
        partial or incomplete_count or training.incomplete_manifests
        or training.legacy_jsonl_missing_session_keys or training.legacy_jsonl_missing_session_clusters
        or training.incomplete_evidence_records or training.legacy_jsonl_missing_completeness
    )
    # 降级仍须拦截已有维度的碰撞，不能提前按无泄漏返回。
    if not training.is_empty():
        label = "局部证据防泄漏互斥校验" if degraded else "全证据防泄漏互斥校验"
        violations = check_disjoint(
            cases,
            set(),
            training_evidence=training,
            cluster_granularity=args.cluster_granularity,
        )
        if violations:
            print(f"{label}失败：")
            for v in violations:
                print(f"  - {v}")
            return 1
        qualifier = "认证降级，" if degraded else ""
        print(
            f"{label}通过（{qualifier}粒度={args.cluster_granularity}，"
            f"fp={len(training.fingerprints)} / id={len(training.case_ids)} / "
            f"msg={len(training.message_keys)} / sk={len(training.session_keys)} / "
            f"sc={len(training.session_clusters)}）"
        )

    if out_path is not None:
        # 未指定任何训练输入时保留未剔除同源的对照基线，显式传入空清单不得走此路径。
        if degraded and (partial or args.training_manifest or args.training_jsonl):
            print("认证降级，仅供只读排查，不写 --out")
            return 2
        try:
            write_jsonl(
                out_path,
                [
                    {
                        "feature": str(case.get("feature", "?")),
                        "id": str(case.get("id", "")),
                        "origin": str(case.get("origin", "")),
                        "source_kind": str(case.get("source_kind", "unknown")),
                        "batch_fingerprint": str(case.get("batch_fingerprint", "")),
                    }
                    for case in cases
                ],
            )
        except TrainingExportError as error:
            print(f"对照实验分母清单写出失败：{error}")
            return 2
        print(
            f"对照实验分母清单已写入：{out_path}"
            f"（{len(cases)} 条，仅供联合 vs 独立 adapter 对照实验）"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
