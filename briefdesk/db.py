"""SQLite 数据访问层（aiosqlite，主连接 + 向量专用连接，WAL）。"""

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, cast, overload

import aiosqlite

from briefdesk.burst import IMAGE_SHORTCUT_SOURCES, is_pure_image_text
from briefdesk.config import config
from briefdesk.context.invalidation import bump_context_cache_epoch
from briefdesk.context.types import InsertOutcome, MessageContextMeta, MessageKey
from briefdesk.masking import PLACEHOLDER_ONLY_RE, normalize_subject
from briefdesk.types import ContextMsg

_db: aiosqlite.Connection | None = None
_embed_db: aiosqlite.Connection | None = None
# close_db 已执行的终态标志：close_db 之后任何 get_db/get_embed_db
# 都必须拒绝重建连接——应用关闭序列里 _cancel_pending_tasks 兜底在 close_db
# 之后，残余任务的清理路径若经双检锁复活连接，其非 daemon aiosqlite worker
# 线程会让解释器退出 join 挂死。进程内单生命周期（main._run 仅跑一次），
# 该标志无需复位通道。
_db_closed = False
_lock = asyncio.Lock()
# 向量专用连接的语句级互斥（动机与边界见 get_embed_db 的 docstring）：
_embed_lock = asyncio.Lock()

# pipeline 入库与 server 删除共用的存储锁。本节是「为什么要跨模块持这把锁」的
# 单点权威论证——其余调用点（main / pipeline / poll_cycle / routes_items 等）
# 只写一行指针指回来，各自扩写会在下一次改动时漂移成互相矛盾的口径。
# 两个失败模式：
# 1) 删除侧不持锁：server 删除必须在「DB 删除 → 去重缓存移除」之间持有此锁，
#    否则 pipeline 的 check_dedup 可能命中已删除条目，把相似新消息判重后标记
#    processed，造成该消息在本回填窗口内永久丢失。
# 2) 写入侧在锁外 commit：共享单连接 + 隐式事务下，任一协程的 commit 会连同
#    别的协程**当前持锁段里尚未提交**的写一并提交（如 dedup 刚 insert、同段的
#    post_insert 合并还没跑），部分写入提前可见——后续判重与合并都撞见半截状态。
#    故约定：**进入并发阶段后**，共享连接上的 commit 必须发生在持有
#    storage_lock 期间。启动期是例外——建库与过期清理（purge_expired_ignored）
#    等单线程初始化不持锁，那时 pipeline 与实时路径都还没跑，不存在可被连带
#    提交的他人多步写；一旦管道开始跑，就不再有这个例外。atomic_transaction
#    只负责「成功提交/失败回滚」的原子性，不提供互斥，锁外用它同样击穿本不变量。
#
# 加锁顺序恒为 storage_lock → _embed_lock（dedup 向量落库按此序）；
# 禁止反向嵌套——两把锁跨连接，反向会与既有持锁路径形成环（死锁）。
storage_lock = asyncio.Lock()

logger = logging.getLogger(__name__)

# 默认分类类别（名称, 描述, 颜色, 出厂启用态），共 13 类。描述即各类别的默认 prompt；
# 颜色与前端类别色板一致（briefdesk/ui/app.js _CAT_PALETTE 含同名色块+图标组合）。
# 出厂启用态：仅原五类 enabled=1；新增八类入库即停用（enabled=0），在设置页开启后参与分类。
# 存量库经 _backfill_default_categories 一次性补齐缺失的默认类（user_version 门控）。
# 注意：描述为「自包含」写法——排除句只描述本类不收的消息特征，
# 不得引用其它类别名（类别设定是动态的，其它类可能不在当前列表中）。
# 量词约定：收录项未标注"任一"且无破折号注记的必须全部满足；标注"任一"
# 的满足其一即可；破折号注记"A——此两项必须满足；B至少其一"表示 A 组
# 必须全部满足、B 组满足其一即可。凡出现明确报酬字样，先检查是否为承接
# 劳务的前提；AA 分摊、悬赏酬金、互惠承诺、押金定金不构成对价，零对价
# 让渡以对方支付金钱/物品/请客为取得前提时视为象征性对价。
DEFAULT_CATEGORIES: list[tuple[str, str, str, int]] = [
    (
        "活动通知",
        "宣布一场可到场参加的具体事件、教学日程或其变更声明。收录：①事件性内容（讲座、比赛、演出、聚会、社团活动、展览、运动会、课程安排、考试等）②具体时间③地点或线上平台④主题名称——①②必须满足，③④至少满足其一；原事件的改期、延期、取消声明即使新时间未定也收录。排除：各类找人召集（纳新成员、志愿者或工作人员、同伴拼团组队）、物品买卖转让求购、交材料申领资金的申报机会、零对价赠送领取、寻物寻主启事。判别：读者到场参与即完成参与→本类；比赛奖金只是诱因属性进关键词；含现场投递的宣讲会、义卖市集、招观众充场均按本类处理。；面向全群的多项任务/材料提交截止通知（含各项截止日期）按本类收录。",
        "#2563EB",
        1,
    ),
    ("社团招新", "组织公开吸纳长期成员身份。收录：①组织名称②吸收成员的表达（纳新、加入我们）③报名方式或联系方式任一。排除：单场活动的观众召集、专项志愿服务招募、企业岗位招聘、临时结伴找同伴的帖子。判别：通过后获得持续成员身份→本类；学期制轮值岗属获得身份，收录；以纳新为目的的新生体验课属本类。", "#7C3AED", 1),
    ("学术", "传播研究性内容本身。收录：①研究实质内容（科研进展、研究成果、学术观点、课题组动态，含课题组研究生招生）②正文或摘要可见即算内容自足，纯祝贺跟帖不算。排除：讲座会议比赛的时间地点公告、课程作业考试安排、非研究成果类文件的领取渠道、论文代写等有偿服务。判别：价值在知识本身→本类；学术讲座录像与成果相关资料归本类，通用课程工具娱乐类电子资料不属本类；转发看内容不看载体。", "#059669", 1),
    ("交易", "物品、票券或可交付虚拟物品（账号、激活码、网盘资料视同票券）的所有权或有偿使用权随对价转移，含出卖、转让、求购、交换、出租、求租。收录：①标的物②对价（价格、交换条件、任何明示金钱期待，含象征性金额与以物易物）③联系方式或价格私聊任一。排除：零对价赠送、失物寻回认领、房屋床位居住权流转、仅为跑腿劳务付酬的情形、依赖成团人数优惠的拼单接龙。判别：自身标价、以物易物，或零元但以支付金钱、物品、请客为取得前提→本类；抽奖与先到先得的纯赠送不属于本类；跑腿费与商品混合按服务主导归劳务承接；商家清仓属经营性推广，不收。", "#D97706", 1),
    ("实习", "走正式招聘流程建立雇佣关系的就业岗位信息，含实习、校园招聘、内推，不论有无薪酬。收录：①企业或机构名②正式投递方式（简历、网申、内推码）——此两项必须满足；岗位方向、时间、薪资、协议至少其一。排除：只有宣讲会招聘会日程而无岗位细节的公告、按次或按时计酬的零散短工与有偿散活、课题组研究生招生、学生组织纳新。判别：需投递简历、官网申请或签订雇佣文书（劳动合同、实习协议）→本类；无此类流程的一切其余受酬劳动不属于本类。", "#DB2777", 1),
    ("失物招领", "找回或归还特定原物，不含任何买卖。收录：①物品特征②拾获或丢失地点——此两项必须满足；拾获或丢失时间、认领方式至少其一。排除：标价出售求购交换、免费赠送他人、以出租使用为目的的物品信息。判别：酬金仅为寻回激励不影响归类；借用后需归还的请求不在本类。", "#DC2626", 0),
    ("求助互助", "不以报酬为前提、一人即可完成的具体帮助请求，含借还、代取代领、顺路捎带、答疑、填问卷点赞助力。收录：①具体需求②时间地点或交付方式③致谢或联系方式任一；提问式求助含具体场景与交付预期的同样收录。排除：支付报酬的雇请代办、花钱购买求购、需多人凑齐才成行的召集、无具体事项的单纯提问寒暄、以抽奖为主要吸引的问卷助力帖。判别：互惠承诺与答谢礼物不是报酬；需归还的借用归本类；邀人抽奖领券是对方受益，不属本类。", "#EA580C", 0),
    ("组队拼团", "凑同伴才成行的召集，含比赛组队、约球搭子、拼车出行、拼单团购。收录：①事项内容②还缺人数或成团条件③时间与联系方式任一。排除：加入组织成为成员的纳新、面向观众到场参与的单场事件通告、单人即可完成的帮忙、受酬劳动岗位、无偿服务者召集。判别：核心诉求是人没齐；AA分摊成本不是付酬，拼车找同行归本类；出钱请人专程接送归劳务承接。", "#0891B2", 0),
    ("兼职家教", "按次或按时计酬（含时薪、日薪、排班制）的短期劳务与服务承接，含家教、发单、设计剪辑、有偿代取、付费被试、付费捎带；发布找人干活的与个人承接的都收录。收录：①劳务内容②报酬或计酬方式③时间或联系方式任一。排除：需投递简历走正式流程的就业岗位、无偿志愿服务、不涉报酬的互助帮忙、商品自身的出售转让。判别：仅为跑腿服务付酬→本类；报酬是承接前提是关键；实验被试出让时间与数据属本类；简易劳务约定不属于雇佣文书。", "#CA8A04", 0),
    ("免费福利", "零对价的赠送、领取、分享，含赠品、优惠券、会员码、名额、通用课程工具娱乐类电子资料。收录：①给什么②如何领取③无需付款且领取独立于活动。排除：任何付款或以旧换新的获取方式、以参加活动为前提的现场权益、失物归还认领、研究成果类专业资料、以支付金钱物品请客补偿为取得前提的赠送。判别：给不特定的任何人→本类；抽奖话费消费券按本类；商业引流的赠品不收。", "#16A34A", 0),
    ("房屋租售", "一段时期居住权的流转，含租房、转租、合租找室友、床位互换，不论有偿或互换。收录：①房源床位或需求②位置③租金分摊或联系方式任一。排除：家具家电等动产的买卖转让、求职招聘信息、无偿借用住宿情形。判别：取得一段时期居住权即入本类，有无租金在所不论。", "#9333EA", 0),
    ("志愿公益", "为特定活动或项目提供无偿服务的召集，含志愿者、工作人员、礼仪、引导员，允许持续多日的专项。收录：①服务角色②服务场合③时间与报名方式任一。排除：支付工资报酬的用工、加入组织成为成员、面向观众或参赛者的单场赛事通告。判别：按次或按时计酬（工资日薪时薪件酬）才归劳务承接，餐食交通补贴不论定额或实报实销均不影响无偿认定，志愿时长证书纪念品亦然；活动方现场找帮手属本类。", "#0D9488", 0),
    ("奖助申报", "提交材料经评审获得资金的申报机会，含奖学金、助学金、补贴、资助项目。收录：①项目名称与资助方②面向对象与条件③申报方式或截止时间任一。排除：现场竞技展演类比赛公告、劳动换工资的岗位、无需申报直接领取的福利。判别：路径为交材料、评审、发放；竞赛含奖金仍按事件处理；两种性质兼有默认按事件处理。", "#BE185D", 0),
]


# ── 期望 DB schema（启动校验用）──
# 必须与 init_schema() 中的 CREATE TABLE 保持一致；新增/修改列时同步更新此处。
# 已有数据库（存在任意期望表）启动时必须完全匹配，否则 FATAL 退出。
EXPECTED_SCHEMA: dict[str, dict[str, str]] = {
    "processed_messages": {
        "source": "TEXT",
        "msg_id": "TEXT",
        "processed_at": "TEXT",
    },
    "items": {
        "id": "TEXT",
        "category": "TEXT",
        "title": "TEXT",
        "key_info": "TEXT",
        "sender_name": "TEXT",
        "source_quote": "TEXT",
        "source_group": "TEXT",
        "subject": "TEXT",
        "source": "TEXT",
        "source_msg_id": "TEXT",
        "session_id": "TEXT",
        "msg_time": "INTEGER",
        "is_verified": "INTEGER",
        "verified_at": "TEXT",
        "content_hash": "TEXT",
        "image_urls": "TEXT",
        "article_url": "TEXT",
        "start": "TEXT",
        "end": "TEXT",
        "remind_at": "TEXT",
        "extra_times": "TEXT",
        "created_at": "TEXT",
    },
    "sessions": {
        "source": "TEXT",
        "session_id": "TEXT",
        "name": "TEXT",
        "is_group": "INTEGER",
        "is_official": "INTEGER",
        "enabled": "INTEGER",
        "last_seen": "TEXT",
        "last_active": "INTEGER",
        "last_poll_ts": "INTEGER",
    },
    "contacts": {
        "source": "TEXT",
        "sender_id": "TEXT",
        "display_name": "TEXT",
    },
    "raw_messages": {
        "source": "TEXT",
        "msg_id": "TEXT",
        "session_id": "TEXT",
        "group_name": "TEXT",
        "sender_id": "TEXT",
        "sender_name": "TEXT",
        "content": "TEXT",
        "timestamp": "INTEGER",
        "article_url": "TEXT",
    },
    "item_embeddings": {
        "item_id": "TEXT",
        "model": "TEXT",
        "embedding": "TEXT",
        "created_at": "TEXT",
    },
    "categories": {
        "id": "INTEGER",
        "name": "TEXT",
        "prompt": "TEXT",
        "color": "TEXT",
        "enabled": "INTEGER",
        "created_at": "TEXT",
    },
}


class SchemaMismatchError(RuntimeError):
    """数据库 schema 与当前代码期望不一致。"""


async def validate_schema(db: aiosqlite.Connection) -> None:
    """校验既有数据库 schema。

    - 没有任何期望表存在 → 视为全新数据库，校验通过。
    - 存在任意期望表 → 要求全部期望表存在，且列名/类型完全匹配。
    - 不匹配时抛出 SchemaMismatchError。
    """
    rows = await _fetchall(
        db, "SELECT name FROM sqlite_master WHERE type = 'table'"
    )
    existing_tables = {row["name"] for row in rows}
    expected_tables = set(EXPECTED_SCHEMA)
    existing_app_tables = expected_tables & existing_tables

    if not existing_app_tables:
        return

    missing_tables = expected_tables - existing_tables
    if missing_tables:
        raise SchemaMismatchError(
            "缺少表: " + ", ".join(sorted(missing_tables))
        )

    for table, expected_cols in EXPECTED_SCHEMA.items():
        rows = await _fetchall(db, f"PRAGMA table_info({table})")
        actual_cols = {row["name"]: row["type"] for row in rows}

        if set(actual_cols) != set(expected_cols):
            missing_cols = sorted(set(expected_cols) - set(actual_cols))
            extra_cols = sorted(set(actual_cols) - set(expected_cols))
            raise SchemaMismatchError(
                f"表 {table} 列不匹配: "
                f"缺少 {missing_cols or '无'}, 多余 {extra_cols or '无'}"
            )

        for col, expected_type in expected_cols.items():
            actual_type = (actual_cols[col] or "").upper()
            if actual_type != expected_type.upper():
                raise SchemaMismatchError(
                    f"表 {table} 列 {col} 类型不匹配: "
                    f"期望 {expected_type.upper()}, 实际 {actual_type or 'NULL'}"
                )


# ── TypedDicts: DB row shapes ──


class ItemInput(TypedDict):
    """`items` 表字段的插入定义源 — 除 DB 生成的 id/created_at 与两个专用
    更新列（verified_at 由 update_item_verify 写入、remind_at 由
    set_item_reminder 写入，均不参与 insert）外的全部插入字段。

    可空列声明为 `str | None`（键必在、值可为 None）：insert_item 与
    `SELECT *` 查询行都满足该形状。
    """

    category: str
    title: str
    key_info: str | None
    sender_name: str | None
    source_quote: str
    source_group: str
    subject: str | None  # 信息主体（写时 NFKC/小写/空白折叠归一化，展示与时间线匹配共用）
    source: str
    source_msg_id: str
    session_id: str
    msg_time: int
    is_verified: int
    content_hash: str | None
    image_urls: NotRequired[str]
    article_url: NotRequired[str]  # 文章卡片原文链接（公众号/群聊转发文章）
    start: NotRequired[str | None]  # 活动/讲座等的开始时间 "YYYY-MM-DD HH:MM"
    end: NotRequired[str | None]  # 报名/提交等的截止时间 "YYYY-MM-DD HH:MM"
    extra_times: NotRequired[str]  # 多时间点 JSON：[{"type":"start"|"end","time":"...","label":"..."}]


