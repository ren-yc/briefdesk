"""Message normalization and pre-filtering — qqflow-server 版（参照 weflow-legacy normalize.py）。

qqflow-server v1 差异：
- 媒体经 mediaId + GET /api/v1/media/{id} 获取：图片消息（content 为
  [image] / localType=3）在 mediaId 可获取时放行，image_urls 挂 mediaId 供
  OCR 与前端代理展示；语音/视频（[voice]/[video]/localType 4/5）无下游
  消费方，维持过滤
- SSE 事件自带 media 对象（无路径元数据视图，上游不下发 localPath）与
  mediaId 字段（仅当索引注册了可读取的本地缓存时携带，与 REST 同规则）
  → normalize_sse 为纯同步函数（weflow-legacy 的 async 是媒体回查的产物），
  image_urls 直接取事件 mediaId，无推导/回查需求
- msg_id 统一用 rowid：SSE rawid（字符串）与 REST localId（数字转 str）同值
"""

import logging
import re

from briefdesk.masking import clean_display_name
from briefdesk.plugins._common.short_filter import should_drop_text_noise
from briefdesk.plugins.qqflow.client import QqFlowEvent, QqFlowMessage
from briefdesk.types import InternalMessage

logger = logging.getLogger(__name__)

# 整条消息为单个方括号片段即视为附件占位符（[图片]/[image]/[语音]/[视频]...），
# 覆盖中英文且不依赖词表；带真实文本的消息（"xxx [图片]"）不受影响
_PLACEHOLDER_RE = re.compile(r"^\s*\[[^\]]+\]\s*$")

# 图片消息的 SSE 占位符（上游 parser/types.rs:46，媒体消息 display 用）
_IMAGE_PLACEHOLDER = "[image]"

# QQ 入群/名片等系统事件可能被上游编码为“纯 UID 文本 + 空发送者”，
# 这类消息没有信息价值，入口直接过滤（仅匹配整条消息就是 UID）。
_QQ_UID_ONLY_RE = re.compile(r"^u_[A-Za-z0-9_-]{16,64}$")

# QQ 图片/文件卡片的富媒体 XML 属性对（m_fileName + m_resid 成对出现）。
# 上游解析失败时以原始 XML 残片形式进入 content（实测形如
# `]" m_fileName="<uuid>" m_resid="<base64>" tSum="n" flag="3"><item ...>`），
# 无文本信息、无 mediaId 可 OCR，入口直接过滤。正常聊天文本不会携带
# 该属性对，规则零误伤；localType=3 的图片消息 content 为 [image] 不受影响。
_QQ_RICH_XML_RE = re.compile(r'm_fileName\s*=\s*"[^"]+"\s+m_resid\s*=\s*"[^"]+"')


def is_self_message(msg: QqFlowMessage, self_uid: str) -> bool:
    """判定消息是否本账号自己发送（IGNORE_SELF 识别谓词）。

    isSend 由 qqflow-server 从原始 40013 方向列归一化为 {0,1}：1/2（均为
    本人发送，2 为多端同步变体）→ 1，3=系统与未知值 → 0（见上游
    direction_to_is_send，"never claim self on unverified semantics"），
    作为快速路径优先判定。senderUsername == self_uid 是 isSend=0 时的
    兜底（部分 QQ 版本缺 40013 列则 isSend 恒 0）；self_uid 为空时不误杀。
    """
    if bool(msg.get("isSend")):
        return True
    return bool(self_uid) and (msg.get("senderUsername") or "") == self_uid


# ── Normalize SSE → InternalMessage ──


def normalize_sse(event: QqFlowEvent) -> InternalMessage:
    """SSE 事件 → InternalMessage（纯同步：无媒体回查、无 contacts 回查）。

    上游 SSE 事件暂缺引用字段，reply_to_msg_id / reply_quote 自动降级为空串；
    sender_id 在 IGNORE_SELF 开启时由监听器复用 REST 回查顺带回填。
    """
    is_group = event.get("sessionType") == "group"
    # 显示名净化必须发生在空值回退之前：sourceName/groupName 可能携带
    # 控制字符/纯空白脏数据，净化后为空才回退到会话 id / "未知"。
    sender_name = clean_display_name(event.get("sourceName")) or "未知"
    image_urls: list[str] = []
    # 图片消息：事件自带的 mediaId（上游仅在该媒体可读取时携带，与 REST 同
    # 规则），挂 image_urls 供 OCR 与前端代理展示；缺失即无字节可取
    if event.get("content", "").strip() == _IMAGE_PLACEHOLDER:
        media_id = event.get("mediaId")
        if media_id:
            image_urls.append(media_id)
    normalized = InternalMessage(
        msg_id=event["rawid"],
        content=event.get("content", ""),
        sender_name=sender_name,
        sender_id="",  # SSE 事件无 UID 字段
        session_id=event.get("sessionId", ""),
        group_name=(
            (clean_display_name(event.get("groupName")) or event["sessionId"])
            if is_group
            else sender_name
        ),
        timestamp=event.get("timestamp", 0),
        image_urls=image_urls,
    )
    logger.debug(
        "SSE → msg_id=%s, sender=%s, len=%d, images=%d",
        normalized.msg_id,
        sender_name,
        len(normalized.content),
        len(image_urls),
    )
    return normalized


