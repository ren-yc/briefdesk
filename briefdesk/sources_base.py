"""消息源抽象（核心契约模块）— 客户端能力契约、监听器契约与已装配源单元。

`SourceClient` 是 pipeline / server 依赖的最小客户端契约：新消息源
实现本协议（name、connection_status、download_media、close）即可被
系统消费。`RealtimeListener` 是实时监听器的生命周期契约：插件包内的
监听器实现本协议，server 只依赖协议不依赖具体源。
`SourceRuntime` 是已装配消息源单元：main 通过它编排启动/关闭与轮询
同步——**新增消息源 = 实现 SourceRuntime 并以插件发布**（briefdesk/plugins/*，
entry point 组 briefdesk.plugins；消息源为可选插件，启用走 PLUGINS 显式
列表或设置页「插件」面板开关）。
轮询拉取等源特有的控制流留在各插件包内。
"""

import asyncio
import json
import logging
import time as time_module
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any, Literal, Protocol

import httpx

from briefdesk.burst import (
    BURST_MAX_CHARS,
    BURST_MAX_MESSAGES,
    BURST_MAX_WAIT_SECONDS,
    burst_sender_key,
    can_participate_in_burst,
)
from briefdesk.config import config
from briefdesk.logger import fmt_dur
from briefdesk.types import InternalMessage, PollResult, SessionInfo

logger = logging.getLogger(__name__)

# 连接状态取值(消息源内部维护,如实时连接建立/断开时更新)
type ConnectionStatus = Literal["online", "reconnecting", "offline"]

# 实时批回调(插件包内的实时监听器把攒批后的消息交给应用层处理)
type BatchHandler = Callable[[list[InternalMessage]], Coroutine[Any, Any, None]]

# 应用层提供的已处理查询端口:输入候选 msg_ids,返回其中已处理的子集
type ProcessedQuery = Callable[[list[str]], Coroutine[Any, Any, set[str]]]

#: 连接阶段失败的判据：拒连与连接超时在 httpx 中平级（不是父子），必须并列列出。
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)


def _connect_error(exc: BaseException) -> httpx.TransportError | None:
    """在异常链里找连接类失败：找到返回它，否则返回 None。

    为什么顺链查找而不是直接 except：vendor SDK 从 0.9.0 起把所有传输失败
    包进自己的错误树（raise TransportError(...) from exc）。于是
    except (httpx.ConnectError, httpx.ConnectTimeout) 在「HTTP 由 SDK 承载」
    的源（weflow / qqflow）上**永不命中**：连接级重试静默失效——失败模式是
    上游重启窗口里第一次拒连直接冒泡成 lastError，重试次数为 0，测试不红、
    日志不报错，只是少了几次本该发生的重试。自持 httpx 的旧源
    （weflow-legacy）仍直接抛 httpx 异常，两条路径都必须认。

    只沿 __cause__（显式 raise ... from）走，不走 __context__：后者是「处理某
    异常期间又起了另一个异常」的偶然关系，会把无关失败误判成可重试，在轮询
    热路径上白付退避延迟。id 集合防自引用环。
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _CONNECT_ERRORS):
            return current
        current = current.__cause__
    return None


async def with_connect_retry[T](
    request_fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay: float = 0.5,
) -> T:
    """对连接类失败（httpx.ConnectError / ConnectTimeout）做短退避重试。

    目的：覆盖上游（qqflow-server / WeFlow）TCP 暂未监听的启动竞态与
    运行期瞬断——SSE 有自带退避重连，REST 侧此前零重试，一次拒连即
    冒泡到 poll_cycle 写 lastError。重试只在连接阶段失败时发生：
    - 不重试 HTTP 状态错误（4xx/5xx 由调用方语义处理；
      qqflow 503 就绪门控走 QqFlowNotReadyError，语义保持不变）；
    - 不用于 SSE 流（stream_events 已有监听器级退避重连）；
    - 每次重试新建请求调用（request_fn 无参工厂），天然重放。
    连接阶段的判定经 _connect_error 顺 __cause__ 链，因此 SDK 把拒连包进
    自己的错误树后重试照旧生效（回归见 tests/test_client_retry.py）。
    耗尽后原样上抛最后一次异常对象（即出 request_fn 的那个：SDK 承载 HTTP
    的源上是包好的 TransportError，其 __cause__ 仍是原 httpx 异常——错误对象
    与堆栈保留，poll_cycle 的 lastError 行为不变）。
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    delay = base_delay
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await request_fn()
        except Exception as e:  # 只拦连接类失败（判定见 _connect_error），其余原样上抛
            if _connect_error(e) is None:
                raise
            last_error = e
            if attempt < attempts:
                logger.debug(
                    "连接失败（第 %d/%d 次），%.1fs 后重试: %s",
                    attempt,
                    attempts,
                    delay,
                    e,
                )
                await asyncio.sleep(delay)
                delay *= 2
    # 耗尽（attempts >= 1 保证循环至少执行一次）：上抛最后一次连接异常
    assert last_error is not None
    raise last_error


