"""消息处理管道骨架 — 入口过滤/落库 + 阶段链编排。

具体阶段（OCR 增强 / AI 分类 / 语义去重 / 同话题合并）由 StagePlugin
实现，经 PluginContext.register_stage 注册到 briefdesk.stages；本模块只做
编排，不 import 任何具体 AI/OCR 实现：

  盖章 → 过滤（自消息/纯占位符图片（OCR 未启用）/启用会话/已处理）→ raw 落库 → 切批
  → 批间并行：每批内先 enrich 再 classify（锁外，批与批之间并发）
  → 串行（_storage_lock 内）：dedup（判重/入库/缓存）→ 跳过标记 → post_insert（合并）
  → 批尾：dedup/post_insert 的 after_run（收尾；dedup 向量落库内部自持
    storage_lock；merge 补嵌，生成通道激活时锁外补写标题并短暂持锁落 title）
    → 计数 → 状态 → 实时通知
"""

import asyncio
import functools
import logging
import time as time_module
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from briefdesk import announcements
from briefdesk.burst import (
    build_burst_units,
    burst_params_for_debounce,
    is_article_message,
)
from briefdesk.config import config
from briefdesk.context.runtime import (
    active_context_meta,
    invalidate_batch,
    maybe_flush_context_stats,
    observe_context,
    prepare_context,
    publish_context,
)
from briefdesk.db import (
    RawMsgInput,
    are_messages_processed,
    bulk_insert_raw_messages,
    get_enabled_categories,
    get_enabled_sessions,
    mark_messages_processed,
)
from briefdesk.db import storage_lock as _storage_lock
from briefdesk.logger import fmt_dur
from briefdesk.masking import PLACEHOLDER_ONLY_RE
from briefdesk.realtime import publish_items_updated, publish_sync_progress
from briefdesk.sources_base import SourceClient
from briefdesk.stages import StagePlugin, get_context, get_stages
from briefdesk.status import (
    get_sync_progress,
    note_sync_batch_done,
    note_sync_batch_start,
    set_status,
)
from briefdesk.types import BatchContext, BurstUnit, ClassifyOutcome, InternalMessage

logger = logging.getLogger(__name__)

# benchmark 门闸：置位后 process_all_batches 直接返回 False（批次保留待回填），
# 不触 DB/AI；benchmark 插件跑基线时用它冻结实时管道。
_processing_paused = False
# 暂停门闸的首次 INFO 已落日志标志：暂停期间后续批次降级 DEBUG，防刷屏；
# 恢复时复位，保证下一轮暂停仍有一条 INFO。
_paused_logged_once = False
# 活动批次计数：进入 process_all_batches 即 +1、退出 -1（装饰器包裹整个函数，
# 含暂停门闸早退路径——计数口径是「已调用、尚未返回」，不代表已过暂停检查）。
# **当前只有测试读它**（tests/test_pipeline.py 用它验证装饰器在早退路径上也归零）；
# 生产代码没有消费者（曾服务于 benchmark 的排空门闸，该门闸已移除）。保留是因为
# 它是「装饰器覆盖整个函数体」这一口径的可观测证据，不要顺手删掉测试里的断言。
_active_batches = 0


# 跨调用共享的同会话提交排队协调器：(source, session_id) → 最新调用级屏障 Future。
# 仅串行存储提交与收尾段（before_run → _storage_lock → after_run），前端
# enrich/classify 仍全量并发；不阻塞不同会话。
_session_commit_tails: dict[tuple[str, str], asyncio.Future[None]] = {}


class _CommitTicket:
    """单次 process_all_batches 调用在某个 (source, session_id) 上的提交屏障票据。

    `done` 完成恒代表「前驱已完成且本票据已结束或放弃」。取消/早退时若前驱
    `prev_done` 尚未完成，绝不立即打开 `done`，而是挂载一次性回调在前驱真正
    结束时级联完成 `done` 并按对象身份清理 `_session_commit_tails`——由此取消
    中间调用无需阻塞等待前驱，且后继调用绝不会越过仍在收尾的前驱提前提交。
    """

    __slots__ = ("_released", "done", "key", "prev_done")

    def __init__(
        self,
        key: tuple[str, str],
        prev_done: asyncio.Future[None] | None,
        done: asyncio.Future[None],
    ) -> None:
        self.key = key
        self.prev_done = prev_done
        self.done = done
        self._released = False

    def _finish(self) -> None:
        if not self.done.done():
            self.done.set_result(None)
        if _session_commit_tails.get(self.key) is self.done:
            _session_commit_tails.pop(self.key, None)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        prev = self.prev_done
        if prev is None or prev.done():
            self._finish()
            return
        prev.add_done_callback(lambda _fut: self._finish())


