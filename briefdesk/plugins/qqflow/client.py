"""qqflow-server HTTP API 客户端 — 封装所有与 qqflow-server 的通信细节。

用法:
    client = QqFlowClient(base_url="http://127.0.0.1:5032", api_token="xxx",
                          qq="123", key="...", db_path="...")
    await client.ensure_ready()          # 健康检查 + 可选账号引导注册
    sessions = await client.fetch_sessions()
    resp = await client.fetch_messages(talker="...", start=..., limit=500)
    async for event in client.stream_events():
        ...
"""

import asyncio
import logging
import time as time_module
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, NotRequired, TypedDict, cast

import httpx
import qqflow_sdk
from qqflow_sdk import Client as QqFlowSdkClient

from briefdesk.logger import fmt_dur
from briefdesk.masking import clean_display_name
from briefdesk.plugins._sdk_base import ReadinessGate
from briefdesk.plugins.qqflow.config import QqFlowSettings
from briefdesk.sources_base import (
    ConnectionStatus,
    MediaError,
    SourceClient,
    SourceError,
    build_endpoint_url,
    fetch_all_pages,
    iter_sse_data_events,
    make_sse_timeout,
    with_connect_retry,
)

# ── qqflow-server API 数据类型 ──


class QqFlowEvent(TypedDict):
    """SSE 推送的原始事件（ready / message.new / message.revoke / sync / ping）。

    ready 为连接建立基线（上游对齐 WeFlow 契约，v0.3.x 起），载荷实测为
    `{"status":"ok"}`——**不含 event 键**（事件名只在 SSE 的 `event:` 帧头，
    本客户端只解析 data 行故读不到），监听器按空 etype 兜底跳过。
    """

    event: str
    sessionId: str
    sessionType: Literal["group", "private"]
    groupName: str  # 仅群聊；缺失时省略
    rawid: str  # 消息 rowid（字符串），跨路径去重键
    sourceName: str  # 发送者昵称；缺失时省略
    content: str
    timestamp: int  # 秒级 Unix
    media: dict | None  # 图片/语音/视频的结构化媒体元数据（无路径视图，上游
    # 推送不下发 localPath）；缺失时省略
    mediaId: str | None  # 媒体获取键（md5 hex 或 uuid），仅当索引注册了可读取
    # 的本地缓存时提供（与 REST messages.mediaId 同一规则）；缺失时省略


class QqFlowSession(TypedDict):
    """会话（群聊或私聊）。"""

    username: str  # 会话 id：群=群号，私聊=u_ 前缀 UID
    displayName: str
    type: int  # 2 = 群聊, 1 = 私聊
    lastTimestamp: int
    unreadCount: int


class QqFlowContact(TypedDict):
    """联系人（来自消息中出现过的 UID）。"""

    username: str
    displayName: str
    nickname: str
    remark: str
    alias: str
    avatarUrl: str
    type: str


class QqFlowMessage(TypedDict):
    """REST API 返回的消息。"""

    localId: int  # rowid 数字 —— msg_id 来源（与 SSE rawid 同值）
    serverId: str  # seq 字符串（与 rowid 无关，不使用）
    localType: int  # 0文本 / 1其他 / 3图片 / 4语音 / 5视频 / 6撤回 / 7系统
    createTime: int  # 秒级 Unix
    isSend: int  # 方向（上游 40013 列经 direction_to_is_send 归一化，恒 {0,1}）：1=本人发送（原始 1/2 均映射为 1），0=他人/系统/未知
    senderUsername: str  # 发送者 UID（稳定去重键）
    senderName: str  # 上游已解析的发送者显示名：本会话群名片(40090) > 备注
    # (20009) > 最新消息昵称(40093) > 档案昵称(20002) > UID。与 SSE sourceName
    # 同值。senderUsername 非空即非空 → 无需再拼 contacts/group-members 映射
    content: str  # 解析后文本（媒体消息为 [image] 等占位符）
    rawContent: str
    parsedContent: str
    mediaType: str  # 仅 image/voice/video 消息
    media: dict | None  # 结构化媒体元数据（同 SSE media 对象形状）；缺失时省略
    mediaId: str | None  # 媒体存储键（md5 hex 小写或 uuid），仅当上游索引注册了
    # 可解析的本地缓存路径时提供（fetch 不 404 的保证）
    mediaFileName: str | None  # media=1 导出字段（本仓库未使用）
    mediaUrl: str | None  # media=1 导出字段（本仓库未使用）
    mediaLocalPath: str | None  # media=1 导出字段（本仓库未使用）
    replyToMessageId: NotRequired[str | None]  # 被回复消息的 serverId（seq），目标不唯一或无引用时省略或为 None


