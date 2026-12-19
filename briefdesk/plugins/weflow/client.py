"""weflow-server HTTP API 客户端（微信 4.x，默认 :5033）— 封装所有通信细节。

参考 qqflow（引导注册 + 503 就绪门控）与 weflow-legacy（WeFlow API 契约形状）。

用法:
    client = WeFlowClient(base_url="http://127.0.0.1:5033", api_token="xxx",
                          wxid="wxid_...", db_path="...", db_keys={...},
                          img_aes_key="...", img_xor_key="...")
    await client.ensure_ready()          # 健康检查 + 账号注册（客户端驱动）
    sessions = await client.fetch_sessions()
    resp = await client.fetch_messages(talker="...", start_ts=..., limit=500)
    async for event in client.stream_events():
        ...
"""

import asyncio
import logging
import time as time_module
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired, TypedDict, cast

import httpx
import weflow_sdk
from weflow_sdk import Client as WeFlowSdkClient

from briefdesk.logger import fmt_dur
from briefdesk.masking import clean_display_name
from briefdesk.plugins._sdk_base import ReadinessGate
from briefdesk.plugins.weflow.config import WeFlowSettings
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

# ── weflow-server API 数据类型 ──


class WeFlowEvent(TypedDict):
    """SSE 推送的原始事件（data 行的 JSON 载荷）。

    只有 message.new 参与管道（见 normalize.pre_filter_sse），其余全部丢弃：
    - ready：连接基线，载荷实测为 `{"status":"ok"}`——**不含 event 键**
      （事件名只在 SSE 的 `event:` 帧头，本客户端只解析 data 行故读不到），
      因此在 pre_filter_sse 的事件类型分支被丢弃；
    - sync：水位基线/重基通知（`{event, watermarks[]}`），无消息体；订阅端
      滞后（broadcast 缓冲被覆盖）时服务端补发一帧携带**当前真实水位**的
      sync（不占用总线序号，避免其他客户端跳号），客户端可据此重新增量拉取；
    - message.revoke：撤回，显式丢弃。

    v0.3.0 起 message.new 另携带 `media` 元数据（见下），本客户端只取消息
    字段，媒体字节仍走 REST `media=1` 导出回查（normalize_sse 按
    `media.type` 预检跳过非图片类型的无效回查）。
    """

    event: Literal["ready", "message.new", "message.revoke", "sync"]
    sessionId: str
    # 与 REST 的 sessionType 同源（store::SessionKind::as_str）；会话不在索引时
    # 上游兜底为 "other"。normalize 只判 group，其余一律按非群处理
    sessionType: Literal["group", "private", "official", "other"]
    groupName: str  # 仅群聊；缺失时省略
    rawid: str  # 消息 serverId（字符串），跨路径去重键
    sourceName: str  # 发送者昵称；缺失时省略
    content: str
    timestamp: int  # 秒级 Unix
    media: dict | None  # v0.3.0 起：媒体元数据 {type, fileName, md5}，仅图片/语音/
    # 视频/表情消息携带，否则 null 或缺键。**纯元数据**——不含 url/localPath
    # （字节走 REST `/api/v1/messages?media=1` 导出），也绝不含解密密钥；
    # normalize_sse 用它预检 [图片] 回查（type != "image" 时跳过）


class WeFlowSession(TypedDict):
    """会话（原生格式；sessionType 权威，chatlab 的 type 实测不可靠）。"""

    username: str  # 会话 id：群=群号/群 id，私聊/公众号=wxid 或 gh_
    displayName: str
    sessionType: str  # "group" / "private" / "official" / "other"（权威）
    type: int  # 数字类型（兜底，SessionKind 枚举序：private=0/group=1/official=2/other=3）
    messageCount: int
    summary: str
    unreadCount: int
    lastTimestamp: int


class WeFlowContact(TypedDict):
    """联系人。"""

    username: str
    displayName: str
    nickname: str
    remark: str
    alias: str
    avatarUrl: str
    type: str


