"""流式统计、确定性召回与影子采样的行为回归。"""

import dataclasses
import json
import math

import pytest

from briefdesk.context.calibration import validate_record
from briefdesk.context.recall import (
    active_heads,
    extract_mentions,
    features,
    message_node,
    recall_frame,
    trim_history,
)
from briefdesk.context.shadow import (
    append_records,
    boundary_hash,
    build_records,
    sample_records,
)
from briefdesk.context.stats import SessionStats
from briefdesk.context.types import SessionContextPolicy
from briefdesk.types import InternalMessage


def message(mid="m", ts=10000, text="虚构社团招募志愿者", sender="person", name="甲", **kwargs):
    return InternalMessage(mid, text, name, sender, "room", "虚构群", ts, source="fiction", **kwargs)


@pytest.mark.parametrize("size", [1, 2, 8, 10])
def test_stream_statistics_are_batch_independent(size):
    stats = SessionStats()
    inputs = [message(f"m{i}", 1000 + i, text="短句" * (i + 1)) for i in range(10)]
    for start in range(0, 10, size):
        for m in inputs[start:start + size]:
            stats.observe((m.source, m.msg_id), m.timestamp, ("id", m.sender_id), len(m.content))
            stats.note_result("card", m.msg_id, m.timestamp)
            stats.note_result("merge", m.msg_id, m.timestamp)
    snapshot = stats.snapshot()
    assert snapshot == {
        "msg_per_hour": 20, "avg_len": 11, "burst_rate": 1,
        "card_rate": 1, "merge_rate": 1, "updated_at": 1009,
    }
    assert stats.policy().group_kind == "active"


def test_unknown_senders_namespaces_and_attribute_priority():
    stats = SessionStats()
    for i in range(5):
        stats.observe(("fiction", str(i)), 1000 + i, None, 2)
    stats.observe(("fiction", "id"), 1005, ("id", "same"), 4)
    stats.observe(("fiction", "name"), 1006, ("name", "same"), 4)
    assert stats.snapshot()["burst_rate"] == 0
    stats.observe(("fiction", "id"), 1005, ("id", "same"), 50, "seed_raw")
    assert stats.observed[("fiction", "id")].length == 4
    seeded = SessionStats()
    seeded.observe(("fiction", "x"), 1000, None, 2, "seed_raw")
    seeded.observe(("fiction", "x"), 1000, None, 8, "seed_enriched")
    seeded.observe(("fiction", "x"), 1000, None, 20)
    seeded.observe(("fiction", "x"), 1000, None, 1, "seed_raw")
    assert seeded.snapshot()["avg_len"] == 20
    assert len(seeded.observed) == 1


def test_window_lookback_unordered_burst_and_result_event_time():
    stats = SessionStats()
    stats.observe(("s", "left"), 1000, ("id", "a"), 9)
    stats.observe(("s", "edge"), 1030, ("id", "a"), 3)
    stats.observe(("s", "anchor"), 2800, None, 5)
    stats.note_result("card", "old", 1000)
    stats.note_result("card", "inside", 1030)
    stats.note_result("merge", "inside", 1030)
    assert stats.snapshot()["msg_per_hour"] == 4
    assert stats.snapshot()["burst_rate"] == 0.5
    assert stats.snapshot()["card_rate"] == 0.5
    stats.observe(("s", "invalid"), 0, None, 99)
    stats.observe(("s", "ancient"), 970, None, 99)
    assert stats.anchor == 2800
    assert ("s", "ancient") not in stats.observed
    assert stats.policy().group_kind == "announcement"
    assert SessionStats().policy().group_kind == "normal"


def test_capacity_same_second_ties_are_deterministic():
    inputs = [(f"m{i:04}", i) for i in range(2001)]
    snapshots = []
    for ordered in (inputs, list(reversed(inputs))):
        stats = SessionStats()
        for mid, length in ordered:
            stats.observe(("s", mid), 2000, None, length)
        assert len(stats.observed) == 2000
        assert ("s", "m0000") not in stats.observed
        snapshots.append(stats.snapshot())
    assert snapshots[0] == snapshots[1]


def test_candidate_direction_boundaries_burst_and_half_life():
    anchor = message_node(message("m", 10000, reply_to_msg_id="earlier"))
    nodes = tuple(message_node(message(mid, ts)) for mid, ts in
                  [("edge", 8200), ("inside", 8201), ("earlier", 9100),
                   ("a", 10000), ("z", 10000), ("future", 10001)])
    scored, _ = recall_frame(anchor, nodes, (anchor,), (), SessionContextPolicy())
    assert {c.node.raw_id for c in scored} == {"inside", "earlier", "a"}
    prior = next(c for c in scored if c.node.raw_id == "earlier")
    assert prior.signals["same_sender"] == pytest.approx(0.5)
    assert prior.signals["reply"] == 1
    assert prior.signals["cosine"] is None
    burst_anchor = dataclasses.replace(anchor, burst_id="burst")
    burst_prior = dataclasses.replace(nodes[2], burst_id="burst")
    assert recall_frame(burst_anchor, (burst_prior,), (), (), SessionContextPolicy())[1] == "same_burst_only"
    assert recall_frame(dataclasses.replace(anchor, timestamp=0), (), (), (),
                        SessionContextPolicy())[1] == "invalid_timestamp"