def make_sse_timeout(read_timeout_s: float) -> httpx.Timeout:
    """SSE 长连接超时：连接 10s、读超时可配置、写/连接池不限。

    ReadTimeout 是 httpx.RequestError 的子类：会被 stream_events 的既有
    except 捕获置 offline 并正常结束生成器，由监听器的退避重连循环接管
    ——半开连接自愈的关键路径。write=None/pool=None 对一次性单请求的
    SSE 专用客户端无争用面。
    """
    return httpx.Timeout(
        connect=10.0,
        read=read_timeout_s,
        write=None,
        pool=None,
    )


# 三源 stream_events 共享的未消费缓冲上限（预防性加固）：畸形
# 无换行流会让 buffer 无限膨胀。超限记 WARNING 并结束本次流，交给既有
# 重连退避（上游恢复后自愈）。
MAX_SSE_BUFFER_BYTES = 1 << 20


async def iter_sse_data_events(
    resp: httpx.Response,
    *,
    log: logging.Logger,
    max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
) -> AsyncIterator[dict[str, Any]]:
    """按 SSE 规范切帧并产出 `data:` 行的 JSON 对象（三源共用）。

    - 只把 LF 当行结束符，行尾多余的 CR 剥掉（兼容 CRLF）；U+0085/U+2028/U+2029
      等 `str.splitlines` 会当作换行的字符不再拆行——httpx 的 aiter_lines 走
      splitlines 语义，会把含这些字符的 JSON 拆断（上游 serde_json 不转义非 ASCII，
      真库复现：两条事件只收到一条）。
    - 空行为事件边界；`id:` / `event:` / `:` 注释行忽略；每个 `data:` 行单独
      解析并逐个产出（与此前行为一致，上游每帧恰一行 data）。
      **与 vendor SDK 的口径差异（刻意保留）**：`weflow_sdk`/`qqflow_sdk` 的
      `_parse_sse_block` 把同帧多条 `data:` 行按 SSE 规范以 LF 拼接成**一个**
      载荷再解析；本函数逐行解析并**逐个产出**事件。上游每帧恰一行 data，
      今日三种实现（含 SDK 旧版「只留末行」）等价；若上游改为多行 data，
      这里产出多个事件、SDK 产出一个，届时须先裁定统一口径再改——本层服务
      三个消息源（含不在改造范围的老面），不可顺手统一。
    - 缓冲超过 max_buffer_bytes → 记 WARNING「SSE 缓冲超限」并结束生成器，交给
      监听器的退避重连。计量口径是**帧内累计字节**（已切出、尚未成帧的行 +
      未切行的残留），帧结束即归零：只量未切行的残留会漏掉「行连续但始终不
      出现空行」的畸形流——每行切出后缓冲就归零，上限永远撞不到（基线按累计
      喂入量计量，能抓到这一类）。代价是帧内累计超限的**合法**大帧同样会被
      掐断（真库实测正文最大 335 B，比 1 MiB 低三个数量级，实际不可达）。
      **与 vendor SDK 的口径差异（刻意保留）**：SDK 的 `watch` 上限**同时**约束
      单个完整帧（超限帧不交付、结束本次流退避重连）；本层维持既有口径——
      完整帧先产出、只对未成帧部分判超限。改本层会动三源共用实现，SDK 侧
      更严是给「上限」一个确定语义，两边理由各自成立，故只记录不统一。
    - JSON 解析失败记 WARNING（不打印内容，只打字节数）并跳过；非对象 JSON 同样跳过。

    产出类型为通用 dict：各源的 TypedDict 事件类型由调用点 cast 收敛
    （载荷就是上游 data 行的 JSON 对象）。
    """
    buffer = bytearray()
    pending_lines: list[bytes] = []
    pending_bytes = 0  # 帧内累计字节（含行尾 LF）；帧结束归零
    async for chunk in resp.aiter_bytes():
        buffer.extend(chunk)
        while True:
            nl = buffer.find(b"\n")
            if nl < 0:
                break
            # 按字节切行不会撕裂多字节 UTF-8：0x0A 不会出现在多字节序列内部
            line = bytes(buffer[:nl]).rstrip(b"\r")
            del buffer[: nl + 1]
            if line:
                pending_lines.append(line)
                pending_bytes += len(line) + 1
                continue
            # 空行 = 帧结束
            for raw_line in pending_lines:
                if not raw_line.startswith(b"data:"):
                    continue
                payload = raw_line[5:]
                if payload.startswith(b" "):
                    payload = payload[1:]
                try:
                    event = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    log.warning("SSE 数据行 JSON 解析失败，跳过（%d 字节）", len(payload))
                    continue
                if isinstance(event, dict):
                    yield event
                else:
                    log.warning("SSE 数据行不是 JSON 对象，跳过")
            pending_lines.clear()
            pending_bytes = 0
        # 超限判定放在切帧之后：完整帧先产出，再对尚未成帧的部分判超限
        # （畸形流才会走到这里），与此前 aiter_lines 版本语义一致。
        # 必须把 pending_lines 的累计字节一并计入：只量 buffer 时，「行连续但
        # 无空行」的畸形流每行切出即归零、永远撞不到上限（基线能抓到）。
        if pending_bytes + len(buffer) > max_buffer_bytes:
            log.warning(
                "SSE 缓冲超限（>%d 字节，疑似畸形流），结束本次流等待重连",
                max_buffer_bytes,
            )
            return


