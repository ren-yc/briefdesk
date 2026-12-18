"""OpenAI 兼容 AI 供应商引擎 — chat（共享客户端 / 推理强度与 JSON 开关 / 两级并发预算）与嵌入。

由 ai_provider 插件持有本引擎；引擎模块（classify/dedup/merge）不直接
import 本模块，统一经 core 的 briefdesk.ai_ports 端口函数调用。供应商无关的
工具（JSON 修复解析、余弦相似度）定义在 briefdesk.ai_ports，本模块不 re-export
——需要它们的一方直接 import 端口模块，避免同一符号两处来源。

角色路由的解析入口是 `_resolve_channel`：调用级参数 > role 级配置 > 主通道，
逐字段回退；判官条件默认只看**原始** role 模型/端点是否非空。配置的纯数据
解析在 `briefdesk.ai_roles`（设置页与基准子进程共用同一份），本模块只负责
客户端选择、许可与 SDK 参数。

并发预算分两级：`get_ai_semaphore` 的全局层 + 按角色/上限缓存的通道层。固定
「先全局后通道」，排队共享同一个 monotonic deadline，第二级只拿剩余时间；请求
本身仍使用完整 timeout。持有通道许可期间不得再嵌套获取其他角色，否则两级
许可可能互相等待。

出境观测也在这里接线：每次显式 create 之前计一次发送尝试（本地/远端分桶），
并用 httpx 请求钩子把 SDK 内部重试单独计数；等并发许可（排队）阶段的超时与
取消单独进 `ai.queue.*`，不占发送桶——口径说明见下方 `_sending`、
`_budget_permit` 与 `_on_sdk_request`。
"""

import asyncio
import dataclasses
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, cast

import httpx
from openai import (
    APIStatusError,
    AsyncOpenAI,
    BadRequestError,
    DefaultAsyncHttpxClient,
    UnprocessableEntityError,
)
from openai.types import CreateEmbeddingResponse
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam

from briefdesk import ai_egress, ai_ports, ai_roles, announcements
from briefdesk.config import config
from briefdesk.plugin.base import AIProvider, ChatResponse

logger = logging.getLogger(__name__)

_client: AsyncOpenAI | None = None
_ai_semaphore: asyncio.Semaphore | None = None
# 角色通道层的信号量缓存：键为 (role, limit)。limit 是通道层自己的上限（不是
# 全局预算），同一角色配置改动后上限变化会换一个键，旧实例自然失效。
_channel_sems: dict[tuple[str, int], asyncio.Semaphore] = {}
_embed_client: AsyncOpenAI | None = None
# 备用通道客户端缓存：键为 (base_url, api_key)。调用方（如 rag 插件）从自己的
# 配置域传入 override，同一组合复用同一实例，避免逐次调用重建连接池。
# 与 _client/_embed_client 同为模块级惰性缓存，不额外引入生命周期管理。
_alt_clients: dict[tuple[str, str], AsyncOpenAI] = {}


# 上游 SDK 默认 read 超时 600s：AI 端点挂起时单请求可拖满 10 分钟，而 dedup/
# merge 的判定请求在存储锁内执行，会冻结整条管道——显式收紧；重试次数同样
# 显式声明（SDK 默认 2），防上游默认变化静默改变行为。
_REQUEST_TIMEOUT = 120.0
_REQUEST_MAX_RETRIES = 2

# 可替换的等待原语：两级排队的第二级必须只拿剩余时间，测试用假时钟 + 本缝
# 精确断言「第二级收到的 timeout 是剩余值」而不依赖真实 sleep 的计时边界。
_WAIT_FOR = asyncio.wait_for


# ── 出境观测：发送边界计数与 SDK 重试分桶 ──
#
# 口径：计数落在「已拿到并发许可、即将 create」这一刻，而不是端口调用或网络包。
# 端口调用会多记（排队失败、替身短路、进入 create 之前的入参检查失败都没把请求
# 发出去），网络包会少记（SDK 内部重试被当成新的逻辑发送）。前者会让「没发出去」
# 看起来像出境，后者会把一次被重试两次的 create 读成三次请求。
#
# 「进入 create 之前」才是这条边界的准确划法，不是「拿到 HTTP 响应之前」：create
# 一旦进了 SDK，之后的请求序列化失败（如 `temperature=nan` 过不了严格 JSON）、SDK
# 侧校验失败、4xx/5xx 都算这一次显式尝试——那些请求可能已经到达对端，把它们从
# 读数里抹掉会让「发过但失败」读成「没发」。排队阶段的失败另走 `ai.queue.*`
# （见 `_queue_permit`），与发送桶分家。


class _SdkRetryTracker:
    """一次显式 create 期间的重试观测状态（请求局部，create 结束即丢弃）。

    每次 create 各建一份：同一序号在重定向时会再次经过请求钩子，靠 `seen` 去重
    才能保证一次内部重试只 +1；effort 降级会重新 create，因此也用新集合，
    不把两次逻辑发送的重试序号混在一起。

    `header_seen` 记录「本次 create 至少一个请求真的读到了重试序号头」：遥测开着
    不代表钩子挂上了、更不代表头可读——三者缺一，重试次数就只能是未知。收尾时
    还须确认重试计数没有失败，报告侧才能把「零次重试」当成可信读数。
    `record_failed` 锁存计数异常，避免后续成功掩盖此前漏记的重试。
    """

    __slots__ = ("header_seen", "is_local", "port", "record_failed", "role", "seen")

    def __init__(self, port: str, role: str, *, is_local: bool) -> None:
        self.port = port
        self.role = role
        self.is_local = is_local
        self.seen: set[int] = set()
        self.header_seen = False
        self.record_failed: bool = False


