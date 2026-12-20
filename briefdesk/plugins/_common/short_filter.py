"""三源共用的文本噪音预滤谓词（短句分层放行）。

入口处仅硬丢弃确无信息价值的文本：
- 空串 / 纯空白；
- 纯表情 / 纯标点 / 纯符号（含 ZWJ、变体选择符、肤色修饰符，无论长短）；
- 长度 < 5 字且命中固定纯寒暄白名单的短句（如 "好的"、"收到"、"+1"、"ok"）。

其余 1–4 字有效短句（如 "运费aa"、"已出"、"50r"、"改明晚"、"包邮"、"1"）放行
进入 raw_messages，为后续连发聚合与上下文理解保留原始语境；在聚合未启用或
孤立出现时由管道骨架跳过分类并标记终态，避免增加分类调用或触发钉窗。
"""

from __future__ import annotations

import re
import unicodedata

# 固定纯寒暄白名单（匹配前已做 NFKC + ASCII 小写 + 剥除首尾标点/符号/表情）。
# 宁窄勿宽：刻意不包含孤立数字 "1"（防误杀群接龙/报数）以及含价格/时间/
# 地点/状态含义的短词（"已出"、"包邮"、"自提"、"截团"、"满员"等）。
_PHATIC_WORDS: frozenset[str] = frozenset(
    {
        # 中文纯寒暄/应答
        "好",
        "好的",
        "好哒",
        "好滴",
        "好嘞",
        "好哦",
        "好的呢",
        "收到",
        "嗯",
        "嗯嗯",
        "嗯呐",
        "哦",
        "哦哦",
        "噢",
        "谢谢",
        "感谢",
        "多谢",
        "谢了",
        "谢啦",
        "不客气",
        "哈哈",
        "哈哈哈",
        "哈哈哈哈",
        "嘿嘿",
        "嘻嘻",
        "呵呵",
        "知道了",
        "明白",
        "了解了",
        "辛苦了",
        "早",
        "早安",
        "晚安",
        "拜拜",
        "再见",
        # 英文纯寒暄/应答
        "ok",
        "okay",
        "hi",
        "hello",
        "hey",
        "thx",
        "thanks",
        "ty",
        "bye",
        "yes",
        "no",
    }
)

# "+1" 族（经 NFKC 归一后全角 "＋１" 变为 "+1"）：须在剥除首尾符号之前识别，
# 否则剥掉 "+" 会退化为 "1"，既匹配不到 "+1" 又不能误杀独立数字 "1"。
_PLUS_ONE_RE = re.compile(r"^\+1[\s!！~～。\.]*$")


def _is_decorative_char(ch: str) -> bool:
    """判定字符是否为空白、标点、符号/表情或组合/格式修饰符（零宽连接符、变体选择符、肤色等）。"""
    if ch.isspace():
        return True
    cat = unicodedata.category(ch)
    # P*: 标点; S*: 符号/表情; Cf: 格式控制符(含 ZWJ U+200D);
    # Mn/Me: 非间距/包围组合符(含变体选择符 U+FE0F、键帽 U+20E3); Z*: 分隔符
    return cat[0] in ("P", "S", "Z") or cat in ("Cf", "Mn", "Me")


def _strip_edge_decorative(text: str) -> str:
    """剥除首尾空白、标点、符号与表情修饰符，保留核心词干。"""
    start = 0
    end = len(text)
    while start < end and _is_decorative_char(text[start]):
        start += 1
    while end > start and _is_decorative_char(text[end - 1]):
        end -= 1
    return text[start:end]


def is_pure_symbol_or_emoji(text: str) -> bool:
    """整条文本去除空白、标点、符号/表情及格式修饰符后为空返回 True。"""
    if not text:
        return True
    without_keycaps = _KEYCAP_SEQ_RE.sub("", text)
    return all(_is_decorative_char(ch) for ch in without_keycaps)


def is_phatic_short(text: str) -> bool:
    """判定 < 5 字短句是否属于固定纯寒暄白名单。"""
    stripped = text.strip()
    if not stripped or len(stripped) >= 5:
        return False
    normalized = unicodedata.normalize("NFKC", stripped).strip().lower()
    # 先识别 "+1" 族（含全角 "＋１" 与尾部感叹号等），再剥除首尾符号，
    # 避免 "+" 被剥掉后与有效数字 "1" 混淆。
    if _PLUS_ONE_RE.match(normalized):
        return True
    core = _strip_edge_decorative(normalized)
    if not core:
        return True
    return core in _PHATIC_WORDS


def should_drop_text_noise(text: str | None) -> bool:
    """文本噪音分层预滤总入口：返回 True 表示应在源头硬丢弃。

    硬丢弃条件（任一满足）：
    1. 空串或纯空白；
    2. 纯表情 / 纯标点 / 纯符号（无论长度）；
    3. 长度 < 5 字且命中固定纯寒暄白名单。

    其余 1–4 字有效短句及 >= 5 字非纯表情文本均返回 False（放行）。
    """
    if not text or not text.strip():
        return True
    if is_pure_symbol_or_emoji(text):
        return True
    return len(text.strip()) < 5 and is_phatic_short(text)
# 完整键帽表情序列（如 1️⃣、#️⃣、*️⃣）：由 ASCII 基字符 + 可选 U+FE0F + U+20E3 组成；
# 必须按整体剥离后再做纯表情判定，既丢弃纯键帽表情又绝不把裸数字 "1" 视为装饰符。
_KEYCAP_SEQ_RE = re.compile(r"[0-9#*]\ufe0f?\u20e3")
