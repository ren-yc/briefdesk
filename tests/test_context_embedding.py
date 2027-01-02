"""共享嵌入的门控、不可变缓存与维度漂移隔离。"""

import asyncio

import pytest

from briefdesk import ai_ports, announcements
from briefdesk.context.embedding import prepare_embeddings
from briefdesk.context.types import (
    BatchEmbeddingCache,
    EmbeddingKey,
    MessageContextMeta,
    SessionContextPolicy,
    content_hash,
)
from tests.test_context_association import message


async def embed(messages, monkeypatch, *, enabled=True, eligible=True, kind="normal",
                recent=False, vectors=None, dimensions=None, stored=None, active=lambda: True, mismatches=None):
    calls = []

    async def fake(texts):
        calls.append(list(texts))
        return vectors if vectors is not None else [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: enabled)
    monkeypatch.setattr(ai_ports, "embed_model_name", lambda: "model")
    monkeypatch.setattr(ai_ports, "embed_texts", fake)
    meta = {(m.source, m.msg_id): MessageContextMeta(
        m.source, m.msg_id, m.session_id, m.reply_to_msg_id) for m in messages}
    cache = await prepare_embeddings(
        messages, SessionContextPolicy(kind), meta, eligible=eligible, has_recent=recent,
        dimensions={} if dimensions is None else dimensions, stored_dimensions=stored or set(),
        owner="test-owner", active=active, mismatches=mismatches)
    return cache, calls


@pytest.mark.parametrize("text,reply,recent,enabled,eligible,kind,expected", [
    ("短句", "", False, True, True, "normal", False),
    ("短句", "reply", False, True, True, "normal", True),
    ("@甲", "", False, True, True, "normal", True),
    ("@all", "", False, True, True, "normal", False),
    ("短句", "", True, True, True, "normal", True),
    ("[图片][图片]", "reply", True, True, True, "normal", False),
    ("   ", "reply", True, True, True, "normal", False),
    ("足够长的虚构正文", "", False, False, True, "normal", False),
    ("足够长的虚构正文", "", False, True, False, "normal", False),
    ("足够长的虚构正文", "", False, True, True, "announcement", False),
])
async def test_embedding_gates(text, reply, recent, enabled, eligible, kind, expected, monkeypatch):
    cache, calls = await embed([message(text=text, reply_to_msg_id=reply)], monkeypatch,
                              enabled=enabled, eligible=eligible, kind=kind, recent=recent)
    assert bool(calls) is expected
    assert (cache.status == "ok") is expected


async def test_full_text_deduplication_and_immutable_lookup(monkeypatch):
    text = "完整正文" * 2000
    cache, calls = await embed([message("a", text=text), message("b", text=text)], monkeypatch)
    assert calls == [[text]]
    key = next(iter(cache.vectors))
    assert key == EmbeddingKey(content_hash(text), "model", 2)
    assert len(key.content_hash) == 64
    assert cache.lookup(text, "model", 2) == (1., 0.)
    assert cache.lookup(text, "model", 3) is None
    with pytest.raises(TypeError):
        cache.vectors[key] = (0., 1.)
    assert not hasattr(cache, "pop") and not hasattr(cache.vectors, "clear")
    ambiguous = BatchEmbeddingCache({key: (1., 0.),
        EmbeddingKey(key.content_hash, "model", 3): (1., 0., 0.)}, "ok")
    assert ambiguous.lookup(text, "model") is None
    assert ambiguous.lookup(text, "model", 2) == (1., 0.)


@pytest.mark.parametrize("vectors,status", [
    ([], "invalid_vector"), ([[]], "invalid_vector"), ([[float("nan")]], "invalid_vector"),
    ([[float("inf")]], "invalid_vector"), ([[True]], "invalid_vector"),
    ([None], "invalid_vector"), ([42], "invalid_vector"),
    ([[1., 0.], [1.]], "invalid_vector"),
])
async def test_invalid_vectors_rejected_as_whole_batch(vectors, status, monkeypatch):
    cache, _ = await embed([message()], monkeypatch, vectors=vectors)
    assert cache.status == status and not cache.vectors


async def test_dimension_baseline_and_mixed_batch_latch(monkeypatch):
    dimensions = {}
    mismatches = set()
    cache, _ = await embed([message()], monkeypatch, dimensions=dimensions, stored={3}, mismatches=mismatches)
    assert cache.status == "dim_mismatch"
    assert dimensions[("model", "msg-content-v1")] == 3
    cache, _ = await embed([message()], monkeypatch, dimensions=dimensions, mismatches=mismatches)
    assert cache.status == "dim_mismatch"
    # 端点临时回到旧维度也不能自行解除漂移；基线保持原值，需显式 reset。
    cache, _ = await embed([message()], monkeypatch, vectors=[[1., 0., 0.]],
                           dimensions=dimensions, mismatches=mismatches)
    assert cache.status == "dim_mismatch" and dimensions[("model", "msg-content-v1")] == 3
    dimensions.clear()
    mismatches.clear()
    cache, _ = await embed([message("a"), message("b", text="另一个有效正文")],
                           monkeypatch, vectors=[[1., 0.], [1.]], dimensions=dimensions, mismatches=mismatches)
    assert cache.status == "dim_mismatch"
    assert not dimensions
    cache, _ = await embed([message()], monkeypatch, dimensions=dimensions, mismatches=mismatches)
    assert cache.status == "dim_mismatch"
    assert announcements.get_announcements()[0]["code"] == "embedding_dim_mismatch"


@pytest.mark.parametrize("failure,status", [(TimeoutError(), "unavailable"), (ValueError(), "unavailable")])
async def test_failure_isolation_and_cancel_propagation(monkeypatch, failure, status):
    async def fail(_texts):
        raise failure

    monkeypatch.setattr(ai_ports, "is_embedding_enabled", lambda: True)
    monkeypatch.setattr(ai_ports, "embed_texts", fail)
    args = {"messages": [message()], "policy": SessionContextPolicy(), "meta": {}, "eligible": True,
                "has_recent": False, "dimensions": {}, "stored_dimensions": set(), "owner": object(), "active": lambda: True}
    cache = await prepare_embeddings(**args)
    assert cache.status == status
    failure = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await prepare_embeddings(**args)


async def test_inactive_handle_cannot_install_dimension_or_announcement(monkeypatch):
    dimensions = {}
    cache, _ = await embed([message()], monkeypatch, stored={3}, dimensions=dimensions, active=lambda: False)
    assert not cache.vectors and dimensions == {}
    assert announcements.get_announcements() == []