# 当前任务正在进行的 create 的观测状态；未处于任何 create 内时为 None（钩子直接
# 返回）。用 ContextVar 而不是模块级变量：并发的多个 create 分属不同任务，
# 共享一份状态会把 A 的重试记到 B 的端口上。
_RETRY_TRACKER: ContextVar[_SdkRetryTracker | None] = ContextVar(
    "briefdesk_ai_sdk_retry_tracker", default=None
)

# SDK 把已用的重试次数写在请求头里（首次为 0，每次重试 +1）。本仓锁定的 openai
# 客户端写的是带前缀的 `x-stainless-retry-count`；同时接受不带前缀的短名，避免换
# SDK 或换兼容客户端后重试观测静默归零——「真的没重试」与「没读到头」在读数上
# 长得一模一样，看不出区别就只能靠猜。
_RETRY_HEADER_NAMES = ("x-stainless-retry-count", "retry-count")


def _retry_ordinal(headers: httpx.Headers) -> int | None:
    """从请求头读重试序号；头缺失或非数字返回 None。

    None 与 0 必须分开：SDK 把每次请求的序号都写进头（首次为 0），「读到 0」
    才是重试观测真正生效的证据；「头根本没出现」只说明钩子没挂上或客户端不写
    这个头——这两种形态在读数上必须可区分，否则「真的没重试」与「没读到头」
    长得一模一样，零次就成了不可信读数。
    """
    for name in _RETRY_HEADER_NAMES:
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            return int(raw)
        except ValueError:
            return None
    return None


async def _on_sdk_request(request: httpx.Request) -> None:
    """httpx 异步请求钩子：读重试序号头，把 SDK 内部重试记进独立桶。

    为什么在钩子里读头：重试发生在 SDK 内部，只包 transport 只能看到「又发了一次
    请求」，分不清是内部重试还是调用方的新一次发送；SDK 自己写的序号头是二者之间
    唯一的信号。

    钩子跑在真实请求路径上，因此**任何异常都必须吞掉**：抛出去会让一次本来能成功
    的调用失败。吞掉后仍尽力完成计数——先记数再把序号标为已见，这样计数本身失败
    时下一次重试还有机会补上。

    只读重试头，不读也不记 URL、header 全文或 body：钩子经过每一个请求，把请求
    细节写进日志等于把端点与内容一起带出去。
    """
    try:
        tracker = _RETRY_TRACKER.get()
        if tracker is None:
            return
        ordinal = _retry_ordinal(request.headers)
        if ordinal is None:
            return
        tracker.header_seen = True
        if ordinal <= 0 or ordinal in tracker.seen:
            return
        try:
            # 计数是否真的落账只有计数入口知道，吞掉的写失败不能当成「记过了」。
            if not ai_egress.record_sdk_retry(
                tracker.port, tracker.role, tracker.is_local
            ):
                tracker.record_failed = True
                return
        except Exception:
            tracker.record_failed = True
            raise
        tracker.seen.add(ordinal)
    except Exception:  # 钩子异常绝不连坐请求
        logger.debug("SDK 重试计数失败（忽略）", exc_info=True)


@contextmanager
def _sending(port: str, base: str, role: str | None = None) -> Iterator[None]:
    """一次显式 create 的观测窗口：先记发送尝试，再装本地的重试观测状态。

    必须在「已拿到并发许可、即将 create」处进入。排队失败（超时/取消）、替身
    短路、以及**进入 create 之前**的入参检查失败都不经过这里，否则「没发出去」
    会被记成出境尝试。

    反过来，create 已经进了 SDK 才失败（例如 `temperature=nan` 让请求序列化在
    提交前就抛错）仍算一次显式尝试：本层的边界是「有没有发起 create」，不是
    「有没有拿到 HTTP 响应」。若按后者划线，上游 4xx/5xx 与本地序列化错误都会
    从出境读数里消失，「发过但失败」看起来就成了「没发」。

    role：本次调用的角色标签。端口层会把它写进元数据（dedup/merge 的判官与
    标题调用），通常传 None 让本层读元数据；直接调用引擎（测试、其它内部
    调用点）时显式传入，才不会因为缺少元数据把角色化请求记进主通道桶。
    端口取调用点自己的，不由元数据决定：端口是代码路径的属性，一次误设的元数据
    不该把 rag 的发送记进 chat 桶。

    收尾时若本次 create 读到了重试序号头且计数从未失败，才记一次观测可用：
    该计数与发送尝试同口径（按 create 计），报告侧用它判断「SDK 重试读数」
    是可信的零还是未知——遥测开关替代不了这个判断，钩子没挂上或头不可读时
    一次重试都不会被记，把零当可信会静默丢掉全部内部重试。
    """
    effective_role = ai_egress.current_metadata().role if role is None else role
    is_local = ai_egress.record_send_attempt(port, effective_role, base)
    tracker = _SdkRetryTracker(port, effective_role, is_local=is_local)
    token = _RETRY_TRACKER.set(tracker)
    try:
        yield
    finally:
        _RETRY_TRACKER.reset(token)
        if tracker.header_seen and not tracker.record_failed:
            ai_egress.record_retry_observed(port, effective_role, is_local)