class WeFlowMedia(TypedDict):
    """消息媒体元数据（可解析媒体的消息恒有；导出字段仅 media=1 时填充）。

    上游 `message_json` 恒下发 type/fileName/md5 与空串 url/localPath；
    media=1 且该条导出成功时，导出流水线回填 url/localPath 并补 exported=true
    （未导出的消息无 exported 键，故声明为 NotRequired，访问一律按 get）。
    """

    type: Literal["image", "voice", "video", "emoji", "file"]
    fileName: str
    md5: str
    url: str  # 完整下载 URL（含 ?access_token= 查询参数；未导出时为空串）
    localPath: str  # 导出后的本地绝对路径；未导出时为空串
    exported: NotRequired[bool]  # 仅导出成功时出现


class WeFlowMessage(TypedDict):
    """REST API 返回的消息。"""

    serverId: str  # 消息唯一 id（字符串，SSE rawid 同值）—— msg_id 来源
    localId: int  # rowid 数字
    localType: int  # 1 = 文本, 3 = 图片, 34 = 语音, 0x500000031 = 文章卡片, 0x3900000031 = 引用回复
    baseType: NotRequired[int]  # localType 低 32 位基础类型（上游原生面拆出）
    appmsgSubtype: NotRequired[int | None]  # localType 高 32 位 appmsg 子类型
    createTime: int  # 秒级 Unix
    sortSeq: int  # 上游同秒排序键（正序回填 tie-breaker）
    isSend: int  # 0 = 收到, 1 = 自己发送
    senderUsername: str  # 发送者 wxid（稳定去重键）
    senderName: str  # 上游已解析的发送者显示名：备注 > 昵称 > wxid（index
    # 期由全局 contacts 算出，无群名片 —— 上游 group_cards 从未被写入）。
    # 与 SSE sourceName 同值；退化为 wxid 时由下游回退 contacts
    content: str  # 解析后文本（媒体消息为 [图片]/[语音] 等占位符）
    rawContent: str  # 原始内容（文章卡片为 <msg><appmsg> XML）
    parsedContent: str
    replyToMessageId: NotRequired[str | None]  # 被回复消息的 serverId（无引用时省略或为 None）
    quote: NotRequired[dict | None]  # {platformMessageId, sender, accountName, content, type}
    media: WeFlowMedia | None  # 可解析媒体时携带（导出字段见 WeFlowMedia）


class WeFlowMessagesResponse(TypedDict):
    """GET /api/v1/messages 的完整信封。"""

    success: bool
    talker: str
    count: int
    hasMore: bool
    messages: list[WeFlowMessage]
    media: dict | None  # {count, enabled, exportPath}


class WeFlowContactsResponse(TypedDict):
    contacts: list[WeFlowContact]


logger = logging.getLogger(__name__)

# 媒体下载大小上限：防止异常/恶意上游返回超大文件造成内存放大
_MAX_MEDIA_BYTES = 20 * 1024 * 1024

# 按消息回查 REST（SSE 图片 mediaUrl）的单页条数：倒序响应下目标消息之后
# 120s 窗口内的新消息会把它挤出首页，50 条在刷屏场景不够，放宽到 200
_LOOKUP_LIMIT = 200


class WeFlowNotReadyError(SourceError):
    """weflow-server 尚未就绪（503 就绪门控：无账号或正在建索引），瞬态。

    调用方（poller/runtime）捕获后应静默跳过，不视为错误。
    """


class WeFlowAccountMismatchError(SourceError):
    """weflow-server 绑定的是**另一个** wxid，不是本地配置的那个。

    刻意不继承 WeFlowNotReadyError：后者是启动期瞬态、poller 会静默跳过本轮，
    而账号不符是稳态故障 —— 得有人去改配置或注销占用方，必须冒泡到
    lastError 让前端可见，否则会静默入库他人的消息。
    """


