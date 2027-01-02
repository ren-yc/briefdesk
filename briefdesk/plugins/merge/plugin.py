"""会话内同话题片段合并阶段插件（slot=post_insert）。

run（存储锁内，由骨架持有锁）：新卡（batch.inserted）与 DB 中同会话
同类别、msg_time 窗口内的未核实卡经 AI 判官逐对判定，同一话题折入
最早头卡（key_info/quote/图片并集去重；多时间点集合化合并）；合并通过
merge_absorbed_item 同事务更新存活卡、将吸收卡全部成员与单条头消息归属
转移至存活卡并删除吸收卡（保留 raw_messages 与 enriched_messages）；
重拟标题在生成通道未激活时于 run 内即时执行，激活时由 after_run 锁外补写
（写 title 时短暂持 storage_lock）；去重缓存同步走 ctx.dedup 服务端口
（dedup 插件未启用时跳过）。
候选来自 DB 查询而非当前批次，实时批=1 与回填批都能跨批合并。
"""

import json
import logging
from typing import Any

from briefdesk import ai_ports, ai_roles, telemetry
from briefdesk.attach_judge import compute_pair_meta
from briefdesk.burst import IMAGE_SHORTCUT_SOURCES, is_pure_image_text
from briefdesk.config import config
from briefdesk.context.runtime import invalidate_batch, note_committed_merge
from briefdesk.db import (
    get_item_by_id,
    get_item_member_msg_ids,
    get_merge_candidates,
    merge_absorbed_item,
    update_item_title,
)
from briefdesk.masking import normalize_subject
from briefdesk.plugin.base import PluginContext, StagePlugin
from briefdesk.plugins.merge.engine import (
    _merge_image_urls,
    _merge_key_info,
    _merge_quote,
    _merge_time_points,
    _parse_extra_json,
    judge_merge,
    summarize_title,
)
from briefdesk.types import (
    BatchContext,
    MergeCard,
    MergeCheck,
    MergeTitleCheck,
    PendingTitleRewrite,
    ReembedEntry,
)

logger = logging.getLogger(__name__)


def _images_from_db(raw: object) -> list[str]:
    """DB 的 image_urls（JSON 数组字符串或空串）→ 字符串列表（解析失败返回空）。"""
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(u) for u in raw if u]
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(u) for u in data if u]


def _unpack_reembed_entry(
    entry: ReembedEntry,
) -> tuple[str, str, str, list[str] | None, str, bool | None]:
    if len(entry) == 6:
        return entry
    item_id, title, quote, imgs, src = entry
    return item_id, title, quote, imgs, src, None


def _candidate_cosine(
    ctx: PluginContext, row: Any, cand: Any
) -> float | None:
    """候选对余弦（预筛门与真值记录共用单点）：去重缓存中两侧条目的向量。

    标题+原文口径，查询与缓存同源对称（与去重预嵌入同一 `_embedding_text`
    产出，不重写口径）；须在合并改写缓存前调用。任一侧无向量（嵌入未
    启用/缓存未就绪/条目缺失）返回 None——预筛门与记录各按自身语义降级。
    """
    get_emb = getattr(ctx.dedup, "cached_embedding", None)
    if get_emb is None:
        return None
    try:
        new_emb = get_emb(row.item_id)
        cand_emb = get_emb(cand["id"])
        # 类型守卫：非 list（如测试桩的 Mock 返回值）按无向量处理
        if not isinstance(new_emb, list) or not isinstance(cand_emb, list):
            return None
        return ai_ports.cosine_similarity(new_emb, cand_emb)
    except Exception:
        logger.debug("merge 候选对余弦计算失败（忽略）", exc_info=True)
        return None