def _queue_role(role: str | None) -> str:
    """排队失败归属的角色：显式角色优先，否则用端口层写入的元数据。"""
    return ai_egress.current_metadata().role if role is None else role


async def _acquire_queued(
    sem: asyncio.Semaphore | None, port: str, role: str, deadline: float | None
) -> bool:
    """等一个并发许可，只把**排队阶段**的失败记进排队桶。

    deadline 是本次调用两级排队的共同期限（None = 不限时）：第二级只能用第一级
    剩下的时间，不能重新给一份完整 timeout——否则「先全局后通道」两次等待各自
    超时，判官在锁内的最坏持有时间会翻倍，短超时的本意就失效了。

    sem 为 None 表示该层不限制：没有排队阶段，任何桶都不记，也跳过限期检查。
    """
    if sem is None:
        return False
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0:
        # 上一级已经把排队期限耗完：本次请求根本没进过等待，与等待超时同口径。
        ai_egress.record_queue_timeout(port, role)
        raise TimeoutError("AI 并发许可排队超时")
    try:
        if remaining is None:
            await sem.acquire()
        else:
            await _WAIT_FOR(sem.acquire(), remaining)
        return True
    except TimeoutError:
        ai_egress.record_queue_timeout(port, role)
        raise
    except asyncio.CancelledError:
        ai_egress.record_queue_cancelled(port, role)
        raise


@asynccontextmanager
async def _budget_permit(
    global_sem: asyncio.Semaphore | None,
    channel_sem: asyncio.Semaphore | None,
    port: str,
    *,
    role: str | None = None,
    timeout: float | None = None,
) -> AsyncIterator[None]:
    """两级并发许可：固定先全局后通道，失败时归还已拿到的层。

    为什么两级共享一个 deadline：判官/生成请求可选地多一层通道预算，如果把
    timeout 分别给两级，一次调用最坏要等 2×timeout 才发出，而调用方（存储锁内
    的判官）是按单次 timeout 设计最坏持有时间的。请求本身仍获得完整 timeout
    ——排队和传输是两个阶段，缩短传输超时会改变既有语义。

    释放顺序与获取相反（先通道后全局）；二级超时/取消、SDK 异常都走 finally，
    取消继续向上抛，绝不吞成成功。
    """
    resolved_role = _queue_role(role)
    deadline = None if timeout is None else time.monotonic() + timeout
    global_acquired = False
    channel_acquired = False
    try:
        global_acquired = await _acquire_queued(
            global_sem, port, resolved_role, deadline
        )
        channel_acquired = await _acquire_queued(
            channel_sem, port, resolved_role, deadline
        )
        yield
    finally:
        if channel_acquired and channel_sem is not None:
            channel_sem.release()
        if global_acquired and global_sem is not None:
            global_sem.release()


@asynccontextmanager
async def _queue_permit(
    sem: asyncio.Semaphore | None, port: str
) -> AsyncIterator[None]:
    """只有全局一层的许可窗口（rag_chat 与每个 embed chunk 用）。

    保留这个薄封装而不是让调用方直接写 `async with sem`：排队失败要进
    `ai.queue.*`，四个调用点各抄一份 except 逻辑迟早会漏（漏掉的表现是「一直
    排队直到被取消」与「根本没调用」在读数上完全一样）。
    """
    async with _budget_permit(sem, None, port):
        yield


def _build_http_client(base: str) -> httpx.AsyncClient:
    """给 SDK 客户端装请求钩子，并仅收口本地端点的网络路由。

    本地端点经环境代理或 307/308 跳转到远端会携带未假名化的姓名，必须禁用两者。
    本地仅继承环境 CA：否则禁代理会连带禁用私有 CA，令本地 HTTPS 验证失败。
    远端请求已假名化，统一禁用只会破坏代理部署与自定义 CA。
    """
    local = ai_egress.is_local_endpoint(base)
    if local:
        return DefaultAsyncHttpxClient(
            event_hooks={"request": [_on_sdk_request]},
            trust_env=False,
            follow_redirects=False,
            verify=httpx.create_ssl_context(trust_env=True),
        )
    return DefaultAsyncHttpxClient(
        event_hooks={"request": [_on_sdk_request]},
        trust_env=True,
        follow_redirects=True,
    )


def get_ai_client() -> AsyncOpenAI:
    """获取共享的 AsyncOpenAI 实例（延迟初始化）。"""
    global _client
    if _client is None:
        _client = AsyncOpenAI(
            api_key=config.ai_api_key.get_secret_value(),
            base_url=config.ai_api_base,
            timeout=_REQUEST_TIMEOUT,
            max_retries=_REQUEST_MAX_RETRIES,
            http_client=_build_http_client(config.ai_api_base),
        )
    return _client


