"""基准用例记录器（benchmark StagePlugin 的采集与导出）。

网页「导出当前列表」只能从**卡片最终状态**推导用例：去重命中/合并命中
会把证据（重复卡/被折叠卡）从库里删掉，所以 dedup 的 same=true 只能
看到"去重漏判"的共存对、merge=true 只能看到"未合并"的共存对——真实的
正向判定（判重命中、合并命中）永远观察不到。

本模块随 benchmark 插件注册为**阶段插件**（slot=post_insert，priority=100，附锁外 after_run），
在真实管道处理时点采集 dedup/merge 阶段写入 BatchContext 的判定观察记录
（briefdesk.types 的 DedupCheck/MergeCheck），累积在内存（记录开关默认关闭，
经 /api/benchmark/record 打开），导出时逐功能合并写入
cases/<feature>.fromweb.json（复用 store.export_fromweb 的校验与原子写）。

- 记录的是"判定时点"的事实：dedup 命中的 (query, 命中候选) → same=true；
  候选被判定为不同的 (query, 最高分候选) → same=false；合并判定命中/未命中
  的 (head, tail) 对 → merge=true/false；合并后重拟标题事件 → title 用例
  （期望关键词来自合并后 key_info——分类阶段产物，非标题判官自身输出）；
- 内存上限 _MAX_CASES_PER_FEATURE（超限丢弃并告警，防无界增长）；
- 导出即清空累积器（避免重复导出同一批记录）；导出失败保留记录。

另有一份 per-instance classify 观察落盘（用户数据目录 training/ 下的 JSONL）：
节律导出与手动导出时与用例文件同批追加，只存判定要素、不存完整正文——
训练导出侧按 (source, msg_id) 只读 join raw_messages 取正文，观察文件被复制
去训练环境时少一个全文入口。批次指纹与本次导出的 classify 用例文件用同一
整批口径（多批累积后仍可与评测侧用例互斥对撞）。落盘失败只告警、不连坐
管道（记录留在内存等下个节律重试）；记录开关关闭时不写、不建目录。
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from briefdesk import paths, telemetry
from briefdesk.plugins.benchmark.schema import FEATURES, compute_session_cluster
from briefdesk.plugins.benchmark.store import (
    _split_keywords,
    batch_fingerprint,
    stable_case_id,
)
from briefdesk.types import (
    AttachCheck,
    BatchContext,
    DedupCheck,
    MergeCard,
    MergeCheck,
)

logger = logging.getLogger(__name__)

# 每功能内存上限：记录超限时丢弃并告警（本地应用内存态，防无界增长）
_MAX_CASES_PER_FEATURE = 5000

# classify 观察落盘上限：与用例上限同量级（观察是逐条的，条数天然更多，取
# 同一量级即可防无界增长；超限丢弃并告警一次）。
_MAX_OBSERVATIONS = 5000
_OBSERVATION_FILE_PREFIX = "classify_observations-"
_OBSERVATION_DIR_NAME = "training"
# 观察结局的「确定态」：include/exclude 是判定器的最终结论；uncertain/error
# 是失败/未知（重试可能改判）。幂等去重必须区分两者：同一
# (batch_fingerprint, source, msg_id) 先以 error 落盘、backfill 重试成功后
# 换成 include 时，只按物理键去重会把成功结局永久丢弃（导出侧只能跳过 error
# 行，成功观察再也进不了训练）。导出侧同一语义的常量见
# scripts/export_filter_training.py 的 `_TRAINING_OUTCOME_KEEP`。
_FINAL_OBSERVATION_OUTCOMES = frozenset({"include", "exclude"})

_enabled = False
_cases: dict[str, list[dict[str, Any]]] = {f: [] for f in FEATURES}
# 超限告警的降噪闸门（按功能各记一次）：达上限后每条记录都会命中，
# 每条一行 WARNING 会刷屏，而首条已足够说明"该功能的样本不再增长"。
# 按功能分别记——各功能的上限是独立触发的。
_cap_warned: set[str] = set()
# per-instance classify 观察（有界内存缓冲；落盘后清空，失败保留）。
_observations: list[dict[str, Any]] = []
_observation_cap_warned = False


def reset() -> None:
    """复位记录器（测试隔离用）：关闭记录并清空累积。"""
    global _enabled, _last_scheduled_export, _observation_cap_warned
    _enabled = False
    for f in FEATURES:
        _cases[f] = []
    _cap_warned.clear()
    _observations.clear()
    _observation_cap_warned = False
    _last_scheduled_export = 0.0


def set_enabled(enabled: bool) -> None:
    """开关记录（运行期；累积内容不随开关丢失）。"""
    global _enabled
    _enabled = bool(enabled)


def is_enabled() -> bool:
    return _enabled


def _add(feature: str, case: dict[str, Any]) -> None:
    bucket = _cases[feature]
    if len(bucket) >= _MAX_CASES_PER_FEATURE:
        if feature not in _cap_warned:
            _cap_warned.add(feature)
            logger.warning(
                "基准记录已达上限（%d 条/%s），后续记录不再入库（本告警仅首次）",
                _MAX_CASES_PER_FEATURE,
                feature,
            )
        else:
            logger.debug("基准记录已达上限（%s），丢弃新记录", feature)
        return
    bucket.append(case)


def stats() -> dict[str, Any]:
    """记录状态：开关 + 各功能累积数 + 待落盘观察数。

    `total` 保持旧口径（只计用例累积，等于 `sum(counts.values())`）；待落盘
    观察数用独立字段 `observations` 暴露，避免改变既有调用方的计数契约。
    """
    counts = {f: len(_cases[f]) for f in FEATURES}
    return {
        "enabled": _enabled,
        "counts": counts,
        "total": sum(counts.values()),
        "observations": len(_observations),
    }


def clear() -> int:
    """丢弃全部累积记录（用例 + 观察）；返回丢弃的**用例**条数。

    返回口径保持旧语义（只算用例）；被一并清空的观察数可由清空后的
    `stats()["observations"] == 0` 验证。
    """
    total = sum(len(c) for c in _cases.values())
    for f in FEATURES:
        _cases[f] = []
    _observations.clear()
    return total


# ── 判定观察记录 → 用例主体 ──


def _message_dict(
    *,
    msg_id: str,
    content: str,
    title: str | None,
    key_info: str = "",
    sender_name: str = "",
    sender_id: str = "",
    session_id: str = "",
    group_name: str = "",
    timestamp: int = 0,
    source: str = "",
    image_urls: list[str] | None = None,
    article_url: str = "",
    source_msg_id: str = "",
    member_msg_ids: list[str] | tuple[str, ...] | None = None,
    is_burst: bool = False,
    burst_msg_ids: list[str] | tuple[str, ...] | None = None,
    reply_to_msg_id: str = "",
    reply_quote: str = "",
) -> dict[str, Any]:
    """构造 MessageIn 形状的输入字典（与 InternalMessage 字段对齐 + title/key_info 扩展）。"""
    out: dict[str, Any] = {
        "msg_id": msg_id,
        "content": content,
        "title": title,
        "key_info": key_info,
        "sender_name": sender_name,
        "sender_id": sender_id,
        "session_id": session_id,
        "group_name": group_name,
        "timestamp": timestamp,
        "source": source,
        "image_urls": list(image_urls or []),
        "article_url": article_url,
    }
    if source_msg_id:
        out["source_msg_id"] = source_msg_id
    if member_msg_ids:
        out["member_msg_ids"] = list(dict.fromkeys(str(m) for m in member_msg_ids if m))
    if is_burst:
        out["is_burst"] = True
    if burst_msg_ids:
        out["burst_msg_ids"] = list(dict.fromkeys(str(m) for m in burst_msg_ids if m))
    if reply_to_msg_id:
        out["reply_to_msg_id"] = reply_to_msg_id
    if reply_quote:
        out["reply_quote"] = reply_quote
    return out


def build_dedup_case(check: DedupCheck) -> dict[str, Any] | None:
    """DedupCheck → dedup 用例主体；无实际比较（candidate 为空）返回 None。

    items = 判定时点的对照候选（命中 = 被并入条目；未命中 = 最高分候选），
    query = 被判定的新消息，expected = 判定结论（期望 = 管道判定本身）。
    judgment_known=False（判官票全部失败/无法解析、管道只能保守判不重复）同样
    返回 None：这不是「确定不同」，导出成 `expected.same=false` 会把未知结果
    当成训练负例真值（回归见
    tests/test_benchmark_plugin.py::test_unknown_dedup_judgment_not_exported）。
    """
    if check.candidate is None:
        return None
    if not check.judgment_known:
        telemetry.record("dedup.obs.unknown")
        return None
    cand = check.candidate
    msg = check.msg
    query_members = list(
        dict.fromkeys(
            check.query_member_msg_ids
            if check.query_member_msg_ids
            else ([msg.msg_id] if msg.msg_id else [])
        )
    )
    return {
        "id": stable_case_id("dedup", [cand.item_id, msg.msg_id]),
        "source_kind": "real",
        "note": "由处理记录导出："
        + ("判重命中 → 同一信息" if check.is_duplicate else "候选判定不同 → 不同信息"),
        "items": [
            _message_dict(
                msg_id=cand.item_id,
                content=cand.source_quote or cand.title or "",
                title=cand.title,
                session_id=cand.session_id,
                timestamp=cand.msg_time,
                source=cand.source,
                image_urls=cand.image_urls,
                source_msg_id=cand.source_msg_id,
                member_msg_ids=cand.member_msg_ids,
            )
        ],
        "query": _message_dict(
            msg_id=msg.msg_id,
            content=msg.content,
            title=check.title,
            sender_name=msg.sender_name,
            sender_id=msg.sender_id,
            session_id=msg.session_id,
            group_name=msg.group_name,
            timestamp=msg.timestamp,
            source=msg.source,
            image_urls=msg.image_urls,
            article_url=msg.article_url,
            source_msg_id=msg.msg_id,
            member_msg_ids=query_members,
            is_burst=len(query_members) > 1,
            burst_msg_ids=query_members if len(query_members) > 1 else None,
            reply_to_msg_id=msg.reply_to_msg_id,
            reply_quote=msg.reply_quote,
        ),
        "expected": {"same": check.is_duplicate},
    }


def _merge_card_message(card: MergeCard) -> dict[str, Any]:
    """MergeCard → MessageIn 形状：content 用判官实际看到的完整描述（可复现判定）。"""
    return _message_dict(
        msg_id=card.msg_id,
        content=card.desc,
        title=card.title,
        key_info=card.key_info,
        sender_name=card.sender_name,
        session_id=card.session_id,
        group_name=card.group_name,
        timestamp=card.msg_time,
        source=card.source,
        image_urls=card.image_urls,
        source_msg_id=card.msg_id,
        member_msg_ids=card.member_msg_ids,
        is_burst=len(card.member_msg_ids) > 1,
        burst_msg_ids=card.member_msg_ids if len(card.member_msg_ids) > 1 else None,
    )


def build_merge_case(check: MergeCheck) -> dict[str, Any]:
    """MergeCheck → merge 用例主体（head/tail 顺序与判官调用一致，期望=判定结论）。"""
    out: dict[str, Any] = {
        "id": stable_case_id("merge", [check.head.msg_id, check.tail.msg_id]),
        "source_kind": "real",
        "note": "由处理记录导出："
        + ("合并判定命中 → 同话题片段" if check.same else "合并判定未命中 → 不同话题"),
        "head": _merge_card_message(check.head),
        "tail": _merge_card_message(check.tail),
        "expected": {"merge": check.same},
    }
    if check.same_sender is not None:
        out["same_sender"] = check.same_sender
    if check.delta_seconds is not None:
        out["delta_seconds"] = check.delta_seconds
    return out


def build_attach_case(check: AttachCheck) -> dict[str, Any] | None:
    """AttachCheck → attach 用例主体；未知判定（judgment_known=False）跳过并记遥测。"""
    if not check.judgment_known:
        telemetry.record("attach.obs.unknown")
        return None
    cand = check.candidate
    out: dict[str, Any] = {
        "id": stable_case_id("attach", [check.head.msg_id, cand.msg_id]),
        "source_kind": "real",
        "note": "由处理记录导出："
        + ("附着判定命中 → 追加至头卡" if check.attached else "附着判定未命中 → 不附着"),
        "head": _merge_card_message(check.head),
        "candidate": _message_dict(
            msg_id=cand.msg_id,
            content=cand.content,
            title=None,
            sender_name=cand.sender_name,
            sender_id=cand.sender_id,
            session_id=cand.session_id,
            group_name=cand.group_name,
            timestamp=cand.timestamp,
            source=cand.source,
            image_urls=cand.image_urls,
            article_url=cand.article_url,
            source_msg_id=cand.msg_id,
            member_msg_ids=[cand.msg_id] if cand.msg_id else None,
            reply_to_msg_id=cand.reply_to_msg_id,
            reply_quote=cand.reply_quote,
        ),
        "is_reply_to_head": bool(check.is_reply_to_head),
        "expected": {"attach": bool(check.attached)},
    }
    if check.candidate_pool:
        out["candidate_pool"] = [_merge_card_message(c) for c in check.candidate_pool]
    cluster = compute_session_cluster(
        check.head.source or cand.source,
        check.head.session_id or cand.session_id,
        cand.timestamp or check.head.msg_time,
    )
    if cluster:
        out["session_cluster"] = cluster
    return out


def build_title_case(check: MergeCheck) -> dict[str, Any] | None:
    """合并后重拟标题事件 → title 用例主体；无关键信息则无独立期望，返回 None。

    期望 = 合并后 key_info 拆分的关键词（分类阶段产物，非标题判官自身输出），
    与网页导出的 title 用例同口径；无 key_info 时不以标题判官自身输出作期望
    （自指期望无评估意义）。
    """
    evt = check.title
    if evt is None:
        return None
    keywords = _split_keywords(evt.key_info)
    if not keywords:
        return None
    return {
        "id": stable_case_id("title", [check.tail.msg_id, evt.old_title or ""]),
        "source_kind": "real",
        "note": "由处理记录导出（合并后重拟标题）：期望=关键信息包含",
        "message": _message_dict(
            msg_id=check.tail.msg_id,
            content=evt.quote,
            title=evt.old_title,
            key_info=evt.key_info,
            sender_name=check.tail.sender_name,
            session_id=check.tail.session_id,
            group_name=check.tail.group_name,
            timestamp=check.tail.msg_time,
            source=check.tail.source,
            image_urls=check.tail.image_urls,
            source_msg_id=check.tail.msg_id,
            member_msg_ids=tuple(dict.fromkeys((check.head.msg_id, *check.head.member_msg_ids, check.tail.msg_id, *check.tail.member_msg_ids))),
        ),
        "evidence_messages": [_merge_card_message(check.head), _merge_card_message(check.tail)],
        "old_title": evt.old_title,
        "key_info": evt.key_info,
        "expected": {"keywords": keywords},
    }


def record_batch(batch: BatchContext) -> None:
    """阶段插件 run 入口：把批内判定观察记录构造成用例并累积（锁内，纯内存）。"""
    for dcheck in batch.dedup_checks:
        case = build_dedup_case(dcheck)
        if case is not None:
            _add("dedup", case)
    for mcheck in batch.merge_checks:
        mcase = build_merge_case(mcheck)
        if mcase is not None:
            _add("merge", mcase)
        tcase = build_title_case(mcheck)
        if tcase is not None:
            _add("title", tcase)
    _record_classify_observations(batch)
    build_classify_cases(batch)


def record_after_run(batch: BatchContext) -> None:
    """阶段插件 after_run 锁外入口：采集锁外阶段写入的 attach 判定观察（不重复记锁内项）。"""
    for acheck in batch.attach_checks:
        acase = build_attach_case(acheck)
        if acase is not None:
            _add("attach", acase)


def _classify_case(
    batch: BatchContext,
) -> tuple[dict[str, Any] | None, int, int]:
    """按批构造 ClassifyCase；返回 (用例或 None, include 数, uncertain+error 数)。

    用例与观察落盘共用本函数产出的 id（观察的 batch_fingerprint 按「本批
    一条用例」派生，与导出侧 batch_fingerprint 同公式），两处各算一遍会
    多一次纯函数开销但语义只有一份。
    """
    obs = batch.classify_checks
    if not obs:
        return None, 0, 0
    # 消息字段与 classify 判官实际输入对齐（sysb 只消费 content），同时保留
    # session_id 与连发全成员 id 供跨任务防泄漏哈希计算（训练导出侧再行脱敏）
    # 排除 enrich 后跳过 classify 的孤立短句，并把 expected 下标压缩对齐到
    # 实际送审消息列表，避免未送审短句混入用例成为伪负例。
    # 同时排除提交前复查退让的部分交叠单元：它们未归档单条 enriched_messages，
    # 若写入观察或用例会在导出回退 raw 占位符时把 OCR 标签错配给非 OCR 输入。
    skipped = batch.classify_skipped_indexes | batch.overlap_partial_units
    units = batch.effective_units()
    orig_to_compact: dict[int, int] = {}
    messages: list[dict[str, Any]] = []
    session_pairs: set[tuple[str, str]] = set()
    anchor_ts = 0
    for i, unit in enumerate(units):
        if i in skipped:
            continue
        m = unit.classify_msg
        member_ids = list(
            dict.fromkeys(mem.msg_id for mem in unit.member_msgs if mem.msg_id)
        )
        if m.session_id:
            session_pairs.add((m.source, m.session_id))
        if m.timestamp > 0 and (anchor_ts == 0 or m.timestamp < anchor_ts):
            anchor_ts = m.timestamp
        orig_to_compact[i] = len(messages)
        messages.append(
            _message_dict(
                msg_id=m.msg_id,
                content=m.content,
                title=None,
                sender_name=m.sender_name,
                session_id=m.session_id,
                group_name=m.group_name,
                timestamp=m.timestamp,
                source=m.source,
                source_msg_id=m.msg_id,
                member_msg_ids=member_ids,
                is_burst=len(member_ids) > 1,
                burst_msg_ids=member_ids if len(member_ids) > 1 else None,
                reply_to_msg_id=m.reply_to_msg_id,
                reply_quote=m.reply_quote,
            )
        )
    if not messages:
        return None, 0, 0
    expected = [
        {"index": orig_to_compact[o.msg_index], "category": o.category}
        for o in obs
        if o.outcome == "include" and o.category and o.msg_index in orig_to_compact
    ]
    included = sum(1 for o in obs if o.outcome == "include")
    uncertain = sum(1 for o in obs if o.outcome in ("uncertain", "error"))
    case: dict[str, Any] = {
        # 排序后取 id：同一批消息集合的不同到达顺序导出同一 id（与卡片
        # 路径的 sorted 口径一致），重复导出就地更新而非堆积副本
        "id": stable_case_id(
            "classify",
            sorted(str(m.get("msg_id") or "") for m in messages),
        ),
        "source_kind": "real",
        "note": (
            f"由处理记录导出：{len(messages)} 条批级判定"
            f"（include {included} / uncertain+error {uncertain}）"
        ),
        "messages": messages,
        "expected": expected,
    }
    if len(session_pairs) == 1 and anchor_ts > 0:
        only_src, only_sid = next(iter(session_pairs))
        cluster = compute_session_cluster(only_src, only_sid, anchor_ts)
        if cluster:
            case["session_cluster"] = cluster
    return case, included, uncertain


def build_classify_cases(batch: BatchContext) -> int:
    """classify per-instance 观察记录 → 批级 ClassifyCase（返回累计入用例数）。

    per-instance 观察按**批**聚合：classify 判定本来就是整批一次请求，
    per-instance 期望挂在同一用例的 expected 列表上（index = 批内全局
    index），与文件形态的 ClassifyCase 契约一致——导出后可直接进 benchmark
    跑分与训练数据导出。uncertain/error 条目进 expected 会污染评分
    （它们没有类别真值），只入 expected 的 include 条目；uncertain/error
    的存在与形态（retry 证据）走相邻的观察落盘通道，这里不丢失——未入
    expected 的观察仍由遥测计数。
    """
    case, included, _uncertain = _classify_case(batch)
    if case is None:
        return 0
    # 第三态结构化遥测（按 outcome 分档，不只在 note 文案里）：uncertain
    # 终态不入训、只入遥测与校准——无此计数则「第三态自我强化」防护无读数
    for outcome_kind in ("include", "exclude", "uncertain", "error"):
        n = sum(1 for o in batch.classify_checks if o.outcome == outcome_kind)
        if n:
            telemetry.record(f"classify.obs.{outcome_kind}")
    _add("classify", case)
    return included


# ── per-instance classify 观察落盘（用户数据目录 JSONL）──
#
# 为什么单独落盘：benchmark 用例只保留 include 条目的类别真值，exclude 与
# uncertain/error 的判定要素（quote/key/outcome）只在内存里，进程退出即丢；
# 训练数据构建侧（筛选判定器）需要这些逐条观察。文件只存判定要素、不存
# 完整正文：导出侧按 (source, msg_id) 只读 join raw_messages 取正文，观察
# 文件被复制去训练环境时少一个全文入口。
#
# 写入时机与既有节律导出一致（`export_recorded` / `scheduled_export` 批量
# 追加）；失败只告警不连坐管道。重复导出不产生重复行：以
# (batch_fingerprint, source, msg_id) 为幂等键，先读当日文件已有键再跳过；
# 同一键的失败结局（error/uncertain）可被后来的确定结局（include/exclude）
# 覆盖，反之不降级——重试成功不能被先前的 error 观察永久占位。
# 记录开关关闭时不写、不建目录（缓冲保留到重新开启后随下一次导出落盘）。


def _observation_path(now: float | None = None) -> Path:
    """当日观察文件路径：`<用户数据目录>/training/classify_observations-YYYYMMDD.jsonl`。"""
    stamp = time.strftime("%Y%m%d", time.localtime(now if now is not None else time.time()))
    return (
        paths.user_data_dir() / _OBSERVATION_DIR_NAME / f"{_OBSERVATION_FILE_PREFIX}{stamp}.jsonl"
    )


def _observation_key(record: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(record.get("batch_fingerprint") or ""),
        str(record.get("source") or ""),
        str(record.get("msg_id") or ""),
    )


def _existing_observation_outcomes(
    path: Path,
) -> dict[tuple[str, str, str], str]:
    """读已有观察文件的幂等键 → 结局（坏行跳过：历史行损坏不该阻断新行追加）。

    只记键不够：同一 `(batch_fingerprint, source, msg_id)` 可能先以
    error/uncertain 落盘、重试成功后再以 include/exclude 追加；值里带结局，
    `_flush_observations` 才能用确定结局覆盖失败尝试、且不重复追加同结局行。
    按 LF 拆行（不用 `str.splitlines()`）：正文里的 U+2028/U+2029/U+0085 不是
    记录分隔符，按它们拆开会把一条完整 JSON 记录切成坏行，幂等键随之丢失，
    重复导出会追加重复行。
    回归：`tests/test_recorder_observation_export.py` 的
    `test_retry_success_replaces_error_observation` 与
    `test_u2028_in_quote_does_not_split_observation_record`。
    """
    outcomes: dict[tuple[str, str, str], str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return outcomes
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, dict):
            key = _observation_key(raw)
            outcome = str(raw.get("outcome") or "")
            # 已落盘的确定结局优先：较晚的失败行不能把成功结局降级
            if _is_final_observation_outcome(outcome):
                outcomes[key] = outcome
            else:
                outcomes.setdefault(key, outcome)
    return outcomes


def _is_final_observation_outcome(outcome: object) -> bool:
    """观察结局是否为判定器的最终结论（include/exclude）。"""
    return str(outcome or "") in _FINAL_OBSERVATION_OUTCOMES


def _record_classify_observations(batch: BatchContext) -> None:
    """把本批 per-instance 观察追加到有界内存缓冲（不落盘、锁内纯内存）。

    `quote/key` 为空也写：缺失本身是可观测事实（导出侧显式计 null 数），
    在这里丢掉会让训练数据构建看不到「这一条没有摘录」。`case_id` 是本批
    classify 用例的内容派生稳定 id（不含正文/身份），训练导出侧据此与评测
    用例做 id 级互斥对撞。
    """
    global _observation_cap_warned
    obs = batch.classify_checks
    if not obs:
        return
    case, _included, _uncertain = _classify_case(batch)
    if case is None:  # pragma: no cover — obs 非空时 _classify_case 必产用例
        return
    fingerprint = batch_fingerprint([case])
    stamp = int(time.time())
    units = batch.effective_units()
    for observation in obs:
        if len(_observations) >= _MAX_OBSERVATIONS:
            if not _observation_cap_warned:
                _observation_cap_warned = True
                logger.warning(
                    "classify 观察落盘缓冲已达上限（%d 条），后续观察不再入库（本告警仅首次）",
                    _MAX_OBSERVATIONS,
                )
            break
        if not 0 <= observation.msg_index < len(units):
            logger.debug(
                "classify 观察 index 越界（%d / %d），跳过",
                observation.msg_index,
                len(units),
            )
            continue
        if (
            observation.msg_index in batch.classify_skipped_indexes
            or observation.msg_index in batch.overlap_partial_units
        ):
            continue
        unit = units[observation.msg_index]
        msg = unit.classify_msg
        entry: dict[str, Any] = {
            "ts": stamp,
            "source": msg.source,
            "msg_id": msg.msg_id,
            "case_id": str(case["id"]),
            "outcome": observation.outcome,
            "category": observation.category,
            "key": observation.key,
            "quote": observation.quote,
            "batch_fingerprint": fingerprint,
        }
        if len(unit.member_msgs) > 1:
            entry["burst_msg_ids"] = [m.msg_id for m in unit.member_msgs]
        if observation.context_msg_ids:
            entry["context_msg_ids"] = list(observation.context_msg_ids)
        _observations.append(entry)


def _repair_incomplete_tail(path: Path) -> None:
    """追加前修复上次失败留下的尾部边界，避免新记录粘在坏行上。

    追加写不是原子的：写盘中途进程被杀会留下无换行的尾片段。两种形态分开
    处理——尾片段**能解析成 JSON 对象**：它是一条完整有效记录，只缺分隔换行，
    补一个换行保留（直接截断会丢数据）；解析失败：确实是被写坏的半条，截到
    最后一个换行，重试时缓冲会把这个记录完整重写。
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return
    if not raw or raw.endswith(b"\n"):
        return
    boundary = raw.rfind(b"\n")
    tail = raw[boundary + 1 :]
    try:
        parsed = json.loads(tail.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, dict):
        # 完整可解析、只缺尾换行：补分隔符，保留这条有效记录
        with path.open("ab") as handle:
            handle.write(b"\n")
        return
    with path.open("r+b") as handle:
        handle.truncate(boundary + 1)