def test_capacity_order_heads_and_stable_top_k():
    history = [message_node(message(f"m{i:02}", 9999)) for i in range(65)]
    assert [n.raw_id for n in trim_history(history)] == [n.raw_id for n in trim_history(list(reversed(history)))]
    assert "m00" not in {n.raw_id for n in trim_history(history)}
    heads = [dataclasses.replace(n, kind="head", source_msg_id=n.raw_id) for n in history[:13]]
    bounded = active_heads(heads, 10000, 10800)
    assert len(bounded) == 12 and "m00" not in {n.raw_id for n in bounded}
    assert not active_heads([dataclasses.replace(heads[0], timestamp=10000 - 10800)], 10000, 10800)
    anchor = message_node(message("z"))
    all_scored, _ = recall_frame(anchor, trim_history(history), (), tuple(heads), SessionContextPolicy())
    top, _ = recall_frame(anchor, trim_history(history), (), tuple(heads), SessionContextPolicy(), top_k=True)
    assert len(all_scored) == 64 and len(top) == 8
    assert [c.node.raw_id for c in top] == [c.node.raw_id for c in all_scored[:8]]


@pytest.mark.parametrize("kind,window,half,multiplier", [
    ("normal", 1800, 900, 1), ("active", 1350, 450, 1.1), ("market", 2700, 1350, 0.9),
])
def test_policy_constants_and_clamp(kind, window, half, multiplier):
    policy = SessionContextPolicy(kind)
    assert (policy.recall_window, policy.half_life, policy.threshold_multiplier) == (window, half, multiplier)
    assert policy.attach_window == window * 6
    assert policy.effective_threshold(-1) is None
    assert policy.effective_threshold(1) == min(multiplier, 1)


def test_six_signals_provenance_privacy_and_roundtrip(tmp_path):
    assert extract_mentions("@甲 @甲 ＠ALL @全体成员 @乙") == ("甲", "all", "全体成员", "乙")
    prior = message_node(message("prior", 9900, text="讲座 50元 周五"), vector=(1., 0.), model="model")
    anchor = message_node(message("anchor", text="@甲 讲座 50元", sender="other",
                                  reply_to_msg_id="prior"), vector=(0.1, 1.), model="model")
    records = build_records((anchor,), (prior,), (), SessionContextPolicy(),
                            boot_token="boot", batch_seq=1, embedding_status="ok", recall_threshold=0.9)
    for record in records:
        assert validate_record(record) is record
    pair = next(r for r in records if r["record_kind"] == "pair")
    assert pair["signals"]["reply"] == pair["signals"]["mention"] == 1
    assert pair["stratum"] == "low_cosine_complement"
    assert pair["embedding_dim"] == 2
    assert pair["above_gate"] is False
    payload = json.dumps(records, ensure_ascii=False)
    for private in ("虚构群", '"anchor"', '"prior"', "50元", "@甲", "source_quote"):
        assert private not in payload
    append_records(records, directory=tmp_path)
    append_records(records, directory=tmp_path)
    files = list(tmp_path.glob("shadow-*.jsonl"))
    assert len(files) == 1
    assert len(files[0].read_text(encoding="utf-8").splitlines()) == 2 * len(records)
    assert not files[0].read_bytes().startswith(b"\xef\xbb\xbf")


def test_missing_evidence_rule_signals_and_namespace():
    anchor = message_node(message(sender="", name="未知"))
    prior = message_node(message("prior", 9999, text="不相干文字", sender="", name=""))
    scored, _ = recall_frame(anchor, (prior,), (), (), SessionContextPolicy())
    signals = scored[0].signals
    assert all(signals[k] == 0 for k in ("reply", "mention", "same_sender", "head_anchor"))
    assert signals["cosine"] is None
    assert features("TEST １２３ 明天开会") == features("test 123 明天开会")
    different_namespace = dataclasses.replace(prior, sender_key=("name", "person"))
    known = message_node(message())
    scored, _ = recall_frame(known, (different_namespace,), (), (), SessionContextPolicy())
    assert scored[0].signals["same_sender"] == 0
    assert boundary_hash("msg", "a", "b", "c") != boundary_hash("msg", "a", "bc", "")