def get_alt_client(api_base: str = "", api_key: str = "") -> AsyncOpenAI:
    """按 override 取备用通道客户端；两项都留空即返回主 AI 客户端。

    本函数只提供「换端点/换 Key」的机制，不知道调用方是谁——具体取值由调用
    方从自己的配置域传入（rag 插件传 RAG_API_BASE/RAG_API_KEY）。单项留空即
    该项回退主 AI 配置，便于「只换模型不换端点」这类组合。
    """
    base = api_base or config.ai_api_base
    key = api_key or config.ai_api_key.get_secret_value()
    if not api_base and not api_key:
        return get_ai_client()
    cached = _alt_clients.get((base, key))
    if cached is None:
        cached = AsyncOpenAI(
            api_key=key,
            base_url=base,
            timeout=_REQUEST_TIMEOUT,
            max_retries=_REQUEST_MAX_RETRIES,
            http_client=_build_http_client(base),
        )
        _alt_clients[(base, key)] = cached
    return cached


def get_ai_semaphore() -> asyncio.Semaphore | None:
    """按 AI_MAX_CONCURRENCY 创建限流信号量，0 表示不限制。

    chat 与 embedding 共用同一并发预算，避免本地模型（并发上限 1）被同时打满。
    """
    global _ai_semaphore
    limit = config.ai_max_concurrency
    if limit <= 0:
        return None
    if _ai_semaphore is None:
        _ai_semaphore = asyncio.Semaphore(limit)
    return _ai_semaphore


def _use_json_object(
    base: str, model: str, key: str, mode: str, *, allow_local_auto: bool
) -> bool:
    """按生效端点/模型/Key 与生效模式判定是否启用严格 JSON 输出（纯函数）。

    json_object 模式强制模型只输出合法 JSON——配合 classify/summarize/times
    的外壳（{"task":...} 对象根）与 dedup/merge/title 的裸对象输出，
    下游解析不再面对叙述性文本/裸数组等跑偏形态。
    模型名用包含匹配，兼容带前缀的 vendor 命名（如 deepseek/deepseek-v4-flash）。

    显式 on/off 优先于启发式：非默认 key 的 ollama 端点、或其它支持 json_object
    的模型可经 on 强制开启；需要关闭时用 off。auto 保留既有主通道启发式
    （key == ollama、模型含 deepseek-v4-flash/pro）。

    allow_local_auto 只对**原始 role 模型/端点显式非空**的角色为真：显式配了
    本地判官/生成端点时补开严格 JSON。主通道与「仅继承到 localhost」一律不因
    端点本地而打开——主机名会随部署漂移，主通道 auto 的既有语义不能被悄悄扩大。
    """
    if mode == "on":
        return True
    if mode == "off":
        return False
    if key == "ollama":
        return True
    if "deepseek-v4-flash" in model or "deepseek-v4-pro" in model:
        return True
    if allow_local_auto:
        return ai_egress.is_local_endpoint(base)
    return False


def _norm_base(base: str) -> str:
    """端点归一化：去尾斜杠并小写——同一端点的两种写法不应各记一份能力。"""
    return (base or "").strip().rstrip("/").lower()


def _effort_key(base: str, model: str) -> tuple[str, str]:
    """推理强度的「端点 + 模型」标识。

    用**生效值**而不是原始入参：rag_chat 的 override 留空会回退到主客户端与
    config.ai_model（见 get_alt_client 与 chat_model），否则主通道与 RAG 会被当成
    两个端点；自适应降级的能力记忆也以它为键。
    """
    return (_norm_base(base or config.ai_api_base), (model or config.ai_model).strip())


def _reasoning_kwargs(key: tuple[str, str], effort: str) -> dict[str, Any]:
    """按**生效**推理强度给出要发送的参数（{} = 不发送）。

    强度必须由调用方显式传入生效值（主通道取 config.ai_reasoning_effort，角色
    通道取 `_resolve_channel` 的结果）：这里再读一次主配置会让 judge/gen 的
    「继承主」与「显式 off」在发送时重新合并，角色级解析形同虚设。

    auto / omit：不发送；off：发送 "none" 尽力关闭思考——但**命中能力记忆**（该
    端点曾明确拒收过该参数）时改为不发送，省略即交给服务端默认；其余取值固定
    发送该强度。
    """
    mode = effort
    if mode in ("auto", "omit"):
        return {}
    if mode == "off":
        return {} if key in _effort_rejected else {"reasoning_effort": "none"}
    return {"reasoning_effort": mode}


# 端点能力记忆：键 = (归一化端点, 生效模型)，命中即不再发送该参数。
# 进程内不落盘：这是「一次请求就能确认」的端点事实，落盘会因换 provider、走代理或改
# API_BASE 而过期；重启后多付一次探测即可。
_effort_rejected: set[tuple[str, str]] = set()


def _names_reasoning_effort(exc: APIStatusError) -> bool:
    """报错是否点名 reasoning_effort。

    结构化优先（error.param == "reasoning_effort"），退化为整串匹配——真实 SDK 会把
    整个 error body 拼进 str(exc)，形如
    Error code: 400 - {'error': {..., 'param': 'reasoning_effort'}}。
    **刻意不放宽到裸 "reasoning"**：那会把「reasoning_tokens 超限」一类无关 400 误判成
    参数不兼容，进而让好端点在后续调用里静默不关思考。代价是「既不点名、body 里也不给
    param」的端点不会被自动降级——那种情况请显式设 AI_REASONING_EFFORT=omit。
    """
    if exc.status_code not in (400, 422):
        return False
    try:
        param = str((exc.response.json().get("error") or {}).get("param") or "").lower()
    except Exception:  # noqa: BLE001 — 响应不是 JSON：直接退回字符串匹配，无需记录
        return "reasoning_effort" in str(exc).lower()
    if param == "reasoning_effort":
        return True
    return "reasoning_effort" in str(exc).lower()