class WeFlowClient(SourceClient):
    """封装所有 weflow-server API HTTP 通信。"""

    name = "weflow"  # 源标识，SourceClient 契约成员
    connection_status: ConnectionStatus = "offline"

    def __init__(
        self,
        base_url: str,
        api_token: str,
        wxid: str = "",
        db_path: str = "",
        db_keys: dict[str, str] | None = None,
        img_aes_key: str = "",
        img_xor_key: str = "",
        *,
        sse_read_timeout_ms: int | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_token = api_token
        self._wxid = wxid
        self._db_path = db_path
        self._db_keys = db_keys or {}
        self._img_aes_key = img_aes_key
        self._img_xor_key = img_xor_key
        # SSE 读超时（毫秒）：缺省读 WEFLOW_SSE_READ_TIMEOUT_MS。
        # 上游每 25s 发 ping 保活；半开连接下若无读超时，stream_events 的
        # aiter_lines 会永久阻塞，重连循环永远得不到控制权（监听静默死亡）
        if sse_read_timeout_ms is None:
            sse_read_timeout_ms = WeFlowSettings().sse_read_timeout_ms
        self._sse_read_timeout_s = sse_read_timeout_ms / 1000
        # 运行期消费 vendor SDK（随包分发的镜像，见 vendor/README.md）：
        # REST / 分页 / 媒体 / 错误分类都由 SDK 负责，插件只保留业务逻辑
        # （身份闸门、去重、归一化）。**SSE 是个例外**：SDK 的 watch() 自带
        # 重连循环，没有「每次建连成功」的接缝，而本插件的身份闸门要求每次
        # 建连强制重检（POLL_INTERVAL_SECONDS=0 时那是唯一一道闸门）——
        # 换掉它只会弱化安全属性，因此 SSE 仍由本类自持。
        self._sdk: WeFlowSdkClient | None = None
        # 共享就绪门控：状态机本体（健康分诊/身份闸门/注册分诊）在
        # _sdk_base.ReadinessGate；HTTP 细节以回调注入（方法见下）。
        self._gate = ReadinessGate(
            owner=self,
            health_attr="fetch_health",
            accounts_attr="fetch_accounts",
            register_attr="_register_via_gate",
            log_errors_attr="_log_account_errors",
            identity_attr="_check_bound_identity",
            register_desc_attr="_register_desc",
            version_label="weflow-server",
            log=logger,
        )

        # 上游版本号（/health 的 version）：首次就绪时记一条日志，便于排查
        # 「下游按新契约调用、上游还是旧二进制」的错配
        self._logged_version: str | None = None
        self.connection_status = "offline"

    def sse_timeout(self) -> httpx.Timeout:
        return make_sse_timeout(self._sse_read_timeout_s)

    # ── 内部 ──

    def _api(self) -> WeFlowSdkClient:
        """共享的 vendor SDK 客户端（懒初始化）。"""
        if self._sdk is None:
            self._sdk = WeFlowSdkClient(
                self._base_url, self._api_token, timeout=30.0
            )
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

        SDK 的错误面是 (status, url)，而插件的调用方（poller/runtime）按
        「503 = 瞬态、静默跳过本轮」与「其余 = 错误」两档处理，这里保持那个
        契约：503 → 复位共享门控 + WeFlowNotReadyError；404 且 not_found_ok
        → None；其余非成功状态 → RuntimeError。

        ``with_connect_retry`` 仍包一层：连接级重试是三源共享的 briefdesk
        策略，不属于 SDK 的协议语义。
        """
        start = time_module.perf_counter()
        try:
            result = await with_connect_retry(fn)
        except weflow_sdk.StatusError as exc:
            if exc.status == 503:
                # 就绪门控（瞬态）：失效记忆化标志——服务端重启（内存态注册表
                # 丢失）后，下一轮 ensure_ready 会重新健康检查 + 引导注册。
                # 复位不会引发注册风暴：下一轮先查 /health，索引期看到
                # indexing 良性态即返回，且上游注册已幂等。
                logger.debug("%s → 503（服务端索引期，瞬态）", what)
                self._gate.reset()
                raise WeFlowNotReadyError(
                    f"weflow-server 尚未就绪（503）: {exc}"
                ) from exc
            if not_found_ok and exc.status == 404:
                return None
            raise RuntimeError(f"WeFlow API error: {exc.status} on {what}") from exc
        logger.debug(
            "%s → ok (%s)", what, fmt_dur(time_module.perf_counter() - start)
        )
        return result

    # ── 账号引导 ──

    async def fetch_health(self) -> dict[str, Any]:
        """健康检查（免鉴权）。

        返回 {status, version, account}：
        - status：ok（已绑定账号且 ready）/ starting（未注册 / 建索引中 / error）；
        - account：标量阶段 unregistered / indexing / ready / error。
        未注册时也返回 200（status=starting，account=unregistered）。

        本接口**不列出账号**（v0.5.0 起）：它免鉴权，账号清单会向任意调用方泄露
        本机存在哪些账号。明细在需鉴权的 GET /api/v1/accounts（见 fetch_accounts）。
        """
        health = await self._sdk_call(self._api().health, what="/health")
        return health.model_dump(by_alias=True)

    async def register_account(self) -> tuple[str, str]:
        """POST /api/v1/accounts 注册账号（客户端驱动启动），返回 (state, status)。

        - state：本次注册结果 —— accepted（已受理，开始后台构建）/
          already_ready（账号已就绪）/ in_progress（正在构建中）/
          account_conflict（服务端已绑定另一个 wxid，被拒）；
        - status：账号状态机值 —— awaiting_key / indexing / ready / error。
          account_conflict 时上游不下发 status，此处为 "unknown"。

        注册幂等（上游 v0.3.0 起）：重复注册**同一** wxid 且已 ready/indexing 时
        不会重建索引、不中止 watcher，直接返回现有句柄；仅 error/awaiting_key 会
        被替换重建（密钥或路径填错后重新注册即可自愈）。上游 v0.5.0 起强制单账号：
        换 wxid 必须先注销，否则回 account_conflict（冲突判定在密钥校验之前）。

        `account_conflict` 在此就地抛 WeFlowAccountMismatchError —— 这里本来就
        持有整个响应 JSON，能把 occupied_by 一并带进错误消息；返回值形状不变。
        """
        payload: dict[str, Any] = {"wxid": self._wxid}
        if self._db_path:
            payload["db_path"] = self._db_path
        if self._db_keys:
            payload["keys"] = self._db_keys
        if self._img_aes_key:
            payload["img_aes_key"] = self._img_aes_key
        if self._img_xor_key:
            payload["img_xor_key"] = self._img_xor_key
        outcome = await self._sdk_call(
            lambda: self._api().register(payload), what="/api/v1/accounts"
        )
        state = outcome.state or "unknown"
        if state == "account_conflict":
            data = outcome.body
            # 上游强制单账号绑定；重试不会自愈，得由人去注销占用方或改配置。
            raise WeFlowAccountMismatchError(
                f"注册被拒：weflow-server 已绑定 "
                f"{data.get('occupied_by') or '另一个账号'}"
                f"（状态 {data.get('occupied_status') or '未知'}），"
                f"本地配置为 {self._wxid}；"
                f"请修正 WEFLOW_WXID，或 DELETE /api/v1/accounts/{{占用方wxid}} 后重试"
            )
        # 注册响应是**多形状**的（accepted/in_progress/already_ready 带 status，
        # 冲突与 mismatch 不带）：SDK 把共同字段类型化，其余留在 outcome.body。
        return state, outcome.status or "unknown"

    def _bound_account(self, accounts: list[dict]) -> dict | None:
        """取持有绑定的那条账号明细；上游强制单账号，最多一条。

        判据与上游 bound_account() 一致：**排除** awaiting_key —— weflow 的
        account_views() 会把启动扫描发现但未注册的账号也合成进明细列表
        （state=awaiting_key），那些不代表绑定。上游若新增状态值，这种写法
        默认把它当"已占用"，是保守的那一侧。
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
        bound_wxid = str(bound.get("wxid", ""))
        if bound_wxid == str(self._wxid):
            return True
        raise WeFlowAccountMismatchError(
            f"weflow-server 已绑定另一个账号 {bound_wxid or '<未知>'}"
            f"（状态 {bound.get('state')}），本地配置为 {self._wxid}；"
            f"请修正 WEFLOW_WXID，或注销占用方后重启服务端"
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

        状态机本体在共享基座：健康阶段分诊、绑定账号身份闸门、良性/被拒
        态的注册分诊两平台同构（_sdk_base.ReadinessGate），本类构造时把
        HTTP 细节（健康检查、明细、自持注册、根因诊断、身份比对）与注册前
        日志的平台描述（_register_desc）注入。
        """
        await self._gate.ensure_ready(force=force)

    async def _register_via_gate(self) -> tuple[str, str | None]:
        """自持注册：返回 (state, status) 供门控分诊。

        account_conflict 由 register_account 就地抛 Mismatch（它持有
        occupied_by，消息更有诊断价值）；网络失败原样冒泡（不记忆化）。
        """
        state, status = await self.register_account()
        return state, status

    def _register_desc(self) -> str:
        """门控「注册前 INFO」的平台描述（迁移前本插件自己打的原文案）。

        身份上下文只有插件有（门控跨平台），以回调供词；纯字符串拼接，
        不做 IO，不可能失败。
        """
        return (
            f"注册账号 wxid={self._wxid}"
            f" (db_path={self._db_path or '<默认>'},"
            f" keys={len(self._db_keys)} 个库)"
        )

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
                    a.get("wxid") or "<未知>",
                    a["error"],
                )

    async def fetch_accounts(self) -> list[dict]:
        """GET /api/v1/accounts —— 账号明细（诊断用，需鉴权）。

        /health 只报一个标量阶段；出错的具体原因（error 字段）、消息数与服务端
        实际读取的 db_storage 只在这里。除绑定账号外还含启动扫描发现但未注册的
        账号（awaiting_key），故判定绑定方须排除该状态（见 _bound_account）。

        **也是身份判定的快路**：/health 刻意不含账号身份，要确认服务端绑的是不是
        本地配置的账号，只能靠这里的 wxid 字段（见 ensure_ready 的身份闸门）。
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
        不翻页只能拿到前 100 条且无任何错误提示（实测真实账号 4533 条），
        截断外的发送者显示名会退化成 wxid。传大 limit 只是把天花板抬到上游
        硬上限 10000，仍是猜值；翻页才是取尽。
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

    # 不再有 fetch_group_members：该接口的 groupNickname 出自 store.group_cards，
    # 而上游全仓（含测试）没有任何一处写入该字段 —— 两个 Store 构造点都是
    # Default::default() 的恒空 HashMap。实测最近活跃 5 群 208 名成员，
    # groupNickname 非空 0 条；其 displayName 走 sender_display()，群名片分支
    # 恒落空后掉到 contacts.display_name()，与消息自带 senderName 在
    # index.rs 的算法逐字相同。实测 974 条消息两者 974 条同值，纯冗余。

    async def fetch_sessions(self) -> list[WeFlowSession]:
        """获取所有会话列表（原生格式，sessionType 权威，按 offset 翻页取尽）。

        上游 limit 默认 100，不翻页只会发现最近活跃的 100 个会话；上游
        v0.3.0 提供 offset 与 (lastTimestamp, username) 全序稳定排序，故经
        fetch_all_pages 翻页取尽（与 fetch_contacts 同模式）。
        page_size=10000 = 上游 limit 硬上限：典型规模（<10000 会话）一个
        请求即取尽，与旧「显式大 limit」实现请求数相同；旧上游若忽略
        offset，共享「本页无新增」防御立即告警终止，停在 10000 条——
        即旧实现行为，零回退。
        chatlab 格式的 type 实测不可靠（official 会话也返回 private），
        故用原生格式的 sessionType 判定会话类型。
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
        start_ts: int | None,
        limit: int = 500,
        offset: int = 0,
        media: bool = False,
        not_found_ok: bool = False,
    ) -> WeFlowMessagesResponse:
        """获取指定会话的历史消息（返回完整信封，含 hasMore）。

        上游按 createTime 过滤，start 为闭区间下界（createTime >= start 的消息
        均返回，实测含边界）；响应按时间倒序。翻页用 offset 递增至 hasMore=False。

        Args:
            talker: 会话 ID
            start_ts: 起始时间（秒级 Unix 时间戳，含边界）；None 不过滤
            limit: 单页返回条数
            offset: 分页偏移
            media: 是否导出媒体（图片等），为 True 时附加 media=1&image=1，
                消息对象 media 字段携带 url
            not_found_ok: 会话不存在（404，如 brandsessionholder 等无消息的
                系统会话）时返回空信封而非抛错；轮询路径应传 True

        无空结果重试：weflow-server 0.5.x 无「刚入库查不到」竞态（该兜底是
        legacy 上游的历史行为，其 client 保留实现）。
        """
        page = await self._sdk_call(
            lambda: self._api().list_messages(
                talker,
                start=str(start_ts) if start_ts is not None else None,
                limit=limit,
                offset=offset,
                media=media,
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
                "media": None,
            }
        return data

    async def _lookup_message(
        self, talker: str, rawid: str, ts: int, media: bool
    ) -> WeFlowMessage | None:
        """按 serverId 回查 REST 获取消息原始对象。

        用 timestamp 缩小查询范围（start=ts-120 起，客户端再按 ±120s 过滤），
        在返回的消息中匹配 serverId == rawid。回查无重试：miss 是常见路径，
        不应在监听/回填热路径上为空结果白付重试延迟（legacy 上游的
        retry_on_empty 竞态兜底不适用于 weflow-server 0.5.x）。
        """
        start_ts = int((datetime.fromtimestamp(ts, tz=UTC) - timedelta(seconds=120)).timestamp())

        try:
            resp = await self.fetch_messages(
                talker, start_ts, limit=_LOOKUP_LIMIT, media=media,
            )
        except Exception as e:
            # 仅 DEBUG：调用方（SSE 监听器）fail-open 并记 WARNING，此处再打
            # WARNING 就是同一次失败的第二条同级日志。与 qqflow 客户端一致。
            logger.debug("回查消息失败: %s", e)
            raise

        window = 120
        for m in resp.get("messages", []):
            if str(m.get("serverId", "")) != rawid:
                continue
            ct = m.get("createTime", 0)
            if abs(ct - ts) > window:
                continue
            return m
        return None

    async def fetch_message_media(self, talker: str, rawid: str, ts: int) -> str | None:
        """通过 rawid 回查 REST（media=1），获取图片消息的媒体相对路径。

        SSE 事件不含媒体信息，需要回查 REST。用 timestamp 缩小查询范围
        （前后各 120s），在返回的消息中匹配 serverId == rawid。

        Returns:
            媒体相对路径（如 "{talker}/images/xxx.jpg"）或 None
        """
        m = await self._lookup_message(talker, rawid, ts, media=True)
        if m is None:
            return None
        media = m.get("media")
        if media is not None and media.get("type") == "image" and media.get("url"):
            return self._extract_media_path(str(media["url"]))
        logger.debug(
            "SSE 消息 %s media=%s 无图片 URL",
            rawid,
            media.get("type") if media else None,
        )
        return None

    # ── 媒体 ──

    @staticmethod
    def _extract_media_path(url: str) -> str | None:
        """从完整媒体 URL 提取相对路径（去掉 /api/v1/media/ 前缀与查询串）。

        "http://127.0.0.1:5033/api/v1/media/{talker}/images/abc.jpg?access_token=..."
        → "{talker}/images/abc.jpg"
        """
        idx = url.find("/api/v1/media/")
        if idx < 0:
            return None
        path = url[idx + len("/api/v1/media/"):]
        # 去掉查询串
        return path.split("?", 1)[0]

    def _build_media_url(self, path: str) -> str:
        """将媒体相对路径规范化为 weflow-server 完整 URL。

        按 base_url 的路径前缀拼接（三源共享助手 build_endpoint_url，与
        REST/SSE 同源）：base_url 应为服务根地址或反代子路径前缀，不要填
        完整端点路径、不要携带查询串。
        """
        return build_endpoint_url(self._base_url, f"/api/v1/media/{path.lstrip('/')}")

    async def download_media(self, path: str) -> bytes:
        """下载媒体文件原始字节（GET /api/v1/media/{path}，带鉴权）。

        404（媒体未导出/缓存被清理）/ 503（就绪门控）等非成功状态统一映射为
        MediaError，由 pipeline 跳过 OCR、server 代理映射为 404 兜底。

        Args:
            path: 媒体相对路径（normalize 从 media.url 提取）

        Returns:
            媒体文件原始内容

        Raises:
            MediaError: 网络错误或 weflow-server 返回非成功状态（cause 保留原异常）
        """
        start = time_module.perf_counter()
        try:
            data = await with_connect_retry(
                lambda: self._api().media_bytes_by_id(path)
            )
        except (weflow_sdk.ClientError, httpx.HTTPError) as e:
            # 非成功状态（未导出 404 / 就绪门控 503）与传输错误统一映射为
            # MediaError：pipeline 跳过 OCR，server 代理映射为 404 兜底。
            raise MediaError(f"media fetch failed: {path}") from e
        if len(data) > _MAX_MEDIA_BYTES:
            # 上限语义保留（防异常/恶意上游造成内存放大）。SDK 目前不接收
            # 上限参数，因此这是**事后**判定而不是边读边停——真正的提前
            # 中止需要在 SDK 上加 max_bytes（已登记，见 vendor 同步记录）。
            raise MediaError(f"WeFlow media too large: {path}")
        logger.debug(
            "媒体下载完成: %s (%d bytes, %s)",
            path,
            len(data),
            fmt_dur(time_module.perf_counter() - start),
        )
        return data

    # ── SSE 流 ──

    def _push_url(self) -> str:
        """SSE 推送地址：按 base_url 的路径前缀拼接（三源共享助手，与
        REST/媒体同源；base_url 应为服务根地址或反代子路径前缀）。"""
        return build_endpoint_url(self._base_url, "/api/v1/push/messages")

    async def stream_events(self) -> AsyncIterator[WeFlowEvent]:
        """SSE 实时消息流 — 异步迭代器，持续产出解析后的 JSON 事件。

        用法:
            async for event in client.stream_events():
                process(event)

        连接失败（非 2xx，含 503）时置 offline 并正常返回，
        由监听器的退避重连循环处理。
        连接成功（HTTP 200）后会强制重做一次就绪检查/引导注册，自愈
        服务端重启导致的注册表丢失（注册幂等 + 先查 /health，已就绪账号
        只会命中健康检查短路，不会触发索引重建）。
        """
        logger.debug("SSE 连接中...")
        self.connection_status = "reconnecting"

        # SSE 需要独立的客户端：写/池不限，但保留可配置的读超时
        # （上游 25s ping 保活）以自愈半开连接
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
                    # 已恢复的可靠信号，强制重做一次就绪检查 + 引导注册。
                    # 失败仅告警不阻断流：业务 503 由 _sdk_call 复位就绪门控、下轮
                    # ensure_ready 自愈，重连由监听器退避循环兜底。
                    try:
                        await self.ensure_ready(force=True)
                    except WeFlowAccountMismatchError:
                        # 账号不符不是「自愈尽力而为」能兜的：继续读流就是在收他人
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
                        yield cast(WeFlowEvent, event)

            except httpx.RequestError as e:
                logger.warning("SSE 连接错误: %s", e)
                self.connection_status = "offline"
            except asyncio.CancelledError:
                self.connection_status = "offline"
                raise

        self.connection_status = "offline"
        logger.info("SSE 流结束")

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        if self._sdk is not None:
            await self._sdk.aclose()
            self._sdk = None
