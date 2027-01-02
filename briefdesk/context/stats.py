"""事件时间滑窗；输入属性与确认结果均不依赖工程切批。"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise

from briefdesk import telemetry
from briefdesk.context.types import MessageKey, SenderKey, SessionContextPolicy

STATS_WINDOW_SECONDS = 1800
STATS_BURST_GAP_SECONDS = 30
STATS_LOOKBACK_SECONDS = 30
STATS_MAX_OBSERVED_PER_SESSION = 2000
STATS_FLUSH_INTERVAL_SECONDS = 30
_PRIORITY = {"seed_raw": 0, "seed_enriched": 1, "batch_enriched": 2}


@dataclass(frozen=True)
class Observation:
    timestamp: int
    sender_key: SenderKey
    length: int
    attrs_source: str


@dataclass
class SessionStats:
    anchor: int = 0
    observed: dict[MessageKey, Observation] = field(default_factory=dict)
    events: dict[tuple[str, str], int] = field(default_factory=dict)
    dirty_seq: int = 0
    last_flushed_seq: int = 0

    def _trim(self) -> None:
        left = self.anchor - STATS_WINDOW_SECONDS - STATS_LOOKBACK_SECONDS
        keep = sorted(
            (k for k, v in self.observed.items() if left < v.timestamp <= self.anchor),
            key=lambda k: (self.observed[k].timestamp, k[1]),
        )
        if len(keep) > STATS_MAX_OBSERVED_PER_SESSION:
            telemetry.record("context.stats.capacity_evicted")
        self.observed = {k: self.observed[k] for k in keep[-STATS_MAX_OBSERVED_PER_SESSION:]}
        self.events = {k: ts for k, ts in self.events.items()
                       if self.anchor - STATS_WINDOW_SECONDS < ts <= self.anchor}

    def observe(
        self, key: MessageKey, timestamp: int, sender_key: SenderKey,
        length: int, attrs_source: str = "batch_enriched",
    ) -> None:
        if timestamp <= 0:
            telemetry.record("stats.invalid_timestamp_ignored")
            return
        old_anchor = self.anchor
        self.anchor = max(self.anchor, timestamp)
        old = self.observed.get(key)
        if timestamp <= self.anchor - STATS_WINDOW_SECONDS - STATS_LOOKBACK_SECONDS:
            return
        value = Observation(timestamp, sender_key, length, attrs_source)
        if (old is None or _PRIORITY[attrs_source] >= _PRIORITY[old.attrs_source]) and old != value:
            self.observed[key] = value
            self.dirty_seq += 1
        if old_anchor != self.anchor:
            self.dirty_seq += 1
        self._trim()

    def note_result(self, kind: str, event_id: str, event_ts: int) -> None:
        if event_ts <= 0 or not self.anchor - STATS_WINDOW_SECONDS < event_ts <= self.anchor:
            telemetry.record("context.stats.result_outside_window")
            return
        key = (kind, event_id)
        if key not in self.events:
            self.events[key] = event_ts
            if len(self.events) > STATS_MAX_OBSERVED_PER_SESSION:
                keep = sorted(self.events, key=lambda k: (self.events[k], k))[-STATS_MAX_OBSERVED_PER_SESSION:]
                self.events = {k: self.events[k] for k in keep}
                telemetry.record("context.stats.result_capacity_evicted")
            self.dirty_seq += 1

    def snapshot(self) -> dict[str, float | int] | None:
        counted = [v for v in self.observed.values()
                   if self.anchor - STATS_WINDOW_SECONDS < v.timestamp <= self.anchor]
        n = len(counted)
        if not n:
            return None
        # 相邻同人时间戳足以实现无向邻接；未知身份从不进入匹配表。
        senders: dict[tuple[str, str], list[int]] = {}
        for v in self.observed.values():
            if v.sender_key is not None:
                senders.setdefault(v.sender_key, []).append(v.timestamp)
        burst: set[tuple[tuple[str, str], int]] = set()
        for sender, times in senders.items():
            times.sort()
            for a, b in pairwise(times):
                if b - a <= STATS_BURST_GAP_SECONDS:
                    burst.update(((sender, a), (sender, b)))
        return {
            "msg_per_hour": n * 2.0,
            "avg_len": sum(v.length for v in counted) / n,
            "burst_rate": sum((v.sender_key, v.timestamp) in burst for v in counted) / n,
            "card_rate": min(sum(k[0] == "card" for k in self.events) / n, 1.0),
            "merge_rate": min(sum(k[0] == "merge" for k in self.events) / n, 1.0),
            "updated_at": self.anchor,
        }

    def policy(self) -> SessionContextPolicy:
        row = self.snapshot()
        kind = "normal"
        if row is not None:
            rate, burst = row["msg_per_hour"], row["burst_rate"]
            if 0 < rate < 10:
                kind = "announcement"
            elif rate >= 60 or burst >= 0.40:
                kind = "active"
            elif rate >= 20 and burst >= 0.15:
                kind = "market"
        return SessionContextPolicy(kind, self.anchor)
