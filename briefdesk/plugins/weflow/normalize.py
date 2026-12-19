"""消息规范化与预过滤 — weflow 版（weflow-server :5033）。

- normalize_sse / normalize_rest 均产出源无关的 InternalMessage 列表
  （普通消息 1 条；公众号文章卡片按 mmreader 拆为多条，见 parse_appmsg_xml）
- pre_filter_sse / pre_filter_rest 丢弃撤回、非文本、空/短内容与附件
  占位符；图片消息放行：SSE [图片] 交由 normalize_sse 回查 REST 获取
  媒体路径（上游 v0.3.0 推送携带 media 元数据 {type, fileName, md5}，
  type 非 image 时跳过无效回查、元数据缺失时保持回查），REST
  localType=3 且带 media.url 时直接放行（供 OCR）
- 文章卡片（localType=0x500000031）放行并解析：weflow-server 的 REST 消息
  content 为 [消息] 占位、rawContent 为原始 <msg><appmsg> XML（无需像
  weflow-legacy 那样回查 media=False）；SSE 事件无 rawContent，按内容形状
  识别、解析失败按原文单条放行
"""

import html
import logging
import re

from briefdesk.masking import PLACEHOLDER_ONLY_RE, clean_display_name
from briefdesk.plugins._common.article_parser import (
    _article_messages,
    _is_appmsg_content,
    parse_appmsg_xml,
)
from briefdesk.plugins._common.short_filter import should_drop_text_noise
from briefdesk.plugins.weflow.client import WeFlowClient, WeFlowEvent, WeFlowMessage
from briefdesk.types import InternalMessage

logger = logging.getLogger(__name__)

# weflow-server mediaUrl 的前缀，用于提取相对路径
_MEDIA_URL_PREFIX = "/api/v1/media/"

# 微信 type-49 链接卡片（公众号文章推送 / 聊天内转发的文章卡片）：
# 0x500000031，rawContent 为 <msg><appmsg>… XML
_APPMSG_LOCAL_TYPE = 21474836529

# 微信 type-49 引用回复消息（appmsgSubtype=57, baseType=49）：
# (57 << 32) | 49 = 244813135921；上游 REST 的 content 为占位符 "[链接/文件]"，
# 用户回复正文位于 rawContent 剥离 <refermsg> 后的外层 <appmsg><title>。
_QUOTE_LOCAL_TYPE = (57 << 32) | 49
_MAX_QUOTE_XML_LEN = 1 << 20  # 1 MiB 长度上限守卫，防止畸形超大 XML 消耗 CPU


def _is_quote_reply(msg: WeFlowMessage) -> bool:
    """判定 REST 消息是否为微信 4.x 引用回复消息（subtype 57 / baseType 49）。"""
    if msg.get("localType") == _QUOTE_LOCAL_TYPE:
        return True
    return msg.get("baseType") == 49 and msg.get("appmsgSubtype") == 57


_XML_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*")


def _parse_tag_at(xml: str, lt: int) -> tuple[str, str, int] | None:
    """解析位于 xml[lt] 的开标签、自闭合标签或闭合标签（跳过属性值内 `>`）。

    返回 (kind, tag_name, next_pos)，kind ∈ {"open", "self", "close"}；
    遇到截断或非法标签形态返回 None。
    """
    n = len(xml)
    pos = lt + 1
    if pos >= n:
        return None
    is_close = xml[pos] == "/"
    if is_close:
        pos += 1
    m = _XML_NAME_RE.match(xml, pos)
    if m is None:
        return None
    name = m.group(0)
    pos = m.end()
    if is_close:
        while pos < n and xml[pos] in " \t\r\n":
            pos += 1
        if pos >= n or xml[pos] != ">":
            return None
        return "close", name, pos + 1
    if pos < n and xml[pos] not in (">", "/", " ", "\t", "\r", "\n"):
        return None
    # 扫描至标签闭合 `>`（跳过单/双引号属性值内部字符）
    quote_ch = ""
    while pos < n:
        ch = xml[pos]
        if quote_ch:
            if ch == quote_ch:
                quote_ch = ""
        elif ch in ('"', "'"):
            quote_ch = ch
        elif ch == ">":
            if quote_ch:
                return None
            self_closing = pos > lt + 1 and xml[pos - 1] == "/"
            return ("self" if self_closing else "open"), name, pos + 1
        pos += 1
    return None