class ItemRow(ItemInput):
    """`items` 表的一行 —— ItemInput 加上 DB 生成的 id/created_at/
    verified_at，另加仅查询行携带的 remind_at。"""

    id: str
    created_at: str
    verified_at: str | None
    remind_at: NotRequired[str]  # 用户提醒时间 "YYYY-MM-DD HH:MM"，NULL=未设（仅查询行携带）


class ReminderRow(TypedDict):
    """`get_due_reminders` 返回的一行 —— 到期提醒所需最小字段。"""

    id: str
    title: str
    category: str
    remind_at: str


class SessionRow(TypedDict):
    """`sessions` 表的一行。"""

    source: str
    session_id: str
    name: str
    is_group: int
    is_official: int
    enabled: int
    last_seen: str | None
    last_active: int | None  # 会话内最后一条消息时间（秒级 epoch；NULL = 未知）
    last_poll_ts: int | None  # 按会话增量轮询水位（NULL = 待回填）


class CategoryCount(TypedDict):
    """`get_category_counts` 返回的一行（类别 + 计数）。"""

    key: str
    count: int
    color: str | None  # LEFT JOIN categories 的类别色；遗留类别（已删类别）为 None


class CategoryRow(TypedDict):
    """`categories` 表的一行。"""

    id: int
    name: str
    prompt: str
    color: str
    enabled: int
    created_at: str


class CategoryDetail(CategoryRow):
    """CategoryRow 加上该类别下的 items 卡片数（删除确认框显示用）。"""

    item_count: int


class CategoryColor(TypedDict):
    """`get_enabled_category_colors` 返回的一行 —— 启用类别的名称与颜色。"""

    name: str
    color: str


class RawMsgInput(TypedDict):
    """`bulk_insert_raw_messages` 的入参形状。"""

    source: str
    msg_id: str
    session_id: str
    group_name: str
    sender_id: str
    sender_name: str
    content: str
    timestamp: int
    article_url: NotRequired[str]  # 文章卡片原文链接（可选，其余消息为空）


class ItemText(TypedDict):
    """`get_all_item_texts` 返回的一行（id + 原文相关字段）。"""

    id: str
    source: str
    title: str
    content_hash: str
    image_urls: str
    source_quote: str
    allow_image_shortcut: NotRequired[bool]
    source_msg_id: NotRequired[str]
    member_msg_ids: NotRequired[tuple[str, ...]]
    session_id: NotRequired[str]
    msg_time: NotRequired[int]


class ItemsPage(TypedDict):
    """同一过滤条件下一页卡片 + 整份列表计数。"""

    items: list[ItemRow]
    total_count: int
    group_count: int
    source_groups: list[str]
    has_more: bool
    next_offset: int
    filter_now: str | None


_ITEM_TIME_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2})?$"
)


def _parse_item_time(value: object) -> tuple[datetime, bool] | None:
    """解析库里存的卡片本地时间，并报告它是否只有日期。"""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    match = _ITEM_TIME_RE.fullmatch(value)
    if match is None:
        return None
    date_only = value == match.group("date")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed, date_only


def _stored_time_expired(value: object, now: datetime) -> bool:
    parsed = _parse_item_time(value)
    if parsed is None:
        return False
    dt, date_only = parsed
    return dt.date() < now.date() if date_only else dt < now


def item_is_expired(
    start: object, end: object, extra_times: object, now_local: object
) -> bool:
    """与前端一致的卡片级截止语义。

    只有「主结束时间已过 且 再无主/附加时间点在未来」才算过期；只有日期的
    截止当天全天有效。
    """
    if not isinstance(now_local, str):
        return False
    try:
        now = datetime.fromisoformat(now_local)
    except ValueError:
        return False
    if now.tzinfo is not None:
        now = now.astimezone().replace(tzinfo=None)
    if _parse_item_time(end) is None or not _stored_time_expired(end, now):
        return False

    points: list[object] = [start, end]
    if isinstance(extra_times, str) and extra_times:
        try:
            entries = json.loads(extra_times)
        except (json.JSONDecodeError, TypeError):
            entries = []
        if isinstance(entries, list):
            points.extend(
                entry.get("time")
                for entry in entries
                if isinstance(entry, dict)
                and entry.get("type") in {"start", "end"}
            )

    return not any(
        _parse_item_time(point) is not None
        and not _stored_time_expired(point, now)
        for point in points
    )


def _sqlite_item_is_expired(
    start: object, end: object, extra_times: object, now_local: object
) -> int:
    return int(item_is_expired(start, end, extra_times, now_local))


async def _init_connection(
    path: str,
    *,
    validate_schema_flag: bool = True,
    extra_pragmas: dict[str, str] | None = None,
) -> aiosqlite.Connection:
    """初始化数据库连接并设置 PRAGMA。

    Args:
        path: 数据库文件路径
        validate_schema_flag: 是否执行 schema 验证（主连接需要，向量连接不需要）
        extra_pragmas: 额外的 PRAGMA 设置（如 foreign_keys）

    Returns:
        已初始化的数据库连接

    Raises:
        SchemaMismatchError: schema 验证失败（仅当 validate_schema_flag=True）
        SystemExit: schema 不匹配时拒绝启动
    """
    conn = await aiosqlite.connect(path)
    try:
        conn.row_factory = aiosqlite.Row

        # 默认 PRAGMA 设置
        default_pragmas = {
            "journal_mode": "WAL",
            "busy_timeout": "5000",
            "synchronous": "NORMAL",  # WAL 下 NORMAL 仅掉电丢最近一次提交
        }
        all_pragmas = {**default_pragmas, **(extra_pragmas or {})}

        for key, value in all_pragmas.items():
            cursor = await conn.execute(f"PRAGMA {key} = {value}")
            await cursor.close()
        await conn.commit()

        # Schema 初始化/验证
        if validate_schema_flag:
            await validate_schema(conn)
        await init_schema(conn)  # 幂等：补建缺失的表
    except SchemaMismatchError as e:
        logger.critical("数据库 schema 不匹配，拒绝启动: %s", e)
        await conn.close()
        raise SystemExit(1) from e
    except BaseException:
        # 含 CancelledError（BaseException 子类，不被 except Exception 覆盖）：
        # 取消/任何失败都不能泄漏连接——aiosqlite 连接带非 daemon worker 线程，
        # 退出时会让解释器挂死。PRAGMA 循环与 commit 同样纳入 try。
        await conn.close()
        raise

    return conn


def ensure_database_parent_dir(db_path: str) -> None:
    """确保数据库文件的父目录存在；失败抛 RuntimeError（含路径与修复指引）。

    为什么每个入口都要调：父目录不存在时 aiosqlite.connect 报
    "unable to open database file"，而 main() 只捕 KeyboardInterrupt——栈里既看
    不出该建哪个目录，也没有修复指引。备份/恢复的 mkstemp 也必须落在库同目录
    （os.replace 跨盘在 Windows 报 WinError 17），同样不能假定目录已经在。

    `~` 与 `%VAR%` 不展开：db_path 是裸 str，与 sqlite3 的解析口径保持一致
    （相对路径按进程 cwd 解析）。
    """
    parent = Path(db_path).parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise RuntimeError(
            f"无法创建数据库目录 {parent}（请检查 DB_PATH 或其父目录权限）: {e}"
        ) from e


async def get_db() -> aiosqlite.Connection:
    global _db
    if _db_closed:
        # 关闭后拒绝重建，见模块级 _db_closed 注释
        raise RuntimeError("数据库已关闭（应用退出中），拒绝重建连接")
    if _db is None:
        async with _lock:
            if _db is None:
                ensure_database_parent_dir(config.db_path)
                # 与向量连接对称：embed 连接持写锁落向量期间，
                # 主连接的写操作短暂等待而非立即抛 "database is locked"
                _db = await _init_connection(
                    config.db_path,
                    validate_schema_flag=True,
                    extra_pragmas={"foreign_keys": "ON"},
                )
    return _db


def get_embed_lock() -> asyncio.Lock:
    """向量专用连接的语句级互斥锁（核心去重向量读写使用；动机见 get_embed_db）。"""

    return _embed_lock

async def get_embed_db() -> aiosqlite.Connection:
    """向量持久化专用连接（与主连接隔离，WAL + busy_timeout）。

    **本节是「为什么向量读写要另开连接、再挂一把锁」的单点权威论证**，其余
    调用点只写一行指针。

    为什么另开连接：SQLite 的"活动语句"检查是 per-connection 的——主连接上
    并发读取（pipeline 的 async-for 游标）可能让 COMMIT 报 "cannot commit
    transaction - SQL statements in progress"。向量读写走独立连接后，主连接的
    并发读不再影响落库；写写竞争由 WAL + busy_timeout 兜底。

    为什么还要 _embed_lock：独立连接只隔离了「主连接 vs 向量连接」，向量连接
    自身仍会被多个协程共享（dedup 向量加载与落库都在用），同一连接上
    的 load/upsert 游标与 commit 交错会重演同一类 OperationalError。锁只罩住
    短临界区，不含任何网络等待——远程嵌入请求必须在锁外完成。

    表结构用 init_schema 幂等补建（同文件，正常启动时主连接已建好）。
    """
    global _embed_db
    if _db_closed:
        # 关闭后拒绝重建，与主连接同口径
        raise RuntimeError("数据库已关闭（应用退出中），拒绝重建连接")
    if _embed_db is None:
        async with _lock:
            if _embed_db is None:
                ensure_database_parent_dir(config.db_path)
                # 与主连接同步语义一致（WAL + NORMAL）
                _embed_db = await _init_connection(
                    config.db_path,
                    validate_schema_flag=False,  # 主连接已验证
                )
    return _embed_db
async def close_db() -> None:
    """关闭数据库连接（主连接 + 向量专用连接），停止 aiosqlite 后台 worker 线程。

    aiosqlite 的 worker 线程是非 daemon 的，若不关闭连接，
    它会永久阻塞在队列上，解释器退出 join 该线程时挂死。

    双连接各自 try/finally 关闭：任一连接 close 抛错（如磁盘忙/线程异常）
    不阻断另一连接——否则残留的非 daemon worker 线程会让解释器退出挂死
    （与关闭路径要防的故障同源）。

    入口即置 _db_closed 终态：先于任何连接 close，覆盖两连接先后
    关闭的中间窗口——此后 get_db/get_embed_db 一律拒绝重建，防止关闭期
    残余任务的清理路径复活连接（挂死同源）。进程内单生命周期，标志不复位。
    """
    global _db, _embed_db, _db_closed
    _db_closed = True
    embed_err: BaseException | None = None
    main_err: BaseException | None = None
    if _embed_db is not None:
        try:
            await _embed_db.close()
        except Exception as e:  # noqa: BLE001 — 关闭失败不阻断另一连接
            embed_err = e
        finally:
            _embed_db = None
    if _db is not None:
        try:
            await _db.close()
        except Exception as e:  # noqa: BLE001 — 同上，记录后继续收尾
            main_err = e
        finally:
            _db = None
    if embed_err is not None or main_err is not None:
        logger.error(
            "关闭数据库连接失败: embed=%r, main=%r", embed_err, main_err
        )


# ── 查询助手（游标纪律：所有游标必须显式关闭，禁止依赖 GC）──
# 未终结语句会残留在连接上，可能阻断同连接后续 COMMIT
# （"cannot commit transaction - SQL statements in progress"）。
# 新增查询一律经 _fetchone/_fetchall/_cursor，不要在业务代码里裸用 db.execute。


async def _fetchone(
    db: aiosqlite.Connection,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
) -> aiosqlite.Row | None:
    """单行查询：游标用后即关（try/finally，异常路径同样关闭）。"""
    cursor = await db.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def _fetchall(
    db: aiosqlite.Connection,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
) -> list[aiosqlite.Row]:
    """多行查询：游标用后即关（try/finally，异常路径同样关闭）。"""
    cursor = await db.execute(sql, params)
    try:
        return list(await cursor.fetchall())
    finally:
        await cursor.close()


@asynccontextmanager
async def atomic_transaction(db: aiosqlite.Connection) -> AsyncIterator[aiosqlite.Connection]:
    """原子事务上下文管理器：成功提交，失败回滚。

    用于多步数据库操作，确保事务完整性。异常路径自动回滚后重新抛出。

    示例：
        async with atomic_transaction(db):
            await db.execute("UPDATE ...")
            await db.execute("DELETE ...")
        # 成功则已提交，异常则已回滚
    """
    try:
        yield db
        await db.commit()
    except BaseException:
        # 必须捕 BaseException：CancelledError（Python 3.8 起）继承 BaseException
        # 而非 Exception，只捕 Exception 会让取消逃逸、留下开启的悬挂事务，
        # 被后续无关路径的 commit 收尾提交（半程写提前可见且不可回退）。
        await db.rollback()
        raise


@overload
async def _execute_chunked(
    db: aiosqlite.Connection,
    sql_template: str,
    id_list: list[str],
    chunk_size: int = 900,
    *,
    extra_params: tuple[Any, ...] = (),
    fetch: Literal[True] = True,
) -> list[aiosqlite.Row]: ...


@overload
async def _execute_chunked(
    db: aiosqlite.Connection,
    sql_template: str,
    id_list: list[str],
    chunk_size: int = 900,
    *,
    extra_params: tuple[Any, ...] = (),
    fetch: Literal[False],
) -> int: ...


async def _execute_chunked(
    db: aiosqlite.Connection,
    sql_template: str,
    id_list: list[str],
    chunk_size: int = 900,
    *,
    extra_params: tuple[Any, ...] = (),
    fetch: bool = True,
) -> list[aiosqlite.Row] | int:
    """分块执行 IN 语句，避免超过 SQLite 变量上限（32766）。

    Args:
        db: 数据库连接
        sql_template: SQL模板，必须包含 {placeholders} 占位符
        id_list: ID列表
        chunk_size: 每批大小（默认900）
        extra_params: 额外的固定参数（如 source），会放在 id_list 之前
        fetch: True=执行查询并返回行列表；False=执行写语句（DELETE/UPDATE），
            逐块累计并返回受影响行数

    Returns:
        fetch=True 时返回所有行的列表；fetch=False 时返回累计受影响行数

    示例：
        # 查询
        rows = await _execute_chunked(
            db,
            "SELECT msg_id FROM processed_messages WHERE source = ? AND msg_id IN ({placeholders})",
            msg_ids,
            extra_params=(source,)
        )

        # 删除（返回累计删除行数；多步写由调用方的 atomic_transaction 包裹）
        deleted = await _execute_chunked(
            db,
            "DELETE FROM items WHERE id IN ({placeholders})",
            item_ids,
            fetch=False,
        )
    """
    if not id_list:
        return [] if fetch else 0

    results: list[aiosqlite.Row] = []
    affected = 0
    for i in range(0, len(id_list), chunk_size):
        chunk = id_list[i : i + chunk_size]
        placeholders = ",".join("?" * len(chunk))
        sql = sql_template.format(placeholders=placeholders)
        params = (*extra_params, *chunk)

        if fetch:
            rows = await _fetchall(db, sql, params)
            results.extend(rows)
        else:
            cursor = await db.execute(sql, params)
            affected += cursor.rowcount
            await cursor.close()

    return results if fetch else affected


@asynccontextmanager
async def _cursor(
    db: aiosqlite.Connection,
    sql: str,
    params: tuple[Any, ...] | list[Any] = (),
) -> AsyncIterator[aiosqlite.Cursor]:
    """游标作用域：流式迭代（async for）/ 需要 rowcount、lastrowid 的语句用。

    退出（含异常）自动 close；rowcount/lastrowid 必须在 with 块内读取。
    """
    cursor = await db.execute(sql, params)
    try:
        yield cursor
    finally:
        await cursor.close()


# ── 备份 / 恢复（在线备份 API，WAL 安全）──


async def backup_db_to(path: str) -> None:
    """把当前数据库在线备份到指定文件（SQLite backup API，运行中安全）。

    开头取定源连接后全程使用它：中途换连接会让快照跨两个库，产物不可恢复。
    """
    src = await get_db()
    dst = await aiosqlite.connect(path)
    try:
        await src.backup(dst)
    finally:
        await dst.close()


