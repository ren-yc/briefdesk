"""把 dedup / merge 用例导出为监督微调 JSONL（生产 prompt 单点复用）。

用途：训练数据构建里的判官（去重/合并）监督样本。每条记录是
`{"task", "messages", "target", "provenance"}` 一行，`messages` 的 system/user
消息**直接复用生产判官代码**——system prompt 从引擎模块 import，user 消息走
生产同一条组装函数。导出侧不复制模板：模板与生产各存一份时，改生产忘了改
导出，训练数据就变成另一套输入格式，SFT 学到的判官 prompt 与线上不一致。

输入口径与基准运行器（`plugins/benchmark/engine.py`）一致，用 `card_fields`
取卡片标题/正文；recorder 导出的 merge 用例 content 即生产判官实际看到的
desc，因此这两类数据上的导出消息与生产发送逐字节相同。merge 描述先对完整
文本脱敏、再走生产 `_clip_desc` 的 400 字截断（顺序反了会让跨截断线的密钥
留下无法识别的残片），dedup 多候选正例因逐候选真值未声明而跳过计数。

标题重拟（title）用例**不导出**：标题生成不按红线做窄域微调，只保留评测。
输出记录不含原文完整敏感信息前会过共享脱敏单点（掩码 + PII 自检），因此
导出成功的前提是整批记录都通过自检；命中即中止、不写半批。

用法：
  python scripts/export_judge_training.py --out <目录或 .jsonl 文件>
  python scripts/export_judge_training.py --dry-run [--cases-dir DIR ...]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

# 源码直跑引导：`python scripts/export_judge_training.py` 时 sys.path[0] 是
# scripts/，仓库根既提供 `scripts` 包、也决定导入哪一份 `briefdesk`（editable
# 安装可能指向别的工作树）。路径已在搜索路径时不重复插入，包内导入不受影响。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    # 仅源码直跑时引导；作为 scripts.* 包导入时不改搜索路径（不污染库内导入）
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk.attach_judge import (
    ATTACH_JUDGE_PROMPT,
    _build_attach_user_message,
    _clip_attach_text,
    compute_pair_meta,
)
from briefdesk.plugins.benchmark.schema import (
    AttachCase,
    DedupCase,
    MergeCase,
    MessageIn,
    card_fields,
    extract_case_evidence,
)
from briefdesk.plugins.benchmark.store import stable_case_id
from briefdesk.plugins.dedup.engine import (
    JUDGE_PROMPT as DEDUP_JUDGE_PROMPT,
)
from briefdesk.plugins.dedup.engine import (
    _build_judge_user_message as _build_dedup_user_message,
)
from briefdesk.plugins.dedup.engine import _clip_quote
from briefdesk.plugins.merge.engine import (
    JUDGE_PROMPT as MERGE_JUDGE_PROMPT,
)
from briefdesk.plugins.merge.engine import (
    _build_judge_user_message as _build_merge_user_message,
)
from briefdesk.plugins.merge.engine import _clip_desc
from scripts.export_training_common import (
    JUDGE_CANONICAL_SCHEMA_VERSION,
    CaseLibrary,
    CaseSanitizeContext,
    LoadedCase,
    TrainingExportError,
    TrainingSanitizer,
    TrustedIdentifiers,
    assert_no_pii,
    build_manifest,
    configure_stdio,
    default_cases_dirs,
    derived_case_id_is_safe,
    fingerprint_is_safe,
    load_cases,
    manual_case_id_is_safe,
    provenance_validation_reason,
    report_case_library,
    resolve_output_path,
    scrub_text_with_context,
    write_export_pair,
)

# manifest 的 prompt 来源标识：训练样本的 prompt 直接来自生产代码，而非本脚本
# 内置模板；改生产 prompt 后应重导数据，manifest 里没有更细的版本号可依赖。
PROMPT_TEMPLATE_ID = "prod.judge.dedup+merge+attach"
CANONICAL_PROMPT_TEMPLATE_ID = "canonical.unrendered"
DEFAULT_OUTPUT_NAME = "judge_training.jsonl"
TASKS: tuple[str, ...] = ("dedup", "merge", "attach")
SUPPORTED_FORMATS: tuple[str, ...] = ("sft", "canonical")


def _messages(system: str, user: str) -> list[dict[str, str]]:
    """判官请求的 messages 形状（与生产 chat 调用一致）。"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _provenance(
    item: LoadedCase,
    *,
    case_id: str,
    fingerprint: str,
    session_keys: list[str],
    session_clusters: list[str],
    evidence_keys: list[str],
    incomplete_evidence: bool,
) -> dict[str, Any]:
    """记录来源：来源用例 id / origin / 批次指纹 / 功能 / 会话与底层证据（全部原样保留）。"""
    s_keys = sorted(dict.fromkeys(k for k in session_keys if k))
    s_clusters = sorted(dict.fromkeys(c for c in session_clusters if c))
    e_keys = sorted(dict.fromkeys(k for k in evidence_keys if k))
    out: dict[str, Any] = {
        "case_id": case_id,
        "origin": item.case.origin,
        "source_kind": item.case.source_kind,
        "batch_fingerprint": fingerprint,
        "feature": item.feature,
        "session_keys": s_keys,
        "session_clusters": s_clusters,
        "session_cluster": s_clusters[0] if s_clusters else "",
        "evidence_keys": e_keys,
        "incomplete_evidence": incomplete_evidence,
    }
    if item.case.parent_case_ids:
        out["parent_case_ids"] = sorted(dict.fromkeys(item.case.parent_case_ids))
    if item.case.parent_fingerprints:
        out["parent_fingerprints"] = sorted(
            dict.fromkeys(item.case.parent_fingerprints)
        )
    return out