def _read_title_body(xml: str, start: int) -> tuple[str, int] | None:
    """线性提取 `<title>...</title>` 正文及结束偏移，兼容 `</title >` 与内部 CDATA。

    未遇到合法 `</title>` 或内部 CDATA 未闭合时返回 None（表示截断/损坏 XML）。
    """
    parts: list[str] = []
    pos = start
    n = len(xml)
    while pos < n:
        lt = xml.find("<", pos)
        if lt < 0:
            return None
        if lt > pos:
            parts.append(xml[pos:lt])
        if xml.startswith("<![CDATA[", lt):
            end_cdata = xml.find("]]>", lt + 9)
            if end_cdata < 0:
                return None
            parts.append(xml[lt + 9 : end_cdata])
            pos = end_cdata + 3
            continue
        if xml.startswith("</title", lt):
            parsed_close = _parse_tag_at(xml, lt)
            if (
                parsed_close is not None
                and parsed_close[0] == "close"
                and parsed_close[1] == "title"
            ):
                return html.unescape("".join(parts)).strip(), parsed_close[2]
        parts.append("<")
        pos = lt + 1
    return None


def _extract_appmsg_own_title(xml: str) -> str:
    """线性单遍提取 `<appmsg>` 自身 `<title>`，严格忽略 `<refermsg>` 子树与 CDATA 内伪标签。

    不使用外部 XML 解析器（零 XXE 风险）与复杂回溯正则（O(N) 线性时间）；
    支持带 `<?xml ...?>` 声明、`<msg><appmsg>...</appmsg></msg>` 与独立 `<appmsg>...</appmsg>`；
    维护完整标签栈校验全部标签闭合与匹配（含 `</tag >` 空白变体），遇超长、截断、
    未闭合、交叉嵌套或多余关闭一律安全返回空串，绝不误抽 `<refermsg>` 中的被引用标题。
    """
    if not xml or len(xml) > _MAX_QUOTE_XML_LEN:
        return ""
    n = len(xml)
    pos = 0
    stack: list[str] = []
    saw_appmsg = False
    found_title: str | None = None
    while pos < n:
        lt = xml.find("<", pos)
        if lt < 0:
            break
        if xml.startswith("<?", lt):
            end_pi = xml.find("?>", lt + 2)
            if end_pi < 0:
                return ""
            pos = end_pi + 2
            continue
        if xml.startswith("<![CDATA[", lt):
            end_cdata = xml.find("]]>", lt + 9)
            if end_cdata < 0:
                return ""
            pos = end_cdata + 3
            continue
        if xml.startswith("<!--", lt):
            end_comment = xml.find("-->", lt + 4)
            if end_comment < 0:
                return ""
            pos = end_comment + 3
            continue
        if xml.startswith("<!", lt):
            # 拒绝 DOCTYPE/ENTITY 等外部实体声明
            return ""
        tag_info = _parse_tag_at(xml, lt)
        if tag_info is None:
            return ""
        kind, name, next_pos = tag_info
        if kind == "open":
            if name == "appmsg":
                saw_appmsg = True
            # 仅在 <appmsg> 内且不在 <refermsg> 子树内时提取首个 <title>
            if (
                found_title is None
                and name == "title"
                and "appmsg" in stack
                and "refermsg" not in stack
            ):
                parsed = _read_title_body(xml, next_pos)
                if parsed is None:
                    return ""
                found_title, pos = parsed
                continue
            stack.append(name)
            pos = next_pos
            continue
        if kind == "self":
            pos = next_pos
            continue
        # kind == "close"：严格校验与栈顶一致，发现未闭合/交叉/多余关闭立即降级返回空串
        if not stack or stack[-1] != name:
            return ""
        stack.pop()
        pos = next_pos

    if stack or not saw_appmsg:
        return ""
    return found_title or ""


def _extract_quote_reply_text(msg: WeFlowMessage) -> str:
    """从引用回复消息提取用户回复正文；缺失或损坏时回退非占位符 content，否则返回空串。"""
    raw = msg.get("rawContent") or ""
    # 区分「无 XML」与「存在 XML（含 <?xml ...?> / <msg> / <appmsg>）」：
    # 只要 rawContent 为 XML 形态就只走安全扫描器，损坏/截断时直接返回空串，不误回退。
    if raw.lstrip().startswith("<"):
        return _extract_appmsg_own_title(raw)
    content = (msg.get("content") or "").strip()
    if not content or content == "[消息]" or PLACEHOLDER_ONLY_RE.match(content):
        return ""
    return content


