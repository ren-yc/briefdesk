"""白名单观察记录、确定性分层抽样与本地每日追加。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from briefdesk import paths
from briefdesk.context.recall import ContextNode, ScoredCandidate, recall_frame
from briefdesk.context.types import (
    HASH_SCHEME,
    MSG_CONTENT_TEMPLATE_V1,
    POLICY_VERSION,
    SCORING_VERSION,
    SessionContextPolicy,
)

logger = logging.getLogger(__name__)
_QUOTAS = {
    "no_candidate": 8, "dual_head": 16, "low_cosine_complement": 12,
    "no_anchor": 8, "below_gate": 12,
}


def boundary_hash(kind: str, source: str, session_id: str, raw_id: str) -> str:
    return hashlib.sha256(
        f"context-shadow-v1\0{kind}\0{source}\0{session_id}\0{raw_id}".encode()
    ).hexdigest()[:24]


def observation_key(
    boot_token: str, batch_seq: int, task: str, kind: str,
    msg_key: str, candidate_key: str | None, index: int,
) -> str:
    text = (f"context-obs-v1\0{boot_token}\0{batch_seq}\0{task}\0{kind}\0"
            f"{msg_key}\0{candidate_key or ''}\0{index}")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def build_records(
    current: tuple[ContextNode, ...], history: tuple[ContextNode, ...],
    heads: tuple[ContextNode, ...], policy: SessionContextPolicy, *,
    boot_token: str, batch_seq: int, embedding_status: str,
    recall_threshold: float = -1.0, attach_threshold: float = -1.0,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    unique_current = {(node.source, node.session_id, node.raw_id): node for node in current}
    for anchor in sorted(unique_current.values(),
                         key=lambda n: (n.source, n.session_id, n.timestamp, n.raw_id)):
        frames = {task: recall_frame(anchor, history, current, heads, policy, task=task,
                                    embedding_status=embedding_status)
                  for task in ("recall", "attach")}
        attach = frames["attach"][0]
        dual = len(attach) >= 2 and attach[1].score > 0 and attach[0].score - attach[1].score <= 0.10
        no_anchor = (not anchor.reply_to_msg_id and not anchor.features.mentions
                     and not any(c.signals["same_sender"] for c in frames["recall"][0]) and not attach)
        for task, (candidates, reason) in frames.items():
            base = recall_threshold if task == "recall" else attach_threshold
            effective = policy.effective_threshold(base)
            msg_key = boundary_hash("msg", anchor.source, anchor.session_id, anchor.raw_id)
            candidates_for_records: list[ScoredCandidate | None] = list(candidates) or [None]
            for candidate in candidates_for_records:
                pair = candidate is not None
                candidate_key = (boundary_hash(
                    "candidate" if task == "recall" else "head", anchor.source,
                    anchor.session_id, candidate.node.raw_id) if candidate else None)
                low = bool(candidate and candidate.signals["cosine"] is not None
                           and candidate.signals["cosine"] < 0.35
                           and any((candidate.signals[k] or 0) >= 0.30
                                   for k in ("reply", "mention", "lexical_entity")))
                above = candidate.score >= effective if candidate and effective is not None else None
                competition = bool(pair and dual)
                stratum = ("no_candidate" if not pair else "dual_head" if competition else
                           "low_cosine_complement" if low else "no_anchor" if no_anchor else
                           "below_gate" if above is False else "regular")
                has_vector = candidate is not None and candidate.vector_source != "none"
                record: dict[str, Any] = {
                    "v": 1, "record_kind": "pair" if pair else "no_candidate",
                    "task": task, "stratum": stratum, "msg_key": msg_key,
                    "session_key": boundary_hash("session", anchor.source, anchor.session_id, ""),
                    "candidate_key": candidate_key,
                    "candidate_kind": candidate.node.kind if candidate else None,
                    "candidate_count": len(candidates), "group_kind": policy.group_kind,
                    "delta_seconds": candidate.delta_seconds if candidate else None,
                    "signals": candidate.signals if candidate else None,
                    "score": candidate.score if candidate else None,
                    "embedding_status": embedding_status,
                    "vector_source": candidate.vector_source if candidate else "none",
                    "embedding_model": candidate.embedding_model if candidate else None,
                    "embedding_dim": candidate.embedding_dim if candidate else None,
                    "msg_template_ver": MSG_CONTENT_TEMPLATE_V1 if has_vector else None,
                    "candidate_template_ver": candidate.candidate_template_ver if candidate else None,
                    "scoring_version": SCORING_VERSION, "policy_version": POLICY_VERSION,
                    "threshold_multiplier": policy.threshold_multiplier,
                    "base_threshold": base if pair and base >= 0 else None,
                    "effective_threshold": effective if pair else None, "above_gate": above,
                    "dual_head_competition": competition, "no_anchor": no_anchor if pair else True,
                    "low_cosine_complement": low, "no_candidate_reason": reason,
                    "sample_weight": 1.0, "hash_scheme": HASH_SCHEME,
                }
                record["obs_key"] = observation_key(boot_token, batch_seq, task,
                    record["record_kind"], msg_key, candidate_key, len(records))
                records.append(record)
    return sample_records(records)


def sample_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected = []
    for task in ("recall", "attach"):
        groups: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            if record["task"] == task:
                groups.setdefault(record["stratum"], []).append(record)
        regular_budget = 8 + sum(max(0, quota - len(groups.get(name, [])))
                                 for name, quota in _QUOTAS.items())
        for name, quota in (*_QUOTAS.items(), ("regular", regular_budget)):
            population = groups.get(name, [])
            def sample_key(r: dict[str, Any], task: str = task) -> str:
                value = (f"sample\0{task}\0{r['msg_key']}\0{r['candidate_key'] or ''}\0"
                         f"{r['record_kind']}\0{r['obs_key']}")
                return hashlib.sha256(value.encode("utf-8")).hexdigest()
            chosen = sorted(population, key=sample_key)[:quota]
            for r in chosen:
                selected.append({**r, "sample_weight": len(population) / len(chosen)})
    return selected


def append_records(
    records: list[dict[str, Any]], *, now: datetime | None = None, directory: Path | None = None,
) -> None:
    if not records:
        return
    destination = directory or paths.user_data_dir() / "context_shadow"
    # 序列化完整批次后才打开文件；失败时截回原长度，避免留下半行。
    payload = ("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":"),
                                 allow_nan=False) + "\n" for r in records)).encode("utf-8")
    destination.mkdir(parents=True, exist_ok=True)
    day = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%d")
    path = destination / f"shadow-{day}.jsonl"
    with path.open("a+b") as stream:
        start = stream.tell()
        try:
            if stream.write(payload) != len(payload):
                raise OSError("short shadow write")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.truncate(start)
            raise