def _verify_case_id(
    case_id: str, expected: str
) -> tuple[str | None, str | None]:
    """校验用例 id 并返回原值；不通过返回 (None, skipped 分类)。

    规则（保留原值，不转换）：
    - 先通过派生形状闸门（`case-` + 16 位小写 hex 且无长数字段），再核对与
      按 feature 重算的 `store.stable_case_id` 一致 → 通过；
    - 匹配派生形状闸门但不等 → `case_id_mismatch`（冒充/错配）；
    - 匹配手写数据集 id 形状 → 通过（无法重算但形状受控）；
    - 其余 → `unsafe_case_id`。
    """
    # 先过形状闸门（含无长数字段），再比对重算值：真实哈希也不能豁免闸门
    if derived_case_id_is_safe(case_id):
        if case_id == expected:
            return case_id, None
        return None, "case_id_mismatch"
    if manual_case_id_is_safe(case_id):
        return case_id, None
    return None, "unsafe_case_id"


def _verify_fingerprint(fingerprint: str) -> tuple[str | None, str | None]:
    """校验来源指纹并返回原值；不通过返回 (None, "unsafe_fingerprint")。"""
    if fingerprint_is_safe(fingerprint):
        return fingerprint, None
    return None, "unsafe_fingerprint"


def _item_fingerprint(item: LoadedCase) -> tuple[str | None, str | None]:
    """取用例指纹并过形状闸门：用例自带戳记优先，缺失时用加载器派生值。

    包内示例与手写用例没有 `export_fromweb` 的戳记（`case.batch_fingerprint`
    为空串）；只读原始字段会把整批示例当成 `unsafe_fingerprint` 拒绝，默认
    导出与 `--dry-run` 直接返回 2。加载器已按来源文件合法用例 id 集派生稳定
    指纹（见 `LoadedCase.batch_fingerprint`），缺失时用它，最终值仍要过闸门。
    非空但形状不安全的原始指纹不回退：冒充值必须被拒绝，不能被派生值掩盖。
    回归：`tests/test_export_judge_training.py` 的
    `test_unstamped_cases_use_loader_derived_fingerprint` 与
    `test_package_examples_export`。
    """
    return _verify_fingerprint(item.batch_fingerprint)