def _extract_media_path(media_url: str) -> str | None:
    """从 weflow-server 的完整 mediaUrl 中提取相对路径（去掉查询串）。

    "http://127.0.0.1:5033/api/v1/media/xxx/images/abc.jpg?access_token=..."
    → "xxx/images/abc.jpg"
    """
    idx = media_url.find(_MEDIA_URL_PREFIX)
    if idx < 0:
        return None
    path = media_url[idx + len(_MEDIA_URL_PREFIX):]
    return path.split("?", 1)[0]


# ── 文章卡片 XML 解析（共享实现见 _common.article_parser）──
# parse_appmsg_xml / _is_appmsg_content / _article_messages 从
# briefdesk.plugins._common.article_parser 导入，与 weflow-legacy 共用单一实现；
# poller 经本模块间接导入 parse_appmsg_xml / _is_appmsg_content（re-export）。


# ── Normalize SSE → list[InternalMessage] ──


async def normalize_sse(
    event: WeFlowEvent, client: WeFlowClient | None = None
) -> list[InternalMessage]:
    """SSE 事件 → InternalMessage 列表（普通消息 1 条，文章卡片拆条）。

    文章卡片按内容形状识别（不依赖 sessionType，公众号推送与群聊转发
    同格式）；解析失败（无 title）时按原文单条放行，维持既有行为。
    is_self 恒 False：weflow-server 推送端据 isSend=1 主动跳过自己发送的
    消息，实时路径天然不含自消息，无需重复过滤。
    上游 SSE EventNew 暂缺引用字段，reply_to_msg_id / reply_quote 自动降级为空串。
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

    # [图片] 回查预检：推送携带的 media 元数据（v0.3.0 起）不含 url，字节
    # 仍需 REST media=1 导出回填，但 type 明确非 image（语音/视频/表情/
    # 文件）时回查必无图片 URL，跳过省一次本机 HTTP；元数据缺失/null 视为
    # 未知，保持原回查（边缘情形：SSE 解析失败但 REST 可导出）
    media_meta = event.get("media")
    if content.strip() == "[图片]" and client is not None:
        if media_meta is not None and media_meta.get("type") != "image":
            logger.debug(
                "SSE rawid=%s: media.type=%s 非图片，跳过图片回查",
                rawid,
                media_meta.get("type"),
            )
        else:
            path = await client.fetch_message_media(session_id, rawid, timestamp)
            if path:
                image_urls.append(path)
            logger.debug(
                "SSE rawid=%s: 图片回查%s",
                rawid,
                "成功" if image_urls else "无可用媒体路径",
            )

    # 回查未命中/媒体元数据非图片：纯占位符消息无信息价值，整条丢弃——
    # 与 REST 路径「无 media.url 的图片消息整条丢弃」及 qqflow pre_filter
    # 语义对齐；旧实现放行为纯文本 "[图片]"，会产生噪音卡片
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


# WeChat attachment placeholder patterns from weflow-server
_ATTACHMENT_RE = re.compile(
    r"^\[(图片|文件|视频|语音|链接|小程序|聊天记录|位置|名片|动画表情|红包|转账|音乐|笔记|直播|文件消息)\]"
    r"|^\s*\[[^\]]+\]\s*$"
)


def pre_filter_sse(event: WeFlowEvent) -> bool:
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
    # 图片消息放行，交由 normalize_sse 回查 REST 获取媒体路径做 OCR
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
    msg: WeFlowMessage,
    session_id: str,
    group_name: str,
    contacts: dict[str, str] | None = None,
) -> list[InternalMessage]:
    """REST 消息 → InternalMessage 列表（普通消息 1 条，文章卡片拆条）。

    显示名取上游 senderName（备注 > 昵称 > wxid），退化为 wxid 时让位
    contacts —— 私聊/公众号对端可能不在上游 contacts 集合，poller 用会话
    显示名回填了 contacts，那才是唯一名字来源。

    文章卡片解析失败（无 title）时返回空列表：REST 路径下非常规消息不进
    管道（丢弃语义）。图片消息（localType=3 且带 media.url）提取相对路径
    进 image_urls 供 OCR。
    """
    wxid = msg.get("senderUsername") or ""
    # IGNORE_SELF 判定：微信 DB 的 isSend 原义 0=收到 / 1=自己发送
    # （上游 SSE 推送端也据此不推自消息）。字段缺失 → 视为非自己（fail-open）。
    is_self = bool(msg.get("isSend"))
    upstream_name = clean_display_name(msg.get("senderName"))
    if upstream_name == wxid:
        upstream_name = ""
    # 取值后再清洗一道（幂等，防御调用方传入未清洗映射）：逐级净化后为空
    # 才回退 wxid，避免空显示名进入 raw_messages/items。
    display_name = (
        upstream_name
        or clean_display_name((contacts or {}).get(wxid))
        or wxid
        or "未知"
    )
    image_urls: list[str] = []
    timestamp = msg.get("createTime", 0)
    server_id = str(msg.get("serverId", ""))

    # media=1 导出时消息对象带 media.url（完整 URL，含查询串）
    media = msg.get("media")
    if media is not None and media.get("type") == "image" and media.get("url"):
        path = _extract_media_path(str(media["url"]))
        if path:
            image_urls.append(path)
        else:
            logger.debug("REST msg_id=%s: media.url 无法提取路径，跳过图片", server_id)

    # 文章卡片：weflow-server 的 content 为 [消息] 占位、rawContent 为原始
    # XML（media=1 也保留），直接解析 rawContent 拆条（无需回查）
    if msg.get("localType") == _APPMSG_LOCAL_TYPE:
        raw = msg.get("rawContent") or ""
        if not _is_appmsg_content(raw):
            raw = msg.get("content", "")
        articles = parse_appmsg_xml(raw)
        if articles:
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
        # 解析失败：占位符消息不放行（丢弃语义），与 weflow-legacy 一致
        logger.debug("REST msg_id=%s: appmsg 解析失败，丢弃", server_id)
        return []

    # 上游引用元数据（普通文本与引用回复共用）：replyToMessageId 优先，
    # 缺失时回退 quote.platformMessageId；reply_quote 在 InternalMessage 构造时脱敏清洗。
    raw_reply_to = msg.get("replyToMessageId")
    quote_obj = msg.get("quote")
    reply_to_msg_id = str(raw_reply_to).strip() if raw_reply_to else ""
    reply_quote = ""
    if isinstance(quote_obj, dict):
        if not reply_to_msg_id:
            quoted_id = quote_obj.get("platformMessageId")
            if quoted_id:
                reply_to_msg_id = str(quoted_id).strip()
        quoted_content = quote_obj.get("content")
        if isinstance(quoted_content, str):
            reply_quote = quoted_content

    if _is_quote_reply(msg):
        content_text = _extract_quote_reply_text(msg)
        if not content_text:
            logger.debug("REST msg_id=%s: 引用回复正文为空或损坏，丢弃", server_id)
            return []
    else:
        content_text = msg.get("content", "")

    normalized = InternalMessage(
        msg_id=server_id,
        content=content_text,
        sender_name=display_name,
        sender_id=wxid,
        session_id=session_id,
        group_name=group_name,
        timestamp=timestamp,
        image_urls=image_urls,
        is_self=is_self,
        reply_to_msg_id=reply_to_msg_id,
        reply_quote=reply_quote,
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


def pre_filter_rest(msg: WeFlowMessage) -> bool:
    local_type = msg.get("localType")
    # 文章卡片（公众号推送/转发文章）放行，交给 normalize_rest 拆条
    if local_type == _APPMSG_LOCAL_TYPE:
        return True
    # 引用回复消息（appmsgSubtype=57）：提取外层 <title> 后走文本分层预滤
    if _is_quote_reply(msg):
        reply_text = _extract_quote_reply_text(msg)
        if not reply_text or _ATTACHMENT_RE.match(reply_text):
            logger.debug("丢弃 REST msg_id=%s: 引用回复无有效正文", msg.get("serverId"))
            return False
        if should_drop_text_noise(reply_text):
            logger.debug(
                "丢弃 REST msg_id=%s: 引用回复为纯表情/纯寒暄短句",
                msg.get("serverId"),
            )
            return False
        return True
    # 图片消息（localType=3）有 media.url 时放行，交给 OCR
    if local_type == 3:
        media = msg.get("media")
        if media is not None and media.get("type") == "image" and media.get("url"):
            return True
        logger.debug(
            "丢弃 REST msg_id=%s: 图片但无 media.url",
            msg.get("serverId"),
        )
        return False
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
    if _ATTACHMENT_RE.match(content.strip()):
        logger.debug("丢弃 REST msg_id=%s: 附件占位符", msg.get("serverId"))
        return False
    if should_drop_text_noise(content):
        logger.debug("丢弃 REST msg_id=%s: 纯表情/纯寒暄短句", msg.get("serverId"))
        return False
    return True
