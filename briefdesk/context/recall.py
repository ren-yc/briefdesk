"""有界已提交快照上的六信号召回；仅生成旁路观察。"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass

from briefdesk.burst import burst_sender_key
from briefdesk.context.types import (
    CARD_TEMPLATE_V1,
    MSG_CONTENT_TEMPLATE_V1,
    SenderKey,
    SessionContextPolicy,
    fusion_score,
    valid_vector,
)
from briefdesk.types import InternalMessage

MESSAGE_CAPACITY = 64
HEAD_CAPACITY = 12
SESSION_CAPACITY = 128
_BROADCAST = frozenset({"所有人", "全体成员", "all"})
_MENTION = re.compile(r"[@＠]([^\s@＠，。！？、,!:：;；（）()\[\]<>]{1,80})")
_WORDS = re.compile(r"[a-z0-9]{2,}|[\u3400-\u9fff]+")
_ENTITIES = re.compile(r"\d+(?:[./:月日号点折%元r¥￥-]\d*)*", re.IGNORECASE)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def display_token(text: str) -> str:
    value = "".join(normalize(text).split())
    return "" if value == "未知" else value


def extract_mentions(text: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        display_token(m.group(1)) for m in _MENTION.finditer(text)
        if display_token(m.group(1))
    ))[:20]


def personal_mentions(tokens: tuple[str, ...]) -> frozenset[str]:
    return frozenset(t for t in tokens if t not in _BROADCAST)


@dataclass(frozen=True)
class Features:
    lexical: frozenset[str]
    entities: frozenset[str]
    mentions: frozenset[str]


def features(text: str) -> Features:
    text = normalize(text)
    tokens: set[str] = set()
    for match in _WORDS.finditer(text):
        word = match.group()
        if "\u3400" <= word[0] <= "\u9fff":
            tokens.update(word[i:i + 2] for i in range(len(word) - 1))
        else:
            tokens.add(word)
    return Features(frozenset(tokens), frozenset(_ENTITIES.findall(text)),
                    personal_mentions(extract_mentions(text)))


@dataclass(frozen=True)
class ContextNode:
    source: str
    session_id: str
    raw_id: str
    timestamp: int
    sender_key: SenderKey
    display_name: str
    features: Features
    reply_to_msg_id: str = ""
    burst_id: str = ""
    linked_item_id: str = ""
    source_msg_id: str = ""
    linked_msg_ids: frozenset[str] = frozenset()
    vector: tuple[float, ...] | None = None
    model: str = ""
    template_ver: str = MSG_CONTENT_TEMPLATE_V1
    kind: str = "message"


def message_node(
    msg: InternalMessage, *, burst_id: str = "", linked_item_id: str = "",
    vector: tuple[float, ...] | None = None, model: str = "",
) -> ContextNode:
    return ContextNode(
        msg.source, msg.session_id, msg.msg_id, msg.timestamp, burst_sender_key(msg),
        display_token(msg.sender_name), features(msg.content), msg.reply_to_msg_id,
        burst_id, linked_item_id, vector=vector, model=model,
    )


def trim_history(nodes: list[ContextNode]) -> tuple[ContextNode, ...]:
    unique = {n.raw_id: n for n in nodes if n.timestamp > 0}
    return tuple(sorted(unique.values(), key=lambda n: (n.timestamp, n.raw_id))[-MESSAGE_CAPACITY:])


def active_heads(
    nodes: list[ContextNode] | tuple[ContextNode, ...], anchor: int, window: float,
) -> tuple[ContextNode, ...]:
    eligible = [n for n in nodes if n.timestamp > 0 and 0 <= anchor - n.timestamp < window]
    return tuple(sorted(eligible, key=lambda n: (n.timestamp, n.source_msg_id, n.raw_id),
                        reverse=True)[:HEAD_CAPACITY])


def _binary_cosine(a: frozenset[str], b: frozenset[str]) -> float:
    return len(a & b) / math.sqrt(len(a) * len(b)) if a and b else 0.0


@dataclass(frozen=True)
class ScoredCandidate:
    node: ContextNode
    delta_seconds: int
    signals: dict[str, float | None]
    score: float
    vector_source: str
    embedding_model: str | None
    embedding_dim: int | None
    candidate_template_ver: str | None


def score_candidate(
    anchor: ContextNode, candidate: ContextNode, policy: SessionContextPolicy,
    task: str, heads: tuple[ContextNode, ...], *, embedding_status: str = "ok",
) -> ScoredCandidate:
    delta = anchor.timestamp - candidate.timestamp
    head_ids = {h.raw_id for h in heads}
    head_msg_ids = {h.source_msg_id for h in heads}
    reply = bool(anchor.reply_to_msg_id) and (
        anchor.reply_to_msg_id == candidate.raw_id if task == "recall" else
        anchor.reply_to_msg_id in candidate.linked_msg_ids | {candidate.source_msg_id}
    )
    same = anchor.sender_key is not None and anchor.sender_key == candidate.sender_key
    mention = bool(
        candidate.display_name and candidate.display_name in anchor.features.mentions
        or anchor.display_name and anchor.display_name in candidate.features.mentions
    )
    lexical = (0.6 * _binary_cosine(anchor.features.lexical, candidate.features.lexical)
               + 0.4 * _binary_cosine(anchor.features.entities, candidate.features.entities))
    cosine = None
    vector_source = "none"
    a, b = anchor.vector, candidate.vector
    if (embedding_status == "ok" and a and b and anchor.model == candidate.model
            and len(a) == len(b) and valid_vector(a) and valid_vector(b)):
        denom = math.hypot(*a) * math.hypot(*b)
        if math.isfinite(denom) and denom > 0:
            raw_cosine = sum(x * y for x, y in zip(a, b)) / denom
            if math.isfinite(raw_cosine):
                cosine = min(1.0, max(0.0, raw_cosine))
                vector_source = ("card_fallback" if candidate.template_ver == CARD_TEMPLATE_V1
                                 else "msg_content")
    signals: dict[str, float | None] = {
        "reply": float(reply),
        "same_sender": math.exp(-math.log(2) * delta / policy.half_life) if same else 0.0,
        "mention": float(mention), "lexical_entity": lexical, "cosine": cosine,
        "head_anchor": float(task == "attach" or candidate.raw_id in head_msg_ids
                             or bool(candidate.linked_item_id and candidate.linked_item_id in head_ids)),
    }
    return ScoredCandidate(
        candidate, delta, signals, fusion_score(task, signals), vector_source,
        anchor.model if cosine is not None else None, len(a) if cosine is not None and a else None,
        candidate.template_ver if cosine is not None else None,
    )


def recall_frame(
    anchor: ContextNode, history: tuple[ContextNode, ...], current: tuple[ContextNode, ...],
    heads: tuple[ContextNode, ...], policy: SessionContextPolicy,
    *, task: str = "recall", embedding_status: str = "ok", top_k: bool = False,
) -> tuple[list[ScoredCandidate], str | None]:
    if anchor.timestamp <= 0:
        return [], "invalid_timestamp"
    heads = active_heads(heads, anchor.timestamp, policy.attach_window)
    candidates = []
    same_burst = False
    pool = list(heads) if task == "attach" else list({
        n.raw_id: n for n in (*history, *current)
    }.values())
    for node in pool:
        if (node.source, node.session_id) != (anchor.source, anchor.session_id):
            continue
        if task == "recall":
            if not (node.timestamp > 0 and (node.timestamp, node.raw_id) < (anchor.timestamp, anchor.raw_id)
                    and 0 <= anchor.timestamp - node.timestamp < policy.recall_window):
                continue
            if anchor.burst_id and anchor.burst_id == node.burst_id:
                same_burst = True
                continue
        candidates.append(score_candidate(anchor, node, policy, task, heads,
                                          embedding_status=embedding_status))
    candidates.sort(key=lambda c: (-c.score, c.delta_seconds, c.node.raw_id))
    reason = None if candidates else (
        "no_active_head" if task == "attach" else
        "same_burst_only" if same_burst else "empty_history"
    )
    return (candidates[:8 if task == "recall" else 4] if top_k else candidates), reason