async def validate_restore_file(path: str) -> str | None:
    """校验待恢复的备份文件：完整性 + schema 与当前版本匹配 + 含应用数据表。

    合法返回 None，非法返回错误消息（供接口 400 / 启动忽略）。

    validate_schema 对"无任何应用表"的库会放行（"全新库"语义，仅适用于
    启动建库）；恢复路径必须额外拦截空库——否则上传新建空 sqlite 文件
    也能通过校验，重启时正式库被空库替换导致数据清空。
    """
    try:
        conn = await aiosqlite.connect(path)
    except Exception as e:  # noqa: BLE001 — 打开失败即非法
        return f"无法打开备份文件: {e}"
    try:
        conn.row_factory = aiosqlite.Row
        row = await _fetchone(conn, "PRAGMA integrity_check")
        if not row or row["integrity_check"] != "ok":
            return "备份文件完整性检查失败（integrity_check 非 ok）"
        await validate_schema(conn)
        tables = await _fetchall(
            conn, "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
        existing = {t["name"] for t in tables}
        if not (set(EXPECTED_SCHEMA) & existing):
            return "备份文件不含应用数据表，拒绝恢复（防空库覆盖正式数据）"
        return None
    except SchemaMismatchError as e:
        return f"备份文件 schema 与当前版本不匹配: {e}"
    except Exception as e:  # noqa: BLE001 — 校验失败统一视为非法
        return f"备份文件校验失败: {e}"
    finally:
        await conn.close()


async def apply_pending_restore() -> bool:
    """启动时应用待恢复备份（{db_path}.restore-pending）→ 覆盖正式库。

    校验通过才替换：原库改名保留一代副本（{db_path}.pre-restore，三件）→ 替换；
    替换失败回滚并保留 pending（下次启动重试）。校验失败则删除 pending 并记录
    错误，不阻断启动。返回是否发生了替换。
    """
    import os

    # 本函数在 get_db() 之前执行（main 的启动序），不能靠主连接兜底建目录
    ensure_database_parent_dir(config.db_path)
    pending = f"{config.db_path}.restore-pending"
    if not os.path.exists(pending):
        return False
    err = await validate_restore_file(pending)
    if err:
        logger.error("检测到待恢复备份但校验失败，已忽略: %s", err)
        try:
            os.remove(pending)
        except OSError:
            pass
        return False
    backup = f"{config.db_path}.pre-restore"
    suffixes = ("", "-wal", "-shm")

    def _rollback(moved_suffixes: list[str]) -> None:
        """把已改名的原库件改回主库名；单件失败只记日志，继续其余件。"""
        for suffix in moved_suffixes:
            try:
                os.replace(backup + suffix, config.db_path + suffix)
            except OSError as e:
                logger.error(
                    "回滚原库失败: %s → %s（%s）；副本保留，下次启动自动补完",
                    backup + suffix, config.db_path + suffix, e,
                )

    # 0) 上次恢复的回滚阶段失败会留下「主库缺失、原库只剩 .pre-restore」的状态。
    #    此时若照常走第 1 步，会把这份唯一副本当上一代副本删掉——原库彻底丢失。
    #    先把副本改回主库名补完回滚，再按正常流程重试恢复。只在主库缺失时触发：
    #    主库存在时 .pre-restore 是上一代副本或已成功恢复后的原库，改回即错配。
    if not os.path.exists(config.db_path) and os.path.exists(backup):
        logger.warning("主库缺失但存在恢复前副本 %s：补完上次未完成的回滚后再重试恢复", backup)
        _rollback([s for s in suffixes if os.path.exists(backup + s)])
    # 1) 原库三件改名为 .pre-restore 三件（覆盖上一代副本；SQLite 以 <db>-wal/-shm
    #    命名附属文件，副本沿用同规则，必要时可直接用 sqlite 打开 .pre-restore 检视）
    moved: list[str] = []
    for suffix in suffixes:
        src, dst = config.db_path + suffix, backup + suffix
        if os.path.exists(dst):
            os.remove(dst)
        if os.path.exists(src):
            os.replace(src, dst)
            moved.append(suffix)
    # 2) 替换；失败则把三件改回去，pending 保留供下次启动重试。
    #    此前先 os.remove 主库再 os.replace：替换失败（权限/杀软占用）时原库已删、
    #    pending 仍在——下次启动没有可用数据库。回滚本身失败（同一占用往往波及
    #    同目录其它文件）也不抛出：副本与 pending 都保留，由第 0 步在下次启动补完。
    try:
        os.replace(pending, config.db_path)
    except OSError as e:
        logger.error("应用恢复备份失败（%s），已回滚原库；待恢复文件保留，下次启动重试", e)
        _rollback(moved)
        return False
    logger.info(
        "已应用恢复备份: %s（原库保留为 %s，下次恢复时覆盖；含隐私数据）",
        config.db_path, backup,
    )
    return True


async def init_schema(db: aiosqlite.Connection) -> None:
    await db.create_function(
        "item_is_expired", 4, _sqlite_item_is_expired, deterministic=True
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS processed_messages (
            source       TEXT NOT NULL,
            msg_id       TEXT NOT NULL,
            processed_at TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id            TEXT PRIMARY KEY,
            category      TEXT NOT NULL,
            title         TEXT NOT NULL,
            key_info      TEXT,
            sender_name   TEXT,
            source_quote  TEXT NOT NULL,
            source_group  TEXT NOT NULL,
            subject       TEXT,
            source        TEXT NOT NULL DEFAULT '',
            source_msg_id TEXT NOT NULL,
            session_id    TEXT NOT NULL DEFAULT '',
            msg_time      INTEGER NOT NULL DEFAULT 0,
            is_verified   INTEGER DEFAULT 0,
            verified_at   TEXT,
            content_hash  TEXT,
            image_urls    TEXT NOT NULL DEFAULT '',
            article_url   TEXT NOT NULL DEFAULT '',
            start    TEXT,
            end      TEXT,
            remind_at     TEXT,
            extra_times   TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL,
            UNIQUE (source, source_msg_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            source       TEXT NOT NULL,
            session_id   TEXT NOT NULL,
            name         TEXT NOT NULL,
            is_group     INTEGER NOT NULL,
            is_official  INTEGER NOT NULL DEFAULT 0,
            enabled      INTEGER NOT NULL DEFAULT 0,
            last_seen    TEXT,
            last_active  INTEGER,
            last_poll_ts INTEGER,
            PRIMARY KEY (source, session_id)
        )
    """)

    # 查询性能索引（幂等；日历/到期提醒/主体时间线查询随数据增长避免全表扫描）
    for ddl in (
        "CREATE INDEX IF NOT EXISTS idx_items_start ON items(start)",
        "CREATE INDEX IF NOT EXISTS idx_items_end ON items(end)",
        "CREATE INDEX IF NOT EXISTS idx_items_remind_at ON items(remind_at)",
        "CREATE INDEX IF NOT EXISTS idx_items_subject ON items(subject)",
    ):
        await db.execute(ddl)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS contacts (
            source       TEXT NOT NULL,
            sender_id    TEXT NOT NULL,
            display_name TEXT NOT NULL,
            PRIMARY KEY (source, sender_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS raw_messages (
            source       TEXT NOT NULL,
            msg_id       TEXT NOT NULL,
            session_id   TEXT NOT NULL,
            group_name   TEXT NOT NULL,
            sender_id    TEXT NOT NULL,
            sender_name  TEXT NOT NULL DEFAULT '',
            content      TEXT NOT NULL,
            timestamp    INTEGER NOT NULL,
            article_url  TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (source, msg_id)
        )
    """)
    # 增量轮询窗口与 rag 插件反连接回填按 timestamp 排序/过滤的关键路径
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_messages_ts ON raw_messages(timestamp)"
    )
    # 按源与会话读取近期正序消息窗口的关键联合索引（不改表列，不触碰 EXPECTED_SCHEMA）
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_raw_messages_session_ts "
        "ON raw_messages(source, session_id, timestamp)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS item_embeddings (
            item_id    TEXT PRIMARY KEY,
            model      TEXT NOT NULL,
            embedding  TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS categories (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE,
            prompt     TEXT NOT NULL DEFAULT '',
            color      TEXT NOT NULL DEFAULT '#6B7280',
            enabled    INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)

    # 可选扩展表（不参与 EXPECTED_SCHEMA 严格校验）：
    # 仅 CREATE TABLE IF NOT EXISTS 幂等补建——旧库启动自动加表、不会触发
    # validate_schema 的 FATAL；需要"可选新表"时沿用本模式（新表不进 EXPECTED_SCHEMA）。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS recat_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id         TEXT NOT NULL,
            source          TEXT NOT NULL DEFAULT '',
            source_msg_id   TEXT NOT NULL DEFAULT '',
            category_before TEXT NOT NULL,
            category_after  TEXT NOT NULL,
            content         TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_recat_log_created ON recat_log(created_at)"
    )
    # 筛选判定器第三态计数（可选表，同 recat_log 模式）：uncertain 连续计数
    # 的唯一落点（processed_messages 无计数字段且受 EXPECTED_SCHEMA 纪律约束）。
    # adapter_version 溯源「该计数由哪代判定器累积」——判定器切换后按版本
    # 定向重放历史误排除的依据。开关（解耦链路）来回拨不重置本表：计数一旦
    # 累积就保持，防「拨开关洗计数」绕过连续排除终态。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS filter_state (
            source          TEXT NOT NULL,
            msg_id          TEXT NOT NULL,
            uncertain_count INTEGER NOT NULL DEFAULT 0,
            adapter_version TEXT NOT NULL DEFAULT '',
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
    """)

    # raw_messages 保存 OCR 前的原文，索引重建需要处理时的富化正文快照。
    # 可选表不进 EXPECTED_SCHEMA：旧库启动先严格校验，缺表不能被拦成 FATAL。
    # 不加外键：测试、隔离基准或插件可能标记尚未落 raw 的消息。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS enriched_messages (
            source     TEXT NOT NULL,
            msg_id     TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
    """)

    # 同人连发聚合与会话合并成员归属表（可选扩展表，不进 EXPECTED_SCHEMA）：
    # 记录多成员聚合单元或合并吸收卡片中各原始消息的归属关系，供删除级联清理、
    # RAG 核心权威 item_id 同步、图片精确短路重启复核与训练导出使用。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS burst_members (
            burst_id   TEXT NOT NULL,
            item_id    TEXT NOT NULL DEFAULT '',
            source     TEXT NOT NULL,
            msg_id     TEXT NOT NULL,
            member_idx INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_burst_members_item ON burst_members(item_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_burst_members_burst ON burst_members(burst_id)"
    )

    await db.execute("""
        CREATE TABLE IF NOT EXISTS message_context_meta (
            source TEXT NOT NULL, msg_id TEXT NOT NULL, session_id TEXT NOT NULL,
            reply_to_msg_id TEXT NOT NULL DEFAULT '',
            mentions_json TEXT NOT NULL DEFAULT '[]',
            burst_id TEXT NOT NULL DEFAULT '', linked_item_id TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL, PRIMARY KEY (source, msg_id)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_context_meta_session "
        "ON message_context_meta(source, session_id, updated_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_message_context_meta_item "
        "ON message_context_meta(linked_item_id)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS session_context_stats (
            source TEXT NOT NULL, session_id TEXT NOT NULL,
            msg_per_hour REAL NOT NULL DEFAULT 0, avg_len REAL NOT NULL DEFAULT 0,
            burst_rate REAL NOT NULL DEFAULT 0, card_rate REAL NOT NULL DEFAULT 0,
            merge_rate REAL NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL,
            PRIMARY KEY (source, session_id)
        )
    """)

    await _seed_default_categories(db)
    await _backfill_default_categories(db)
    await _migrate_activity_notice_prompt(db)
    await db.commit()


async def _seed_default_categories(db: aiosqlite.Connection) -> None:
    """类别表为空时播种默认分类（当前 13 类，出厂仅启用原五类；用户删光重启后恢复）。

    与 schema DDL 同事务提交；get_db 与 get_embed_db 两个 DB 入口首次使用时
    都会执行播种（后者为独立向量连接上的兜底 init_schema），首次使用必然播种。
    """
    row = await _fetchone(db, "SELECT COUNT(*) as cnt FROM categories")
    if row and row["cnt"] > 0:
        return
    now = datetime.now(UTC).isoformat()
    cursor = await db.executemany(
        "INSERT INTO categories (name, prompt, color, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (name, prompt, color, enabled, now)
            for name, prompt, color, enabled in DEFAULT_CATEGORIES
        ],
    )
    await cursor.close()


# 活动通知口径修订（user_version 1→2）。仅当现有行仍是旧版原文时更新——
# 用户已自行编辑过该分类则尊重，绝不覆盖；幂等由 PRAGMA user_version 门控。
_ACTIVITY_NOTICE_OLD_PROMPT = "宣布一场可到场参加的具体事件、教学日程或其变更声明。收录：①事件性内容（讲座、比赛、演出、聚会、社团活动、展览、运动会、课程安排、考试等）②具体时间③地点或线上平台④主题名称——①②必须满足，③④至少满足其一；原事件的改期、延期、取消声明即使新时间未定也收录。排除：各类找人召集（纳新成员、志愿者或工作人员、同伴拼团组队）、物品买卖转让求购、交材料申领资金的申报机会、零对价赠送领取、寻物寻主启事。判别：读者到场参与即完成参与→本类；比赛奖金只是诱因属性进关键词；含现场投递的宣讲会、义卖市集、招观众充场均按本类处理。"
_ACTIVITY_NOTICE_NEW_PROMPT = "宣布一场可到场参加的具体事件、教学日程或其变更声明。收录：①事件性内容（讲座、比赛、演出、聚会、社团活动、展览、运动会、课程安排、考试等）②具体时间③地点或线上平台④主题名称——①②必须满足，③④至少满足其一；原事件的改期、延期、取消声明即使新时间未定也收录。排除：各类找人召集（纳新成员、志愿者或工作人员、同伴拼团组队）、物品买卖转让求购、交材料申领资金的申报机会、零对价赠送领取、寻物寻主启事。判别：读者到场参与即完成参与→本类；比赛奖金只是诱因属性进关键词；含现场投递的宣讲会、义卖市集、招观众充场均按本类处理。；面向全群的多项任务/材料提交截止通知（含各项截止日期）按本类收录。"


async def _migrate_activity_notice_prompt(db: aiosqlite.Connection) -> None:
    """一次性升级迁移（user_version 1→2）：活动通知口径追加多任务/材料截止收录。"""
    row = await _fetchone(db, "PRAGMA user_version")
    version = 0
    if row is not None:
        raw: Any = row[0] if not isinstance(row, dict) else row.get("user_version")
        version = raw or 0
    if version >= 2:
        return
    await db.execute(
        "UPDATE categories SET prompt = ? WHERE name = ? AND prompt = ?",
        (_ACTIVITY_NOTICE_NEW_PROMPT, "活动通知", _ACTIVITY_NOTICE_OLD_PROMPT),
    )
    await db.execute("PRAGMA user_version = 2")


async def _backfill_default_categories(db: aiosqlite.Connection) -> None:
    """一次性升级迁移（user_version 0→1）：为存量库补齐缺失的默认分类。

    背景：默认分类从 5 类扩到 13 类，但播种仅在类别表为空时触发——
    升级前创建的库永远见不到新类。本函数对全部默认分类 INSERT OR IGNORE
    （去重依赖 categories.name 的 UNIQUE 约束，按 name 去重）：
    只补缺失项且带各自出厂启用态（原五类=1、新增八类=0），绝不改动已有行，
    因此用户对既有分类的禁用/改名不受影响。

    幂等性由 PRAGMA user_version 门控：置 1 后不再执行，此后用户删除任何
    分类（含默认类）都会被尊重，不会在下次启动时复活。全新库播种后已含
    全部默认类，本函数空转一遍后同样置位。
    """
    row = await _fetchone(db, "PRAGMA user_version")
    version = 0
    if row is not None:
        # 兼容无 row_factory 的连接：PRAGMA 单列结果按索引取
        raw: Any = row[0] if not isinstance(row, dict) else row.get("user_version")
        version = raw or 0
    if version >= 1:
        return
    now = datetime.now(UTC).isoformat()
    cursor = await db.executemany(
        "INSERT OR IGNORE INTO categories (name, prompt, color, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (name, prompt, color, enabled, now)
            for name, prompt, color, enabled in DEFAULT_CATEGORIES
        ],
    )
    await cursor.close()
    await db.execute("PRAGMA user_version = 1")


# ── Items CRUD ──