def _reserve_commit_ticket(key: tuple[str, str]) -> _CommitTicket:
    """同步预留调用级提交屏障（须在首个 await 之前调用，保证先到先提交）。"""
    loop = asyncio.get_running_loop()
    prev = _session_commit_tails.get(key)
    if prev is not None and (prev.get_loop() is not loop or prev.done()):
        prev = None
    done: asyncio.Future[None] = loop.create_future()
    _session_commit_tails[key] = done
    return _CommitTicket(key=key, prev_done=prev, done=done)


def get_active_batches() -> int:
    """返回当前活动批次计数（只读诊断口径：暂停/排空排查时看这段在途批次）。"""
    return _active_batches


def _track_active_batches(fn):
    """process_all_batches 装饰器：执行期间维护活动批次计数。"""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        global _active_batches
        _active_batches += 1
        cancelled = False
        try:
            return await fn(*args, **kwargs)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            _active_batches -= 1
            task = asyncio.current_task()
            if not cancelled and (task is None or not task.cancelling()):
                try:
                    await maybe_flush_context_stats()
                except Exception as exc:  # noqa: BLE001 — 关联旁路不改变生产返回或原异常
                    logger.warning("关联统计刷盘失败：%s", type(exc).__name__)

    return wrapper


def set_processing_paused(paused: bool) -> None:
    """暂停/恢复消息管道处理（benchmark 契约，签名固定）。"""
    global _processing_paused, _paused_logged_once
    _processing_paused = paused
    if not paused:
        _paused_logged_once = False


def _split_batches(
    messages: list[InternalMessage], batch_size: int
) -> list[list[InternalMessage]]:
    """按 (source, session_id) 分组保序后再按 batch_size 切批。

    保留会话首次出现顺序与同会话内消息输入顺序；每批只含单一会话的消息，
    避免把同一会话连续消息硬切给无关群批，并为同会话批间有序入锁提供边界。
    """
    grouped: dict[tuple[str, str], list[InternalMessage]] = {}
    for msg in messages:
        grouped.setdefault((msg.source, msg.session_id), []).append(msg)
    batches: list[list[InternalMessage]] = []
    for group_msgs in grouped.values():
        for i in range(0, len(group_msgs), batch_size):
            batches.append(group_msgs[i : i + batch_size])
    return batches


# 孤立短句跳过 classify 的字符门槛：与入口预滤原 5 字分界对齐；待后续连发聚合
# 上线后，同人连发合体文本超过此门槛即自然送审。
_ISOLATED_SHORT_THRESHOLD = 5


def _is_isolated_short_unit(
    unit: BurstUnit,
    unit_vision_images: dict[tuple[str, str], list[bytes]],
) -> bool:
    """判定 enrich + 连发聚合之后仍为孤立短句、当前轮应跳过 classify 的单元。

    带图（含 OCR 失败留原文或已写入 unit_vision_images）与文章拆条一律不跳过，
    保持既有图片/视觉/文章送审契约；多条 `<5` 字同人连发若合体后达到门槛则自然送审。
    """
    if len(unit.merged_content.strip()) >= _ISOLATED_SHORT_THRESHOLD:
        return False
    if (
        unit.merged_image_urls
        or (unit.head_msg.source, unit.head_msg.msg_id) in unit_vision_images
    ):
        return False
    return not is_article_message(unit.head_msg)


