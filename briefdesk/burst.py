"""同人连发聚合纯函数与共享纯图判定（无 I/O、无插件/DB 依赖）。

本模块作为核心与各阶段插件之间的无副作用共享事实源：
- `IMAGE_SHORTCUT_SOURCES`：图片精确短路允许的消息源集合，由 `db.py` 与
  `plugins/dedup/engine.py` 共同引用，避免 DB 反向导入插件或复制常量漂移；
- `is_pure_image_text`：判定文本是否为纯图片占位符或纯 `[OCR]` 识别结果；
- `is_article_message` / `burst_sender_key` / `can_participate_in_burst`：同人判定与
  文章拆条排除规则，实时防抖缓冲与管道批内聚合共用同一套边界；
- `build_burst_units`：在 `enrich` 之后、`classify` 之前构造不可变 `BurstUnit`
  集合与对齐后的单元级 `vision_images`，保持 `BatchContext.messages` 单条视图不变。
"""

from __future__ import annotations

from briefdesk.masking import PLACEHOLDER_ONLY_RE
from briefdesk.types import BurstUnit, InternalMessage

# 图片精确短路适用的消息源：仅限"图片消息无混合文本、同图必同文"的源。
# weflow-legacy 图片消息原始形态恒为占位符，但经同人连发图文聚合或会话合并后
# 可能并入人工文字，因此调用侧还须同时核验纯图资格（见 is_pure_image_text）。
IMAGE_SHORTCUT_SOURCES: frozenset[str] = frozenset({"weflow-legacy"})

# 同人连发聚合硬上限（实时防抖与批内聚合共用同一套完整成员边界）
BURST_MAX_MESSAGES: int = 8
BURST_MAX_CHARS: int = 750  # 低于 classify _MAX_MSG_CHARS=800，按完整成员边界切组
BURST_MAX_WAIT_SECONDS: float = 90.0  # 实时防抖最长总等待硬上限，防话痨刷屏饥饿
BURST_MAX_GAP_SECONDS: int = 120  # 批内相邻消息允许聚合的最大时间差（秒）
BURST_MAX_SPAN_SECONDS: int = 300  # 批内单组首尾最大时间跨度（秒）


def burst_params_for_debounce(debounce_seconds: int) -> dict[str, int]:
    """按实时防抖秒数推导同口径的批内聚合窗口参数（生产管道与离线切片共用）。

    防抖秒数放宽时同步放宽相邻间隔与首尾跨度，避免实时桶已累积的同人连发在
    批内构组时被过窄的默认窗口再次切开。
    """
    debounce = max(0, int(debounce_seconds))
    return {
        "max_gap_seconds": max(BURST_MAX_GAP_SECONDS, debounce),
        "max_span_seconds": max(BURST_MAX_SPAN_SECONDS, debounce * 2),
    }

# 无法证明同人的占位发送者名：空名与「未知」严禁跨条聚合
_UNKNOWN_SENDER_NAMES: frozenset[str] = frozenset({"", "未知"})


def is_article_message(msg: InternalMessage) -> bool:
    """判定消息是否属于公众号/转发文章拆条（此类消息严禁跨条聚合）。"""
    return bool(msg.is_article or msg.article_url)


def burst_sender_key(msg: InternalMessage) -> tuple[str, str] | None:
    """提取用于同人连发聚合的发送者键；无法可靠识别发送者时返回 None。

    优先级：`sender_id` 非空优先用 `("id", sender_id)`；缺失时（如 weflow /
    weflow-legacy SSE）回退同会话内非空且非「未知」的 `("name", sender_name)`。
    """
    sender_id = (msg.sender_id or "").strip()
    if sender_id:
        return ("id", sender_id)
    sender_name = (msg.sender_name or "").strip()
    if sender_name and sender_name not in _UNKNOWN_SENDER_NAMES:
        return ("name", sender_name)
    return None


def can_participate_in_burst(msg: InternalMessage) -> bool:
    """消息是否允许参与同人连发聚合。"""
    return not is_article_message(msg) and burst_sender_key(msg) is not None


def is_pure_image_text(text: str) -> bool:
    """判定正文是否仅由纯图片占位符或纯 `[OCR]` 识别输出组成（不含人工前置文字）。

    支持形态：
    - 纯占位符：`[图片]`、`[image]`、`[图片][图片]`；
    - 纯 OCR：`[OCR]` 或 `[OCR]\\n...`；
    - 多纯图连发中前图 OCR 失败留占位符、后图 OCR 成功：`[图片]\\n[OCR]\\n...`。
    """
    stripped = (text or "").strip()
    if not stripped:
        return False
    if PLACEHOLDER_ONLY_RE.match(stripped):
        return True
    if stripped == "[OCR]" or stripped.startswith("[OCR]\n"):
        return True
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if lines and PLACEHOLDER_ONLY_RE.match(lines[0]):
        for ln in lines[1:]:
            if ln == "[OCR]":
                return True
            if not PLACEHOLDER_ONLY_RE.match(ln):
                return False
        return True
    return False


def _dedup_image_urls(member_msgs: tuple[InternalMessage, ...]) -> tuple[str, ...]:
    """按成员出现顺序去重合并 image_urls。"""
    seen: dict[str, None] = {}
    for m in member_msgs:
        for url in m.image_urls:
            if url:
                seen.setdefault(url, None)
    return tuple(seen)