async def insert_item(item: ItemInput) -> str:
    db = await get_db()
    return await _insert_item(db, item, commit=True)


async def insert_item_with_marker(
    item: ItemInput, source: str, msg_id: str, content: str,
    *, context_meta: Mapping[MessageKey, MessageContextMeta] | None = None,
    outcome: list[InsertOutcome] | None = None,
) -> str:
    """新卡、标记与富化档案同进同退，避免档案失败留下无法进入缓存的卡片。"""
    db = await get_db()
    async with atomic_transaction(db):
        item_id, inserted_new = await _insert_item_ex(db, item)
        await _mark_message_processed(db, source, msg_id, content)
        await _write_context_meta(db, context_meta, [(source, msg_id)],
                                  linked_item_id=item_id if inserted_new else "")
    if outcome is not None:
        outcome.append(InsertOutcome(inserted_new, item_id, ((source, msg_id),)))
    return item_id


async def insert_item_with_burst_markers(
    item: ItemInput,
    member_rows: list[tuple[str, str, str]],
    *,
    burst_id: str,
    context_meta: Mapping[MessageKey, MessageContextMeta] | None = None,
    outcome: list[InsertOutcome] | None = None,
) -> tuple[str, bool]:
    """新卡、全组成员已处理标记、单条富化档案与 burst_members 同事务提交。

    返回 `(item_id, inserted_new)`：
    - `inserted_new=True`：新卡落库成功，全组成员写入 `processed_messages` +
      各自单条 `enriched_messages`；成员数 > 1 时同事务写入 `burst_members`；
    - `inserted_new=False`：`(source, source_msg_id)` 已存在旧卡（唯一键冲突），
      绝不覆盖已有 `burst_members` 归属，仅确保头消息已标 processed，冲突多余成员
      保留未处理供下轮安全重试。
    """
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    async with atomic_transaction(db):
        item_id, inserted_new = await _insert_item_ex(db, item)
        if inserted_new:
            if member_rows:
                cursor = await db.executemany(
                    "INSERT OR IGNORE INTO processed_messages "
                    "(source, msg_id, processed_at) VALUES (?, ?, ?)",
                    [(s, mid, now) for s, mid, _content in member_rows],
                )
                await cursor.close()
                cursor = await db.executemany(
                    "INSERT OR IGNORE INTO enriched_messages "
                    "(source, msg_id, content, created_at) VALUES (?, ?, ?, ?)",
                    [(s, mid, content, now) for s, mid, content in member_rows],
                )
                await cursor.close()
                if len(member_rows) > 1:
                    cursor = await db.executemany(
                        "INSERT OR IGNORE INTO burst_members "
                        "(burst_id, item_id, source, msg_id, member_idx, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        [
                            (burst_id, item_id, s, mid, idx, now)
                            for idx, (s, mid, _content) in enumerate(member_rows)
                        ],
                    )
                    await cursor.close()
        else:
            head_source = item["source"]
            head_msg_id = item["source_msg_id"]
            head_content = next(
                (
                    content
                    for s, mid, content in member_rows
                    if s == head_source and mid == head_msg_id
                ),
                item.get("source_quote") or "",
            )
            await _mark_message_processed(db, head_source, head_msg_id, head_content)
        terminal_keys = ([(s, mid) for s, mid, _ in member_rows] if inserted_new
                         else [(item["source"], item["source_msg_id"])])
        await _write_context_meta(db, context_meta, terminal_keys,
                                  linked_item_id=item_id if inserted_new else "")
    if outcome is not None:
        outcome.append(InsertOutcome(inserted_new, item_id, tuple(terminal_keys)))
    return item_id, inserted_new


async def _insert_item(
    db: aiosqlite.Connection, item: ItemInput, *, commit: bool = False,
) -> str:
    item_id, _inserted = await _insert_item_ex(db, item, commit=commit)
    return item_id


async def _insert_item_ex(
    db: aiosqlite.Connection, item: ItemInput, *, commit: bool = False,
) -> tuple[str, bool]:
    item_id = str(uuid.uuid4())
    created_at = datetime.now(UTC).isoformat()
    # INSERT OR IGNORE + RETURNING：唯一键 (source, source_msg_id) 冲突时
    # RETURNING 返回空行，此时回查已存在行的真实 id —— 避免向调用方返回
    # "幽灵 id"（新 uuid 但实际未插入），防止去重缓存/合并阶段拿到无效 id。
    row = await _fetchone(
        db,
        """INSERT OR IGNORE INTO items
           (id, category, title, key_info,
            sender_name, source_quote, source_group, subject, source, source_msg_id, session_id,
            msg_time, is_verified, content_hash, image_urls, article_url, start, end,
            extra_times, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           RETURNING id""",
        (
            item_id,
            item["category"],
            item["title"],
            item.get("key_info"),
            item.get("sender_name"),
            item.get("source_quote"),
            item.get("source_group"),
            item.get("subject"),
            item["source"],
            item["source_msg_id"],
            item.get("session_id", ""),
            item.get("msg_time", 0),
            item.get("is_verified", 0),
            item.get("content_hash"),
            item.get("image_urls", ""),
            item.get("article_url", ""),
            item.get("start"),
            item.get("end"),
            item.get("extra_times", ""),
            created_at,
        ),
    )
    if commit:
        await db.commit()
    if row is not None:
        return str(row["id"]), True
    # 冲突路径：返回冲突行的**真实 id**——这正是为了避免把未插入的新 uuid
    # 当「幽灵 id」交给去重缓存/合并阶段（见上方 insert_item 的说明）；只有
    # 冲突却查不到行（理论不可达）才落到末尾兜底。
    row2 = await _fetchone(
        db,
        "SELECT id FROM items WHERE source = ? AND source_msg_id = ?",
        (item["source"], item["source_msg_id"]),
    )
    if row2 is not None:
        return str(row2["id"]), False
    return item_id, False  # 极端兜底（冲突却查不到行，理论不可达）


def _escape_like(term: str) -> str:
    """转义 LIKE 通配符与转义符，使用户搜索词按字面量匹配。"""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _items_where(
    category: str | None,
    verified: str,
    q: str | None,
    *,
    source_group: str | None = None,
    min_msg_time: int | None = None,
    hide_expired: bool = False,
    now_local: str | None = None,
) -> tuple[str, list[Any]]:
    """列表、总条数与组数共用的完整过滤条件。

    返回 ("WHERE 1=1 …", params)，不含 ORDER/LIMIT。
    """
    sql = "WHERE 1=1"
    params: list[Any] = []

    if category and category != "全部":
        sql += " AND category = ?"
        params.append(category)
    if verified == "memo":
        sql += " AND is_verified = 1"
    elif verified == "ignored":
        sql += " AND is_verified = -1"
    elif verified != "all":
        sql += " AND is_verified = 0"
    if q and q.strip():
        # 多词 OR：空白拆分，每词对全部可检索字段 LIKE，词间 OR
        # （支撑关键词订阅的联合检索；字段含 key_info/subject）。
        # 纯空白 q 被 q.strip() 拦截，避免拼出空子句 "AND ()" 的 SQL 语法错误。
        clauses: list[str] = []
        for term in q.split():
            like = f"%{_escape_like(term)}%"
            clauses.append(
                "(title LIKE ? ESCAPE '\\' OR source_quote LIKE ? ESCAPE '\\' "
                "OR source_group LIKE ? ESCAPE '\\' "
                "OR sender_name LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\' "
                "OR key_info LIKE ? ESCAPE '\\' OR subject LIKE ? ESCAPE '\\')"
            )
            params.extend([like] * 7)
        sql += " AND (" + " OR ".join(clauses) + ")"
    if source_group:
        # 包含匹配：来源下拉选项已按 ", " 拆成单个来源，选中项须能命中
        # 多来源合并卡片（source_group 形如 "群A, 群B"）
        sql += " AND source_group LIKE ? ESCAPE '\\'"
        params.append(f"%{_escape_like(source_group)}%")
    if min_msg_time is not None:
        sql += " AND msg_time >= ?"
        params.append(min_msg_time)

    # 列表只展示启用类别与启用会话。会话按复合键匹配，避免多源同名/同 ID
    # 在前端扁平 Set 中互相误伤；无 sessions 行的遗留卡片继续保留。
    sql += _DISABLED_CAT_SQL
    sql += (
        " AND NOT EXISTS (SELECT 1 FROM sessions s "
        "WHERE s.source = items.source AND s.session_id = items.session_id "
        "AND s.enabled = 0)"
    )
    if hide_expired:
        if now_local is None:
            raise ValueError("now_local is required when hide_expired is true")
        sql += " AND item_is_expired(start, end, extra_times, ?) = 0"
        params.append(now_local)
    return sql, params


async def get_items(
    category: str | None = None,
    verified: str = "unverified",
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    *,
    source_group: str | None = None,
    min_msg_time: int | None = None,
    hide_expired: bool = False,
    now_local: str | None = None,
) -> list[ItemRow]:
    db = await get_db()
    where, params = _items_where(
        category,
        verified,
        q,
        source_group=source_group,
        min_msg_time=min_msg_time,
        hide_expired=hide_expired,
        now_local=now_local,
    )
    sql = (
        f"SELECT * FROM items {where} "
        "ORDER BY msg_time DESC, id DESC LIMIT ? OFFSET ?"
    )
    params.extend([limit, offset])
    rows = await _fetchall(db, sql, tuple(params))
    return [cast(ItemRow, dict(row)) for row in rows]


async def get_group_count(
    category: str | None = None,
    verified: str = "unverified",
    q: str | None = None,
    *,
    source_group: str | None = None,
    min_msg_time: int | None = None,
    hide_expired: bool = False,
    now_local: str | None = None,
) -> int:
    """当前视图的组数（与列表渲染块口径一致），供合并模式头部计数。

    组 = 有主体的 (subject, category) 去重键（每组一块，含 1 成员组）；
    无主体条目各为一块。停用类别排除（同侧边栏/可见列表口径）。
    """
    db = await get_db()
    where, params = _items_where(
        category,
        verified,
        q,
        source_group=source_group,
        min_msg_time=min_msg_time,
        hide_expired=hide_expired,
        now_local=now_local,
    )
    sql = (
        "SELECT "
        "(SELECT COUNT(*) FROM (SELECT subject, category FROM items "
        f"{where} AND subject IS NOT NULL AND TRIM(subject) != '' GROUP BY subject, category)) "
        f"+ (SELECT COUNT(*) FROM items {where} AND (subject IS NULL OR TRIM(subject) = '')) "
        "AS group_count"
    )
    row = await _fetchone(
        db,
        sql,
        tuple(params) + tuple(params),
    )
    return row["group_count"] if row else 0


async def get_items_page(
    category: str | None = None,
    verified: str = "unverified",
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
    *,
    source_group: str | None = None,
    min_msg_time: int | None = None,
    hide_expired: bool = False,
    now_local: str | None = None,
) -> ItemsPage:
    """在相同过滤条件下返回一页稳定结果与整份列表计数。"""
    db = await get_db()
    where, params = _items_where(
        category,
        verified,
        q,
        source_group=source_group,
        min_msg_time=min_msg_time,
        hide_expired=hide_expired,
        now_local=now_local,
    )

    # 页面、计数和来源群选项全部从同一条语句的 filtered CTE 读取，避免实时
    # 写入在多次 SELECT 之间改变结果集。LEFT JOIN 保证空页也能返回完整元数据。
    source_where = ""
    source_params: list[Any] = []
    if q and q.strip():
        source_where, source_params = _items_where(
            category,
            verified,
            q,
            min_msg_time=min_msg_time,
            hide_expired=hide_expired,
            now_local=now_local,
        )
        source_groups_sql = (
            "COALESCE((SELECT json_group_array(source_group) FROM ("
            "SELECT DISTINCT source_group FROM source_filtered "
            "WHERE source_group != '' ORDER BY source_group"
            ")), '[]')"
        )
        source_cte = f", source_filtered AS (SELECT * FROM items {source_where})"
    else:
        source_groups_sql = "'[]'"
        source_cte = ""
    sql = f"""
        WITH filtered AS (
            SELECT * FROM items {where}
        ){source_cte},
        page AS (
            SELECT * FROM filtered
            ORDER BY msg_time DESC, id DESC
            LIMIT ? OFFSET ?
        ),
        metadata AS (
            SELECT
                (SELECT COUNT(*) FROM filtered) AS total_count,
                (SELECT COUNT(*) FROM (
                    SELECT subject, category FROM filtered
                    WHERE subject IS NOT NULL AND TRIM(subject) != ''
                    GROUP BY subject, category
                ))
                + (SELECT COUNT(*) FROM filtered
                   WHERE subject IS NULL OR TRIM(subject) = '') AS group_count,
                {source_groups_sql} AS source_groups
        )
        SELECT page.*, metadata.total_count, metadata.group_count, metadata.source_groups
        FROM metadata
        LEFT JOIN page ON 1 = 1
        ORDER BY page.msg_time DESC, page.id DESC
    """
    rows = list(
        await _fetchall(
            db,
            sql,
            tuple(params) + tuple(source_params) + (limit, offset),
        )
    )

    total_count = int(rows[0]["total_count"]) if rows else 0
    group_count = int(rows[0]["group_count"]) if rows else 0
    source_groups_raw = rows[0]["source_groups"] if rows else "[]"
    try:
        source_groups_value = json.loads(source_groups_raw or "[]")
    except (json.JSONDecodeError, TypeError):
        source_groups_value = []
    # 多来源合并卡片的 source_group 为 ", " 连接的字符串（见 merge_source_group），
    # 拆成单个来源后去重排序，供搜索筛选「来源」下拉逐项展示
    seen_groups: set[str] = set()
    source_groups: list[str] = []
    for group in (
        source_groups_value if isinstance(source_groups_value, list) else []
    ):
        for part in str(group).split(", "):
            p = part.strip()
            if p and p not in seen_groups:
                seen_groups.add(p)
                source_groups.append(p)
    source_groups.sort()
    metadata_keys = {"total_count", "group_count", "source_groups"}
    items = []
    for row in rows:
        item = dict(row)
        if item.get("id") is None:
            continue
        for key in metadata_keys:
            item.pop(key, None)
        items.append(cast(ItemRow, item))

    next_offset = offset + len(items)
    return {
        "items": items,
        "total_count": total_count,
        "group_count": group_count,
        "source_groups": source_groups,
        "has_more": next_offset < total_count,
        "next_offset": next_offset,
        "filter_now": now_local if hide_expired else None,
    }


# 停用类别的卡片不参与任何侧边栏计数（前端显示层面同样被过滤，两侧一致）；
# 已删除类别（categories 无行）的遗留卡片：「全部/备忘/忽略」三个计数与列表
# 均包含（NOT IN 排除不了无行类别——这是找回/改类的唯一入口，产品语义），
# 仅类别明细不统计（get_category_counts 靠 c.name IS NOT NULL）——
# 「全部」计数 ≥ 各类之和是预期口径，勿"修复"。
_DISABLED_CAT_SQL = (
    " AND category NOT IN (SELECT name FROM categories WHERE enabled = 0)"
)


async def get_category_counts() -> list[CategoryCount]:
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT i.category as key, COUNT(*) as count, c.color as color "
        "FROM items i LEFT JOIN categories c ON c.name = i.category "
        "WHERE i.is_verified = 0 AND c.name IS NOT NULL"
        + _DISABLED_CAT_SQL
        + " GROUP BY i.category ORDER BY count DESC",
    )
    return [cast(CategoryCount, dict(row)) for row in rows]


async def get_all_category_count() -> int:
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT COUNT(*) as count FROM items WHERE is_verified = 0" + _DISABLED_CAT_SQL,
    )
    return row["count"] if row else 0


async def get_memo_count() -> int:
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT COUNT(*) as count FROM items WHERE is_verified = 1" + _DISABLED_CAT_SQL,
    )
    return row["count"] if row else 0


async def get_ignored_count() -> int:
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT COUNT(*) as count FROM items WHERE is_verified = -1" + _DISABLED_CAT_SQL,
    )
    return row["count"] if row else 0


async def update_item_verify(item_id: str, verified: int) -> bool:
    """更新卡片验证状态（memo=1 / ignored=-1 / unverify=0）；返回是否命中卡片。"""
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    async with _cursor(
        db,
        "UPDATE items SET is_verified = ?, verified_at = ? WHERE id = ?",
        (verified, now, item_id),
    ) as cursor:
        changed = cursor.rowcount > 0
    await db.commit()
    return changed


