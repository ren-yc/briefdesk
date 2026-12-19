"""REST 轮询器 — 通过 WeFlowClient 拉取历史消息（weflow-server :5033）。

只产出源无关数据（PollResult），不触碰 DB；写库由应用层（poll_cycle）完成。

窗口模式（按会话，优先级）：
- window_start_by_session 提供该会话下界（秒级时间戳，含边界）：增量轮询，
  只拉 [下界, now]（会话水位 - overlap）；
- 会话在窗口表中缺省（无水位/新启用）：回退 BACKFILL_HOURS 窗口（启用即回填）；
- BACKFILL_HOURS=-1（全量）：不传 start（服务端不限时间），按 offset
  翻页直至 hasMore=False；单会话翻页有守卫上限。
"""

import logging
import time as time_module
from datetime import UTC, datetime

from briefdesk.config import config
from briefdesk.logger import fmt_dur
from briefdesk.masking import clean_display_name
from briefdesk.plugins.weflow.client import (
    WeFlowClient,
    WeFlowMessage,
    WeFlowNotReadyError,
    WeFlowSession,
)
from briefdesk.plugins.weflow.normalize import (
    _APPMSG_LOCAL_TYPE,
    _is_appmsg_content,
    normalize_rest,
    parse_appmsg_xml,
    pre_filter_rest,
)
from briefdesk.sources_base import ProcessedQuery, session_log_prefix
from briefdesk.types import ContactInfo, PollResult, SessionInfo

logger = logging.getLogger(__name__)

# 翻页页大小：与上游单请求媒体导出上限（200 项）对齐——轮询恒 media=True，
# 上游文档明示「超出部分保持未导出，可缩小 limit 分批取」；200 条/页保证单页
# 图片消息全部可导出（超出部分 media.url 为空，会被 pre_filter_rest 整条
# 丢弃，不进 OCR 也不入库）。依据：weflow-server（Rust）messages.rs 的
# `export_jobs.truncate(200)` —— 安装版 WeFlow（:5031）与 qqflow-server 无此限制。
_PAGE_LIMIT = 200
# 翻页守卫：单页条数 × 页数上限，防异常状态下的无界循环（总消息上限 40 万）
_MAX_PAGES = 2000