class QqFlowMessagesResponse(TypedDict):
    """GET /api/v1/messages 的完整信封（含翻页信息）。"""

    success: bool
    talker: str
    count: int
    hasMore: bool
    messages: list[QqFlowMessage]


class QqFlowContactsResponse(TypedDict):
    contacts: list[QqFlowContact]


logger = logging.getLogger(__name__)

# 媒体下载大小上限：防止异常/恶意上游返回超大文件造成内存放大
_MAX_MEDIA_BYTES = 20 * 1024 * 1024

# 按消息回查 REST（IGNORE_SELF 方向判定）的单页条数：倒序响应下目标消息
# 之后 120s 窗口内的新消息会把它挤出首页，50 条在刷屏场景不够，
# 放宽到 200：50 条在刷屏场景下不够用
_LOOKUP_LIMIT = 200


class QqFlowNotReadyError(SourceError):
    """qqflow-server 正在建立索引（503 就绪门控），业务接口暂不可用（瞬态）。

    调用方（poller/runtime）捕获后应静默跳过，不视为错误。
    """


class QqFlowAccountMismatchError(SourceError):
    """qqflow-server 绑定的是**另一个** QQ 账号，不是本地配置的那个。

    刻意不继承 QqFlowNotReadyError：后者是启动期瞬态、poller 会静默跳过本轮，
    而账号不符是稳态故障 —— 得有人去改配置或注销占用方，必须冒泡到
    lastError 让前端可见，否则会静默入库他人的消息。
    """


