"""SSE 客户端 — 通过 QqFlowClient 实时监听消息流（参照 weflow-legacy sse.py）。

只负责监听与攒批，不触碰 DB：启用会话过滤、已处理过滤与 raw 落库
均由应用层（pipeline 入口）统一完成。
"""

import asyncio
import logging
import math
import random
import time
from collections import deque

from briefdesk.config import config
from briefdesk.plugins.qqflow.client import (
    QqFlowAccountMismatchError,
    QqFlowClient,
    QqFlowEvent,
)
from briefdesk.plugins.qqflow.config import QqFlowSettings
from briefdesk.plugins.qqflow.normalize import (
    is_self_message,
    normalize_sse,
    pre_filter_sse,
)
from briefdesk.sources_base import (
    BatchBuffer,
    BatchHandler,
    DrainableListenerMixin,
    RealtimeListener,
)

logger = logging.getLogger(__name__)

# 监听器内近期事件去重缓存上限（按 event + rawid），
# 防断线重连/基线重放导致重复触发 AI 分类（省 token）
_SEEN_LIMIT = 1024

# 周期统计上报间隔（秒）
_STATS_INTERVAL_SECONDS = 60

# 账号不符（QqFlowAccountMismatchError）的固定重试间隔：这是配置/运营问题
# （qqflow-server 已绑定其他账号），指数退避的快速重试只会每轮重复
# /health+/accounts 并刷 ERROR 栈。固定长退避 + WARNING 无栈；运营侧解除
# 绑定后下一轮自动自愈，无需重启应用。不占用 sse_reconnect_*（面向网络抖动）
_MISMATCH_RETRY_SECONDS = 60.0


