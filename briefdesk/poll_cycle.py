"""轮询周期编排 — 拉取消息 → 流水线处理 → 更新轮询时间。

与 main.py 分离：main 只负责运行时生命周期（启动/优雅关闭），
本模块负责一次轮询周期的业务编排。
只依赖 SourceRuntime 协议，不绑定具体消息源。
"""

import asyncio
import logging
import time as time_module
from datetime import UTC, datetime

from briefdesk.config import config
from briefdesk.db import (
    are_messages_processed,
    bulk_upsert_contacts,
    bulk_upsert_sessions,
    get_enabled_sessions,
    get_oldest_unprocessed_by_session,
    get_session_last_polls,
    storage_lock,
    update_session_last_polls,
)
from briefdesk.logger import fmt_dur
from briefdesk.pipeline import process_all_batches
from briefdesk.sources_base import SourceRuntime
from briefdesk.status import set_status
from briefdesk.telemetry import flush as telemetry_flush
from briefdesk.telemetry import format_summary as telemetry_summary
from briefdesk.types import SessionInfo

logger = logging.getLogger(__name__)

# ── Poll Cycle ──

_polling = False
_poll_lock = asyncio.Lock()


async def upsert_sessions_from_infos(sessions: list[SessionInfo]) -> None:
    """会话信息批量落库（main 实时刷新与 poll_cycle 轮询两条路径共用）。

    批量单事务写入（bulk_upsert_sessions），整批一次 commit——调用方须持
    db.storage_lock（不变量见该锁的权威论证）：整批提交而非逐行提交，
    持锁窗口最短。
    """
    await bulk_upsert_sessions(
        [
            (
                s.source,
                s.session_id,
                s.name,
                s.is_group,
                s.is_official,
                s.last_active_at or None,
            )
            for s in sessions
        ]
    )


async def run_poll_cycle(source: SourceRuntime) -> None:
    """执行一轮完整轮询：历史拉取 → 批量流水线处理 → 记录轮询时间。

    供手动 /api/sync 与首轮回填共用，轮询互斥由 _poll_lock 保证。
    """
    global _polling
    async with _poll_lock:
        if _polling:
            logger.info("[%s] 轮询跳过: 上一轮仍在进行", source.name)
            return
        _polling = True

    # 水位基准：本轮 cycle 的开始时刻（不是结束时刻）。处理期间到达的新消息
    # createTime 必然晚于该值，下轮窗口 [水位 - overlap, now] 必能覆盖；
    # 若提交结束时刻，处理耗时超过 overlap 时会漏掉处理期间到达的消息。
    cycle_start = datetime.now(UTC)
    perf_start = time_module.perf_counter()
    logger.info("[%s] 轮询周期开始", source.name)
    try:
        enabled_rows = await get_enabled_sessions(source.name)
        enabled = [
            SessionInfo(
                source=r["source"],
                session_id=r["session_id"],
                name=r["name"],
                is_group=bool(r["is_group"]),
                is_official=bool(r.get("is_official", 0)),
            )
            for r in enabled_rows
        ]
        windows = await _compute_session_windows(source.name, enabled)
        result = await source.fetch_history(
            enabled,
            lambda ids: are_messages_processed(source.name, ids),
            window_start_by_session=windows,
        )
        # 避让实时监听中尚未关闭的防抖桶：历史同步不得抢先单独提交正在等待同人续发的成员，
        # 否则会拆散防抖组（被避让的成员随后由防抖桶完整刷出并推进处理）。
        pending_ids: set[str] = set()
        listener = getattr(source, "listener", None)
        get_pending = (
            getattr(listener, "pending_debounce_msg_ids", None)
            if listener is not None
            else None
        )
        if callable(get_pending):
            raw_pending = get_pending()
            if isinstance(raw_pending, set):
                pending_ids = raw_pending
        messages_to_process = result.messages
        if pending_ids:
            deferred = [m for m in result.messages if m.msg_id in pending_ids]
            if deferred:
                messages_to_process = [
                    m for m in result.messages if m.msg_id not in pending_ids
                ]
                logger.debug(
                    "[%s] 历史同步避让 %d 条活跃防抖桶成员，交由实时防抖成组提交",
                    source.name,
                    len(deferred),
                )
        # 源只产出数据，写库统一在此完成（contacts 先、sessions 后）。
        # contacts/sessions 批量 upsert 与全应用写路径共用 storage_lock 串行化
        # （不变量见 db.storage_lock 的权威论证）。
        async with storage_lock:
            await bulk_upsert_contacts(
                [(c.source, c.sender_id, c.display_name) for c in result.contacts]
            )
            await upsert_sessions_from_infos(result.sessions)
        ok = await process_all_batches(
            messages_to_process,
            source.client,
            batch_size=config.backfill_batch_max_count,
            origin="backfill",
        )
        # 只有处理完成才推进水位：管道早退或源侧拉取失败（result.failed_sessions，
        # 契约详见 types.PollResult）的会话消息未落 raw_messages，推进即永久漏拉
        if ok:
            advanced = [
                s for s in enabled if s.session_id not in result.failed_sessions
            ]
            if advanced:
                async with storage_lock:
                    await update_session_last_polls(
                        source.name,
                        [
                            (s.session_id, int(cycle_start.timestamp()))
                            for s in advanced
                        ],
                    )
            elif enabled:
                logger.info(
                    "[%s] 本轮 %d 个启用会话均未成功拉取，水位不推进",
                    source.name,
                    len(enabled),
                )
        if result.session_errors:
            # 会话级失败已隔离（不再整轮 raise）：UI 侧保留可见性——详细
            # 原因带栈记录在 poller 日志，lastError 仍专属整轮失败。附带首个
            # 原因：瞬态错误下轮自动重试，翻页触顶则不会自愈，一律写「自动重试」
            # 会让用户等一个不会来的恢复。
            first_reason = next(iter(result.session_errors.values()))
            set_status(
                {
                    "lastWarning": (
                        f"{len(result.session_errors)} 个会话本轮拉取失败"
                        f"（水位未推进）：{first_reason[:120]}"
                    )
                }
            )
        logger.info(
            "[%s] 轮询周期完成: %d 新消息, %d 会话, %d 联系人 (%s)",
            source.name,
            len(result.messages),
            len(result.sessions),
            len(result.contacts),
            fmt_dur(time_module.perf_counter() - perf_start),
        )
        # 轮询周期尾部的遥测汇总（有记录才打 DEBUG）：默认 INFO 下每轮一行
        # 近千字符会把同步/分类的业务行冲散，而验收读数是落盘的 latest.json，
        # 终端里重复一遍只是噪音。落盘统一在 finally 做，见下——成功/失败
        # 路径都要落盘。
        summary = telemetry_summary()
        if summary:
            logger.debug(summary)
    except Exception as e:
        # exception 而非 error：这是整条轮询链路的唯一兜底出口（下游轮询器
        # 与客户端都只上抛、不重复记日志），异常可能来自任意深度，没有栈就
        # 只剩一句文本可看。会话/阶段上下文由下游的异常链带上来。
        # 消息里不重复 e（栈末行已含，且 ruff TRY401 禁止）——原因文本另经
        # lastError 进 UI。
        logger.exception(
            "[%s] 轮询周期失败 (%s)",
            source.name,
            fmt_dur(time_module.perf_counter() - perf_start),
        )
        set_status({"lastError": str(e)})
    finally:
        # 遥测落盘放 finally：失败轮次里已记录的 AI/管道指标同样要落盘——
        # 那恰恰是最需要诊断的样本，进程随后退出时不能丢。成功路径不再
        # 单独 flush（只此一处，天然不重复）；flush 自带节流与全异常吞没，
        # 不会反过来影响轮询收尾。
        try:
            telemetry_flush()
        except Exception:
            logger.debug("轮询收尾遥测落盘失败（忽略）", exc_info=True)
        # 复位与置位持同一把 _poll_lock（预防性加固）：单事件循环
        # 下当前实现已足够，显式入锁使互斥语义不依赖单线程假设
        async with _poll_lock:
            _polling = False