def _empty_card(title: str, content: str) -> bool:
    """卡片两侧都没有可判文本：生产判官没有输入可判，样本无意义。"""
    return not (title.strip() or content.strip())


def _sanitized_card_fields(msg: MessageIn, ctx: CaseSanitizeContext) -> tuple[str, str]:
    """完整正文先脱敏，再通过生产标题回退单点取标题，避免截断密钥残片。"""
    safe_msg = msg.model_copy(update={
        "content": scrub_text_with_context(msg.content, ctx),
        "title": scrub_text_with_context(msg.title or "", ctx),
    })
    return card_fields(safe_msg)


async def _build_dedup_record_async(
    item: LoadedCase,
    *,
    sanitizer: TrainingSanitizer,
    fmt: str = "sft",
) -> tuple[dict[str, Any] | None, str | None, TrustedIdentifiers | None]:
    case = item.case
    assert isinstance(case, DedupCase)
    if case.origin == "manual":
        return None, "acceptance_case_forbidden", None
    if reason := provenance_validation_reason(case):
        return None, reason, None
    expected_id = stable_case_id(
        "dedup", [case.items[0].msg_id, case.query.msg_id]
    )
    case_id, reason = _verify_case_id(case.id, expected_id)
    if reason is not None:
        return None, reason, None
    assert case_id is not None
    fingerprint, reason = _item_fingerprint(item)
    if reason is not None or fingerprint is None:
        return None, reason or "unsafe_fingerprint", None
    if len(case.items) > 1 and case.expected.same:
        return None, "multi_item_positive_ambiguous", None
    title_a, quote_a = card_fields(case.items[0])
    title_b, quote_b = card_fields(case.query)
    if _empty_card(title_a, quote_a) or _empty_card(title_b, quote_b):
        return None, "empty_content", None
    case_ctx = await sanitizer.prepare_case_context(
        [
            *[msg.model_dump(exclude_none=True) for msg in case.items],
            case.query.model_dump(exclude_none=True),
        ]
    )
    title_a, quote_a = _sanitized_card_fields(case.items[0], case_ctx)
    title_b, quote_b = _sanitized_card_fields(case.query, case_ctx)
    evidence = extract_case_evidence("dedup", case)
    prov = _provenance(
        item,
        case_id=case_id,
        fingerprint=fingerprint,
        session_keys=sorted(evidence.session_keys),
        session_clusters=sorted(evidence.session_clusters),
        evidence_keys=sorted(evidence.message_keys),
        incomplete_evidence=evidence.incomplete_evidence or not evidence.session_keys or not evidence.session_clusters,
    )
    trusted = (
        TrustedIdentifiers()
        .with_case_id(case_id)
        .with_fingerprint(fingerprint)
        .with_provenance_evidence(
            session_keys=evidence.session_keys,
            session_clusters=evidence.session_clusters,
            evidence_keys=evidence.message_keys,
            parent_case_ids=case.parent_case_ids,
            parent_fingerprints=case.parent_fingerprints,
        )
    )
    if fmt == "canonical":
        in_a = await sanitizer.canonical_input(
            content=quote_a,
            sender_name=case.items[0].sender_name,
            sender_id=case.items[0].sender_id,
            session_id=case.items[0].session_id,
            group_name=case.items[0].group_name,
            source=case.items[0].source,
            timestamp=case.items[0].timestamp,
            case_ctx=case_ctx,
        )
        in_a["title"] = scrub_text_with_context(title_a, case_ctx)
        in_b = await sanitizer.canonical_input(
            content=quote_b,
            sender_name=case.query.sender_name,
            sender_id=case.query.sender_id,
            session_id=case.query.session_id,
            group_name=case.query.group_name,
            source=case.query.source,
            timestamp=case.query.timestamp,
            case_ctx=case_ctx,
        )
        in_b["title"] = scrub_text_with_context(title_b, case_ctx)
        record: dict[str, Any] = {
            "schema": JUDGE_CANONICAL_SCHEMA_VERSION,
            "task": "dedup",
            "input": {"item_a": in_a, "item_b": in_b},
            "target": {"same": case.expected.same},
            "provenance": prov,
        }
        return record, None, trusted
    user = _build_dedup_user_message(
        scrub_text_with_context(title_a, case_ctx),
        _clip_quote(scrub_text_with_context(quote_a, case_ctx)),
        scrub_text_with_context(title_b, case_ctx),
        _clip_quote(scrub_text_with_context(quote_b, case_ctx)),
    )
    record = {
        "task": "dedup",
        "messages": _messages(DEDUP_JUDGE_PROMPT, user),
        "target": json.dumps({"same": case.expected.same}),
        "provenance": prov,
    }
    return record, None, trusted


