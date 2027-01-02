"""从正序原始消息库离线构造会话窗基准候选（只读 DB，零写入生产库）。

用途：打破「只能审批旧系统已命中卡片」的幸存者偏差——直接从 `raw_messages`
（优先回填 `enriched_messages` 富化正文）按 `(source, session_id)` 正序切出
连续会话窗，复用与生产完全同口径的连发聚合参数，构造未经旧系统过滤的
`classify` / `attach` / `replay` 候选文件，再交由 `scripts/mark_benchmark_manual.py`
逐条人工核定（含交互 `e` 键纠偏漏召回为正例、指定附着目标与补齐时间）。

安全与边界：
- 数据库一律以 SQLite 只读 URI（`mode=ro`）打开，绝不写生产库；
- 输出目录强制经 `ensure_outside_repo` 校验，禁止落入仓库工作区；
- 全部候选显式戳 `origin="cards"`（绝不写 `"manual"`）与 `source_kind="real"`；
- `session_cluster` 按固定日历日桶确定性哈希（`compute_session_cluster`），
  不依赖切窗扫描次序，也不暴露原始 `session_id` 明文；
- 已知限制：`raw_messages` 表未持久化 `is_article` 布尔标记，因此有 URL 的文章
  可凭 `article_url` 识别并排除连发聚合，无 URL 的文章无法从 `raw_messages` 还原
  `is_article` 标记。

用法：
  python scripts/build_offline_candidates.py --out-dir <仓外目录> [--window-minutes 15]
  python scripts/build_offline_candidates.py --dry-run [--db-path <sqlite>]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk import paths
from briefdesk.burst import build_burst_units, burst_params_for_debounce
from briefdesk.config import config
from briefdesk.plugins._common.short_filter import should_drop_text_noise
from briefdesk.plugins.benchmark.schema import (
    compute_session_cluster,
)
from briefdesk.plugins.benchmark.store import (
    batch_fingerprint,
    classify_case_identity,
    stable_case_id,
)
from briefdesk.types import InternalMessage
from scripts.export_training_common import (
    TrainingExportError,
    atomic_write_bytes,
    configure_stdio,
    ensure_outside_repo,
)

SUPPORTED_FEATURES: tuple[str, ...] = ("classify", "attach", "replay")


def _parse_since(raw: str | None) -> int | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(text, fmt)))
        except (ValueError, OverflowError):
            continue
    raise ValueError(f"无法解析 --since={raw!r}（支持 epoch 秒或 YYYY-MM-DD[ HH:MM[:SS]]）")


def _open_ro(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise TrainingExportError(f"数据库不存在: {db_path}")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _load_raw_messages(
    conn: sqlite3.Connection,
    *,
    session_ids: Sequence[str] = (),
    since: int | None = None,
) -> list[dict[str, Any]]:
    if not _table_exists(conn, "raw_messages"):
        raise TrainingExportError("数据库缺少 raw_messages 表")
    has_enriched = _table_exists(conn, "enriched_messages")
    enriched_map: dict[tuple[str, str], str] = {}
    if has_enriched:
        for erow in conn.execute(
            "SELECT source, msg_id, content FROM enriched_messages WHERE content IS NOT NULL AND content != ''"
        ):
            enriched_map[(str(erow["source"] or ""), str(erow["msg_id"] or ""))] = str(
                erow["content"]
            )

    cols = {
        str(r["name"])
        for r in conn.execute("PRAGMA table_info(raw_messages)").fetchall()
    }
    select_parts = [
        "rowid",
        "source",
        "msg_id",
        "session_id",
        "COALESCE(group_name, '') AS group_name",
        "COALESCE(sender_name, '') AS sender_name",
        "COALESCE(sender_id, '') AS sender_id",
        "COALESCE(content, '') AS content",
        "COALESCE(timestamp, 0) AS timestamp",
        "COALESCE(article_url, '') AS article_url"
        if "article_url" in cols
        else "'' AS article_url",
        "COALESCE(reply_to_msg_id, '') AS reply_to_msg_id"
        if "reply_to_msg_id" in cols
        else "'' AS reply_to_msg_id",
        "COALESCE(reply_quote, '') AS reply_quote"
        if "reply_quote" in cols
        else "'' AS reply_quote",
    ]
    clauses: list[str] = []
    params: list[Any] = []
    if session_ids:
        placeholders = ",".join("?" for _ in session_ids)
        clauses.append(f"session_id IN ({placeholders})")
        params.extend(session_ids)
    if since is not None:
        clauses.append("timestamp >= ?")
        params.append(since)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT {', '.join(select_parts)} FROM raw_messages"
        f"{where} ORDER BY source ASC, session_id ASC, timestamp ASC, rowid ASC"
    )
    rows: list[dict[str, Any]] = []
    for row in conn.execute(sql, params):
        src = str(row["source"] or "")
        mid = str(row["msg_id"] or "")
        content = enriched_map.get((src, mid)) or str(row["content"] or "")
        rows.append(
            {
                "source": src,
                "msg_id": mid,
                "session_id": str(row["session_id"] or ""),
                "group_name": str(row["group_name"] or ""),
                "sender_name": str(row["sender_name"] or ""),
                "sender_id": str(row["sender_id"] or ""),
                "content": content,
                "timestamp": int(row["timestamp"] or 0),
                "article_url": str(row["article_url"] or ""),
                "reply_to_msg_id": str(row["reply_to_msg_id"] or ""),
                "reply_quote": str(row["reply_quote"] or ""),
            }
        )
    return rows


def _load_items_index(conn: sqlite3.Connection) -> tuple[
    dict[tuple[str, str], dict[str, Any]],
    dict[tuple[str, str], list[dict[str, Any]]],
]:
    """返回 (按 (source, source_msg_id) 索引的卡片, 按 (source, session_id) 分组的未核实活跃卡片)。"""
    by_msg: dict[tuple[str, str], dict[str, Any]] = {}
    by_session: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if not _table_exists(conn, "items"):
        return by_msg, by_session

    member_map: dict[str, list[str]] = {}
    if _table_exists(conn, "burst_members"):
        for bm in conn.execute(
            "SELECT item_id, msg_id FROM burst_members ORDER BY member_idx ASC, rowid ASC"
        ):
            iid = str(bm["item_id"] or "")
            mid = str(bm["msg_id"] or "")
            if iid and mid:
                member_map.setdefault(iid, []).append(mid)

    for row in conn.execute(
        "SELECT id, category, title, COALESCE(key_info, '') AS key_info, "
        "COALESCE(subject, '') AS subject, COALESCE(sender_name, '') AS sender_name, "
        "COALESCE(source_quote, '') AS source_quote, COALESCE(source_group, '') AS source_group, "
        "COALESCE(source, '') AS source, COALESCE(source_msg_id, '') AS source_msg_id, "
        "COALESCE(session_id, '') AS session_id, COALESCE(msg_time, 0) AS msg_time, "
        "COALESCE(is_verified, 0) AS is_verified, COALESCE(image_urls, '') AS image_urls, "
        "COALESCE(start, '') AS start, COALESCE(end, '') AS end, "
        "COALESCE(extra_times, '') AS extra_times "
        "FROM items ORDER BY msg_time ASC, rowid ASC"
    ):
        item = dict(row)
        iid = str(item["id"])
        src = str(item["source"] or "")
        src_mid = str(item["source_msg_id"] or "")
        members = list(
            dict.fromkeys([*( [src_mid] if src_mid else [] ), *member_map.get(iid, [])])
        )
        item["member_msg_ids"] = members
        if src:
            # 同时按全部成员消息建索引，避免已成卡的连发/合并尾成员被误作「未成卡」候选
            for mid in members:
                by_msg.setdefault((src, mid), item)
        if src and src_mid:
            by_msg[(src, src_mid)] = item
        if int(item.get("is_verified") or 0) == 0 and src and item["session_id"]:
            by_session.setdefault((src, str(item["session_id"])), []).append(item)
    return by_msg, by_session


def _parse_extra_times(raw: str) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [
        {
            "type": str(t["type"]),
            "time": str(t["time"]),
            "label": str(t.get("label") or ""),
        }
        for t in parsed
        if isinstance(t, dict) and t.get("type") in ("start", "end") and t.get("time")
    ]


def _parse_image_urls(raw: str) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [str(u) for u in parsed if isinstance(u, str)] if isinstance(parsed, list) else []


def _slice_session_windows(
    rows: list[dict[str, Any]],
    *,
    window_seconds: int,
    max_messages: int,
) -> list[list[dict[str, Any]]]:
    """按 (source, session_id) 将正序消息切分为连续时间窗（不跨越时间间隔或条数上限）。"""
    windows: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_key: tuple[str, str] | None = None
    cur_start_ts = 0
    for r in rows:
        key = (r["source"], r["session_id"])
        ts = int(r["timestamp"] or 0)
        if (
            cur
            and (
                key != cur_key
                or len(cur) >= max_messages
                or (window_seconds > 0 and ts - cur_start_ts > window_seconds)
            )
        ):
            windows.append(cur)
            cur = []
        if not cur:
            cur_key = key
            cur_start_ts = ts
        cur.append(r)
    if cur:
        windows.append(cur)
    return windows


def _row_to_internal(r: dict[str, Any]) -> InternalMessage:
    return InternalMessage(
        msg_id=r["msg_id"],
        content=r["content"],
        sender_name=r["sender_name"],
        sender_id=r["sender_id"],
        session_id=r["session_id"],
        group_name=r["group_name"],
        timestamp=r["timestamp"],
        source=r["source"],
        article_url=r["article_url"],
        reply_to_msg_id=r["reply_to_msg_id"],
        reply_quote=r["reply_quote"],
    )


def _row_to_message_in(r: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "msg_id": r["msg_id"],
        "content": r["content"],
        "sender_name": r["sender_name"],
        "sender_id": r["sender_id"],
        "session_id": r["session_id"],
        "group_name": r["group_name"],
        "timestamp": r["timestamp"],
        "source": r["source"],
        "source_msg_id": r["msg_id"],
        "member_msg_ids": [r["msg_id"]],
    }
    if r["article_url"]:
        out["article_url"] = r["article_url"]
    if r["reply_to_msg_id"]:
        out["reply_to_msg_id"] = r["reply_to_msg_id"]
    if r["reply_quote"]:
        out["reply_quote"] = r["reply_quote"]
    return out


def _item_to_head_message(item: dict[str, Any]) -> dict[str, Any]:
    src_mid = str(item.get("source_msg_id") or "")
    members = list(item.get("member_msg_ids") or ([src_mid] if src_mid else []))
    return {
        "msg_id": src_mid or str(item["id"]),
        "content": str(item.get("source_quote") or item.get("title") or ""),
        "sender_name": str(item.get("sender_name") or ""),
        "sender_id": "",
        "session_id": str(item.get("session_id") or ""),
        "group_name": str(item.get("source_group") or ""),
        "timestamp": int(item.get("msg_time") or 0),
        "source": str(item.get("source") or "bench"),
        "image_urls": _parse_image_urls(str(item.get("image_urls") or "")),
        "source_msg_id": src_mid,
        "member_msg_ids": members,
        "is_burst": len(members) > 1,
        "burst_msg_ids": members if len(members) > 1 else [],
        "title": str(item.get("title") or "") or None,
        "key_info": str(item.get("key_info") or ""),
        "start": str(item.get("start") or ""),
        "end": str(item.get("end") or ""),
        "extra_times": _parse_extra_times(str(item.get("extra_times") or "")),
    }


def build_offline_candidates(
    db_path: Path,
    *,
    window_minutes: int = 15,
    max_messages: int = 30,
    context_size: int = 3,
    debounce_seconds: int | None = None,
    session_ids: Sequence[str] = (),
    since: int | None = None,
    features: Sequence[str] = SUPPORTED_FEATURES,
) -> dict[str, list[dict[str, Any]]]:
    """从只读库构造 classify / attach / replay 离线候选集合（全部标 real / cards）。"""
    wanted = set(features)
    eff_debounce = (
        int(config.realtime_burst_debounce_seconds)
        if debounce_seconds is None
        else int(debounce_seconds)
    )
    burst_params = burst_params_for_debounce(eff_debounce)
    ctx_limit = max(0, min(3, int(context_size)))

    with closing(_open_ro(db_path)) as conn, conn:
        # 只读连接不会自动为多次 SELECT 固定快照；并发吸收会让新正文配上旧成员。
        conn.execute("BEGIN")
        rows = _load_raw_messages(conn, session_ids=session_ids, since=since)
        items_by_msg, active_by_session = _load_items_index(conn)

    windows = _slice_session_windows(
        rows,
        window_seconds=max(1, int(window_minutes)) * 60,
        max_messages=max(1, int(max_messages)),
    )

    classify_cases: list[dict[str, Any]] = []
    attach_cases: list[dict[str, Any]] = []
    replay_cases: list[dict[str, Any]] = []

    for win in windows:
        if not win:
            continue
        src = win[0]["source"]
        sid = win[0]["session_id"]
        anchor_ts = int(win[0]["timestamp"] or 0)
        cluster = compute_session_cluster(src, sid, anchor_ts)

        kept_rows = [r for r in win if not should_drop_text_noise(r["content"])]
        if not kept_rows:
            continue
        internal_msgs = [_row_to_internal(r) for r in kept_rows]
        units, _vision = build_burst_units(
            internal_msgs,
            max_gap_seconds=burst_params["max_gap_seconds"],
            max_span_seconds=burst_params["max_span_seconds"],
        )

        if "classify" in wanted:
            for unit in units:
                first_idx = unit.member_indexes[0]
                ctx_slice = (
                    kept_rows[max(0, first_idx - ctx_limit) : first_idx]
                    if ctx_limit > 0
                    else []
                )
                ctx_dicts = [_row_to_message_in(r) for r in ctx_slice]
                head = unit.classify_msg
                member_ids = [m.msg_id for m in unit.member_msgs]
                msg_dict: dict[str, Any] = {
                    "msg_id": head.msg_id,
                    "content": unit.merged_content,
                    "sender_name": head.sender_name,
                    "sender_id": head.sender_id,
                    "session_id": head.session_id,
                    "group_name": head.group_name,
                    "timestamp": head.timestamp,
                    "source": head.source,
                    "source_msg_id": head.msg_id,
                    "member_msg_ids": member_ids,
                    "is_burst": len(member_ids) > 1,
                    "burst_msg_ids": member_ids if len(member_ids) > 1 else [],
                    "reply_to_msg_id": head.reply_to_msg_id,
                    "reply_quote": head.reply_quote,
                }
                if head.article_url:
                    msg_dict["article_url"] = head.article_url

                matched_item = items_by_msg.get((head.source, head.msg_id))
                expected: list[dict[str, Any]] = []
                if (
                    matched_item is not None
                    and int(matched_item.get("is_verified") or 0) >= 0
                    and (matched_item.get("category") or "").strip()
                ):
                    expected.append(
                        {
                            "index": 0,
                            "category": str(matched_item["category"]),
                            "subject": str(matched_item.get("subject") or ""),
                            "start": str(matched_item.get("start") or ""),
                            "end": str(matched_item.get("end") or ""),
                            "times": _parse_extra_times(
                                str(matched_item.get("extra_times") or "")
                            ),
                        }
                    )
                if len(member_ids) > 1:
                    mode = "burst"
                elif ctx_dicts:
                    mode = "ctx_rescue" if expected else "ctx_distractor"
                else:
                    mode = "standalone"

                cid = stable_case_id(
                    "classify", classify_case_identity([msg_dict], ctx_dicts)
                )
                classify_cases.append(
                    {
                        "id": cid,
                        "origin": "cards",
                        "source_kind": "real",
                        "session_cluster": cluster,
                        "mode": mode,
                        "note": f"离线会话窗候选（{mode}，待人工核对/修正）",
                        "messages": [msg_dict],
                        "context": ctx_dicts,
                        "expected": expected,
                    }
                )

        if "attach" in wanted:
            active_cards = active_by_session.get((src, sid), [])
            if active_cards:
                for r in kept_rows:
                    if (r["source"], r["msg_id"]) in items_by_msg:
                        continue
                    r_ts = int(r["timestamp"] or 0)
                    prior_heads = [
                        c
                        for c in active_cards
                        if int(c.get("msg_time") or 0) <= r_ts
                        and r_ts - int(c.get("msg_time") or 0) <= 6 * 3600
                    ]
                    if not prior_heads:
                        continue
                    # 优先匹配被显式引用的活跃头卡，否则取最近一张活跃头卡供人工确认/改选
                    reply_id = r["reply_to_msg_id"]
                    chosen = next(
                        (
                            c
                            for c in prior_heads
                            if reply_id and str(c.get("source_msg_id") or "") == reply_id
                        ),
                        prior_heads[-1],
                    )
                    head_dict = _item_to_head_message(chosen)
                    pool_cards = list(prior_heads[-5:])
                    chosen_key = (
                        str(chosen.get("source") or ""),
                        str(chosen.get("source_msg_id") or ""),
                    )
                    if all(
                        (
                            str(c.get("source") or ""),
                            str(c.get("source_msg_id") or ""),
                        )
                        != chosen_key
                        for c in pool_cards
                    ):
                        pool_cards = [chosen, *pool_cards]
                    pool_dicts = [_item_to_head_message(c) for c in pool_cards]
                    cand_dict = _row_to_message_in(r)
                    is_reply = bool(reply_id and reply_id == head_dict["msg_id"])
                    aid = stable_case_id(
                        "attach", [head_dict["msg_id"], cand_dict["msg_id"]]
                    )
                    attach_cases.append(
                        {
                            "id": aid,
                            "origin": "cards",
                            "source_kind": "real",
                            "session_cluster": cluster,
                            "note": "离线会话窗附着候选（初始占位 attach=false，待人工核对/修正）",
                            "head": head_dict,
                            "candidate": cand_dict,
                            "candidate_pool": pool_dicts,
                            "is_reply_to_head": is_reply,
                            "expected": {"attach": False},
                        }
                    )

        if "replay" in wanted:
            msg_dicts = [_row_to_message_in(r) for r in win]
            win_mids = {r["msg_id"] for r in win}
            ref_cards: list[dict[str, Any]] = []
            covered: set[str] = set()
            seen_item_ids: set[str] = set()
            for r in win:
                it = items_by_msg.get((r["source"], r["msg_id"]))
                if (
                    it is None
                    or str(it["id"]) in seen_item_ids
                    or int(it.get("is_verified") or 0) < 0
                    or not (it.get("category") or "").strip()
                ):
                    continue
                seen_item_ids.add(str(it["id"]))
                req = [m for m in it.get("member_msg_ids") or [] if m in win_mids]
                if not req:
                    req = [r["msg_id"]]
                covered.update(req)
                ref_cards.append(
                    {
                        "category": str(it["category"]),
                        "required_msg_ids": req,
                        "keywords": [],
                        "start": str(it.get("start") or ""),
                        "end": str(it.get("end") or ""),
                    }
                )
            excluded_mids = [r["msg_id"] for r in win if r["msg_id"] not in covered]
            rid = stable_case_id(
                "replay",
                {"session": cluster, "messages": [r["msg_id"] for r in win]},
            )
            replay_cases.append(
                {
                    "id": rid,
                    "origin": "cards",
                    "source_kind": "real",
                    "session_cluster": cluster,
                    "note": f"离线会话流回放候选（{len(win)} 条正序消息，待人工核对）",
                    "messages": msg_dicts,
                    "expected_cards": ref_cards,
                    "expected_excluded_msg_ids": excluded_mids,
                }
            )

    result: dict[str, list[dict[str, Any]]] = {}
    for feat, bucket in (
        ("classify", classify_cases),
        ("attach", attach_cases),
        ("replay", replay_cases),
    ):
        if feat not in wanted:
            continue
        fp = batch_fingerprint(bucket) if bucket else ""
        for entry in bucket:
            entry["batch_fingerprint"] = fp
        result[feat] = bucket
    return result


def write_offline_candidates(
    out_dir: Path, candidates: dict[str, list[dict[str, Any]]]
) -> dict[str, Path]:
    """将离线候选原子写入 `<out_dir>/<feature>.candidates.json`（禁止写进仓库目录）。"""
    out_dir = ensure_outside_repo(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for feature, cases in candidates.items():
        if not cases:
            continue
        target = out_dir / f"{feature}.candidates.json"
        target = ensure_outside_repo(target)
        payload = {
            "feature": feature,
            "description": (
                f"离线会话窗候选（{time.strftime('%Y-%m-%d %H:%M:%S')} 只读库切片，"
                "origin=cards / source_kind=real，待人工核对）"
            ),
            "cases": cases,
        }
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        atomic_write_bytes(target, raw)
        written[feature] = target
    return written


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(
        description="从只读 raw_messages 正序切片构造 classify / attach / replay 离线候选"
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="只读 SQLite 数据库路径（默认 config.db_path）",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="候选输出目录（默认用户数据目录 benchmark/cases，严禁落入仓库工作区）",
    )
    parser.add_argument(
        "--window-minutes",
        type=int,
        default=15,
        help="单个会话切片的时间跨度上限（分钟，默认 15）",
    )
    parser.add_argument(
        "--max-messages",
        type=int,
        default=30,
        help="单个会话切片的最大消息条数（默认 30）",
    )
    parser.add_argument(
        "--context-size",
        type=int,
        default=3,
        help="classify 候选截取的前置只读上下文条数（0–3，默认 3）",
    )
    parser.add_argument(
        "--debounce-seconds",
        type=int,
        default=None,
        help="连发聚合对应的实时防抖秒数（默认读取 REALTIME_BURST_DEBOUNCE_SECONDS）",
    )
    parser.add_argument(
        "--session-id",
        action="append",
        default=None,
        help="仅切片指定 session_id（可重复）",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="仅读取此时间之后的消息（epoch 秒或 YYYY-MM-DD[ HH:MM[:SS]]）",
    )
    parser.add_argument(
        "--features",
        default="classify,attach,replay",
        help="要构造的候选功能列表（逗号分隔，默认 classify,attach,replay）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只统计候选条数不写盘",
    )
    args = parser.parse_args(argv)

    features = [f.strip() for f in args.features.split(",") if f.strip()]
    invalid = [f for f in features if f not in SUPPORTED_FEATURES]
    if invalid:
        print(f"未知功能: {invalid}（可选：{', '.join(SUPPORTED_FEATURES)}）")
        return 2

    try:
        since_ts = _parse_since(args.since)
        out_dir = Path(args.out_dir) if args.out_dir else paths.benchmark_cases_dir()
        out_dir = ensure_outside_repo(out_dir)
        db_path = Path(args.db_path) if args.db_path else Path(config.db_path)
        candidates = build_offline_candidates(
            db_path,
            window_minutes=args.window_minutes,
            max_messages=args.max_messages,
            context_size=args.context_size,
            debounce_seconds=args.debounce_seconds,
            session_ids=args.session_id or (),
            since=since_ts,
            features=features,
        )
    except (TrainingExportError, ValueError, sqlite3.Error, OSError) as exc:
        print(f"离线候选构造失败：{exc}")
        return 2

    total = sum(len(v) for v in candidates.values())
    summary = "、".join(f"{k} {len(v)} 条" for k, v in candidates.items())
    print(f"离线会话窗候选统计：{summary}（共 {total} 条）")
    print(
        "提示：有 URL 的文章可凭 article_url 识别，无 URL 的文章无法从 raw_messages 还原 is_article 标记。"
    )
    if total == 0:
        print("未切片出任何候选记录（请检查时间范围或数据库内容）")
        return 2
    if args.dry_run:
        print("dry-run：未写入任何文件。")
        return 0
    try:
        written = write_offline_candidates(out_dir, candidates)
    except (TrainingExportError, OSError) as exc:
        print(f"写出离线候选失败：{exc}")
        return 2
    for feat, path in written.items():
        print(f"  {feat} → {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