async def update_items_verify(ids: list[str], verified: int) -> int:
    """批量更新卡片验证状态（memo=1 / ignored=-1 / unverify=0）；返回受影响行数。"""
    if not ids:
        return 0
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    # 分块后是多步写：异常路径必须回滚（悬挂事务会被后续无关 commit 收尾提交）
    async with atomic_transaction(db):
        affected = await _execute_chunked(
            db,
            "UPDATE items SET is_verified = ?, verified_at = ? WHERE id IN ({placeholders})",
            ids,
            chunk_size=_SQL_VARS_CHUNK,
            extra_params=(verified, now),
            fetch=False,
        )
    return affected


async def _delete_items_cascade(
    db: aiosqlite.Connection,
    ids: list[str],
    *,
    keep_raw_messages: bool = False,
) -> int:
    """事务内无 commit 卡片级联清理助手（调用方负责包裹 atomic_transaction）。

    顺序：item_embeddings → (raw_messages + enriched_messages，同时覆盖 items.source_msg_id
    与 burst_members 全部成员) → burst_members（仅删匹配非空 item_id）→ items；
    始终保留 processed_messages，防止消息在回填窗口内被重新处理。
    """
    clean_ids = [i for i in ids if i]
    if not clean_ids:
        return 0
    await _execute_chunked(
        db,
        "DELETE FROM item_embeddings WHERE item_id IN ({placeholders})",
        clean_ids,
        chunk_size=_SQL_VARS_CHUNK,
        fetch=False,
    )
    if keep_raw_messages:
        await _execute_chunked(
            db, "UPDATE message_context_meta SET linked_item_id='' "
            "WHERE linked_item_id IN ({placeholders})", clean_ids,
            chunk_size=400, fetch=False,
        )
    else:
        for offset in range(0, len(clean_ids), 400):
            chunk = clean_ids[offset:offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            keys: set[MessageKey] = set()
            for query in (
                "SELECT source,source_msg_id FROM items WHERE id",
                "SELECT source,msg_id FROM burst_members WHERE item_id",
                "SELECT source,msg_id FROM message_context_meta WHERE linked_item_id",
            ):
                keys.update((r[0], r[1]) for r in await _fetchall(
                    db, f"{query} IN ({placeholders})", chunk))
            for table in ("raw_messages", "enriched_messages", "message_context_meta"):
                ordered_keys = sorted(keys)
                for key_offset in range(0, len(ordered_keys), 200):
                    key_chunk = ordered_keys[key_offset:key_offset + 200]
                    pairs = ",".join("(?,?)" for _ in key_chunk)
                    async with _cursor(
                        db, f"DELETE FROM {table} WHERE (source,msg_id) IN ({pairs})",
                        tuple(value for key in key_chunk for value in key),
                    ):
                        pass
    await _execute_chunked(
        db,
        "DELETE FROM burst_members WHERE item_id IN ({placeholders})",
        clean_ids,
        chunk_size=_SQL_VARS_CHUNK,
        fetch=False,
    )
    return await _execute_chunked(
        db,
        "DELETE FROM items WHERE id IN ({placeholders})",
        clean_ids,
        chunk_size=_SQL_VARS_CHUNK,
        fetch=False,
    )


async def delete_items(ids: list[str], *, keep_raw_messages: bool = False) -> int:
    """批量删除卡片：item_embeddings → (raw_messages/档案) → burst_members → items（单事务）。

    raw_messages 与 enriched_messages 先于 burst_members/items 删除（子查询依赖尚未删除的行）；
    保留 processed_messages，避免消息在回填窗口内被重新处理
    （同 purge_expired_ignored / delete_category）。
    keep_raw_messages=True 时保留原文与档案行但清理 burst_members 避免悬空 item_id。
    返回删除的卡片数。
    """
    if not ids:
        return 0
    try:
        db = await get_db()
        async with atomic_transaction(db):
            deleted = await _delete_items_cascade(
                db, ids, keep_raw_messages=keep_raw_messages
            )
        return deleted
    finally:
        bump_context_cache_epoch()


async def update_item_category(item_id: str, category: str) -> ItemRow | None:
    """手动修正卡片分类类别；返回新行，卡片不存在返回 None。

    不改 is_verified；去重缓存只存 title/source_quote（不含类别），无需同步。
    类别确实变化时写入 recat_log（人工修正样本，供模型微调导出），
    与 UPDATE 同事务；日志写入失败仅 WARNING，不影响主流程。
    """
    db = await get_db()
    old = await _fetchone(db, "SELECT * FROM items WHERE id = ?", (item_id,))
    if old is None or old["category"] == category:
        return cast(ItemRow, dict(old)) if old else None
    async with _cursor(
        db, "UPDATE items SET category = ? WHERE id = ?", (category, item_id)
    ) as cursor:
        changed = cursor.rowcount > 0
    if not changed:
        return None
    try:
        async with _cursor(
            db,
            "INSERT INTO recat_log "
            "(item_id, source, source_msg_id, category_before, category_after, content, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                item_id,
                old["source"] or "",
                old["source_msg_id"] or "",
                old["category"],
                category,
                old["source_quote"] or "",
                datetime.now(UTC).isoformat(),
            ),
        ):
            pass
    except Exception:
        # 样本记录失败不应阻断分类修正，故容错吞掉。
        # 带栈：失败原因（表缺列/约束冲突/库锁/磁盘满）决定要不要人工介入，
        # 而这里被吞掉后没有第二处日志可查，栈是唯一线索。
        logger.warning(
            "recat_log 写入失败（不影响分类修正）: item_id=%s",
            item_id,
            exc_info=True,
        )
    await db.commit()
    row = await _fetchone(db, "SELECT * FROM items WHERE id = ?", (item_id,))
    return cast(ItemRow, dict(row)) if row else None


async def get_recat_samples(limit: int = 10000) -> list[dict]:
    """读取人工分类修正样本（category_before != category_after，导出供微调）。"""
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT item_id, source, source_msg_id, category_before, category_after, "
        "content, created_at FROM recat_log "
        "WHERE category_before != category_after "
        "ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    return [dict(row) for row in rows]


async def note_filter_uncertain(
    source: str, msg_id: str, adapter_version: str = ""
) -> int:
    """筛选判定器 uncertain 计数 +1（返回累积值；连续排除终态的判定输入）。

    行不存在时插入（初始 1）。adapter_version 只在**首次建行**时落——
    同一条消息的后续 uncertain 沿用建行时的版本（计数语义 = 该条由哪代
    判定器首次判 uncertain），覆写会把多代判定器的计数混在一个版本名下，
    破坏按版本定向重放的溯源性。开关（解耦链路）关闭时调用方不进本函数；
    本函数自身不做开关判断——计数纪律（只在 ON 时递增、拨动不重置）由
    调用方与「无 reset 入口」共同保证。
    """
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT INTO filter_state (source, msg_id, uncertain_count, adapter_version, updated_at) "
        "VALUES (?, ?, 1, ?, ?) "
        "ON CONFLICT(source, msg_id) DO UPDATE SET "
        "uncertain_count = uncertain_count + 1, updated_at = excluded.updated_at",
        (source, msg_id, adapter_version, now),
    )
    await db.commit()
    row = await _fetchone(
        db,
        "SELECT uncertain_count FROM filter_state WHERE source = ? AND msg_id = ?",
        (source, msg_id),
    )
    return row["uncertain_count"] if row else 1


async def get_filter_state(
    source: str, msg_id: str
) -> dict | None:
    """读单条筛选计数（分类判定前查询「是否已达连续排除终态」）。"""
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT source, msg_id, uncertain_count, adapter_version, updated_at "
        "FROM filter_state WHERE source = ? AND msg_id = ?",
        (source, msg_id),
    )
    return dict(row) if row else None


async def clear_filter_state(source: str, msg_ids: list[str]) -> int:
    """删除指定消息的筛选计数行（判定通过正常入库后调用；返回删除行数）。

    判定翻案（uncertain 后重试通过、或重放器判定通过）即清行：计数是
    「连续 uncertain」语义，中间夹一次成功就该归零，删行等价归零且不留
    陈旧 adapter_version。
    """
    if not msg_ids:
        return 0
    db = await get_db()
    removed = await _execute_chunked(
        db,
        "DELETE FROM filter_state WHERE source = ? AND msg_id IN ({placeholders})",
        msg_ids,
        chunk_size=_SQL_VARS_CHUNK,
        extra_params=(source,),
        fetch=False,
    )
    await db.commit()
    return removed


async def count_filter_state() -> int:
    """全表计数（采集量盘点用）。"""
    db = await get_db()
    row = await _fetchone(db, "SELECT COUNT(*) AS cnt FROM filter_state")
    return row["cnt"] if row else 0


async def get_category_sample_contents(
    per_category_limit: int, window_days: int
) -> list[dict]:
    """类别分配器样本：每类近 N 天最新 limit 条 (category, title+quote)。

    只取 is_verified >= 0（与去重缓存预热同口径：忽略态不是有效分布样本）；
    「title + 空格 + quote」与嵌入文本口径一致（_embedding_text 同构，向量
    可比）。created_at DESC 即最新优先——近 M 天 Top-N 的在线估计，完整
    的窗口截断由 SQL 的时间过滤承担。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT category, title, source_quote FROM items "
        "WHERE is_verified >= 0 AND created_at >= datetime('now', ?) "
        "ORDER BY created_at DESC",
        (f"-{window_days} days",),
    )
    per_cat: dict[str, int] = {}
    out: list[dict] = []
    for row in rows:
        cat = row["category"]
        if per_cat.get(cat, 0) >= per_category_limit:
            continue
        per_cat[cat] = per_cat.get(cat, 0) + 1
        text = f"{row['title'] or ''} {row['source_quote'] or ''}".strip()
        if text:
            out.append({"category": cat, "content": text, "weight": 1})
    return out


async def get_recat_overlay_samples(window_days: int) -> list[dict]:
    """recat 纠错样本覆盖层：category_after 计入新类（weight=2）。

    content 口径与普通样本严格一致（`title + " " + source_quote`，经
    recat_log.item_id 回查 items 现行 title）：覆盖层的 weight=2 去重胜出
    依赖「同一张卡在两侧产出同一 content 字符串」——recat_log.content 只存
    quote，直接用它当键时（title 非空的卡）两侧文本不同、同源去重永不命中，
    「从原类剔除同源」退化为摆设（同一文本双锚震荡，恰是要消解的情形）。
    卡片已被删（items 无行）时跳过——无处取 title，且孤样本无锚定价值。
    「从原类剔除」不在本查询落地：合成后由分配器按 content 去重
    （recat=2 必胜出普通样本的 weight=1），等价实现且单一收口。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT r.category_after, r.content, r.item_id, "
        "i.title AS live_title, i.source_quote AS live_quote "
        "FROM recat_log r LEFT JOIN items i ON i.id = r.item_id "
        "WHERE r.category_before != r.category_after "
        "AND r.created_at >= datetime('now', ?) "
        "ORDER BY r.id DESC",
        (f"-{window_days} days",),
    )
    out: list[dict] = []
    for row in rows:
        quote = row["live_quote"] if row["live_quote"] is not None else row["content"]
        title = row["live_title"] or ""
        text = f"{title} {quote or ''}".strip()
        if text:
            out.append(
                {"category": row["category_after"], "content": text, "weight": 2}
            )
    return out


async def category_exists(name: str) -> bool:
    """启用类别存在性校验（recategorize 用：只允许改到启用类别，
    避免卡片被改入停用类别后从界面消失）。"""
    db = await get_db()
    row = await _fetchone(
        db, "SELECT 1 FROM categories WHERE name = ? AND enabled = 1", (name,)
    )
    return row is not None


# ── 会话内同话题片段合并 ──


async def get_merge_candidates(
    source: str,
    session_id: str,
    category: str,
    around_ts: int,
    window_seconds: int,
    exclude_ids: list[str],
    limit: int,
) -> list[ItemRow]:
    """合并候选：同会话同类别、未核实、msg_time 落在新卡消息时间 ± 窗口内。

    按 msg_time 升序（最早的话题头卡在前）：合并时存活卡取最早一张，
    保证同一话题始终收敛到同一张头卡。exclude_ids 排除新卡自身。
    """
    db = await get_db()
    sql = (
        "SELECT * FROM items WHERE source = ? AND session_id = ? "
        "AND category = ? AND is_verified = 0 "
        "AND msg_time BETWEEN ? AND ?"
    )
    params: list[Any] = [
        source,
        session_id,
        category,
        around_ts - window_seconds,
        around_ts + window_seconds,
    ]
    if exclude_ids:
        placeholders = ",".join("?" for _ in exclude_ids)
        sql += f" AND id NOT IN ({placeholders})"
        params.extend(exclude_ids)
    sql += " ORDER BY msg_time ASC LIMIT ?"
    params.append(limit)
    rows = await _fetchall(db, sql, tuple(params))
    return [cast(ItemRow, dict(row)) for row in rows]


async def update_item_merged(
    item_id: str,
    title: str,
    key_info: str,
    source_quote: str,
    subject: str,
    start: str,
    end: str,
    msg_time: int,
    image_urls: str,
    extra_times: str = "",
    article_url: str = "",
) -> None:
    """合并后回写存活卡的内容字段（含 content_hash 重算）。

    article_url 由调用方按「存活卡优先、缺失则继承被吸收卡」合并后传入；
    不改 is_verified/verified_at/remind_at/category/source 等元数据；
    调用方需同步维护去重内存缓存（删除被吸收卡、按新文本重加存活卡）。
    同步删除该卡的 item_embeddings：合并改写了标题/原文，旧向量语义失效，
    重启后缓存加载会按新文本重算，避免用合并前文本的向量参与余弦（语义漂移）。
    """
    db = await get_db()
    content_hash = hashlib.sha256(source_quote.encode()).hexdigest()[:16]
    async with atomic_transaction(db):
        await db.execute(
            "UPDATE items SET title = ?, key_info = ?, "
            "source_quote = ?, subject = ?, start = ?, end = ?, "
            "msg_time = ?, image_urls = ?, extra_times = ?, content_hash = ?, "
            "article_url = ? WHERE id = ?",
            (
                title,
                key_info or None,
                source_quote,
                subject or None,
                start or None,
                end or None,
                msg_time,
                image_urls,
                extra_times,
                content_hash,
                article_url or "",
                item_id,
            ),
        )
        await db.execute(
            "DELETE FROM item_embeddings WHERE item_id = ?", (item_id,)
        )


async def merge_absorbed_item(
    survive_id: str,
    absorb_id: str,
    *,
    absorb_source: str,
    absorb_msg_id: str,
    title: str,
    key_info: str,
    source_quote: str,
    subject: str,
    start: str,
    end: str,
    msg_time: int,
    image_urls: str,
    extra_times: str = "",
    article_url: str = "",
) -> None:
    """同事务完成会话吸收合并：更新存活卡、转移成员归属并删除被吸收卡。

    - 存活卡字段更新与旧 item_embeddings 删除同 update_item_merged；
    - 将 burst_members 中属于 absorb_id 的全部成员归属转移至 survive_id
      （保留各自原 burst_id 与 member_idx）；
    - 对单条被吸收卡（无既有 burst_members 行），在 burst_members 中补记
      (absorb_source, absorb_msg_id) → survive_id，使后续 RAG 对账、重启图片短路
      复核与删除存活卡级联清理均能感知被吸收原文；
    - 删除 absorb_id 的 item_embeddings 与 items，保留全部 raw_messages 与 enriched_messages。
    """
    try:
        db = await get_db()
        now = datetime.now(UTC).isoformat()
        content_hash = hashlib.sha256(source_quote.encode()).hexdigest()[:16]
        async with atomic_transaction(db):
            await db.execute(
                "UPDATE items SET title = ?, key_info = ?, "
                "source_quote = ?, subject = ?, start = ?, end = ?, "
                "msg_time = ?, image_urls = ?, extra_times = ?, content_hash = ?, "
                "article_url = ? WHERE id = ?",
                (
                    title,
                    key_info or None,
                    source_quote,
                    subject or None,
                    start or None,
                    end or None,
                    msg_time,
                    image_urls,
                    extra_times,
                    content_hash,
                    article_url or "",
                    survive_id,
                ),
            )
            await db.execute(
                "DELETE FROM item_embeddings WHERE item_id = ?", (survive_id,)
            )
            cursor = await db.execute(
                "UPDATE message_context_meta SET linked_item_id=? WHERE linked_item_id=?",
                (survive_id, absorb_id),
            )
            await cursor.close()
            await db.execute(
                "UPDATE burst_members SET item_id = ? WHERE item_id = ?",
                (survive_id, absorb_id),
            )
            if absorb_source and absorb_msg_id:
                await db.execute(
                    "INSERT INTO burst_members "
                    "(burst_id, item_id, source, msg_id, member_idx, created_at) "
                    "VALUES (?, ?, ?, ?, 0, ?) "
                    "ON CONFLICT(source, msg_id) DO UPDATE SET "
                    "item_id = excluded.item_id "
                    "WHERE burst_members.item_id = '' OR burst_members.item_id = ?",
                    (
                        absorb_msg_id,
                        survive_id,
                        absorb_source,
                        absorb_msg_id,
                        now,
                        absorb_id,
                    ),
                )
            await db.execute(
                "DELETE FROM item_embeddings WHERE item_id = ?", (absorb_id,)
            )
            await db.execute("DELETE FROM items WHERE id = ?", (absorb_id,))
    finally:
        bump_context_cache_epoch()