class QqFlowClient(SourceClient):
    """封装所有 qqflow-server API HTTP 通信。"""

    name = "qqflow"  # 源标识，SourceClient 契约成员
    connection_status: ConnectionStatus = "offline"

    def __init__(
        self,
        base_url: str,
        api_token: str,
        qq: str = "",
        key: str = "",
        db_path: str = "",
        *,
        sse_read_timeout_ms: int | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_token = api_token
        self._qq = qq
        self._key = key
        self._db_path = db_path
        # SSE 读超时（毫秒）：缺省读 QQFLOW_SSE_READ_TIMEOUT_MS。
        # 上游每 25s 发 KeepAlive；半开连接下若无读超时，stream_events 的
        # aiter_lines 会永久阻塞，重连循环永远得不到控制权（监听静默死亡）
        if sse_read_timeout_ms is None:
            sse_read_timeout_ms = QqFlowSettings().sse_read_timeout_ms
        self._sse_read_timeout_s = sse_read_timeout_ms / 1000
        # 运行期消费 vendor SDK（随包分发的镜像，见 vendor/README.md）：
        # REST / 分页 / 媒体 / 错误分类都由 SDK 负责，插件只保留业务逻辑
        # （身份闸门、去重、归一化）。**SSE 是个例外**：SDK 的 watch() 自带
        # 重连循环，没有「每次建连成功」的接缝，而本插件的身份闸门要求每次
        # 建连强制重检（POLL_INTERVAL_SECONDS=0 时那是唯一一道闸门）——
        # 换掉它只会弱化安全属性，因此 SSE 仍由本类自持。
        self._sdk: QqFlowSdkClient | None = None
        # 共享就绪门控：状态机本体（健康分诊/身份闸门/注册分诊）在
        # _sdk_base.ReadinessGate；HTTP 细节以属性名注入（调用时解析，
        # 测试的实例级打桩可见）。
        self._gate = ReadinessGate(
            owner=self,
            health_attr="fetch_health",
            accounts_attr="fetch_accounts",
            register_attr="_register_via_gate",
            log_errors_attr="_log_account_errors",
            identity_attr="_check_bound_identity",
            register_desc_attr="_register_desc",
            version_label="qqflow-server",
            log=logger,
        )
        self.connection_status = "offline"

    def sse_timeout(self) -> httpx.Timeout:
        return make_sse_timeout(self._sse_read_timeout_s)

    @property
    def self_uid(self) -> str:
        """本账号自身 UID（QQ NT UID 约定：u_<QQ号>），用于识别自己发送的消息。

        QQFLOW_QQ 为必填配置（缺失时 qqflow 插件在 setup 阶段自禁用），空串仅防御。
        """
        return f"u_{self._qq}" if self._qq else ""

    # ── 内部 ──

    def _api(self) -> QqFlowSdkClient:
        """共享的 vendor SDK 客户端（懒初始化）。"""
        if self._sdk is None:
            self._sdk = QqFlowSdkClient(self._base_url, self._api_token, timeout=30.0)
        return self._sdk

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_token}"}

    async def _sdk_call(
        self,
        fn: Callable[[], Awaitable[Any]],
        *,
        what: str,
        not_found_ok: bool = False,
    ) -> Any:
        """调 SDK，并把它抛出的错误翻译回本插件既有的分类。

        SDK 的错误面是 (status, url)，插件的调用方（poller/runtime）按
        「503 = 瞬态、静默跳过本轮」与「其余 = 错误」两档处理：503 → 复位
        共享门控 + QqFlowNotReadyError；404 且 not_found_ok → None；其余
        非成功状态 → RuntimeError。

        ``with_connect_retry`` 仍包一层：连接级重试是三源共享的 briefdesk
        策略，不属于 SDK 的协议语义。
        """
        start = time_module.perf_counter()
        try:
            result = await with_connect_retry(fn)
        except qqflow_sdk.StatusError as exc:
            if exc.status == 503:
                # 就绪门控（瞬态）：复位共享门控的记忆化标志（下轮重检）。
                logger.debug("%s → 503（服务端索引期，瞬态）", what)
                self._gate.reset()
                raise QqFlowNotReadyError(
                    f"qqflow-server 尚未就绪（503）: {exc}"
                ) from exc
            if not_found_ok and exc.status == 404:
                return None
            raise RuntimeError(f"QqFlow API error: {exc.status} on {what}") from exc
        logger.debug(
            "%s → ok (%s)", what, fmt_dur(time_module.perf_counter() - start)
        )
        return result

    # ── 账号引导 ──

    async def fetch_health(self) -> dict[str, Any]:
        """健康检查（免鉴权）。"""
        health = await self._sdk_call(self._api().health, what="/health")
        return health.model_dump(by_alias=True)

    async def register_account(self, qq: str, key: str, db_path: str) -> str:
        """POST /api/v1/accounts 注册账号，返回 state。

        state: accepted / invalid_key / invalid_db_path / unknown_qq /
        already_ready / in_progress / account_conflict

        `account_conflict`（服务端已绑定另一个账号）在此就地抛
        QqFlowAccountMismatchError —— 这里本来就持有整个响应 JSON，能把
        occupied_by 一并带进错误消息；返回值形状保持不变。
        """
        outcome = await self._sdk_call(
            lambda: self._api().register({"qq": qq, "key": key, "db_path": db_path}),
            what="/api/v1/accounts",
        )
        state = outcome.state or "unknown"
        if state == "account_conflict":
            data = outcome.body
            # 上游内存索引没有账号维度，同时只能绑定一个账号；重试不会自愈，
            # 得由人去注销占用方或改配置。
            raise QqFlowAccountMismatchError(
                f"注册被拒：qqflow-server 已绑定 "
                f"{data.get('occupied_by') or '另一个账号'}"
                f"（状态 {data.get('occupied_status') or '未知'}），"
                f"本地配置为 {qq}；"
                f"请修正 QQFLOW_QQ，或 DELETE /api/v1/accounts/{{占用方qq}} 后重试"
            )
        return state

    def _bound_account(self, accounts: list[dict]) -> dict | None:
        """取持有绑定的那条账号明细；上游保证最多一条。

        判据与上游 bound_account() 一致：**排除** awaiting_key（启动扫描发现但
        无人注册），而不是正向枚举 indexing/ready/error。上游若新增状态值，
        这种写法默认把它当"已占用"，是保守的那一侧。
        """
        for acc in accounts:
            if acc.get("state") != "awaiting_key":
                return acc
        return None

    def _check_bound_identity(self, accounts: list[dict]) -> bool:
        """比对绑定账号与本地配置，确认不符时抛错。

        返回 True 表示已确认是自有账号，调用方可安全短路；False 表示**无法
        确认**（明细为空或只有 awaiting_key 条目），调用方应继续走注册，
        由上游的 account_conflict 守卫定夺。
        """
        bound = self._bound_account(accounts)
        if bound is None:
            return False
        bound_qq = str(bound.get("qq", ""))
        if bound_qq == str(self._qq):
            return True
        raise QqFlowAccountMismatchError(
            f"qqflow-server 已绑定另一个账号 {bound_qq or '<未知>'}"
            f"（状态 {bound.get('state')}），本地配置为 {self._qq}；"
            f"请修正 QQFLOW_QQ，或注销占用方后重启服务端"
        )

    @property
    def _logged_version(self) -> str | None:
        """白盒兼容面：已记录版本的真身在共享门控上。"""
        return self._gate.logged_version
    @_logged_version.setter
    def _logged_version(self, value: str | None) -> None:
        """白盒兼容面：版本号的真身在门控上（当前无生产写入路径，写入只
        为测试复位观测面；门控自身在首次记录时赋值）。"""
        self._gate._logged_version = value

    @property
    def _ready_checked(self) -> bool:
        """白盒兼容面：记忆化标志的真身在共享门控上。"""
        return self._gate.checked

    @_ready_checked.setter
    def _ready_checked(self, value: bool) -> None:
        self._gate.checked = value

    async def ensure_ready(self, force: bool = False) -> None:
        """确保服务端有就绪账号（健康检查驱动，记忆化，可强制重检）。

        状态机本体在共享基座（_sdk_base.ReadinessGate）：健康阶段分诊、绑定
        账号身份闸门、良性/被拒态的注册分诊两平台同构；本类构造时把 HTTP
        细节以属性名注入（fetch_health / fetch_accounts / _register_via_gate
        / _log_account_errors / _check_bound_identity / _register_desc），
        调用时解析，测试的实例级打桩对门控可见。
        """
        await self._gate.ensure_ready(force=force)

    async def _register_via_gate(self) -> tuple[str, str | None]:
        """自持注册：register_account 返回 state；conflict 就地抛 Mismatch。
        门控只要 (state, status) 元组分诊，这里把 str 适配成元组。
        """
        state = await self.register_account(self._qq, self._key, self._db_path)
        return state, None

    def _register_desc(self) -> str:
        """门控「注册前 INFO」的平台描述（迁移前本插件自己打的原文案）。

        身份上下文只有插件有（门控跨平台），以回调供词；纯字符串拼接，
        不做 IO，不可能失败。
        """
        return f"注册账号 qq={self._qq} (db_path={self._db_path or '<默认>'})"

    async def _log_account_errors(self, accounts: list[dict] | None = None) -> None:
        """把 error 根因打出来（诊断专用，失败仅降级为 debug）。

        accounts 传了就复用（ensure_ready 的身份闸门刚取过），避免对同一个
        GET 打两次；没传或为空才自己拉。
        """
        if not accounts:
            try:
                accounts = await self.fetch_accounts()
            except Exception as exc:  # noqa: BLE001 —— 诊断路径不得影响注册重试
                logger.debug("账号明细拉取失败（跳过根因诊断）: %s", exc)
                return
        for a in accounts:
            if a.get("state") == "error" and a.get("error"):
                logger.warning(
                    "账号 %s 初始化失败: %s",
                    a.get("qq") or "<未知>",
                    a["error"],
                )

    async def fetch_accounts(self) -> list[dict]:
        """GET /api/v1/accounts —— 账号明细（诊断用，需鉴权）。

        `/health` 只报一个标量阶段；出错时的具体原因（`error` 字段）、消息数
        与服务端实际读取的 `db_path` 只在这里。

        **也是身份判定的快路**：`/health` 刻意不含账号身份，要确认服务端绑的是
        不是本地配置的账号，只能靠这里的 `qq` 字段（见 ensure_ready 的身份闸门）。
        取不到时不阻断，退化为由注册结果判定。
        """
        accounts = await self._sdk_call(
            self._api().accounts, what="/api/v1/accounts"
        )
        # 转回 dict：门控与下游（_bound_account / _check_bound_identity /
        # _log_account_errors）按 .get(...) 取值，且这是插件的既有契约。
        return [a.model_dump(by_alias=True) for a in accounts]

    # ── REST API ──

    async def fetch_contacts(self) -> dict[str, str]:
        """获取联系人 → {username: display_name}（displayName 优先，UID 兜底）。

        每级候选经 clean_display_name 净化（上游档案昵称含控制字符/空白等
        脏数据），全部净化后为空才回退 UID。候选选择发生在构造前，必须在此
        显式净化（types.py 的构造净化不参与候选选择）。

        **按 offset 翻页取全量**（fetch_all_pages）：上游 `limit` 默认 100，
        不翻页只能拿到前 100 条且无任何错误提示，截断外的发送者显示名会
        退化成 UID。传大 limit 只是把天花板抬到上游硬上限 10000，仍是猜值；
        翻页才是取尽。
        """
        async def _page(_path: str, params: dict[str, Any]) -> dict[str, Any]:
            """一页联系人（SDK 只做单页；翻页策略与「本页无新增」防御留在
            briefdesk 共享层 fetch_all_pages，三源同规）。"""
            limit = params.get("limit")
            offset = params.get("offset")
            page = await self._sdk_call(
                lambda: self._api().contacts(
                    limit=int(limit) if limit is not None else None,
                    offset=int(offset) if offset is not None else None,
                ),
                what="/api/v1/contacts",
            )
            return page.model_dump(by_alias=True)

        rows = await fetch_all_pages(
            _page,
            "/api/v1/contacts",
            key="contacts",
            dedup_key="username",
            upstream_version=self._logged_version,
        )
        contacts: dict[str, str] = {}
        for c in rows:
            contacts[c["username"]] = (
                clean_display_name(c.get("displayName"))
                or clean_display_name(c.get("nickname"))
                or clean_display_name(c.get("remark"))
                or c["username"]
            )
        return contacts

    # 不再有 fetch_group_members：/api/v1/group-members 的 groupNickname 与
    # 消息自带的 senderName 出自上游同一条 display_sender 链（本群群名片 >
    # 备注 > 最新消息昵称 > 档案昵称 > UID），逐群再查一次纯属冗余。本节是
    # qqflow 侧这份理由的权威版（poller 只写指针）；weflow 的结论相同但理由
    # 不同（其 groupNickname 出自恒空的 group_cards），见 weflow/poller.py。

    async def fetch_sessions(self) -> list[QqFlowSession]:
        """获取所有会话列表（按 offset 翻页取尽，与 fetch_contacts 同模式）。

        上游 limit 默认 100 且按最后消息时间倒序（上游 API 文档 §4 allow-plan-ref，
        指向下一行那个版本钉定的上游文档、非仓外一次性材料，属可回查引用）：
        https://github.com/ren-yc/qqflow-server/blob/v0.5.2/docs/qqflow-server-api.md
        不翻页只会发现最近活跃的 100 个会话，更早的会话将永远无法被
        发现/启用/轮询。page_size=10000 = 上游 limit 硬上限：典型规模一个
        请求即取尽（与旧「显式大 limit」实现请求数相同）；旧上游若忽略
        offset，共享「本页无新增」防御立即告警终止，停在 10000 条——零回退。
        """
        # 翻页与跨页重复折叠都由 SDK 负责（list_all_sessions 取尽到空页）；
        # page_size=10000 = 上游 limit 硬上限，典型规模一个请求取尽。
        sessions = await self._sdk_call(
            lambda: self._api().list_all_sessions(page_size=10000),
            what="/api/v1/sessions",
        )
        return [s.model_dump(by_alias=True) for s in sessions]

    async def fetch_messages(
        self,
        talker: str,
        start: int | None = None,
        limit: int = 500,
        offset: int = 0,
        not_found_ok: bool = False,
    ) -> QqFlowMessagesResponse:
        """获取指定会话的历史消息（按时间倒序，返回完整信封）。

        Args:
            talker: 会话 ID
            start: 起始时间（秒级 Unix 时间戳，含该时间），None 为不限
            limit: 单页条数（服务端上限 10000）
            offset: 分页偏移
            not_found_ok: 上游 404 时返回空信封而非抛错。按 v1 契约会话
                不存在并不 404（返回 success=true 的空信封，见
                上游 API 文档「JSON 响应字段」：
                https://github.com/ren-yc/qqflow-server/blob/v0.5.2/docs/qqflow-server-api.md），此开关兜底上游
                版本差异等异常 404；轮询路径应传 True（对齐 weflow
                brandsessionholder 等系统会话的容错）

        Returns:
            QqFlowMessagesResponse: 含 messages 与 hasMore，翻页由调用方驱动
        """
        page = await self._sdk_call(
            lambda: self._api().list_messages(
                talker,
                start=str(start) if start is not None else None,
                limit=limit,
                offset=offset,
            ),
            what="/api/v1/messages",
            not_found_ok=not_found_ok,
        )
        data = None if page is None else page.model_dump(by_alias=True)
        if data is None:
            return {
                "success": True,
                "talker": talker,
                "count": 0,
                "hasMore": False,
                "messages": [],
            }
        return cast(QqFlowMessagesResponse, data)

    async def lookup_message(
        self, talker: str, local_id: str, ts: int
    ) -> QqFlowMessage | None:
        """按 localId 回查 REST 获取消息原始对象（供 SSE 自消息判定）。

        SSE 事件无发送者标识，IGNORE_SELF 开启时需按 rawid（= REST localId）
        回查方向信息；用 timestamp 缩小查询范围（向前 120s），在返回的
        消息中匹配 localId == rawid。回查未命中返回 None；回查失败（异常）
        向上抛出，由调用方 fail-open 放行并记 WARNING。503 走
        QqFlowNotReadyError 瞬态语义。
        刷屏场景下目标消息可能被窗口内更新的消息挤出首页，limit 放宽到
        _LOOKUP_LIMIT（200）。
        """
        try:
            resp = await self.fetch_messages(
                talker, start=max(0, ts - 120), limit=_LOOKUP_LIMIT
            )
        except Exception as e:
            # 调用方（SSE 监听器）fail-open 处理并记 WARNING，此处仅 DEBUG 免双重日志
            logger.debug("回查消息失败: %s", e)
            raise
        window = 120
        for m in resp.get("messages", []):
            if str(m.get("localId", "")) != local_id:
                continue
            ct = m.get("createTime", 0)
            if abs(ct - ts) > window:
                continue
            return m
        return None

    # ── SSE 流 ──

    def _push_url(self) -> str:
        """SSE 推送地址：按 base_url 的路径前缀拼接（三源共享助手，与
        REST/媒体同源；base_url 应为服务根地址或反代子路径前缀）。"""
        return build_endpoint_url(self._base_url, "/api/v1/push/messages")

    async def stream_events(self) -> AsyncIterator[QqFlowEvent]:
        """SSE 实时消息流 — 异步迭代器，持续产出解析后的 JSON 事件。

        用法:
            async for event in client.stream_events():
                process(event)

        连接失败（非 2xx，含 503）时置 offline 并正常返回，
        由监听器的退避重连循环处理。
        连接成功（HTTP 200）后会强制重做一次就绪检查/引导注册，自愈
        服务端重启导致的注册表丢失。
        """
        logger.debug("SSE 连接中...")
        self.connection_status = "reconnecting"

        # SSE 需要独立的客户端：写/池不限，但保留可配置的读超时
        # （上游 25s ping，默认 60s ≈ 2.4 个心跳周期）以自愈半开连接
        async with httpx.AsyncClient(timeout=self.sse_timeout()) as sse_client:
            try:
                async with sse_client.stream(
                    "GET",
                    self._push_url(),
                    headers={
                        **self._auth_headers(),
                        "Accept": "text/event-stream",
                    },
                ) as resp:
                    if not resp.is_success:
                        logger.warning("SSE 连接失败: %s", resp.status_code)
                        self.connection_status = "offline"
                        return

                    logger.info("SSE 已连接")
                    self.connection_status = "online"

                    # 服务端重启后账号注册表（内存态）丢失；SSE HTTP 200 是服务端
                    # 已恢复的可靠信号，强制重做一次就绪检查 + 引导注册（幂等）。
                    # 失败仅告警不阻断流：业务 503 由 _sdk_call 复位就绪门控、下轮
                    # ensure_ready 自愈，重连由监听器退避循环兜底。
                    try:
                        await self.ensure_ready(force=True)
                    except QqFlowAccountMismatchError:
                        # 账号不符不是"自愈尽力而为"能兜的：继续读流就是在收他人
                        # 的消息。必须冒泡中止本次监听。先落 offline 再冒泡：
                        # raise 绕过下方全部 except 与尾部收尾，状态否则停在
                        # "online"，退避重连窗口期误导前端。
                        self.connection_status = "offline"
                        raise
                    except Exception as e:  # noqa: BLE001 — 自愈尽力而为，失败不阻断流
                        logger.warning("SSE 就绪自愈检查失败: %s", e)

                    async for event in iter_sse_data_events(resp, log=logger):
                        logger.debug(
                            "SSE 事件: %s rawid=%s",
                            event.get("event"),
                            event.get("rawid"),
                        )
                        yield cast(QqFlowEvent, event)

            except httpx.RequestError as e:
                logger.warning("SSE 连接错误: %s", e)
                self.connection_status = "offline"
            except asyncio.CancelledError:
                self.connection_status = "offline"
                raise

        self.connection_status = "offline"
        logger.info("SSE 流结束")

    # ── 媒体 ──

    def _build_media_url(self, media_id: str) -> str:
        """将 mediaId 规范化为 qqflow-server 完整 URL（GET /api/v1/media/{id}）。

        按 base_url 的路径前缀拼接（三源共享助手 build_endpoint_url，与
        REST/SSE 同源）：base_url 应为服务根地址或反代子路径前缀，不要填
        完整端点路径、不要携带查询串。
        """
        return build_endpoint_url(
            self._base_url, f"/api/v1/media/{media_id.lstrip('/')}"
        )

    async def download_media(self, path: str) -> bytes:
        """下载媒体文件原始字节（GET /api/v1/media/{id}，带鉴权）。

        path 为 normalize 提取的 mediaId（md5 hex 小写或 uuid）。
        404（QQ 缓存被清理）/ 503（就绪门控）等非成功状态统一映射为
        MediaError，由 pipeline 跳过 OCR、server 代理映射为 404 兜底。

        Raises:
            MediaError: 网络错误或 qqflow-server 返回非成功状态（cause 保留原异常）
        """
        start = time_module.perf_counter()
        try:
            data = await with_connect_retry(
                lambda: self._api().media_bytes_by_id(path)
            )
        except (qqflow_sdk.ClientError, httpx.HTTPError) as e:
            # 非成功状态（缓存被清理 404 / 就绪门控 503）与传输错误统一映射为
            # MediaError：pipeline 跳过 OCR，server 代理映射为 404 兜底。
            raise MediaError(f"media fetch failed: {path}") from e
        if len(data) > _MAX_MEDIA_BYTES:
            # 上限语义保留（防异常/恶意上游造成内存放大）。SDK 目前不接收上限
            # 参数，因此这是**事后**判定而不是边读边停；真正的提前中止需要在
            # SDK 上加 max_bytes（与 weflow 侧同一处待补能力）。
            raise MediaError(f"QqFlow media too large: {path}")
        logger.debug(
            "媒体下载完成: %s (%d bytes, %s)",
            path,
            len(data),
            fmt_dur(time_module.perf_counter() - start),
        )
        return data

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        if self._sdk is not None:
            await self._sdk.aclose()
            self._sdk = None