def build_endpoint_url(base_url: str, path: str) -> str:
    """按 base_url 的路径前缀拼接端点（三源共享，REST/SSE/媒体同源语义）。

    行为：保留 scheme/host/port；base 的路径前缀（反代子路径部署）原样保留，
    base 若带查询串也原样保留（区别于 `httpx.URL.join` 的绝对路径 join 语义——
    后者会替换掉 base 的路径前缀，曾导致 REST 走相对路径合并而
    SSE/媒体 404 的三路口径分叉）。

    调用方契约：base_url 应是服务根地址或反代子路径前缀，**不要**填查询串
    （配置文档均按此约束）或完整端点路径——保留查询串是实现行为，不是鼓励
    上游配置携带它；误配完整端点会产出坏 URL，由文档约束兜住。
    """
    base = httpx.URL(base_url)
    prefix = base.path.rstrip("/")
    return str(base.copy_with(path=f"{prefix}/{path.lstrip('/')}"))


# 列表端点单页条数：翻页的步长，不是总量上限。
# 上游（weflow-server / qqflow-server）对 limit 的硬上限为 10000。取 5000 的
# 依据是实测（qqflow 真实账号 23864 联系人）：page_size=1000 需 24 次请求
# 耗时 2376ms，5000 需 5 次请求 589ms（4 倍），10000 需 3 次 413ms（收益已很小）。
# 取 5000 兼顾三点：请求数少、单次响应不过大（约 5000×100B ≈ 500KB）、
# 仍低于上游硬上限，使分页路径在常规规模下真实生效而非退化为单页。
LIST_PAGE_SIZE = 5000

# 上游硬上限：仅用于**不支持 offset** 的端点（如安装版 WeFlow 的 contacts），
# 无法翻页时只能一次尽量多取。超过该数量仍会被上游静默截断。
LIST_MAX_LIMIT = 10000


