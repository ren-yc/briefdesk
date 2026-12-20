"""消息规范化与预过滤 — weflow-legacy 版。

- normalize_sse / normalize_rest 均产出源无关的 InternalMessage 列表
  （普通消息 1 条；公众号文章卡片按 mmreader 拆为多条，见 parse_appmsg_xml）
- pre_filter_sse / pre_filter_rest 丢弃撤回、非文本、空/短内容与附件
  占位符；图片消息放行：SSE [图片] 交由 normalize_sse 回查 REST 获取
  mediaUrl，REST localType=3 且带 mediaUrl 时直接放行（供 OCR）
- 文章卡片（localType=0x500000031 或内容为 <msg><appmsg XML）放行并解析：
  标题/摘要进 content、原文链接进 article_url（公众号推送与群聊转发同格式，
  实测 WeFlow 的 parsedContent 对文章卡片为空串，解析必须由本项目完成）
"""

import logging
import re

from briefdesk.masking import clean_display_name
from briefdesk.plugins._common.article_parser import (
    _article_messages,
    _is_appmsg_content,
    parse_appmsg_xml,
)
from briefdesk.plugins._common.short_filter import should_drop_text_noise
from briefdesk.plugins.weflow_legacy.client import (
    WeFlowLegacyClient,
    WeFlowLegacyEvent,
    WeFlowLegacyMessage,
)
from briefdesk.types import InternalMessage

logger = logging.getLogger(__name__)

# WeFlow mediaUrl 的前缀，用于提取相对路径
_MEDIA_URL_PREFIX = "/api/v1/media/"

# 微信 type-49 链接卡片（公众号文章推送 / 聊天内转发的文章卡片）：
# 0x500000031，content 为 <msg><appmsg>… XML
_APPMSG_LOCAL_TYPE = 21474836529


def _extract_media_path(media_url: str) -> str | None:
    """从 WeFlow 的完整 mediaUrl 中提取相对路径。

    "http://127.0.0.1:5031/api/v1/media/xxx@chatroom/images/abc.jpg"
    → "xxx@chatroom/images/abc.jpg"

    剥离查询串（?access_token=… 会过期、下载走 Authorization 头鉴权，
    不剥会把旧 token 嵌进 download_media 的 URL——与 weflow 版口径一致）。
    """
    idx = media_url.find(_MEDIA_URL_PREFIX)
    if idx >= 0:
        path = media_url[idx + len(_MEDIA_URL_PREFIX) :]
        return path.split("?", 1)[0] or None
    return None


# ── 文章卡片 XML 解析（共享实现见 _common.article_parser）──
# parse_appmsg_xml / _is_appmsg_content / _article_messages 从
# briefdesk.plugins._common.article_parser 导入，与 weflow 共用单一实现；
# poller 经本模块间接导入 parse_appmsg_xml / _is_appmsg_content（re-export）。


# ── Normalize SSE → list[InternalMessage] ──


