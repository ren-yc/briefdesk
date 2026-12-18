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
from datetime import UTC, datetime

from briefdesk import announcements
from briefdesk.config import config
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
from briefdesk.types import BatchContext, InternalMessage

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


def get_active_batches() -> int:
    """返回当前活动批次计数（只读诊断口径：暂停/排空排查时看这段在途批次）。"""
    return _active_batches


def _track_active_batches(fn):
    """process_all_batches 装饰器：执行期间维护活动批次计数。"""

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        global _active_batches
        _active_batches += 1
        try:
            return await fn(*args, **kwargs)
        finally:
            _active_batches -= 1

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
    """按 batch_size 切批。"""
    return [messages[i : i + batch_size] for i in range(0, len(messages), batch_size)]


async def _mark_skipped(bctx: BatchContext, failed_set: set[int]) -> None:
    """未选中且非失败的消息批量标记 processed（闲聊跳过）。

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
    if not outcome.results:
        rows = [
            (msg.source, msg.msg_id, msg.content)
            for i, msg in enumerate(bctx.messages)
            if i not in failed_set
        ]
    else:
        selected = {
            r.msg_index for r in outcome.results if 0 <= r.msg_index < len(bctx.messages)
        }
        rows = [
            (msg.source, msg.msg_id, msg.content)
            for i, msg in enumerate(bctx.messages)
            if i not in selected and i not in failed_set
        ]
    bctx.skipped += len(rows)
    await mark_messages_processed(rows)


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
    """对所有新消息执行完整管道：并行分类，按完成顺序入库并实时通知前端。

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
    processed_ids = await are_messages_processed(source, [m.msg_id for m in messages])

    # 单遍过滤：遍历一次，同时执行所有过滤条件
    filtered_messages = []
    filter_stats = {
        'self': 0,
        'images': 0,
        'disabled': 0,
        'processed': 0,
    }

    for m in messages:
        # 1. 自己发送的消息
        if config.ignore_self and m.is_self:
            filter_stats['self'] += 1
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
        if not enrich_stages and m.image_urls and PLACEHOLDER_ONLY_RE.match(m.content):
            filter_stats['images'] += 1
            continue

        # 3. 未启用的会话（enabled_ids 为空集时全滤——保持原监听器语义）
        if m.session_id not in enabled_ids:
            filter_stats['disabled'] += 1
            continue

        # 4. 已处理的消息
        if m.msg_id in processed_ids:
            filter_stats['processed'] += 1
            continue

        filtered_messages.append(m)

    # 过滤统计日志
    if filter_stats['self']:
        logger.info("%s 过滤自己发送: %d 条", origin, filter_stats['self'])
    if filter_stats['images']:
        logger.info(
            "%s 屏蔽纯占位符图片消息（OCR 未启用）: %d 条",
            origin,
            filter_stats['images']
        )

    # 计数日志：四道过滤在同一遍循环内完成，但此处只扣除自消息与纯占位符
    # 图片两项——「处理 N 条」因此是进入分类的上界（未扣启用会话与已处理
    # 过滤量）；这两项仅在整批滤空的 DEBUG 汇总里单独给出。
    logger.info(
        "%s 处理: %d 条 (源 %s)",
        origin,
        len(messages) - filter_stats['self'] - filter_stats['images'],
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
            filter_stats['self'],
            filter_stats['images'],
            filter_stats['disabled'],
            filter_stats['processed'],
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

    # 同步进度：入口计数进入处理的消息（含处理中的实时消息），每批完成后
    # 递减；事件携带快照驱动前端状态指示器的同步进度展示。早退路径
    # （无类别/阶段缺失）不计数——消息未在推进，避免"永不完成"。
    note_sync_batch_start(len(to_store))
    await publish_sync_progress(get_sync_progress())

    async def _run_front(
        batch_index: int, batch: list[InternalMessage]
    ) -> tuple[int, BatchContext]:
        """锁外阶段：enrich（OCR 等）+ classify。"""
        bctx = BatchContext(messages=batch, client=client)
        for stage in enrich_stages:
            await stage.run(bctx, ctx)
        for stage in classify_stages:
            await stage.run(bctx, ctx)
        return batch_index, bctx

    logger.info("并行分类 %d 批 (共 %d 条)...", len(batches), len(messages))
    classify_start = time_module.time()
    classify_tasks = [
        asyncio.create_task(_run_front(i, batch)) for i, batch in enumerate(batches)
    ]
    total_inserted = 0
    total_dupes = 0
    total_skipped = 0
    total_merged = 0
    total_failed = 0
    completed_in_batch = 0

    try:
        for completed in asyncio.as_completed(classify_tasks):
            bi, bctx = await completed
            batch_start = time_module.perf_counter()
            outcome = bctx.outcomes
            failed_set = set(outcome.failed) if outcome else set()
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
            async with _storage_lock:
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
            total_inserted += len(bctx.inserted)
            total_dupes += bctx.dupes
            total_skipped += bctx.skipped
            total_merged += bctx.merged
            total_failed += len(failed_set)
            completed_in_batch += len(bctx.messages)

            # 同步进度：本批完成处理（入库/判重/闲聊/失败均达终态），递减
            # pending；归零时快照带 done 标志，前端据此展示"已同步"后淡出
            note_sync_batch_done(len(bctx.messages))
            await publish_sync_progress(get_sync_progress())

            logger.debug(
                "批 #%d: %d 条 → 入库 %d, 重复 %d, 跳过 %d, 合并 %d, 失败 %d (%s)",
                bi,
                len(bctx.messages),
                len(bctx.inserted),
                bctx.dupes,
                bctx.skipped,
                bctx.merged,
                len(failed_set),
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
                        "failed": len(failed_set),
                    }
                )
    finally:
        for t in classify_tasks:
            if not t.done():
                t.cancel()
        # 异常/取消路径兜底：清掉尚未完成批次的 pending，避免进度指示器卡死。
        # 以 to_store（入口实际计入 note_sync_batch_start 的集合）为准：正常完成时
        # completed_in_batch == len(to_store)，此分支不触发；用 messages（过滤前）
        # 会把入口过滤掉的条数也扣一遍，正常完成路径也提前把 pending 减到 0。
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

    if total_inserted + total_dupes + total_skipped > 0:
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
    processed_any = total_inserted + total_dupes + total_skipped > 0
    return processed_any