def _record_cosine_truth(
    ctx: PluginContext, row: Any, cand: Any, verdict: bool | None, cos: float | None = None
) -> None:
    """判官返回后旁路记录候选对的（余弦, 判定真值）——预筛门限标定输入。

    verdict 沿用判官语义：True=SAME/应合并，False=DIFF/不合并，None=判官
    不可用（判定未知）。余弦默认经 `_candidate_cosine` 现算（保持旧调用
    形态）；预筛门已算过时经 cos 参数传入复用，不重复取向量。记录缺失只
    影响标定数据量，绝不连坐合并判定。
    """
    if cos is None:
        cos = _candidate_cosine(ctx, row, cand)
    if cos is None:
        return
    try:
        telemetry.record_cosine_truth(row.msg.source, cos, verdict)
    except Exception:
        logger.debug("merge 余弦-真值记录失败（忽略）", exc_info=True)


class MergePlugin(StagePlugin):
    """同话题合并阶段插件（显式实现 StagePlugin；入口见模块底部 `plugin` 实例）。"""

    name = "merge"
    version = "1.0.0"
    dependencies: tuple[str, ...] = (
        "dedup",
        "ai_provider",  # 判官/重拟标题依赖 AI 供应商
    )
    conflicts: tuple[str, ...] = ()
    core = True  # 核心插件：始终装配，不受 PLUGINS 过滤
    slot = "post_insert"
    priority = 0

    async def setup(self, ctx: PluginContext) -> None:
        ctx.register_stage(self)

    async def activate(self, ctx: PluginContext) -> None: ...

    async def teardown(self) -> None: ...

    async def run(self, batch: BatchContext, ctx: PluginContext) -> None:
        if config.merge_window_minutes <= 0 or not batch.inserted:
            return
        merged = 0
        # 生成通道已激活才把重拟标题推迟到 after_run 锁外完成（慢生成不占
        # 存储锁）；未配置时保持旧路径：run 内即时重拟、结果直接写库。
        defer_title = ai_roles.resolve_role(config, ai_ports.ROLE_GEN).active
        window_seconds = config.merge_window_minutes * 60
        # 同批前序合并中被更新过的存活卡 id 集合：后续遍历到该行时必须从 DB 重读最新整卡快照，
        # 避免拿最初的 row.msg/row.result 覆写掉刚吸收进来的正文、图片、关键信息与时间点。
        updated_survivors: set[str] = set()
        for row in batch.inserted:
            if row.item_id in batch.item_redirects:
                continue
            row_title = row.title
            row_key_info = row.result.key_info or ""
            row_quote = row.msg.content
            row_subject = normalize_subject(row.result.subject) or ""
            row_start = row.result.start or ""
            row_end = row.result.end or ""
            row_extra_times: Any = row.result.extra_times
            row_msg_time = row.msg.timestamp
            row_sender_name = row.msg.sender_name or ""
            row_source_msg_id = row.msg.msg_id
            row_session_id = row.msg.session_id
            row_images_json = (
                json.dumps(row.msg.image_urls) if row.msg.image_urls else ""
            )
            row_images_list = list(row.msg.image_urls)
            row_article_url = row.msg.article_url or ""
            row_category = row.result.category
            row_allow_shortcut_override: bool | None = None
            if row.item_id in updated_survivors:
                fresh = await get_item_by_id(row.item_id)
                if fresh is None or fresh.get("is_verified", 0) != 0 or fresh.get("remind_at"):
                    continue
                row_title = fresh["title"] or ""
                row_key_info = fresh["key_info"] or ""
                row_quote = fresh["source_quote"] or ""
                row_subject = fresh["subject"] or ""
                row_start = fresh["start"] or ""
                row_end = fresh["end"] or ""
                row_extra_times = fresh.get("extra_times") or ""
                row_msg_time = fresh["msg_time"]
                row_sender_name = fresh.get("sender_name") or row_sender_name
                row_source_msg_id = fresh.get("source_msg_id") or row_source_msg_id
                row_session_id = fresh.get("session_id") or row_session_id
                row_images_json = fresh["image_urls"] or ""
                row_images_list = _images_from_db(row_images_json)
                row_article_url = fresh.get("article_url") or ""
                row_category = fresh["category"] or row_category
                get_shortcut_now = getattr(
                    ctx.dedup, "cached_allow_image_shortcut", None
                )
                cached_now = (
                    get_shortcut_now(row.item_id)
                    if get_shortcut_now is not None
                    else None
                )
                row_allow_shortcut_override = (
                    cached_now if isinstance(cached_now, bool) else False
                )
            candidates = await get_merge_candidates(
                source=row.msg.source,
                session_id=row_session_id,
                category=row_category,
                around_ts=row_msg_time,
                window_seconds=window_seconds,
                exclude_ids=[row.item_id],
                limit=config.merge_max_candidates,
            )
            if not candidates:
                continue
            member_ids_map = await get_item_member_msg_ids(
                [row.item_id, *[c["id"] for c in candidates]]
            )
            row_member_ids = member_ids_map.get(row.item_id) or (
                row.member_msg_ids
                if row.member_msg_ids
                else ((row_source_msg_id,) if row_source_msg_id else ())
            )
            for cand in candidates:
                # 已设提醒的卡不参与合并：吸收它会丢用户提醒，保守跳过
                if cand.get("remind_at"):
                    continue
                cand_desc = " ".join(
                    x
                    for x in (cand["title"], cand["key_info"], cand["source_quote"])
                    if x
                )
                # 新卡判官证据改用 row.msg.content（完整原文），
                # 与头卡 cand["source_quote"]（完整原文）对称——此前用
                # row.result.quote（AI 摘录，可为空/与原文不同），判官两侧
                # 证据不对称，且观察记录 tail.source_quote 记的是 msg.content，
                # 与判官实际所见不一致。
                new_desc = " ".join(
                    x
                    for x in (row_title, row_key_info, row_quote)
                    if x
                )
                # 余弦预筛门（判官减负，与 dedup 阈值体系独立）：候选对余弦
                # 低于 MERGE_PREFILTER_THRESHOLD 直接判不合并，不经 AI。
                # 仅嵌入向量齐备时生效；未启用/向量缺失/阈值未标定（默认
                # -1 关闭）时全部候选照常走判官。门限须由余弦-真值记录的
                # ROC 标定产生（保 99.5% 真阳性的安全下限）——互补片段余弦
                # 天然低，预筛漏掉的真合并会拉低合并判定质量（merge 基准
                # 指标不降是开启前提）。
                cos = _candidate_cosine(ctx, row, cand)
                if (
                    config.merge_prefilter_threshold >= 0
                    and cos is not None
                    and cos < config.merge_prefilter_threshold
                ):
                    telemetry.record("merge.prefilter_skip", row.msg.source)
                    continue
                same_sender, delta_seconds = compute_pair_meta(
                    "",
                    cand.get("sender_name") or "",
                    int(cand.get("msg_time") or 0),
                    "",
                    row_sender_name,
                    int(row_msg_time or 0),
                )
                same = await judge_merge(
                    cand["title"] or "",
                    cand_desc,
                    row_title,
                    new_desc,
                    same_sender=same_sender,
                    delta_seconds=delta_seconds,
                    # 源维度取新消息侧（tail）：与下方余弦-真值记录同侧
                    source=row.msg.source,
                )
                # 余弦-真值旁路记录（含 None=判官不可用；余弦须在合并改写
                # 缓存前取，此处时点正确）。预筛门放行后才记录：被门挡下的
                # 候选没有判定真值，且门限标定分布应反映判官实际所见。
                _record_cosine_truth(ctx, row, cand, same, cos)
                if same is None:
                    # 判官失败：保守不合并；失败不构成判定依据，不记录观察数据
                    continue
                cand_member_ids = member_ids_map.get(cand["id"]) or (
                    (cand.get("source_msg_id") or "",)
                    if cand.get("source_msg_id")
                    else ()
                )
                mcheck = MergeCheck(
                    same=same,
                    head=MergeCard(
                        title=cand["title"] or "",
                        desc=cand_desc,
                        key_info=cand["key_info"] or "",
                        subject=cand["subject"] or "",
                        sender_name=cand.get("sender_name") or "",
                        session_id=cand.get("session_id") or "",
                        group_name=cand.get("source_group") or "",
                        msg_time=cand.get("msg_time") or 0,
                        source=cand.get("source") or "",
                        msg_id=cand.get("source_msg_id") or cand["id"],
                        source_quote=cand["source_quote"] or "",
                        image_urls=_images_from_db(cand.get("image_urls") or ""),
                        member_msg_ids=cand_member_ids,
                    ),
                    tail=MergeCard(
                        title=row_title,
                        desc=new_desc,
                        key_info=row_key_info,
                        subject=row_subject,
                        sender_name=row_sender_name,
                        session_id=row_session_id,
                        group_name=row.msg.group_name,
                        msg_time=row_msg_time,
                        source=row.msg.source,
                        msg_id=row_source_msg_id,
                        source_quote=row_quote,
                        image_urls=row_images_list,
                        member_msg_ids=row_member_ids,
                    ),
                    same_sender=same_sender,
                    delta_seconds=delta_seconds,
                )
                batch.merge_checks.append(mcheck)
                if not same:
                    continue
                # 存活卡 = msg_time 最早的话题头卡（保证同一话题收敛到同一张卡）
                survive: dict[str, Any]
                absorb: dict[str, Any]
                if cand["msg_time"] <= row_msg_time:
                    survive = {
                        "id": cand["id"],
                        "source": cand["source"],
                        "msg_id": cand.get("source_msg_id") or "",
                        "title": cand["title"],
                        "key_info": cand["key_info"] or "",
                        "quote": cand["source_quote"] or "",
                        "subject": cand["subject"] or "",
                        "start": cand["start"] or "",
                        "end": cand["end"] or "",
                        "extra_times": cand.get("extra_times") or "",
                        "msg_time": cand["msg_time"],
                        "image_urls": cand["image_urls"] or "",
                        "article_url": cand.get("article_url") or "",
                    }
                    absorb = {
                        "id": row.item_id,
                        "source": row.msg.source,
                        "msg_id": row.msg.msg_id,
                        "title": row_title,
                        "key_info": row_key_info,
                        "quote": row_quote,
                        "subject": row_subject,
                        "start": row_start,
                        "end": row_end,
                        "extra_times": row_extra_times,
                        "msg_time": row_msg_time,
                        "image_urls": row_images_json,
                        "article_url": row_article_url,
                    }
                else:
                    survive = {
                        "id": row.item_id,
                        "source": row.msg.source,
                        "msg_id": row.msg.msg_id,
                        "title": row_title,
                        "key_info": row_key_info,
                        "quote": row_quote,
                        "subject": row_subject,
                        "start": row_start,
                        "end": row_end,
                        "extra_times": row_extra_times,
                        "msg_time": row_msg_time,
                        "image_urls": row_images_json,
                        "article_url": row_article_url,
                    }
                    absorb = {
                        "id": cand["id"],
                        "source": cand["source"],
                        "msg_id": cand.get("source_msg_id") or "",
                        "title": cand["title"],
                        "key_info": cand["key_info"] or "",
                        "quote": cand["source_quote"] or "",
                        "subject": cand["subject"] or "",
                        "start": cand["start"] or "",
                        "end": cand["end"] or "",
                        "extra_times": cand.get("extra_times") or "",
                        "msg_time": cand["msg_time"],
                        "image_urls": cand["image_urls"] or "",
                        "article_url": cand.get("article_url") or "",
                    }
                merged_quote = _merge_quote([survive["quote"], absorb["quote"]])
                merged_title = survive["title"]
                merged_subject = survive["subject"] or absorb["subject"]
                # 多时间点集合化合并：主值取每类最早，其余全部进结构化 extra_times，
                # 供卡片徽章与日历逐点渲染，一个不丢
                merged_start, merged_end, merged_extra = _merge_time_points(
                    [
                        ("start", survive["start"]),
                        ("start", absorb["start"]),
                        ("end", survive["end"]),
                        ("end", absorb["end"]),
                    ],
                    _parse_extra_json(survive["extra_times"])
                    + _parse_extra_json(absorb["extra_times"]),
                )
                merged_key = _merge_key_info(
                    [survive["key_info"], absorb["key_info"]]
                )
                merged_msg_time = min(survive["msg_time"], absorb["msg_time"])
                # 合并后重拟标题：卡片内容已变，头句未必概括合并后的完整话题；
                # 重拟失败（None）保守回退原标题。生成通道已激活时推迟到
                # after_run 锁外补写，未激活时保持旧路径（锁内即时调用）。
                if not defer_title:
                    merged_title = await summarize_title(
                        merged_title, merged_key, merged_quote, source=row.msg.source
                    ) or merged_title
                # 重拟标题观察记录（期望关键词由观察方从 key_info 拆分——来自
                # 分类阶段而非本判官，可作独立 ground truth）
                mcheck.title = MergeTitleCheck(
                    old_title=survive["title"],
                    key_info=merged_key,
                    quote=merged_quote,
                )
                merged_images = _merge_image_urls(
                    [survive["image_urls"], absorb["image_urls"]]
                )
                try:
                    merged_imgs = json.loads(merged_images) if merged_images else None
                except json.JSONDecodeError:
                    merged_imgs = None
                get_shortcut = getattr(
                    ctx.dedup, "cached_allow_image_shortcut", None
                )
                cand_cached_shortcut = (
                    get_shortcut(cand["id"]) if get_shortcut is not None else None
                )
                if isinstance(cand_cached_shortcut, bool):
                    cand_shortcut = cand_cached_shortcut
                else:
                    cand_shortcut = (
                        bool(_images_from_db(cand.get("image_urls") or ""))
                        and (cand.get("source") or "") in IMAGE_SHORTCUT_SOURCES
                        and is_pure_image_text(cand.get("source_quote") or "")
                    )
                if row_allow_shortcut_override is not None:
                    row_shortcut = (
                        row_allow_shortcut_override
                        and bool(row_images_list)
                        and row.msg.source in IMAGE_SHORTCUT_SOURCES
                        and is_pure_image_text(row_quote)
                    )
                else:
                    row_shortcut = (
                        bool(row.is_pure_image_only)
                        and bool(row_images_list)
                        and row.msg.source in IMAGE_SHORTCUT_SOURCES
                        and is_pure_image_text(row_quote)
                    )
                merged_allow_shortcut = (
                    cand_shortcut
                    and row_shortcut
                    and bool(merged_imgs)
                    and survive["source"] in IMAGE_SHORTCUT_SOURCES
                    and is_pure_image_text(merged_quote)
                )
                try:
                    await merge_absorbed_item(
                        survive["id"],
                        absorb["id"],
                        absorb_source=absorb["source"],
                        absorb_msg_id=absorb["msg_id"],
                        title=merged_title,
                        key_info=merged_key,
                        source_quote=merged_quote,
                        subject=merged_subject,
                        start=merged_start,
                        end=merged_end,
                        msg_time=merged_msg_time,
                        image_urls=merged_images,
                        extra_times=json.dumps(merged_extra) if merged_extra else "",
                        # 原文链接合并：存活卡优先，缺失则继承被吸收卡——文章卡片
                        # 拆条的同话题多卡合并后「原文链接」不从卡片上消失
                        article_url=survive["article_url"] or absorb["article_url"],
                    )
                except BaseException:
                    invalidate_batch(batch, uncertain=True)
                    raise
                note_committed_merge(batch, absorb["id"], row.msg.timestamp)
                batch.item_redirects[absorb["id"]] = survive["id"]
                updated_survivors.add(survive["id"])
                batch.reembed_queue = [
                    entry for entry in batch.reembed_queue if entry[0] != absorb["id"]
                ]
                batch.title_rewrite_queue = [
                    job
                    for job in batch.title_rewrite_queue
                    if job.item_id != absorb["id"]
                ]
                # 去重缓存同步：删两张、按合并后文本重加存活卡（带合并后图片集合
                # 与保守推导的纯图短路资格）；未带向量（不参与余弦候选），
                # after_run 或重启后由缓存加载补齐
                if ctx.dedup is not None:
                    ctx.dedup.remove_items([survive["id"], absorb["id"]])
                    survive_members = (
                        await get_item_member_msg_ids([survive["id"]])
                    ).get(survive["id"]) or tuple(
                        dict.fromkeys((*cand_member_ids, *row_member_ids))
                    )
                    survive_session_id = (
                        cand.get("session_id") or row_session_id
                        if survive["id"] == cand["id"]
                        else row_session_id
                    )
                    ctx.dedup.add_to_cache(
                        survive["id"],
                        merged_title,
                        image_urls=merged_imgs,
                        source=survive["source"],
                        source_quote=merged_quote,
                        allow_image_shortcut=merged_allow_shortcut,
                        source_msg_id=survive["msg_id"],
                        member_msg_ids=survive_members,
                        session_id=survive_session_id,
                        msg_time=int(merged_msg_time or 0),
                    )
                    # 补嵌请求锁内登记、after_run 锁外消化：
                    # 合并后文本未嵌入，存活卡否则退出余弦候选直到重启
                    batch.reembed_queue = [
                        entry
                        for entry in batch.reembed_queue
                        if entry[0] != survive["id"]
                    ]
                    batch.reembed_queue.append(
                        (
                            survive["id"],
                            merged_title,
                            merged_quote,
                            merged_imgs,
                            survive["source"],
                            merged_allow_shortcut,
                        )
                    )
                if defer_title:
                    job = PendingTitleRewrite(
                        item_id=survive["id"],
                        old_title=survive["title"],
                        key_info=merged_key,
                        quote=merged_quote,
                        source=row.msg.source,
                        image_urls=merged_imgs,
                        allow_image_shortcut=merged_allow_shortcut,
                    )
                    # 同一张存活卡在同批内可被多次合并：只留最后一份快照，
                    # after_run 按最终内容补拟一次。
                    for i, old_job in enumerate(batch.title_rewrite_queue):
                        if old_job.item_id == job.item_id:
                            batch.title_rewrite_queue[i] = job
                            break
                    else:
                        batch.title_rewrite_queue.append(job)
                logger.info(
                    '会话合并: "%s" ← 吸收 "%s" (%s)',
                    merged_title,
                    absorb["title"],
                    row.msg.group_name,
                )
                merged += 1
                break  # 每张新卡最多并入一张头卡
        batch.merged = merged

    async def after_run(self, batch: BatchContext, ctx: PluginContext) -> None:
        """锁外：先补写合并后标题，再对存活卡补嵌入。

        生成通道激活时，run 只把重拟标题登记为待办（不调 AI）；此处锁外
        调 summarize_title，再持 storage_lock 用单语句 UPDATE 落地标题，
        随后按最终 title+quote 补嵌并 add_to_cache 全字段覆盖——慢生成
        不再占用存储锁。未激活生成通道时 title_rewrite_queue 为空，行为
        与旧路径一致：run 已把标题写好，这里只负责补嵌。

        嵌入失败静默——不劣于旧行为（重启后由缓存加载补齐）。
        add_to_cache 幂等更新为全字段覆盖，须带上 run 时登记的完整参数，
        否则图片短路/来源字段会被默认值清空。
        """
        final_titles: dict[str, str] = {}
        stale_ids: set[str] = set()
        title_queue = getattr(batch, "title_rewrite_queue", None) or []
        title_jobs = {job.item_id: job for job in title_queue}
        from briefdesk.db import (
            get_existing_item_ids,
            get_item_texts_by_ids,
            get_item_title_snapshot,
            storage_lock,
        )

        if title_queue:
            # 锁外复查存在性；标题生成与补嵌的物理时点都在锁外（网络调用）。
            existing_titles = await get_existing_item_ids(
                [job.item_id for job in title_queue]
            )
            for job in title_queue:
                if job.item_id not in existing_titles:
                    continue
                # 紧贴网络调用前再确认一次；锁不能跨网络持有，残余窗口是本设计
                # 的既有边界（写回另有整行快照条件）。
                if not await get_existing_item_ids([job.item_id]):
                    continue
                expected_image_urls = (
                    json.dumps(job.image_urls) if job.image_urls else ""
                )
                new_title = await summarize_title(
                    job.old_title, job.key_info, job.quote, source=job.source
                )
                if new_title is None:
                    # 生成等待期间被并发合并/忽略/删掉：旧快照不能再补嵌回缓存
                    if await get_item_title_snapshot(job.item_id) != (
                        job.old_title,
                        job.key_info,
                        job.quote,
                        expected_image_urls,
                        0,
                    ):
                        stale_ids.add(job.item_id)
                    continue
                async with storage_lock:
                    changed = await update_item_title(
                        job.item_id,
                        new_title,
                        expected_title=job.old_title,
                        expected_key_info=job.key_info,
                        expected_source_quote=job.quote,
                        expected_image_urls=expected_image_urls,
                    )
                    if changed and ctx.dedup is not None:
                        # 旧 DIFFERENT 结论对新标题不再成立；失效必须紧跟
                        # UPDATE 在锁内完成，不能等锁外的补嵌结束。
                        ctx.dedup.invalidate_negcache([job.item_id])
                        add_kwargs: dict[str, Any] = {}
                        if job.allow_image_shortcut is not None:
                            add_kwargs["allow_image_shortcut"] = job.allow_image_shortcut
                        ev_rows = await get_item_texts_by_ids([job.item_id])
                        if ev_rows:
                            ev = ev_rows[0]
                            add_kwargs["source_msg_id"] = ev.get("source_msg_id", "")
                            add_kwargs["member_msg_ids"] = ev.get("member_msg_ids", ())
                            add_kwargs["session_id"] = ev.get("session_id", "")
                            add_kwargs["msg_time"] = ev.get("msg_time", 0)
                        ctx.dedup.add_to_cache(
                            job.item_id,
                            new_title,
                            image_urls=job.image_urls,
                            source=job.source,
                            source_quote=job.quote,
                            **add_kwargs,
                        )
                if changed:
                    final_titles[job.item_id] = new_title
                else:
                    # 快照已被并发合并改写（或条目刚被删/忽略/核实）：旧标题
                    # 快照不覆盖新内容，也不再拿过期文本补嵌/回填缓存。
                    stale_ids.add(job.item_id)

        if not batch.reembed_queue or ctx.dedup is None:
            return
        from briefdesk.ai_ports import (  # 延迟：依赖 ai_provider 插件
            embed_texts,
            is_embedding_enabled,
        )
        if not is_embedding_enabled():
            # 嵌入未启用（EMBED_API_BASE 留空，默认配置）时 embed_api_base
            # 回退 chat 端点，embed_texts 必然打出一发注定失败的 /embeddings
            # 并触发 embedding_disabled 公告链路——每个含合并的批白发一次
            # 网络请求。此处只拦「嵌入禁用」这一确定无益的场景；嵌入启用但
            # dedup 缓存加载失败（_embed_cache_ok=False）时补嵌仍有价值。
            return
        from briefdesk.plugins.dedup.engine import _embedding_text

        # 锁外复查存在性：run 释放存储锁后、本 after_run 嵌入
        # 返回前，用户可能已删除该卡（缓存经 EVENT_ITEMS_DELETED 同步清空）。
        # 若不加过滤，add_to_cache 会走「新建分支」重建幽灵条目，后续相似
        # 消息被判重、标记 processed 却无卡片，静默丢失直到重启。
        reembed_ids = [
            item_id
            for item_id, *_rest in batch.reembed_queue
            if item_id not in stale_ids
        ]
        existing = await get_existing_item_ids(reembed_ids)
        reembed = [
            entry for entry in batch.reembed_queue
            if entry[0] in existing and entry[0] not in stale_ids
        ]
        if not reembed:
            return

        try:
            vectors = await embed_texts(
                [
                    _embedding_text(final_titles.get(item_id, title), quote)
                    for item_id, title, quote, _imgs, _src, _allow in (
                        _unpack_reembed_entry(e) for e in reembed
                    )
                ]
            )
        except Exception:
            logger.debug("merge: 存活卡补嵌失败，重启后由缓存加载补齐", exc_info=True)
            return
        if len(vectors) != len(reembed):
            logger.warning(
                "merge: 补嵌返回数不符（%d/%d），跳过本轮补嵌",
                len(vectors),
                len(reembed),
            )
            return
        for (item_id, title, quote, images, source, allow_shortcut), vec in zip(
            (_unpack_reembed_entry(e) for e in reembed), vectors
        ):
            target_title = final_titles.get(item_id, title)
            job = title_jobs.get(item_id)
            if job is None:
                expected_images = json.dumps(images) if images else ""
                # 远程嵌入等待期间卡片可能被删除、忽略或再次合并：写回缓存前持锁复查快照，
                # 防止复活幽灵缓存条目或以旧图片短路资格覆盖合并后已收紧的条目。
                async with storage_lock:
                    snap = await get_item_title_snapshot(item_id)
                    if snap is None or (
                        snap[0] != target_title
                        or snap[2] != quote
                        or snap[3] != expected_images
                        or snap[4] < 0
                    ):
                        continue
                    reembed_kwargs: dict[str, Any] = {}
                    if allow_shortcut is not None:
                        reembed_kwargs["allow_image_shortcut"] = allow_shortcut
                    ev_rows = await get_item_texts_by_ids([item_id])
                    if ev_rows:
                        ev = ev_rows[0]
                        reembed_kwargs["source_msg_id"] = ev.get("source_msg_id", "")
                        reembed_kwargs["member_msg_ids"] = ev.get("member_msg_ids", ())
                        reembed_kwargs["session_id"] = ev.get("session_id", "")
                        reembed_kwargs["msg_time"] = ev.get("msg_time", 0)
                    ctx.dedup.add_to_cache(
                        item_id,
                        target_title,
                        embedding=vec,
                        image_urls=images,
                        source=source,
                        source_quote=quote,
                        **reembed_kwargs,
                    )
                continue
            expected_images = json.dumps(job.image_urls) if job.image_urls else ""
            # 嵌入等待期间再次核对整行快照；删卡或内容变了就丢弃这份过期补嵌。
            async with storage_lock:
                if await get_item_title_snapshot(item_id) != (
                    target_title,
                    job.key_info,
                    job.quote,
                    expected_images,
                    0,
                ):
                    continue
                final_shortcut = (
                    job.allow_image_shortcut
                    if job.allow_image_shortcut is not None
                    else allow_shortcut
                )
                job_kwargs: dict[str, Any] = {}
                if final_shortcut is not None:
                    job_kwargs["allow_image_shortcut"] = final_shortcut
                ev_rows = await get_item_texts_by_ids([item_id])
                if ev_rows:
                    ev = ev_rows[0]
                    job_kwargs["source_msg_id"] = ev.get("source_msg_id", "")
                    job_kwargs["member_msg_ids"] = ev.get("member_msg_ids", ())
                    job_kwargs["session_id"] = ev.get("session_id", "")
                    job_kwargs["msg_time"] = ev.get("msg_time", 0)
                ctx.dedup.add_to_cache(
                    item_id,
                    target_title,
                    embedding=vec,
                    image_urls=images,
                    source=source,
                    source_quote=quote,
                    **job_kwargs,
                )


plugin = MergePlugin()