def _append_observation_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    """把行追加到观察文件（独立成函数便于测试注入「部分写入后失败」）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for record in rows:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()


def _flush_observations() -> int:
    """把内存观察追加到当日文件；返回本次写入行数（失败抛 OSError 由调用方隔离）。

    批次指纹在导出时已按本次写出的 classify 用例文件整批口径戳进缓冲
    （见 `export_recorded`）：写盘失败或记录开关关闭时缓冲保留，因此重试也
    不会退回单批指纹。

    只追加不覆盖；同 `(batch_fingerprint, source, msg_id)` 的重复行去重，但
    去重必须保留「确定结局」：同一消息先被记成 error/uncertain、backfill
    重试成功后记成 include/exclude，两条观察物理键相同——缓冲内先合并成
    确定结局，落盘比较时也允许确定结局覆盖盘上已有的失败结局。否则成功观察
    在 `_observations.clear()` 后永久丢失，只导出观察的训练数据拿不到它。
    已落盘的确定结局不会被较晚的失败行降级；同结局重复导出不追加。
    写成功才清空缓冲：写失败时记录留在内存，下个节律重试。记录开关关闭时
    不写、不建目录，缓冲保留到重新开启后随下一次导出落盘。
    回归：`tests/test_recorder_observation_export.py` 的
    `test_retry_success_replaces_error_observation` 与
    `test_retry_success_appended_after_error_already_persisted`。
    """
    if not _observations or not _enabled:
        return 0
    path = _observation_path()
    _repair_incomplete_tail(path)
    known = _existing_observation_outcomes(path)
    # 缓冲内先按幂等键合并：确定结局优先于失败/未知结局，同结局保留先到的
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record in _observations:
        key = _observation_key(record)
        current = merged.get(key)
        if current is None:
            merged[key] = record
            continue
        if _is_final_observation_outcome(
            record.get("outcome")
        ) and not _is_final_observation_outcome(current.get("outcome")):
            merged[key] = record
    fresh: list[dict[str, Any]] = []
    for key, record in merged.items():
        prior = known.get(key)
        if prior is not None and not (
            _is_final_observation_outcome(record.get("outcome"))
            and not _is_final_observation_outcome(prior)
        ):
            continue
        known[key] = str(record.get("outcome") or "")
        fresh.append(record)
    if fresh:
        _append_observation_rows(path, fresh)
    _observations.clear()
    return len(fresh)


# 定节律导出（显式条目——纯内存记录重启归零，无节律导出则长时间开记录的
# 观察数据随进程退出丢失）：批尾检查，距上次导出超过 _EXPORT_INTERVAL_SECONDS
# 且有累积时自动导出一次。失败静默（下个节律重试），不连坐管道。
_EXPORT_INTERVAL_SECONDS = 24 * 3600.0
_last_scheduled_export = 0.0


async def scheduled_export() -> dict[str, Any] | None:
    """批尾节律导出：有累积且距上次导出超阈值时执行一次（返回导出摘要或 None）。

    首见调用只锚定时间不导出（否则进程启动后的头一批记录会立即被导出
    清空——节律语义是「周期性落盘」，不是「有记录就落盘」）。
    """
    global _last_scheduled_export
    import time as _time

    now = _time.monotonic()
    if not _last_scheduled_export:
        _last_scheduled_export = now
        return None
    if now - _last_scheduled_export < _EXPORT_INTERVAL_SECONDS:
        return None
    total = sum(len(c) for c in _cases.values()) + len(_observations)
    if not total:
        return None
    _last_scheduled_export = now
    try:
        return await export_recorded()
    except Exception:
        # 导出失败（校验/磁盘）：锚点回拨一个周期，下个批尾立即重试——
        # 若回退为 0 会命中「首见锚定」分支再等一个完整周期，记录在内存
        # 多滞留 24h，进程退出即丢（恰是节律导出要防的场景）
        _last_scheduled_export = now - _EXPORT_INTERVAL_SECONDS
        logger.warning("基准记录节律导出失败（记录保留，下个批尾重试）", exc_info=True)
        return None


# ── 导出 ──


async def export_recorded() -> dict[str, Any]:
    """把累积记录逐功能导出为 cases/<feature>.fromweb.json（合并写），随后清空。

    复用 store.export_fromweb 的逐条校验与原子写：任一功能校验失败即抛
    DatasetError（该功能不落盘）；导出成功后清空累积器。本函数显式声明
    origin=recorder；指纹不在此预生成——由写入单点按本批用例内容派生
    （同批记录重导同指纹，「与入训记录共享指纹即判泄漏」的互斥校验才
    咬得住；调用级随机指纹每导一次换一个值，同源永不互斥）。观察记录
    导出是「对照实验分母」的载体，与卡片导出（origin=cards）在同文件内
    按来源字段区分。

    同一时机把 classify 观察追加到用户数据目录（`training/` 下的当日
    JSONL）。两者失败互不连坐：用例导出失败照常尝试观察落盘，观察落盘
    失败只告警、已导出用例仍返回成功——观察是训练数据构建的旁路，不该
    把基准导出拖下水。
    """
    from briefdesk.plugins.benchmark import store as bench_store

    exported: dict[str, int] = {}
    paths: dict[str, str] = {}
    failure: Exception | None = None
    try:
        for feature in FEATURES:
            cases = _cases[feature]
            if not cases:
                continue  # 该功能无记录：保留已有文件
            description = (
                f"网页「导出处理记录为基准用例」于 {time.strftime('%Y-%m-%d %H:%M:%S')}"
                "导出（合并写，期望=管道处理时点的判定）"
            )
            path = await bench_store.export_fromweb(
                feature,
                cases,
                description=description,
                origin="recorder",
                source_kind="real",
            )
            exported[feature] = len(cases)
            paths[feature] = str(path)
    except Exception as error:  # noqa: BLE001 — 观察落盘仍要尝试，之后原样抛出
        failure = error
    classify_cases = _cases["classify"]
    case_fingerprints: dict[str, str] = {}
    if classify_cases:
        # 观察与评测用例共用同一个整批指纹：export_fromweb 按本次全部
        # classify 用例派生，观察在导出时按同一映射戳进缓冲（而不是只在
        # 本次写盘副本上改写）——写盘失败或开关关闭时缓冲保留，重试落盘
        # 仍是评测文件上的指纹，不会退回单批口径
        exported_fingerprint = batch_fingerprint(classify_cases)
        case_fingerprints = {
            str(case.get("id") or ""): exported_fingerprint
            for case in classify_cases
        }
        for record in _observations:
            override = case_fingerprints.get(str(record.get("case_id") or ""))
            if override:
                record["batch_fingerprint"] = override
    observation_rows = 0
    try:
        observation_rows = _flush_observations()
    except Exception:
        logger.warning(
            "classify 观察记录落盘失败（记录保留在内存，下个节律重试）",
            exc_info=True,
        )
    if failure is not None:
        raise failure
    _clear_cases()
    return {
        "counts": {f: exported.get(f, 0) for f in FEATURES},
        "total": sum(exported.values()),
        "paths": paths,
        "observations": observation_rows,
    }


def _clear_cases() -> None:
    """导出成功后清空用例累积器（观察缓冲由 `_flush_observations` 自行清空）。"""
    for feature in FEATURES:
        _cases[feature] = []