async def normalize_sse(
    event: WeFlowLegacyEvent, client: WeFlowLegacyClient | None = None
) -> list[InternalMessage]:
    """SSE 事件 → InternalMessage 列表（普通消息 1 条，文章卡片拆条）。

    文章卡片按内容形状识别（不依赖 sessionType，公众号推送与群聊转发
    同格式）；解析失败（无 title）时按原文单条放行，维持既有行为。
    is_self 恒 False：WeFlow 推送端据 isSend=1 主动跳过自己发送的消息
    （messagePushService.ts: if (message.isSend === 1) continue），
    实时路径天然不含自消息，无需重复过滤。
    weflow-legacy 上游 SSE 无标准引用字段契约，reply_to_msg_id / reply_quote 降级为空串。
    """
    is_group = event.get("sessionType") == "group"
    content = event.get("content", "")
    image_urls: list[str] = []

    # 显示名净化必须发生在空值回退之前：sourceName/groupName 可能携带
    # 控制字符/纯空白脏数据，净化后为空才回退到会话 id / "未知"。
    sender_name = clean_display_name(event.get("sourceName")) or "未知"
    group_name = (
        (clean_display_name(event.get("groupName")) or event["sessionId"])
        if is_group
        else sender_name
    )
    session_id = event.get("sessionId", "")
    timestamp = event.get("timestamp", 0)
    rawid = event.get("rawid", "")

    # SSE 不提供 mediaUrl，需通过 REST 回查
    if content.strip() == "[图片]" and client is not None:
        media_url = await client.fetch_message_media(session_id, rawid, timestamp)
        if media_url:
            path = _extract_media_path(media_url)
            if path:
                image_urls.append(path)
        logger.debug(
            "SSE rawid=%s: 图片回查%s",
            rawid,
            "成功" if image_urls else "无可用 mediaUrl",
        )

    # 回查未命中：纯占位符消息无信息价值，整条丢弃——与 REST 路径「无
    # media.url 的图片消息整条丢弃」语义对齐；旧实现放行为纯文本
    # "[图片]"，会产生噪音卡片
    if content.strip() == "[图片]" and not image_urls:
        logger.debug("SSE rawid=%s: 图片回查未命中，丢弃纯占位符消息", rawid)
        return []

    # 文章卡片：拆条解析（公众号推送与群聊转发同格式）
    if _is_appmsg_content(content):
        articles = parse_appmsg_xml(content)
        if articles:
            msgs = _article_messages(
                msg_id_base=rawid,
                articles=articles,
                sender_name=sender_name,
                sender_id="",
                session_id=session_id,
                group_name=group_name,
                timestamp=timestamp,
            )
            logger.debug(
                "SSE rawid=%s: appmsg 拆条 %d 条", rawid, len(msgs)
            )
            return msgs

    normalized = InternalMessage(
        msg_id=rawid,
        content=content,
        sender_name=sender_name,
        sender_id="",
        session_id=session_id,
        group_name=group_name,
        timestamp=timestamp,
        image_urls=image_urls,
    )
    logger.debug(
        "SSE → msg_id=%s, sender=%s, len=%d, images=%d",
        normalized.msg_id,
        sender_name,
        len(normalized.content),
        len(image_urls),
    )
    return [normalized]


# WeChat attachment placeholder patterns from WeFlow SSE
_ATTACHMENT_RE = re.compile(
    r"^\[(图片|文件|视频|语音|链接|小程序|聊天记录|位置|名片|动画表情|红包|转账|音乐|笔记|直播|文件消息)\]"
    r"|^\s*\[[^\]]+\]\s*$"
)


def pre_filter_sse(event: WeFlowLegacyEvent) -> bool:
    if event.get("event") == "message.revoke":
        logger.debug("丢弃 SSE rawid=%s: 撤回消息", event.get("rawid"))
        return False
    if event.get("event") != "message.new":
        logger.debug("丢弃 SSE rawid=%s: 事件类型 %s", event.get("rawid"), event.get("event"))
        return False
    if not event.get("rawid"):
        # 无 rawid 无法生成 msg_id/标记 processed，放行只会在去重缓存
        # ("message.new","") 与回填之间反复投递——就地丢弃
        logger.debug("丢弃 SSE: message.new 缺 rawid")
        return False
    c: str = event.get("content", "")
    if not c or c == "[消息]":
        logger.debug("丢弃 SSE rawid=%s: 空内容/[消息]", event.get("rawid"))
        return False
    # 图片消息放行，交由 normalize_sse 回查 REST 获取 mediaUrl 做 OCR
    if c.strip() == "[图片]":
        return True
    if _ATTACHMENT_RE.match(c.strip()):
        logger.debug("丢弃 SSE rawid=%s: 附件占位符", event.get("rawid"))
        return False
    if should_drop_text_noise(c):
        logger.debug("丢弃 SSE rawid=%s: 空白/纯表情/纯寒暄短句", event.get("rawid"))
        return False
    return True


# ── Normalize REST → list[InternalMessage] ──