@pytest.mark.parametrize("a,b,cosine", [
    ((1e200, 0.), (1e200, 0.), None),
    ((1e308, 1e308), (1e308, -1e308), None),
    ((0., 0.), (1., 0.), None), ((1., 0.), (0., 0.), None),
    ((3., 4.), (3., 4.), 1.), ((1., 0.), (0., 1.), 0.),
])
@pytest.mark.parametrize("task", ["recall", "attach"])
def test_vector_arithmetic_preserves_valid_cosine_provenance(a, b, cosine, task):
    from briefdesk.context.types import CARD_TEMPLATE_V1

    anchor = message_node(message("anchor", 1100), vector=a, model="model")
    prior = message_node(message("prior", 1000), vector=b, model="model")
    history, heads = (prior,), ()
    if task == "attach":
        history = ()
        heads = (dataclasses.replace(prior, kind="head", source_msg_id="prior", template_ver=CARD_TEMPLATE_V1),)
    records = build_records((anchor,), history, heads, SessionContextPolicy(),
                            boot_token="boot", batch_seq=1, embedding_status="ok")
    pair = next(r for r in records if r["task"] == task)
    assert pair["record_kind"] == "pair" and validate_record(pair)
    if cosine is None:
        assert pair["signals"]["cosine"] is None and pair["vector_source"] == "none"
        assert all(pair[k] is None for k in (
            "embedding_model", "embedding_dim", "msg_template_ver", "candidate_template_ver"))
        assert not pair["low_cosine_complement"]
    else:
        assert pair["signals"]["cosine"] == pytest.approx(cosine)
        assert pair["vector_source"] == ("msg_content" if task == "recall" else "card_fallback")
        assert pair["embedding_model"] == "model" and pair["embedding_dim"] == 2
    json.dumps(pair, allow_nan=False)


def test_sampling_inverse_probability_budget_and_observation_identity():
    records = [{"task": "recall", "stratum": "no_anchor", "msg_key": str(i),
                "candidate_key": "x", "record_kind": "pair", "obs_key": str(i)} for i in range(100)]
    selected = sample_records(records)
    assert len(selected) == 8
    assert all(r["sample_weight"] == 12.5 for r in selected)
    assert sample_records(list(reversed(records))) == selected
    assert math.fsum(r["sample_weight"] for r in selected) == 100
    anchor = message_node(message())
    options = {"current": (anchor,), "history": (), "heads": (), "policy": SessionContextPolicy(),
                   "boot_token": "boot", "embedding_status": "empty"}
    first = build_records(**options, batch_seq=1)
    second = build_records(**options, batch_seq=2)
    assert {r["obs_key"] for r in first}.isdisjoint(r["obs_key"] for r in second)
    assert all(r["stratum"] == "no_candidate" and validate_record(r) for r in first)


def test_shadow_event_is_unique_per_pair_and_stable_under_input_order():
    nodes = tuple(message_node(message(mid, 10000 + i)) for i, mid in enumerate(("a", "b", "c")))
    options = {"history": (), "heads": (), "policy": SessionContextPolicy(),
               "boot_token": "boot", "batch_seq": 1, "embedding_status": "empty"}
    first = build_records(nodes, **options)
    repeated = build_records((*reversed(nodes), nodes[1]), **options)
    assert repeated == first
    identities = [(r["task"], r["record_kind"], r["msg_key"], r["candidate_key"]) for r in repeated]
    assert len(identities) == len(set(identities))
    assert len({r["obs_key"] for r in repeated}) == len(repeated)


def test_shadow_samples_complement_pairs_beyond_runtime_top_k():
    anchor = message_node(message("z", text="@甲 虚构社团招募志愿者", reply_to_msg_id="low"),
                          vector=(1., 0.), model="model")
    regular = [message_node(message(f"m{i}", 9990 + i, text="@甲 虚构社团招募志愿者"),
                            vector=(1., 0.), model="model") for i in range(9)]
    low = message_node(message("low", 9999, text="独立片段", sender="other", name="乙"),
                       vector=(0., 1.), model="model")
    history = (*regular, low)
    policy = SessionContextPolicy()
    top, _ = recall_frame(anchor, history, (anchor,), (), policy, top_k=True)
    assert "low" not in {c.node.raw_id for c in top}
    records = build_records((anchor,), history, (), policy, boot_token="boot", batch_seq=1, embedding_status="ok")
    target = next(r for r in records if r["candidate_key"] == boundary_hash("candidate", "fiction", "room", "low"))
    assert target["low_cosine_complement"] and target["sample_weight"] == 1
    heads = tuple(dataclasses.replace(n, raw_id=f"head-{n.raw_id}", source_msg_id=n.raw_id, kind="head")
                  for n in (*regular[:4], low))
    top_heads, _ = recall_frame(anchor, (), (anchor,), heads, policy, task="attach", top_k=True)
    assert "head-low" not in {c.node.raw_id for c in top_heads}
    records = build_records((anchor,), (), heads, policy, boot_token="boot", batch_seq=2, embedding_status="ok")
    target = next(r for r in records if r["candidate_key"] == boundary_hash("head", "fiction", "room", "head-low"))
    assert target["low_cosine_complement"]
    assert validate_record(target)