async def _build_merge_record_async(
    item: LoadedCase,
    *,
    sanitizer: TrainingSanitizer,
    fmt: str = "sft",
) -> tuple[dict[str, Any] | None, str | None, TrustedIdentifiers | None]:
    case = item.case
    assert isinstance(case, MergeCase)
    if case.origin == "manual":
        return None, "acceptance_case_forbidden", None
    if reason := provenance_validation_reason(case):
        return None, reason, None
    expected_id = stable_case_id(
        "merge", [case.head.msg_id, case.tail.msg_id]
    )
    case_id, reason = _verify_case_id(case.id, expected_id)
    if reason is not None:
        return None, reason, None
    assert case_id is not None
    fingerprint, reason = _item_fingerprint(item)
    if reason is not None or fingerprint is None:
        return None, reason or "unsafe_fingerprint", None
    title_a, desc_a = card_fields(case.head)
    title_b, desc_b = card_fields(case.tail)
    if _empty_card(title_a, desc_a) or _empty_card(title_b, desc_b):
        return None, "empty_content", None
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
    case_ctx = await sanitizer.prepare_case_context(
        [
            case.head.model_dump(exclude_none=True),
            case.tail.model_dump(exclude_none=True),
        ]
    )
    title_a, desc_a = _sanitized_card_fields(case.head, case_ctx)
    title_b, desc_b = _sanitized_card_fields(case.tail, case_ctx)
    evidence = extract_case_evidence("merge", case)
    prov = _provenance(
        item,
        case_id=case_id,
        fingerprint=fingerprint,
        session_keys=sorted(evidence.session_keys),
        session_clusters=sorted(evidence.session_clusters),
        evidence_keys=sorted(evidence.message_keys),
        incomplete_evidence=evidence.incomplete_evidence or not evidence.session_keys or not evidence.session_clusters,
    )
    trusted = (
        TrustedIdentifiers()
        .with_case_id(case_id)
        .with_fingerprint(fingerprint)
        .with_provenance_evidence(
            session_keys=evidence.session_keys,
            session_clusters=evidence.session_clusters,
            evidence_keys=evidence.message_keys,
            parent_case_ids=case.parent_case_ids,
            parent_fingerprints=case.parent_fingerprints,
        )
    )
    if fmt == "canonical":
        head_in = await sanitizer.canonical_input(
            content=desc_a,
            sender_name=case.head.sender_name,
            sender_id=case.head.sender_id,
            session_id=case.head.session_id,
            group_name=case.head.group_name,
            source=case.head.source,
            timestamp=case.head.timestamp,
            case_ctx=case_ctx,
        )
        head_in["title"] = scrub_text_with_context(title_a, case_ctx)
        head_in["key_info"] = scrub_text_with_context(case.head.key_info, case_ctx)
        tail_in = await sanitizer.canonical_input(
            content=desc_b,
            sender_name=case.tail.sender_name,
            sender_id=case.tail.sender_id,
            session_id=case.tail.session_id,
            group_name=case.tail.group_name,
            source=case.tail.source,
            timestamp=case.tail.timestamp,
            case_ctx=case_ctx,
        )
        tail_in["title"] = scrub_text_with_context(title_b, case_ctx)
        tail_in["key_info"] = scrub_text_with_context(case.tail.key_info, case_ctx)
        record: dict[str, Any] = {
            "schema": JUDGE_CANONICAL_SCHEMA_VERSION,
            "task": "merge",
            "input": {
                "head": head_in,
                "tail": tail_in,
                "same_sender": same_sender,
                "delta_seconds": delta_seconds,
            },
            "target": {"merge": case.expected.merge},
            "provenance": prov,
        }
        return record, None, trusted
    user = _build_merge_user_message(
        scrub_text_with_context(title_a, case_ctx),
        _clip_desc(scrub_text_with_context(desc_a, case_ctx)),
        scrub_text_with_context(title_b, case_ctx),
        _clip_desc(scrub_text_with_context(desc_b, case_ctx)),
        same_sender=same_sender,
        delta_seconds=delta_seconds,
    )
    record = {
        "task": "merge",
        "messages": _messages(MERGE_JUDGE_PROMPT, user),
        "target": json.dumps({"merge": case.expected.merge}),
        "provenance": prov,
    }
    return record, None, trusted