async def fetch_all_pages(
    get: Callable[[str, dict[str, Any]], Awaitable[Any]],
    path: str,
    *,
    key: str,
    dedup_key: str = "username",
    page_size: int = LIST_PAGE_SIZE,
    extra_params: dict[str, Any] | None = None,
    upstream_version: str | None = None,
) -> list[Any]:
    """按 offset 翻页取完整列表（跨源共享，勿在插件包另立副本）。

    元素类型由调用方的上游契约决定（TypedDict 等），故返回 `list[Any]`；
    各调用方按其 TypedDict 形状消费（JSON 边界风格，与 `_get -> Any` 一致）。

    上游列表端点（contacts / sessions）的 `limit` 默认值很小（100），不翻页
    就只能拿到前 100 条且**没有任何错误提示**——截断外的联系人在下游退化为
    显示 UID。传大 limit 只是把天花板抬到上游硬上限（10000），仍是猜值；
    本函数按 `offset` 递增取到取尽为止。

    Args:
        get: 发请求的可调用（通常是 client._get 的包装），签名 (path, params)
        path: 列表端点路径
        key: 响应信封中承载列表的键（如 "contacts" / "sessions"）
        dedup_key: 列表项的唯一键，用于跨页去重
        page_size: 单页条数
        extra_params: 附加查询参数（如 keyword）
        upstream_version: 上游版本号，仅用于「疑似不支持 offset」的告警文案

    Returns:
        去重后的完整列表（顺序为上游返回顺序）

    终止条件按逐页检查顺序：
    1. 空页 / 缺列表键 → 无数据即止；
    2. **本页未带来任何新项** → 立即终止并告警。这一条是防御兜底：上游若
       忽略 `offset`（版本过旧），hasMore 恒 True、页恒满，下面的终止条件
       永不成立，循环会永远重复取第一页；
    3. 响应带 `hasMore` → 以它为准（确定信号）；
    4. 无 `hasMore` → 本页条数 < page_size 视为末页（旧上游兼容）。
    已知角落：末页恰逢整页重复且 `hasMore=False`（翻页期间上游数据变动
    把最后一条挤成全重复）会先触发 2 的告警，文案「可能不支持 offset」
    失真——终止与数据完整性不受影响，属可接受误报。
    """
    items: list[dict[str, Any]] = []
    seen: set[Any] = set()
    offset = 0
    # 守卫：正常规模（几千条）远达不到，纯防异常状态下的无界循环
    max_pages = 1000

    for page_no in range(max_pages):
        params: dict[str, Any] = {"limit": page_size, "offset": offset}
        if extra_params:
            params.update(extra_params)
        data = await get(path, params)
        if not data:
            break
        page = data.get(key) or []
        if not page:
            break

        new_count = 0
        for item in page:
            marker = item.get(dedup_key) if dedup_key else None
            if marker is not None:
                if marker in seen:
                    # 翻页期间上游数据变动导致的跨页重复（与 poller 的
                    # seen_server_ids 同理）
                    continue
                seen.add(marker)
            items.append(item)
            new_count += 1

        if new_count == 0:
            # 整页都是已见项：上游极可能忽略了 offset（版本过旧），
            # 再循环下去只会重复取同一页
            logger.warning(
                "%s 翻页无新增（offset=%d，本页 %d 条全部重复）：上游可能不支持 "
                "offset 参数%s，已按 %d 条截止——超出部分拿不到",
                path,
                offset,
                len(page),
                f"（上游版本 {upstream_version}）" if upstream_version else "",
                len(items),
            )
            break

        has_more = data.get("hasMore")
        if has_more is not None:
            if not has_more:
                break
        elif len(page) < page_size:
            # 旧上游无 hasMore：短页即末页
            break

        offset += len(page)
        if page_no == max_pages - 1:
            logger.warning(
                "%s 翻页达到守卫上限 %d 页（已取 %d 条），可能未取完",
                path,
                max_pages,
                len(items),
            )
    if len(items) > page_size:
        logger.debug("%s 翻页完成: %d 条", path, len(items))
    return items


def session_log_prefix(index: int, total: int, label: str) -> str:
    """会话级日志行首（形如 `  [3/12] 技术交流群: `）。

    三个轮询器（weflow/weflow-legacy/qqflow）都在会话循环里逐条打进度，
    行首的"第几个/共几个 + 群名"是它们唯一的定位信息，此前各自以 f-string
    重复拼接（5 处 × 3 个轮询器 = 15 份），缩进宽度与分隔符改一处就会漂移。
    收敛到此处后由调用方在会话循环开头算一次，作为 `%s` 首参传入——既保持
    日志惰性求值（见 pyproject 的 ruff G 组），也让 15 处共享同一份定义。

    行首两空格是有意的：它把会话明细压在所属轮询周期的摘要行之下，
    终端里形成一层可视缩进。
    """
    return f"  [{index}/{total}] {label}: "