class QqFlowSseClient(DrainableListenerMixin, RealtimeListener[QqFlowClient]):
    """SSE 实时消息监听器，自动重连。实现 RealtimeListener 契约。"""

    # 预防性：IGNORE_SELF 回查判定缓存（rawid → 是否自消息）。
    # 重连重放/重复投递会让同 rawid 重复进入回查，每条一次本机 REST 纯属
    # 浪费；TTL 60s 内命中即复用，容量上限防长期运行缓慢累积。
    _SELF_CHECK_TTL_SECONDS = 60.0
    _SELF_CHECK_CACHE_MAX = 4096

    def __init__(
        self,
        qqflow: QqFlowClient,
        on_batch: BatchHandler,
        *,
        settings: QqFlowSettings,
    ):
        self._qqflow = qqflow
        self._on_batch = on_batch
        self._settings = settings
        self._running = False
        self._reconnect_attempt = 0
        self._batch_buffer = BatchBuffer(self._on_batch, source=qqflow.name)
        self._task: asyncio.Task | None = None
        self._seen: set[tuple[str, str]] = set()
        self._seen_order: deque[tuple[str, str]] = deque()
        # 监听统计（周期/停止时上报）：事件总数、预过滤丢弃数、去重命中数、
        # IGNORE_SELF 回查判定的自消息数；ready/sync/ping 控制事件不进统计
        # （保持「无消息静默」语义）
        self._stats_events = 0
        self._stats_filtered = 0
        self._stats_deduped = 0
        self._stats_self = 0
        self._stats_task: asyncio.Task | None = None
        # stop() 启动的收尾冲刷任务（协议要求 stop 为同步方法，故后台执行；
        # DrainableListenerMixin 提供，此处显式置 None 以便类型检查）
        self._drain_task: asyncio.Task | None = None
        # IGNORE_SELF 回查判定缓存（rawid → (monotonic, 是否自消息)；
        # dict 插入序即新鲜序，容量淘汰从最旧弹出）
        # 同步缓存顺带回填的 sender_id（空串表示未命中或上游缺失），重放时一并恢复
        self._self_check_cache: dict[str, tuple[float, bool, str]] = {}

    def invalidate_session_cache(self) -> None:
        # 启用会话过滤已收敛到 pipeline 入口（每批实时查询），无缓存可失效；
        # 保留协议成员以兼容 server 刷新端点与 runtime.refresh_sessions 的调用。
        pass

    def start(self) -> None:
        if self._running:
            return
        # 二次生命周期：复位上一轮的 drain 任务引用（义务见 mixin docstring）
        self._reset_final_drain()
        self._running = True
        self._task = asyncio.create_task(self._connect_loop())
        self._stats_task = asyncio.create_task(self._stats_loop())

    def stop(self) -> None:
        self._running = False
        self._log_stats()
        if self._stats_task:
            self._stats_task.cancel()
        if self._task:
            self._task.cancel()
        # 冲刷残余缓冲并等待 in-flight 批收尾；RealtimeListener 协议的 stop
        # 为同步方法，故经共享 mixin 以后台任务执行，aclose() 供 runtime 等待
        self._start_final_drain()

    async def _stats_loop(self) -> None:
        """周期上报监听统计（INFO，默认 60s 一次，无事件时静默）。"""
        while self._running:
            await asyncio.sleep(_STATS_INTERVAL_SECONDS)
            self._log_stats()

    def _log_stats(self) -> None:
        if (
            self._stats_events == 0
            and self._stats_filtered == 0
            and self._stats_deduped == 0
            and self._stats_self == 0
        ):
            return
        logger.info(
            "SSE 统计: 事件 %d, 预过滤丢弃 %d, 去重命中 %d, 自消息 %d",
            self._stats_events,
            self._stats_filtered,
            self._stats_deduped,
            self._stats_self,
        )
        self._stats_events = 0
        self._stats_filtered = 0
        self._stats_deduped = 0
        self._stats_self = 0

    async def _connect_loop(self) -> None:
        while self._running:
            try:
                await self._listen()
            except asyncio.CancelledError:
                break
            except QqFlowAccountMismatchError as e:
                # 账号不符走专属长退避：不递增重连计数（与网络抖动退避无关），
                # WARNING 不带栈（主动中止不是事故，带栈 ERROR 每轮刷屏）
                logger.warning(
                    "SSE 账号不符，%.0fs 后重试: %s", _MISMATCH_RETRY_SECONDS, e
                )
                await asyncio.sleep(_MISMATCH_RETRY_SECONDS)
                continue
            except Exception:
                # 畸形事件/上游契约漂移（如 data 帧为非对象 JSON）不得终结监听
                # 任务：带栈记 ERROR 后走既有退避重连，实时通道保持自愈能力
                logger.exception("SSE 监听循环异常，退避后重连")

            if not self._running:
                break

            delay = min(
                self._settings.sse_reconnect_initial_ms * (2**self._reconnect_attempt),
                self._settings.sse_reconnect_max_ms,
            )
            jitter = delay * (0.75 + 0.5 * random.random())
            self._reconnect_attempt += 1
            logger.info(
                "SSE 连接中断，%.0fms 后重连 (第 %d 次)",
                math.ceil(jitter),
                self._reconnect_attempt,
            )
            await asyncio.sleep(jitter / 1000)

    async def _listen(self) -> None:
        logger.info("SSE 连接中... (第 %d 次)", self._reconnect_attempt + 1)

        async for event in self._qqflow.stream_events():
            if not self._running:
                break
            self._reconnect_attempt = 0
            await self._handle_event(event)

    async def _handle_event(self, event: QqFlowEvent) -> None:
        # 控制事件不计入消息事件/预过滤统计（无消息静默语义），亦无需计数：
        # ready（连接基线，载荷 {"status":"ok"} 不含 event 键故 etype 为空串，
        # 与 weflow 监听器同一兜底）与 sync（水位对齐）都不是消息，计进统计会
        # 让「预过滤丢弃」虚增——每次重连这两类帧都会出现。
        #
        # ping 与上面 ready/sync 同处理：「为何 ping 当前不可达、为何仍要列
        # 进来」的完整说明见 weflow/sse.py 同位置（weflow 与 qqflow 同构、上游
        # 同一套保活形态）；weflow-legacy 无此分支——那个源的上游不发心跳。
        etype = event.get("event", "")
        if etype in ("ready", "sync", "ping") or not etype:
            return
        self._stats_events += 1
        if not pre_filter_sse(event):
            self._stats_filtered += 1
            return
        # 断线重连/基线重放可能重复投递同一事件，按 event + rawid 去重
        key = (event.get("event", ""), event.get("rawid", ""))
        if key in self._seen:
            self._stats_deduped += 1
            return
        self._seen.add(key)
        self._seen_order.append(key)
        if len(self._seen_order) > _SEEN_LIMIT:
            self._seen.discard(self._seen_order.popleft())
        try:
            msg = normalize_sse(event)
        except Exception as e:  # noqa: BLE001 — 单条失败不应拖垮监听循环
            logger.warning(
                "SSE 事件 normalize 失败 (rawid=%s): %s", event.get("rawid"), e
            )
            return
        # IGNORE_SELF：SSE 事件无发送者标识，按消息回查 REST 判定（仅开启时，
        # 每消息 +1 次本机 HTTP；回查失败/未命中 fail-open 放行不拖垮监听）。
        # 判定结果带短 TTL 缓存，同 rawid 重放/重复投递不再重复回查
        if config.ignore_self and not msg.is_self:
            now = time.monotonic()
            cached = self._self_check_cache.get(msg.msg_id)
            if cached is not None and now - cached[0] <= self._SELF_CHECK_TTL_SECONDS:
                # 命中即刷新：重新插入保持容量淘汰的新鲜序
                self._self_check_cache.pop(msg.msg_id)
                self._self_check_cache[msg.msg_id] = (now, cached[1], cached[2])
                msg.is_self = cached[1]
                if cached[2]:
                    msg.sender_id = cached[2]
            else:
                if cached is not None:
                    self._self_check_cache.pop(msg.msg_id)
                try:
                    raw = await self._qqflow.lookup_message(
                        msg.session_id, msg.msg_id, msg.timestamp
                    )
                except Exception as e:  # noqa: BLE001 — 回查失败不拖垮监听循环
                    logger.warning(
                        "SSE rawid=%s: 自消息回查失败，按非自己放行: %s", msg.msg_id, e
                    )
                else:
                    if raw is not None:
                        msg.is_self = is_self_message(raw, self._qqflow.self_uid)
                        sender_uid = str(raw.get("senderUsername") or "").strip()
                        if sender_uid:
                            msg.sender_id = sender_uid
                    else:
                        logger.debug(
                            "SSE rawid=%s: 自消息回查未命中，按非自己放行", msg.msg_id
                        )
                    # 未命中也视为确定判定（非自己）一并缓存
                    self._store_self_check(msg.msg_id, msg.is_self, msg.sender_id, now)
        if msg.is_self:
            # 自己发送：监听器层直接丢弃（不标记 processed，关闭 IGNORE_SELF
            # 后经回填/重放可恢复），避免管道逐条 INFO 刷屏
            self._stats_self += 1
            logger.debug("SSE rawid=%s: 自己发送的消息，丢弃", msg.msg_id)
            return
        self._batch_buffer.add(msg)

    def _store_self_check(
        self, rawid: str, verdict: bool, sender_id: str, now: float
    ) -> None:
        """登记回查判定与 sender_id（重新插入保持新鲜序；超容量从最旧弹出）。"""
        self._self_check_cache.pop(rawid, None)
        self._self_check_cache[rawid] = (now, verdict, sender_id)
        while len(self._self_check_cache) > self._SELF_CHECK_CACHE_MAX:
            oldest = next(iter(self._self_check_cache))
            self._self_check_cache.pop(oldest)