async def update_item_title(
    item_id: str,
    title: str,
    *,
    expected_title: str | None = None,
    expected_key_info: str | None = None,
    expected_source_quote: str | None = None,
    expected_image_urls: str | None = None,
) -> bool:
    """锁外重拟标题落地的单语句 UPDATE；返回是否命中卡片。

    调用方须持 storage_lock：与 update_item_merged 等写路径串行，并在更新
    成功后立即失效该条目的负缓存。只改 title，不碰 content_hash 或
    item_embeddings——最终 title+quote 的向量由调用方重新补嵌。

    快照条件（逐项可选）在同一语句里核对：title / key_info / source_quote /
    image_urls 必须仍等于待办时的值，且 is_verified = 0（期间被并发合并、
    忽略或核实的行不写）。中间没有比较-再更新窗口。
    """
    where = ["id = ?", "is_verified = 0"]
    params: list[Any] = [title, item_id]
    if expected_title is not None:
        where.append("title = ?")
        params.append(expected_title)
    if expected_key_info is not None:
        where.append("COALESCE(key_info, '') = ?")
        params.append(expected_key_info)
    if expected_source_quote is not None:
        where.append("source_quote = ?")
        params.append(expected_source_quote)
    if expected_image_urls is not None:
        where.append("COALESCE(image_urls, '') = ?")
        params.append(expected_image_urls)
    sql = f"UPDATE items SET title = ? WHERE {' AND '.join(where)}"
    db = await get_db()
    async with _cursor(db, sql, params) as cursor:
        changed = cursor.rowcount > 0
    await db.commit()
    return changed


async def get_item_title_snapshot(
    item_id: str,
) -> tuple[str, str, str, str, int] | None:
    """重拟标题所依赖的整行快照：title、key_info、source_quote、image_urls、is_verified。"""
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT title, COALESCE(key_info, '') AS key_info, source_quote, "
        "COALESCE(image_urls, '') AS image_urls, is_verified "
        "FROM items WHERE id = ?",
        (item_id,),
    )
    if row is None:
        return None
    return (
        row["title"],
        row["key_info"],
        row["source_quote"],
        row["image_urls"],
        row["is_verified"],
    )


# ── 提醒 / 日历 / 主体时间线 ──


async def set_item_reminder(item_id: str, remind_at: str | None) -> bool:
    """设置/清除卡片提醒时间（None=清除）；返回是否命中卡片。

    返回命中与否供前端"先清后通知"竞态判定：多标签页同时到点时，
    只有一个标签页的清除调用命中并负责通知。清除分支限定
    `remind_at IS NOT NULL`——对无提醒卡片清除必须返回 False，
    否则 rowcount 恒真，多标签页互斥判据失效（重复通知）。
    """
    db = await get_db()
    if remind_at is None:
        async with _cursor(
            db,
            "UPDATE items SET remind_at = NULL WHERE id = ? AND remind_at IS NOT NULL",
            (item_id,),
        ) as cursor:
            changed = cursor.rowcount > 0
    else:
        async with _cursor(
            db, "UPDATE items SET remind_at = ? WHERE id = ?", (remind_at, item_id)
        ) as cursor:
            changed = cursor.rowcount > 0
    await db.commit()
    return changed


async def get_due_reminders(now_local: str) -> list[ReminderRow]:
    """到期提醒查询：remind_at 不晚于 now_local 的卡片（排除已忽略）。

    now_local 为本地墙钟 "YYYY-MM-DD HH:MM"（remind_at 同为 naive 本地时间，
    字符串比较即时间序）。排除 is_verified=-1：忽略即放弃提醒但保留数据，
    撤销忽略（is_verified=0/1）后该卡片重新进入结果。此处不清除 remind_at
    ——清除由前端"先清后通知"竞态经 POST /reminder 完成，多标签页只有抢到
    清除权的一方负责通知。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        """SELECT id, title, category, remind_at FROM items
           WHERE remind_at IS NOT NULL
             AND remind_at <= ?
             AND is_verified >= 0
           ORDER BY remind_at""",
        (now_local,),
    )
    return [cast(ReminderRow, dict(row)) for row in rows]


async def get_item_by_id(item_id: str) -> ItemRow | None:
    """按 id 读取单条卡片完整行（供同批合并存活卡重读最新快照）。"""
    if not item_id:
        return None
    db = await get_db()
    row = await _fetchone(db, "SELECT * FROM items WHERE id = ?", (item_id,))
    return cast(ItemRow, dict(row)) if row is not None else None


async def get_items_verified_flags(item_ids: list[str]) -> dict[str, int]:
    """批量读取卡片人工核验状态：id → is_verified（缺失 id 得 0）。

    提醒路由据此分流「查看」跳转目标（备忘录卡进备忘录视图）；独立成
    db 助手以遵守游标纪律（_fetchall），避免调用方手写裸游标。
    """
    if not item_ids:
        return {}
    db = await get_db()
    rows = await _execute_chunked(
        db,
        "SELECT id, is_verified FROM items WHERE id IN ({placeholders})",
        item_ids,
        chunk_size=_SQL_VARS_CHUNK,
    )
    return {row["id"]: row["is_verified"] for row in rows}


async def get_items_by_subject(subject: str, limit: int, offset: int) -> list[ItemRow]:
    """主体时间线：跨类别查询该主体的全部历史卡片（排除已忽略）。

    subject 入库前已归一化（NFKC/小写/空白折叠），查询词同步归一化后
    精确匹配，兼容跨写法聚合。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        """SELECT * FROM items
           WHERE subject = ? AND is_verified >= 0
           ORDER BY msg_time DESC LIMIT ? OFFSET ?""",
        (normalize_subject(subject), limit, offset),
    )
    return [cast(ItemRow, dict(row)) for row in rows]


async def get_subject_count(subject: str) -> int:
    """主体时间线总数（排除已忽略），subject 查询词归一化后匹配。"""
    db = await get_db()
    row = await _fetchone(
        db,
        "SELECT COUNT(*) as cnt FROM items WHERE subject = ? AND is_verified >= 0",
        (normalize_subject(subject),),
    )
    return row["cnt"] if row else 0


async def purge_expired_ignored(expiry_hours: int) -> int:
    """删除被忽略超过 expiry_hours 的条目（items 及对应 raw_messages/档案）。

    保留 processed_messages：避免同一条消息在回填窗口内被重新处理、重新入库。
    先删 raw_messages 与档案（子查询依赖 items 中尚未删除的行），再删 items。
    注：verified_at 为 NULL 的旧行（迁移前入库）不匹配任何比较，不会被清理。
    """
    try:
        db = await get_db()
        cutoff = (datetime.now(UTC) - timedelta(hours=expiry_hours)).isoformat()
        async with atomic_transaction(db):
            # 将被删除的 ids 先于 DELETE 取出（行删后按同条件查不回来）：
            # 取 id 与删除同事务，删除失败整体回滚、事件也不会发出（发布点在
            # 事务提交之后），无「事件报了已删、库里还在」的窗口。
            doomed = [
                row["id"]
                for row in await _fetchall(
                    db,
                    "SELECT id FROM items WHERE is_verified = -1 AND verified_at <= ?",
                    (cutoff,),
                )
            ]
            purged = await _delete_items_cascade(db, doomed, keep_raw_messages=False)
        # 事务提交、行确实删除后才发事件；无将删行时不发（与路由删除口径
        # 一致：无删除发生的事件只会让订阅方白跑一轮对账；purged 与 doomed
        # 同源同事务，一个判断即可）。发布在事务外，事件处理器不延长事务窗口。
        # 注意：当前唯一生产调用点在 main 启动序列（先于插件装配，此刻 dedup
        # 插件尚未订阅、负缓存也为空），事件实际为「未来运行期调用本函数」的
        # 失效通路预留；purge 是 main 直调 db 的路径、历史不发删除事件——忽略
        # 态条目清理后去重负缓存仍记着其 DIFFERENT 对子，属失效盲区，故补发。
        if doomed:
            from briefdesk.events import EVENT_ITEMS_PURGED, event_bus

            await event_bus.publish(EVENT_ITEMS_PURGED, doomed)
        return purged
    finally:
        bump_context_cache_epoch()


# ── Processed Messages ──


_SQL_VARS_CHUNK = 900  # IN 分块占位符预算，远低于 SQLite 变量上限（32766）


async def are_messages_processed(source: str, msg_ids: list[str]) -> set[str]:
    """批量查询已处理消息；按 900 条分块，防超 SQLite 变量上限整批崩。"""
    if not msg_ids:
        return set()
    db = await get_db()
    rows = await _execute_chunked(
        db,
        "SELECT msg_id FROM processed_messages WHERE source = ? AND msg_id IN ({placeholders})",
        msg_ids,
        chunk_size=_SQL_VARS_CHUNK,
        extra_params=(source,),
    )
    return {row["msg_id"] for row in rows}


async def mark_message_processed(
    source: str, msg_id: str, content: str, *,
    context_meta: Mapping[MessageKey, MessageContextMeta] | None = None,
) -> None:
    """标记与富化正文档案必须同进同退，只提交一次。

    两条语句不同事务会留下「标记为已处理但没有档案」的消息，索引重建时
    只能退回 OCR 前的原文，处理时的 OCR 文本永久丢失。
    """
    db = await get_db()
    async with atomic_transaction(db):
        await _mark_message_processed(db, source, msg_id, content)
        await _write_context_meta(db, context_meta, [(source, msg_id)])


async def _mark_message_processed(
    db: aiosqlite.Connection, source: str, msg_id: str, content: str,
) -> None:
    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT OR IGNORE INTO processed_messages (source, msg_id, processed_at) VALUES (?, ?, ?)",
        (source, msg_id, now),
    )
    await db.execute(
        "INSERT OR IGNORE INTO enriched_messages (source, msg_id, content, created_at) "
        "VALUES (?, ?, ?, ?)",
        (source, msg_id, content, now),
    )


async def mark_messages_processed(
    rows: list[tuple[str, str, str]],
    *,
    burst_groups: list[tuple[str, str, list[tuple[str, str]]]] | None = None,
    context_meta: Mapping[MessageKey, MessageContextMeta] | None = None,
) -> None:
    """批量标记已处理并保存富化正文档案（闲聊跳过路径），入参
    [(source, msg_id, content)]。两次 executemany 同事务、单次 commit，
    失败或取消时标记与档案一起回滚，避免已处理消息在索引重建时丢失 OCR 文本。

    可选 `burst_groups` 为 `[(burst_id, item_id, [(source, msg_id), ...])]`，
    多成员组（成员数 > 1）在同事务内写入 `burst_members`（INSERT OR IGNORE 不可抢占）。

    逐条 commit 在大回填时每条一次 fsync（Windows NTFS 单次 5-20ms，数千
    条串行拉长存储锁窗口、阻塞实时批）；INSERT OR IGNORE 幂等，与逐条
    语义一致（同 bulk_upsert_contacts 的优化动机）。
    """
    if not rows and not burst_groups:
        return
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    async with atomic_transaction(db):
        if rows:
            cursor = await db.executemany(
                "INSERT OR IGNORE INTO processed_messages (source, msg_id, processed_at) VALUES (?, ?, ?)",
                [(source, msg_id, now) for source, msg_id, _content in rows],
            )
            await cursor.close()
            cursor = await db.executemany(
                "INSERT OR IGNORE INTO enriched_messages (source, msg_id, content, created_at) "
                "VALUES (?, ?, ?, ?)",
                [(source, msg_id, content, now) for source, msg_id, content in rows],
            )
            await cursor.close()
        if burst_groups:
            bm_rows = [
                (burst_id, item_id, src, mid, idx, now)
                for burst_id, item_id, members in burst_groups
                if len(members) > 1
                for idx, (src, mid) in enumerate(members)
            ]
            if bm_rows:
                cursor = await db.executemany(
                    "INSERT OR IGNORE INTO burst_members "
                    "(burst_id, item_id, source, msg_id, member_idx, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    bm_rows,
                )
                await cursor.close()


        await _write_context_meta(db, context_meta, [(s, mid) for s, mid, _ in rows])


async def _write_context_meta(
    db: aiosqlite.Connection, meta: Mapping[MessageKey, MessageContextMeta] | None,
    terminal_keys: Sequence[MessageKey], *, linked_item_id: str = "",
    now: int | None = None,
) -> None:
    if not meta:
        return
    timestamp = int(datetime.now(UTC).timestamp()) if now is None else now
    rows = [
        (m.source, m.msg_id, m.session_id, m.reply_to_msg_id,
         json.dumps(m.mentions, ensure_ascii=False, separators=(",", ":")),
         m.burst_id, linked_item_id, timestamp)
        for key in dict.fromkeys(terminal_keys) if (m := meta.get(key)) is not None
    ]
    if rows:
        cursor = await db.executemany(
            "INSERT INTO message_context_meta "
            "(source,msg_id,session_id,reply_to_msg_id,mentions_json,burst_id,linked_item_id,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source,msg_id) DO UPDATE SET "
            "session_id=excluded.session_id, reply_to_msg_id=excluded.reply_to_msg_id, "
            "mentions_json=excluded.mentions_json, burst_id=excluded.burst_id, "
            "linked_item_id=CASE WHEN message_context_meta.linked_item_id != '' "
            "THEN message_context_meta.linked_item_id ELSE excluded.linked_item_id END, "
            "updated_at=excluded.updated_at", rows,
        )
        await cursor.close()


async def upsert_context_stats(
    db: aiosqlite.Connection, rows: list[tuple],
) -> None:
    if not rows:
        return
    async with atomic_transaction(db):
        cursor = await db.executemany(
            "INSERT INTO session_context_stats "
            "(source,session_id,msg_per_hour,avg_len,burst_rate,card_rate,merge_rate,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(source,session_id) DO UPDATE SET "
            "msg_per_hour=excluded.msg_per_hour,avg_len=excluded.avg_len,"
            "burst_rate=excluded.burst_rate,card_rate=excluded.card_rate,"
            "merge_rate=excluded.merge_rate,updated_at=excluded.updated_at "
            "WHERE excluded.updated_at >= session_context_stats.updated_at", rows,
        )
        await cursor.close()


async def load_context_seed(
    db: aiosqlite.Connection, source: str, session_id: str, anchor: int,
) -> tuple[int, list[aiosqlite.Row]]:
    row = await _fetchone(db,
        "SELECT updated_at FROM session_context_stats WHERE source=? AND session_id=?",
        (source, session_id))
    anchor = max(anchor, int(row[0]) if row else 0)
    rows = await _fetchall(db,
        "SELECT r.*,COALESCE(e.content,r.content) AS context_content, "
        "e.msg_id IS NOT NULL AS has_enriched FROM raw_messages r "
        "LEFT JOIN enriched_messages e ON e.source=r.source AND e.msg_id=r.msg_id "
        "WHERE r.source=? AND r.session_id=? AND r.timestamp>? AND r.timestamp<=? "
        "ORDER BY r.timestamp DESC,r.msg_id DESC LIMIT 2000",
        (source, session_id, anchor - 1830, anchor))
    return anchor, rows