class _FlushTicket:
    """同会话刷出任务的传递屏障票据（与 pipeline._CommitTicket 同语义）。

    `done` 完成恒代表「前驱已完成且本任务已结束或取消」。中间任务被取消时若
    `prev_done` 尚未完成，绝不直接放行后继，而是向 `prev_done` 挂载一次性回调
    在其完成时级联完成 `done` 并按对象身份清理尾表。
    """

    __slots__ = ("_released", "_tails", "done", "key", "prev_done")

    def __init__(
        self,
        tails: dict[tuple[str, str], asyncio.Future[None]],
        key: tuple[str, str],
        prev_done: asyncio.Future[None] | None,
        done: asyncio.Future[None],
    ) -> None:
        self._tails = tails
        self.key = key
        self.prev_done = prev_done
        self.done = done
        self._released = False

    def _finish(self) -> None:
        if not self.done.done():
            self.done.set_result(None)
        if self._tails.get(self.key) is self.done:
            self._tails.pop(self.key, None)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        prev = self.prev_done
        if prev is None or prev.done():
            self._finish()
            return
        prev.add_done_callback(lambda _fut: self._finish())


class _SessionBucket:
    """单会话实时防抖桶。

    `bucket_gen` 仅随新桶单调递增，负责约束 `max_wait_timer` 与 `idle_timer` 的桶身份；
    `idle_seq` 仅在同一桶内续发时递增，只校验最新静默周期、不干扰 `max_wait_timer`。
    """

    __slots__ = (
        "bucket_gen",
        "char_count",
        "idle_seq",
        "idle_timer",
        "max_wait_timer",
        "messages",
        "sender_key",
        "started_at",
    )

    def __init__(
        self,
        *,
        bucket_gen: int,
        sender_key: tuple[str, str],
        started_at: float,
    ) -> None:
        self.bucket_gen = bucket_gen
        self.idle_seq = 0
        self.sender_key = sender_key
        self.started_at = started_at
        self.messages: list[InternalMessage] = []
        self.char_count = 0
        self.idle_timer: asyncio.Task[None] | None = None
        self.max_wait_timer: asyncio.Task[None] | None = None


