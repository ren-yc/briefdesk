"""顺序会话流端到端回放评测（独立隔离子进程 + 单 DB 生命周期）。

面向真实群聊连续消息流的串联评测：输入按时间正序排列的会话消息流与期望终态
卡片集合，在完全隔离的临时库上驱动真实生产管道（入口短句硬预滤 → 连发聚合 →
孤立短句跳过 → classify → dedup → merge），核对终态卡片集合、连发聚合完整率与
噪声泄漏数。基准 CLI 的 `--replay` 在回放完成后打印汇总并写入 `replay-<run_id>.json`，
不显示普通模式的每五例进度，也不支持 `--charts`。

为什么必须经独立子进程运行：
1. `briefdesk.db` 为模块级单连接单例，且 `close_db()` 会永久置 `_db_closed=True`
   （不可在同进程重复打开）；在已有生产连接的进程内只改 `config.db_path` 不会切库；
2. 父进程为每份数据集启动独立子进程，将数据、缓存和设置文件指向临时目录，
   从子进程环境移除继承的 `DB_PATH`，将 `PLUGINS` 和 `PLUGINS_REQUIRED` 均设为 `[]`。
   子进程在首次打开数据库前核验 `--db` 并将 `config.db_path` 改指该临时库，
   进程内采用「一次打开 DB → 例间清表重建 → 结束一次关闭」的单生命周期模型。
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import hmac
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiosqlite

from briefdesk import ai_ports, ai_roles, paths, stages
from briefdesk import db as core_db
from briefdesk.config import config
from briefdesk.context import reset_context_runtime_state
from briefdesk.db import (
    _fetchall,
    close_db,
    get_db,
    get_item_member_msg_ids,
)
from briefdesk.pipeline import process_all_batches, set_processing_paused
from briefdesk.plugin.base import PluginContext
from briefdesk.plugins._common.short_filter import should_drop_text_noise
from briefdesk.plugins.benchmark.metrics import ReplayCaseEval, aggregate_replay
from briefdesk.plugins.benchmark.runner import _apply_ai_profile, _StubProvider
from briefdesk.plugins.benchmark.schema import (
    DatasetError,
    ReplayDatasetFile,
    ReplayExpectedCard,
    ReplaySessionCase,
    load_replay_dataset_file,
    parse_replay_cases,
)
from briefdesk.plugins.benchmark.supervisor import _child_env
from briefdesk.sources_base import ConnectionStatus, SourceClient
from briefdesk.types import ClassifyOutcome, InternalMessage

logger = logging.getLogger(__name__)

_REPLAY_FORCED_ENV = {
    "EMBED_API_BASE": "", "EMBED_MODEL": "", "EMBED_API_KEY": "",
    "CONTEXT_SHADOW_ENABLED": "false", "CONTEXT_RECALL_THRESHOLD": "-1",
    "CONTEXT_ATTACH_THRESHOLD": "-1",
}
_CARD_TEXT_COLUMNS = (
    "source", "source_msg_id", "session_id", "category", "title", "key_info",
    "source_quote", "source_group", "subject", "sender_name", "content_hash",
    "image_urls", "article_url", "start", "end", "extra_times", "remind_at",
)


def card_projection_digest(row, member_msg_ids) -> str:
    """card-projection-v1：保留数据库业务类型与 TEXT 字面，只输出摘要。"""
    payload = {k: row[k] if row[k] is not None else "" for k in _CARD_TEXT_COLUMNS}
    payload.update({k: row[k] for k in ("msg_time", "is_verified")})
    payload["member_msg_ids"] = sorted({str(v) for v in member_msg_ids})
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


_REPLAY_TABLES_TO_CLEAR: tuple[str, ...] = (
    "message_context_meta",
    "session_context_stats",
    "burst_members",
    "item_embeddings",
    "items",
    "enriched_messages",
    "processed_messages",
    "raw_messages",
    "sessions",
    "categories",
)


class _ReplaySourceClient(SourceClient):
    """按消息源隔离的最小只读伪客户端（避免多源回放被单个 client.name 改写来源）。"""

    def __init__(self, source_name: str) -> None:
        self.name = source_name or "bench"
        self.display_name = self.name
        self.connection_status: ConnectionStatus = "online"

    async def download_media(self, url: str) -> bytes:
        del url
        return b""

    async def close(self) -> None:
        return None


@dataclass(frozen=True)
class _ActualReplayCard:
    item_id: str
    category: str
    title: str
    source_quote: str
    start: str
    end: str
    member_msg_ids: frozenset[str]
    digest: str = field(default="", compare=False)


def _card_matches_expected(
    expected: ReplayExpectedCard, actual: _ActualReplayCard
) -> bool:
    if actual.category.strip() != expected.category.strip():
        return False
    req = set(expected.required_msg_ids)
    if not req.issubset(actual.member_msg_ids):
        return False
    forb = set(expected.forbidden_msg_ids)
    if forb and (forb & actual.member_msg_ids):
        return False
    haystack = f"{actual.title}\n{actual.source_quote}"
    for kw in expected.keywords:
        if kw and kw not in haystack:
            return False
    if expected.start and actual.start != expected.start:
        return False
    return not (expected.end and actual.end != expected.end)


def _max_bipartite_matches(
    expected_cards: list[ReplayExpectedCard],
    actual_cards: list[_ActualReplayCard],
) -> int:
    """精确最大二分匹配：每张期望卡与终态卡最多一对一配对。"""
    if not expected_cards or not actual_cards:
        return 0
    adj: list[list[int]] = [
        [
            a_idx
            for a_idx, act in enumerate(actual_cards)
            if _card_matches_expected(exp, act)
        ]
        for exp in expected_cards
    ]
    match_actual: list[int] = [-1] * len(actual_cards)

    def _dfs(e_idx: int, visited: set[int]) -> bool:
        for a_idx in adj[e_idx]:
            if a_idx in visited:
                continue
            visited.add(a_idx)
            if match_actual[a_idx] == -1 or _dfs(match_actual[a_idx], visited):
                match_actual[a_idx] = e_idx
                return True
        return False

    matched = 0
    for e_idx in range(len(expected_cards)):
        if _dfs(e_idx, set()):
            matched += 1
    return matched


def evaluate_replay_case(
    case: ReplaySessionCase, actual_cards: list[_ActualReplayCard]
) -> ReplayCaseEval:
    """将单条会话流回放的终态卡片集与期望卡片集比对，产出评估记录。"""
    matched = _max_bipartite_matches(case.expected_cards, actual_cards)
    burst_expected = 0
    burst_intact = 0
    for exp in case.expected_cards:
        req = set(exp.required_msg_ids)
        if len(req) >= 2:
            burst_expected += 1
            if any(req.issubset(act.member_msg_ids) for act in actual_cards):
                burst_intact += 1
    all_card_members: set[str] = set()
    for act in actual_cards:
        all_card_members.update(act.member_msg_ids)
    noise_leaks = len(all_card_members.intersection(case.expected_excluded_msg_ids))
    return ReplayCaseEval(
        case_id=case.id,
        expected_cards=len(case.expected_cards),
        actual_cards=len(actual_cards),
        matched_cards=matched,
        burst_expected=burst_expected,
        burst_intact=burst_intact,
        noise_leak_count=noise_leaks,
    )


async def _clear_replay_tables(db: aiosqlite.Connection) -> None:
    # 管道还会通过单例取库。删除前复核本例使用的连接和当前单例，不能只相信启动时的配置。
    await _validate_worker_state(Path(config.db_path), db)
    for table in _REPLAY_TABLES_TO_CLEAR:
        # 只核验过 main，不能在缺表时让 SQLite 找到附加库中的同名表。
        cursor = await db.execute(f"DELETE FROM main.{table}")
        await cursor.close()
    await db.commit()


async def _seed_replay_sessions(db: aiosqlite.Connection, messages: list[InternalMessage]) -> None:
    """在隔离库中播种并启用本用例全部 (source, session_id)，避免空启用会话集全滤。"""
    seen: dict[tuple[str, str], str] = {}
    for m in messages:
        key = (m.source or "bench", m.session_id)
        if key not in seen:
            seen[key] = m.group_name or m.session_id or "replay-group"
    for (src, sid), name in seen.items():
        await db.execute(
            "INSERT OR REPLACE INTO sessions (source, session_id, name, is_group, enabled) "
            "VALUES (?, ?, ?, 1, 1)",
            (src, sid, name),
        )
    await db.commit()


async def _collect_actual_cards(db: aiosqlite.Connection) -> list[_ActualReplayCard]:
    rows = await _fetchall(
        db,
        "SELECT * FROM items WHERE is_verified >= 0 ORDER BY msg_time ASC, rowid ASC",
    )
    ids = [str(r["id"]) for r in rows]
    members_map = await get_item_member_msg_ids(ids)
    cards: list[_ActualReplayCard] = []
    for r in rows:
        iid = str(r["id"])
        src_mid = str(r["source_msg_id"] or "")
        members = set(members_map.get(iid, ()))
        if src_mid:
            members.add(src_mid)
        cards.append(
            _ActualReplayCard(
                item_id=iid,
                category=str(r["category"] or ""),
                title=str(r["title"] or ""),
                source_quote=str(r["source_quote"] or ""),
                start=str(r["start"] or ""),
                end=str(r["end"] or ""),
                member_msg_ids=frozenset(members),
                digest=card_projection_digest(r, members),
            )
        )
    return cards


def _split_contiguous_by_source(
    messages: list[InternalMessage],
) -> list[tuple[str, list[InternalMessage]]]:
    """保持全局正序，将连续同源消息分组交给对应源 client，不篡改消息 source 身份。"""
    chunks: list[tuple[str, list[InternalMessage]]] = []
    for m in messages:
        src = m.source or "bench"
        if chunks and chunks[-1][0] == src:
            chunks[-1][1].append(m)
        else:
            chunks.append((src, [m]))
    return chunks


async def _classify_replay_batch(
    messages: list[InternalMessage],
    vision_images: dict[tuple[str, str], list[bytes]] | None = None,
) -> ClassifyOutcome:
    """在生产管道完成连发聚合后，按条数和真实提示预算顺序分类全部单元。"""
    from briefdesk.plugins.classify import engine as classify_engine

    combined = ClassifyOutcome([], [])
    offset = 0
    while offset < len(messages):
        batch = messages[offset : offset + 50]
        _, dropped = classify_engine._build_user_message_ex(classify_engine._group_messages(batch))
        if dropped:
            # 从首个超预算单元处切开，后续单元下一批处理；单条仍超限则保留
            # 生产失败语义，不以无限重试掩盖无法完成的回放。回归：
            # test_replay_long_source_finishes_budgeted_batches_without_splitting_bursts。
            batch = batch[:max(1, min(dropped))]
        outcome = await classify_engine.classify_batch(batch, vision_images=vision_images)
        combined.results.extend(
            dataclasses.replace(result, msg_index=result.msg_index + offset) for result in outcome.results
        )
        combined.failed.extend(index + offset for index in outcome.failed)
        combined.time_indexes.extend(index + offset for index in outcome.time_indexes)
        combined.observations.extend(
            dataclasses.replace(observation, msg_index=observation.msg_index + offset)
            for observation in outcome.observations
        )
        offset += len(batch)
    return combined


async def _run_single_replay_case_inner(
    case: ReplaySessionCase,
    dataset: ReplayDatasetFile,
    *,
    worker_conn: aiosqlite.Connection | None = None,
    card_evidence: list[dict[str, Any]] | None = None,
) -> ReplayCaseEval:
    if worker_conn is None:
        raise RuntimeError("逐例回放必须提供已校验的 worker 连接")

    from briefdesk.plugins.classify.plugin import ClassifyPlugin
    from briefdesk.plugins.dedup.engine import DedupEngine
    from briefdesk.plugins.dedup.plugin import DedupPlugin
    from briefdesk.plugins.merge.plugin import MergePlugin

    await _clear_replay_tables(worker_conn)
    if dataset.categories:
        from briefdesk.plugins.benchmark.providers import _replace_categories

        await _replace_categories(worker_conn, dataset.categories)
    else:
        await core_db._seed_default_categories(worker_conn)
    internal_msgs = [m.to_internal() for m in case.messages]
    await _seed_replay_sessions(worker_conn, internal_msgs)

    # 干净隔离的阶段注册表与上下文：仅装配核心三阶段（classify/dedup/merge），
    # 不加载 OCR/RAG/benchmark/外部插件，不继承生产暂停状态或旧缓存。
    set_processing_paused(False)
    stages.reset()
    dedup_engine = DedupEngine()

    async def _noop_publish(_event: str, _payload: Any) -> None:
        return None

    def _noop_subscribe(_event: str, _handler: Any) -> None:
        return None

    def _noop_source(_runtime: Any) -> None:
        return None

    pctx = PluginContext(
        config=config,
        publish_event=_noop_publish,
        subscribe_event=_noop_subscribe,
        register_source=_noop_source,
        register_stage=stages.register_stage,
        dedup=dedup_engine,
    )
    stages.set_context(pctx)

    classify_plugin = ClassifyPlugin()
    classify_plugin._classify_batch = _classify_replay_batch
    classify_plugin._ctx = pctx
    dedup_plugin = DedupPlugin()
    dedup_plugin._engine = dedup_engine
    merge_plugin = MergePlugin()
    stages.register_stage(classify_plugin)
    stages.register_stage(dedup_plugin)
    stages.register_stage(merge_plugin)

    try:
        await dedup_engine.ensure_cache()
        # 按三源入口同口径先执行短句硬丢弃预滤，放行有效短句与常规消息进入真实管道
        kept = [
            m
            for m in internal_msgs
            if m.image_urls or not should_drop_text_noise(m.content)
        ]
        chunks = _split_contiguous_by_source(kept)
        for src, chunk in chunks:
            client = _ReplaySourceClient(src)
            succeeded = await process_all_batches(
                chunk,
                client,
                # 整段先参与生产连发聚合；分类大小由 _classify_replay_batch 限制。
                batch_size=max(len(chunk), 50),
                origin="replay",
            )
            if not succeeded:
                raise RuntimeError("生产管道明确返回失败，不能作为正常空卡结果")
        # 管道有产出也可能留下待回填消息。隔离库例间清表，正常过滤不会留下未处理行。
        for src in dict.fromkeys(src for src, _ in chunks):
            if await core_db.get_oldest_unprocessed_by_session(src):
                raise RuntimeError("回放不完整：仍有未处理消息，不能按终态卡片计分")
        actual_cards = await _collect_actual_cards(worker_conn)
        if card_evidence is not None:
            card_evidence.append({"case_id": case.id,
                                  "actual_card_digests": sorted(c.digest for c in actual_cards)})
        return evaluate_replay_case(case, actual_cards)
    finally:
        await dedup_plugin.teardown()
        stages.reset()


async def _run_single_replay_case(
    case: ReplaySessionCase, dataset: ReplayDatasetFile, *,
    worker_conn: aiosqlite.Connection | None = None,
    card_evidence: list[dict[str, Any]] | None = None,
) -> ReplayCaseEval:
    if worker_conn is None:
        raise RuntimeError("逐例回放必须提供已校验的 worker 连接")
    # reset 同样会撤销运行时与公告，必须先确认该连接属于隔离 worker。
    await _validate_worker_state(Path(config.db_path), worker_conn)
    try:
        return await _run_single_replay_case_inner(
            case, dataset, worker_conn=worker_conn, card_evidence=card_evidence)
    finally:
        await reset_context_runtime_state(connection=worker_conn)


def _validate_worker_paths(raw_db_path: Path) -> Path:
    """在访问连接或修改配置前核验独占 worker 授权与全部写入目录。"""
    raw_root = os.environ.get("BRIEFDESK_REPLAY_ROOT", "").strip()
    token = os.environ.get("BRIEFDESK_REPLAY_TOKEN", "").strip()
    if not raw_root or not token:
        raise RuntimeError("replay worker 只能由隔离入口启动（缺少临时目录授权上下文）")
    root = Path(raw_root)
    marker = root / ".replay_owned"
    if root.is_symlink() or marker.is_symlink():
        raise RuntimeError("replay 授权目录或令牌不得为符号链接")
    root = root.resolve()
    if not marker.is_file() or marker.stat().st_nlink != 1:
        raise RuntimeError("replay 临时目录缺少独占所有权令牌")
    if not hmac.compare_digest(marker.read_text(encoding="utf-8").strip(), token):
        raise RuntimeError("replay worker 临时目录所有权令牌校验失败")
    if raw_db_path.is_symlink():
        raise RuntimeError("replay 数据库不得为符号链接")
    target = raw_db_path.resolve()
    if target == root or not target.is_relative_to(root):
        raise RuntimeError("replay 数据库必须位于受控隔离根目录内")
    if target.exists() and target.stat().st_nlink != 1:
        raise RuntimeError("replay 数据库不是独占文件（存在多个硬链接）")
    for key, name in (
        ("BRIEFDESK_DATA_DIR", "data"),
        ("BRIEFDESK_CACHE_DIR", "cache"),
        ("BRIEFDESK_SETTINGS_FILE", "settings.env"),
    ):
        value = os.environ.get(key, "")
        if not value or Path(value).is_symlink() or Path(value).resolve() != root / name:
            raise RuntimeError(f"replay {key} 不属于受控隔离目录")
    if os.environ.get("PLUGINS") != "[]" or os.environ.get("PLUGINS_REQUIRED") != "[]":
        raise RuntimeError("replay worker 必须禁用可选插件")
    if os.environ.get("AI_PSEUDONYMIZE_NAMES") != "off":
        raise RuntimeError("replay worker 必须禁用真实名称注册表")
    return target


async def _assert_connection_path(conn: aiosqlite.Connection, target: Path) -> None:
    """配置值不能证明单例归属；以 SQLite 实际打开的 main 文件为准。"""
    rows = await _fetchall(conn, "PRAGMA database_list")
    main_files = [str(row[2]) for row in rows if row[1] == "main"]
    if len(main_files) != 1 or not main_files[0] or Path(main_files[0]).resolve() != target:
        raise RuntimeError("replay 拒绝复用非隔离数据库连接")
    if not target.is_file() or target.stat().st_nlink != 1:
        raise RuntimeError("replay 实际数据库不是独占临时文件")


def _validate_worker_config() -> None:
    """环境授权不能替代已导入配置；拒绝会访问真实注册表或可选插件的内存配置。"""
    if config.ai_pseudonymize_names != "off" or config.plugins or config.plugins_required:
        raise RuntimeError("replay 实际配置未禁用名称注册表或可选插件")
    if (config.embed_api_base != "" or config.embed_model != ""
            or config.context_shadow_enabled is not False
            or config.context_recall_threshold != -1.0 or config.context_attach_threshold != -1.0):
        raise RuntimeError("replay 实际配置未禁用嵌入或关联影子")


async def _validate_worker_state(raw_db_path: Path, conn: aiosqlite.Connection | None) -> Path:
    """启动时主连接可尚未打开；逐例执行时必须仍是 worker 已确认的同一连接。"""
    target = _validate_worker_paths(raw_db_path)
    embed = core_db._embed_db
    for existing in (conn, embed):
        if existing is not None:
            await _assert_connection_path(existing, target)
    _validate_worker_config()
    if core_db._db_closed or core_db._db is not conn or core_db._embed_db is not embed:
        raise RuntimeError("replay worker 数据库连接已关闭或被替换")
    return target


async def _open_worker_connection() -> aiosqlite.Connection:
    target = await _validate_worker_state(Path(config.db_path), core_db._db)
    conn = await get_db()
    await _assert_connection_path(conn, target)
    return conn


async def _run_replay_worker(
    dataset_path: str | Path,
    *,
    ai_provider: str = "real",
) -> dict[str, Any]:
    """在已隔离的 worker 进程内执行整个 replay 数据集（单 DB 生命周期，例间清表）。"""
    conn = await _open_worker_connection()
    previous_ai = ai_ports.get_ai()
    try:
        # 与 runner._run 同口径：先应用父进程经 BRIEFDESK_BENCH_AI_PROFILE 下传的角色档案，
        # 防止仅靠非密钥 env 显式化默认并发值导致未启用的 judge/gen 角色漂移为 active=True。
        _apply_ai_profile()
        dataset = load_replay_dataset_file(dataset_path)
        cases = parse_replay_cases(dataset)
        if ai_provider == "stub":
            ai_ports.set_ai(_StubProvider())
        elif ai_provider == "real":
            from briefdesk.plugins.ai_provider.engine import Provider

            ai_ports.set_ai(Provider())
        else:
            raise DatasetError(f"未知 ai_provider={ai_provider!r}（仅支持 real/stub）")

        if ai_ports.is_embedding_enabled():
            raise RuntimeError("replay 嵌入端口仍启用")
        started = time.monotonic()
        evidence: list[dict[str, Any]] = []
        evals: list[ReplayCaseEval] = []
        for case in cases:
            try:
                ev = await _run_single_replay_case(case, dataset, worker_conn=conn, card_evidence=evidence)
            except Exception as exc:  # noqa: BLE001 — 单会话异常不中断其余会话
                logger.warning("replay 用例 %s 运行失败: %s", case.id, exc)
                ev = ReplayCaseEval(
                    case_id=case.id,
                    expected_cards=len(case.expected_cards),
                    error=f"{type(exc).__name__}: {exc}",
                )
            if len(evidence) < len(evals) + 1:
                evidence.append({"case_id": case.id, "actual_card_digests": []})
            evals.append(ev)
        elapsed = round(time.monotonic() - started, 3)
        return {
            "run_id": uuid.uuid4().hex[:12],
            "feature": "replay",
            "dataset": str(dataset_path),
            "ai_provider": ai_provider,
            "model": config.ai_model,
            "reasoning_effort": config.ai_reasoning_effort,
            "ai_roles": ai_roles.role_report_snapshot(config),
            "realtime_burst_debounce_seconds": config.realtime_burst_debounce_seconds,
            "pipeline_settings": {
                "realtime_burst_debounce_seconds": config.realtime_burst_debounce_seconds,
                "context_shadow_enabled": config.context_shadow_enabled,
                "ignore_self": config.ignore_self,
                "merge_window_minutes": config.merge_window_minutes,
                "merge_max_candidates": config.merge_max_candidates,
            },
            "elapsed_sec": elapsed,
            "summary": aggregate_replay(evals),
            "cases": [dataclasses.asdict(e) for e in evals],
            "card_evidence": evidence,
        }
    finally:
        ai_ports.set_ai(previous_ai)


def _resolve_replay_files(target: str | Path) -> list[Path]:
    p = Path(target)
    if p.is_file():
        return [p]
    if p.is_dir():
        files = sorted(
            f
            for f in p.glob("*.json")
            if f.is_file() and not f.name.endswith(".manifest.json")
        )
        matched: list[Path] = []
        for f in files:
            try:
                raw = json.loads(f.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            is_report = isinstance(raw, dict) and (
                raw.get("schema") == "replay-report-v1"
                or (isinstance(raw.get("run_id"), str) and isinstance(raw.get("summary"), dict) and "dataset" in raw and "ai_provider" in raw)
            )
            if isinstance(raw, dict) and raw.get("feature") == "replay" and not is_report:
                matched.append(f)
        if not matched:
            raise DatasetError(f"目录 {p} 下未找到 feature='replay' 的回放数据集文件")
        return matched
    raise DatasetError(f"回放路径不存在: {p}")


def run_replay_dataset_isolated(
    target: str | Path,
    *,
    ai_provider: str = "real",
    model: str | None = None,
    reasoning_effort: str | None = None,
    out_dir: str | Path | None = None,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """通过独立隔离子进程运行顺序会话流回放，绝不触碰父进程数据库连接或生产数据目录。"""
    files = _resolve_replay_files(target)
    all_case_dicts: list[dict[str, Any]] = []
    all_card_evidence: list[dict[str, Any]] = []
    per_file_datasets: list[str] = []
    ai_settings: dict[str, Any] = {}
    started = time.monotonic()

    debounce_seconds = config.realtime_burst_debounce_seconds
    requested_pipeline_settings = {
        "context_shadow_enabled": False,
        "realtime_burst_debounce_seconds": debounce_seconds,
        "ignore_self": config.ignore_self,
        "merge_window_minutes": config.merge_window_minutes,
        "merge_max_candidates": config.merge_max_candidates,
    }
    pipeline_settings: dict[str, Any] | None = None
    with tempfile.TemporaryDirectory(prefix="bench-replay-") as tmp:
        tmp_path = Path(tmp)
        isolated_data = tmp_path / "data"
        isolated_cache = tmp_path / "cache"
        isolated_settings = tmp_path / "settings.env"
        isolated_data.mkdir(parents=True, exist_ok=True)
        isolated_cache.mkdir(parents=True, exist_ok=True)
        isolated_settings.write_text("", encoding="utf-8")
        isolated_db = tmp_path / "replay-0.sqlite"
        resolved_isolated = isolated_db.resolve()
        if resolved_isolated in {
            Path(config.db_path).resolve(),
            paths.database_path().resolve(),
        }:
            raise RuntimeError("replay 临时库路径与生产库重合，拒绝执行")
        owned_token = uuid.uuid4().hex
        (tmp_path / ".replay_owned").write_text(owned_token, encoding="utf-8")

        # 与 supervisor._child_env() 同口径透传父进程当前生效的非密钥 AI/角色/阈值配置，
        # 同时把数据/缓存/暂存设置文件全部指向隔离临时目录，防止设置页配置丢失或触碰真实目录。
        env = _child_env()
        # 只覆盖子进程主通道。角色档案保留原始值，由 worker 在新主通道上解析继承关系。
        if model is not None:
            env["AI_MODEL"] = model
        if reasoning_effort is not None:
            env["AI_REASONING_EFFORT"] = reasoning_effort
        env.pop("DB_PATH", None)
        env["BRIEFDESK_DATA_DIR"] = str(isolated_data)
        env["BRIEFDESK_CACHE_DIR"] = str(isolated_cache)
        env["BRIEFDESK_SETTINGS_FILE"] = str(isolated_settings)
        env["PLUGINS"] = "[]"
        env["PLUGINS_REQUIRED"] = "[]"
        env["AI_PSEUDONYMIZE_NAMES"] = "off"
        env.update(_REPLAY_FORCED_ENV)
        env["PYTHONUTF8"] = "1"
        env["BRIEFDESK_REPLAY_ROOT"] = str(tmp_path.resolve())
        env["BRIEFDESK_REPLAY_TOKEN"] = owned_token
        env["REALTIME_BURST_DEBOUNCE_SECONDS"] = str(debounce_seconds)
        for key in ("ignore_self", "merge_window_minutes", "merge_max_candidates"):
            env[key.upper()] = str(requested_pipeline_settings[key]).lower()

        for idx, ds_file in enumerate(files):
            isolated_db = tmp_path / f"replay-{idx}.sqlite"
            out_json = tmp_path / f"replay-out-{idx}.json"
            cmd = [
                sys.executable,
                "-m",
                "briefdesk.plugins.benchmark.replay",
                "--dataset",
                str(ds_file),
                "--db",
                str(isolated_db),
                "--ai-provider",
                ai_provider,
                "--out-json",
                str(out_json),
            ]
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(
                    f"replay 隔离子进程失败（exit={proc.returncode}，数据集={ds_file}）:\n{detail}"
                )
            sub_payload = json.loads(out_json.read_text(encoding="utf-8"))
            snapshot = {key: sub_payload[key] for key in ("model", "reasoning_effort", "ai_roles")}
            if ai_settings and ai_settings != snapshot:
                raise RuntimeError("各回放数据集的生效 AI 配置不一致，无法合并报告")
            ai_settings = snapshot
            worker_settings = sub_payload.get("pipeline_settings")
            if (worker_settings != requested_pipeline_settings
                    or any(type(worker_settings[k]) is not type(v)
                           for k, v in requested_pipeline_settings.items())):
                raise RuntimeError("回放 worker 的生效管道设置与冻结请求不一致")
            evidence = sub_payload.get("card_evidence")
            cases = sub_payload.get("cases")
            if (not isinstance(evidence, list) or not isinstance(cases, list)
                    or len(evidence) != len(cases)
                    or any(not isinstance(c, dict) or not isinstance(e, dict)
                           or set(e) != {"case_id", "actual_card_digests"}
                           or e.get("case_id") != c.get("case_id")
                           or not isinstance(e.get("actual_card_digests"), list)
                           or any(not isinstance(d, str) or len(d) != 24
                                  or any(ch not in "0123456789abcdef" for ch in d)
                                  for d in e["actual_card_digests"])
                           or e["actual_card_digests"] != sorted(e["actual_card_digests"])
                           for e, c in zip(evidence, cases))):
                raise RuntimeError("回放缺少同序终态卡片证据")
            all_card_evidence.extend(evidence)
            if pipeline_settings is not None and pipeline_settings != worker_settings:
                raise RuntimeError("各回放数据集的生效管道设置不一致，无法合并报告")
            pipeline_settings = dict(worker_settings)
            per_file_datasets.append(str(ds_file))
            all_case_dicts.extend(sub_payload.get("cases") or [])

    if pipeline_settings is None:
        raise RuntimeError("回放未返回管道设置，无法生成报告")
    eval_objs = [ReplayCaseEval(**c) for c in all_case_dicts]
    payload: dict[str, Any] = {
        "schema": "replay-report-v1",
        "run_id": uuid.uuid4().hex[:12],
        "feature": "replay",
        "dataset": per_file_datasets[0] if len(per_file_datasets) == 1 else per_file_datasets,
        "ai_provider": ai_provider,
        **ai_settings,
        "realtime_burst_debounce_seconds": pipeline_settings["realtime_burst_debounce_seconds"],
        "pipeline_settings": pipeline_settings,
        "elapsed_sec": round(time.monotonic() - started, 3),
        "summary": aggregate_replay(eval_objs),
        "cases": all_case_dicts,
        "card_evidence": all_card_evidence,
    }
    if out_dir is not None:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        target_file = out_path / f"replay-{payload['run_id']}.json"
        target_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        payload["report_path"] = str(target_file)
    return payload


def _reconfigure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                logger.debug("replay 流不支持 UTF-8 重配，沿用默认编码")


def main(argv: list[str] | None = None) -> int:
    _reconfigure_utf8()
    parser = argparse.ArgumentParser(
        prog="python -m briefdesk.plugins.benchmark.replay",
        description="顺序会话流回放隔离 worker 入口",
    )
    parser.add_argument("--dataset", required=True, help="replay 数据集 JSON 路径")
    parser.add_argument("--db", required=True, help="独立临时 SQLite 数据库路径")
    parser.add_argument(
        "--ai-provider",
        choices=("real", "stub"),
        default="real",
        help="AI 供应商模式（默认 real）",
    )
    parser.add_argument("--out-json", required=True, help="结果 JSON 写出路径")
    args = parser.parse_args(argv)

    raw_db_path = Path(args.db)
    if raw_db_path.is_symlink():
        print(
            f"错误: --db ({raw_db_path}) 不得为符号链接，拒绝访问数据库",
            file=sys.stderr,
        )
        return 2
    target_db = raw_db_path.resolve()
    raw_root = os.environ.get("BRIEFDESK_REPLAY_ROOT", "").strip()
    token = os.environ.get("BRIEFDESK_REPLAY_TOKEN", "").strip()
    if not raw_root or not token:
        print(
            "错误: replay worker 只能由隔离入口 run_replay_dataset_isolated 启动"
            "（缺少独占临时目录授权上下文）",
            file=sys.stderr,
        )
        return 2
    root_dir = Path(raw_root).resolve()
    marker_path = root_dir / ".replay_owned"
    try:
        marker_token = (
            marker_path.read_text(encoding="utf-8").strip()
            if marker_path.is_file()
            else ""
        )
    except OSError:
        marker_token = ""
    if not marker_token or not hmac.compare_digest(marker_token, token):
        print(
            "错误: replay worker 临时目录所有权令牌校验失败，拒绝访问数据库",
            file=sys.stderr,
        )
        return 2
    if target_db == root_dir or not target_db.is_relative_to(root_dir):
        print(
            f"错误: --db ({target_db}) 必须位于受控隔离根目录 ({root_dir}) 内",
            file=sys.stderr,
        )
        return 2
    protected_dbs = {
        Path(config.db_path).resolve(),
        paths.database_path().resolve(),
    }
    if target_db in protected_dbs:
        print(
            f"错误: --db ({target_db}) 不得与默认生产库路径重合",
            file=sys.stderr,
        )
        return 2
    # 文件实体级防撞：Path.resolve() 无法识别硬链接，须校验 st_nlink 与 samefile，
    # 防止在授权根目录内通过硬链接别名指向生产库并执行清表。
    if target_db.exists():
        try:
            st = os.stat(target_db)
            if st.st_nlink > 1:
                print(
                    f"错误: --db ({target_db}) 存在多个硬链接（st_nlink={st.st_nlink}），"
                    "拒绝访问非独占临时库",
                    file=sys.stderr,
                )
                return 2
            for protected in protected_dbs:
                if protected.exists() and os.path.samefile(target_db, protected):
                    print(
                        f"错误: --db ({target_db}) 与生产库 ({protected}) 为同一文件实体",
                        file=sys.stderr,
                    )
                    return 2
        except OSError as exc:
            print(
                f"错误: 无法核验 --db ({target_db}) 文件实体安全性：{exc}",
                file=sys.stderr,
            )
            return 2

    async def _run_and_close() -> dict[str, Any]:
        target = await _validate_worker_state(raw_db_path, core_db._db)
        config.db_path = str(target)
        try:
            return await _run_replay_worker(
                args.dataset, ai_provider=args.ai_provider
            )
        finally:
            await close_db()

    try:
        payload = asyncio.run(_run_and_close())
    except DatasetError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"内部错误: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 4

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