async def load_committed_context(
    db: aiosqlite.Connection, source: str, session_id: str,
) -> list[aiosqlite.Row]:
    # 冷热路径共用最近 64 条容量；批最大时间截窗会漏掉早期锚点的合法候选。
    # 方向与时间资格全部留给 recall 的逐锚点过滤。
    return await _fetchall(db,
        "SELECT r.*,COALESCE(e.content,r.content) AS context_content,"
        "COALESCE(m.reply_to_msg_id,'') AS reply_to_msg_id,"
        "COALESCE(m.burst_id,'') AS burst_id,COALESCE(m.linked_item_id,'') AS linked_item_id "
        "FROM raw_messages r JOIN processed_messages p ON p.source=r.source AND p.msg_id=r.msg_id "
        "LEFT JOIN enriched_messages e ON e.source=r.source AND e.msg_id=r.msg_id "
        "LEFT JOIN message_context_meta m ON m.source=r.source AND m.msg_id=r.msg_id "
        "WHERE r.source=? AND r.session_id=? AND r.timestamp>0 "
        "ORDER BY r.timestamp DESC,r.msg_id DESC LIMIT 64",
        (source, session_id))


async def load_context_head_candidates(
    db: aiosqlite.Connection, source: str, session_id: str,
) -> list[aiosqlite.Row]:
    # 先读轻量活动事实，逐锚点限容后再读取正文和向量。
    return await _fetchall(db,
        "WITH activity AS (SELECT m.linked_item_id,MAX(r.timestamp) AS last_time "
        "FROM message_context_meta m JOIN raw_messages r "
        "ON r.source=m.source AND r.msg_id=m.msg_id "
        "JOIN processed_messages p ON p.source=r.source AND p.msg_id=r.msg_id "
        "WHERE m.source=? AND m.session_id=? AND m.linked_item_id!='' GROUP BY m.linked_item_id) "
        "SELECT i.id,i.source_msg_id,MAX(COALESCE(i.msg_time,0),COALESCE(a.last_time,0)) AS active_time "
        "FROM items i LEFT JOIN activity a ON a.linked_item_id=i.id "
        "WHERE i.source=? AND i.session_id=? AND i.is_verified=0 AND i.remind_at IS NULL",
        (source, session_id, source, session_id))


async def load_context_heads(
    db: aiosqlite.Connection, source: str, session_id: str, head_ids: list[str],
) -> tuple[list[aiosqlite.Row], list[aiosqlite.Row]]:
    heads = await _execute_chunked(db,
        "SELECT i.*,r.sender_id AS raw_sender_id,r.sender_name AS raw_sender_name,"
        "r.msg_id AS raw_head_id, x.model AS vector_model,x.embedding AS vector_json "
        "FROM items i LEFT JOIN raw_messages r "
        "ON r.source=i.source AND r.session_id=i.session_id AND r.msg_id=i.source_msg_id "
        "LEFT JOIN item_embeddings x ON x.item_id=i.id "
        "WHERE i.source=? AND i.session_id=? AND i.id IN ({placeholders})",
        head_ids, chunk_size=_SQL_VARS_CHUNK, extra_params=(source, session_id))
    links = await _execute_chunked(db,
        "SELECT m.msg_id,m.linked_item_id FROM message_context_meta m "
        "JOIN processed_messages p ON p.source=m.source AND p.msg_id=m.msg_id "
        "WHERE m.source=? AND m.session_id=? AND m.linked_item_id IN ({placeholders})",
        head_ids, chunk_size=_SQL_VARS_CHUNK, extra_params=(source, session_id))
    return heads, links


async def context_embedding_dimensions(db: aiosqlite.Connection, model: str) -> set[int]:
    rows = await _fetchall(db,
        "SELECT DISTINCT json_array_length(embedding) AS dim FROM item_embeddings "
        "WHERE model=? AND json_valid(embedding)", (model,))
    return {int(r[0]) for r in rows if r[0] is not None}


# ── 会话水位（增量轮询）──


async def get_session_last_polls(
    source: str, session_ids: list[str]
) -> dict[str, int | None]:
    """批量读取会话水位（sessions.last_poll_ts，秒级时间戳；NULL = 待回填）。"""
    if not session_ids:
        return {}
    db = await get_db()
    rows = await _execute_chunked(
        db,
        "SELECT session_id, last_poll_ts FROM sessions "
        "WHERE source = ? AND session_id IN ({placeholders})",
        session_ids,
        chunk_size=_SQL_VARS_CHUNK,
        extra_params=(source,),
    )
    return {row["session_id"]: row["last_poll_ts"] for row in rows}


async def update_session_last_polls(source: str, rows: list[tuple[str, int]]) -> None:
    """批量写入会话水位（一轮 poll 成功处理后统一推进，保持 at-least-once）。"""
    if not rows:
        return
    db = await get_db()
    cursor = await db.executemany(
        "UPDATE sessions SET last_poll_ts = ? WHERE source = ? AND session_id = ?",
        [(ts, source, session_id) for session_id, ts in rows],
    )
    await cursor.close()
    await db.commit()