def pre_filter_sse(event: QqFlowEvent) -> bool:
    """SSE 事件预过滤：仅放行 message.new。

    ready（连接基线，载荷无 event 键）/ message.revoke（撤回）/
    sync（基线水位，无消息载荷，pipeline 幂等已兜底）/ ping（KeepAlive）
    一律拒绝；空/短内容、QQ 富媒体 XML 残片
    （m_fileName/m_resid）与占位符消息拒绝。发送者为空/缺失不再丢弃
    （保留未知，与 weflow/legacy 统一），归一化阶段回退
    sender_name="未知"。
    """
    if event.get("event") != "message.new":
        logger.debug(
            "丢弃 SSE rawid=%s: 事件类型 %s",
            event.get("rawid"),
            event.get("event"),
        )
        return False
    if not event.get("rawid"):
        # 无 rawid 无法生成 msg_id/标记 processed——就地丢弃，防去重键
        # ("message.new","") 碰撞误吞后续正常事件
        logger.debug("丢弃 SSE: message.new 缺 rawid")
        return False
    # 发送者为空不再丢弃（保留未知，与 weflow/legacy 统一）：
    # 归一化阶段回退 sender_name="未知"。此前按「无发送者=系统事件」整类
    # 丢弃，但也会误伤确实无发送者名而内容有效的消息。
    c: str = event.get("content", "")
    if not c:
        logger.debug("丢弃 SSE rawid=%s: 空内容", event.get("rawid"))
        return False
    # 入群/名片/撤回等系统事件：上游可能以“纯 UID 内容”呈现，
    # 没有可展示/可分类的信息价值，入口直接丢弃。
    if _QQ_UID_ONLY_RE.match(c.strip()):
        logger.debug(
            "丢弃 SSE rawid=%s: 纯 UID 内容",
            event.get("rawid"),
        )
        return False
    # QQ 富媒体 XML 残片（m_fileName/m_resid 属性对）：图片/文件卡片解析失败
    # 的原始 XML 尾部，无文本信息、无媒体可 OCR，入口直接丢弃。
    if _QQ_RICH_XML_RE.search(c):
        logger.debug(
            "丢弃 SSE rawid=%s: QQ 富媒体 XML 残片（m_fileName/m_resid）",
            event.get("rawid"),
        )
        return False
    # 图片消息：事件携带 mediaId（上游仅当索引注册了可读取的本地缓存时提供，
    # 与 REST messages.mediaId 同一规则，出现即保证可取）时放行，交由
    # normalize_sse 挂 image_urls 供 OCR；无 mediaId → /api/v1/media/{id} 必
    # 404，且占位符无信息价值，维持过滤。[voice]/[video] 不匹配精确占位符，
    # 照旧拒绝
    if c.strip() == _IMAGE_PLACEHOLDER:
        if event.get("mediaId"):
            return True
        logger.debug(
            "丢弃 SSE rawid=%s: 图片无 mediaId（服务端未注册可读取的本地缓存）",
            event.get("rawid"),
        )
        return False
    if _PLACEHOLDER_RE.match(c.strip()):
        logger.debug("丢弃 SSE rawid=%s: 附件占位符", event.get("rawid"))
        return False
    if should_drop_text_noise(c):
        logger.debug("丢弃 SSE rawid=%s: 空白/纯表情/纯寒暄短句", event.get("rawid"))
        return False
    return True


# ── Normalize REST → InternalMessage ──