class BatchBuffer:
    """实时消息缓冲器：支持按 `(source, session_id)` 隔离防抖与旧计数模式退回。

    跨源共享（weflow/weflow-legacy/qqflow 三家监听器共用），勿在各插件包另立副本。
    - `REALTIME_BURST_DEBOUNCE_SECONDS > 0`（默认 25）：按会话隔离缓冲，同发送者连发在
      静默超时、换人、不可聚合消息到达、或触达条数（8）/字符（750，完整成员边界）/
      最长总等待（90s）硬上限时成组刷出，同会话经 `_FlushTicket` 保序；
    - `REALTIME_BURST_DEBOUNCE_SECONDS == 0`：退回既有 `REALTIME_BATCH_MAX_COUNT` /
      `REALTIME_BATCH_TIMEOUT_MS` 行为。
    """

    def __init__(self, on_flush: BatchHandler, *, source: str = ""):
        self._on_flush = on_flush
        self._source = source if isinstance(source, str) else ""
        # 兼容模式（debounce == 0）单桶状态
        self._buffer: list[InternalMessage] = []
        self._timer: asyncio.Task[None] | None = None
        self._started_at: float | None = None
        # 按会话隔离的防抖桶状态
        self._buckets: dict[tuple[str, str], _SessionBucket] = {}
        self._next_bucket_gen: int = 0
        # 同会话刷出传递屏障尾表：(source, session_id) → 最新刷出票据 Future
        self._flush_tails: dict[tuple[str, str], asyncio.Future[None]] = {}
        # in-flight 批处理任务跟踪：stop 后等待其收尾，避免关停竞态丢批
        self._inflight: set[asyncio.Task[None]] = set()

    @property
    def pending_messages(self) -> list[InternalMessage]:
        """返回当前全部尚未刷出的待发消息快照（只读诊断视图）。"""
        out: list[InternalMessage] = list(self._buffer)
        for bucket in self._buckets.values():
            out.extend(bucket.messages)
        return out

    def pending_msg_ids(self) -> set[str]:
        """返回当前所有尚未关闭的防抖桶内消息 ID 集合（供历史同步避让未闭防抖组）。"""
        ids: set[str] = set()
        for bucket in self._buckets.values():
            for msg in bucket.messages:
                if msg.msg_id:
                    ids.add(msg.msg_id)
        return ids

    def add(self, msg: InternalMessage) -> None:
        debounce = float(config.realtime_burst_debounce_seconds)
        if debounce <= 0:
            # 运行期若曾切入防抖桶（例如测试切换配置），先刷出避免残留
            for key in list(self._buckets):
                self._flush_bucket(key)
            if not self._buffer:
                self._started_at = time_module.perf_counter()
            self._buffer.append(msg)
            if len(self._buffer) >= config.realtime_batch_max_count:
                self._schedule_legacy_flush()
            elif self._timer is None:
                self._timer = asyncio.create_task(self._delayed_flush())
            return

        if self._buffer:
            self._schedule_legacy_flush()

        key = (msg.source or self._source, msg.session_id)
        if not can_participate_in_burst(msg):
            if key in self._buckets:
                self._flush_bucket(key)
            self._schedule_batch(
                key, [msg], started_at=time_module.perf_counter()
            )
            return

        sender_key = burst_sender_key(msg)
        assert sender_key is not None
        bucket = self._buckets.get(key)
        if bucket is not None and (
            bucket.sender_key != sender_key
            or bucket.char_count + 1 + len(msg.content) > BURST_MAX_CHARS
        ):
            self._flush_bucket(key)
            bucket = None

        if bucket is None:
            self._next_bucket_gen += 1
            bucket = _SessionBucket(
                bucket_gen=self._next_bucket_gen,
                sender_key=sender_key,
                started_at=time_module.perf_counter(),
            )
            self._buckets[key] = bucket

        bucket.messages.append(msg)
        if len(bucket.messages) == 1:
            bucket.char_count = len(msg.content)
        else:
            bucket.char_count += 1 + len(msg.content)

        if (
            len(bucket.messages) >= BURST_MAX_MESSAGES
            or bucket.char_count >= BURST_MAX_CHARS
        ):
            self._flush_bucket(key)
            return

        bucket.idle_seq += 1
        expected_gen = bucket.bucket_gen
        expected_seq = bucket.idle_seq
        if bucket.idle_timer is not None and not bucket.idle_timer.done():
            bucket.idle_timer.cancel()
        bucket.idle_timer = asyncio.create_task(
            self._idle_flush(key, expected_gen, expected_seq, debounce)
        )
        if bucket.max_wait_timer is None:
            max_wait = max(BURST_MAX_WAIT_SECONDS, debounce)
            bucket.max_wait_timer = asyncio.create_task(
                self._max_wait_flush(key, expected_gen, max_wait)
            )

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(config.realtime_batch_timeout_ms / 1000)
        self._schedule_legacy_flush()

    async def _idle_flush(
        self,
        key: tuple[str, str],
        expected_gen: int,
        expected_seq: int,
        delay: float,
    ) -> None:
        await asyncio.sleep(delay)
        bucket = self._buckets.get(key)
        if (
            bucket is not None
            and bucket.bucket_gen == expected_gen
            and bucket.idle_seq == expected_seq
        ):
            self._flush_bucket(key)

    async def _max_wait_flush(
        self,
        key: tuple[str, str],
        expected_gen: int,
        delay: float,
    ) -> None:
        await asyncio.sleep(delay)
        bucket = self._buckets.get(key)
        if bucket is not None and bucket.bucket_gen == expected_gen:
            self._flush_bucket(key)

    def _cancel_bucket_timers(self, bucket: _SessionBucket) -> list[asyncio.Task[None]]:
        current = asyncio.current_task()
        cancelled: list[asyncio.Task[None]] = []
        for timer in (bucket.idle_timer, bucket.max_wait_timer):
            if timer is not None and timer is not current and not timer.done():
                timer.cancel()
                cancelled.append(timer)
        bucket.idle_timer = None
        bucket.max_wait_timer = None
        return cancelled

    def _flush_bucket(self, key: tuple[str, str]) -> list[asyncio.Task[None]]:
        bucket = self._buckets.pop(key, None)
        if bucket is None:
            return []
        cancelled = self._cancel_bucket_timers(bucket)
        if bucket.messages:
            self._schedule_batch(
                key, bucket.messages, started_at=bucket.started_at
            )
        return cancelled

    def _schedule_legacy_flush(self) -> list[asyncio.Task[None]]:
        cancelled: list[asyncio.Task[None]] = []
        current = asyncio.current_task()
        if self._timer is not None:
            if self._timer is not current and not self._timer.done():
                self._timer.cancel()
                cancelled.append(self._timer)
            self._timer = None
        if self._buffer:
            batch = self._buffer[:]
            self._buffer.clear()
            started_at = self._started_at
            self._started_at = None
            self._log_flush(batch, started_at)
            task = asyncio.create_task(self._safe_legacy_flush(batch))
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
        return cancelled

    def _reserve_flush_ticket(self, key: tuple[str, str]) -> _FlushTicket:
        loop = asyncio.get_running_loop()
        prev = self._flush_tails.get(key)
        if prev is not None and (prev.get_loop() is not loop or prev.done()):
            prev = None
        done: asyncio.Future[None] = loop.create_future()
        self._flush_tails[key] = done
        return _FlushTicket(self._flush_tails, key, prev, done)

    def _schedule_batch(
        self,
        key: tuple[str, str],
        batch: list[InternalMessage],
        *,
        started_at: float | None,
    ) -> asyncio.Task[None]:
        self._log_flush(batch, started_at)
        ticket = self._reserve_flush_ticket(key)
        task = asyncio.create_task(self._safe_flush(ticket, batch))
        self._inflight.add(task)

        def _on_done(t: asyncio.Task[None]) -> None:
            self._inflight.discard(t)
            # 即使 task 在首次调度前即被取消、未能进入 _safe_flush 的 finally，
            # 仍在此幂等释放票据（前驱未完成时挂回调传递，绝不卡死后继）
            ticket.release()

        task.add_done_callback(_on_done)
        return task

    async def _safe_legacy_flush(self, batch: list[InternalMessage]) -> None:
        try:
            await self._on_flush(batch)
        except Exception:
            logger.exception("批处理失败（%d 条，下轮回填重试）", len(batch))

    async def _safe_flush(
        self, ticket: _FlushTicket, batch: list[InternalMessage]
    ) -> None:
        """同会话传递屏障下的安全刷出包装：业务异常记日志不外抛，取消正常传播。"""
        try:
            if ticket.prev_done is not None:
                # prev_done 仅经 set_result(None) 终结，shield 防止反向取消前驱；
                # 此处若抛出 CancelledError 必来自当前任务自身取消，直接传播。
                await asyncio.shield(ticket.prev_done)
            try:
                await self._on_flush(batch)
            except Exception:
                logger.exception("批处理失败（%d 条，下轮回填重试）", len(batch))
        finally:
            ticket.release()

    async def flush(self) -> None:
        """冲刷全部残余缓冲并等待所有 in-flight 批处理收尾（stop 后由 drain 任务调用）。"""
        cancelled_timers: list[asyncio.Task[None]] = []
        cancelled_timers.extend(self._schedule_legacy_flush())
        for key in list(self._buckets):
            cancelled_timers.extend(self._flush_bucket(key))
        if cancelled_timers:
            await asyncio.gather(*cancelled_timers, return_exceptions=True)
        while True:
            pending = [t for t in self._inflight if not t.done()]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    def _log_flush(
        self, batch: list[InternalMessage], started_at: float | None = None
    ) -> None:
        wait = time_module.perf_counter() - (
            started_at if started_at is not None else time_module.perf_counter()
        )
        logger.debug("批刷新: %d 条 (攒批 %s)", len(batch), fmt_dur(wait))