async def _compute_session_windows(
    source: str, enabled: list[SessionInfo]
) -> dict[str, int | None] | None:
    """按会话计算本轮增量窗口下界（session_id → 秒级时间戳，含边界）。

    每个启用会话独立计算：
    - 无水位（sessions.last_poll_ts 为 NULL，即新启用/重新启用）→ 值 None，
      由源按 BACKFILL_HOURS 回退（启用即回填一次；其历史未处理消息在下轮
      由水位钉窗机制重试）；
    - 有水位 → min(水位, 该会话最早未处理消息时间) - POLL_OVERLAP_SECONDS。
    仅"有未处理消息"的会话被其最久远未处理消息钉住窗口，其余会话水位
    不受影响；停用会话不参与（其未处理消息在重新启用回填时自然重试）。
    BACKFILL_HOURS=-1（全量）返回 None，由源自行处理全量拉取。
    """
    if config.backfill_hours == -1:
        return None
    if not enabled:
        return {}
    watermarks = await get_session_last_polls(
        source, [s.session_id for s in enabled]
    )
    oldest_pending = await get_oldest_unprocessed_by_session(source)
    windows: dict[str, int | None] = {}
    for s in enabled:
        w = watermarks.get(s.session_id)
        if w is None:
            windows[s.session_id] = None  # 无水位：源按 BACKFILL_HOURS 回填
            continue
        base = w
        pending = oldest_pending.get(s.session_id)
        if pending is not None and pending < base:
            base = pending
        windows[s.session_id] = base - config.poll_overlap_seconds
    logger.debug(
        "[%s] 按会话窗口: %s (overlap %ds)",
        source,
        {
            sid: (
                "回填"
                if w is None
                else datetime.fromtimestamp(w, tz=UTC).isoformat()
            )
            for sid, w in windows.items()
        },
        config.poll_overlap_seconds,
    )
    return windows