async def _build_attach_record_async(
    item: LoadedCase,
    *,
    sanitizer: TrainingSanitizer,
    fmt: str = "sft",
) -> tuple[dict[str, Any] | None, str | None, TrustedIdentifiers | None]:
    case = item.case
    assert isinstance(case, AttachCase)
    if case.origin == "manual":
        return None, "acceptance_case_forbidden", None
    if reason := provenance_validation_reason(case):
        return None, reason, None
    expected_id = stable_case_id(
        "attach", [case.head.msg_id, case.candidate.msg_id]
    )
    case_id, reason = _verify_case_id(case.id, expected_id)
    if reason is not None:
        return None, reason, None
    assert case_id is not None
    fingerprint, reason = _item_fingerprint(item)
    if reason is not None or fingerprint is None:
        return None, reason or "unsafe_fingerprint", None
    head_title, head_desc = card_fields(case.head)
    cand_text = case.candidate.content
    if _empty_card(head_title, head_desc) or not cand_text.strip():
        return None, "empty_content", None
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
    case_ctx = await sanitizer.prepare_case_context(
        [
            case.head.model_dump(exclude_none=True),
            case.candidate.model_dump(exclude_none=True),
            *[msg.model_dump(exclude_none=True) for msg in case.candidate_pool],
        ]
    )
    head_title, head_desc = _sanitized_card_fields(case.head, case_ctx)
    evidence = extract_case_evidence("attach", case)
    prov = _provenance(
        item,
        case_id=case_id,
        fingerprint=fingerprint,
        session_keys=sorted(evidence.session_keys),
        session_clusters=sorted(evidence.session_clusters),
        evidence_keys=sorted(evidence.message_keys),
        incomplete_evidence=evidence.incomplete_evidence or not evidence.session_keys or not evidence.session_clusters,
    )
    trusted = (
        TrustedIdentifiers()
        .with_case_id(case_id)
        .with_fingerprint(fingerprint)
        .with_provenance_evidence(
            session_keys=evidence.session_keys,
            session_clusters=evidence.session_clusters,
            evidence_keys=evidence.message_keys,
            parent_case_ids=case.parent_case_ids,
            parent_fingerprints=case.parent_fingerprints,
        )
    )
    if fmt == "canonical":
        head_in = await sanitizer.canonical_input(
            content=head_desc,
            sender_name=case.head.sender_name,
            sender_id=case.head.sender_id,
            session_id=case.head.session_id,
            group_name=case.head.group_name,
            source=case.head.source,
            timestamp=case.head.timestamp,
            case_ctx=case_ctx,
        )
        head_in["title"] = scrub_text_with_context(head_title, case_ctx)
        head_in["key_info"] = scrub_text_with_context(case.head.key_info, case_ctx)
        cand_in = await sanitizer.canonical_input(
            content=cand_text,
            sender_name=case.candidate.sender_name,
            sender_id=case.candidate.sender_id,
            session_id=case.candidate.session_id,
            group_name=case.candidate.group_name,
            source=case.candidate.source,
            timestamp=case.candidate.timestamp,
            case_ctx=case_ctx,
        )
        cand_in["reply_quote"] = scrub_text_with_context(
            case.candidate.reply_quote, case_ctx
        )
        record: dict[str, Any] = {
            "schema": JUDGE_CANONICAL_SCHEMA_VERSION,
            "task": "attach",
            "input": {
                "head": head_in,
                "candidate": cand_in,
                "same_sender": same_sender,
                "delta_seconds": delta_seconds,
                "is_reply_to_head": is_reply,
            },
            "target": {"attach": case.expected.attach},
            "provenance": prov,
        }
        return record, None, trusted
    user = _build_attach_user_message(
        scrub_text_with_context(head_title, case_ctx),
        _clip_attach_text(scrub_text_with_context(head_desc, case_ctx)),
        _clip_attach_text(scrub_text_with_context(cand_text, case_ctx)),
        same_sender=same_sender,
        delta_seconds=delta_seconds,
        is_reply_to_head=is_reply,
    )
    record = {
        "task": "attach",
        "messages": _messages(ATTACH_JUDGE_PROMPT, user),
        "target": json.dumps({"attach": case.expected.attach}),
        "provenance": prov,
    }
    return record, None, trusted