class DrainableListenerMixin:
    """stop() 后冲刷批缓冲的收尾钩子（配合共享 BatchBuffer 使用）。

    RealtimeListener 协议的 stop 为同步方法：冲刷以受跟踪的后台任务执行，
    监听器实现方在 stop() 末尾调用 _start_final_drain()；aclose() 可等待其
    完成（SourceRuntime.close 经 getattr 探测调用）。幂等。

    二次生命周期（stop→start 重启）调用义务：实现方的 start() 开头必须
    调用 _reset_final_drain()——drain 任务完成后仍是非 None 的已完成
    Task，不复位会让第二次 stop() 不再启动收尾冲刷（静默丢最后一波
    缓冲）；两次生命周期之间不保证经过 aclose()。
    """

    _batch_buffer: BatchBuffer
    _drain_task: asyncio.Task | None = None

    def _start_final_drain(self) -> None:
        if self._drain_task is None:
            self._drain_task = asyncio.create_task(self._final_drain())

    def _reset_final_drain(self) -> None:
        """复位 drain 任务引用（重启方 start() 开头调用，义务见类 docstring）。"""
        self._drain_task = None

    def pending_debounce_msg_ids(self) -> set[str]:
        """暴露当前活跃防抖桶内尚未刷出的消息 ID，供 poll_cycle 避让未关闭的连发组。"""
        return self._batch_buffer.pending_msg_ids()
    async def _final_drain(self) -> None:
        try:
            await self._batch_buffer.flush()
        except Exception:
            logger.exception("停止冲刷批缓冲失败（未标记 processed 的消息由回填恢复）")

    async def aclose(self) -> None:
        if self._drain_task is not None:
            await asyncio.gather(self._drain_task, return_exceptions=True)