async def get_oldest_unprocessed_by_session(source: str) -> dict[str, int]:
    """各会话最早一条已落 raw_messages 但未标记 processed 的消息时间戳。

    即分类失败待回填消息按会话分组的最早时间；无未处理消息的会话不出现在
    结果中。增量轮询按会话用它钉窗口下界：仅"有未处理消息"的会话以其
    最久远未处理消息为下界，其余会话水位不受影响（调用方只取启用会话）。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        """
        SELECT r.session_id, MIN(r.timestamp) AS ts
        FROM raw_messages r
        LEFT JOIN processed_messages p
          ON p.source = r.source AND p.msg_id = r.msg_id
        WHERE r.source = ? AND p.msg_id IS NULL
        GROUP BY r.session_id
        """,
        (source,),
    )
    return {row["session_id"]: int(row["ts"]) for row in rows}


# ── Sessions ──


# 单行与批量共用的会话 UPSERT：enabled/last_poll_ts 不在 DO UPDATE 更新列中，
# 保留用户启用状态与会话水位（语义锚点见 tests/test_db.py 的会话 UPSERT 用例）
_SESSIONS_UPSERT_SQL = (
    "INSERT INTO sessions "
    "(source, session_id, name, is_group, is_official, enabled, last_seen, last_active) "
    "VALUES (?, ?, ?, ?, ?, 0, ?, ?) "
    "ON CONFLICT(source, session_id) DO UPDATE SET "
    "name = excluded.name, is_group = excluded.is_group, "
    "is_official = excluded.is_official, last_seen = excluded.last_seen, "
    "last_active = excluded.last_active"
)


async def upsert_session(
    source: str,
    session_id: str,
    name: str,
    is_group: bool,
    is_official: bool = False,
    last_active_at: int | None = None,
) -> None:
    """写入/更新会话（单语句 UPSERT，原子）。

    旧实现为 SELECT 判存在 + INSERT/UPDATE 两步，多源并发刷新同一会话时
    存在读-改-写竞态（可能触发主键冲突）。enabled/last_poll_ts 不在
    DO UPDATE 更新列中，保留用户启用状态与会话水位（与旧语义一致）。
    """
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    await db.execute(
        _SESSIONS_UPSERT_SQL,
        (
            source,
            session_id,
            name,
            1 if is_group else 0,
            1 if is_official else 0,
            now,
            last_active_at,
        ),
    )
    await db.commit()


async def bulk_upsert_sessions(
    rows: list[tuple[str, str, str, bool, bool, int | None]],
) -> None:
    """批量写入/更新会话（executemany 单事务），行参数同 upsert_session。

    语义与逐行 upsert_session 完全一致（enabled/last_poll_ts 保留）；
    last_seen 整批共用同一时刻（即本轮刷新时刻）。executemany + 单次
    commit 把 N 次 fsync 压成 1 次（同 bulk_upsert_contacts 的优化动机）
    ——调用方在 storage_lock 内逐行 commit 会拉长全应用写路径的锁窗口。
    """
    if not rows:
        return
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    params = [
        (
            source,
            session_id,
            name,
            1 if is_group else 0,
            1 if is_official else 0,
            now,
            last_active_at,
        )
        for source, session_id, name, is_group, is_official, last_active_at in rows
    ]
    cursor = await db.executemany(_SESSIONS_UPSERT_SQL, params)
    await cursor.close()
    await db.commit()


async def get_all_sessions() -> list[SessionRow]:
    db = await get_db()
    rows = await _fetchall(db, "SELECT * FROM sessions ORDER BY name")
    return [cast(SessionRow, dict(row)) for row in rows]


async def get_enabled_sessions(source: str) -> list[SessionRow]:
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT * FROM sessions WHERE source = ? AND enabled = 1 ORDER BY name",
        (source,),
    )
    return [cast(SessionRow, dict(row)) for row in rows]


async def toggle_session(source: str, session_id: str) -> SessionRow | None:
    db = await get_db()
    async with atomic_transaction(db):
        await db.execute(
            "UPDATE sessions SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END "
            "WHERE source = ? AND session_id = ?",
            (source, session_id),
        )
        row = await _fetchone(
            db,
            "SELECT * FROM sessions WHERE source = ? AND session_id = ?",
            (source, session_id),
        )
        if row and row["enabled"] == 1:
            # 启用即回填：清空会话水位（NULL = 待回填），下次 poll 按
            # BACKFILL_HOURS 窗口回填一次，之后转入增量轮询。
            await db.execute(
                "UPDATE sessions SET last_poll_ts = NULL "
                "WHERE source = ? AND session_id = ?",
                (source, session_id),
            )
    return cast(SessionRow, dict(row)) if row else None


# ── Categories ──


async def get_categories() -> list[CategoryDetail]:
    """全部分类类别（含各类别下 items 卡片数），按 id 排序。"""
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT c.*, (SELECT COUNT(*) FROM items i WHERE i.category = c.name) AS item_count "
        "FROM categories c ORDER BY c.id",
    )
    return [cast(CategoryDetail, dict(row)) for row in rows]


async def get_enabled_categories() -> list[CategoryRow]:
    """启用的分类类别（AI 分类构建 system prompt 用）。"""
    db = await get_db()
    rows = await _fetchall(
        db, "SELECT * FROM categories WHERE enabled = 1 ORDER BY id"
    )
    return [cast(CategoryRow, dict(row)) for row in rows]


async def get_enabled_category_colors() -> list[CategoryColor]:
    """启用类别的 name/color（/api/items 的 allCategories 携带，前端据此
    判定类别存在性并给卡片着色）。与计数无关，含 0 卡片类别。"""
    db = await get_db()
    rows = await _fetchall(
        db, "SELECT name, color FROM categories WHERE enabled = 1 ORDER BY id"
    )
    return [cast(CategoryColor, dict(row)) for row in rows]


async def get_disabled_category_names() -> list[str]:
    """停用的类别名（列表查询由后端统一排除，接口仍保留该字段供客户端参考）。"""
    db = await get_db()
    rows = await _fetchall(
        db, "SELECT name FROM categories WHERE enabled = 0 ORDER BY id"
    )
    return [row["name"] for row in rows]


async def insert_category(
    name: str, prompt: str, color: str, enabled: int = 1
) -> CategoryRow:
    """新增分类类别；重名抛 aiosqlite.IntegrityError（由 server 转 409）。"""
    db = await get_db()
    now = datetime.now(UTC).isoformat()
    async with _cursor(
        db,
        "INSERT INTO categories (name, prompt, color, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (name, prompt, color, enabled, now),
    ) as cursor:
        cat_id = cursor.lastrowid
    await db.commit()
    if cat_id is None:
        raise RuntimeError("Failed to get inserted category id")
    row = await _get_category(db, cat_id)
    if row is None:
        raise RuntimeError(f"Category {cat_id} missing after insert")
    return row


async def update_category(
    cat_id: int,
    name: str | None = None,
    prompt: str | None = None,
    color: str | None = None,
) -> CategoryRow | None:
    """更新类别名称/描述/颜色；返回新行，不存在返回 None。

    改名时同一事务内同步 items.category（旧名→新名），避免侧边栏聚合分裂。
    重名抛 aiosqlite.IntegrityError（由 server 转 409）。
    """
    db = await get_db()
    row = await _fetchone(
        db, "SELECT * FROM categories WHERE id = ?", (cat_id,)
    )
    if not row:
        return None
    old_name = row["name"]
    async with atomic_transaction(db):
        if name is not None:
            await db.execute("UPDATE categories SET name = ? WHERE id = ?", (name, cat_id))
            if name != old_name:
                await db.execute(
                    "UPDATE items SET category = ? WHERE category = ?",
                    (name, old_name),
                )
        if prompt is not None:
            await db.execute(
                "UPDATE categories SET prompt = ? WHERE id = ?", (prompt, cat_id)
            )
        if color is not None:
            await db.execute(
                "UPDATE categories SET color = ? WHERE id = ?", (color, cat_id)
            )
    return await _get_category(db, cat_id)


async def toggle_category(cat_id: int) -> CategoryRow | None:
    """翻转类别启用状态；返回新行，不存在返回 None。"""
    db = await get_db()
    async with _cursor(
        db,
        "UPDATE categories SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END "
        "WHERE id = ?",
        (cat_id,),
    ):
        pass
    await db.commit()
    return await _get_category(db, cat_id)


async def delete_category(
    cat_id: int, purge_items: bool
) -> tuple[CategoryRow | None, list[str]]:
    """删除类别；返回 (被删行, 级联删除的 item_id 列表)。

    purge_items=True 时级联删除该类别全部卡片：顺序为 item_embeddings →
    raw_messages → enriched_messages → items → categories（无外键表须显式删；
    raw 先于 items，因子查询依赖 items 中尚未删除的行）。不动
    processed_messages，避免消息在回填窗口内被重新处理（同 purge_expired_ignored）。
    """
    try:
        db = await get_db()
        row = await _fetchone(
            db, "SELECT * FROM categories WHERE id = ?", (cat_id,)
        )
        if not row:
            return None, []
        deleted_ids: list[str] = []
        async with atomic_transaction(db):
            if purge_items:
                rows = await _fetchall(
                    db, "SELECT id FROM items WHERE category = ?", (row["name"],)
                )
                deleted_ids = [r["id"] for r in rows]
                if deleted_ids:
                    await _delete_items_cascade(
                        db, deleted_ids, keep_raw_messages=False
                    )
            await db.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
        return cast(CategoryRow, dict(row)), deleted_ids
    finally:
        if purge_items:
            bump_context_cache_epoch()


async def _get_category(db: aiosqlite.Connection, cat_id: int) -> CategoryRow | None:
    """按 id 读取类别行（写操作后回读返回用）。"""
    row = await _fetchone(db, "SELECT * FROM categories WHERE id = ?", (cat_id,))
    return cast(CategoryRow, dict(row)) if row else None


# ── Contacts ──


async def bulk_upsert_contacts(rows: list[tuple[str, str, str]]) -> None:
    """批量 upsert contacts（单事务），入参 [(source, sender_id, display_name)]。

    曾是逐条 upsert + 逐条 commit，每行一次 fsync；实测 qqflow 的 2.4w
    联系人要 ~18s，占满整轮轮询耗时。executemany + 单次 commit 把 N 次
    fsync 压成 1 次。
    """
    if not rows:
        return
    db = await get_db()
    cursor = await db.executemany(
        "INSERT OR REPLACE INTO contacts (source, sender_id, display_name) VALUES (?, ?, ?)",
        rows,
    )
    await cursor.close()
    await db.commit()


# ── Raw Messages ──


# raw_messages 分块写入的块大小：executemany 按行绑定（每次执行 9 个参数，
# 不拼接单条大 SQL），本就不受 SQLite 32766 变量上限约束；500 仅控制单次
# executemany 调用的参数列表内存，无正确性含义
_RAW_INSERT_CHUNK = 500


async def bulk_insert_raw_messages(messages: list[RawMsgInput]) -> None:
    """批量写入 raw_messages（单事务）；INSERT OR IGNORE 幂等。

    分块 executemany 落库（每行独立绑定参数，非单条 SQL 拼接），块大小
    仅控制单次调用的参数列表内存。
    """
    if not messages:
        return
    db = await get_db()
    async with atomic_transaction(db):
        for start in range(0, len(messages), _RAW_INSERT_CHUNK):
            chunk = messages[start : start + _RAW_INSERT_CHUNK]
            params: list[Any] = []
            for m in chunk:
                params.extend(
                    [
                        m["source"],
                        m["msg_id"],
                        m["session_id"],
                        m["group_name"],
                        m["sender_id"],
                        m["sender_name"],
                        m["content"],
                        m["timestamp"],
                        m.get("article_url", ""),
                    ]
                )
            cursor = await db.executemany(
                "INSERT OR IGNORE INTO raw_messages "
                "(source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp, article_url) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [params[i : i + 9] for i in range(0, len(params), 9)],
            )
            await cursor.close()


_OCR_MARKER_LINE_RE = re.compile(r"^\[(?:OCR|图片 \d+ OCR 结果)\]$")

# 图片 raw 占位符：覆盖单图 [图片]/[image] 与多段纯图拼接 [图片][图片]（不放宽到非图附件）。
_IMAGE_PLACEHOLDER_RE = re.compile(r"^(?:\s*\[(?:图片|image)\])+\s*$")


def _strip_ocr_markers(text: str) -> str:
    lines = [ln.strip() for ln in text.split("\n")]
    meaningful = [ln for ln in lines if ln and not _OCR_MARKER_LINE_RE.match(ln)]
    return "\n".join(meaningful) if meaningful else text


def _context_content(
    content: str, enriched_content: str, source_quote: str = ""
) -> str:
    """上下文展示用内容：图片占位消息优先回填单条 enriched_messages OCR，缺失时回退 items.source_quote。

    OCR 消息的富化正文形如 "[OCR]\\n[图片 1 OCR 结果]\\n正文…"，回填并剥掉标记行，
    使连发聚合中的非头图片消息（无独立 items.source_msg_id）也能展示单条真实 OCR 文本。
    """
    if not _IMAGE_PLACEHOLDER_RE.match(content.strip()):
        return content
    if enriched_content and not _IMAGE_PLACEHOLDER_RE.match(enriched_content.strip()):
        return _strip_ocr_markers(enriched_content)
    if source_quote and not _IMAGE_PLACEHOLDER_RE.match(source_quote.strip()):
        return _strip_ocr_markers(source_quote)
    return content


async def get_context_messages(
    source: str, session_id: str, around_time: int, target_msg_id: str = ""
) -> list[ContextMsg]:
    """窗口内上下文消息；target_msg_id 提供时保证目标消息必达。

    高活跃会话里 ±1h 窗口的消息可能远超 30 条，旧的「窗口内最早 30 条」
    会把目标消息（卡片 msg_time 常在窗口中部）截掉，前端据此高亮落空。
    改为以 around_time 为锚点的双向取数：锚点前最近 15 条 + 锚点起（含
    目标消息）最近 15 条，列表稳定 ≤30 条且目标必然入选；target_msg_id
    另作兜底，锚点与消息时间戳偶发不一致时按 msg_id 补回目标行。
    """
    db = await get_db()
    since = around_time - 3600
    until = around_time + 3600
    select = """SELECT COALESCE(
                 CASE WHEN s.is_group = 1
                       AND r.sender_name <> ''
                       AND r.sender_name <> r.sender_id
                      THEN r.sender_name END,
                 c.display_name,
                 r.sender_name,
                 r.sender_id
               ) as sender,
               r.content, r.timestamp as time, r.msg_id, r.article_url,
               e.content as enriched_content,
               i.source_quote
           FROM raw_messages r
           LEFT JOIN contacts c ON r.source = c.source AND r.sender_id = c.sender_id
           LEFT JOIN sessions s ON r.source = s.source AND r.session_id = s.session_id
           LEFT JOIN enriched_messages e ON e.source = r.source AND e.msg_id = r.msg_id
           LEFT JOIN items i ON i.source = r.source AND i.source_msg_id = r.msg_id
           WHERE r.source = ? AND r.session_id = ? AND r.timestamp BETWEEN ? AND ?"""
    before_rows = [
        dict(r)
        for r in await _fetchall(
            db,
            select + " AND r.timestamp < ? ORDER BY r.timestamp DESC LIMIT 15",
            (source, session_id, since, until, around_time),
        )
    ]
    after_rows = [
        dict(r)
        for r in await _fetchall(
            db,
            select + " AND r.timestamp >= ? ORDER BY r.timestamp ASC LIMIT 15",
            (source, session_id, since, until, around_time),
        )
    ]
    # 前半段倒序取最近 15 条，合并前反转回时间升序；目标消息（timestamp == 锚点）
    # 位于后半段首部，必然入选
    rows = before_rows[::-1] + after_rows
    if target_msg_id and not any(r["msg_id"] == target_msg_id for r in rows):
        target = await _fetchone(
            db,
            select + " AND r.msg_id = ?",
            (source, session_id, since, until, target_msg_id),
        )
        if target is not None:
            rows.append(dict(target))
            # 兜底补入后超限：丢弃离锚点最远的一条非目标消息（并列丢较晚者），
            # 保持 ≤30 且不丢刚补回的目标行
            if len(rows) > 30:
                farthest = max(
                    (r for r in rows if r["msg_id"] != target_msg_id),
                    key=lambda r: (abs(r["time"] - around_time), r["time"]),
                )
                rows.remove(farthest)
            rows.sort(key=lambda r: r["time"])
    out: list[ContextMsg] = []
    for d in rows:
        d["content"] = _context_content(
            d["content"],
            d.get("enriched_content") or "",
            d.get("source_quote") or "",
        )
        d.pop("enriched_content", None)
        d.pop("source_quote", None)
        out.append(cast(ContextMsg, d))
    return out


# ── Dedup helpers ──


async def merge_source_group(item_id: str, new_group: str) -> None:
    """把消息来源群名并入存活卡的 source_group（逗号分隔、精确匹配去重）。

    精确去重而非子串匹配：群名互为子串（如"我们四个" vs "我们四个2"、
    "篮球社" vs "篮球社团招新群"）时不再误判"已包含"而丢失来源记录。
    """
    db = await get_db()
    row = await _fetchone(
        db, "SELECT source_group FROM items WHERE id = ?", (item_id,)
    )
    if not row:
        return
    existing = row["source_group"] or ""
    groups = [g.strip() for g in existing.split(",") if g.strip()]
    # 空串防御：私有会话 group_name 可能为空，尾随空段虽会在下次拆分时自愈，
    # 但写库侧不应制造脏数据
    if new_group and new_group not in groups:
        groups.append(new_group)
        merged = ", ".join(groups)
        async with _cursor(
            db,
            "UPDATE items SET source_group = ? WHERE id = ?", (merged, item_id)
        ):
            pass
        await db.commit()


def _is_missing_burst_table_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "no such table" in msg and "burst_members" in msg


async def _load_item_member_msg_ids(
    db: aiosqlite.Connection,
    item_ids: Sequence[str],
    head_map: Mapping[str, str] | None = None,
) -> dict[str, tuple[str, ...]]:
    """按卡片 ID 批量读取底层全部原始 msg_id（items.source_msg_id + burst_members）。"""
    unique_ids = list(dict.fromkeys(str(i) for i in item_ids if i))
    if not unique_ids:
        return {}
    members: dict[str, list[str]] = {iid: [] for iid in unique_ids}
    if head_map is None:
        rows = await _execute_chunked(
            db,
            "SELECT id, COALESCE(source_msg_id, '') AS source_msg_id "
            "FROM items WHERE id IN ({placeholders})",
            unique_ids,
            chunk_size=_SQL_VARS_CHUNK,
        )
        for row in rows:
            iid = str(row["id"])
            mid = str(row["source_msg_id"] or "")
            if mid and iid in members:
                members[iid].append(mid)
    else:
        for iid in unique_ids:
            mid = str(head_map.get(iid) or "")
            if mid:
                members[iid].append(mid)
    try:
        bm_rows = await _execute_chunked(
            db,
            "SELECT item_id, msg_id FROM burst_members "
            "WHERE item_id IN ({placeholders}) ORDER BY member_idx ASC, rowid ASC",
            unique_ids,
            chunk_size=_SQL_VARS_CHUNK,
        )
    except sqlite3.OperationalError as exc:
        if not _is_missing_burst_table_error(exc):
            raise
        bm_rows = []
    for bm in bm_rows:
        iid = str(bm["item_id"] or "")
        mid = str(bm["msg_id"] or "")
        if iid in members and mid:
            members[iid].append(mid)
    return {iid: tuple(dict.fromkeys(mids)) for iid, mids in members.items()}


async def get_item_member_msg_ids(item_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
    """只读批量查询卡片对应的全部底层原始 msg_id（含单条头卡、连发成员与合并吸收成员）。"""
    if not item_ids:
        return {}
    db = await get_db()
    return await _load_item_member_msg_ids(db, item_ids)


async def _attach_image_shortcut_flags(
    db: aiosqlite.Connection, raw_rows: list[dict[str, Any]]
) -> list[ItemText]:
    """为去重缓存装载行统一计算 `allow_image_shortcut`（重启预热与审核态回加共用）。

    仅当卡片属于 `IMAGE_SHORTCUT_SOURCES`、含图片、原文为纯图占位符/纯 `[OCR]`，
    且其全部已知原始成员（items.source_msg_id + burst_members）在 raw_messages 中
    均无人工非占位符文字时，才允许参与图片精确短路。
    """
    if not raw_rows:
        return []
    candidates: list[dict[str, Any]] = [
        r
        for r in raw_rows
        if (r.get("source") or "") in IMAGE_SHORTCUT_SOURCES
        and bool(r.get("image_urls"))
        and is_pure_image_text(r.get("source_quote") or "")
    ]
    non_pure_items: set[str] = set()
    if candidates:
        cand_ids = [str(r["id"]) for r in candidates]
        item_to_keys: dict[str, list[tuple[str, str]]] = {}
        keys_by_source: dict[str, set[str]] = {}
        for r in candidates:
            item_id = str(r["id"])
            src = str(r.get("source") or "")
            mid = str(r.get("source_msg_id") or "")
            if src and mid:
                item_to_keys.setdefault(item_id, []).append((src, mid))
                keys_by_source.setdefault(src, set()).add(mid)
        try:
            bm_rows = await _execute_chunked(
                db,
                "SELECT item_id, source, msg_id FROM burst_members "
                "WHERE item_id IN ({placeholders})",
                cand_ids,
                chunk_size=_SQL_VARS_CHUNK,
            )
        except sqlite3.OperationalError:
            bm_rows = []
        for bm in bm_rows:
            item_id = str(bm["item_id"] or "")
            src = str(bm["source"] or "")
            mid = str(bm["msg_id"] or "")
            if item_id and src and mid:
                item_to_keys.setdefault(item_id, []).append((src, mid))
                keys_by_source.setdefault(src, set()).add(mid)

        raw_contents: dict[tuple[str, str], str] = {}
        for src, mids in keys_by_source.items():
            r_rows = await _execute_chunked(
                db,
                "SELECT msg_id, content FROM raw_messages "
                "WHERE source = ? AND msg_id IN ({placeholders})",
                list(mids),
                chunk_size=_SQL_VARS_CHUNK,
                extra_params=(src,),
            )
            for rr in r_rows:
                raw_contents[(src, str(rr["msg_id"]))] = str(rr["content"] or "")

        for item_id, keys in item_to_keys.items():
            for key in keys:
                raw_text = raw_contents.get(key)
                if raw_text is not None and not PLACEHOLDER_ONLY_RE.match(
                    raw_text.strip()
                ):
                    non_pure_items.add(item_id)
                    break

    cand_id_set = {str(r["id"]) for r in candidates}
    all_ids = [str(r["id"]) for r in raw_rows]
    head_map = {str(r["id"]): str(r.get("source_msg_id") or "") for r in raw_rows}
    member_map = await _load_item_member_msg_ids(db, all_ids, head_map=head_map)
    out: list[ItemText] = []
    for r in raw_rows:
        item_id = str(r["id"])
        r["allow_image_shortcut"] = (
            item_id in cand_id_set and item_id not in non_pure_items
        )
        r["source_msg_id"] = str(r.get("source_msg_id") or "")
        r["member_msg_ids"] = member_map.get(item_id, ())
        r["session_id"] = str(r.get("session_id") or "")
        raw_ts = r.get("msg_time")
        r["msg_time"] = (
            int(raw_ts)
            if isinstance(raw_ts, int) and not isinstance(raw_ts, bool)
            else 0
        )
        out.append(cast(ItemText, r))
    return out


async def get_all_item_texts() -> list[ItemText]:
    """全量已处理卡片（is_verified >= 0），供去重缓存预热。

    source_quote 返回真实原文列（不拼接其它字段）：与运行期查询/入库共用
    `_embedding_text(title, source_quote)` 公式，保证重启加载的向量与实时
    向量处于同一语义空间（此前拼接 AI 摘要导致跨重启余弦召回失真）。
    """
    db = await get_db()
    rows = await _fetchall(
        db,
        "SELECT id, source, COALESCE(source_msg_id, '') as source_msg_id, title, "
        "COALESCE(content_hash, '') as content_hash, COALESCE(image_urls, '') as image_urls, "
        "COALESCE(source_quote, '') as source_quote, "
        "COALESCE(session_id, '') as session_id, "
        "COALESCE(msg_time, 0) as msg_time "
        "FROM items WHERE is_verified >= 0",
    )
    return await _attach_image_shortcut_flags(db, [dict(row) for row in rows])


async def get_item_texts_by_ids(item_ids: list[str]) -> list[ItemText]:
    """按 id 取卡片文本（形状同 get_all_item_texts），供 unverify 后回加
    去重缓存。IN 列表按 900 分块防 SQLite 变量上限。"""
    if not item_ids:
        return []
    db = await get_db()
    rows = await _execute_chunked(
        db,
        "SELECT id, source, COALESCE(source_msg_id, '') as source_msg_id, title, "
        "COALESCE(content_hash, '') as content_hash, "
        "COALESCE(image_urls, '') as image_urls, "
        "COALESCE(source_quote, '') as source_quote, "
        "COALESCE(session_id, '') as session_id, "
        "COALESCE(msg_time, 0) as msg_time "
        "FROM items WHERE id IN ({placeholders})",
        item_ids,
        chunk_size=_SQL_VARS_CHUNK,
    )
    return await _attach_image_shortcut_flags(db, [dict(row) for row in rows])


async def get_existing_item_ids(item_ids: list[str]) -> set[str]:
    """按 id 批量查仍存在的卡片 id 集合。

    供 merge.after_run 锁外复查：锁释放后用户可能已删卡，add_to_cache
    之前按此过滤掉已删除 id，防止复活幽灵缓存条目。IN 列表分块防变量上限。
    """
    if not item_ids:
        return set()
    db = await get_db()
    rows = await _execute_chunked(
        db,
        "SELECT id FROM items WHERE id IN ({placeholders})",
        item_ids,
        chunk_size=_SQL_VARS_CHUNK,
        fetch=True,
    )
    return {row["id"] for row in rows}


async def load_embeddings(model: str) -> dict[str, list[float]]:
    """读取指定模型的全部已存向量，返回 {item_id: embedding}。

    走向量专用连接并用 _embed_lock 串行（连接与锁的动机见 get_embed_db）：
    不占用主连接，也不与向量写入交错产生活动语句。
    """
    db = await get_embed_db()
    async with _embed_lock:
        rows = await _fetchall(
            db,
            "SELECT item_id, embedding FROM item_embeddings WHERE model = ?",
            (model,),
        )
    return {
        row["item_id"]: json.loads(row["embedding"]) for row in rows
    }


async def upsert_embeddings(rows: list[tuple[str, str, list[float]]]) -> None:
    """批量写入向量（INSERT OR REPLACE，按 item_id 覆盖旧模型的向量）。

    独立 embed 连接 + _embed_lock（动机见 get_embed_db）+ 游标先 close 再
    commit：杜绝"活动语句未终结就 COMMIT"导致的 OperationalError。
    跨连接写锁竞争（database is locked）按线性退避重试（0.1s 逐次递增，
    最多 3 次）。
    """
    if not rows:
        return
    db = await get_embed_db()
    now = datetime.now(UTC).isoformat()
    params = [
        (item_id, model, json.dumps(emb), now) for item_id, model, emb in rows
    ]
    for attempt in range(3):
        async with _embed_lock:
            cursor = await db.executemany(
                "INSERT OR REPLACE INTO item_embeddings "
                "(item_id, model, embedding, created_at) VALUES (?, ?, ?, ?)",
                params,
            )
            await cursor.close()
            try:
                await db.commit()
                return
            except sqlite3.OperationalError as e:
                retryable = "statements in progress" in str(e) or "locked" in str(e)
                if not retryable or attempt >= 2:
                    # 终结悬挂事务（executemany 已写入未提交），防写锁滞留到
                    # 下一次 upsert；INSERT OR REPLACE 按 item_id 幂等，
                    # 可重试路径下一轮重写无损
                    await db.rollback()
                    raise
        await asyncio.sleep(0.1 * (attempt + 1))