async def _create_with_effort_fallback(
    key: tuple[str, str], effort: str, call: Any
) -> ChatCompletion:
    """带一次能力降级的调用（**必须在已持有并发许可处调用**，内部不再取许可）。

    只对「端点明确拒收 reasoning_effort」降级：改为不发送该参数并记住，避免后续
    每次调用都撞一次 400（记忆的键设计与不落盘理由见 _effort_rejected 上方）。
    其它错误原样抛出——把无关 400 也吞成重试会掩盖真配置错误。
    并发首撞时各请求都会各重试一次（可接受的启动成本），但记忆与告警只落一次：
    check 与 add 之间没有 await，事件循环内原子。

    降级条件只看**生效强度**是否为 off：显式固定强度被端点拒收要响亮报错（用户
    给出的契约），不能静默省略；「继承主」的生效值若是 off，同样允许一次 omit
    重试——判定依据是实际发送的东西，不是配置层来自哪个字段。

    两次 `call` 都是**新的显式 create**（各经一次发送边界计数），但 SDK 内部重试
    仍只属于各自那一次 create 的重试桶：降级重发不是「同一个请求被重试」。
    """
    effort_kwargs = _reasoning_kwargs(key, effort)
    try:
        return await call(effort_kwargs)
    except (BadRequestError, UnprocessableEntityError) as e:
        if (
            # 只有 off 是「尽力关思考」，可以降级；显式强度是用户给出的契约——端点拒收
            # 就让它响亮报错，既不静默省略，也不把该端点记进 off 的能力记忆
            effort != "off"
            or not effort_kwargs
            or not _names_reasoning_effort(e)
        ):
            raise
        if key not in _effort_rejected:
            _effort_rejected.add(key)
            logger.warning(
                "端点 %s 不接受 reasoning_effort=%r（模型 %s）：本进程起省略该参数，"
                "改由服务端默认；要固定取值请设 AI_REASONING_EFFORT。原始错误：%s",
                key[0], effort_kwargs["reasoning_effort"], key[1], e,
            )
        return await call({})


@dataclasses.dataclass(frozen=True)
class _Channel:
    """一次调用解析出的生效通道：模型/端点/Key、JSON/effort、预算与客户端选择。"""

    role: str
    """调用级角色（空串 = 主通道）。"""
    egress_role: str
    """遥测/出境分桶用的角色标签（ai_egress 的 ROLES 之一）。"""
    active: bool
    """judge/gen 是否被配置激活；决定是否建通道层。主/classify 恒为 False。"""
    model: str
    api_base: str
    api_key: str
    json_mode: str
    reasoning_effort: str
    allow_local_json_auto: bool
    max_concurrency: int | None
    """通道层上限；None = 没有通道层（未激活/显式 0/继承到不限流的主预算）。"""
    concurrency_state: str
    use_main_client: bool
    """生效端点与 Key 都等于主通道时为真：直接复用主客户端（含连接池与测试缝）。"""


def _resolve_channel(
    *, role: str = "", model: str = "", api_base: str = "", api_key: str = ""
) -> _Channel:
    """解析一次调用的生效通道（单点解析，chat 不再自行拼参数）。

    逐字段优先级：调用级参数 > role 级配置 > 主通道，三项不当作一个原子包——
    「只换模型」必须继续走主客户端，不能因为 role 端点继承主值就去构造备用客户端。
    判官条件默认只由**原始** role 模型/端点触发（见 ai_roles.resolve_role），
    调用级参数覆盖不触发它：参数是单次试验，不应改变该角色的默认策略。
    """
    role = ai_ports.validate_role(role)
    main_base = config.ai_api_base
    main_key = config.ai_api_key.get_secret_value()

    if role == "" or role == ai_ports.ROLE_CLASSIFY:
        # 空 role（全部旧调用点）与保留的 classify 角色都没有独立配置段也没有
        # 通道层：生效参数回主通道，既有 SDK payload 逐键逐值不变。
        effective_base = api_base or main_base
        effective_key = api_key or main_key
        return _Channel(
            role=role,
            egress_role=(
                ai_egress.ROLE_MAIN if role == "" else ai_egress.ROLE_CLASSIFY
            ),
            active=False,
            model=model or config.ai_model,
            api_base=effective_base,
            api_key=effective_key,
            json_mode=config.ai_json_mode,
            reasoning_effort=config.ai_reasoning_effort,
            allow_local_json_auto=False,
            max_concurrency=None,
            concurrency_state="unset",
            use_main_client=effective_base == main_base and effective_key == main_key,
        )

    resolved = ai_roles.resolve_role(config, role)
    effective_model = model or resolved.model
    effective_base = api_base or resolved.api_base
    effective_key = api_key or resolved.api_key
    # 调用级三元组非空也算激活：显式指定端点/Key 的判官调用需要自己的预算层，
    # 否则同一个端点的并发会绕过该区域的配置意图。
    active = resolved.active or bool(model or api_base or api_key)
    if not active:
        concurrency_state = "unset"
        limit = None
    elif resolved.concurrency_state == "inherit":
        # 显式空并发 = 继承主预算；主通道不限流时同样没有通道层。
        concurrency_state = "inherit"
        limit = config.ai_max_concurrency if config.ai_max_concurrency > 0 else None
    else:
        concurrency_state = "explicit"
        raw_concurrency = resolved.raw_max_concurrency
        if raw_concurrency is None:
            # 走到这里只有一种情形：角色未被配置激活、仅调用级参数触发激活，
            # 且并发字段没有显式值——此时模型缺省值就是激活后的预算：判官
            # 缺省 0（不另加限制）、生成缺省 1（慢生成串行）。
            raw_concurrency = int(
                getattr(config, ai_roles.ROLE_FIELDS[role]["max_concurrency"]) or 0
            )
        limit = raw_concurrency if raw_concurrency > 0 else None
    return _Channel(
        role=role,
        egress_role=role,
        active=active,
        model=effective_model,
        api_base=effective_base,
        api_key=effective_key,
        json_mode=resolved.json_mode,
        reasoning_effort=resolved.reasoning_effort,
        allow_local_json_auto=resolved.allow_local_json_auto,
        max_concurrency=limit,
        concurrency_state=concurrency_state,
        use_main_client=effective_base == main_base and effective_key == main_key,
    )