class SourceError(Exception):
    """消息源侧错误基类。"""


class MediaError(SourceError):
    """媒体下载失败(网络错误或源侧返回非成功状态),保留原因为 cause。"""


class SourceClient(Protocol):
    """客户端能力契约 — 新消息源实现本协议即可被 pipeline/server 消费。"""

    name: str  # 源标识,用作状态键、日志前缀、DB 命名空间
    connection_status: ConnectionStatus

    async def download_media(self, path: str) -> bytes:
        """下载媒体文件原始字节(带鉴权)。path 为该源自身约定的媒体路径。

        Raises:
            MediaError: 网络错误或源侧返回非成功状态导致下载失败。
        """
        ...

    async def close(self) -> None:
        """释放底层资源。"""
        ...


class RealtimeListener[S: SourceClient](Protocol):
    """实时消息监听器契约 — 插件包内的监听器实现。

    仅约束生命周期与会话缓存刷新,事件解析等源特有细节留在实现内部。

    实现可另提供 `async aclose()`：等待关停冲刷（残余缓冲 + in-flight 批任务）收尾；SourceRuntime.close 经 getattr 探测调用，缺失则跳过（可选扩展钩子，不入协议方法集）。
    """

    def start(self) -> None:
        """启动后台监听任务(可重入,重复调用无副作用)。"""
        ...

    def stop(self) -> None:
        """停止监听并取消后台任务。"""
        ...

    def invalidate_session_cache(self) -> None:
        """强制刷新已启用会话缓存(如切换会话启用状态后调用)。"""
        ...


class SourceRuntime[S: SourceClient](Protocol):
    """已装配的消息源单元 — 客户端 + 实时监听 + 历史拉取。

    main 只依赖本协议编排启动/关闭；更换消息源只需替换插件实现，
    后续接线全部走协议方法。
    """

    name: str
    client: S
    # 监听器类型与客户端类型绑定(RealtimeListener 的泛型参数 S 未在
    # 成员中使用,仅表达"监听该客户端类型"的关联)
    listener: RealtimeListener[S] | None

    async def fetch_history(
        self,
        enabled_sessions: list[SessionInfo],
        is_processed: ProcessedQuery,
        *,
        window_start_by_session: dict[str, int | None] | None = None,
    ) -> PollResult:
        """拉取一次历史消息(源特有的回填逻辑,结果源无关)。

        enabled_sessions 由应用层从启用会话表查询后传入;
        is_processed 为应用层提供的已处理查询(源不直接访问 DB),
        用于在返回前剔除已处理消息。
        window_start_by_session 为应用层按会话计算的增量窗口下界
        (session_id → 秒级时间戳,含边界):本会话只拉 [下界, now]。
        值为 None 的会话按 BACKFILL_HOURS 回退(无水位/重新启用,启用即回填);
        整参 None 时所有会话按 BACKFILL_HOURS 回退(-1 = 拉取全部历史)。
        """
        ...

    async def refresh_sessions(self) -> list[SessionInfo]:
        """从消息源重新拉取会话列表并返回(不写库),应用层负责落库。

        含监听器缓存失效(如有);无会话概念的源返回空列表。
        """
        ...

    def start(self, on_batch: BatchHandler) -> None:
        """创建并启动实时监听;on_batch 由应用层提供(如 pipeline 处理)。"""
        ...

    async def close(self) -> None:
        """停止监听并释放客户端资源(幂等)。"""
        ...
