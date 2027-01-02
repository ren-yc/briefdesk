"""RAG 引擎 — 批次索引、历史回填、混合检索与引用式问答编排。

写路径（post_insert 槽位）：before_run 锁外预嵌入 → run 锁内纯 SQLite 落库
（pipeline 骨架对存储相两槽统一探测可选钩子；run 内严禁网络调用）。
读路径（/api/rag/ask）：向量缓存（created_at 水位增量填充，解析放工作线程）
→ FTS 双路召回 → RRF 融合 → 拒答门 → AI 引用式回答。

出站假名化：证据行里的姓名/群名先看**实际派发端点**（供应商没有专用 rag_chat
时 override 会被丢弃、请求走主端点），远端才换成化名，本地原样；回答文本按请求
内逆映射还原。准备失败时这次回答的请求根本不发生——绝不回退成真名重发。

作用域语义（隐私边界，见 architecture.md）：启用会话恒为前提；
RAG_GROUP_ONLY（默认开）进一步限定群聊——停用会话即时不可问出。
RAG 五表与 FTS 影子表同属独立索引库；核心事实只读，索引写入由单元事务发布。
核心锁只能在索引锁之前获取，取消未能确认终态时隔离整条索引连接。
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import numpy as np

from briefdesk import ai_ports
from briefdesk.config import config
from briefdesk.db import (
    get_db,
    storage_lock,
)
from briefdesk.masking import PLACEHOLDER_ONLY_RE
from briefdesk.plugins.rag.config import RagSettings
from briefdesk.plugins.rag.db import (
    ChunkRow,
    backfill_candidates,
    clear_index_payloads,
    clear_skipped,
    delete_embeddings,
    ensure_fts,
    ensure_rag_schema,
    fetch_all,
    fetch_chunks_by_keys,
    fetch_new_embeddings,
    fetch_one,
    fetch_routes,
    fts_search,
    gc_orphans,
    mark_skipped,
    parse_embedding_rows,
    reconcile_chunk_item_ids,
    redirect_chunk_item_ids,
    skipped_recheck_candidates,
    skipped_recheck_keys,
    sync_fts,
    upsert_chunks,
    upsert_embeddings,
)
from briefdesk.plugins.rag.journal import JournalIOError, JournalLease, RagJournal
from briefdesk.plugins.rag.prompts import EvidenceNames, build_answer_prompt
from briefdesk.plugins.rag.storage import RagStorage
from briefdesk.pseudonym import (
    NameContext,
    PseudonymError,
    group_identity_key,
    person_identity_key,
    pseudonymize_enabled,
)
from briefdesk.types import BatchContext

logger = logging.getLogger(__name__)

_RRF_K = 60  # RRF 平滑常数（论文默认，抑制单路名次噪声）
_VEC_MIN_COS = 0.05  # 向量路最低余弦：低于此视为噪声不入融合
_EMBED_FAIL_BACKOFF_BASE = 60.0  # 回填失败退避基数（秒）
_EMBED_FAIL_BACKOFF_CAP = 600.0  # 退避封顶（秒）
_SKIPPED_RECHECK_BUDGET = 200
_INDEX_KEYS_CHUNK = 400
_READBACK_ATTEMPTS = 3  # 命中回读发现路由不一致时的整表重读轮数上限


def embed_fail_backoff(step: int) -> float:
    """回填嵌入失败的指数退避秒数（基数 60、封顶 600）。

    基数与封顶同处一地：维护循环只按轮次问本函数，不各自持有一半策略。
    """

    return min(_EMBED_FAIL_BACKOFF_BASE * (2**step), _EMBED_FAIL_BACKOFF_CAP)


def _indexable(content: str) -> bool:
    """OCR 失败/附件占位符不入检索索引。

    判定复用 pipeline 入口同一单源 `masking.PLACEHOLDER_ONLY_RE`（整条仅由
    方括号片段构成），吃的同样是原始 content —— `[图片][图片]`、`[语音通话]`
    等此前漏网的变体一并挡下，不再是七词白名单。
    """

    text = content.strip()
    return bool(text) and not PLACEHOLDER_ONLY_RE.match(text)


def _pick_backfill_content(*candidates: str) -> str:
    """按档案 → chunk → raw 的顺序取第一个可索引正文，都不可索引时取第一个非空白正文。"""

    for content in candidates:
        if _indexable(content):
            return content
    return next((content for content in candidates if content.strip()), "")


@dataclass
class Hit:
    """一条融合后的检索命中。"""

    chunk: ChunkRow
    cos: float  # 向量余弦；仅 FTS 命中时为 0.0
    rrf: float  # 双路倒数排名融合分
    has_fts: bool  # 是否被关键词路命中（拒答门的放行信号之一）


@dataclass
class _FusionEntry:
    """RRF 融合的中间累积态；身份与正文在命中后回读，不在这里持有。

    `cached_session` 与 `fts_evidence` 是两路召回各自的「当时依据」：向量腿带上它
    打分时用的会话，关键词腿带上它召回时的可搜索字段。回读时只按命中条数比对，
    不必为每一轮复制整份缓存索引。
    """

    cos: float = 0.0
    rrf: float = 0.0
    # 关键词腿单独的融合贡献：依据失效后这一腿的加分必须一并撤销，否则它还会把
    # 一条低相似度的命中排到前面，拒答门按它判定就会误拒。
    rrf_fts: float = 0.0
    rrf_vec: float = 0.0
    has_fts: bool = False
    has_vec: bool = False
    cached_session: tuple[str, str] | None = None
    # 缓存向量打分时对应的正文：正文被改写后分数不能贴到新正文上。
    vec_text: str | None = None
    # 关键词腿召回时的可搜索字段快照（正文、发送者名、群名）：FTS 的 MATCH 同时
    # 覆盖这三列，只比正文会漏掉「按旧姓名命中」这一整类。
    fts_evidence: tuple[str, str, str] | None = None


def _citation_index(n: object) -> int | None:
    """引用编号：接受 int（排除 bool）、整数值浮点与纯数字字符串；其它一律拒绝。

    此前 int(n) 把 True 当 1、把 "1" 当 1、任意异常类型静默跳过，语义不明确。
    整数值浮点（1.0）必须接受：JSON 模式下部分供应商把整数输出为浮点，拒绝
    会让显式引用列表整个落空、回答显示为无依据。
    """
    if isinstance(n, bool):
        return None
    if isinstance(n, int):
        return n
    if isinstance(n, float) and n.is_integer():
        return int(n)
    if isinstance(n, str) and n.strip().isdigit():
        return int(n.strip())
    return None


@dataclass
class AskResult:
    """一次问答的产出（refused=True 时 answer 为拒答文案、citations 为空）。"""

    refused: bool
    answer: str = ""
    citations: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class _VecSnapshot:
    """一次发布的完整向量缓存；安装只替换引用，绝不原地改字段。

    失败模式：此前条目、矩阵、维度、会话与水位分散在多个字段上逐个赋值，
    解析失败、取消或矩阵构造抛错时半套状态会留在引擎上——旧矩阵指向已逐出的
    key，或新条目配旧维度。收进一个不可变对象后，任何失败路径都只丢弃本次
    构造结果，读者永远看到一个自洽的整包。

    entries 内部字典按约定只读：安装后不再增删，更新一律构造新快照。
    """

    entries: dict[tuple[str, str], tuple[ChunkRow, np.ndarray]] = field(default_factory=dict)
    matrix: np.ndarray | None = None
    keys: tuple[tuple[str, str], ...] = ()
    chunks: tuple[ChunkRow, ...] = ()
    sessions: tuple[tuple[str, str], ...] = ()
    model: str | None = None
    watermark: str = ""
    count: int = 0
    dimension: int | None = None
    route_epoch: int = 0
    # 这份缓存覆盖的会话白名单。会话重新启用后它自己的向量早于当前水位，增量
    # 读取永远取不到，只能靠白名单变化触发整表重读。
    allowed: frozenset[tuple[str, str]] = frozenset()


def _resolve_redirect(item_id: str, redirects: dict[str, str]) -> str:
    """沿重定向映射链式解析最终存活 item_id（带防环守卫）。"""
    seen: set[str] = set()
    cur = item_id
    while cur in redirects and cur not in seen:
        seen.add(cur)
        cur = redirects[cur]
    return cur


def _is_missing_burst_members_table(exc: aiosqlite.OperationalError) -> bool:
    """仅放行「旧库无 burst_members 表」的 OperationalError，其余锁/IO 故障必须上抛。"""
    msg = str(exc).lower()
    return "no such table" in msg and "burst_members" in msg


async def _core_item_map_for_keys(
    core: aiosqlite.Connection, keys: list[tuple[str, str]]
) -> dict[tuple[str, str], str]:
    """从核心库 items 与 burst_members 批量查询权威 (source, msg_id) → item_id。

    采用候选键驱动的 `WITH candidate_keys ... JOIN`（与 `_backfill_bodies` 同结构），
    确保 SQLite 走 `(source, msg_id)` / `(source, source_msg_id)` 复合索引而非全表扫描；
    仅在旧库缺 `burst_members` 表时兼容回退，其余 OperationalError（如锁繁忙/IO 故障）
    直接上抛，防止把暂时不可读误当「无卡片归属」清空已有引用。
    """
    unique_keys = list(dict.fromkeys((s, m) for s, m in keys if s and m))
    if not unique_keys:
        return {}
    mapping: dict[tuple[str, str], str] = {}
    for start in range(0, len(unique_keys), _INDEX_KEYS_CHUNK):
        chunk = unique_keys[start : start + _INDEX_KEYS_CHUNK]
        placeholders = ", ".join("(?, ?)" for _ in chunk)
        flat = [value for pair in chunk for value in pair]
        try:
            bm_rows = await fetch_all(
                core,
                f"WITH candidate_keys(source,msg_id) AS (VALUES {placeholders}) "
                "SELECT bm.source, bm.msg_id, bm.item_id "
                "FROM candidate_keys k JOIN burst_members bm "
                "ON bm.source = k.source AND bm.msg_id = k.msg_id "
                "WHERE bm.item_id <> ''",
                flat,
            )
            for row in bm_rows:
                mapping[(str(row["source"]), str(row["msg_id"]))] = str(row["item_id"])
        except aiosqlite.OperationalError as exc:
            if not _is_missing_burst_members_table(exc):
                raise
        item_rows = await fetch_all(
            core,
            f"WITH candidate_keys(source,msg_id) AS (VALUES {placeholders}) "
            "SELECT i.source, i.source_msg_id, i.id "
            "FROM candidate_keys k JOIN items i "
            "ON i.source = k.source AND i.source_msg_id = k.msg_id",
            flat,
        )
        for row in item_rows:
            mapping[(str(row["source"]), str(row["source_msg_id"]))] = str(row["id"])
    return mapping


async def _all_core_item_map(
    core: aiosqlite.Connection,
) -> dict[tuple[str, str], str]:
    """全量读取核心库权威 (source, msg_id) → item_id（maintenance_gc 对账用）。"""
    mapping: dict[tuple[str, str], str] = {}
    try:
        for row in await fetch_all(
            core,
            "SELECT source, msg_id, item_id FROM burst_members WHERE item_id <> ''",
        ):
            mapping[(str(row["source"]), str(row["msg_id"]))] = str(row["item_id"])
    except aiosqlite.OperationalError as exc:
        if not _is_missing_burst_members_table(exc):
            raise
    for row in await fetch_all(
        core,
        "SELECT source, source_msg_id, id FROM items WHERE source_msg_id <> ''",
    ):
        mapping[(str(row["source"]), str(row["source_msg_id"]))] = str(row["id"])
    return mapping


class RagEngine:
    """RAG 检索引擎（rag 插件私有，经模块级单例暴露给路由层）。"""

    def __init__(
        self,
        settings: RagSettings,
        db_factory: Callable[[], Awaitable[aiosqlite.Connection]] | None = None,
        storage: RagStorage | None = None,
        journal: RagJournal | None = None,
    ) -> None:
        self.settings = settings
        self._journal = journal
        self.recovery_state = "pending" if journal is not None else "ready"
        self.recovery_reason = ""
        self._recovery_lock = asyncio.Lock()
        # 释放租约失败时保留对象，下一轮先补释放，避免「清单已空」把连接级
        # 故障直接改写成 ready：租约文件还在磁盘上，别的进程仍会被挡住。
        self._lease_release_pending: JournalLease | None = None
        # 核心事实只读；索引存储独立管理连接与生命周期。
        self._db_factory = db_factory or (lambda: get_db())
        self.storage = storage
        self._closed = False
        # FTS 可用性惰性探测结果（None=未探测；False=纯向量模式）
        self._fts_enabled: bool | None = None
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()
        self._skipped_recheck_cursor: tuple[str, str] | None = None
        # 向量缓存：created_at 水位增量填充；模型切换/行数回退全量重建。
        # 整包快照：条目、矩阵、维度、会话、模型与水位一起安装（见 _VecSnapshot）。
        self._vec = _VecSnapshot()
        # 整表重读义务：全量读取失败、刷新中途改读整表、清空载荷（删除不产生
        # 新行，水位与行数都看不出它）、写入时间早于已提交最大版本（校时回退
        # 或并发发布更高水位）、跨模型覆盖同一个键，都登记它。
        self._vec_full_retry = False
        # 登记序号：刷新只能清掉自己在读取开始前就看到的义务。读取期间新登记的
        # 义务必须留给下一轮——删除与早时间戳写入不会产生可见的新行，被吞一次
        # 就永久留在缓存里。
        self._vec_full_obligation = 0
        # 已提交路由的世代：只在有 chunk 真的换了会话且事务提交成功后前进。
        # 路由迁移不产生新的向量行、不动 created_at 水位，缓存里的会话裁剪
        # 因此无法自己发现它；没有这个信号，刚迁入的消息在新会话里一直问不出。
        self._route_epoch = 0
        # 漂移目标维度：整表重读期间必须沿用已判定的新维度，不能被全表
        # 旧维度的多数票推翻；跨刷新保留，失败重试也不会丢掉这个依据。
        self._vec_target_dim: int | None = None
        # 结算收尾的待安装条目：先局部裁剪，再由 _rebuild_matrix 构造并安装。
        self._pending_entries: dict[
            tuple[str, str], tuple[ChunkRow, np.ndarray]
        ] | None = None
        # 退役状态不可逆；缓存清空或关闭不能恢复未决索引连接。
        self._embed_settle_failed = False
        self._refresh_lock = asyncio.Lock()
        # 嵌入降级自愈：before_run 成功前最多踢一次回填，防供应商宕机刷踢
        self._kicked_since_embed_ok = False
        self._stale_warned = False
        # 回填维护循环观测位（plugin 循环据此做失败退避）
        self.last_cycle_embed_failed = False
        # 维护循环拉起钩子（plugin.activate 注入；reindex 经此重启循环）
        self.on_backfill_kick: Callable[[], None] | None = None

    @property
    def recovery_ready(self) -> bool:
        return self.recovery_state == "ready"

    @property
    def schema_ready(self) -> bool:
        return self._schema_ready

    # 旧字段名保留为快照视图：读取看到的是同一份已安装快照，任何写入都必须
    # 整包替换。setter 只为测试与控制路径构造前置状态，不用于逐字段修改。

    @property
    def _vec_entries(self) -> dict[tuple[str, str], tuple[ChunkRow, np.ndarray]]:
        return self._vec.entries

    @property
    def _matrix(self) -> np.ndarray | None:
        return self._vec.matrix

    @property
    def _matrix_keys(self) -> list[tuple[str, str]]:
        return list(self._vec.keys)

    @property
    def _matrix_chunks(self) -> list[ChunkRow]:
        return list(self._vec.chunks)

    @property
    def _matrix_sessions(self) -> list[tuple[str, str]]:
        return list(self._vec.sessions)

    @property
    def _vec_model(self) -> str | None:
        return self._vec.model

    @_vec_model.setter
    def _vec_model(self, value: str | None) -> None:
        self._vec = replace(self._vec, model=value)

    @property
    def _vec_watermark(self) -> str:
        return self._vec.watermark

    @_vec_watermark.setter
    def _vec_watermark(self, value: str) -> None:
        self._vec = replace(self._vec, watermark=value)

    @property
    def _vec_count_seen(self) -> int:
        return self._vec.count

    @_vec_count_seen.setter
    def _vec_count_seen(self, value: int) -> None:
        self._vec = replace(self._vec, count=value)

    def _require_full_refresh(self) -> None:
        """登记整表重读义务；只有覆盖了本次登记的成功全量读取才能清除。"""

        self._vec_full_obligation += 1
        self._vec_full_retry = True

    def _confirm_full_refresh(self, obligation: int) -> None:
        """清除本轮全量读取开始前已存在的义务；读取期间的新登记留给下一轮。"""

        if self._vec_full_obligation == obligation:
            self._vec_full_retry = False

    @property
    def embed_settlement_failed(self) -> bool:
        """索引整条连接的隔离状态，绝不污染核心去重连接。"""
        return self._closed or self._embed_settle_failed or bool(
            self.storage and (self.storage.is_quarantined or self.storage.is_closed)
        )

    @property
    def status_snapshot(self) -> dict[str, object]:
        if self.storage is not None:
            return self.storage.status_snapshot
        return {"rag_chunks": 0, "rag_chunk_embeddings": 0, "fts_tokenizer": ""}

    def _raise_if_retired(self) -> None:
        if self.embed_settlement_failed:
            raise RuntimeError("RAG 索引连接已隔离，请重启应用")
        if self.storage is not None:
            self.storage.require_usable()

    async def teardown(self) -> None:
        self._closed = True
        try:
            if self.storage is not None:
                await self.storage.close()
        finally:
            self._vec_cache_clear()
            self._vec_full_retry = False

    async def _ensure_db_ready(self) -> None:
        self._raise_if_retired()
        if self.storage is None:
            self.storage = RagStorage(config.db_path)
        if not self._schema_ready:
            core = await self._db_factory()
            async with self._schema_lock:
                if not self._schema_ready:
                    facts = await fetch_all(core, "SELECT source, msg_id, sender_id FROM raw_messages")
                    sender_ids = {(row["source"], row["msg_id"]): row["sender_id"] or "" for row in facts}
                    async with self.storage.transaction() as index:
                        await ensure_rag_schema(index, sender_ids)
                        enabled = await ensure_fts(index)
                    self._fts_enabled = enabled
                    if not enabled:
                        logger.warning("rag: FTS 不可用，降级纯向量检索")
                    self._schema_ready = True

    async def prepare(self) -> None:
        """持核心存储锁装配索引表；不初始化或提交核心库，关闭由引擎负责。"""
        await self._ensure_db_ready()

    @staticmethod
    async def _allowed_sessions(
        db: aiosqlite.Connection, group_only: bool, session_id: str | None
    ) -> set[tuple[str, str]]:
        """当前可检索会话集合（恒非 None；group_only 关且未收窄时含全部启用会话）。

        启用状态每次查询现取——停用会话即时失效，不依赖索引期快照。
        返回 (source, session_id) 元组集合（跨源撞名安全），恒非 None。
        """

        sql = "SELECT source, session_id FROM sessions WHERE enabled = 1"
        params: list[object] = []
        if group_only:
            sql += " AND is_group = 1"
        if session_id is not None:
            sql += " AND session_id = ?"
            params.append(session_id)
        rows = await fetch_all(db, sql, params)
        return {(r["source"], r["session_id"]) for r in rows}

    # ------------------------------------------------------------ 索引路径 --

    async def _persist_chunks(
        self, rows: list[ChunkRow], emb_items: list[tuple[str, str]],
        emb_vecs: list[list[float]], model: str, *,
        sender_id_fill_only: bool = False, clear_skipped: bool = True,
        skipped_keys: list[tuple[str, str]] | None = None,
        unindexable_chunk_keys: list[tuple[str, str]] | None = None,
        preserve_current_route: bool = False,
        authoritative_item_id: bool = False,
    ) -> bool:
        """先持久化意图，再把 chunk、FTS 与向量作为一个索引单元发布。

        preserve_current_route 供后台写入使用：嵌入在锁外等待期间，实时批次
        可能已把路由迁到别的会话，输入快照里的会话与群名已过期。必须在索引
        单元内重读已提交路由，否则回填会把归属写回 raw 的首次路由——已迁出
        旧会话的消息会被旧会话重新问出来（回归见 test_rag_plugin.py 的
        TestRagRoutingAuthority）。
        """
        keys = [(row.source, row.msg_id) for row in rows]
        if keys and self._journal is not None:
            try:
                self._journal.record(keys)
            except JournalIOError:
                logger.exception("rag: 意图清单写入失败，跳过本批索引写入")
                self.last_cycle_embed_failed = True
                return False
        self._raise_if_retired()
        await self._ensure_db_ready()
        assert self.storage is not None
        allowed = None
        if preserve_current_route:
            core = await self._db_factory()
            allowed = await self._allowed_sessions(core, self.settings.group_only, None)
        moved = False
        route_checked = False
        dropped: list[tuple[str, str]] = []
        stale_stamp = False
        stale_model = False
        stale_vectors: list[tuple[str, str]] = []
        prior: dict[tuple[str, str], ChunkRow] = {}
        new_content: dict[tuple[str, str], str] = {}
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            async with self.storage.transaction() as index:
                # 已提交路由既用于后台写入的归属保护，也用于判断这一批是否真的
                # 改了路由：只有路由变化才要让检索侧丢掉缓存的会话裁剪，身份
                # 更新由命中回读处理，不需要动缓存。
                routes = await fetch_routes(index, keys)
                # 这一批写入之前的正文：用于判断「改了正文却没配新向量」。
                prior = await fetch_chunks_by_keys(index, keys) if keys else {}
                if allowed is not None and keys:
                    preserved: list[ChunkRow] = []
                    for row in rows:
                        route = routes.get((row.source, row.msg_id))
                        preserved.append(
                            replace(row, session_id=route[0], group_name=route[1])
                            if route is not None else row
                        )
                    rows = preserved
                    # 快照里的路由可能已出域：清空载荷但保留路由事实，并确认
                    # 意图清单，避免恢复循环反复重试同一批出域键。
                    dropped = [(row.source, row.msg_id) for row in rows
                               if (row.source, row.session_id) not in allowed]
                    await clear_index_payloads(index, dropped)
                    kept = {(row.source, row.msg_id) for row in rows} - set(dropped)
                    rows = [row for row in rows if (row.source, row.msg_id) in kept]
                    pairs = [(key, vec) for key, vec in zip(emb_items, emb_vecs, strict=True)
                             if key in kept]
                    emb_items = [key for key, _ in pairs]
                    emb_vecs = [vec for _, vec in pairs]
                moved = any(
                    routes[(row.source, row.msg_id)][0] != row.session_id
                    for row in rows
                    if (row.source, row.msg_id) in routes
                )
                route_checked = True
                new_content = {(row.source, row.msg_id): row.content for row in rows}
                # 正文改写却没有配上新向量时，旧向量再也证明不了与新正文同版本：
                # 留着它会让下一次刷新读到「旧向量 + 新正文」，旧分数照样能用。
                rewritten_keys = [
                    key for key in keys
                    if key in prior and key in new_content
                    and prior[key].content != new_content[key]
                ]
                await self._clear_unindexable_chunks(index, unindexable_chunk_keys or [])
                await mark_skipped(index, skipped_keys or [])
                if authoritative_item_id:
                    await upsert_chunks(
                        index,
                        rows,
                        sender_id_fill_only=sender_id_fill_only,
                        clear_skipped=clear_skipped,
                        authoritative_item_id=True,
                    )
                else:
                    await upsert_chunks(
                        index,
                        rows,
                        sender_id_fill_only=sender_id_fill_only,
                        clear_skipped=clear_skipped,
                    )
                if self._fts_enabled:
                    await sync_fts(index, rows)
                if rewritten_keys:
                    stale_vectors = [
                        key for key in rewritten_keys if key not in set(emb_items)
                    ]
                    if stale_vectors:
                        await delete_embeddings(index, stale_vectors)
                if emb_items:
                    # 覆盖之前先取邻行最大版本：被覆盖的那一行可能就是库里唯一的
                    # 最新版本，覆盖后库里的最大值退回本批写入的时间戳，事后再读
                    # 最大值就看不见「已经有过更高版本」这件事了。
                    prior_row = await fetch_one(
                        index,
                        "SELECT MAX(created_at) AS newest FROM rag_chunk_embeddings",
                    )
                    prior_newest = (
                        (prior_row["newest"] or "") if prior_row is not None else ""
                    )
                    await upsert_embeddings(
                        index, emb_items, emb_vecs, model, stamp,
                    )
                    # 判断这一批是否落在增量区间之外：增量读取按 `created_at`
                    # 取行，只要库里已有更晚的版本（含正在发布、尚未安装的水位），
                    # 或者已安装水位本身更高（校时回退），这批写入就永远读不到。
                    stale_stamp = stamp < max(prior_newest, self._vec.watermark)
                    stale_model = model != ai_ports.embed_model_name()
        except BaseException:
            # 提交可能已落地而等待被取消（结算确认整批已提交后仍重抛取消），
            # 事务体里的 moved 既不可信也不完整。只有「确实改过路由」或「还没
            # 来得及比对路由」的批次才保守推进一次世代：多算一次只让下一次
            # 检索多一次整表重读，漏算会让新会话一直问不出；身份更新失败或
            # 整批回滚不该触发整表重读。
            if not route_checked or moved:
                self._route_epoch += 1
            if dropped or unindexable_chunk_keys or emb_items or stale_vectors:
                # 删除与向量写入可能都已落地：这两类改动不产生可见的新行，
                # 靠后续增量读取补不回来，取消也要按「可能已提交」登记。
                self._require_full_refresh()
            raise
        if moved:
            # 事务已提交：现在推进路由世代，让下一次检索整表重读会话裁剪。
            self._route_epoch += 1
        if stale_vectors:
            self._require_full_refresh()
        if dropped or unindexable_chunk_keys:
            # 清载荷删掉了向量行但键还在：同批新增可能把总数补平，行数回退看不
            # 出这次删除，增量读取也永远看不到删除的行。缓存留着这些已删向量
            # 的候选会占满召回窗口——回读把它们剔除后不再补召回，正确候选就被
            # 挤掉了。交给下一次刷新整表重读收口。
            self._require_full_refresh()
        if emb_items and stale_stamp:
            self._require_full_refresh()
        if emb_items and stale_model:
            # 换模型的批次晚到：同一个键只有一行向量，这次覆盖会顶掉当前模型
            # 的那一行，而命中回读只核对 chunk，看不出向量已经换了模型。
            self._require_full_refresh()
        acknowledged = [*emb_items, *dropped]
        if acknowledged and self._journal is not None:
            try:
                self._journal.ack(acknowledged)
            except JournalIOError:
                logger.warning("rag: 意图清单确认失败，保留本批键等待恢复", exc_info=True)
        # 整批被裁掉的写也算索引单元完成：清载荷已提交、清单已确认，恢复调用方
        # 不能因为它「没有写向量」就报未完成并进入失败退避。
        return bool(emb_items) or bool(dropped)

    async def _pending_content(
        self, db: aiosqlite.Connection, key: tuple[str, str],
        allowed: set[tuple[str, str]],
    ) -> tuple[ChunkRow | None, bool]:
        source, msg_id = key
        raw = await fetch_one(db, "SELECT * FROM raw_messages WHERE source=? AND msg_id=?", key)
        assert self.storage is not None
        async with self.storage.read() as index:
            chunk = await fetch_one(index, "SELECT * FROM rag_chunks WHERE source=? AND msg_id=?", key)
        archive = await fetch_one(db, "SELECT content FROM enriched_messages WHERE source=? AND msg_id=?", key)
        content = _pick_backfill_content(
            archive["content"] if archive is not None else "",
            chunk["content"] if chunk is not None else "",
            raw["content"] if raw is not None else "",
        )
        hosted = any(host is not None for host in (raw, chunk))
        # 归属以已提交路由为准，raw 只是首次建索引时的回退来源；用 raw 判
        # 作用域会把已迁移的消息当成出域（漏索引），或让出域消息借旧会话复活。
        # 空会话同样是已提交值，按无检索权限处理，不借用 raw 的权限。
        route = chunk if chunk is not None else raw
        metadata = raw if raw is not None else chunk
        if route is not None and (source, route["session_id"]) not in allowed:
            # 恢复不授予重新出境权限；已退出索引范围的正文不得发给嵌入供应商。
            # 返回不可索引让调用方清空载荷并保留路由后 ack，写回前同样复查范围。
            return None, hosted
        if not hosted or not _indexable(content):
            return None, hosted
        core_items = await _core_item_map_for_keys(db, [key])
        # 核心 items + burst_members 是唯一权威：核心无归属时必须置 ""，不得借用旧 chunk UUID
        item_id = core_items.get(key, "")
        return ChunkRow(
            source=source, msg_id=msg_id, content=content,
            session_id=route["session_id"] if route is not None else "",
            group_name=route["group_name"] if route is not None else "",
            sender_name=metadata["sender_name"] if metadata is not None else "",
            sender_id=metadata["sender_id"] if metadata is not None else "",
            msg_time=raw["timestamp"] if raw is not None else chunk["msg_time"] if chunk is not None else 0,
            item_id=item_id,
        ), hosted

    async def _delete_pending_indexes(self, keys: list[tuple[str, str]]) -> None:
        if not keys:
            return
        self._raise_if_retired()
        assert self.storage is not None
        try:
            async with self.storage.transaction() as index:
                await clear_index_payloads(index, keys)
        except BaseException:
            # 提交已入队或已落地时取消等待，结算确认后仍会重抛：删除可能已经
            # 生效，义务不能跟着异常一起丢掉。
            self._require_full_refresh()
            raise
        # 载荷已清、向量行已删，键却还在：缓存留着这些键的旧向量会占满召回
        # 窗口。删除不产生新行，水位与行数都看不出它，只能靠整表重读收口。
        self._require_full_refresh()

    async def recover_pending(self) -> None:
        """恢复待办键时一律重嵌入：旧向量无法证明与当前正文同版本。"""
        async with self._recovery_lock:
            if self._journal is None:
                self.recovery_state = "ready"
                return
            if self._lease_release_pending is not None:
                try:
                    self._lease_release_pending.release()
                except JournalIOError as exc:
                    self.recovery_state = "failed"
                    self.recovery_reason = str(exc)
                    logger.exception("rag: 恢复租约补释放仍失败")
                    return
                self._lease_release_pending = None
            self.recovery_reason = ""
            lease = None
            try:
                pending = self._journal.read()
                if not pending:
                    self.recovery_state = "ready"
                    return
                self.recovery_state = "running"
                self._raise_if_retired()
                # 租约获取保持同步调用：临界区只有几个本地文件操作；挪到线程池后，
                # await 被取消时工作线程仍可能建出租约文件而调用方拿不到句柄，
                # 正好复现「文件写着本进程 PID 却无人释放」的状态。
                lease = self._journal.acquire_lease()
                if lease is None:
                    self.recovery_state = "pending"
                    self.recovery_reason = "其他进程正在恢复"
                    return
                async with storage_lock:
                    await self._ensure_db_ready()
                    db = await self._db_factory()
                model = ai_ports.embed_model_name()
                for start in range(0, len(pending), self.settings.backfill_batch):
                    keys = [entry[:2] for entry in pending[start:start + self.settings.backfill_batch]]
                    rows: list[ChunkRow] = []
                    async with storage_lock:
                        self._raise_if_retired()
                        allowed = await self._allowed_sessions(db, self.settings.group_only, None)
                        for key in keys:
                            row, _ = await self._pending_content(db, key, allowed)
                            if row is not None:
                                rows.append(row)
                    vectors = await ai_ports.embed_texts([row.content for row in rows]) if rows else []
                    if len(vectors) != len(rows):
                        raise RuntimeError(f"恢复嵌入返回数不符（{len(vectors)}/{len(rows)}）")
                    async with storage_lock:
                        self._raise_if_retired()
                        allowed = await self._allowed_sessions(db, self.settings.group_only, None)
                        current_rows: list[ChunkRow] = []
                        current_vectors: list[list[float]] = []
                        dropped: list[tuple[str, str]] = []
                        snapshots = {(row.source, row.msg_id): (row, vector) for row, vector in zip(rows, vectors, strict=True)}
                        for key in keys:
                            current, hosted = await self._pending_content(db, key, allowed)
                            if current is None:
                                dropped.append(key)
                                if not hosted:
                                    logger.info("rag: 恢复键已无宿主，删除派生索引：%s", key)
                            elif key in snapshots and current.content == snapshots[key][0].content:
                                current_rows.append(current)
                                current_vectors.append(snapshots[key][1])
                        await self._delete_pending_indexes(dropped)
                        if dropped:
                            self._journal.ack(dropped)
                        if current_rows and not await self._persist_chunks(
                            current_rows, [(row.source, row.msg_id) for row in current_rows],
                            current_vectors, model, sender_id_fill_only=True, clear_skipped=True,
                            preserve_current_route=True,
                            authoritative_item_id=True,
                        ):
                            raise RuntimeError("恢复索引写入未完成")
                if self._journal.read():
                    raise RuntimeError("恢复期间正文或清单变化，等待重试")
                self.recovery_state = "ready"
            except asyncio.CancelledError:
                self.recovery_state = "pending"
                raise
            except Exception as exc:
                self.recovery_state = "failed"
                self.recovery_reason = str(exc)
                logger.exception("rag: 索引意图恢复失败，等待维护重试")
            finally:
                if lease is not None:
                    try:
                        lease.release()
                    except JournalIOError as exc:
                        self._lease_release_pending = lease
                        self.recovery_state = "failed"
                        self.recovery_reason = str(exc)
                        logger.exception("rag: 恢复租约释放失败")

    async def before_run(self, batch: BatchContext) -> None:
        """锁外预嵌入：只允许在这里发生网络调用。

        向量写入 batch.preembeddings（批上下文级，每批新建天然隔离）——
        引擎级共享字典会在并发批次（实时批 flush 与回填同时跑）下互相
        clear 丢向量。
        """
        candidates = [m for m in batch.messages if _indexable(m.content)]
        missing = []
        reused = False
        for msg in candidates:
            cached = (batch.shared_embeddings.lookup(
                msg.content, ai_ports.embed_model_name(),
                expected_dim=self._vec.dimension if self._vec.model == ai_ports.embed_model_name() else None,
            ) if batch.shared_embeddings is not None else None)
            if cached is None:
                missing.append(msg)
            else:
                batch.preembeddings[(msg.source, msg.msg_id)] = list(cached)
                reused = True
        candidates = missing
        if not candidates:
            if reused:
                self._kicked_since_embed_ok = False
            return
        try:
            vectors = await ai_ports.embed_texts([m.content for m in candidates])
        except Exception:
            # 内容仍会在 run 入索引，缺失向量由维护循环的反连接自动补齐
            logger.exception("rag: 批次预嵌入失败（本批仅跳过嵌入）")
            return
        if len(vectors) != len(candidates):
            logger.warning(
                "rag: 嵌入返回数不符（%d/%d），本批仅跳过嵌入",
                len(vectors), len(candidates),
            )
            return
        for msg, vec in zip(candidates, vectors):
            batch.preembeddings[(msg.source, msg.msg_id)] = vec
        self._kicked_since_embed_ok = False  # 嵌入恢复，允许后续再次降级自愈

    async def run(self, batch: BatchContext) -> None:
        """锁内落库：纯 SQLite 操作，禁止任何网络调用。"""

        db = await self._db_factory()
        redirects = getattr(batch, "item_redirects", None) or {}
        resolved_redirects = {
            old: _resolve_redirect(old, redirects)
            for old in redirects
            if old and _resolve_redirect(old, redirects) != old
        }
        if resolved_redirects:
            self._raise_if_retired()
            await self._ensure_db_ready()
            assert self.storage is not None
            try:
                async with self.storage.transaction() as index:
                    self._raise_if_retired()
                    redirected = await redirect_chunk_item_ids(index, resolved_redirects)
            except BaseException:
                # 同删除/GC 路径：更新可能已入队或提交，取消/异常时登记全量刷新义务
                self._require_full_refresh()
                raise
            if redirected:
                self._require_full_refresh()

        allowed = await self._allowed_sessions(db, self.settings.group_only, None)
        # 核心 items/burst_members 为权威归属（避免过期 InsertedRow 或 Case 1 重放丢归属）；
        # 仅在核心无记录时（如隔离单测直调 RagEngine）回退经重定向解析的 batch.inserted。
        fallback_map: dict[tuple[str, str], str] = {}
        for r in batch.inserted:
            final_id = _resolve_redirect(r.item_id, resolved_redirects)
            mids = r.member_msg_ids if r.member_msg_ids else (r.msg.msg_id,)
            for mid in mids:
                fallback_map[(r.msg.source, mid)] = final_id
        core_map = await _core_item_map_for_keys(
            db, [(m.source, m.msg_id) for m in batch.messages]
        )
        rows: list[ChunkRow] = []
        emb_items: list[tuple[str, str]] = []
        emb_vecs: list[list[float]] = []
        model = ai_ports.embed_model_name()
        for msg in batch.messages:
            if not _indexable(msg.content):
                continue
            if (msg.source, msg.session_id) not in allowed:
                continue
            key = (msg.source, msg.msg_id)
            item_id = core_map.get(key) or fallback_map.get(key, "")
            row = ChunkRow(
                source=msg.source,
                msg_id=msg.msg_id,
                session_id=msg.session_id,
                group_name=msg.group_name,
                sender_name=msg.sender_name,
                msg_time=msg.timestamp,
                content=msg.content,
                item_id=item_id,
                sender_id=msg.sender_id,
            )
            rows.append(row)
            vec = batch.preembeddings.pop((row.source, row.msg_id), None)
            if vec is not None:
                emb_items.append((row.source, row.msg_id))
                emb_vecs.append(vec)
        if not rows:
            return
        embedded = await self._persist_chunks(rows, emb_items, emb_vecs, model)
        # 内容已入索引但零向量：嵌入能力在而预嵌入没发生 → 自愈踢一次
        if (
            not embedded
            and ai_ports.is_embedding_enabled()
            and not self._kicked_since_embed_ok
            and self.request_backfill()
        ):
            self._kicked_since_embed_ok = True
            logger.warning("rag: 实时批次缺向量，已触发补齐回填")
        # 未被消费的 preembeddings（如整批被作用域过滤）随批上下文丢弃，
        # 不存在跨批串味：BatchContext 每批新建

    # ------------------------------------------------------------ 历史回填 --

    async def backfill_step(self, now_ts: int) -> int:
        """单轮有界回填：索引窗口内缺失/模型失配的 raw_messages。

        反连接条件天然可续跑：嵌入失败或预算截断的行下一轮仍会被选中；
        返回本轮处理条数，0 表示回填完成。backfill_days：>0 窗口天，
        0 关闭，-1 全量。last_cycle_embed_failed 供维护循环做失败退避。

        写路径持 pipeline 存储锁（本方法运行于维护循环、不在锁内）：
        核心事实在索引锁外读取，chunks/FTS/skipped 落独立索引单元；
        嵌入（网络）在锁外。
        """

        self.last_cycle_embed_failed = False
        # 退役态直接拒绝：缺向量的行会被反连接每轮重新选中，继续跑就是
        # 无退避的重复消费；重启后由首轮回填补齐。
        self._raise_if_retired()
        # 先建表再判 days=0：维护循环在全新库上也要能安全空转（GC/预热依赖表）
        await self._ensure_db_ready()
        if self.settings.backfill_days == 0:
            return 0
        model = ai_ports.embed_model_name()
        assert self.storage is not None
        raw_rows: list[dict] = []
        after: tuple[int, str, str] | None = None
        budget = self.settings.backfill_budget_per_cycle
        while len(raw_rows) < budget:
            async with storage_lock:
                self._raise_if_retired()
                core = await self._db_factory()
                allowed = await self._allowed_sessions(core, self.settings.group_only, None)
                sql = "SELECT source,msg_id,session_id,timestamp FROM raw_messages WHERE 1=1"
                params: list[object] = []
                if self.settings.backfill_days > 0:
                    sql += " AND timestamp >= ?"
                    params.append(now_ts - self.settings.backfill_days * 86400)
                if after is not None:
                    sql += " AND (timestamp < ? OR (timestamp = ? AND (source,msg_id) > (?,?)))"
                    params.extend((after[0], *after))
                facts = [dict(row) for row in await fetch_all(
                    core, sql + " ORDER BY timestamp DESC,source,msg_id LIMIT ?", [*params, _INDEX_KEYS_CHUNK],
                )]
                if not facts:
                    break
                async with self.storage.read() as db:
                    candidates = await backfill_candidates(db, facts, model, allowed, len(facts))
                start = 0
                while start < len(candidates) and len(raw_rows) < budget:
                    batch = candidates[start:start + budget - len(raw_rows)]
                    bodies = await self._backfill_bodies(core, batch)
                    raw_rows.extend(row for row in bodies if any(
                        (row[field] or "").strip(" \t")
                        for field in ("archived_content", "chunk_content", "raw_content")
                    ))
                    start += len(batch)
                after = (facts[-1]["timestamp"], facts[-1]["source"], facts[-1]["msg_id"])
            if len(facts) < _INDEX_KEYS_CHUNK:
                break
            await asyncio.sleep(0)
        rows: list[ChunkRow] = []
        skipped_keys: list[tuple[str, str]] = []
        unindexable_chunk_keys: list[tuple[str, str]] = []
        for raw_row in raw_rows:
            content = _pick_backfill_content(
                raw_row["archived_content"] or "",
                raw_row["chunk_content"] or "",
                raw_row["raw_content"] or "",
            )
            if _indexable(content):
                rows.append(ChunkRow(
                    source=raw_row["source"], msg_id=raw_row["msg_id"],
                    session_id=raw_row["session_id"], group_name=raw_row["group_name"],
                    sender_name=raw_row["sender_name"], msg_time=raw_row["msg_time"],
                    content=content, sender_id=raw_row["sender_id"], item_id=raw_row["item_id"],
                ))
            else:
                skipped_keys.append((raw_row["source"], raw_row["msg_id"]))
                if raw_row["chunk_content"] is not None:
                    unindexable_chunk_keys.append((raw_row["source"], raw_row["msg_id"]))
        # 无可索引正文的行登记 skipped（无 chunk 时出队，正文入索引即清账）。
        # 登记 commit 与落库同持存储锁，此处仅计算键。
        if not rows:
            async with storage_lock, self.storage.transaction() as db:
                await self._clear_unindexable_chunks(db, unindexable_chunk_keys)
                await mark_skipped(db, skipped_keys)
            return len(skipped_keys)
        # 分批嵌入 + 逐批数量守卫：供应商短返回时截断到已对齐前缀，
        # 防错位向量静默落库（反连接无法纠正的错误数据）
        # 锁外嵌入期间实时批次仍可改写 chunk，回填随后写回旧正文与自洽向量；
        # 可索引档案是不可变权威，既有竞态限于无档案的未处理重试窗口，
        # 此处只修正文择优与账本失效，不扩展既有正文并发写入契约。
        vectors: list[list[float]] = []
        failed = False
        batch_size = self.settings.backfill_batch
        for start in range(0, len(rows), batch_size):
            part = rows[start : start + batch_size]
            try:
                part_vecs = await ai_ports.embed_texts([r.content for r in part])
            except Exception:
                logger.exception("rag: 回填嵌入批次失败（已得 %d 条）", len(vectors))
                failed = True
                break
            if len(part_vecs) != len(part):
                logger.warning(
                    "rag: 回填嵌入返回数不符（%d/%d），截断至已对齐前缀",
                    len(part_vecs), len(part),
                )
                failed = True
                break
            vectors.extend(part_vecs)
        # 截断到已对齐前缀：向量少于行数时只登记配对上的那部分，
        # 其余行仍入 chunks（反连接下轮按缺向量重新选回）
        paired = min(len(vectors), len(rows))
        async with storage_lock:
            # 锁外等待嵌入期间，实时 merge 可能已完成 B→A 归属转移；持锁写入前重查核心权威
            # item_id，避免把过期快照中的旧 UUID 反写回 rag_chunks 撤销即时重定向。
            core = await self._db_factory()
            fresh_item_map = await _core_item_map_for_keys(
                core, [(r.source, r.msg_id) for r in rows]
            )
            rows = [
                replace(r, item_id=fresh_item_map.get((r.source, r.msg_id), ""))
                for r in rows
            ]
            await self._persist_chunks(
                rows,
                [(r.source, r.msg_id) for r in rows[:paired]],
                vectors[:paired],
                model,
                sender_id_fill_only=True,
                preserve_current_route=True,
                skipped_keys=skipped_keys,
                unindexable_chunk_keys=unindexable_chunk_keys,
            )
        self.last_cycle_embed_failed = failed or self.last_cycle_embed_failed
        logger.info("rag: 回填本轮处理 %d 条（含向量 %d 条）", len(rows), paired)
        return len(rows)

    # ------------------------------------------------------------ 维护循环 --

    async def _backfill_bodies(self, core: aiosqlite.Connection, candidates: list[dict]) -> list[dict]:
        if not candidates:
            return []
        placeholders = ", ".join("(?, ?)" for _ in candidates)
        params = [value for row in candidates for value in (row["source"], row["msg_id"])]
        try:
            bodies = await fetch_all(
                core,
                f"WITH candidate_keys(source,msg_id) AS (VALUES {placeholders}) "
                "SELECT r.source,r.msg_id,r.session_id,r.group_name,r.sender_name,"
                "r.sender_id,r.timestamp AS msg_time,a.content AS archived_content,"
                "r.content AS raw_content,"
                "COALESCE(NULLIF(i.id,''),NULLIF(bm.item_id,''),'') AS item_id "
                "FROM candidate_keys k JOIN raw_messages r "
                "ON r.source=k.source AND r.msg_id=k.msg_id "
                "LEFT JOIN enriched_messages a "
                "ON a.source=r.source AND a.msg_id=r.msg_id "
                "LEFT JOIN items i ON i.source=r.source AND i.source_msg_id=r.msg_id "
                "LEFT JOIN burst_members bm ON bm.source=r.source AND bm.msg_id=r.msg_id",
                params,
            )
        except aiosqlite.OperationalError:
            bodies = await fetch_all(
                core,
                f"WITH candidate_keys(source,msg_id) AS (VALUES {placeholders}) "
                "SELECT r.source,r.msg_id,r.session_id,r.group_name,r.sender_name,"
                "r.sender_id,r.timestamp AS msg_time,a.content AS archived_content,"
                "r.content AS raw_content,COALESCE(i.id,'') AS item_id "
                "FROM candidate_keys k JOIN raw_messages r "
                "ON r.source=k.source AND r.msg_id=k.msg_id "
                "LEFT JOIN enriched_messages a "
                "ON a.source=r.source AND a.msg_id=r.msg_id "
                "LEFT JOIN items i ON i.source=r.source AND i.source_msg_id=r.msg_id",
                params,
            )
        by_key = {(row["source"], row["msg_id"]): dict(row) for row in bodies}
        return [{**by_key[(row["source"], row["msg_id"])], "chunk_content": row["chunk_content"]}
                for row in candidates if (row["source"], row["msg_id"]) in by_key]

    async def _clear_unindexable_chunks(
        self, db: aiosqlite.Connection, keys: list[tuple[str, str]]
    ) -> None:
        """持 storage_lock 清空不可索引历史 chunk 的载荷，保留路由事实。

        整行删除会丢掉已经迁到别的会话的归属，之后只能回退 raw 首次路由；
        正文为空的路由占位行由跳过账本吸收，宿主真的消失后由 gc_orphans 全删。
        """

        # 不可索引的旧 chunk 会阻止账本登记，反复占用预算令维护循环无法排空。
        if not keys:
            return
        # 锁外快照可能与实时写入交错，删除判据必须在持锁后按当前正文复核；
        # 否则会把已经恢复可索引的 chunk 清掉，并让该键被跳过账本挡住。
        cleared = 0
        for start in range(0, len(keys), _INDEX_KEYS_CHUNK):
            chunk = keys[start:start + _INDEX_KEYS_CHUNK]
            placeholders = ", ".join("(?, ?)" for _ in chunk)
            rows = await fetch_all(
                db,
                "SELECT source, msg_id, content FROM rag_chunks "
                f"WHERE (source, msg_id) IN (VALUES {placeholders})",
                [value for key in chunk for value in key],
            )
            dirty = [(row["source"], row["msg_id"]) for row in rows
                     if row["content"] != "" and not _indexable(row["content"])]
            if not dirty:
                continue
            await clear_index_payloads(db, dirty)
            cleared += len(dirty)
        if cleared:
            logger.warning("rag: 回填清空不可索引的历史 chunk %d 行", cleared)
            # 这些行已删掉正文与向量行，缓存里的旧向量同样需要整表重读剔除。
            self._require_full_refresh()

    async def maintenance_gc(self) -> int:
        """先在核心锁内取宿主事实，再获取索引锁完成同事务对账。"""
        self._raise_if_retired()
        await self._ensure_db_ready()
        assert self.storage is not None
        async with storage_lock:
            core = await self._db_factory()
            raw_keys = {(row["source"], row["msg_id"])
                        for row in await fetch_all(core, "SELECT source,msg_id FROM raw_messages")}
            core_item_map = await _all_core_item_map(core)
            try:
                async with self.storage.transaction() as index:
                    self._raise_if_retired()
                    removed = await gc_orphans(index, raw_keys)
                    reconciled = await reconcile_chunk_item_ids(index, core_item_map)
            except BaseException:
                # 同删除路径：孤儿行可能已删掉，取消也要按可能已提交登记。
                self._require_full_refresh()
                raise
        if removed or reconciled:
            # 孤儿行被删掉的向量不会再出现在任何增量读取里：宿主消失的键不会
            # 有新版本推着水位前进，只能靠整表重读把缓存里的旧候选剔掉。
            self._require_full_refresh()
        recovered = 0
        checked = 0
        while checked < _SKIPPED_RECHECK_BUDGET:
            async with storage_lock:
                self._raise_if_retired()
                core = await self._db_factory()
                async with self.storage.read() as index:
                    pending = await skipped_recheck_keys(
                        index, self._skipped_recheck_cursor, _INDEX_KEYS_CHUNK,
                    )
                if not pending:
                    self._skipped_recheck_cursor = None
                    break
                placeholders = ", ".join("(?, ?)" for _ in pending)
                archives = await fetch_all(
                    core, "SELECT a.source,a.msg_id,a.content,COALESCE(r.content,'') AS raw_content "
                    "FROM enriched_messages a LEFT JOIN raw_messages r "
                    "ON a.source=r.source AND a.msg_id=r.msg_id "
                    f"WHERE (a.source,a.msg_id) IN (VALUES {placeholders})",
                    [value for key in pending for value in key],
                )
                contents = {(row["source"], row["msg_id"]): (row["content"], row["raw_content"])
                            for row in archives}
                async with self.storage.transaction() as index:
                    self._raise_if_retired()
                    rows = await skipped_recheck_candidates(
                        index, contents, self._skipped_recheck_cursor, _SKIPPED_RECHECK_BUDGET - checked,
                    )
                    keys = [(row["source"], row["msg_id"]) for row in rows if _indexable(row["content"])]
                    await clear_skipped(index, keys)
                recovered += len(keys)
                checked += len(rows)
                self._skipped_recheck_cursor = (
                    (rows[-1]["source"], rows[-1]["msg_id"])
                    if checked == _SKIPPED_RECHECK_BUDGET else pending[-1]
                )
            if checked < _SKIPPED_RECHECK_BUDGET and len(pending) < _INDEX_KEYS_CHUNK:
                self._skipped_recheck_cursor = None
                break
            await asyncio.sleep(0)
        if removed:
            logger.info("rag: GC 清理孤儿索引 %d 行", removed)
        if recovered:
            logger.info("rag: GC 恢复可索引档案的跳过登记 %d 行", recovered)
        return removed + recovered

    async def warm_vectors(self, force_full: bool = False) -> None:
        """填充/刷新向量缓存；force_full 用于维护周期整表重扫（覆盖删除）。

        与 retrieve 的缓存刷新共用 _refresh_lock：维护循环与并发 ask 的
        水位/整表重建不交错（交错当前是良性的，但锁纪律名存实亡会诱使
        后续在 _refresh_vector_cache 中加入非幂等步骤）。

        force_full 只给查询传空水位，未切换模型时成功前保留原水位与计数；模型切换会在读取前清空缓存，切换后失败不保留原缓存内容。删除检测由全表 key 差集承担，失败后必须全量重试，不能退回不会裁剪旧 key 的增量读取。

        维度决策在未切换模型时只看原水位闭区间内的解析行，空批才退回全表；模型切换时用全批，安装始终用全表，避免旧维度左右新批决策，也让整表读取覆盖旧水位之前的行。脏行删除成功后逐出对应缓存；维度漂移先清空缓存再整表重读，已判定的目标维度随重读保留，不会因为全表旧维度占多数而被推翻。解析、读取或构造失败只丢弃本次结果，已安装快照保持可用；模型切换、行数回退与漂移会先发布空快照，这正是它们的语义。空表同步清空缓存与矩阵并更新水位与计数。写入不作废缓存：缓存只用于打分与作用域裁剪，新增向量由水位增量拾取，删除与校时回退由整表重读义务兜住，命中证据再由回读补齐。
        """

        async with self._refresh_lock:
            await self._refresh_vector_cache(force_full=force_full)

    def _vec_cache_clear(self) -> None:
        """清空条目、矩阵、维度与水位，保留模型名与漂移目标维度（若有）。"""

        self._vec = replace(
            self._vec, entries={}, matrix=None, keys=(), chunks=(), sessions=(),
            dimension=None, watermark="", count=0,
        )

    @staticmethod
    def _build_snapshot(
        entries: dict[tuple[str, str], tuple[ChunkRow, np.ndarray]], *,
        model: str | None, watermark: str, count: int,
    ) -> _VecSnapshot:
        """在局部构造整包；维度不一致直接抛错，绝不发布半套或形状不齐的矩阵。"""

        keys = tuple(entries)
        chunks = tuple(entries[key][0] for key in keys)
        sessions = tuple((chunk.source, chunk.session_id) for chunk in chunks)
        dims = {entries[key][1].shape[0] for key in keys}
        if len(dims) > 1:
            raise ValueError(f"向量维度不一致，拒绝安装：{sorted(dims)}")
        matrix = (
            np.asarray([entries[key][1] for key in keys], dtype=np.float32)
            if keys else None
        )
        return _VecSnapshot(
            entries=entries, matrix=matrix, keys=keys, chunks=chunks,
            sessions=sessions, model=model, watermark=watermark, count=count,
            dimension=next(iter(dims)) if dims else None,
        )

    def _install(self, snapshot: _VecSnapshot) -> None:
        """单次引用替换；调用方前后都不 await，读者看不到中间态。"""

        self._vec = snapshot

    async def _scope_local_snapshot(
        self, scope: set[tuple[str, str]],
    ) -> _VecSnapshot | None:
        """按查询作用域现场读一份局部快照，绝不改动共享缓存的判据。

        失败模式：让「按子集重读」走安装路径时，它会用一个会话的向量决定全局
        维度、把全局水位退回去，还会把别的会话里维度不同的有效向量当坏行删掉。
        局部快照只解出本次可用的条目：维度沿用已安装快照（没有可信维度时只接受
        批内唯一的一种，混维直接放弃），不匹配的行跳过而不删除，水位与计数只用于
        本次融合。路由世代在读取前捕获：解析期间发生的迁移必须让这次快照显得过期，
        交给检索的有界重试，否则新迁入的候选会被静默漏掉。
        """

        await self._ensure_db_ready()
        assert self.storage is not None
        model = ai_ports.embed_model_name()
        route_epoch = self._route_epoch
        rows, max_created, total = await self._read_embedding_snapshot(model, "", scope)
        if not rows:
            return None
        parsed, _bad_rows = await asyncio.to_thread(parse_embedding_rows, rows)
        entries = {
            (chunk.source, chunk.msg_id): (chunk, vec) for chunk, vec in parsed
        }
        ref_dim = self._vec.dimension
        if ref_dim is None and entries:
            dims = {vec.shape[0] for _, vec in entries.values()}
            ref_dim = next(iter(dims)) if len(dims) == 1 else None
        if ref_dim is not None:
            entries = {
                key: pair for key, pair in entries.items()
                if pair[1].shape[0] == ref_dim
            }
        if not entries:
            return None
        try:
            snapshot = self._build_snapshot(
                entries, model=model, watermark=max_created, count=total,
            )
        except ValueError:
            return None
        return replace(
            snapshot, route_epoch=route_epoch, allowed=frozenset(scope),
        )

    def _rebuild_matrix(self) -> None:
        """按当前条目（或结算待装条目）重装整包，矩阵构造失败时保持原快照。

        只给「条目已在局部裁剪、矩阵需重算」的收尾路径用。构造与校验全部在
        局部完成后才单次安装；构造抛错时已安装快照不动，由存储隔离兜底。
        """

        entries = self._pending_entries
        if entries is None:
            entries = dict(self._vec.entries)
        self._install(replace(self._build_snapshot(
            entries, model=self._vec.model,
            watermark=self._vec.watermark, count=self._vec.count,
        ), route_epoch=self._vec.route_epoch, allowed=self._vec.allowed))

    async def _refresh_vector_cache(self, *, force_full: bool = False) -> None:
        self._raise_if_retired()
        # 写入不作废缓存：缓存只用来打分与作用域裁剪，命中证据、身份与路由
        # 一律按命中键回读当前行（见 retrieve）。新增或替换的向量由 created_at
        # 水位增量拾取；删除、校时回退与全量读取失败都由整表重读义务兜住，
        # 因此没有「写入即作废」的标志。
        # 首个 await 之前记下义务序号：本轮读取期间新登记的删除与早时间戳写入
        # 必须留给下一轮，不能被这次安装顺手清掉。
        obligation = self._vec_full_obligation
        force_full = force_full or self._vec_full_retry
        if self._vec.route_epoch != self._route_epoch:
            # 缓存里的会话裁剪来自旧的已提交路由。增量读取按 created_at 水位取行，
            # 仅改路由的行永远不会重新出现，只有整表重读才带得进来；否则刚迁入
            # 新会话的消息在缓存刷新前一直问不出。
            force_full = True
        if force_full:
            # 全量失败后必须整表重试：清缓存可能已使行数回退检测失效，
            # 普通增量读取又不裁剪 key 差集，否则已删内容会静默留在检索中。
            self._vec_full_retry = True
        model = ai_ports.embed_model_name()
        model_switched = self._vec.model != model
        if model_switched:
            logger.info("rag: 嵌入模型切换 %s -> %s，重建向量缓存", self._vec.model, model)
            self._vec_target_dim = None
            self._vec_cache_clear()
            self._install(replace(self._vec, model=model))
        previous = self._vec
        await self._ensure_db_ready()
        route_epoch = self._route_epoch
        core = await self._db_factory()
        allowed = await self._allowed_sessions(core, self.settings.group_only, None)
        if previous.allowed and previous.allowed != frozenset(allowed):
            # 会话启用集合变了。重新启用的会话，它的向量早于当前水位，增量读取
            # 永远取不到，只能整表重读；退出的会话多出来的候选由读侧白名单裁掉，
            # 但整表重读一次同样更省心。此时还没读到任何行，重记义务序号是安全的。
            force_full = True
            self._require_full_refresh()
            obligation = self._vec_full_obligation
        watermark = "" if force_full else previous.watermark
        while True:
            raw_rows, max_created, total = await self._read_embedding_snapshot(
                model, watermark, allowed,
            )
            if watermark and total < previous.count:
                # 行数回退：旧水位与旧条目都不再可信，整表重读后只发布一次。
                force_full = True
                watermark = ""
                self._vec_cache_clear()
                self._install(replace(self._vec, model=model))
                previous = self._vec
                continue
            fetched_keys = (
                {(row["source"], row["msg_id"]) for row in raw_rows}
                if force_full else None
            )
            if not raw_rows:
                if force_full:
                    self._install(replace(self._build_snapshot(
                        {}, model=model, watermark=max_created, count=total,
                    ), route_epoch=route_epoch, allowed=frozenset(allowed)))
                    self._confirm_full_refresh(obligation)
                    # 全表已空：旧目标维度没有意义，留着会让冷缓存重新
                    # 按它删除多数维度的行。
                    self._vec_target_dim = None
                break
            parsed, bad_rows = await asyncio.to_thread(parse_embedding_rows, raw_rows)
            entries = {
                (chunk.source, chunk.msg_id): (chunk, vec) for chunk, vec in parsed
            }
            bad_versions = list(bad_rows)
            drift = False
            ref_dim: int | None = None
            if entries:
                decision = list(entries.values())
                # 模型切换后原水位属于旧模型，不能界定新模型的数据；否则较早
                # 的有效向量被排除，较新的脏向量主导维度决策并误删有效行。
                if force_full and not model_switched and previous.watermark:
                    recent_keys = {
                        (row["source"], row["msg_id"]) for row in raw_rows
                        if row["created_at"] >= previous.watermark
                    }
                    decision = [
                        pair for key, pair in entries.items() if key in recent_keys
                    ] or decision
                batch_dims = {vec.shape[0] for _, vec in decision}
                # 决策维度可能来自上一轮漂移留下的目标：它只用来决定留下哪些
                # 行，绝不能用来决定继承哪些已安装条目（见下方 base 的过滤）。
                decision_dim = (
                    self._vec_target_dim if self._vec_target_dim is not None
                    else previous.dimension
                )
                if decision_dim is None:
                    if len(batch_dims) == 1:
                        ref_dim = next(iter(batch_dims))
                    else:
                        counts: dict[int, int] = {}
                        for _, vec in decision:
                            counts[vec.shape[0]] = counts.get(vec.shape[0], 0) + 1
                        ref_dim = max(
                            counts, key=lambda dimension: (counts[dimension], dimension)
                        )
                elif batch_dims == {decision_dim}:
                    ref_dim = decision_dim
                elif len(batch_dims) == 1:
                    logger.warning(
                        "rag: 向量维度漂移（缓存 %d 维 -> 批内 %d 维，模型名未变），"
                        "整表重建缓存；旧行由回填按当前维度重嵌入",
                        decision_dim, next(iter(batch_dims)),
                    )
                    ref_dim = next(iter(batch_dims))
                    drift = True
                else:
                    ref_dim = decision_dim
                row_versions = {
                    (row["source"], row["msg_id"]): (
                        row["source"], row["msg_id"], row["model"],
                        row["created_at"], row["embedding"]
                    )
                    for row in raw_rows
                }
                kept: dict[tuple[str, str], tuple[ChunkRow, np.ndarray]] = {}
                for key, (chunk, vec) in entries.items():
                    if vec.shape[0] == ref_dim:
                        kept[key] = (chunk, vec)
                    else:
                        bad_versions.append(row_versions[key])
                entries = kept
            if drift:
                # 漂移后旧缓存整体不可信。增量读到漂移时改读整表；已是整表
                # 读取时本批就是全表，直接以本批为基线——把旧维度条目混进来
                # 会让快照构造直接失败。
                # 目标维度必须带过去：整表里旧维度行通常占多数，重新按多数票
                # 决策会把刚生成的新维度行当坏行删掉，正好反向。
                self._vec_target_dim = ref_dim
                base: dict[tuple[str, str], tuple[ChunkRow, np.ndarray]] = {}
                if not force_full:
                    self._vec_cache_clear()
                    self._install(replace(self._vec, model=model))
                    previous = self._vec
                    force_full = True
                    watermark = ""
                    # 改读整表是这一轮临时决定的：重读失败时缓存已被清空，
                    # 若只改局部参数，下一次默认刷新会以增量口径进入空表分支，
                    # 跳过目标维度清理，残留的旧目标维度会让之后整表读取按旧
                    # 维度判多数并删除新维度行。
                    self._vec_full_retry = True
                    continue
            else:
                # 以已安装条目为基线做合并：整表读取同样只「裁剪 + 覆盖」，
                # 不重建未变化的行——锁外解析期间被同秒重嵌入的行必须保留
                # 原条目，否则会被旧快照的读结果覆盖成旧的坏向量。
                # 基线只收与本轮决策维度一致的条目：删除阶段失败会把旧快照
                # 与目标维度一起留下，重试时漂移判定为假，继承旧维度条目就会
                # 与批内新维度混装，快照构造抛维度不一致并在每次重试复现。
                base = {
                    key: value for key, value in previous.entries.items()
                    if ref_dim is None or value[1].shape[0] == ref_dim
                }
            installed = {
                key: value for key, value in base.items()
                if fetched_keys is None or key in fetched_keys
            }
            installed.update(entries)
            if bad_versions:
                # 删除失败或取消时不要在这里猜哪些键已经落库：异常交给
                # RagStorage 的结算任务，它按已提交版本精确逐出（见 confirm_versions），
                # 无法确认时隔离整条连接，检索侧的 require_usable 会拒绝服务。
                deleted_keys = await self._delete_bad_embeddings(bad_versions)
                # 只逐出实际删除的 key；被实时替换的行保留在旧快照里，
                # 靠 >= 增量拾取新值，不被旧快照提前逐出。
                for key in deleted_keys:
                    installed.pop(key, None)
            try:
                snapshot = self._build_snapshot(
                    installed, model=model, watermark=max_created, count=total,
                )
            except BaseException:
                if bad_versions:
                    # 本批提交过删除：旧快照可能仍含已删键，宁可先不服务，
                    # 保留模型与重试依据，等下一次整表重读。
                    self._install(_VecSnapshot(
                        model=model, watermark=previous.watermark, count=previous.count,
                    ))
                    self._vec_full_retry = True
                raise
            self._install(replace(
                snapshot, route_epoch=route_epoch, allowed=frozenset(allowed),
            ))
            self._confirm_full_refresh(obligation)
            self._vec_target_dim = None
            break

    async def _read_embedding_snapshot(
        self, model: str, watermark: str, allowed_sessions: set[tuple[str, str]],
    ) -> tuple[list[dict], str, int]:
        """索引锁只保护快照读取，解析与缓存安装不持有连接视图。

        行数回退不在这里就地改缓存：调用方比较总数后改读整表，避免一次刷新
        出现两个可见状态。
        """
        assert self.storage is not None
        async with self.storage.read() as index:
            row = await fetch_one(index, "SELECT COUNT(*) AS c FROM rag_chunk_embeddings")
            total = int(row["c"]) if row is not None else 0
            rows, max_created = await fetch_new_embeddings(index, model, watermark, allowed_sessions)
        return rows, max_created, total

    async def _delete_bad_embeddings(
        self, bad_rows: list[tuple[str, str, str, str, str]],
    ) -> set[tuple[str, str]]:
        """匹配完整向量版本删除；取消后由索引存储确认队列与事务终态。"""
        self._raise_if_retired()
        assert self.storage is not None
        deleted_keys: set[tuple[str, str]] = set()

        async def confirm_versions(index: aiosqlite.Connection) -> None:
            gone: set[tuple[str, str]] = set()
            for row in bad_rows:
                count = await fetch_one(
                    index, "SELECT COUNT(*) AS c FROM rag_chunk_embeddings "
                    "WHERE source=? AND msg_id=? AND model=? AND created_at=? AND embedding=?",
                    row,
                )
                if count is None:
                    raise RuntimeError("坏向量版本查询未返回计数")
                if count["c"] == 0:
                    gone.add((row[0], row[1]))
            if gone:
                # 收尾同样整包安装：先在局部裁剪，再由 _rebuild_matrix 构造后
                # 单次安装；构造失败（例如内存不足）时已安装快照不动，
                # 由存储隔离兜底，不会留下「条目已换、矩阵未换」的半套状态。
                self._pending_entries = {
                    key: value for key, value in self._vec.entries.items()
                    if key not in gone
                }
                try:
                    self._rebuild_matrix()
                finally:
                    self._pending_entries = None

        try:
            async with self.storage.transaction(on_failure=confirm_versions) as index:
                for row in bad_rows:
                    cursor = await index.execute(
                        "DELETE FROM rag_chunk_embeddings WHERE source=? AND msg_id=? "
                        "AND model=? AND created_at=? AND embedding=?", row,
                    )
                    if cursor.rowcount > 0:
                        deleted_keys.add((row[0], row[1]))
                    await cursor.close()
        except BaseException:
            if self.storage.is_quarantined:
                self._embed_settle_failed = True
                logger.exception("rag: 坏向量清理事务收尾失败，引擎已退役；请重启应用")
            raise
        return deleted_keys

    def request_backfill(self) -> bool:
        """请求拉起一轮回填循环（reindex/降级自愈）；返回是否已触发。"""

        if self.on_backfill_kick is None:
            return False
        self.on_backfill_kick()
        return True

    # ------------------------------------------------------------ 检索路径 --

    async def retrieve(
        self, question: str, session_id: str | None = None
    ) -> list[Hit] | None:
        """混合检索：向量缓存 + FTS 双路召回 → RRF 融合 → 回读校验 → 拒答门。

        缓存只用来打分与作用域裁剪，证据正文、身份与路由一律按命中键回读当前
        已提交行：身份更新与消息迁移都不产生新的向量行，用缓存副本出证据会把
        旧姓名发给模型、或把已迁出会话的消息从旧会话答出来。回读缺行或载荷已
        清空的行直接剔除；缓存路由与已提交行不一致时丢弃该向量腿、整表重读
        缓存后重试，重试仍不一致则本轮拒答（返回 None），不猜归属。

        拒答门：存在任一 FTS 命中即放行（最优 FTS 命中的融合位次数学上
        ≤2，「排第 6 之后」不可达，故无需窗口判断）；否则要求 top1 余弦
        ≥ min_score。返回 None 表示应诚实拒答。
        """

        cleaned = question.strip()
        if not cleaned:
            return None
        q_vec: list[float] | None = None
        try:
            q_vec = (await ai_ports.embed_texts([cleaned]))[0]
        except Exception:
            # 嵌入端点故障不应连坐关键词问答——降级 FTS-only，仍可回答可命中问题
            logger.warning(
                "rag: 查询嵌入失败，降级为 FTS-only 检索（仅关键词可命中）",
                exc_info=True,
            )
        await self._ensure_db_ready()
        async with self._refresh_lock:
            await self._refresh_vector_cache()
        async with storage_lock:
            db = await self._db_factory()
            allowed = await self._allowed_sessions(db, self.settings.group_only, session_id)
            # 关键词查询必须与作用域读取同在核心锁内发出：两者都在等索引锁，
            # 先放锁会让停用会话在查询落地前生效，命中落到已停用的会话上。
            fts_rows = await self._fts_rows(cleaned, allowed)
        for attempt in range(_READBACK_ATTEMPTS):
            self._recheck_snapshot_health()
            snapshot = self._vec
            # 共享缓存可能没覆盖本次查询的会话（别的查询按自己的作用域重读过，
            # 或会话刚重新启用）。这时不拿全局缓存凑合、也不改动它：按本次冻结
            # 的作用域现场读一份局部快照，维度和删除判据仍沿用全局的那份。
            if not set(allowed) <= snapshot.allowed:
                local = await self._scope_local_snapshot(allowed)
                if local is not None:
                    snapshot = local
            if self._route_epoch_stale(snapshot):
                if attempt + 1 >= _READBACK_ATTEMPTS:
                    logger.warning(
                        "rag: 已提交路由持续变化，向量缓存无法收敛，本轮拒答"
                    )
                    return None
                async with self._refresh_lock:
                    await self._refresh_vector_cache(force_full=True)
                continue
            fused = self._fuse(snapshot, q_vec, allowed, fts_rows)
            if not fused:
                return None
            current = await self._read_current_chunks(fused)
            if self._drop_stale_entries(fused, current, allowed):
                if attempt + 1 >= _READBACK_ATTEMPTS:
                    logger.warning(
                        "rag: 向量缓存路由与已提交行持续不一致，本轮拒答"
                    )
                    return None
                async with self._refresh_lock:
                    await self._refresh_vector_cache(force_full=True)
                continue
            hits = self._hits(fused, current)
            if not hits:
                return None
            return hits[: self.settings.max_evidence]
        return None

    def _recheck_snapshot_health(self) -> None:
        """捕获快照前复查隔离状态，并保留「无向量且回填关闭」的一次性告警。"""

        if self.storage is not None:
            self.storage.require_usable()
        snapshot = self._vec
        if (
            not snapshot.entries
            and not self._stale_warned
            and self.settings.backfill_days == 0
        ):
            logger.warning(
                "rag: 当前模型 %s 无可用向量且 RAG_BACKFILL_DAYS=0，向量路不可用",
                ai_ports.embed_model_name(),
            )
            self._stale_warned = True
        if snapshot.entries:
            self._stale_warned = False

    def _fuse(
        self,
        snapshot: _VecSnapshot,
        q_vec: list[float] | None,
        allowed: set[tuple[str, str]],
        fts_rows: list[ChunkRow],
    ) -> dict[tuple[str, str], _FusionEntry]:
        """两路召回融合成按键计分的中间态；这里只算分，不取证据正文。

        向量腿在预组矩阵上按会话元组过滤（跨源撞名安全，缓存填充时已按白名单
        过滤，这里再按查询参数收窄），因此仍是「作用域内 top_k」。
        """

        fused: dict[tuple[str, str], _FusionEntry] = {}
        if q_vec is not None and snapshot.matrix is not None and snapshot.keys:
            idxs = [
                i for i, sess in enumerate(snapshot.sessions) if sess in allowed
            ]
            if idxs:
                mats = (
                    snapshot.matrix[idxs]
                    if len(idxs) != len(snapshot.keys)
                    else snapshot.matrix
                )
                for rank, (idx, sim) in enumerate(
                    ai_ports.top_k_similar(
                        q_vec, mats, self.settings.top_k, _VEC_MIN_COS
                    ),
                    start=1,
                ):
                    key = snapshot.keys[idxs[idx]]
                    entry = fused.setdefault(key, _FusionEntry())
                    entry.cos = max(entry.cos, float(sim))
                    entry.rrf += 1.0 / (_RRF_K + rank)
                    entry.has_vec = True
                    entry.rrf_vec += 1.0 / (_RRF_K + rank)
                    entry.cached_session = snapshot.sessions[idxs[idx]]
                    entry.vec_text = snapshot.chunks[idxs[idx]].content
        for rank, chunk in enumerate(fts_rows, start=1):
            entry = fused.setdefault((chunk.source, chunk.msg_id), _FusionEntry())
            entry.has_fts = True
            entry.fts_evidence = (chunk.content, chunk.sender_name, chunk.group_name)
            entry.rrf += 1.0 / (_RRF_K + rank)
            entry.rrf_fts += 1.0 / (_RRF_K + rank)
        return fused

    def _route_epoch_stale(self, snapshot: _VecSnapshot) -> bool:
        """缓存里的会话裁剪是否已过期；路由迁移不产生新向量行，只能靠世代发现。"""

        return self._route_epoch != snapshot.route_epoch

    async def _fts_rows(
        self, cleaned: str, allowed: set[tuple[str, str]],
    ) -> list[ChunkRow]:
        """按当前白名单重新召回关键词腿；纯向量模式下为空。"""

        if not self._fts_enabled:
            return []
        assert self.storage is not None
        async with self.storage.read() as index:
            return await fts_search(index, cleaned, self.settings.fts_limit, allowed)

    async def _read_current_chunks(
        self, fused: dict[tuple[str, str], _FusionEntry],
    ) -> dict[tuple[str, str], ChunkRow]:
        """按命中键回读当前已提交行；检索入口已确保索引存储存在。"""

        assert self.storage is not None
        async with self.storage.read() as index:
            return await fetch_chunks_by_keys(index, list(fused))

    def _drop_stale_entries(
        self,
        fused: dict[tuple[str, str], _FusionEntry],
        current: dict[tuple[str, str], ChunkRow],
        allowed: set[tuple[str, str]],
    ) -> bool:
        """按回读结果剔除失效命中；返回是否发现路由不一致。

        失败模式：缓存里的向量与路由来自某次刷新，身份更新与消息迁移都不产生
        新的向量行，水位增量看不到它们。缺行或载荷被清空的行不能再当证据；
        缓存路由与已提交行不一致时，这条向量腿基于旧归属，必须丢弃并触发整表
        重读，绝不能用旧会话的缓存把消息答出来。

        两条腿各自带着「当时依据」：关键词腿记可搜索字段，向量腿记打分时的正文。
        依据变了这一腿就不能再算数——只有这一腿的命中直接丢弃，两路都有的只摘掉
        那一腿的标记并撤销它的融合加分，免得拒答门按失效依据放行、或按它排序把
        正确候选挤掉。身份字段（姓名、群名）变化不影响向量打分，向量腿照常保留。
        """

        stale_route = False
        for key, entry in list(fused.items()):
            row = current.get(key)
            if row is None or not row.content.strip():
                fused.pop(key)
                continue
            moved = (
                entry.has_vec
                and entry.cached_session is not None
                and entry.cached_session[1] != row.session_id
            )
            if entry.has_fts and entry.fts_evidence != (
                row.content, row.sender_name, row.group_name
            ):
                if not entry.has_vec:
                    fused.pop(key)
                    continue
                entry.has_fts = False
                # 撤销这一腿的融合加分，排序与拒答门都按撤销后的结果算。
                entry.rrf -= entry.rrf_fts
                entry.rrf_fts = 0.0
            if entry.has_vec and entry.vec_text != row.content:
                # 正文换了：旧分数是在旧正文上算的，不能贴给新正文。
                if not entry.has_fts:
                    fused.pop(key)
                    # 这条命中同时可能已经迁走：提前退出也要把路由变化带出去，
                    # 否则本应触发的整表重读与重试会被吞掉。
                    stale_route = stale_route or moved
                    continue
                entry.has_vec = False
                entry.cos = 0.0
                entry.rrf -= entry.rrf_vec
                entry.rrf_vec = 0.0
            if (row.source, row.session_id) not in allowed:
                # 关键词腿不受缓存路由约束，召回之后行也可能已迁出作用域：
                # 白名单一律按当前行复核，跨会话证据不得作答。缓存声称在域内、
                # 当前行已出域时，这笔迁移同时证明缓存里的会话裁剪已过期。
                fused.pop(key)
                stale_route = stale_route or moved
                continue
            if moved:
                fused.pop(key)
                stale_route = True
        return stale_route

    def _hits(
        self,
        fused: dict[tuple[str, str], _FusionEntry],
        chunks: dict[tuple[str, str], ChunkRow],
    ) -> list[Hit]:
        """用当前行组装命中，排序按当前 `msg_time`；空结果同时承担拒答门。"""

        hits = [
            Hit(chunk=chunks[key], cos=entry.cos, rrf=entry.rrf, has_fts=entry.has_fts)
            for key, entry in fused.items()
            if key in chunks
        ]
        hits.sort(key=lambda hit: (-hit.rrf, -hit.chunk.msg_time))
        if not hits:
            return []
        if not any(hit.has_fts for hit in hits) and hits[0].cos < self.settings.min_score:
            return []
        return hits

    # ------------------------------------------------------------ 问答路径 --

    _CITE_RE = re.compile(r"\[(\d{1,2})\]")

    @staticmethod
    def _name_context(dispatch: ai_ports.RagDispatch) -> NameContext:
        """按**实际派发端点**决定这次请求要不要假名化。

        判定只看 `dispatch.api_base`，绝不拿本插件的 `settings.api_base`
        （override）代替：供应商没有专用 rag_chat 时，`ai_ports.rag_chat` 回退
        复用 `chat`，override 被静默丢弃、请求落到主端点。按 override 判成本地、
        请求却发往远端主机，姓名就被原样送出去了——这是静默泄露，不是报错
        （回归见 tests/test_rag_plugin.py 的
        test_rag_fallback_pseudonymizes_for_actual_main_endpoint）。

        本地端点给 disabled 上下文：名字原样透传，也不碰磁盘上的别名注册表。
        """
        enabled = pseudonymize_enabled(
            config.ai_pseudonymize_names,
            remote_endpoint=ai_ports.effective_remote(dispatch.api_base),
        )
        return NameContext(enabled=enabled)

    @staticmethod
    async def _prepare_evidence_names(
        context: NameContext, hits: list[Hit]
    ) -> list[EvidenceNames]:
        """准备每条证据行的展示名（按身份键复用同一化名）。

        收集与出站全部复用 pseudonym 模块的身份键单源（`person_identity_key` /
        `group_identity_key`）：本层另写一套键规则，就会出现「准备用的键」与
        「还原目标用的键」口径分叉——缺 ID 的发送者被错并成同一人（同会话两条
        证据共用一个化名、还原都还原成同一个人），或按残缺键查不到映射而静默
        回退真名出境。

        先按输入顺序收敛每个身份的最终显示名（空显示名跳过、不锁定空串：先空
        后真名的人拿真名出站，也拿真名还原）；再用最终显示名重算身份键并发取
        别名。缺 ID 时显示名参与身份键，最终名替换后键随名收敛——同一身份的
        每条证据从此只有一个键、一个化名、一个还原目标（别名调用发生在最终名
        上，逆映射登记的正是最终名）。人与群共享**一次** gather：冻结模块对新
        身份有合并落盘窗口，逐条 await 或分两轮 gather 会让每个窗口各等一次，
        证据越多准备越慢。

        启用假名化时出站映射只查身份键，查不到（映射遗漏）按准备失败处理，
        绝不静默回退真名；准备失败（注册表损坏、锁超时、写盘失败）同样向上抛，
        调用方据此让这次回答的请求根本不发生。不要捕获后回退原名——那等于把
        假名化失败悄悄升级成一次明文出境。
        """
        if not context.enabled:
            # 关闭时不做任何准备：每条证据用原值（含未清洗的空白），与未接入
            # 假名化时逐字节一致，也不产生任何读盘或 await。
            return [
                EvidenceNames(group=hit.chunk.group_name, sender=hit.chunk.sender_name)
                for hit in hits
            ]

        person_final: dict[str, str] = {}
        group_final: dict[str, str] = {}
        for hit in hits:
            chunk = hit.chunk
            if (chunk.sender_name or "").strip():
                pkey0 = person_identity_key(
                    source=chunk.source,
                    sender_id=chunk.sender_id,
                    session_id=chunk.session_id,
                    display_name=chunk.sender_name,
                )
                person_final[pkey0] = chunk.sender_name.strip()
            if (chunk.group_name or "").strip():
                gkey0 = group_identity_key(
                    source=chunk.source,
                    session_id=chunk.session_id,
                    group_name=chunk.group_name,
                )
                group_final[gkey0] = chunk.group_name.strip()

        # 第二轮：用最终显示名重算身份键。缺 ID 时最终名正是键的一部分，键随
        # 名收敛；同一身份的每条证据由此拿到同一个键。
        person_jobs: dict[str, tuple[str, str, str, str]] = {}
        group_jobs: dict[str, tuple[str, str, str]] = {}
        plans: list[tuple[str | None, str | None]] = []
        for hit in hits:
            chunk = hit.chunk
            pkey0 = person_identity_key(
                source=chunk.source,
                sender_id=chunk.sender_id,
                session_id=chunk.session_id,
                display_name=chunk.sender_name,
            )
            final_name = person_final.get(pkey0, "")
            if final_name:
                pkey = person_identity_key(
                    source=chunk.source,
                    sender_id=chunk.sender_id,
                    session_id=chunk.session_id,
                    display_name=final_name,
                )
                person_jobs.setdefault(
                    pkey,
                    (chunk.source, chunk.sender_id, chunk.session_id, final_name),
                )
            else:
                pkey = None
            gkey0 = group_identity_key(
                source=chunk.source,
                session_id=chunk.session_id,
                group_name=chunk.group_name,
            )
            final_group = group_final.get(gkey0, "")
            if final_group:
                gkey = group_identity_key(
                    source=chunk.source,
                    session_id=chunk.session_id,
                    group_name=final_group,
                )
                group_jobs.setdefault(
                    gkey, (chunk.source, chunk.session_id, final_group)
                )
            else:
                gkey = None
            plans.append((pkey, gkey))

        # 人与群一起进同一次 gather：窗口按「登记到提交」计时，分两轮 gather
        # 会让后一轮的新身份再各等一个窗口。别名结果按身份键归还。
        async def _person(job: tuple[str, str, str, str]) -> str:
            source, sender_id, session_id, name = job
            return await context.person_alias(
                source=source, sender_id=sender_id,
                session_id=session_id, display_name=name,
            )

        async def _group(job: tuple[str, str, str]) -> str:
            source, session_id, name = job
            return await context.group_alias(
                source=source, session_id=session_id, group_name=name,
            )

        jobs: list[tuple[str, Any]] = [
            *(("person", job) for job in person_jobs.values()),
            *(("group", job) for job in group_jobs.values()),
        ]
        aliases = (
            await asyncio.gather(
                *(_person(job) if kind == "person" else _group(job) for kind, job in jobs)
            )
            if jobs
            else []
        )
        alias_by_key: dict[str, str] = {}
        for (kind, job), alias in zip(jobs, aliases, strict=True):
            key = (
                person_identity_key(
                    source=job[0], sender_id=job[1],
                    session_id=job[2], display_name=job[3],
                )
                if kind == "person"
                else group_identity_key(
                    source=job[0], session_id=job[1], group_name=job[2]
                )
            )
            alias_by_key[key] = alias

        # 出站映射按预先算好的键投影；启用假名化后查不到映射（映射遗漏）按
        # 准备失败处理，绝不静默回退真名。整批无显示名的身份没有注册键，
        # 出站保持空串——空名不是身份，也不构成出境风险。
        names: list[EvidenceNames] = []
        for hit, (pkey, gkey) in zip(hits, plans, strict=True):
            if pkey is None:
                sender = ""
            else:
                sender = alias_by_key.get(pkey, "")
                if not sender:
                    raise PseudonymError("证据发送者别名缺失：出站映射不回退真名")
            if gkey is None:
                group = ""
            else:
                group = alias_by_key.get(gkey, "")
                if not group:
                    raise PseudonymError("证据群名别名缺失：出站映射不回退真名")
            names.append(EvidenceNames(group=group, sender=sender))
        return names

    @staticmethod
    def _citation(n: int, hit: Hit) -> dict:
        chunk = hit.chunk
        return {
            "n": n,
            "msg_id": chunk.msg_id,
            "source": chunk.source,
            "session_id": chunk.session_id,
            "sender_name": chunk.sender_name,
            "time": chunk.msg_time,
            "group_name": chunk.group_name,
            "snippet": chunk.content[:120],
            "item_id": chunk.item_id,
        }

    async def ask(
        self,
        question: str,
        session_id: str | None = None,
        history: list[dict] | None = None,
    ) -> AskResult:
        """检索 + 引用式回答；检索为空 → 诚实拒答且不调用 AI。

        遥测恒等式：`rag.ask` = refused + answered + retrieve_error +
        answer_error + cancelled。`ask` 必须在检索**之前**计数——检索本身就会
        抛（嵌入端点故障、库损坏），计在之后意味着这些失败连分母都没有，读数
        永远看着「零失败」。取消单列：CancelledError 是 BaseException 子类，
        `except Exception` 兜不到它，而取消路径上「ask 已计、终态桶全空」会让
        恒等式失效。

        假名化准备失败落在 answer_error：这次回答的 create 没发生，与「请求发出
        但失败」在「没有答案」上同类；已发生的查询嵌入仍如实留在 embed 桶里
        （那是另一个端口，无法随本次失败回滚）。
        """

        from briefdesk import telemetry

        telemetry.record("rag.ask")
        try:
            hits = await self.retrieve(question, session_id)
        except asyncio.CancelledError:
            telemetry.record("rag.cancelled")
            raise
        except Exception:
            telemetry.record("rag.retrieve_error")
            raise
        if not hits:
            telemetry.record("rag.refused")
            return AskResult(refused=True, answer="没有在群聊记录里找到相关消息。")
        # 问答模型通道 override 来自本插件配置域（三项留空 = 复用主链路 AI）。
        # 先按同一三元组取一次**实际派发计划**，再用它决定要不要假名化、并用
        # 完全相同的值发送：计划与发送描述同一件事，否则回退到主端点的请求会
        # 按 override 判成本地而带上真名。
        override = {
            "model": self.settings.model,
            "api_base": self.settings.api_base,
            "api_key": self.settings.api_key.get_secret_value(),
        }
        try:
            dispatch = ai_ports.resolve_rag_dispatch(**override)
            context = self._name_context(dispatch)
            names = await self._prepare_evidence_names(context, hits)
            prompt_history = history or []
            if context.enabled and prompt_history:
                # 历史含上轮还原的真名，当前证据映射无法覆盖已离开命中集的人；
                # 启用时整段丢弃，避免还原结果再次出境。
                prompt_history = []
                telemetry.record("rag.history_dropped")
            messages = build_answer_prompt(
                datetime.now(UTC).astimezone(), question.strip(), hits, prompt_history,
                self.settings.evidence_chars, names=names,
            )
            resp = await ai_ports.rag_chat(
                messages,
                temperature=0.2,
                max_tokens=1024,
                **override,
            )
            content = ""
            choices = getattr(resp, "choices", None) or []
            if choices:
                content = (choices[0].message.content or "").strip()
            if not content:
                # 空 choices / 空答案：按拒答返回，不伪装成「已答但无引用」
                logger.warning(
                    "rag: 模型返回空响应（choices=%d），按拒答处理", len(choices)
                )
                telemetry.record("rag.refused")
                return AskResult(refused=True, answer="模型未返回内容，请稍后重试。")
            # 双态解析：deepseek 系强制 json_object 输出 → 优先 JSON 契约；
            # 其它供应商纯文本 → 回退 [n] 正则（兼容两路）
            answer = content
            cited: set[int] = set()
            explicit = False  # 模型给出了 citations 列表（含空列表）→ 不再回退全部证据
            parsed = ai_ports.loads_json(content)
            if isinstance(parsed, dict) and isinstance(parsed.get("answer"), str):
                answer = parsed["answer"].strip()
                if not answer:
                    logger.warning("rag: JSON 契约下 answer 为空，按拒答处理")
                    telemetry.record("rag.refused")
                    return AskResult(refused=True, answer="模型未返回内容，请稍后重试。")
                nums = parsed.get("citations")
                if isinstance(nums, list):
                    explicit = True
                    for n in nums:
                        v = _citation_index(n)
                        if v is not None and 1 <= v <= len(hits):
                            cited.add(v)
            if not cited and not explicit:
                cited = {
                    int(m.group(1))
                    for m in self._CITE_RE.finditer(content)
                    if 1 <= int(m.group(1)) <= len(hits)
                }
                if cited:
                    # 与「无专用通道」是两种故障：这条是 JSON 契约没生效、引用
                    # 只能从正文 [n] 里正则捡回来，丢的是结构化引用（而非模型
                    # override）。命中才记——正则一无所获属另一形态（回退全部
                    # 证据），记进来会把两种不同成因混成一个桶。
                    telemetry.record("rag.citation_fallback")
            if explicit:
                nums = sorted(cited)
            else:
                nums = sorted(cited) if cited else list(range(1, len(hits) + 1))
            # 入站还原只作用在答案自由文本上：此时两种输出形态（JSON 契约与纯文本）
            # 都已经解析完，剩下的是要给人看的文字。引用编号、source/msg_id 与证据
            # 下标原样保留——化名只替换显示了身份的那部分文字，编号不是身份。
            # 还原失败（模型把化名抄错）保留化名并计遥测，不改发真名、不重试明文。
            answer = context.restore(answer, field="answer")
            citations = [self._citation(n, hits[n - 1]) for n in nums]
        except asyncio.CancelledError:
            telemetry.record("rag.cancelled")
            raise
        except Exception:
            telemetry.record("rag.answer_error")
            raise
        telemetry.record("rag.answered")
        # 引用维度单独分桶：answered 是两者的分母，「有引用的回答占比」
        # 由 with/no_citation 两桶读出（空引用列表也是有效回答形态）
        if citations:
            telemetry.record("rag.answered_with_citation")
        else:
            telemetry.record("rag.answered_no_citation")
        return AskResult(refused=False, answer=answer, citations=citations)


_instance: RagEngine | None = None


def set_engine(engine: RagEngine | None) -> None:
    """注入/清除引擎实例（rag 插件 setup/teardown 调用）。"""

    global _instance
    _instance = engine


def get_engine() -> RagEngine | None:
    return _instance
