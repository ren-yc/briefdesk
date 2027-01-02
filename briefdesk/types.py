"""跨模块共享的基础类型（含管道跨插件契约）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict

from briefdesk.masking import clean_display_name, clean_quote_text, mask_content

if TYPE_CHECKING:
    from briefdesk.context.runtime import BatchHandle
    from briefdesk.context.types import (
        BatchEmbeddingCache,
        MessageContextMeta,
        SessionContextPolicy,
    )
    from briefdesk.sources_base import SourceClient


@dataclass
class InternalMessage:
    """统一内部消息格式，由各数据源的 normalize 函数生成。

    content 构造即脱敏：任何位置创建的本类型，content 都不含明文
    手机号/身份证/邮箱/银行卡（PII 脱敏见 briefdesk/masking.py）。
    sender_name/group_name 构造即净化 + 脱敏：统一过滤控制字符与首尾
    空白（clean_display_name），并按与 content 相同的 PII 规则处理
    （mask_content）——三者使用同一套规则，正文脱敏才有完整出口：
    昵称/群名里嵌邮箱、手机号的形态此前会绕过掩码，随后原样进入
    分类与 RAG 的 AI 请求、落库并随导出携带。
    timestamp 构造即收敛为 int（bool 归 0）：源侧 normalize 直接透传
    上游响应字段（如 event.get("timestamp", 0)），上游返回字符串时间戳
    时会原样入库——SQLite 的 INTEGER 声明不拒绝字符串，前端分组模板
    又把它插进 data-msgtime 属性，异常值可闭合属性注入标记（详见
    app.js 分组渲染的 escAttr 口径）。收敛点放在类型构造处，与内容
    脱敏同层：所有源的产出在进入管道前统一归位。
    """

    msg_id: str
    content: str
    sender_name: str
    sender_id: str
    session_id: str
    group_name: str
    timestamp: int
    source: str = ""  # 源标识，由 pipeline 入口按客户端 name 统一盖章
    is_self: bool = False  # 是否本账号自己发送（normalize 阶段由各源按原始字段
    # 判定；pipeline 入口按 config.ignore_self 统一过滤）
    image_urls: list[str] = field(default_factory=list)
    article_url: str = ""  # 公众号/文章卡片的消息原文链接（独立于 content，供前端可点跳转）
    reply_to_msg_id: str = ""  # 被回复消息的同源 msg_id（上游无契约或跨命名空间未命中时留空）
    reply_quote: str = ""  # 被回复消息的正文摘录（构造即清洗控制字符/换行并脱敏）
    is_article: bool = False  # 内存态文章拆条标记（公众号/转发卡片无 url 时仍可识别排除跨条聚合）

    def __post_init__(self) -> None:
        """构造即脱敏/净化：保证隐私与脏数据在入库、AI、前端展示前已被处理。"""
        self.content = mask_content(self.content)
        self.sender_name = mask_content(clean_display_name(self.sender_name))
        self.group_name = mask_content(clean_display_name(self.group_name))
        self.reply_to_msg_id = (
            str(self.reply_to_msg_id).strip() if self.reply_to_msg_id else ""
        )
        self.reply_quote = mask_content(clean_quote_text(self.reply_quote))
        # bool 是 int 子类，isinstance(bool, int) 为真——显式归 0，防止
        # True/False 落库后经 JSON 序列化呈现为 true/false 这类非数字形态
        if isinstance(self.timestamp, bool) or not isinstance(self.timestamp, int):
            self.timestamp = 0


class ContextMsg(TypedDict):
    """上下文消息（raw_messages 与 contacts 联合查询结果）。

    msg_id 由 get_context_messages 一并返回，前端据此定位目标消息高亮。
    """

    sender: str
    content: str
    time: int
    msg_id: str
    article_url: str  # 文章卡片原文链接（无则空串），前端渲染可点跳转


@dataclass
class SessionInfo:
    """源无关的会话描述 — 由源产出，应用层负责写库。"""

    source: str
    session_id: str
    name: str
    is_group: bool
    is_official: bool = False  # 公众号会话（与群聊/私聊并列的第三类，weflow 与 weflow-legacy 均产出）
    last_active_at: int = 0  # 会话内最后一条消息时间（秒级 epoch；0 = 未知）

    def __post_init__(self) -> None:
        """构造即净化显示名（控制字符/空白），幂等。"""
        self.name = clean_display_name(self.name)


@dataclass
class ContactInfo:
    """源无关的联系人描述 — 由源产出，应用层负责写库。"""

    source: str
    sender_id: str
    display_name: str

    def __post_init__(self) -> None:
        """构造即净化显示名（控制字符/空白），幂等。"""
        self.display_name = clean_display_name(self.display_name)


@dataclass
class PollResult:
    """单源一次轮询的结果（源无关，写库由应用层完成）。"""

    messages: list[InternalMessage] = field(default_factory=list)
    sessions: list[SessionInfo] = field(
        default_factory=list
    )  # 本轮发现的会话（应用层 upsert）
    contacts: list[ContactInfo] = field(
        default_factory=list
    )  # 本轮发现的联系人（应用层 upsert）
    session_count: int = 0
    failed_sessions: set[str] = field(default_factory=set)
    # 本轮【未成功拉取】的 session_id 集合（源侧瞬态错误静默跳过，如 qqflow
    # 索引期 503）。poll_cycle 对这些会话跳过水位推进：它们的消息未落
    # raw_messages，钉窗机制看不到，若照常推进水位会造成窗口内消息永久漏拉。
    # 单会话拉取失败（非 503）同样走此集合 + session_errors 记原因，不再整轮
    # 上抛——否则一个持续失败的坏会话会饿死同源其它会话。翻页守卫触顶也记入：
    # 该状态不会自愈（翻页只能从最新向旧推进，窗口只增不减），session_errors
    # 的文案须说明解法；poll_cycle 把首个原因带进 lastWarning。
    session_errors: dict[str, str] = field(default_factory=dict)


# ── 管道跨插件契约（由各阶段插件实现/消费，定义在核心）──


@dataclass
class ClassifyResult:
    """AI 分类结果（classify 阶段产出，dedup/merge 阶段消费）。"""

    msg_index: int
    category: str = ""
    summary: str = ""
    key_info: str = ""
    quote: str = ""
    subject: str = ""  # 信息主体（组织/实体名），用于同主体卡片折叠分组
    start: str = ""  # 活动/讲座/面试等的开始时间 "YYYY-MM-DD HH:MM"，空=未提取
    end: str = ""  # 报名/提交/抢票等的截止时间，空=未提取
    # 一条消息含多个时间点时（如工作提醒列了 4 个截止日），除主字段外的全部
    # 时间点：[{"type": "start"|"end", "time": "...", "label": "..."}]
    extra_times: list[dict] = field(default_factory=list)


@dataclass
class ClassifyOutcome:
    """一次分类调用的结果：成功结果 + 本轮失败（不标记 processed、下轮回填）的全局 index。

    finish_reason=length 截断会按数量对半拆成两个独立请求递归重试；
    每个子请求独立成败：成功部分正常入库，失败部分（单条仍 length /
    深度上限 / 空响应 / 解析失败 / 未知类别 / 网络异常）由管道骨架跳过
    processed 标记，回填窗口内自动重试。
    """

    results: list[ClassifyResult]
    failed: list[int]  # 相对原批的全局 index（已含 offset）
    # 分类阶段标记"含明确时间"的消息 index（相对原批全局 index），供
    # 第二阶段 sysc 时间提取使用（只对 time=true 的消息提取 start/end/times）。
    time_indexes: list[int] = field(default_factory=list)
    # per-instance 判定观察记录（拆半重试时子请求合并；观察型插件消费）。
    # 挂 outcome 而非另走通道：观察记录与判定结果同生命周期、同成功口径。
    observations: list[ClassifyObservation] = field(default_factory=list)


@dataclass
class ClassifyObservation:
    """分类单条判定的观察记录（classify 阶段产出，观察型插件如 recorder 消费）。

    per-instance 粒度：每条参与分类的消息一条记录。outcome 语义——
    "include"：AI 判定入选；"exclude"：AI 判定排除；"uncertain"：解析失败/
    越界/漂移等计入 failed 待重试的条目；"error"：整请求失败（本条随批
    全部计入 failed）。输入摘要在构造点做截断（防长消息膨胀内存/导出）。
    """

    msg_index: int  # 相对原批的全局 index
    outcome: str  # "include" | "exclude" | "uncertain" | "error"
    category: str = ""  # include 时的类别
    input_digest: str = ""  # 判定输入摘要（消息原文截断）
    quote: str = ""  # include 时的 AI 摘录（截断）
    key: str = ""  # include 时的关键词串（逗号分隔）
    # 按需注入的只读上下文消息 ID 列表（仅落标识，不落正文）
    context_msg_ids: list[str] = field(default_factory=list)



@dataclass
class DedupCandidate:
    """去重判定时点的对照候选快照（观察用途，与 dedup 缓存条目同源）。

    命中时为被并入的已存在条目；未命中时为参与判定的最高分候选。
    """

    item_id: str
    title: str
    source_quote: str = ""
    source: str = ""
    image_urls: list[str] = field(default_factory=list)
    # 底层原始消息与会话证据（独立于 item_id，用于跨任务训练/评测防泄漏）
    source_msg_id: str = ""
    member_msg_ids: tuple[str, ...] = ()
    session_id: str = ""
    msg_time: int = 0


@dataclass
class DedupResult:
    """去重判定结果（dedup 阶段产出）。"""

    is_duplicate: bool
    similar_to_id: str = ""
    candidate: DedupCandidate | None = None  # 判定时点的对照候选（观察插件用）
    # False = 判官票全部失败/无法解析、只能保守判不重复：这不是「确定不同」，
    # 观察与训练侧不得把它当成负例期望（回归见 tests/test_dedup.py 的
    # TestAskAiFailureIsolation）。
    judgment_known: bool = True


@dataclass(frozen=True)
class BurstUnit:
    """同人连发聚合后的分类/去重原子单元（enrich 后、classify 前构造）。

    容器字段与成员序列均不可重新绑定；各成员 `InternalMessage` 在 enrich 结束后
    按契约保持只读，下游阶段不得原地改写成员对象。单条富化档案与 RAG 索引仍消费
    `BatchContext.messages`，本单元仅驱动 classify / `_split_retry` / dedup。
    """

    unit_id: str
    head_msg: InternalMessage
    member_msgs: tuple[InternalMessage, ...]
    member_indexes: tuple[int, ...]
    merged_content: str
    merged_image_urls: tuple[str, ...]
    is_pure_image_only: bool
    classify_msg: InternalMessage


@dataclass
class InsertedRow:
    """入库后的卡片行（dedup 阶段产出，merge 阶段消费）。"""

    item_id: str
    msg: InternalMessage
    result: ClassifyResult
    title: str
    member_msg_ids: tuple[str, ...] = ()
    is_pure_image_only: bool = False


@dataclass
class DedupCheck:
    """单条消息的一次去重判定观察记录（dedup 阶段产出，观察型插件消费）。

    candidate 为 None 表示未发生实际比较（无候选，无判定依据），
    观察方可跳过该条。
    """

    msg: InternalMessage
    title: str  # 判定时使用的卡片标题
    is_duplicate: bool
    candidate: DedupCandidate | None = None
    # 同 DedupResult.judgment_known：False 时观察方应跳过（未知结果不能当负例）。
    judgment_known: bool = True
    # 查询侧连发单元的全部底层原始 msg_id（早于判重命中 continue 填充，不依赖 InsertedRow）
    query_member_msg_ids: tuple[str, ...] = ()


@dataclass
class MergeCard:
    """合并判定一方的卡片快照（观察记录用，与 items 行/新卡字段同源）。"""

    title: str
    desc: str  # 判官看到的完整描述（标题 + key_info + 原文拼接）
    key_info: str = ""
    subject: str = ""
    sender_name: str = ""
    session_id: str = ""
    group_name: str = ""
    msg_time: int = 0
    source: str = ""
    msg_id: str = ""
    source_quote: str = ""
    image_urls: list[str] = field(default_factory=list)
    # 该卡关联的全部底层原始 msg_id（头消息 + 连发成员 + 历史合并吸收成员）
    member_msg_ids: tuple[str, ...] = ()


@dataclass
class MergeTitleCheck:
    """合并成功后重拟标题的观察记录（merge 阶段产出）。"""

    old_title: str  # 重拟前的头卡标题（summarize_title 的输入）
    key_info: str  # 合并后的关键信息（期望关键词的 ground truth 来源）
    quote: str  # 合并后的原文


@dataclass
class PendingTitleRewrite:
    """merge 阶段锁内登记、after_run 锁外消费的标题重拟待办。

    old_title/key_info/quote 与 summarize_title 的输入同口径；source 取触发
    本次判定的新消息侧（遥测与缓存同源）；image_urls 供 after_run 的
    add_to_cache 全字段覆盖，缺失会把图片短路条件清空。
    """

    item_id: str
    old_title: str
    key_info: str
    quote: str
    source: str
    image_urls: list[str] | None = None
    allow_image_shortcut: bool | None = None


@dataclass
class MergeCheck:
    """会话内合并判定的观察记录（merge 阶段产出）。

    head = 判官视角的卡片A（候选卡），tail = 卡片B（新卡），与
    judge_merge 调用顺序一致；same 为判官结论（None 已在上游跳过，
    不记录——判官失败不构成判定依据）。
    title 在合并成功后填充（重拟标题事件）。
    """

    same: bool
    head: MergeCard
    tail: MergeCard
    title: MergeTitleCheck | None = None
    # 判官实际接收到的同发送者与时间差元特征（录制与导出直存实测值，避免事后口径漂移）
    same_sender: bool | None = None
    delta_seconds: int | None = None


@dataclass
class AttachCheck:
    """锁外活跃头卡附着判定的观察记录（供后置观察插件采集）。"""

    head: MergeCard
    candidate: InternalMessage
    attached: bool
    judgment_known: bool = True
    is_reply_to_head: bool = False
    candidate_pool: list[MergeCard] = field(default_factory=list)


ReembedEntry = (
    tuple[str, str, str, list[str] | None, str]
    | tuple[str, str, str, list[str] | None, str, bool | None]
)


@dataclass
class BatchContext:
    """单批消息在管道阶段链间的共享状态。

    messages 可被 enrich 阶段改写（如 OCR 替换 content）；client 供
    enrich 阶段下载媒体；outcomes/rows/inserted 由各阶段按序填充。
    vision_images 为 vision 路由的运行时图片通道：enrich（OCR）阶段
    下载并归一化的图片字节按 (source, msg_id) 暂存，classify 构建
    多模态请求时消费；批结束即弃，不落库。dedup_checks/merge_checks
    为各阶段的判定观察记录（供观察型阶段插件如 benchmark 消费），
    在锁内追加、批结束即弃。
    """

    messages: list[InternalMessage]
    client: SourceClient  # OCR 等需下载媒体的阶段使用（TYPE_CHECKING 引用，避免环）
    outcomes: ClassifyOutcome | None = None  # classify 阶段填充
    vision_images: dict[tuple[str, str], list[bytes]] = field(default_factory=dict)
    # (source, msg_id) → enrich 阶段归一化后的图片字节（vision 开启时填充；
    # 按消息身份作键，_split_retry 切片递归无需搬移）
    classify_units: list[BurstUnit] = field(default_factory=list)
    # enrich 之后、classify 之前构造的聚合原子单元；未显式填充时由 effective_units()
    # 按单条 messages 兼容生成，保障直接构造 BatchContext 的既有调用/测试零回归。
    overlap_done_units: set[int] = field(default_factory=set)
    overlap_partial_units: set[int] = field(default_factory=set)
    rows: list[tuple[InternalMessage, ClassifyResult, str, list[float] | None]] = field(
        default_factory=list
    )  # dedup 阶段锁外规划：（消息/结果/标题/预嵌入向量）；原文取 msg.content，不另存副本
    inserted: list[InsertedRow] = field(default_factory=list)  # dedup 阶段入库行
    dupes: int = 0  # 判重命中数（dedup 阶段累加）
    skipped: int = 0  # 闲聊跳过数（骨架标记 processed 时累加）
    merged: int = 0  # 合并次数（merge 阶段累加）
    dedup_checks: list[DedupCheck] = field(default_factory=list)
    merge_checks: list[MergeCheck] = field(default_factory=list)
    classify_checks: list[ClassifyObservation] = field(default_factory=list)
    attach_checks: list[AttachCheck] = field(default_factory=list)
    # classify 阶段的 per-instance 判定观察记录（观察型插件消费；classify
    # 阶段锁外写入、post_insert 锁内消费，批对象单线程传递无竞争，批结束
    # 即弃——与 dedup_checks/merge_checks 同生命周期）
    classify_skipped_indexes: set[int] = field(default_factory=set)
    # enrich 之后因仍为孤立短句而跳过 classify 的单元下标（相对 effective_units()）：
    # 它们不消耗分类调用、不产出 exclude 观察，但在 _storage_lock 内经 _mark_skipped
    # 写入 processed_messages 与 enriched_messages 防钉窗；recorder 构造批级用例时
    # 据此排除未送审短句并重排 expected 下标。
    preembeddings: dict[tuple[str, str], list[float]] = field(default_factory=dict)
    # 锁外阶段（before_run）写入的本批预嵌入向量，存储相按 (source, msg_id)
    # 消费。挂批上下文而非引擎实例：BatchContext 每批新建、天然隔离——
    # rag 曾用引擎级共享字典，实时批与回填并发时互相 clear 丢向量
    context_meta: Mapping[tuple[str, str], MessageContextMeta] = field(default_factory=dict)
    shared_embeddings: BatchEmbeddingCache | None = None
    context_policy: SessionContextPolicy | None = None
    context_handle: BatchHandle | None = None
    snapshot_epoch: int | None = None
    reembed_queue: list[ReembedEntry] = field(default_factory=list)
    # 阶段插件锁内登记、锁外 after_run 消化的补嵌请求
    # (item_id, title, quote, image_urls, source[, allow_image_shortcut])：merge 合并后存活卡文本
    # 已变需补嵌入回归余弦候选；挂批上下文与 preembeddings 同理
    title_rewrite_queue: list[PendingTitleRewrite] = field(default_factory=list)
    # 生成通道激活时 merge 阶段锁内登记、after_run 锁外消化的标题重拟待办；
    # 未激活时为空（旧路径在 run 内即时重拟，不产生待办）
    item_redirects: dict[str, str] = field(default_factory=dict)
    # merge 阶段吸收合并后的卡片重定向映射（absorb_id → survive_id），供同批后续
    # merge 迭代跳过已吸收行，以及 rag 阶段同步/重定向 chunk 归属。

    def effective_units(self) -> list[BurstUnit]:
        """返回本批生效的分类/去重单元列表；未构造聚合单元时按单条消息兼容包装。"""
        if self.classify_units:
            return self.classify_units
        from briefdesk.burst import is_pure_image_text

        units: list[BurstUnit] = []
        for idx, msg in enumerate(self.messages):
            imgs = tuple(dict.fromkeys(u for u in msg.image_urls if u))
            units.append(
                BurstUnit(
                    unit_id=msg.msg_id,
                    head_msg=msg,
                    member_msgs=(msg,),
                    member_indexes=(idx,),
                    merged_content=msg.content,
                    merged_image_urls=imgs,
                    is_pure_image_only=bool(imgs) and is_pure_image_text(msg.content),
                    classify_msg=msg,
                )
            )
        return units
