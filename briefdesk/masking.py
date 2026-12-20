"""共享文本净化 — PII 脱敏 + 显示名清洗 + 主体名归一化。

- mask_content：手机号 / 身份证 / 邮箱 / 银行卡 / API 密钥（sk- 前缀、JWT）
  替换为占位符（PII 含分隔符写法 138-0013-8000 与全角数字；详见 _SEP_RUN_RE 注释）
- clean_display_name：去除显示名中的 C0 控制字符与首尾空白
- normalize_subject：主体名 NFKC + 空白折叠/首尾 + 小写归一（供时间线跨写法聚合）
- PLACEHOLDER_ONLY_RE：纯附件占位符判定（pipeline 入口过滤与 dedup 原文短路共用）

模块化设计：纯函数、只依赖标准库 re/unicodedata，被 types.py（构造即
脱敏/净化）、plugins/ocr（OCR 文本入库前脱敏）、pipeline.py（入口占位符
判定）、plugins/dedup 与 plugins/merge（主体名归一化的写入侧）与 db.py
（主体时间线查询）调用。
"""

import re
import unicodedata

EMAIL_PLACEHOLDER = "[EMAIL]"
ID_PLACEHOLDER = "[ID]"
BANKCARD_PLACEHOLDER = "[BANKCARD]"
PHONE_PLACEHOLDER = "[PHONE]"
TOKEN_PLACEHOLDER = "[TOKEN]"

# 单次扫描、命名组区分类型。顺序重要：
#  - email 优先：邮箱内 11 位数字不会被当作手机号单独脱敏（@ 同时覆盖全角＠）
#  - token/jwt 紧随其后且先于数字类：密钥串（sk-…、eyJ…三段式 JWT）内部
#    可能含 16-19 位连续数字（时间戳形态的 payload），必须整体先吃掉
#  - ID 先于银行卡：18 位纯数字按身份证处理（规格歧义的确定性选择）；
#    15 位一代身份证紧随其后（<16 位，不与银行卡区间重叠）
#  - phone 支持可选 +86/86 国家码前缀（86 + 11 位 = 13 位，含全角＋/８６）
#  - 数字类同时覆盖全角数字（０-９）：全角手机号/证件号/银行卡同样脱敏，
#    邻接断言把全角数字视同数字，全角长串不会被部分命中
#  - 9-10 位 QQ 号不脱敏：与 10 位 Unix 秒时间戳形态完全冲突，误伤面大于收益
#
# 用 (?<![0-9０-９]) / (?![0-9０-９]) 数字邻接断言而非 \b：Python re 的 \w 含中文，
# "电话13800138000联系" 中"话"与数字之间没有词边界，\b\d{11}\b 会漏匹配。
# 邻接断言只关心数字上下文：中文/字母/标点相邻正常匹配，
# 且 19 位数字串中的 11 位子串因前后仍是数字而不会被手机号规则部分命中。
_MASK_RE = re.compile(
    r"(?P<email>[A-Za-z0-9._%+\-]+[@＠][A-Za-z0-9.\-]+\.[A-Za-z]{2,})"
    r"|(?P<token>sk-[A-Za-z0-9_\-]{16,})"
    r"|(?P<jwt>eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]+)"
    r"|(?P<id>(?<![0-9０-９])[0-9０-９]{17}[0-9０-９Xx](?![0-9０-９]))"
    r"|(?P<id15>(?<![0-9０-９])[0-9０-９]{15}(?![0-9０-９]))"
    r"|(?P<bankcard>(?<![0-9０-９])[0-9０-９]{16,19}(?![0-9０-９]))"
    r"|(?P<phone>(?<![0-9０-９])[＋+]?(?:86|８６)?[0-9０-９]{11}(?![0-9０-９]))"
)

_PLACEHOLDER_BY_GROUP = {
    "email": EMAIL_PLACEHOLDER,
    "token": TOKEN_PLACEHOLDER,
    "jwt": TOKEN_PLACEHOLDER,
    "id": ID_PLACEHOLDER,
    "id15": ID_PLACEHOLDER,
    "bankcard": BANKCARD_PLACEHOLDER,
    "phone": PHONE_PLACEHOLDER,
}