def _channel_semaphore(channel: _Channel) -> asyncio.Semaphore | None:
    """按 (role, limit) 取通道层信号量；无上限/未激活时返回 None（不建层）。"""
    if not channel.active or channel.max_concurrency is None:
        return None
    key = (channel.role, channel.max_concurrency)
    semaphore = _channel_sems.get(key)
    if semaphore is None:
        semaphore = asyncio.Semaphore(channel.max_concurrency)
        _channel_sems[key] = semaphore
    return semaphore


async def chat(
    messages: list[ChatCompletionMessageParam],
    *,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    timeout: float | None = None,
    max_retries: int | None = None,
    role: str = "",
    model: str = "",
    api_base: str = "",
    api_key: str = "",
) -> ChatCompletion:
    """统一 AI 调用入口：按 role 解析生效通道，未配置角色时与旧行为逐字节一致。

    timeout：单请求超时覆盖（秒），None 用客户端默认（_REQUEST_TIMEOUT）。它同时
    是两级许可排队的共同期限，但请求本身始终获得完整 timeout（排队与传输分开）。
    max_retries：重试次数覆盖（None 用客户端默认 _REQUEST_MAX_RETRIES）；
    判官类调用传 0——SDK 默认重试 2 次会把锁内单次判官的最坏耗时放大 3 倍。
    role/model/api_base/api_key：调用级通道参数（默认空 = 主通道）；逐字段优先级
    参数 > role 级配置 > 主通道，空值不参与回退判断。
    """
    channel = _resolve_channel(
        role=role, model=model, api_base=api_base, api_key=api_key
    )
    # 主通道与「只换模型」直接复用主客户端：备用缓存键是 (base, key)，把回退后的
    # 完整主值盲传进去会绕开测试缝，也会为每个模型名复制连接池。
    if channel.use_main_client:
        client = get_ai_client()
    else:
        client = get_alt_client(channel.api_base, channel.api_key)
    if max_retries is not None:
        # 共享底层 http 连接池，仅覆盖该次调用的重试策略
        client = client.with_options(max_retries=max_retries)
    per_request: dict = {"timeout": timeout} if timeout is not None else {}

    key = _effort_key(channel.api_base, channel.model)

    json_object = _use_json_object(
        channel.api_base,
        channel.model,
        channel.api_key,
        channel.json_mode,
        allow_local_auto=channel.allow_local_json_auto,
    )
    extra: dict = {"response_format": {"type": "json_object"}} if json_object else {}

    async def _send(effort: dict[str, Any]) -> ChatCompletion:
        # effort 降级的第二次发送也走这里：它是新的一次显式 create，应当各自计数，
        # 而 SDK 内部重试仍归到这次 create 的重试桶里。
        with _sending(
            ai_egress.PORT_CHAT, channel.api_base, role=channel.egress_role
        ):
            return await client.chat.completions.create(
                model=channel.model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                # SDK 的 create() 把 reasoning_effort 声明成字面量联合，动态拼参数会让
                # mypy 判定「没有匹配的重载」；这里显式放宽为 Any，语义不变
                **cast(Any, effort),
                **extra,
                **per_request,
            )

    async def _create() -> ChatCompletion:
        return await _create_with_effort_fallback(
            key, channel.reasoning_effort, _send
        )

    global_sem = get_ai_semaphore()
    channel_sem = _channel_semaphore(channel)
    # 固定先全局后通道；两级共享同一个排队期限。未配置角色时 channel_sem 为
    # None，行为与旧版只有全局层完全一致（含排队计数与取消语义）。
    async with _budget_permit(
        global_sem,
        channel_sem,
        ai_egress.PORT_CHAT,
        role=channel.egress_role,
        timeout=timeout,
    ):
        return await _create()