_BUILDERS = {
    "dedup": _build_dedup_record_async,
    "merge": _build_merge_record_async,
    "attach": _build_attach_record_async,
}


async def build_records_async(
    library: CaseLibrary,
    *,
    fmt: str = "sft",
    sanitizer: TrainingSanitizer | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int], TrustedIdentifiers]:
    """按功能顺序异步构造全部记录；返回 (记录, 各任务条数, 跳过计数, 可信白名单)。"""
    if fmt not in SUPPORTED_FORMATS:
        raise TrainingExportError(
            f"未知导出格式 {fmt!r}；可选：{'、'.join(SUPPORTED_FORMATS)}"
        )
    active_sanitizer = (
        sanitizer
        if sanitizer is not None
        else TrainingSanitizer(pseudonymize_names=False, neutral_names=True)
    )
    records: list[dict[str, Any]] = []
    counts = {task: 0 for task in TASKS}
    skipped: dict[str, int] = dict(library.skipped)
    trusted = TrustedIdentifiers()
    for feature in TASKS:
        for item in library.for_feature(feature):
            record, reason, item_trusted = await _BUILDERS[feature](
                item, sanitizer=active_sanitizer, fmt=fmt
            )
            if record is None:
                key = reason or "unknown"
                skipped[key] = skipped.get(key, 0) + 1
                continue
            if feature == "dedup" and isinstance(item.case, DedupCase):
                ignored = len(item.case.items) - 1
                if ignored:
                    skipped["extra_items_ignored"] = (
                        skipped.get("extra_items_ignored", 0) + ignored
                    )
            records.append(record)
            counts[feature] += 1
            assert item_trusted is not None
            trusted = trusted.merge(item_trusted)
    return records, counts, skipped, trusted