def _replace(match: re.Match[str]) -> str:
    assert match.lastgroup is not None  # 正则保证至少一个命名组命中
    return _PLACEHOLDER_BY_GROUP[match.lastgroup]


# 分隔符容错二次扫描：主正则要求连续数字，命中不了 "138-0013-8000"、
# "6222 0202 0000 0000 000" 这类带分隔符写法。此处捕获「数字+分隔符」候选串
# （分隔符仅半/全角连字符与空格；不含点号/冒号，避免误伤 IP、时间、版本号）。
#
# 判定规则：候选串按分隔符切段后，**段数 ≤ 5** 且去分隔符总位数构成已知
# PII 形态才整体替换，否则原样保留。段数守卫防「数字列表/日期范围按总位数
# 撞型」的聚合误伤——真实 PII 分组至多 5 段（手机号 3 段、银行卡 ≤5 段），
# 而 12 13 … 19（8 段）、301-302-…-306（6 段）、2024-01-15 - 2024-01-20
# （6 段）这类非 PII 写法段数必然更多。
# 整段不构成 PII 时再按空白/全角连字符切分逐段独立判定（空白与全角连字符
# 几乎总是语义边界，「日期␣138-0013-8000」里段内连字符分隔的真手机号依赖
# 此路径救回），分隔符以捕获组原样回填——不丢失任何字符，保证幂等。
_SEP_RUN_RE = re.compile(
    r"(?<![0-9０-９])[＋+]?[0-9０-９][0-9０-９\- －　]*[0-9０-９](?![0-9０-９])"
)

# 候选串切段：连字符与空格（半/全角）都是分组分隔符
_RUN_SEG_SPLIT_RE = re.compile(r"[\-－ 　]+")

# 空白/全角连字符切分（捕获组保留分隔符，供逐段判定后原样回填；
# 刻意不含半角连字符——段内连字符写法的真手机号（138-0013-8000）须整体
# 参与段级判定，不能在此被拆开）
_RUN_WS_SPLIT_RE = re.compile(r"([ －　]+)")


def _classify_digits(digits: str) -> str | None:
    """去分隔符后的纯数字串 → 占位符；非已知 PII 形态返回 None。

    NFKC 归一：全角数字（０-９）与全角国家码「８６」经 NFKC
    转半角后参与长度与「86」前缀判定，否则「＋８６－１３８－...」这类全角
    国家码＋分隔符写法会漏脱敏（`digits` 由 isdigit 收集保留全角字符，
    ASCII `startswith("86")` 失配）。占位符不含数字，幂等性不受影响。
    """
    digits = unicodedata.normalize("NFKC", digits)
    n = len(digits)
    if n == 11:
        return PHONE_PLACEHOLDER
    if n == 15:
        return ID_PLACEHOLDER
    if 16 <= n <= 19:
        return BANKCARD_PLACEHOLDER
    # 中国大陆手机号国家码前缀写法：86 + 11 位（如 +86 138 0013 8000 的
    # 候选串部分 "86 138 0013 8000"）；86 打头的 13 位数字在群聊里几乎
    # 只见于带国家码的手机号，宁可脱敏
    if n == 13 and digits.startswith("86"):
        return PHONE_PLACEHOLDER
    return None


def _classify_run(run: str) -> str | None:
    """分隔符候选串整体判定：切段数 ≤ 5 且总位数构成已知 PII 形态。"""
    segments = _RUN_SEG_SPLIT_RE.split(run)
    if len(segments) > 5:
        return None
    # 只统计数字字符：候选串可能以 +/- 前缀开头（+86 国家码），不入位数
    digits = "".join(c for c in "".join(segments) if c.isdigit())
    return _classify_digits(digits)


def _sep_run_repl(match: re.Match[str]) -> str:
    run = match.group()
    placeholder = _classify_run(run)
    if placeholder:
        return placeholder
    # 整段不构成 PII：按空白/全角连字符切分逐段独立判定，分隔符原样回填
    out: list[str] = []
    for part in _RUN_WS_SPLIT_RE.split(run):
        if not part:
            continue
        if part[0] in " －　":  # 捕获的空白分隔符：原样保留
            out.append(part)
            continue
        out.append(_classify_run(part) or part)
    return "".join(out)


