"""基准运行编排 — 用例装载 + 与生产同引擎执行 + 结果 payload。

用例来源：
- 文件数据集（CLI / 示例）：schema.load_dataset_file + parse_cases；
- 网页导出用例（Web）：cases/<feature>.fromweb.json，load_web_cases 加载。

执行与生产同引擎路径：classify_batch / DedupEngine.check_dedup /
judge_merge / summarize_title，经 briefdesk.ai_ports 端口调用真实供应商；
运行环境由**调用方**负责：runner 子进程经 providers.prepare_scratch 备好自己的
scratch 库与 AI 端口；CLI 手工运行同样自建临时库（见 cli.run_benchmark）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from briefdesk import ai_ports, ai_roles, telemetry
from briefdesk.ai_roles import provider_label
from briefdesk.attach_judge import compute_pair_meta, judge_attach
from briefdesk.config import config
from briefdesk.db import ItemText, delete_items, get_item_texts_by_ids, insert_item
from briefdesk.plugins.benchmark.metrics import (
    AttachCaseEval,
    BinaryCaseEval,
    ClassifyCaseEval,
    TitleCaseEval,
    aggregate_attach,
    aggregate_binary,
    aggregate_classify,
    aggregate_dedup,
    aggregate_title,
    evaluate_classify_case,
    title_char_similarity,
)
from briefdesk.plugins.benchmark.schema import (
    AttachCase,
    BaseCase,
    CategoryDef,
    ClassifyCase,
    DatasetFile,
    DedupCase,
    MergeCase,
    MessageIn,
    TitleCase,
    card_fields,
    conflicting_dedup_case_ids,
    load_dataset_file,
    parse_cases,
    shared_dedup_item_keys,
)
from briefdesk.plugins.classify.engine import classify_batch
from briefdesk.plugins.dedup.engine import (
    CachedItem,
    DedupEngine,
    _embedding_text,
    build_item_input,
)
from briefdesk.plugins.merge.engine import judge_merge, summarize_title
from briefdesk.temporal import rules_zh
from briefdesk.types import ClassifyResult

logger = logging.getLogger(__name__)

FROMWEB_SOURCE_LABEL = "cases/*.fromweb.json"  # 网页导出用例的 dataset 标识（报告/JSON 溯源）

# 基准判官调用的遥测源维度**恒为这个值**，不用例自带 source：网页导出的用例会
# 保留导出时那条卡片的真实源（weflow/qqflow），拿它当维度会让基准的调用次数与
# 耗时混进生产桶——「基准流量单独成桶」就落空了，而基准正是要反复跑、批量跑的那一侧。
_TELEMETRY_SOURCE = "bench"


def _egress_summary(baseline: dict[str, int]) -> dict[str, Any]:
    """出境观测摘要（脱敏）：只落汇总数字与可用性状态位。

    各桶逐键减去运行开始时的基线，避免历史调用混进本轮报告；不清空共享遥测。
    `sdk_retry_observed` 表示本轮**至少一次** create 的重试观测完整可用（既有语义，
    不改为「全部观测完成」）：为 false 时重试次数未知——遥测关闭、钩子没挂上、
    头不可读或每次读到头时计数都失败，都会落到这个状态，消费方不得把总数读成零。
    它为 true 只说明「观测链路至少转通过一次」，不保证每个 create 都完整。

    观测完备性由 `observed_total` 单独表达：它与 `attempt_total` 同为「按显式
    create 计数」，`observed_total >= attempt_total` 才说明全部发送的重试情况
    都已观测；否则 `sdk_retry_total` 只是已观测部分，可能偏小。摘要同时拆出
    本地/远端发送合计——只落汇总数字，不带端点、密钥或身份值。
    """
    counters = telemetry.snapshot().get("counters") or {}
    remote_attempts = sum(
        value - baseline.get(key, 0)
        for key, value in counters.items()
        if key.startswith("ai.egress.remote_attempt.")
    )
    local_attempts = sum(
        value - baseline.get(key, 0)
        for key, value in counters.items()
        if key.startswith("ai.local.attempt.")
    )
    retries = sum(
        value - baseline.get(key, 0)
        for key, value in counters.items()
        if key.startswith(("ai.egress.sdk_retry.", "ai.local.sdk_retry."))
    )
    observed = sum(
        value - baseline.get(key, 0)
        for key, value in counters.items()
        if key.startswith(("ai.egress.retry_observed.", "ai.local.retry_observed."))
    )
    return {
        "attempt_total": remote_attempts + local_attempts,
        "remote_attempt_total": remote_attempts,
        "local_attempt_total": local_attempts,
        "sdk_retry_total": retries,
        "sdk_retry_observed": observed > 0,
        "observed_total": observed,
    }


# 基准替身的角色回执计数前缀：只证明「role 真的传到了替身」，不是出境尝试。
# 替身没有网络请求，把它记进 ai.egress.* 会让「stub 零出境」的对照假绿。
_STUB_ROLE_PREFIX = "benchmark.stub.chat."


def _ai_error_total(baseline: dict[str, int]) -> int:
    """本轮 AI 端口错误合计（端口层 `*.error` 桶，逐键减去运行开始基线）。

    用来证明「替身零出境」的看板不是只看一个空数字：同一条观测链路上若有真实
    发送失败，错误桶必须非零；替身路径的错误桶应保持为零。
    """
    counters = telemetry.snapshot().get("counters") or {}
    total = 0
    for key, value in counters.items():
        metric = key.split("|", 1)[0]
        if not metric.endswith(".error"):
            continue
        delta = value - baseline.get(key, 0)
        if delta > 0:
            total += delta
    return total


def _stub_role_counts(baseline: dict[str, int]) -> dict[str, int]:
    """本轮替身收到的角色回执（逐角色减去运行开始基线，避免历史调用混入）。

    遥测计数器键形如 `指标|源`（替身不设源维度 → 空源），因此角色名取竖线前的
    部分；保留 `|` 会得到 `judge|` 这种看起来像别的角色的键。
    """
    counters = telemetry.snapshot().get("counters") or {}
    counts: dict[str, int] = {}
    for key, value in counters.items():
        if not key.startswith(_STUB_ROLE_PREFIX):
            continue
        role = key[len(_STUB_ROLE_PREFIX) :].split("|", 1)[0]
        if not role:
            continue
        delta = value - baseline.get(key, 0)
        if delta > 0:
            counts[role] = counts.get(role, 0) + delta
    return counts


def benchmark_config_snapshot() -> dict[str, Any]:
    """返回不含密钥和 API 地址的实验配置快照。"""
    return {
        "max_concurrency": config.ai_max_concurrency,
        "reasoning_effort": config.ai_reasoning_effort,
        "json_mode": config.ai_json_mode,
        "max_classify_tokens": config.max_classify_tokens,
        "vision_enabled": config.ai_vision_enabled,
        "vision_max_images": config.ai_vision_max_images,
        "embedding_enabled": bool(config.embed_api_base),
        "embedding_model": config.embed_model,
        "embedding_batch_size": config.embed_batch_size,
        # 供应商归类（脱敏）：与 embedding_enabled 布尔并排看，才能区分
        # 「本机 bge-m3」与「云端嵌入服务」——两者同名模型、不同判重表现
        "chat_provider": provider_label(config.ai_api_base),
        "embed_provider": provider_label(config.embed_api_base),
        "dedup_similarity_threshold": config.dedup_similarity_threshold,
        "dedup_embed_threshold": config.dedup_embed_threshold,
        "dedup_embed_top_k": config.dedup_embed_top_k,
        "dedup_embed_fallback_threshold": config.dedup_embed_fallback_threshold,
        "dedup_strong_threshold": config.dedup_strong_threshold,
        "merge_prefilter_threshold": config.merge_prefilter_threshold,
        # 隐私与观测状态位：报告消费方按它们判断出境读数可信度——遥测关闭时
        # 计数为空表示未知，不是零；SDK 重试钩子不可用时重试值同样未知。
        "pseudonymize_names": config.ai_pseudonymize_names or "auto",
        "telemetry_enabled": telemetry._enabled(),
    }


# ── 用例运行器 ──


@dataclasses.dataclass(frozen=True)
class CaseProgress:
    """单条用例完成事件（评估进度回调负载）。

    done 含失败用例；调用方可按 done % N 节流输出（CLI 每 5 条一行）。
    """

    feature: str
    done: int
    total: int
    failed: int
    case_id: str | None = None


class _ProbeDedupEngine(DedupEngine):
    """基准判重探针：把缓存可见集合收窄到本用例，并记录实际判定通道。

    三件事都由探针做，不改生产语义：

    - **作用域**（`_load_cache_rows`）：每例新建引擎、但库是共享的 scratch 库，
      默认接缝加载**全部历史行**——含此前所有用例插入的 items。实测一轮真实
      基准：116 个进入 AI 的用例里只有 18 例命中自己的 item，其余 98 例命中
      别人的卡片，外来候选直接贡献 14 例错判。这不是"多测了一点"，是在测另
      一件事。
    - **AI 调用计数**（`_ask_ai`）：`ai_calls == 0` 表示候选门直接跳过判定。
    - **通道与余弦健康度**（`_exact_shortcut` / `_select_candidates`）：配置写了
      `EMBED_API_BASE` 不代表这轮真走了余弦——基准历史上从不传 `q_emb`，整轮
      都在重叠通道上跑，报告却显示"嵌入开启"。只有逐例记下实际通道，这类测量
      链路缺陷才自证得了。

    覆写私有方法是**刻意**取舍：通道信息只在候选选取那一刻存在，抬成生产 API
    （`DedupResult.channel`）会牵动 types 契约与五个判定出口——为一个观测需求
    改动判定链路更不值。本类已有 `_ask_ai` 覆写先例。
    """

    def __init__(self, item_ids: list[str] | None = None) -> None:
        super().__init__()
        self.ai_calls = 0
        self.channel = ""
        self.cosine_ran = False
        self._scope_ids = list(item_ids or [])

    async def _ask_ai(self, a: CachedItem, b_title: str, b_quote: str) -> bool | None:
        self.ai_calls += 1
        return await super()._ask_ai(a, b_title, b_quote)

    async def _load_cache_rows(self) -> list[ItemText]:
        """只取本用例的 items（未给作用域时回退生产的全量取数）。"""
        if not self._scope_ids:
            return await super()._load_cache_rows()
        return await get_item_texts_by_ids(self._scope_ids)

    def _exact_shortcut(
        self,
        image_urls: list[str] | None,
        source: str,
        source_quote: str,
        *,
        allow_image_shortcut: bool | None = None,
    ) -> tuple[CachedItem, str] | None:
        hit = super()._exact_shortcut(
            image_urls,
            source,
            source_quote,
            allow_image_shortcut=allow_image_shortcut,
        )
        if hit is not None:
            self.channel = "exact"
        return hit

    def _select_candidates(
        self, title: str, q_emb: list[float] | None
    ) -> tuple[list[tuple[CachedItem, float]], str, bool]:
        candidates, metric, cosine_ran = super()._select_candidates(title, q_emb)
        self.cosine_ran = cosine_ran
        # 零候选时不能用 metric 反推通道：生产在「余弦零候选 → 重叠兜底命中」
        # 那一支会把 metric 改写回 overlap，"余弦其实跑过"的事实就丢了（同一
        # 陷阱见 _select_candidates 里公告撤销判据的注释）。
        if candidates:
            self.channel = metric
        elif cosine_ran:
            self.channel = "cosine_no_candidate"
        else:
            self.channel = "none"
        return candidates, metric, cosine_ran


async def _run_classify(case: ClassifyCase) -> ClassifyCaseEval:
    messages = [m.to_internal() for m in case.messages]
    outcome = await classify_batch(messages)
    return evaluate_classify_case(case, outcome)


async def _run_dedup(case: DedupCase, *, recycle: bool = True) -> BinaryCaseEval:
    # 与真实管道同路径：items 先作为"已有卡片"入库（dedup 缓存预热从库加载），
    # 再对 query 做候选预筛 + AI 判重。类别对判重无影响，统一用默认值。
    item_ids: list[str] = []
    try:
        # 插入也在 try 内：中途抛异常时已插入的行照样要回收——异常由 _guarded 收成
        # error 用例、不向上冒泡，这一步不删就会一路留到整轮结束
        for item in case.items:
            msg = item.to_internal()
            title, _content = card_fields(item)
            item_ids.append(
                await insert_item(
                    build_item_input(
                        msg, ClassifyResult(msg_index=0, category="活动通知"), title
                    )
                )
            )
        engine = _ProbeDedupEngine(item_ids)
        # 预热是拿到 q_emb 的前提，不是性能优化：preembed_batch 首行判
        # _embed_cache_ok，缓存未加载时它恒返回 None——省掉这一步，基准会在
        # 「配置了嵌入、实际全程走字符重叠」的假象下跑完整轮（正是那个历史缺陷
        # 的另一半）。生产不需显式预热，因为 dedup 插件 setup 已在服务启动前做过。
        await engine.ensure_cache()
        q_title, q_content = card_fields(case.query)
        # 与生产 before_run 同口径：锁外批量预嵌，未启用/失败回退重叠通道。绝不
        # 在 check_dedup 内补嵌入——存储锁内禁远程嵌入是生产约束，不为基准放宽。
        embeddings = await engine.preembed_batch([(q_title, q_content)])
        q_emb = embeddings[0] if embeddings else None
        result = await engine.check_dedup(
            q_title,
            source_group=case.query.group_name or "bench",
            q_emb=q_emb,
            source_quote=q_content,
            image_urls=list(case.query.image_urls) or None,
            source=case.query.source,
        )
        return BinaryCaseEval(
            case_id=case.id,
            predicted=result.is_duplicate,
            expected=case.expected.same,
            skipped=engine.ai_calls == 0,
            channel=engine.channel,
            cosine_ran=engine.cosine_ran,
        )
    finally:
        # 回收只为控制 scratch 库体积：不回收则每例 ensure_cache 都要把全表向量
        # 读一遍（load_embeddings 没有按 id 过滤的入口），用例越多越慢。
        # 但**共享卡片时一律不删**——两条用例的 items 用同一 (source, msg_id) 时
        # insert_item 的冲突分支会让两边拿到同一个行 id，谁先跑完谁删，另一条还
        # 没判的用例就取到空缓存、静默判成「无候选」：作用域没错，是被别人拆了台。
        # 调用方按数据集算出 recycle（见 _run_feature），键全唯一才回收。
        # 删在 finally：异常用例也不能把残行留给下一例。
        if recycle:
            await delete_items(item_ids)


async def _run_merge(case: MergeCase) -> BinaryCaseEval:
    head_title, head_content = card_fields(case.head)
    tail_title, tail_content = card_fields(case.tail)
    # 余弦预筛门与生产同口径：嵌入启用时对两侧判官输入文本嵌入后算余弦
    # （生产走去重缓存向量，同一 `_embedding_text` 产出），低于阈值的用例
    # 直接判不合并、不经 AI——预筛是判定行为的一部分，跳过的用例按
    # predicted=False 计入混淆矩阵（预筛漏真合并会打低 F1，硬门如实反映）；
    # skipped 仅作提示计数。嵌入未启用/失败 → 预筛跳过，全部用例走判官
    # （与生产「向量缺失不预筛」同语义）。
    if config.merge_prefilter_threshold >= 0 and ai_ports.is_embedding_enabled():
        vectors: list[list[float]] | None = None
        try:
            vectors = await ai_ports.embed_texts(
                [
                    _embedding_text(head_title, head_content),
                    _embedding_text(tail_title, tail_content),
                ]
            )
        except Exception:
            # 预筛失败仍按生产口径回退到判官，但**错误本身要进报告错误合计**：
            # 只吞异常会让「嵌入服务挂了、判官照常回」的报告显示零错误，读者
            # 据此以为该轮观测链路健康。错误桶与发送尝试同属观测摘要。
            telemetry.record("benchmark.merge.prefilter_embed.error")
            logger.debug("merge 基准预筛嵌入失败，本用例跳过预筛", exc_info=True)
        if vectors is not None and len(vectors) == 2:
            # 余弦计算与生产 `_candidate_cosine` 同口径地容错：坏向量（维度
            # 不一致、含非数值）会让 cosine_similarity 抛异常。生产路径此时
            # 降级为「不预筛、照常调判官」，基准必须镜像同一行为——否则供应
            # 商返回异常向量时整个 merge benchmark 中止，而这恰恰是最需要
            # 对照数据的情形（回归见 tests/test_benchmark_prefilter.py）。
            try:
                cos = ai_ports.cosine_similarity(vectors[0], vectors[1])
            except Exception:
                logger.debug("merge 基准预筛余弦计算失败，本用例跳过预筛", exc_info=True)
            else:
                if cos < config.merge_prefilter_threshold:
                    telemetry.record("merge.prefilter_skip")
                    return BinaryCaseEval(
                        case_id=case.id,
                        predicted=False,
                        expected=case.expected.merge,
                        skipped=True,
                    )
    derived_same, derived_delta = compute_pair_meta(
        case.head.sender_id,
        case.head.sender_name,
        case.head.timestamp,
        case.tail.sender_id,
        case.tail.sender_name,
        case.tail.timestamp,
    )
    same_sender = (
        case.same_sender if case.same_sender is not None else derived_same
    )
    delta_seconds = (
        case.delta_seconds if case.delta_seconds is not None else derived_delta
    )
    merged = await judge_merge(
        head_title,
        head_content,
        tail_title,
        tail_content,
        same_sender=same_sender,
        delta_seconds=delta_seconds,
        # 基准流量单独成桶：用例可能带着导出时的真实源，恒记 bench 才不与生产混
        source=_TELEMETRY_SOURCE,
    )
    if merged is None:
        return BinaryCaseEval(
            case_id=case.id,
            predicted=False,
            expected=case.expected.merge,
            error="合并判官失败（无判定结论）",
        )
    return BinaryCaseEval(
        case_id=case.id,
        predicted=merged,
        expected=case.expected.merge,
    )


async def _run_title(case: TitleCase) -> TitleCaseEval:
    title, _desc = card_fields(case.message)
    old_title = case.old_title or title
    key_info = case.key_info or case.message.key_info
    output = await summarize_title(
        old_title,
        key_info,
        case.message.content,
        source=_TELEMETRY_SOURCE,
    )
    return TitleCaseEval(
        case_id=case.id,
        output=output,
        expected_title=case.expected.title,
        expected_keywords=case.expected.keywords or [],
        char_similarity=title_char_similarity(output, case.expected.title),
    )


def _bigram_jaccard(a: str, b: str) -> float:
    a_clean = a.replace(" ", "").strip()
    b_clean = b.replace(" ", "").strip()
    if not a_clean or not b_clean:
        return 0.0
    if len(a_clean) < 2 or len(b_clean) < 2:
        sa, sb = set(a_clean), set(b_clean)
        return len(sa & sb) / len(sa | sb)
    ga = {a_clean[i : i + 2] for i in range(len(a_clean) - 1)}
    gb = {b_clean[i : i + 2] for i in range(len(b_clean) - 1)}
    return len(ga & gb) / len(ga | gb) if (ga or gb) else 0.0


def _retrieve_attach_candidates(
    candidate: MessageIn, pool: list[MessageIn], *, top_k: int = 3
) -> list[tuple[str, str]]:
    """Layer 1 确定性规则基线检索器（严格只检索传入 pool，绝不修补缺失头卡）。"""
    cand_src = (candidate.source or "").strip()
    cand_sid = (candidate.session_id or "").strip()
    reply_id = (candidate.reply_to_msg_id or "").strip()
    cand_text = candidate.content or ""
    scored: list[tuple[float, int, tuple[str, str]]] = []
    for idx, card in enumerate(pool):
        card_src = (card.source or "").strip()
        card_sid = (card.session_id or "").strip()
        if cand_src and card_src and cand_src != card_src:
            continue
        if cand_sid and card_sid and cand_sid != card_sid:
            continue
        score = 0.0
        if reply_id and reply_id == card.msg_id:
            score += 10.0
        same_sender, delta = compute_pair_meta(
            card.sender_id,
            card.sender_name,
            card.timestamp,
            candidate.sender_id,
            candidate.sender_name,
            candidate.timestamp,
        )
        # 仅对不晚于 candidate 的历史头卡给予时间邻近加分，避免未来时间戳卡片错获高分
        is_future_card = (
            card.timestamp > 0
            and candidate.timestamp > 0
            and card.timestamp > candidate.timestamp
        )
        if not is_future_card and same_sender is True and (delta is None or delta <= 3600):
            decay = 1.0 if delta is None else max(0.1, 1.0 - delta / 3600.0)
            score += 2.0 * decay
        card_title, card_content = card_fields(card)
        overlap = _bigram_jaccard(f"{card_title} {card_content}", cand_text)
        score += overlap
        if score > 0.0:
            scored.append((score, -idx, (card.source, card.msg_id)))
    scored.sort(reverse=True)
    out: list[tuple[str, str]] = []
    for _score, _neg_idx, key in scored:
        if key not in out:
            out.append(key)
        if len(out) >= top_k:
            break
    return out


def _append_quote_lines(head_quote: str, cand_text: str) -> str:
    """按行去重追加补充文本（幂等）。"""
    base_lines = [ln for ln in (head_quote or "").splitlines() if ln.strip()]
    seen = set(base_lines)
    for ln in (cand_text or "").splitlines():
        if ln.strip() and ln not in seen:
            base_lines.append(ln)
            seen.add(ln)
    return "\n".join(base_lines)


def _simulate_attach_writeback(
    head: MessageIn, candidate: MessageIn
) -> dict[str, Any]:
    """Layer 3 无副作用模拟写回：去重幂等追加引文、合并图片、调用 rules_zh.parse 仅追加时间。"""
    cand_internal = candidate.to_internal()
    cand_text = cand_internal.content
    once_quote = _append_quote_lines(head.content, cand_text)
    twice_quote = _append_quote_lines(once_quote, cand_text)
    idempotent = once_quote == twice_quote

    merged_images = list(
        dict.fromkeys([*(head.image_urls or []), *(candidate.image_urls or [])])
    )
    old_times: set[tuple[str, str]] = set()
    if head.start:
        old_times.add(("start", head.start))
    if head.end:
        old_times.add(("end", head.end))
    for tp in head.extra_times:
        old_times.add((tp.type, tp.time))

    anchor_epoch = candidate.timestamp if candidate.timestamp > 0 else None
    parsed_times = rules_zh.parse(cand_text, anchor_epoch)
    new_times = {(pt.type, pt.time) for pt in parsed_times}
    merged_times = old_times | new_times

    return {
        "quote": once_quote,
        "idempotent": idempotent,
        "image_urls": merged_images,
        "old_times": old_times,
        "merged_times": merged_times,
        "old_times_preserved": old_times.issubset(merged_times),
    }


async def _run_attach(case: AttachCase) -> AttachCaseEval:
    """执行 attach 三层评测：Layer 1 候选检索 / Layer 2 附着判官 / Layer 3 模拟写回。"""
    # Layer 1：严禁自动将缺失 head 补入 candidate_pool；正例缺池如实记 miss
    ret_pos_tested = False
    ret_pos_hit: bool | None = None
    ret_dec_tested = False
    ret_dec_hit: bool | None = None
    if case.candidate_pool:
        expected_recalled = (
            case.expected.expected_candidate_recalled
            if case.expected.expected_candidate_recalled is not None
            else case.expected.attach
        )
        top_k_keys = _retrieve_attach_candidates(case.candidate, case.candidate_pool)
        recalled = (case.head.source, case.head.msg_id) in top_k_keys
        ret_dec_tested = True
        ret_dec_hit = recalled == expected_recalled
        if expected_recalled:
            ret_pos_tested = True
            ret_pos_hit = recalled

    # Layer 2：附着二元判官（未知返回记 error，绝不伪装 False）
    head_title, head_desc = card_fields(case.head)
    same_sender, delta_seconds = compute_pair_meta(
        case.head.sender_id,
        case.head.sender_name,
        case.head.timestamp,
        case.candidate.sender_id,
        case.candidate.sender_name,
        case.candidate.timestamp,
    )
    is_reply = case.is_reply_to_head or (
        bool(case.candidate.reply_to_msg_id)
        and case.candidate.reply_to_msg_id == case.head.msg_id
    )
    ev = AttachCaseEval(
        case_id=case.id, predicted=None, expected=case.expected.attach,
        retrieval_positive_tested=ret_pos_tested, retrieval_positive_hit=ret_pos_hit,
        retrieval_decision_tested=ret_dec_tested, retrieval_decision_hit=ret_dec_hit,
    )
    try:
        attached = await judge_attach(
            head_title, head_desc, case.candidate.content,
            same_sender=same_sender, delta_seconds=delta_seconds,
            is_reply_to_head=is_reply, source=_TELEMETRY_SOURCE,
        )
    except Exception as exc:  # noqa: BLE001 — 保留已完成的检索层
        ev.judgment_error = f"附着判官失败：{type(exc).__name__}: {exc}"
        ev.error = ev.judgment_error
        return ev
    if attached is None:
        ev.judgment_error = "附着判官失败（无判定结论）"
        ev.error = ev.judgment_error
        return ev
    ev.predicted = attached

    # Layer 3：模拟写回正确性（幂等 + 旧时间保留 + 预期引文/新增时间点命中）
    if attached and (
        case.expected.attach
        or bool(case.expected.expected_append_quote.strip())
        or bool(case.expected.expected_times)
    ):
        ev.writeback_tested = True
        try:
            wb = _simulate_attach_writeback(case.head, case.candidate)
            ok = bool(wb["idempotent"]) and bool(wb["old_times_preserved"])
            if case.expected.expected_append_quote.strip():
                ok = ok and (case.expected.expected_append_quote.strip() in wb["quote"])
            if case.expected.expected_times:
                exp_set = {(tp.type, tp.time) for tp in case.expected.expected_times}
                ok = ok and exp_set.issubset(wb["merged_times"])
            ev.writeback_ok = ok
        except Exception as exc:  # noqa: BLE001 — 判定与检索结果独立于写回失败
            ev.writeback_error = f"附着写回失败：{type(exc).__name__}: {exc}"
            ev.error = ev.writeback_error
    return ev


_RUNNERS: dict[str, Any] = {
    "classify": _run_classify,
    "dedup": _run_dedup,
    "merge": _run_merge,
    "attach": _run_attach,
    "title": _run_title,
}


def _error_eval(feature: str, case: BaseCase, err: Exception) -> Any:
    """用例运行失败时的占位评估记录（不拖垮整轮基准）。"""
    message = f"{type(err).__name__}: {err}"
    if feature == "classify":
        assert isinstance(case, ClassifyCase)
        return ClassifyCaseEval(
            case_id=case.id, messages_total=len(case.messages), error=message
        )
    if feature == "title":
        assert isinstance(case, TitleCase)
        return TitleCaseEval(case_id=case.id, error=message)
    if feature == "attach":
        assert isinstance(case, AttachCase)
        return AttachCaseEval(
            case_id=case.id,
            predicted=None,
            expected=case.expected.attach,
            error=message,
        )
    assert isinstance(case, (DedupCase, MergeCase))
    return BinaryCaseEval(
        case_id=case.id, predicted=False, expected=False, error=message
    )


async def _run_feature(
    feature: str,
    cases: list[BaseCase],
    concurrency: int,
    progress: Callable[[CaseProgress], None] | None = None,
) -> list[Any]:
    sem = asyncio.Semaphore(max(1, concurrency))
    total = len(cases)
    done = 0
    failed = 0

    runner: Any = _RUNNERS[feature]
    if feature == "dedup":
        # 回收策略按**整批**用例算，不能按单条：共享卡片的危害发生在两条用例之间
        # （先跑完的那条删掉两边共用的行），单条用例看不出自己是不是共享方。
        recycle = not shared_dedup_item_keys(cases)
        if not recycle:
            logger.info(
                "dedup 用例跨例共享历史卡片，本轮不回收 scratch 行"
                "（避免先跑完的用例把共用卡片删掉、让后跑的用例取到空缓存）"
            )
        runner = functools.partial(runner, recycle=recycle)

    async def _guarded(worker: Any, case: BaseCase) -> Any:
        nonlocal done, failed
        async with sem:
            try:
                ev = await worker(case)
            except Exception as e:  # noqa: BLE001 — 单条失败不拖垮整轮
                logger.warning("用例 %s 运行失败: %s", case.id, e)
                ev = _error_eval(feature, case, e)
            if ev.error is not None:
                failed += 1
        # 计数与回调间无 await 点，事件循环内原子，done 严格递增
        done += 1
        if progress is not None:
            progress(
                CaseProgress(
                    feature=feature, done=done, total=total, failed=failed, case_id=case.id
                )
            )
        return ev

    return await asyncio.gather(*[_guarded(runner, c) for c in cases])


def _aggregate(feature: str, evals: list[Any]) -> dict[str, Any]:
    """按功能聚合。返回类型放宽：classify 的 summary 含嵌套的 by_mode 表。"""
    if feature == "classify":
        return aggregate_classify(evals)  # type: ignore[arg-type]
    if feature == "title":
        return aggregate_title(evals)  # type: ignore[arg-type]
    if feature == "dedup":
        # dedup 走自己的聚合：除二元指标外还要通道分布与 AI 调用成本。与 merge
        # 分开的另一个理由是 merge 的摘要不该长出一堆恒为 0 的 channel_* 键。
        return aggregate_dedup(evals)  # type: ignore[arg-type]
    if feature == "attach":
        return aggregate_attach(evals)  # type: ignore[arg-type]
    return aggregate_binary(evals)  # type: ignore[arg-type]


# ── 用例装载 ──


def load_file_cases(path: str | Path) -> list[BaseCase]:
    """从文件数据集加载并校验用例（顶层结构 + 逐条 schema）。"""
    dataset = load_dataset_file(path)
    return parse_cases(dataset)


def load_file_dataset(path: str | Path) -> DatasetFile:
    """加载文件数据集顶层结构（含 categories 声明，供类别覆盖）。"""
    return load_dataset_file(path)


async def load_web_cases(
    feature: str, cases_dir: str | Path | None = None
) -> list[BaseCase]:
    """从 cases/<feature>.fromweb.json（网页导出）加载某功能全部用例。

    逐条校验，非法项跳过并告警；文件缺失/不可读返回空列表（见 store.list_fromweb）。
    cases_dir 覆盖包内默认目录，见 store.fromweb_path。
    """
    from briefdesk.plugins.benchmark import store as bench_store

    raw_cases = await bench_store.list_fromweb(
        feature, None if cases_dir is None else Path(cases_dir)
    )
    cases, errors = bench_store.parse_cases_with_errors(feature, raw_cases)
    for err in errors:
        logger.warning("网页导出用例跳过: %s", err)
    # 同键不同卡的 items 会让判重的缓存作用域指向别人的卡片。文件数据集在
    # parse_cases 里整批拒绝（用户可改文件重跑）；网页导出是逐条容错路径，整轮
    # 失败不是这里该有的行为，但"只打 WARNING 然后照跑"更糟——冲突例的 channel
    # 照样正常记 overlap/cosine，报告看不出这条结果是错的。两侧期望在这种数据下
    # 都不可信，故把双方都剔出本轮：用例数明显减少 + WARNING 点名 id，比留一批
    # 看起来正常、实际错判的结果诚实。
    conflicts = conflicting_dedup_case_ids(cases)
    if conflicts:
        ids = sorted(conflicts)
        logger.warning(
            "网页导出判重用例存在同键不同卡（items 唯一键 (source, msg_id) 撞车），"
            "剔除 %d 条不参与本轮: %s",
            len(ids),
            ", ".join(ids),
        )
        cases = [c for c in cases if c.id not in conflicts]
    return cases


# ── 运行主入口 ──


async def run_benchmark_cases(
    cases_by_feature: dict[str, list[BaseCase]],
    category_defs: list[CategoryDef] | None = None,
    *,
    concurrency: int = 1,
    dataset_label: str | dict[str, str] = FROMWEB_SOURCE_LABEL,
    progress: Callable[[CaseProgress], None] | None = None,
    run_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    """在基准环境内运行指定功能用例。

    返回 (payload, evals_by_feature)：payload 与 JSON/HTML 报告同构
    （case 明细为 dict）；evals 为逐用例评估对象（CLI 终端渲染用）。
    dataset_label 标识用例来源（Web 运行为 cases/*.fromweb.json；
    CLI 传各数据集文件路径），写入报告供溯源。
    progress（可选）：每条用例 settle 后回调一次（成功/失败都算），
    CLI 据此输出评估进度；缺省无进度输出。
    run_id：结果标识，缺省落回本地时间戳（父进程给定时以它为准）。
    """
    started = time.monotonic()

    egress_baseline = telemetry.snapshot().get("counters") or {}

    async def _run_all() -> tuple[
        dict[str, dict[str, Any]], dict[str, list[Any]], dict[str, float]
    ]:
        # summary 值类型放宽到 Any：classify 的 summary 里带嵌套的 by_mode 表
        summaries: dict[str, dict[str, Any]] = {}
        evals_by_feature: dict[str, list[Any]] = {}
        elapsed: dict[str, float] = {}
        for feature, cases in cases_by_feature.items():
            if not cases:
                continue
            f_start = time.monotonic()
            evals = await _run_feature(feature, cases, concurrency, progress=progress)
            elapsed[feature] = round(time.monotonic() - f_start, 3)
            summaries[feature] = _aggregate(feature, evals)
            evals_by_feature[feature] = evals
        return summaries, evals_by_feature, elapsed

    summaries, evals_by_feature, elapsed = await _run_all()
    payload = _build_payload(
        summaries,
        evals_by_feature,
        concurrency,
        dataset_label,
        elapsed=elapsed,
        total_elapsed=round(time.monotonic() - started, 3),
        run_id=run_id,
        egress_baseline=egress_baseline,
    )
    return payload, evals_by_feature


def _build_payload(
    summaries: dict[str, dict[str, Any]],
    evals_by_feature: dict[str, list[Any]],
    concurrency: int,
    dataset_label: str | dict[str, str] = FROMWEB_SOURCE_LABEL,
    *,
    elapsed: dict[str, float] | None = None,
    total_elapsed: float | None = None,
    run_id: str | None = None,
    egress_baseline: dict[str, int] | None = None,
) -> dict[str, Any]:
    """结果 payload（run_id/模型信息/配置快照/逐功能明细/测试用时）。

    elapsed_sec 为墙钟耗时（秒）：顶层 = 整轮总用时；features[f] 内 =
    该功能用例执行用时（不含聚合）。
    """

    def _label(feature: str) -> str:
        if isinstance(dataset_label, dict):
            return dataset_label.get(feature) or FROMWEB_SOURCE_LABEL
        return dataset_label

    return {
        # run_id 由调用方给定时以它为准（父进程生成 → POST 响应、目录名与报告三处同源）；
        # 缺省（手工/独立运行）才落回本地时间戳。
        "run_id": run_id or time.strftime("%Y%m%d-%H%M%S"),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": config.ai_model,
        # 推理强度与模型、端点同级记录：同一模型在不同强度下的结果不可互比，
        # 报告必须自带这一项，否则事后无法判断某次运行到底发了什么参数
        "reasoning_effort": config.ai_reasoning_effort,
        "config": benchmark_config_snapshot(),
        # 出境观测摘要：只落汇总数字与状态位，不带端点、密钥或身份值。
        # sdk_retry_observed=false 表示「重试值未知」，消费方不得把它读成零。
        "egress_summary": _egress_summary(egress_baseline or {}),
        # 角色通道的脱敏生效快照：只有供应商枚举、模型、JSON/effort、预算与
        # 激活状态；不含 Key/URL/host/port（报告会长期落盘、也可能被贴进 issue）。
        "ai_roles": ai_roles.role_report_snapshot(config),
        # 替身角色回执：stub 模式下证明判官/生成调用真的带上了 role。
        "stub_role_counts": _stub_role_counts(egress_baseline or {}),
        # AI 端口错误合计：与发送尝试同一条观测链路，供「stub 零出境」对照真实
        # 发送失败时查看错误桶是否真的转动（避免只看空计数器造零）。
        "ai_errors": {"total": _ai_error_total(egress_baseline or {})},
        "concurrency": max(1, concurrency),
        "elapsed_sec": total_elapsed,
        "features": {
            f: {
                "dataset": _label(f),
                "elapsed_sec": (elapsed or {}).get(f),
                "summary": summaries.get(f, {}),
                "cases": [dataclasses.asdict(e) for e in evals_by_feature.get(f, [])],
            }
            for f in summaries
        },
    }