async def close_clients() -> None:
    """关闭并清空全部惰性缓存的 OpenAI 客户端（插件 teardown 调用；同一实例只关一次）。

    AsyncOpenAI 持有底层 http 连接池，进程内不复用却继续存活会让退出时残留
    连接；_alt_clients 按 (base_url, api_key) 去重，同一实例可能同时在主缓存
    与备用缓存里，按对象身份去重后再关。

    两级许可缓存一并清空：信号量绑定创建它的事件循环，teardown 后重建插件会
    起新的循环，留着旧实例会让新请求永远等在一个没人再释放的许可上。
    """
    global _client, _embed_client, _ai_semaphore
    targets = {
        id(c): c
        for c in (_client, _embed_client, *_alt_clients.values())
        if c is not None
    }
    _client = None
    _embed_client = None
    _alt_clients.clear()
    _ai_semaphore = None
    _channel_sems.clear()
    for c in targets.values():
        try:
            await c.close()
        except Exception as e:  # noqa: BLE001 — 关闭失败不阻断 teardown
            logger.debug("关闭 AI 客户端失败（忽略）: %r", e)


async def rag_chat(
    messages: list[ChatCompletionMessageParam],
    *,
    temperature: float = 0.2,
    max_tokens: int = 1024,
    model: str = "",
    api_base: str = "",
    api_key: str = "",
) -> ChatCompletion:
    """RAG 问答专用入口：模型/端点/Key 由调用方传入，留空逐项回退主 AI 配置。

    override 取值由调用方（rag 插件）从自己的配置域给出，本模块不读 `RAG_*`
    ——避免 ai_provider 反向依赖依赖它的插件。

    与 chat 的差异：使用 RAG 专用端点与 override；是否传
    `response_format={"type":"json_object"}` 走与 chat 同一套 `_use_json_object`
    判定（`config.ai_json_mode` 与生效模型/Key 启发式，`allow_local_auto=False`，
    与 chat 主通道同口径），与 RAG prompt 要求的 `{"answer","citations"}` JSON
    对齐；仍遵守 AI_REASONING_EFFORT 与并发信号量。
    """
    client = get_alt_client(api_base, api_key)
    chat_model = model or config.ai_model
    effective_base = api_base or config.ai_api_base
    effective_key = api_key or config.ai_api_key.get_secret_value()
    json_object = _use_json_object(
        effective_base,
        chat_model,
        effective_key,
        config.ai_json_mode,
        allow_local_auto=False,
    )
    extra: dict = {"response_format": {"type": "json_object"}} if json_object else {}

    key = _effort_key(effective_base, chat_model)

    async def _send(effort: dict[str, Any]) -> ChatCompletion:
        # 计数用的是这次真正指向的端点：override 留空时与主通道同源，按主 base 判
        # 本地/远端，避免把「空 override」判成未知端点而一律按远端。
        with _sending(ai_egress.PORT_RAG, effective_base):
            return await client.chat.completions.create(
                model=chat_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                **cast(Any, effort),
                **extra,
            )

    async def _create() -> ChatCompletion:
        return await _create_with_effort_fallback(
            key, config.ai_reasoning_effort, _send
        )

    sem = get_ai_semaphore()
    # 不限时排队：取消只进排队桶、不记发送尝试（见 _queue_permit）；sem 为 None
    # （不限流）时没有排队阶段，什么桶都不记。
    async with _queue_permit(sem, ai_egress.PORT_RAG):
        return await _create()


def is_embedding_enabled() -> bool:
    """EMBED_API_BASE 非空即启用嵌入去重；留空则完全禁用（向后兼容）。"""
    return bool(config.embed_api_base)


def embed_api_base() -> str:
    """嵌入 API 地址，未单独配置时回退到 AI_API_BASE。"""
    return config.embed_api_base or config.ai_api_base


def embed_api_key() -> str:
    """嵌入 API Key，未单独配置时回退到 AI_API_KEY。"""
    return (config.embed_api_key or config.ai_api_key).get_secret_value()


def embed_model_name() -> str:
    """嵌入模型名，未单独配置时回退到 AI_MODEL。"""
    return config.embed_model or config.ai_model


def get_embed_client() -> AsyncOpenAI:
    """获取共享的嵌入客户端（延迟初始化，独立于 chat 客户端）。"""
    global _embed_client
    if _embed_client is None:
        _embed_client = AsyncOpenAI(
            api_key=embed_api_key(),
            base_url=embed_api_base(),
            timeout=_REQUEST_TIMEOUT,
            max_retries=_REQUEST_MAX_RETRIES,
            http_client=_build_http_client(embed_api_base()),
        )
    return _embed_client


# 公告 code：嵌入持续性条件的顶部横幅（注册表见 briefdesk.announcements）
_ANNOUNCE_EMBEDDING_DISABLED = "embedding_disabled"
_ANNOUNCE_EMBEDDING_UNREACHABLE = "embedding_unreachable"

_EMBEDDING_DISABLED_MESSAGE = (
    "嵌入模型未启用（EMBED_API_BASE 未配置）：RAG 向量检索不可用，语义去重降级"
    "为字符重叠。可在 .env 配置 EMBED_API_BASE / EMBED_MODEL 后重启应用生效。"
)


def _embedding_unreachable_message() -> str:
    return (
        f"嵌入服务不可用或异常（{embed_api_base()}，模型 {embed_model_name()}）："
        "RAG 向量检索与向量去重暂时降级；服务恢复后本公告自动消失。"
    )


async def announce_embedding_state() -> None:
    """setup 钩子：按嵌入配置置位/撤销"未启用"公告（可达性由运行时探测）。"""
    if is_embedding_enabled():
        await announcements.revoke(_ANNOUNCE_EMBEDDING_DISABLED)
    else:
        await announcements.announce(
            _ANNOUNCE_EMBEDDING_DISABLED, "warning", _EMBEDDING_DISABLED_MESSAGE
        )