def _make_unit(
    member_msgs: tuple[InternalMessage, ...],
    member_indexes: tuple[int, ...],
    raw_pure_image_flags: list[bool],
) -> BurstUnit:
    """由同组成员构造不可变 BurstUnit 及其独立的 classify_msg 视图。"""
    head = member_msgs[0]
    merged_content = "\n".join(m.content for m in member_msgs)
    merged_images = _dedup_image_urls(member_msgs)
    is_pure_image_only = bool(merged_images) and all(
        raw_pure_image_flags[idx] for idx in member_indexes
    )
    reply_to_msg_id = ""
    reply_quote = ""
    for m in member_msgs:
        # 引用 ID 与引用摘录成对取自同一成员，避免跨成员混拼 A 的 ID 与 B 的摘录
        if m.reply_to_msg_id or m.reply_quote:
            reply_to_msg_id = m.reply_to_msg_id
            reply_quote = m.reply_quote
            break

    classify_msg = InternalMessage(
        msg_id=head.msg_id,
        content=merged_content,
        sender_name=head.sender_name,
        sender_id=head.sender_id,
        session_id=head.session_id,
        group_name=head.group_name,
        timestamp=head.timestamp,
        source=head.source,
        is_self=head.is_self,
        image_urls=list(merged_images),
        article_url=head.article_url,
        reply_to_msg_id=reply_to_msg_id,
        reply_quote=reply_quote,
        is_article=head.is_article,
    )
    return BurstUnit(
        unit_id=head.msg_id,
        head_msg=head,
        member_msgs=member_msgs,
        member_indexes=member_indexes,
        merged_content=classify_msg.content,
        merged_image_urls=merged_images,
        is_pure_image_only=is_pure_image_only,
        classify_msg=classify_msg,
    )


def build_burst_units(
    messages: list[InternalMessage],
    *,
    vision_images: dict[tuple[str, str], list[bytes]] | None = None,
    raw_pure_image_flags: list[bool] | None = None,
    max_messages: int = BURST_MAX_MESSAGES,
    max_chars: int = BURST_MAX_CHARS,
    max_gap_seconds: int = BURST_MAX_GAP_SECONDS,
    max_span_seconds: int = BURST_MAX_SPAN_SECONDS,
    vision_max_images: int = 4,
) -> tuple[list[BurstUnit], dict[tuple[str, str], list[bytes]]]:
    """将单会话正序消息列表聚合为不可变 BurstUnit 列表与单元级视觉图片映射。

    只在相邻消息满足全部硬约束时并入同一单元，超限时严格按完整成员边界切组，
    不截断任何单条成员。`messages` 本身及各成员对象保持原样，不原地改写。
    """
    if not messages:
        return [], {}

    vmap = vision_images or {}
    if raw_pure_image_flags is None:
        flags = [
            bool(m.image_urls) and is_pure_image_text(m.content) for m in messages
        ]
    else:
        flags = raw_pure_image_flags

    units: list[BurstUnit] = []
    unit_vision_images: dict[tuple[str, str], list[bytes]] = {}

    cur_msgs: list[InternalMessage] = []
    cur_idxs: list[int] = []
    cur_sender: tuple[str, str] | None = None
    cur_chars = 0
    cur_vision_count = 0
    cur_participates = False

    def _flush_current() -> None:
        nonlocal cur_msgs, cur_idxs, cur_sender, cur_chars, cur_vision_count, cur_participates
        if not cur_msgs:
            return
        unit = _make_unit(tuple(cur_msgs), tuple(cur_idxs), flags)
        units.append(unit)
        stashed: list[bytes] = []
        for m in cur_msgs:
            imgs = vmap.get((m.source, m.msg_id))
            if imgs:
                stashed.extend(imgs)
        if stashed:
            cap = max(1, vision_max_images)
            unit_vision_images[(unit.head_msg.source, unit.head_msg.msg_id)] = stashed[:cap]
        cur_msgs = []
        cur_idxs = []
        cur_sender = None
        cur_chars = 0
        cur_vision_count = 0
        cur_participates = False

    for idx, msg in enumerate(messages):
        msg_participates = can_participate_in_burst(msg)
        msg_sender = burst_sender_key(msg) if msg_participates else None
        msg_vision_count = len(vmap.get((msg.source, msg.msg_id)) or ())
        msg_len = len(msg.content)

        can_merge = False
        if cur_msgs and cur_participates and msg_participates:
            prev = cur_msgs[-1]
            head = cur_msgs[0]
            same_session = (
                msg.source == prev.source and msg.session_id == prev.session_id
            )
            same_sender = msg_sender == cur_sender
            valid_ts = prev.timestamp > 0 and msg.timestamp > 0
            within_time = (
                valid_ts
                and 0 <= msg.timestamp - prev.timestamp <= max_gap_seconds
                and 0 <= msg.timestamp - head.timestamp <= max_span_seconds
            )
            within_count = len(cur_msgs) < max_messages
            within_chars = cur_chars + 1 + msg_len <= max_chars
            within_vision = (
                (cur_vision_count == 0 and msg_vision_count == 0)
                or (cur_vision_count + msg_vision_count <= vision_max_images)
            )
            can_merge = (
                same_session
                and same_sender
                and within_time
                and within_count
                and within_chars
                and within_vision
            )

        if can_merge:
            cur_msgs.append(msg)
            cur_idxs.append(idx)
            cur_chars += 1 + msg_len
            cur_vision_count += msg_vision_count
        else:
            _flush_current()
            cur_msgs = [msg]
            cur_idxs = [idx]
            cur_sender = msg_sender
            cur_chars = msg_len
            cur_vision_count = msg_vision_count
            cur_participates = msg_participates

    _flush_current()
    return units, unit_vision_images
