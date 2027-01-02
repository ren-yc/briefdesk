"""关联观察的不可变数据契约与版本常量。"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

MSG_CONTENT_TEMPLATE_V1 = "msg-content-v1"
CARD_TEMPLATE_V1 = "item-title-quote-2000-v1"
POLICY_VERSION = "context-policy-v1"
SCORING_VERSION = "context-score-v1"
HASH_SCHEME = "sha256-boundary-v1"
SIGNAL_NAMES = ("reply", "same_sender", "mention", "lexical_entity", "cosine", "head_anchor")
SCORE_WEIGHTS = MappingProxyType({
    "recall": (0.30, 0.10, 0.20, 0.15, 0.20, 0.05),
    "attach": (0.35, 0.10, 0.15, 0.10, 0.20, 0.10),
})
GROUP_MULTIPLIERS = MappingProxyType({
    "announcement": (1.0, 1.0, 1.0),
    "normal": (1.0, 1.0, 1.0),
    "active": (0.75, 0.50, 1.10),
    "market": (1.50, 1.50, 0.90),
})
EMBEDDING_STATUSES = frozenset({
    "ok", "empty", "disabled", "unavailable", "invalid_vector", "dim_mismatch",
})
MessageKey = tuple[str, str]
SenderKey = tuple[str, str] | None


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def valid_vector(vector: Sequence[float]) -> bool:
    try:
        return len(vector) > 0 and all(
            not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
            for v in vector
        )
    except (TypeError, ValueError, OverflowError):
        return False


@dataclass(frozen=True)
class EmbeddingKey:
    content_hash: str
    model: str
    dim: int
    template_ver: str = MSG_CONTENT_TEMPLATE_V1


@dataclass(frozen=True)
class BatchEmbeddingCache:
    vectors: Mapping[EmbeddingKey, tuple[float, ...]] = field(default_factory=dict)
    status: str = "empty"

    def __post_init__(self) -> None:
        if self.status not in EMBEDDING_STATUSES:
            raise ValueError("invalid embedding status")
        copied = {}
        for key, vector in self.vectors.items():
            if not valid_vector(vector) or len(vector) != key.dim:
                raise ValueError("invalid embedding cache")
            copied[key] = tuple(float(v) for v in vector)
        object.__setattr__(self, "vectors", MappingProxyType(copied))

    def lookup(
        self, text: str, model: str, expected_dim: int | None = None,
        template_ver: str = MSG_CONTENT_TEMPLATE_V1,
    ) -> tuple[float, ...] | None:
        digest = content_hash(text)
        if expected_dim is not None:
            return self.vectors.get(EmbeddingKey(digest, model, expected_dim, template_ver))
        matches = [v for k, v in self.vectors.items()
                   if (k.content_hash, k.model, k.template_ver) == (digest, model, template_ver)]
        return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class MessageContextMeta:
    source: str
    msg_id: str
    session_id: str
    reply_to_msg_id: str = ""
    mentions: tuple[str, ...] = ()
    burst_id: str = ""


@dataclass(frozen=True)
class InsertOutcome:
    inserted_new: bool
    item_id: str
    terminal_keys: tuple[MessageKey, ...]


@dataclass(frozen=True)
class SessionContextPolicy:
    group_kind: str = "normal"
    anchor: int = 0
    policy_version: str = POLICY_VERSION

    @property
    def recall_window(self) -> float:
        return 1800 * GROUP_MULTIPLIERS[self.group_kind][0]

    @property
    def attach_window(self) -> float:
        return 10800 * GROUP_MULTIPLIERS[self.group_kind][0]

    @property
    def half_life(self) -> float:
        return 900 * GROUP_MULTIPLIERS[self.group_kind][1]

    @property
    def threshold_multiplier(self) -> float:
        return GROUP_MULTIPLIERS[self.group_kind][2]

    def effective_threshold(self, base: float) -> float | None:
        return min(1.0, max(0.0, base * self.threshold_multiplier)) if base >= 0 else None


def fusion_score(task: str, signals: Mapping[str, float | None]) -> float:
    return sum(w * (signals[name] or 0.0)
               for name, w in zip(SIGNAL_NAMES, SCORE_WEIGHTS[task]))