def mask_content(text: str | None) -> str:
    """将文本中的手机号/身份证/邮箱/银行卡替换为占位符。

    幂等：占位符不含数字与 @，对已脱敏文本再次调用无副作用（二次扫描亦然——
    占位符内无数字，不会再生成候选串）。
    None 归一只为防御上游 JSON 显式 null（如 REST 图片消息的 content）。
    """
    if not text:
        return ""
    return _SEP_RUN_RE.sub(_sep_run_repl, _MASK_RE.sub(_replace, text))


# 显示名清洗：上游档案昵称可能携带 C0 控制字符前缀（\x01\x01…）或纯空白，
# 净化后为空返回 ""（调用方回退到 uid / 会话 id / "未知" 等兜底值）
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def clean_display_name(raw: str | None) -> str:
    """净化显示名：去控制字符 + 首尾空白；净化后为空返回 ""（调用方回退）。

    幂等：对已净化文本再次调用无副作用（构造时统一净化 + 源内显式净化并存）。
    """
    if not raw:
        return ""
    return _CONTROL_RE.sub("", raw).strip()


# 引用文本内空白折叠：换行/制表收拢为单空格，便于单行存储与上下文展示
_QUOTE_WS_RE = re.compile(r"[\r\n\t]+")


def clean_quote_text(raw: str | None) -> str:
    """净化引用正文：换行/制表折叠为单空格、剥除其余 C0/DEL 控制字符并去首尾空白。

    幂等：重复调用结果不变；脱敏由调用方组合 mask_content 完成。
    """
    if not raw:
        return ""
    collapsed = _QUOTE_WS_RE.sub(" ", raw)
    return _CONTROL_RE.sub("", collapsed).strip()


# 主体名归一化：供主体时间线跨写法聚合。
#  - NFKC：全角字母/数字 → 半角（ＡＣＭ→ACM）；全角空格 → 半角空格
#    （摄　影社→摄 影社，单个空格保留）
#  - 连续空白折叠为单个空格并去首尾
#  - 拉丁字母小写（ACM→acm）——中文无影响
# 不做后缀剥离（"摄影社招新" 不归并到 "摄影社"）。
_SPACE_RE = re.compile(r"\s+")


def normalize_subject(name: str | None) -> str:
    """NFKC + 空白折叠/strip + 小写的主体名归一化；空输入返回 ""。

    写入（dedup/merge 插件入库侧）与查询（db.get_items_by_subject/
    get_subject_count）共用同一规则，保证双向一致。
    """
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name)
    s = _SPACE_RE.sub(" ", s).strip()
    return s.lower()


# ── 纯附件占位符判定（单源）──
# 整条内容仅由方括号片段构成：[图片]/[image]/[语音]/[视频]… 及多片段拼接
# "[图片][图片]"（重复形）。与源侧判定是**两个方向都有差集**，不是包含关系：
#   · 源侧更宽的一侧——weflow / weflow-legacy 有一条**前缀**分支
#     `^\[(16 项附件词表)\]`，"[文件] 报告.pdf" 这类「占位符+正文」在源侧即按
#     附件丢弃，而本正则要求**整条**都由方括号片段构成，不匹配它；
#   · 本正则更宽的一侧——额外接受**多段拼接**（覆盖「一条消息连发多张图」）；
#   · qqflow 侧最窄：`^\s*\[[^\]]+\]\s*$`（任意单段方括号，不依赖词表）。
# 两侧都宁可多认：让占位符原文尽量不参与判重。
# 消费方：pipeline 入口过滤（OCR 未启用时屏蔽纯占位符带图消息，不标
# processed、可经回填窗口恢复）；dedup 原文哈希短路的排除项（占位符原文
# 可对应不同图，防 qqflow 同文异图误判 SAME）；ocr 插件按它区分「整体替换」
# 与「追加」两种改写形态。
PLACEHOLDER_ONLY_RE = re.compile(r"^(?:\s*\[[^\]]+\])+\s*$")