def normalize_rest(
    msg: QqFlowMessage,
    session_id: str,
    group_name: str,
    contacts: dict[str, str] | None = None,
    self_uid: str = "",
    seq_to_local_id: dict[str, str] | None = None,
) -> InternalMessage:
    """REST 消息 → InternalMessage。

    显示名取上游已解析的 senderName（本会话群名片 > 备注 > 最新消息昵称 >
    档案昵称 > UID，与 SSE sourceName 同值）；contacts 仅为无该字段的旧上游
    兜底。群名片是 per-conversation 的，全局 contacts 结构上表达不了。
    replyToMessageId 在上游为目标消息的 serverId（seq），与本仓 msg_id（localId/rowid）
    属不同命名空间：仅在 seq_to_local_id 唯一命中时翻译写入，未命中或未传映射时留空，
    严禁把异命名空间 seq 原样写入 reply_to_msg_id。
    """
    uid = msg.get("senderUsername") or ""
    # IGNORE_SELF 判定：isSend 快速路径优先（上游自 40013 方向列归一化，
    # 见 is_self_message），senderUsername == self_uid（QQ NT UID 约定
    # u_<QQ号>）为 isSend=0 时的兜底；self_uid 为空时 UID 兜底不误杀
    is_self = is_self_message(msg, self_uid)
    # 上游 senderName 已按「本会话群名片 > 备注 > 最新消息昵称 > 档案昵称 >
    # UID」解析（与 SSE sourceName 同值），直接采用：群名片是 per-conversation
    # 的，全局 contacts 结构上表达不了，实测活跃群里过半消息与 contacts 解析
    # 结果不同。它退化为 UID 时让位于后续候选。
    upstream_name = clean_display_name(msg.get("senderName"))
    if upstream_name == uid:
        upstream_name = ""
    # contacts 为旧上游（无 senderName 字段）兜底，逐级净化后为空才回退
    # UID，避免空显示名进入 raw_messages/items。
    display_name = (
        upstream_name
        or clean_display_name((contacts or {}).get(uid))
        or uid
        or "未知"
    )
    image_urls: list[str] = []
    # 图片消息：mediaId 存在 ⟺ 上游索引注册了可解析的本地缓存文件
    # （with_fetchable_media_id 保证不 404），挂 image_urls 供 OCR 与前端展示
    media_id = msg.get("mediaId")
    if msg.get("localType") == 3 and media_id:
        image_urls.append(media_id)
    reply_to_msg_id = ""
    raw_reply_seq = msg.get("replyToMessageId")
    if raw_reply_seq:
        reply_seq = str(raw_reply_seq).strip()
        if reply_seq and seq_to_local_id:
            mapped = seq_to_local_id.get(reply_seq, "")
            if mapped:
                reply_to_msg_id = mapped
            else:
                logger.debug(
                    "REST msg_id=%s: replyToMessageId=%s 未在当前会话窗口映射命中，留空",
                    msg.get("localId"),
                    reply_seq,
                )
    normalized = InternalMessage(
        # localId 为 rowid 数字，与 SSE rawid 同值 → 跨路径去重一致
        msg_id=str(msg["localId"]),
        content=msg.get("content", ""),
        sender_name=display_name,
        sender_id=uid,
        session_id=session_id,
        group_name=group_name,
        timestamp=msg.get("createTime", 0),
        image_urls=image_urls,
        is_self=is_self,
        reply_to_msg_id=reply_to_msg_id,
    )
    logger.debug(
        "REST → msg_id=%s, sender=%s, len=%d, images=%d",
        normalized.msg_id,
        display_name,
        len(normalized.content),
        len(image_urls),
    )
    return normalized


# ── Pre-Filter ──


def pre_filter_rest(msg: QqFlowMessage) -> bool:
    """REST 消息预过滤。

    拒绝：撤回（6）/ 系统消息（7）；空/短内容；附件占位符
    （4/5 语音视频无下游消费方，3 图片无 mediaId 时无媒体可 OCR）；QQ 富媒体
    XML 残片（m_fileName/m_resid 属性对，图片/文件卡片解析失败的原始 XML）。
    发送者为空/缺失不再丢弃（保留未知，与 weflow/legacy 统一）。
    图片消息（localType=3）带 mediaId（上游保证可获取）时放行，交由
    normalize_rest 提取并 OCR。
    localType=1（"其他"）不直接拒绝——其 content 为解析后文本，可能含
    有效信息，由内容规则（长度 + 占位符）决定去留，保召回。
    """
    local_type = msg.get("localType")
    if local_type in (6, 7):
        logger.debug(
            "丢弃 REST msg_id=%s: localType=%s（撤回/系统消息）",
            msg.get("localId"),
            local_type,
        )
        return False
    # 发送者为空不再丢弃（保留未知，与 weflow/legacy 统一，见
    # pre_filter_sse 同款注释）。
    # 入群/名片/撤回等系统事件：上游可能以“纯 UID 内容”呈现，
    # 没有可展示/可分类的信息价值，入口直接丢弃。
    c: str = msg.get("content") or ""
    if _QQ_UID_ONLY_RE.match(c.strip()):
        logger.debug(
            "丢弃 REST msg_id=%s: 纯 UID 内容 (localType=%s)",
            msg.get("localId"),
            local_type,
        )
        return False
    # QQ 富媒体 XML 残片（m_fileName/m_resid 属性对）：图片/文件卡片解析失败
    # 的原始 XML 尾部，无文本信息、无媒体可 OCR，入口直接丢弃。
    if _QQ_RICH_XML_RE.search(c):
        logger.debug(
            "丢弃 REST msg_id=%s: QQ 富媒体 XML 残片（m_fileName/m_resid）",
            msg.get("localId"),
        )
        return False
    # 图片消息：mediaId 存在 ⟺ 上游索引注册了可解析的本地缓存文件
    if local_type == 3 and msg.get("mediaId"):
        return True
    if _PLACEHOLDER_RE.match(c.strip()):
        logger.debug(
            "丢弃 REST msg_id=%s: 附件占位符 (localType=%s)",
            msg.get("localId"),
            local_type,
        )
        return False
    if should_drop_text_noise(c):
        logger.debug(
            "丢弃 REST msg_id=%s: 空白/纯表情/纯寒暄短句 (localType=%s)",
            msg.get("localId"),
            local_type,
        )
        return False
    return True