def build_records(
    library: CaseLibrary,
    *,
    fmt: str = "sft",
    sanitizer: TrainingSanitizer | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int], TrustedIdentifiers]:
    """同步便捷入口（兼容已有运行中事件循环的调用方与同步 CLI/测试）。"""
    coro = build_records_async(library, fmt=fmt, sanitizer=sanitizer)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _print_plan(
    records: list[dict[str, Any]],
    counts: dict[str, int],
    skipped: dict[str, int],
    output: Path,
    library: CaseLibrary,
    *,
    fmt: str = "sft",
) -> None:
    print(f"计划导出 {len(records)} 条判官训练记录（格式={fmt}）→ {output}")
    print(
        f"  按任务：dedup {counts['dedup']} 条、"
        f"merge {counts['merge']} 条、attach {counts['attach']} 条"
    )
    if skipped:
        print("  跳过：" + "、".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    if library.bad_files or library.case_errors:
        print(
            f"  注意：坏文件 {library.bad_files} 个、非法用例 {library.case_errors} 条"
            "（明细见上方扫描报告）"
        )


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out",
        default=None,
        help="输出文件或目录（目录形态拼默认文件名）；缺省 = 用户数据目录 training/",
    )
    parser.add_argument(
        "--cases-dir",
        action="append",
        default=None,
        help="用例目录（可多次）；缺省 = 用户用例目录 + 包内示例目录",
    )
    parser.add_argument(
        "--format",
        choices=SUPPORTED_FORMATS,
        default="sft",
        help="输出格式：sft（默认，渲染生产 prompt 并按生产口径截断）或 canonical（未渲染未截断脱敏种子）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印计划与计数，不写任何文件",
    )
    args = parser.parse_args(argv)

    try:
        output = resolve_output_path(args.out, DEFAULT_OUTPUT_NAME)
    except TrainingExportError as error:
        print(f"输出位置不可用：{error}")
        return 2

    cases_dirs: list[Path] = (
        [Path(item) for item in args.cases_dir]
        if args.cases_dir
        else default_cases_dirs()
    )
    library = load_cases(cases_dirs, features=TASKS)
    report_case_library(library, scope="判官训练用例扫描")
    if library.total == 0:
        print(
            "未扫描到任何 dedup/merge/attach 用例——请核对 --cases-dir 或确认用例文件"
            "是否存在（空集导出按错误退出，不写空文件）"
        )
        return 2
    sanitizer = TrainingSanitizer(pseudonymize_names=not args.dry_run)
    records, counts, skipped, trusted = build_records(
        library, fmt=args.format, sanitizer=sanitizer
    )
    _print_plan(records, counts, skipped, output, library, fmt=args.format)
    if not records:
        print("没有任何可导出的记录（全部用例被跳过），不写文件")
        return 2
    if args.dry_run:
        return 0
    try:
        assert_no_pii(records, trusted=trusted)
        template_id = (
            CANONICAL_PROMPT_TEMPLATE_ID
            if args.format == "canonical"
            else PROMPT_TEMPLATE_ID
        )
        manifest = build_manifest(
            task="judge",
            output=output,
            records=len(records),
            counts=counts,
            fingerprints=sorted(trusted.batch_fingerprints),
            prompt_template_id=template_id,
            skipped=skipped,
            files=library.files,
            bad_files=library.bad_files,
            case_errors=library.case_errors,
            extra={
                "evidence_version": 2,
                "incomplete_evidence_records": sum(bool(record["provenance"]["incomplete_evidence"]) for record in records),
                "format": args.format,
                "case_ids": sorted(trusted.case_ids),
                "evidence_keys": sorted(trusted.evidence_keys),
                "session_keys": sorted(trusted.session_keys),
                "session_clusters": sorted(trusted.session_clusters),
                "parent_case_ids": sorted(trusted.parent_case_ids),
                "parent_fingerprints": sorted(trusted.parent_fingerprints),
            },
        )
        _data_written, manifest_written = write_export_pair(
            output, records, manifest, inputs=library.read_files
        )
    except TrainingExportError as error:
        print(f"导出失败：{error}")
        return 2
    print(f"已写入 {len(records)} 条 → {output}")
    print(f"manifest → {manifest_written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