def _safe_int(value: object) -> int:
    """将排序字段安全收敛为 int（缺失/None/bool 归 0），避免测试桩或脏值抛错。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return 0


def _session_kind(s: WeFlowSession) -> tuple[bool, bool]:
    """会话类型判定 →（是否群聊, 是否公众号）。

    sessionType 权威（group/private/official/other）：chatlab 格式的 type
    实测不可靠（official 会话也返回 private），故用原生格式的 sessionType。
    缺失时回退数字 type：上游 SessionKind 枚举序为
    private=0 / group=1 / official=2 / other=3（`store::SessionKind`），
    other 与 private 同等对待（非群非公众号）。
    """
    st = s.get("sessionType", "")
    if st == "group":
        return True, False
    if st == "official":
        return False, True
    if st in ("private", "other"):
        return False, False
    # 兜底：数字 type（枚举序，见上）
    type_num = s.get("type")
    return type_num == 1, type_num == 2


async def poll(
    client: WeFlowClient,
    enabled_sessions: list[SessionInfo],
    is_processed: ProcessedQuery,
    *,
    window_start_by_session: dict[str, int | None] | None = None,
) -> PollResult:
    """执行一次完整的 REST 轮询。

        Args:
            client: WeFlowClient 实例
            enabled_sessions: 应用层传入的已启用会话列表（源不访问 DB）
            is_processed: 应用层提供的已处理查询，用于剔除已处理消息
            window_start_by_session: 应用层按会话计算的增量窗口下界
                （session_id → 秒级时间戳，含边界）；值为 None 的会话按
                BACKFILL_HOURS 回退（-1 = 拉取全部历史）

        Returns:
            PollResult: 包含 messages / sessions / contacts / session_count
    """
    result = PollResult()
    now = datetime.now(UTC)
    pull_all = config.backfill_hours == -1
    backfill_seconds = config.backfill_hours * 60 * 60
    poll_start = time_module.perf_counter()

    if pull_all:
        logger.warning(
            "BACKFILL_HOURS=-1：将拉取全部历史消息，每次同步都会全量扫描，"
            "消息量大时非常耗时且 AI 调用量激增；建议全量拉取完成后改回正常小时数"
        )
    backfill_count = 0
    if window_start_by_session is not None:
        backfill_count = sum(
            1
            for s in enabled_sessions
            if window_start_by_session.get(s.session_id) is None
        )
    window_desc = "全量" if pull_all else (
        f"按会话窗口（{backfill_count} 会话回填）" if backfill_count else "按会话窗口"
    )
    # 503 就绪门控（无账号/索引期）是启动期预期瞬态：静默跳过本轮，不污染 lastError
    try:
        await client.ensure_ready()
        contacts: dict[str, str] = await client.fetch_contacts()
        all_sessions: list[WeFlowSession] = await client.fetch_sessions()
        # 兜底：私聊/公众号的对端可能不在上游 contacts 集合（数据缺失），
        # 用会话显示名补全映射（仅私聊与公众号；群会话 id 是群号，不能当发送者）
        for s in all_sessions:
            is_group, _ = _session_kind(s)
            if not is_group and s.get("username"):
                uid = s["username"]
                if uid not in contacts:
                    name = clean_display_name(s.get("displayName"))
                    if name:
                        contacts[uid] = name
        result.contacts = [
            ContactInfo(source=client.name, sender_id=username, display_name=name)
            for username, name in contacts.items()
        ]
        logger.info("联系人加载完成: %d 名", len(contacts))

        result.sessions = [
            SessionInfo(
                source=client.name,
                session_id=s["username"],
                name=clean_display_name(s.get("displayName")) or s["username"],
                is_group=_session_kind(s)[0],
                is_official=_session_kind(s)[1],
                last_active_at=s.get("lastTimestamp", 0),
            )
            # 服务端可能产出空 username 的脏会话（数据缺陷），无 id 的会话无意义
            for s in all_sessions
            if s.get("username")
        ]
    except WeFlowNotReadyError:
        logger.info("weflow-server 未就绪（503），本轮轮询跳过")
        # 发现阶段即不可用：全部传入的启用会话都视为未成功拉取，
        # 应用层（poll_cycle）据此跳过它们的水位推进，防窗口消息永久漏拉
        result.failed_sessions = {s.session_id for s in enabled_sessions}
        return result

    result.session_count = len(enabled_sessions)

    # 会话发现之后才打：此时 result.sessions 已填充，「共发现」才有值
    logger.info(
        "poll 开始: 窗口 %s, %d 个启用会话（共发现 %d 个）",
        window_desc,
        len(enabled_sessions),
        len(result.sessions),
    )

    if not enabled_sessions:
        logger.info("无启用会话（共发现 %d 个），请在设置中启用群组", len(result.sessions))
        return result

    total_raw = 0
    total_skipped = 0
    total_self = 0  # IGNORE_SELF 预滤的自消息数（不进管道、不标记 processed）
    not_ready_skips = 0
    session_idx = 0
    # IGNORE_SELF 开启时跟踪 isSend 字段是否出现过。vendor SDK 对 native 面
    # 做形状校验（is_send 是必需字段，缺失整页即校验失败），正常不会走到
    # 「有消息却从未见过 isSend」；本跟踪仅防契约回退（如取数面切换到会丢弃
    # isSend 的 ChatLab 形状），届时自消息过滤静默失效需告警而非无声。
    saw_is_send_field = False
    # 不再查 /api/v1/group-members：其 groupNickname 出自上游从未被写入的
    # group_cards（恒空），displayName 与消息自带 senderName 同出
    # contacts.display_name()，纯冗余（每个启用群省一次请求）。

    for session in enabled_sessions:
        session_idx += 1
        session_id = session.session_id
        label = session.name or session_id
        log_prefix = session_log_prefix(session_idx, len(enabled_sessions), label)
        session_start = time_module.perf_counter()
        try:
            if pull_all:
                # 全量拉取：不传 start（服务端不限时间），不做年龄截止
                start_ts: int | None = None
                session_mode = "全量"
            else:
                start_ts = (
                    window_start_by_session.get(session_id)
                    if window_start_by_session is not None
                    else None
                )
                if start_ts is None:
                    # 无水位/新启用会话：回退窗口（启用即回填一次）
                    start_ts = int(now.timestamp()) - backfill_seconds
                    session_mode = "回填"
                else:
                    session_mode = "增量"
            cutoff = start_ts if start_ts is not None else 0
            logger.debug("%s拉取中 (%s, media=True)", log_prefix, session_mode)
            # 统一翻页：所有模式都按 offset 递增直至 hasMore=False / 空页；
            # _MAX_PAGES 仅为防异常状态下的无界循环守卫（全量/异常时打 WARNING）
            messages: list[WeFlowMessage] = []
            seen_server_ids: set[str] = set()  # 翻页期间上游插入 → offset 漂移产生跨页重复
            session_old = 0
            offset = 0
            hit_old = False
            for page in range(_MAX_PAGES):
                resp = await client.fetch_messages(
                    session_id,
                    start_ts,
                    limit=_PAGE_LIMIT,
                    offset=offset,
                    media=True,
                    not_found_ok=True,
                )
                page_msgs = resp.get("messages", [])
                if not page_msgs:
                    break
                for idx, m in enumerate(page_msgs):
                    # 响应按时间倒序：一旦碰到早于窗口的消息，本页其余只会更旧
                    # ——对齐 qqflow 的 hit_old 早停：防上游无视
                    # start 参数时深翻历史（上限 40 万条全量驻留内存）
                    if m.get("createTime", 0) < cutoff:
                        session_old += len(page_msgs) - idx
                        hit_old = True
                        break
                    msg_id = str(m["serverId"])
                    if msg_id in seen_server_ids:
                        # 同一条消息跨页重复（offset 翻页期间上游插入导致漂移）：
                        # 页内即滤（对齐 qqflow），避免重复消息驻留内存、重复
                        # 查询已处理/重复解析文章 XML
                        logger.debug("重复 serverId 跳过（翻页漂移）: %s", msg_id)
                        continue
                    seen_server_ids.add(msg_id)
                    messages.append(m)
                offset += len(page_msgs)
                if hit_old or not resp.get("hasMore"):
                    break
            else:
                logger.warning(
                    "%s达到翻页守卫上限 %d 页，窗口未拉完；水位保持不推进（该状态不会自愈："
                    "窗口只增不减，下轮必再触顶；需调大上限或停用再启用会话缩小窗口）",
                    log_prefix,
                    _MAX_PAGES,
                )
                # 记入 failed_sessions：poll_cycle 据此跳过该会话水位推进
                # （否则窗口内未拉到的更早消息永久漏拉，且无法再找回）。代价是该
                # 会话不会自愈：翻页只能从最新向旧推进，窗口起点不变、新消息又
                # 持续到达，下轮必再触顶。保留水位换取可恢复性——调大上限后尾部
                # 仍可拉到；若照常推进，尾部消息就永久丢失。
                result.failed_sessions.add(session_id)
                result.session_errors[session_id] = (
                    f"翻页达到守卫上限 {_MAX_PAGES} 页，窗口未拉完；水位不推进且不会自愈，"
                    "需调大翻页上限或停用再启用该会话缩小回填窗口"
                )
            total_raw += len(messages)

            # 普通消息按 serverId 查已处理；文章卡片按拆条粒度查
            # （msg_id=serverId_1..serverId_n，见 normalize._article_messages），否则
            # 已处理的公众号文章每轮都被当作"新"并重复归一化。
            # rawContent 在 media=1 时也保留（weflow-server 不渲染占位符），
            # 拆条数可直接解析得出。
            msg_ids: list[str] = []
            article_split_n: dict[str, int] = {}
            for m in messages:
                msg_ids.append(str(m["serverId"]))
                if m.get("localType") == _APPMSG_LOCAL_TYPE:
                    raw = m.get("rawContent") or ""
                    if not _is_appmsg_content(raw):
                        raw = m.get("content", "")
                    n = len(parse_appmsg_xml(raw))
                    if n:
                        article_split_n[str(m["serverId"])] = n
                        msg_ids.extend(f"{m['serverId']}_{i}" for i in range(1, n + 1))
            processed_set = await is_processed(msg_ids)

            # 保留在倒序响应中的原始位置 orig_idx，作为同秒正序重排的最终 tie-breaker
            candidates: list[tuple[int, WeFlowMessage]] = []
            session_new = 0
            session_skipped = 0
            session_processed = 0
            session_self = 0

            for orig_idx, msg in enumerate(messages):
                if "isSend" in msg:
                    saw_is_send_field = True
                if not pre_filter_rest(msg):
                    session_skipped += 1
                    total_skipped += 1
                    continue
                # IGNORE_SELF 预滤：自己发送的消息不进候选（避免每轮重查
                # 已处理/文章回查的无效开销；不标记 processed，关闭开关可恢复）
                if config.ignore_self and msg.get("isSend") == 1:
                    session_self += 1
                    continue

                msg_id = str(msg["serverId"])
                # 注：翻页期跨页重复已在页内循环用 seen_server_ids 过滤
                # （见上），messages 中不存在重复 serverId，此处无需再查
                if msg_id in processed_set:
                    session_processed += 1
                    continue
                # 文章卡片：拆条全部已处理 → 计"已处理"并跳过；
                # 部分处理时保留为候选，由 pipeline 入口按拆条过滤已处理部分
                split_n = article_split_n.get(msg_id)
                if split_n is not None and all(
                    f"{msg_id}_{i}" in processed_set for i in range(1, split_n + 1)
                ):
                    session_processed += 1
                    continue

                candidates.append((orig_idx, msg))

            # 正序重排：按 (createTime, sortSeq, localId, -orig_idx) 升序输出，
            # 禁止拿字符串 serverId 做字典序排序；文章拆条保持单条内 XML 文档序。
            candidates.sort(
                key=lambda item: (
                    _safe_int(item[1].get("createTime")),
                    _safe_int(item[1].get("sortSeq")),
                    _safe_int(item[1].get("localId")),
                    -item[0],
                )
            )

            for _orig_idx, msg in candidates:
                # 文章卡片：rawContent 已在 media=True 下保留，直接拆条；
                # 仍按拆条粒度查已处理（部分处理时由 pipeline 入口过滤）
                if msg.get("localType") == _APPMSG_LOCAL_TYPE:
                    raw = msg.get("rawContent") or ""
                    if not _is_appmsg_content(raw):
                        raw = msg.get("content", "")
                    articles = parse_appmsg_xml(raw)
                    if articles:
                        split_ids = [
                            f"{msg['serverId']}_{i}"
                            for i in range(1, len(articles) + 1)
                        ]
                        # 拆条 id 已随本轮 msg_ids 批量查出（processed_set），
                        # 无需对同一批拆条二次查询
                        if all(pid in processed_set for pid in split_ids):
                            session_processed += 1
                            continue
                # 文章卡片拆条后返回多条；解析失败返回空列表（维持丢弃语义）
                normalized_list = normalize_rest(msg, session_id, label, contacts)
                result.messages.extend(normalized_list)
                session_new += len(normalized_list)

            # 每会话必打 INFO 汇总行（含 0 条），避免"无消息会话静默"造成
            # 轮询提前结束的误读；窗口模式随行标注（增量/回填/全量）。
            parts = [
                f"{len(messages)} 条 → {session_new} 新",
                f"{session_skipped} 过滤",
            ]
            if session_self:
                parts.append(f"{session_self} 自己")
            if not pull_all:
                if session_mode == "回填":
                    parts.append(f"{session_old} 超 {config.backfill_hours}h")
                else:
                    parts.append(f"{session_old} 超窗口")
            parts.append(f"{session_processed} 已处理")
            parts.append(f"窗口={session_mode}")
            parts.append(fmt_dur(time_module.perf_counter() - session_start))
            logger.info("%s%s", log_prefix, ", ".join(parts))
            total_self += session_self

        except WeFlowNotReadyError:
            # 索引期偶发 503：静默跳过该会话，保留已收集部分；记入
            # failed_sessions 让应用层跳过该会话的水位推进（防永久漏拉）
            not_ready_skips += 1
            result.failed_sessions.add(session_id)
            logger.info("%sweflow-server 未就绪 503，跳过", log_prefix)
            continue
        except Exception as e:
            # 单会话失败不中止整轮：此前整轮 raise 会把已收集的其它会话消息
            # 一并作废、全部水位不推进——一个持续失败的坏会话即饿死同源所有
            # 会话（可用性归零）。记入 failed_sessions（该会话水位不推进：
            # 消息未落 raw，钉窗机制看不到，防永久漏拉）与 session_errors
            # （应用层汇总进 lastWarning），其余会话照常处理。此处自带栈
            # 记录：整轮兜底 ERROR 出口不再由本路径触发。
            result.failed_sessions.add(session_id)
            # 以 session_id 为键：同名群（如多个「通知群」）同轮失败互不覆盖，
            # 应用层 len(session_errors) 计数才准确（label 仅用于日志）
            result.session_errors[session_id] = str(e)
            logger.exception("会话「%s」拉取失败，本轮跳过", label)
            continue

    if config.ignore_self and total_raw and not saw_is_send_field:
        logger.warning(
            "IGNORE_SELF=true 但本轮消息均无 isSend 字段：与 vendor SDK 的 native "
            "面形状校验不符（可能是取数面契约回退），自己发送的消息过滤未生效"
        )

    summary = (
        f"poll 完成: {len(result.messages)} 条新消息 "
        f"(原始 {total_raw}, 预过滤 {total_skipped}, "
        f"{len(enabled_sessions)} 会话, {fmt_dur(time_module.perf_counter() - poll_start)})"
    )
    if total_self:
        summary = summary[:-1] + f", 自己 {total_self})"
    if not_ready_skips:
        summary = summary[:-1] + f", 503 跳过 {not_ready_skips} 会话)"
    logger.info(summary)
    return result