def _remap_classify_outputs(
    bctx: BatchContext,
    index_map: list[int],
    sub_len: int,
) -> None:
    """将子集坐标系下的 classify 产出安全重映射回完整 `bctx.classify_units` 单元坐标系。

    1. 严格校验 `0 <= idx < sub_len`：任何子集越界下标一律丢弃并告警，防止
       越界值落入完整批有效下标范围而把未送审的孤立短句误入卡；
    2. 一律用 `dataclasses.replace` 生成新对象、不原地修改原实例，彻底避免
       `outcomes.observations` 与 `classify_checks` 浅拷贝共享实例时的二次映射。
    """

    def _map_idx(idx: int, kind: str) -> int | None:
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < sub_len:
            return index_map[idx]
        logger.warning(
            "classify 产出子集越界下标已丢弃 (%s=%r, sub_len=%d)",
            kind,
            idx,
            sub_len,
        )
        return None

    outcome = bctx.outcomes
    if outcome is not None:
        new_results = []
        for r in outcome.results:
            mapped = _map_idx(r.msg_index, "result.msg_index")
            if mapped is not None:
                new_results.append(replace(r, msg_index=mapped))
        new_failed = []
        for idx in outcome.failed:
            mapped = _map_idx(idx, "failed")
            if mapped is not None:
                new_failed.append(mapped)
        new_time_indexes = []
        for idx in outcome.time_indexes:
            mapped = _map_idx(idx, "time_index")
            if mapped is not None:
                new_time_indexes.append(mapped)
        new_observations = []
        for obs in outcome.observations:
            mapped = _map_idx(obs.msg_index, "observation.msg_index")
            if mapped is not None:
                new_observations.append(replace(obs, msg_index=mapped))
        bctx.outcomes = ClassifyOutcome(
            results=new_results,
            failed=new_failed,
            time_indexes=new_time_indexes,
            observations=new_observations,
        )

    if bctx.classify_checks:
        new_checks = []
        for chk in bctx.classify_checks:
            mapped = _map_idx(chk.msg_index, "classify_check.msg_index")
            if mapped is not None:
                new_checks.append(replace(chk, msg_index=mapped))
        bctx.classify_checks = new_checks


async def _mark_skipped(bctx: BatchContext, failed_set: set[int]) -> None:
    """未选中、非失败且非并发交叠退让的单元按全组成员批量标记 processed（闲聊跳过）。

    被滤自消息不标记 processed（与纯占位符图片同语义；可恢复路径与「为何
    不是自动重拉」见下方入口过滤处的说明）。
    outcome is None（classify 阶段运行了但未写 outcomes，属契约违约）不与
    「模型明确全排除」同语义：未知结果整批不标记，本批零产出使 process_all_
    batches 返回 False、poll_cycle 跳过水位推进，由钉窗机制找回——防不合规
    classify 实现静默吞整批。
    """
    outcome = bctx.outcomes
    if outcome is None:
        logger.warning(
            "classify 阶段未产出 outcomes（契约违约），%d 条整批保留待回填",
            len(bctx.messages),
        )
        return
    units = bctx.effective_units()
    selected = (
        {r.msg_index for r in outcome.results if 0 <= r.msg_index < len(units)}
        if outcome.results
        else set()
    )
    blocked = failed_set | bctx.overlap_done_units | bctx.overlap_partial_units
    rows: list[tuple[str, str, str]] = []
    burst_groups: list[tuple[str, str, list[tuple[str, str]]]] = []
    for ui, unit in enumerate(units):
        if ui in selected or ui in blocked:
            continue
        for m in unit.member_msgs:
            rows.append((m.source, m.msg_id, m.content))
        if len(unit.member_msgs) > 1:
            burst_groups.append(
                (
                    unit.unit_id,
                    "",
                    [(m.source, m.msg_id) for m in unit.member_msgs],
                )
            )
    bctx.skipped += len(rows)
    meta = active_context_meta(bctx)
    kwargs: dict[str, Any] = {"context_meta": meta} if meta else {}
    try:
        if burst_groups:
            await mark_messages_processed(rows, burst_groups=burst_groups, **kwargs)
        else:
            await mark_messages_processed(rows, **kwargs)
    except BaseException:
        invalidate_batch(bctx, uncertain=True)
        raise


async def _check_vision_without_ocr(enrich_stages: list[StagePlugin]) -> None:
    """vision 开启但 OCR 缺位时的公告/撤销（announcements 契约：由发现方
    置位、条件解除方撤销，撤销前常驻）。

    announce 幂等（已置位且内容未变返回 False）：WARNING 与 SSE 事件仅在
    首次置位时发生，持续实时消息不会逐批刷屏；条件解除（OCR 启用或 vision
    关闭）即撤销横幅；修复后复发时 announce 重新返回 True，WARNING 随之
    再现，无需模块级复位标志。
    """
    if not enrich_stages and config.ai_vision_enabled:
        # vision 开启但 OCR 缺位：纯占位符图片消息被下行过滤、混合消息
        # 拿不到图片字节——公告提示修复配置
        if await announcements.announce(
            "vision_without_ocr",
            "warning",
            "AI 视觉输入已开启（AI_VISION_ENABLED）但 ocr 插件未启用："
            "图片不会送入模型。请在 PLUGINS 启用 ocr（安装 briefdesk[ocr]）"
            "或关闭 AI_VISION_ENABLED",
        ):
            logger.warning(
                "AI_VISION_ENABLED 已开启但 ocr 插件未启用：图片不会送入模型"
            )
    else:
        await announcements.revoke("vision_without_ocr")


