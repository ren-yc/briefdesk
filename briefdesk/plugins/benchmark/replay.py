"""顺序会话流端到端回放评测（独立隔离子进程 + 单 DB 生命周期）。

面向真实群聊连续消息流的串联评测：输入按时间正序排列的会话消息流与期望终态
卡片集合，在完全隔离的临时库上驱动真实生产管道（入口短句硬预滤 → 连发聚合 →
孤立短句跳过 → classify → dedup → merge），核对终态卡片集合、连发聚合完整率与
噪声泄漏数。

为什么必须经独立子进程运行：
1. `briefdesk.db` 为模块级单连接单例，且 `close_db()` 会永久置 `_db_closed=True`
   （不可在同进程重复打开）；在已有生产连接的进程内只改 `config.db_path` 不会切库；
2. 独立子进程首次访问数据库前即通过独占临时 `BRIEFDESK_DATA_DIR` / `DB_PATH` /
   `PLUGINS=""` 隔离全部全局状态（生产暂停门闸、SSE 订阅、可选插件、名称注册表），
   进程内采用「一次打开 DB → 例间清表重建 → 结束一次关闭」的单生命周期模型。
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hmac
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from briefdesk import ai_ports, paths, stages
from briefdesk.config import config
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
from briefdesk.plugins.benchmark.providers import prepare_scratch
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
from briefdesk.types import InternalMessage

logger = logging.getLogger(__name__)

_REPLAY_TABLES_TO_CLEAR: tuple[str, ...] = (
    "burst_members",
    "item_embeddings",
    "items",
    "enriched_messages",
    "processed_messages",
    "raw_messages",
    "sessions",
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
        if len(exp.required_msg_ids) >= 2:
            burst_expected += 1
            req = set(exp.required_msg_ids)
            if any(req.issubset(act.member_msg_ids) for act in actual_cards):
                burst_intact += 1
    all_card_members: set[str] = set()
    for act in actual_cards:
        all_card_members.update(act.member_msg_ids)
    noise_leaks = sum(
        1 for mid in case.expected_excluded_msg_ids if mid in all_card_members
    )
    return ReplayCaseEval(
        case_id=case.id,
        expected_cards=len(case.expected_cards),
        actual_cards=len(actual_cards),
        matched_cards=matched,
        burst_expected=burst_expected,
        burst_intact=burst_intact,
        noise_leak_count=noise_leaks,
    )


async def _clear_replay_tables() -> None:
    db = await get_db()
    for table in _REPLAY_TABLES_TO_CLEAR:
        cursor = await db.execute(f"DELETE FROM {table}")
        await cursor.close()
    await db.commit()


async def _seed_replay_sessions(messages: list[InternalMessage]) -> None:
    """在隔离库中播种并启用本用例全部 (source, session_id)，避免空启用会话集全滤。"""
    db = await get_db()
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


async def _collect_actual_cards() -> list[_ActualReplayCard]:
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT id, category, title, COALESCE(source_quote, '') AS source_quote, "
        "COALESCE(source_msg_id, '') AS source_msg_id, "
        "COALESCE(start, '') AS start, COALESCE(end, '') AS end "
        "FROM items WHERE is_verified >= 0 ORDER BY msg_time ASC, rowid ASC",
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


async def _run_single_replay_case(
    case: ReplaySessionCase,
    dataset: ReplayDatasetFile,
) -> ReplayCaseEval:
    from briefdesk.plugins.classify import engine as classify_engine
    from briefdesk.plugins.classify.plugin import ClassifyPlugin
    from briefdesk.plugins.dedup.engine import DedupEngine
    from briefdesk.plugins.dedup.plugin import DedupPlugin
    from briefdesk.plugins.merge.plugin import MergePlugin

    await prepare_scratch(dataset.categories)
    await _clear_replay_tables()
    internal_msgs = [m.to_internal() for m in case.messages]
    await _seed_replay_sessions(internal_msgs)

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
    classify_plugin._classify_batch = classify_engine.classify_batch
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
        for src, chunk in _split_contiguous_by_source(kept):
            client = _ReplaySourceClient(src)
            await process_all_batches(
                chunk,
                client,
                batch_size=max(len(chunk), 50),
                origin="replay",
            )
        actual_cards = await _collect_actual_cards()
        return evaluate_replay_case(case, actual_cards)
    finally:
        stages.reset()


async def run_replay_dataset_in_process(
    dataset_path: str | Path,
    *,
    ai_provider: str = "real",
) -> dict[str, Any]:
    """在已隔离的 worker 进程内执行整个 replay 数据集（单 DB 生命周期，例间清表）。"""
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

    started = time.monotonic()
    evals: list[ReplayCaseEval] = []
    for case in cases:
        try:
            ev = await _run_single_replay_case(case, dataset)
        except Exception as exc:  # noqa: BLE001 — 单会话异常不中断其余会话
            logger.warning("replay 用例 %s 运行失败: %s", case.id, exc)
            ev = ReplayCaseEval(
                case_id=case.id,
                expected_cards=len(case.expected_cards),
                error=f"{type(exc).__name__}: {exc}",
            )
        evals.append(ev)
    elapsed = round(time.monotonic() - started, 3)
    return {
        "run_id": uuid.uuid4().hex[:12],
        "feature": "replay",
        "dataset": str(dataset_path),
        "ai_provider": ai_provider,
        "elapsed_sec": elapsed,
        "summary": aggregate_replay(evals),
        "cases": [dataclasses.asdict(e) for e in evals],
    }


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
            if isinstance(raw, dict) and raw.get("feature") == "replay":
                matched.append(f)
        if not matched:
            raise DatasetError(f"目录 {p} 下未找到 feature='replay' 的回放数据集文件")
        return matched
    raise DatasetError(f"回放路径不存在: {p}")


def run_replay_dataset_isolated(
    target: str | Path,
    *,
    ai_provider: str = "real",
    out_dir: str | Path | None = None,
    timeout: float = 600.0,
) -> dict[str, Any]:
    """通过独立隔离子进程运行顺序会话流回放，绝不触碰父进程数据库连接或生产数据目录。"""
    files = _resolve_replay_files(target)
    all_case_dicts: list[dict[str, Any]] = []
    per_file_datasets: list[str] = []
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="bench-replay-") as tmp:
        tmp_path = Path(tmp)
        isolated_data = tmp_path / "data"
        isolated_cache = tmp_path / "cache"
        isolated_settings = tmp_path / "settings.env"
        isolated_data.mkdir(parents=True, exist_ok=True)
        isolated_cache.mkdir(parents=True, exist_ok=True)
        isolated_settings.write_text("", encoding="utf-8")
        isolated_db = tmp_path / "replay.sqlite"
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
        env.pop("DB_PATH", None)
        env["BRIEFDESK_DATA_DIR"] = str(isolated_data)
        env["BRIEFDESK_CACHE_DIR"] = str(isolated_cache)
        env["BRIEFDESK_SETTINGS_FILE"] = str(isolated_settings)
        env["PLUGINS"] = "[]"
        env["PLUGINS_REQUIRED"] = "[]"
        env["AI_PSEUDONYMIZE_NAMES"] = "off"
        env["PYTHONUTF8"] = "1"
        env["BRIEFDESK_REPLAY_ROOT"] = str(tmp_path.resolve())
        env["BRIEFDESK_REPLAY_TOKEN"] = owned_token

        for idx, ds_file in enumerate(files):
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
            per_file_datasets.append(str(ds_file))
            all_case_dicts.extend(sub_payload.get("cases") or [])

    eval_objs = [ReplayCaseEval(**c) for c in all_case_dicts]
    payload: dict[str, Any] = {
        "run_id": uuid.uuid4().hex[:12],
        "feature": "replay",
        "dataset": per_file_datasets[0] if len(per_file_datasets) == 1 else per_file_datasets,
        "ai_provider": ai_provider,
        "elapsed_sec": round(time.monotonic() - started, 3),
        "summary": aggregate_replay(eval_objs),
        "cases": all_case_dicts,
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

    config.db_path = str(target_db)

    async def _run_and_close() -> dict[str, Any]:
        try:
            return await run_replay_dataset_in_process(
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
