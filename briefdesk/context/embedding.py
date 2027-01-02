"""共享单条正文预嵌入；锁外请求，失效句柄不得安装结果。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping

from briefdesk import ai_ports, announcements, telemetry
from briefdesk.context.recall import extract_mentions, personal_mentions
from briefdesk.context.types import (
    MSG_CONTENT_TEMPLATE_V1,
    BatchEmbeddingCache,
    EmbeddingKey,
    MessageContextMeta,
    MessageKey,
    SessionContextPolicy,
    content_hash,
    valid_vector,
)
from briefdesk.masking import PLACEHOLDER_ONLY_RE
from briefdesk.types import InternalMessage

logger = logging.getLogger(__name__)
PREEMBED_TIMEOUT_SECONDS = 5.0


async def prepare_embeddings(
    messages: list[InternalMessage], policy: SessionContextPolicy,
    meta: Mapping[MessageKey, MessageContextMeta], *, eligible: bool,
    has_recent: bool, dimensions: dict[tuple[str, str], int],
    stored_dimensions: set[int], owner: object, active: Callable[[], bool],
    mismatches: set[tuple[str, str]] | None = None,
) -> BatchEmbeddingCache:
    if not active():
        return BatchEmbeddingCache()
    if not eligible or policy.group_kind == "announcement" or not ai_ports.is_embedding_enabled():
        return BatchEmbeddingCache(status="disabled")
    texts = []
    earlier = has_recent
    for msg in sorted(messages, key=lambda m: (m.timestamp, m.msg_id)):
        text = msg.content
        m = meta.get((msg.source, msg.msg_id))
        if (text.strip() and not PLACEHOLDER_ONLY_RE.match(text)
                and (len("".join(text.split())) >= 5 or (m and m.reply_to_msg_id)
                     or personal_mentions(extract_mentions(text)) or earlier)):
            texts.append(text)
        if msg.timestamp > 0:
            earlier = True
    texts = list(dict.fromkeys(texts))
    if not texts:
        return BatchEmbeddingCache()
    model = ai_ports.embed_model_name()
    key = (model, MSG_CONTENT_TEMPLATE_V1)
    if mismatches is not None and key in mismatches:
        return BatchEmbeddingCache(status="dim_mismatch")
    try:
        vectors = await asyncio.wait_for(
            ai_ports.embed_texts(texts), timeout=PREEMBED_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 — 旁路失败不得改变分类终态
        if active():
            telemetry.record("context.embedding.unavailable")
            logger.warning("关联预嵌入不可用：%s", type(exc).__name__)
        return BatchEmbeddingCache(status="unavailable")
    if not active():
        return BatchEmbeddingCache()
    if mismatches is not None and key in mismatches:
        return BatchEmbeddingCache(status="dim_mismatch")
    try:
        valid = len(vectors) == len(texts) and all(valid_vector(v) for v in vectors)
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        telemetry.record("context.embedding.invalid_vector")
        return BatchEmbeddingCache(status="invalid_vector")
    dims = {len(v) for v in vectors}
    expected = dimensions.get(key)
    if expected is None and len(stored_dimensions) == 1:
        expected = next(iter(stored_dimensions))
        dimensions[key] = expected
    if (len(dims) != 1 or len(stored_dimensions) > 1
            or expected is not None and dims != {expected}):
        if mismatches is not None:
            mismatches.add(key)
        telemetry.record("context.embedding.dim_mismatch")
        await announcements.announce_reason(
            "embedding_dim_mismatch", owner, "warning",
            "嵌入维度不一致：群聊关联已降级为规则观察，请人工迁移向量并重启。",
        )
        return BatchEmbeddingCache(status="dim_mismatch")
    dimensions.setdefault(key, next(iter(dims)))
    return BatchEmbeddingCache({
        EmbeddingKey(content_hash(text), model, len(vector)): tuple(vector)
        for text, vector in zip(texts, vectors)
    }, "ok")