@_track_active_batches
async def process_all_batches(
    messages: list[InternalMessage],
    client: SourceClient,
    batch_size: int | None = None,
    *,
    origin: str = "unknown",
) -> bool:
    """对所有新消息执行完整管道：并发执行前端阶段，按会话传递屏障有序提交并实时通知前端。

    返回 bool：True = 消息已处理或无需处理（调用方可推进会话水位）；
    False = 调用方必须跳过本轮水位推进——包括存在未落 raw 的保留消息
    （无启用类别/阶段插件缺失早退），以及零产出（全部消息分类失败，
    失败消息由"最早未处理消息钉窗"在后续轮次找回）。

        Args:
            messages: 待处理消息
            client: 消息源客户端，用于下载图片字节供 OCR
            batch_size: 切批大小（一次 AI 分类调用处理的消息数）。None 时回退
                config.realtime_batch_max_count，保持原有行为。
            origin: 处理路径标识（"realtime" / "backfill"），仅用于日志
    """
    # benchmark 暂停门闸：优先于一切处理（含空批快速路径），
    # 返回 False 让 poll_cycle 跳过水位推进，消息留给回填窗口恢复。
    # 首批 INFO 提示进入暂停态，其后每批只留 DEBUG 轨迹防刷屏。
    global _paused_logged_once
    if _processing_paused:
        if not _paused_logged_once:
            _paused_logged_once = True
            logger.info("处理已暂停（benchmark），后续批次静默保留待回填")
        logger.debug(
            "处理已暂停（benchmark），本批 %d 条保留待回填",
            len(messages),
        )
        return False

    if not messages:
        return True

    ctx = get_context()
    if ctx is None:
        raise RuntimeError(
            "管道阶段上下文未设置：main 启动时须调用 stages.set_context()"
        )

    # 源身份由管道统一盖章（单一权威点）：后续分类/去重/入库
    # 都以 msg.source 作源级命名空间
    source = client.name
    for m in messages:
        m.source = source

    # 首个 await 之前同步预留调用级提交屏障：即使本调用在入口查询挂起，
    # 后续同会话并发调用（实时连刷 / 实时+回填）也无法抢先提交。
    call_tickets: dict[tuple[str, str], _CommitTicket] = {
        key: _reserve_commit_ticket(key)
        for key in dict.fromkeys((m.source, m.session_id) for m in messages)
    }
    total_inserted = 0
    total_dupes = 0
    total_skipped = 0
    total_merged = 0
    total_failed = 0
    total_already_done = 0
    completed_in_batch = 0
    sync_progress_started = False
    to_store: list[InternalMessage] = []
    front_tasks: list[asyncio.Task[tuple[int, BatchContext]]] = []
    session_tasks: list[asyncio.Task[None]] = []

    try:
        # ── 入口统一过滤 + raw 落库（源不触碰 DB）──
        # 单遍过滤：自己发送（IGNORE_SELF）→ 纯占位符图片（OCR 未启用）→ 启用会话
        # → 已处理；本篇的读查询（启用会话 / 已处理，以及过滤后才查的启用类别）与
        # 过滤本身都在锁外，raw 批量落库在 storage_lock 内（原因见下方落库处注释）。
        # 空启用集 → 全滤（保持原监听器语义）；INSERT OR IGNORE 幂等。

        # OCR 配置检查（在遍历前执行）：置位/撤销公告 + 条件性 WARNING
        enrich_stages = get_stages("enrich")
        await _check_vision_without_ocr(enrich_stages)

        # 获取启用会话集合（在遍历前执行）
        enabled_rows = await get_enabled_sessions(source)
        enabled_ids = {r["session_id"] for r in enabled_rows}

        # 获取已处理消息集合（在遍历前执行）
        processed_ids = await are_messages_processed(
            source, [m.msg_id for m in messages]
        )

        # 单遍过滤：遍历一次，同时执行所有过滤条件
        filtered_messages = []
        filter_stats = {
            "self": 0,
            "images": 0,
            "disabled": 0,
            "processed": 0,
        }

        for m in messages:
            # 1. 自己发送的消息
            if config.ignore_self and m.is_self:
                filter_stats["self"] += 1
                continue

            # 2. 纯占位符图片（OCR 未启用时）
            # OCR 未启用（enrich 槽位为空）时纯占位符图片消息无信息价值：不落 raw、
            # 不进分类、不标记 processed。图片+文字混合消息（content 非占位符）不受
            # 影响：文字仍有信息价值，照常处理。
            # ⚠️ 可恢复性的真实边界：这些消息不落 raw_messages，钉窗机制看不到它们，
            # 而本轮全滤后水位照常推进——重新启用 OCR 并不会"自动重拉"；要找回这批
            # 消息需重新停用/启用会话（清水位触发 BACKFILL_HOURS 回填）或临时将
            # BACKFILL_HOURS 设为 -1 全量回填。
            # 判定正则单源见 briefdesk.masking.PLACEHOLDER_ONLY_RE。
            if (
                not enrich_stages
                and m.image_urls
                and PLACEHOLDER_ONLY_RE.match(m.content)
            ):
                filter_stats["images"] += 1
                continue

            # 3. 未启用的会话（enabled_ids 为空集时全滤——保持原监听器语义）
            if m.session_id not in enabled_ids:
                filter_stats["disabled"] += 1
                continue

            # 4. 已处理的消息
            if m.msg_id in processed_ids:
                filter_stats["processed"] += 1
                continue

            filtered_messages.append(m)

        # 过滤统计日志
        if filter_stats["self"]:
            logger.info("%s 过滤自己发送: %d 条", origin, filter_stats["self"])
        if filter_stats["images"]:
            logger.info(
                "%s 屏蔽纯占位符图片消息（OCR 未启用）: %d 条",
                origin,
                filter_stats["images"],
            )

        # 计数日志：四道过滤在同一遍循环内完成，但此处只扣除自消息与纯占位符
        # 图片两项——「处理 N 条」因此是进入分类的上界（未扣启用会话与已处理
        # 过滤量）；这两项仅在整批滤空的 DEBUG 汇总里单独给出。
        logger.info(
            "%s 处理: %d 条 (源 %s)",
            origin,
            len(messages) - filter_stats["self"] - filter_stats["images"],
            source,
        )

        to_store = filtered_messages

        # 无启用类别 → 整批保留：不标记 processed（回填窗口内下轮自动重试），
        # 同时跳过 raw 落库（将来成功分类时再落）。
        if to_store and not await get_enabled_categories():
            logger.warning("没有启用的类别，本轮消息全部跳过（保留待回填）")
            set_status(
                {
                    "lastWarning": "没有启用的类别，新消息将被保留待回填"
                    "（请在设置-信息分类中启用至少一个分类）"
                }
            )
            return False
        # raw 落库（过滤后的消息）
        if to_store:
            # 必须持锁：bulk_insert_raw_messages 内部 atomic_transaction 会 commit，
            # 这次 commit 会顺带提交其它协程进行中的多步写（如 delete_items 级联、
            # update_item_merged 的 UPDATE→DELETE）——不变量论证见 db.storage_lock。
            # 读路径（get_enabled_sessions / are_messages_processed）保持锁外，
            # 不扩大锁范围。
            async with _storage_lock:
                await bulk_insert_raw_messages(
                    [
                        RawMsgInput(
                            source=source,
                            msg_id=m.msg_id,
                            session_id=m.session_id,
                            group_name=m.group_name,
                            sender_id=m.sender_id,
                            sender_name=m.sender_name,
                            content=m.content,
                            timestamp=m.timestamp,
                            article_url=m.article_url or "",
                        )
                        for m in to_store
                    ]
                )
            logger.debug("raw 落库: %d 条", len(to_store))

        if not to_store:
            logger.debug(
                "入口过滤后无消息: 自消息过滤 %d, 图片屏蔽 %d, 启用会话过滤 %d, 已处理过滤 %d",
                filter_stats["self"],
                filter_stats["images"],
                filter_stats["disabled"],
                filter_stats["processed"],
            )
            # ⚠️ 此处 return True 是**有意**行为，与下方「零产出 return False」语义相反，
            # 勿改成 False（会令水位永不前进）：
            #   * True = 本轮到达终态，可推进水位。被滤消息（自消息/纯占位符图片/
            #     非启用会话/已处理）**均无 raw_messages 行**，钉窗机制看不到它们，
            #     推进水位即「本次为终态过滤」，重新启用 OCR 也不会自动重拉（需
            #     停用/启用会话清水位或 BACKFILL_HOURS=-1 全量回填，见上方注释）；
            #   * False = 消息保留待回填（无启用类别 / 阶段插件缺失 / 分类全失败），
            #     不得推进水位，下轮回填窗口内自动重试。
            return True

        if batch_size is None:
            batch_size = config.realtime_batch_max_count
        batches = _split_batches(to_store, batch_size)

        # enrich 阶段集已在入口 OCR 检查处获取（运行期不变：register_stage
        # 仅发生在装配期 setup_all，无运行时注册），此处不再重复获取
        classify_stages = get_stages("classify")
        dedup_stages = get_stages("dedup")
        merge_stages = get_stages("post_insert")
        if not classify_stages or not dedup_stages:
            # 分类/去重阶段缺失（插件被禁用/未安装）时整批保留：不标记 processed，
            # 否则会被当作闲聊跳过而永久丢失；补齐插件后回填窗口内自动重试
            logger.warning(
                "阶段插件不完整（classify=%d, dedup=%d），本轮消息跳过（保留待回填）",
                len(classify_stages),
                len(dedup_stages),
            )
            set_status(
                {
                    "lastWarning": "分类/去重阶段未启用，新消息将被保留待回填"
                    "（查看启动日志与「设置 → 插件」面板中的状态/原因）"
                }
            )
            return False

        # 按会话归集批次索引；输入中出现但过滤后未进入 to_store 的会话票据立即释放
        session_batches: dict[tuple[str, str], list[int]] = {}
        for bi, batch in enumerate(batches):
            key = (batch[0].source, batch[0].session_id)
            session_batches.setdefault(key, []).append(bi)
        for key, ticket in call_tickets.items():
            if key not in session_batches:
                ticket.release()

        # 同步进度：入口计数进入处理的消息（含处理中的实时消息），每批完成后
        # 递减；事件携带快照驱动前端状态指示器的同步进度展示。早退路径
        # （无类别/阶段缺失）不计数——消息未在推进，避免"永不完成"。
        note_sync_batch_start(len(to_store))
        sync_progress_started = True
        await publish_sync_progress(get_sync_progress())

        context_batches: list[BatchContext] = []

        async def _context_step(step, batch: BatchContext) -> None:
            try:
                await step(batch)
            except Exception as exc:  # noqa: BLE001 — 关联旁路不改变生产返回或原异常
                invalidate_batch(batch)
                batch.snapshot_epoch = None
                logger.warning("关联旁路阶段失败：%s", type(exc).__name__)

        async def _run_front(
            batch_index: int, batch: list[InternalMessage]
        ) -> tuple[int, BatchContext]:
            """锁外阶段：enrich（OCR 等）→ 同人连发聚合 → 孤立短句分流 → classify。"""
            raw_pure_image_flags = [
                bool(m.image_urls) and bool(PLACEHOLDER_ONLY_RE.match(m.content))
                for m in batch
            ]
            bctx = BatchContext(messages=batch, client=client)
            context_batches.append(bctx)
            for stage in enrich_stages:
                await stage.run(bctx, ctx)

            burst_params = burst_params_for_debounce(
                int(config.realtime_burst_debounce_seconds)
            )
            units, unit_vision_images = build_burst_units(
                bctx.messages,
                vision_images=bctx.vision_images,
                raw_pure_image_flags=raw_pure_image_flags,
                **burst_params,
                vision_max_images=config.ai_vision_max_images,
            )
            bctx.classify_units = units
            await _context_step(prepare_context, bctx)

            skipped_indexes = {
                ui
                for ui, unit in enumerate(units)
                if _is_isolated_short_unit(unit, unit_vision_images)
            }
            bctx.classify_skipped_indexes = skipped_indexes
            if len(skipped_indexes) == len(units):
                # 全批均为孤立短句单元：跳过 classify（零 LLM 调用、零 exclude 观察），
                # 置非 None 空 outcome 由 _mark_skipped 落终态防钉窗。
                bctx.outcomes = ClassifyOutcome(
                    results=[], failed=[], observations=[]
                )
                bctx.classify_checks = []
                return batch_index, bctx

            full_messages = bctx.messages
            full_vision = bctx.vision_images
            index_map = [
                ui for ui in range(len(units)) if ui not in skipped_indexes
            ]
            sub_messages = [units[ui].classify_msg for ui in index_map]
            try:
                bctx.messages = sub_messages
                bctx.vision_images = unit_vision_images
                for stage in classify_stages:
                    await stage.run(bctx, ctx)
            finally:
                bctx.messages = full_messages
                bctx.vision_images = full_vision
            if skipped_indexes:
                _remap_classify_outputs(bctx, index_map, len(sub_messages))
            return batch_index, bctx

        async def _drain_session(
            ticket: _CommitTicket, batch_indices: list[int]
        ) -> None:
            """单会话顺序消费者：锁外等待跨调用前驱后，按批序号顺序提交与收尾。"""
            nonlocal total_inserted, total_dupes, total_skipped
            nonlocal total_merged, total_failed, total_already_done, completed_in_batch
            bctx = None
            try:
                # 仅在锁外等待同会话前驱；shield 防止本协程被取消时反向取消前驱 Future
                if ticket.prev_done is not None:
                    await asyncio.shield(ticket.prev_done)
                for bi in batch_indices:
                    _idx, bctx = await front_tasks[bi]
                    await _context_step(observe_context, bctx)
                    batch_start = time_module.perf_counter()
                    outcome = bctx.outcomes
                    failed_set = set(outcome.failed) if outcome else set()
                    units = bctx.effective_units()
                    # 锁外预计算：存储相阶段（dedup + post_insert）的 before_run——
                    # dedup 做行规划/批内预嵌入，rag 等后置阶段做各自的预嵌入；网络调用
                    # 只允许发生在锁外（避免在 _storage_lock 内 await 远程嵌入阻塞管道）。
                    # 例外是锁内的判官类 chat（dedup 判票/strong、merge 判官）：
                    # 判定与入库/add_to_cache 有批内顺序依赖（先行消息入库后后续判定
                    # 要能看到），且并发批次靠锁串行化防互相漏判——不能移出，以
                    # _JUDGE_TIMEOUT（45s）单请求超时限制锁的最坏持有时间。
                    # 生成通道激活时 merge 标题重拟改在 after_run 锁外，未激活时
                    # 仍在锁内走同一超时约束。
                    for stage in [*dedup_stages, *merge_stages]:
                        before = getattr(stage, "before_run", None)
                        if before is not None:
                            await before(bctx, ctx)
                    # 存储锁内：判重/入库/缓存 → 跳过标记 → 同话题合并（原子段）
                    already_done_msgs = 0
                    already_processed: set[str] = set()
                    async with _storage_lock:
                        # 提交前成员终态复查：根除并发实时/回填交叠构组导致的主键冲突或成员抢占
                        already_processed = await are_messages_processed(
                            source, [m.msg_id for m in bctx.messages]
                        )
                        if already_processed:
                            for ui, unit in enumerate(units):
                                done_cnt = sum(
                                    1
                                    for m in unit.member_msgs
                                    if m.msg_id in already_processed
                                )
                                if done_cnt == len(unit.member_msgs):
                                    bctx.overlap_done_units.add(ui)
                                    already_done_msgs += len(unit.member_msgs)
                                elif done_cnt > 0:
                                    bctx.overlap_partial_units.add(ui)
                                    logger.warning(
                                        "并发交叠构组退让：单元 %s 中 %d/%d 条已由前驱处理，"
                                        "剩余 %d 条保留待回填重新构组",
                                        unit.unit_id,
                                        done_cnt,
                                        len(unit.member_msgs),
                                        len(unit.member_msgs) - done_cnt,
                                    )
                        for stage in dedup_stages:
                            await stage.run(bctx, ctx)
                        await _mark_skipped(bctx, failed_set)
                        for stage in merge_stages:
                            await stage.run(bctx, ctx)
                    # 锁外批量持久化本批新增向量等收尾（一次 DB 调用）
                    for stage in [*dedup_stages, *merge_stages]:
                        after = getattr(stage, "after_run", None)
                        if after is not None:
                            await after(bctx, ctx)
                    try:
                        await publish_context(bctx, complete=(
                            outcome is not None and not failed_set
                            and not bctx.overlap_done_units and not bctx.overlap_partial_units))
                    except Exception as exc:  # noqa: BLE001 — 关联旁路不改变生产返回或原异常
                        invalidate_batch(bctx)
                        logger.warning("关联快照发布失败：%s", type(exc).__name__)
                    if bctx.context_handle is not None:
                        bctx.context_handle.release()
                    # 按成员粒度核算失败/退让未处理原始消息条数，与同步进度/日志/SSE 对齐
                    failed_msg_count = 0
                    for ui, unit in enumerate(units):
                        if ui in bctx.overlap_done_units:
                            continue
                        if ui in bctx.overlap_partial_units:
                            failed_msg_count += sum(
                                1
                                for m in unit.member_msgs
                                if m.msg_id not in already_processed
                            )
                        elif ui in failed_set:
                            failed_msg_count += len(unit.member_msgs)
                    # 累计与扣减同步进度之间无 await，保证异常/取消时 finally 补扣精确归零
                    batch_count = len(bctx.messages)
                    total_inserted += len(bctx.inserted)
                    total_dupes += bctx.dupes
                    total_skipped += bctx.skipped
                    total_merged += bctx.merged
                    total_failed += failed_msg_count
                    total_already_done += already_done_msgs
                    completed_in_batch += batch_count
                    note_sync_batch_done(batch_count)
                    await publish_sync_progress(get_sync_progress())

                    logger.debug(
                        "批 #%d: %d 条 → 入库 %d, 重复 %d, 跳过 %d, 合并 %d, 失败 %d (%s)",
                        bi,
                        batch_count,
                        len(bctx.inserted),
                        bctx.dupes,
                        bctx.skipped,
                        bctx.merged,
                        failed_msg_count,
                        fmt_dur(time_module.perf_counter() - batch_start),
                    )

                    # 合并会改动/删除已发布卡片，即使本批插入被吸收也要通知前端重拉
                    if bctx.inserted or bctx.merged > 0:
                        await publish_items_updated(
                            {
                                "batchIndex": bi,
                                "inserted": len(bctx.inserted),
                                "duplicates": bctx.dupes,
                                "skipped": bctx.skipped,
                                "merged": bctx.merged,
                                "failed": failed_msg_count,
                            }
                        )
            except BaseException:
                if bctx is not None:
                    invalidate_batch(bctx)
                raise
            finally:
                ticket.release()

        logger.info("并行分类 %d 批 (共 %d 条)...", len(batches), len(messages))
        classify_start = time_module.time()
        front_tasks = [
            asyncio.create_task(_run_front(i, batch)) for i, batch in enumerate(batches)
        ]
        session_tasks = [
            asyncio.create_task(_drain_session(call_tickets[key], bis))
            for key, bis in session_batches.items()
        ]
        # 等待全部会话消费者各自收尾后再传播异常：避免某会话失败触发 gather 早退，
        # 导致另一会话已持锁提交的批次被强取消而漏发 items_updated 或漏跑 after_run；
        # 外层被取消（CancelledError）时仍会中断此处并进入 finally 强回收全部任务。
        session_results = await asyncio.gather(*session_tasks, return_exceptions=True)
        for res in session_results:
            if isinstance(res, BaseException):
                raise res
    finally:
        try:
            for st in session_tasks:
                if not st.done():
                    st.cancel()
            for ft in front_tasks:
                if not ft.done():
                    ft.cancel()
            pending_reap: list[asyncio.Task[object]] = [*session_tasks, *front_tasks]
            if pending_reap:
                await asyncio.gather(*pending_reap, return_exceptions=True)
        finally:
            for context_batch in locals().get("context_batches", []):
                if context_batch.context_handle is not None:
                    context_batch.context_handle.release()
            # 兜底释放全部本轮票据（已释放者幂等跳过），确保早退/异常/取消绝不卡死后继
            for ticket in call_tickets.values():
                ticket.release()
            # 异常/取消路径兜底：仅在已计入 note_sync_batch_start 后补扣未完成批，
            # 避免进度指示器卡死或在早退路径误扣。
            if sync_progress_started:
                remaining = len(to_store) - completed_in_batch
                if remaining > 0:
                    note_sync_batch_done(remaining)
                    await publish_sync_progress(get_sync_progress())

    logger.info("分类完成 (%s)", fmt_dur(time_module.time() - classify_start))
    logger.info(
        "总计: %d 入库, %d 重复, %d 闲聊, %d 合并, %d 失败待回填",
        total_inserted,
        total_dupes,
        total_skipped,
        total_merged,
        total_failed,
    )

    processed_any = (
        total_inserted + total_dupes + total_skipped + total_already_done > 0
    )
    if processed_any:
        # 有实际处理产出（入库/去重/闲聊跳过均算消息已处理）才刷新
        # "上次同步"并清错误；仅当全部消息失败（三者全为 0）时视为零产出，
        # 保持旧状态，避免前端误报同步成功（旧实现中分类失败会抛错中止）。
        set_status(
            {
                "lastSync": datetime.now(UTC).isoformat(),
                "lastError": "",
                "lastWarning": "",  # 管道正常产出，清除阶段缺失等提示
            }
        )
    else:
        logger.warning("本轮零产出：%d 条失败待回填，不刷新 lastSync", total_failed)
    # True/False 的返回契约见本函数 docstring；此处 False 的成因是「本轮零产出
    # （全部消息分类失败）」——poll_cycle 据此跳过水位推进，失败消息由"最早未处理
    # 消息钉窗"在后续轮次找回；实时路径忽略返回值。
    return processed_any