def normalize_rest(
    msg: WeFlowLegacyMessage,
    session_id: str,
    group_name: str,
    contacts: dict[str, str] | None = None,
    group_members: dict[str, str] | None = None,
) -> list[InternalMessage]:
    """REST 消息 → InternalMessage 列表（普通消息 1 条，文章卡片拆条）。

    文章卡片解析失败（无 title）时返回空列表：REST 路径下 localType≠1
    的非常规消息不进入管道（丢弃语义）。
    weflow-legacy 上游 REST 无标准引用字段契约，reply_to_msg_id / reply_quote 降级为空串。
    """
    wxid = msg.get("senderUsername") or ""
    # IGNORE_SELF 判定：微信 DB 的 isSend 原义 0=收到 / 1=自己发送
    # （上游 SSE 推送端也据此不推自消息）。字段缺失 → 视为非自己（fail-open）。
    is_self = bool(msg.get("isSend"))
    # 取值后再清洗一道（幂等，防御调用方传入未清洗映射）：
    # 群成员名（群名片等 per-session 名字）优先于全局联系人名，
    # 两者都为空才回退 wxid，避免空显示名进入 raw_messages/items。
    display_name = (
        clean_display_name((group_members or {}).get(wxid))
        or clean_display_name((contacts or {}).get(wxid))
        or wxid
        or "未知"
    )
    image_urls: list[str] = []
    timestamp = msg.get("createTime", 0)
    server_id = msg["serverId"]

    # REST 消息在 media=1 时附带 mediaUrl
    media_url = msg.get("mediaUrl")
    if media_url and msg.get("mediaType") == "image":
        path = _extract_media_path(media_url)
        if path:
            image_urls.append(path)
        else:
            logger.debug("REST msg_id=%s: mediaUrl 无法提取路径，跳过图片", server_id)

    # 文章卡片：拆条解析（公众号推送与群聊转发同格式）
    if msg.get("localType") == _APPMSG_LOCAL_TYPE:
        articles = parse_appmsg_xml(msg.get("content", ""))
        if not articles:
            logger.debug("REST msg_id=%s: appmsg 解析失败，丢弃", server_id)
            return []
        msgs = _article_messages(
            msg_id_base=server_id,
            articles=articles,
            sender_name=display_name,
            sender_id=wxid,
            session_id=session_id,
            group_name=group_name,
            timestamp=timestamp,
            is_self=is_self,
        )
        logger.debug(
            "REST msg_id=%s: appmsg 拆条 %d 条", server_id, len(msgs)
        )
        return msgs

    normalized = InternalMessage(
        msg_id=server_id,
        content=msg.get("content", ""),
        sender_name=display_name,
        sender_id=wxid,
        session_id=session_id,
        group_name=group_name,
        timestamp=timestamp,
        image_urls=image_urls,
        is_self=is_self,
    )
    logger.debug(
        "REST → msg_id=%s, sender=%s, len=%d, images=%d",
        normalized.msg_id,
        display_name,
        len(normalized.content),
        len(image_urls),
    )
    return [normalized]


# ── Pre-Filter ──


def pre_filter_rest(msg: WeFlowLegacyMessage) -> bool:
    local_type = msg.get("localType")
    # 文章卡片（公众号推送/转发文章）放行，交给 normalize_rest 拆条
    if local_type == _APPMSG_LOCAL_TYPE:
        return True
    # 图片消息（localType=3）且 mediaType=image、有 mediaUrl 时放行，交给
    # OCR；语音/视频等非 image 随下方 local_type != 1 分支丢弃（mediaType
    # 校验与 normalize_rest 口径一致，回填不再把语音视频当卡片）
    if local_type == 3 and msg.get("mediaType") == "image" and msg.get("mediaUrl"):
        return True
    if local_type != 1:
        logger.debug(
            "丢弃 REST msg_id=%s: localType=%s（非文本/非文章卡片/非带媒体图片）",
            msg.get("serverId"),
            local_type,
        )
        return False
    content: str = msg.get("content", "")
    if not content or content == "[消息]" or content.strip() == "":
        logger.debug("丢弃 REST msg_id=%s: 空内容/[消息]", msg.get("serverId"))
        return False
    # 附件占位符过滤与 SSE 路径（pre_filter_sse）同口径：
    # REST 回填不再把 [文件]/[链接] 等占位符文本当卡片入库
    if _ATTACHMENT_RE.match(content.strip()):
        logger.debug("丢弃 REST msg_id=%s: 附件占位符", msg.get("serverId"))
        return False
    if should_drop_text_noise(content):
        logger.debug("丢弃 REST msg_id=%s: 纯表情/纯寒暄短句", msg.get("serverId"))
        return False
    return True