async def _announce_embed_failure() -> None:
    """嵌入调用失败时的公告分流：已配置 → 不可达；未配置 → 归入未启用。"""
    if is_embedding_enabled():
        await announcements.announce(
            _ANNOUNCE_EMBEDDING_UNREACHABLE,
            "warning",
            _embedding_unreachable_message(),
        )
    else:
        await announcements.announce(
            _ANNOUNCE_EMBEDDING_DISABLED, "warning", _EMBEDDING_DISABLED_MESSAGE
        )


async def embed_texts(texts: list[str]) -> list[list[float]]:
    """批量嵌入文本，返回与输入同序的向量列表。按 EMBED_BATCH_SIZE 分批。

    失败/恢复联动公告（所有嵌入调用方的唯一咽喉）：任一异常置位
    embedding_unreachable（EMBED_API_BASE 未配置时归入 embedding_disabled），
    全部成功撤销——公告随条件自动出现与消失。
    """
    if not texts:
        return []
    batch_size = max(1, config.embed_batch_size)
    client = get_embed_client()
    sem = get_ai_semaphore()

    async def _create(chunk: list[str]) -> CreateEmbeddingResponse:
        # 每批 chunk 是一次显式 create：计数按批次而不是文本条数，否则同一批
        # 20 条文本会被读成 20 次出境。
        with _sending(ai_egress.PORT_EMBED, embed_api_base()):
            return await client.embeddings.create(model=embed_model_name(), input=chunk)

    try:
        results: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            chunk = texts[i : i + batch_size]
            # 每批都要过一次并发许可：排队期间被取消按批记一次排队桶（见
            # _queue_permit），发送桶仍只在真正 create 时记。
            async with _queue_permit(sem, ai_egress.PORT_EMBED):
                resp = await _create(chunk)
            # 按 index 排序保证与输入同序（防御性）
            ordered = sorted(resp.data, key=lambda d: d.index)
            if len(ordered) != len(chunk):
                # 数量不符即整批失败（调用方 preembed_batch 已有整批回退路径）：
                # 少返时后续文本向量整体错位，错位一旦 upsert 进 item_embeddings
                # （按 item_id 持久化）将永久污染余弦通道且重启不自愈
                raise ValueError(
                    f"嵌入返回数量不符：请求 {len(chunk)} 条，实际 {len(ordered)} 条"
                )
            # 数量相符但 index 序列非 0..n-1 连续（端点返回重复/错乱
            # index）时，排序无法纠偏，向量仍整体错位——同样整批失败防污染。
            if any(d.index != i for i, d in enumerate(ordered)):
                raise ValueError(
                    f"嵌入返回 index 序列不连续：期望 0..{len(chunk)-1}，"
                    f"实际 {[d.index for d in ordered]}"
                )
            results.extend(d.embedding for d in ordered)
    except Exception:
        await _announce_embed_failure()
        raise
    await announcements.revoke(_ANNOUNCE_EMBEDDING_UNREACHABLE)
    return results


class Provider(AIProvider):
    """OpenAI 兼容供应商实现（显式实现 AIProvider 端口）。

    薄封装：chat / 嵌入直接委托本模块的共享客户端实现。
    """

    def effective_remote(self, base: str) -> bool:
        """本供应商把该 base 的请求发往哪里：内置实现只发往 base 指向的端点。

        这是提供给假名化策略的可选能力声明。第三方供应商若不声明，策略会按远端
        处理（见 `briefdesk.ai_ports.effective_remote`）：它可能把请求路由到配置
        里没写的地址，`localhost` 不代表真名没出门。
        """
        return not ai_egress.is_local_endpoint(base)

    async def chat(
        self,
        messages: list[dict],
        *,
        temperature: float,
        max_tokens: int,
        timeout: float | None = None,
        max_retries: int | None = None,
        role: str = "",
        model: str = "",
        api_base: str = "",
        api_key: str = "",
    ) -> ChatResponse:
        # 与委托层同样的空值过滤：注册 Provider 是真实调用入口，若把空串也转发给
        # 模块 chat，把模块 chat 换成旧签名桩后默认调用就会 TypeError——「空值不
        # 下传」是五处签名的共同契约，只在委托层过滤不算对齐。
        extras = {
            name: value
            for name, value in (
                ("role", role),
                ("model", model),
                ("api_base", api_base),
                ("api_key", api_key),
            )
            if value
        }
        return cast(
            ChatResponse,
            await chat(
                cast(list[ChatCompletionMessageParam], messages),
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
                max_retries=max_retries,
                **extras,
            ),
        )

    async def rag_chat(
        self,
        messages: list[dict],
        *,
        temperature: float,
        max_tokens: int,
        model: str = "",
        api_base: str = "",
        api_key: str = "",
    ) -> ChatResponse:
        return cast(
            ChatResponse,
            await rag_chat(
                cast(list[ChatCompletionMessageParam], messages),
                temperature=temperature,
                max_tokens=max_tokens,
                model=model,
                api_base=api_base,
                api_key=api_key,
            ),
        )

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return await embed_texts(texts)

    def is_embedding_enabled(self) -> bool:
        return is_embedding_enabled()

    def embed_model_name(self) -> str:
        return embed_model_name()
