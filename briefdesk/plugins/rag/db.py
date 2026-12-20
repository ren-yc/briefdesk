"""RAG 库层 — rag_chunks / rag_chunk_embeddings / rag_fts / rag_meta / rag_skipped 五表数据访问。

rag 表是 raw_messages 的派生索引：插件自管建表（不在核心 EXPECTED_SCHEMA
内，validate_schema 取交集校验不受影响），不复制事实源语义，可随时重建。
所有函数只接受索引连接，核心事实由调用方以参数提供；事务由存储对象统一提交；
游标纪律：try/finally close、executemany 后必须 close 再继续。

FTS 说明：trigram 分词对中文可用但仅能匹配 >=3 字符「词元」——查询含任一
更短词元时整体走 LIKE 逐词 AND 兜底（本地库规模下可接受，与 calendar
「取回后内存过滤」同款取舍）。作用域过滤对启用会话强制生效（group_only
追加群聊限定），与引擎侧白名单双保险。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields

import aiosqlite
import numpy as np

# LIKE 兜底路径的转义字符（chr(92) = 反斜杠；避免源码内裸反斜杠）
_BS = chr(92)


async def fetch_all(
    db: aiosqlite.Connection, sql: str, params: object = ()
) -> list[aiosqlite.Row]:
    """查全部行并保证关闭游标（收敛 try/finally 样板，游标纪律单点保障）。"""

    cursor = await db.execute(sql, params)
    try:
        return list(await cursor.fetchall())
    finally:
        await cursor.close()


async def fetch_one(
    db: aiosqlite.Connection, sql: str, params: object = ()
) -> aiosqlite.Row | None:
    """查首行并保证关闭游标（无行返回 None）。"""

    cursor = await db.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


@dataclass
class ChunkRow:
    """一条已索引消息（与 raw_messages 行同源，item_id 为产出的卡片可空）。

    sender_id 与 raw_messages 同源：只用于本地的身份计算（假名化时把同一个人
    认成同一个身份），不进 prompt、不进引用元数据。它排在最后且带默认值——
    旧库/旧数据构造 ChunkRow 时不传这个字段仍能通过，不必同步改所有调用点。
    """

    source: str
    msg_id: str
    session_id: str
    group_name: str
    sender_name: str
    msg_time: int  # 秒级 epoch（raw_messages.timestamp 原值）
    content: str
    item_id: str = ""
    sender_id: str = ""


# 读取行的唯一合法投影面：查询行 → ChunkRow 只认这些名字。
_CHUNK_FIELD_NAMES = tuple(field.name for field in fields(ChunkRow))


def chunk_from_row(row: aiosqlite.Row | Mapping[str, object]) -> ChunkRow:
    """把查询行投影成 ChunkRow：只取 dataclass 已知字段，缺列走默认值。

    为什么不能沿用 `ChunkRow(**dict(row))`：`SELECT c.*` 的列集合随表结构变化，
    rag_chunks 后来追加了 sender_id，多出的列会让 dataclass 构造直接 TypeError
    ——FTS 腿与向量腿会同时哑掉。按已知字段投影后，旧 shape（列少，sender_id
    取默认空串）与新 shape（列多，多余列被丢弃）都能读。

    这是回滚兼容的一半：另一半是保留追加列本身。回滚必须回到带本读取器的版本，
    直接退到更早的基线仍会 TypeError——旧基线假设 `c.*` 的列恰好等于 dataclass
    字段，那正是本函数要消掉的假设。
    """
    data = dict(row)
    return ChunkRow(
        **{name: data[name] for name in _CHUNK_FIELD_NAMES if name in data}
    )


_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS rag_chunks (
        source       TEXT NOT NULL,
        msg_id       TEXT NOT NULL,
        session_id   TEXT NOT NULL,
        group_name   TEXT NOT NULL DEFAULT '',
        sender_name  TEXT NOT NULL DEFAULT '',
        msg_time     INTEGER NOT NULL DEFAULT 0,
        content      TEXT NOT NULL,
        item_id      TEXT NOT NULL DEFAULT '',
        sender_id    TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (source, msg_id)
    )""",
    """CREATE TABLE IF NOT EXISTS rag_chunk_embeddings (
        source      TEXT NOT NULL,
        msg_id      TEXT NOT NULL,
        model       TEXT NOT NULL,
        embedding   TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        PRIMARY KEY (source, msg_id)
    )""",
    """CREATE TABLE IF NOT EXISTS rag_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    # 尚无 chunk 的纯占位符记账：这些行持续满足回填反连接
    # （rag_chunks 无对应行）却永远不被消费，不记账会让它们每轮重新
    # 占满 LIMIT 预算窗口，令更早的真实消息饿死。
    # 回填可能早于 OCR 处理，只在没有 chunk 时登记；chunk 落库同事务清账，
    # 正文进入索引后自动失效，避免换模型时被旧账本永久挡住。
    """CREATE TABLE IF NOT EXISTS rag_skipped (
        source     TEXT NOT NULL,
        msg_id     TEXT NOT NULL,
        PRIMARY KEY (source, msg_id)
    )""",
    # 向量读取按 created_at 取水位区间、写入前还要取邻行最大版本：没有索引时
    # 这两类查询都要扫全表，且发生在索引写锁内。
    """CREATE INDEX IF NOT EXISTS idx_rag_chunk_embeddings_created_at
        ON rag_chunk_embeddings(created_at)""",
]


async def ensure_rag_schema(
    db: aiosqlite.Connection,
    sender_ids: dict[tuple[str, str], str] | None = None,
) -> None:
    """建索引表；核心身份由调用方读取，迁移与回填由外层单元事务提交。"""
    for ddl in _SCHEMA:
        cursor = await db.execute(ddl)
        await cursor.close()
    await _migrate_sender_id(db)
    if sender_ids:
        # 出域清空载荷时把发送者一并置空；占位行没有正文，补种身份只会把
        # 清空动作抵消，重启后又把 ID 写回来。
        cursor = await db.executemany(
            "UPDATE rag_chunks SET sender_id = ? "
            "WHERE source = ? AND msg_id = ? AND sender_id = '' AND content <> ''",
            [(sender_id, *key) for key, sender_id in sender_ids.items()],
        )
        await cursor.close()


async def _migrate_sender_id(db: aiosqlite.Connection) -> None:
    """只处理索引表形状；失败时由存储对象整体回滚，禁止自行发布。"""
    columns = {row["name"] for row in await fetch_all(db, "PRAGMA table_info(rag_chunks)")}
    if "sender_id" not in columns:
        cursor = await db.execute(
            "ALTER TABLE rag_chunks ADD COLUMN sender_id TEXT NOT NULL DEFAULT ''"
        )
        await cursor.close()


async def get_meta(db: aiosqlite.Connection, key: str) -> str | None:
    row = await fetch_one(db, "SELECT value FROM rag_meta WHERE key = ?", (key,))
    return row["value"] if row is not None else None


async def set_meta(db: aiosqlite.Connection, key: str, value: str) -> None:
    cursor = await db.execute(
        "INSERT INTO rag_meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    await cursor.close()



# ---------------------------------------------------------------- skipped --


async def mark_skipped(db: aiosqlite.Connection, keys: list[tuple[str, str]]) -> None:
    """登记纯占位符且当前没有正文的行，令回填反连接跳过它们。

    跳过判定由引擎 `_indexable`（masking.PLACEHOLDER_ONLY_RE 单源）作出；
    正文按可索引性从档案 → chunk → raw 择优。raw 可能先于 OCR 处理落库，
    只有尚无正文时才能登记；upsert_chunks 在正文进入索引时同事务清账，
    避免早期占位符判定永久阻断后续模型切换的重嵌入。

    出域清理留下的路由占位行正文为空，不算「已有正文」：否则这类行永远登记
    不上账本，回填每轮都会重新选中它们、把预算窗口占满。
    """

    if not keys:
        return
    cursor = await db.executemany(
        "INSERT OR IGNORE INTO rag_skipped(source, msg_id) SELECT ?, ? "
        "WHERE NOT EXISTS (SELECT 1 FROM rag_chunks c "
        "WHERE c.source = ? AND c.msg_id = ? AND c.content <> '')",
        [(source, msg_id, source, msg_id) for source, msg_id in keys],
    )
    await cursor.close()


async def clear_skipped(db: aiosqlite.Connection, keys: list[tuple[str, str]]) -> None:
    """清除维护复核中已恢复可索引正文的跳过登记。"""

    if not keys:
        return
    cursor = await db.executemany(
        "DELETE FROM rag_skipped WHERE source = ? AND msg_id = ?", keys
    )
    await cursor.close()


async def delete_chunks(db: aiosqlite.Connection, keys: list[tuple[str, str]]) -> None:
    """只删除不可索引的历史脏 chunk，正常删除由 gc_orphans 对账处理。"""

    if not keys:
        return
    cursor = await db.executemany(
        "DELETE FROM rag_chunks WHERE source = ? AND msg_id = ?", keys
    )
    await cursor.close()


async def clear_index_payloads(
    db: aiosqlite.Connection, keys: list[tuple[str, str]],
) -> None:
    """出域清理只清载荷：保留键、会话与群名，供路由归属继续生效。

    raw_messages 只记录首次路由；整行删掉 chunk 会让恢复与回填回退到那个旧
    会话，于是已迁出该会话的消息又被旧会话问得出来。raw 宿主真的消失后仍由
    gc_orphans 全删，所以这里保留的行不是永久宿主，只是路由事实。
    """

    if not keys:
        return
    cursor = await db.executemany(
        "UPDATE rag_chunks SET content='', sender_name='', sender_id='', "
        "item_id='', msg_time=0 WHERE source=? AND msg_id=?",
        keys,
    )
    await cursor.close()
    tables = ["rag_chunk_embeddings"]
    if await get_meta(db, "fts_tokenizer"):
        tables.append("rag_fts")
    for table in tables:
        cursor = await db.executemany(
            f"DELETE FROM {table} WHERE source = ? AND msg_id = ?", keys,
        )
        await cursor.close()
    await clear_skipped(db, keys)


async def fetch_routes(
    db: aiosqlite.Connection, keys: list[tuple[str, str]],
) -> dict[tuple[str, str], tuple[str, str]]:
    """批量读已提交路由（会话、群名）；只返回库中确实存在的键。

    空会话也是已提交值：存在性只由「有没有这一行」判断，不能用会话值真假
    代替，否则空路由会被当成首次建索引而回退 raw，等于把权限借给旧会话。
    """

    if not keys:
        return {}
    rows = await fetch_all(
        db,
        "SELECT source, msg_id, session_id, group_name FROM rag_chunks "
        "WHERE (source, msg_id) IN (SELECT json_extract(value,'$[0]'),"
        "json_extract(value,'$[1]') FROM json_each(?))",
        [json.dumps(sorted(keys))],
    )
    return {
        (row["source"], row["msg_id"]): (row["session_id"], row["group_name"])
        for row in rows
    }


async def fetch_chunks_by_keys(
    db: aiosqlite.Connection, keys: list[tuple[str, str]],
) -> dict[tuple[str, str], ChunkRow]:
    """按 key 批量读当前已提交 chunk；库中没有的键不出现在结果里。

    检索缓存保留的是打分所需的路由与向量，身份与正文会在命中后回读：身份更新
    与消息迁移都不产生新的向量行，缓存副本无法证明自己仍与库一致。缺行即视为
    证据已消失，调用方不得再用缓存里的旧值作答。
    """

    if not keys:
        return {}
    ordered = sorted(set(keys))
    rows = await fetch_all(
        db,
        "SELECT * FROM rag_chunks WHERE (source, msg_id) IN (SELECT "
        "json_extract(value,'$[0]'), json_extract(value,'$[1]') FROM json_each(?))",
        [json.dumps([list(key) for key in ordered])],
    )
    return {(row["source"], row["msg_id"]): chunk_from_row(row) for row in rows}


# ------------------------------------------------------------------- FTS --
def _fts_ddl(tokenizer: str) -> str:
    return (
        "CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5("
        "content, sender_name, group_name, source UNINDEXED, msg_id UNINDEXED, "
        "tokenize='" + tokenizer + "')"
    )


async def ensure_fts(db: aiosqlite.Connection) -> bool:
    """惰性创建 FTS 表：trigram 优先（中文子串可用），失败降级 unicode61，
    再失败返回 False（纯向量模式）。

    表已存在时从 sqlite_master 反解真实 tokenizer 回写 meta——IF NOT EXISTS
    会短路 CREATE，历史 unicode61 表不能被误报成 trigram（口径失真）。
    """

    existing = await fetch_one(
        db, "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rag_fts'"
    )
    if existing is not None:
        m = re.search(r"tokenize='([^']+)'", existing["sql"] or "")
        tok = m.group(1) if m else "default"
        await set_meta(db, "fts_tokenizer", tok)
        return True
    for tokenizer in ("trigram", "unicode61"):
        try:
            cursor = await db.execute(_fts_ddl(tokenizer))
            await cursor.close()
        except aiosqlite.OperationalError:
            continue
        await set_meta(db, "fts_tokenizer", tokenizer)
        return True
    await set_meta(db, "fts_tokenizer", "")
    return False


def _like_escape(text: str) -> str:
    return (
        text.replace(_BS, _BS + _BS)
        .replace("%", _BS + "%")
        .replace("_", _BS + "_")
    )


def _tokens(query: str) -> list[str]:
    """查询串切词（单源）：按空白切分；无空白时整串作单词元。

    MATCH 构建、trigram 路由判据与 LIKE 兜底三处共用同一口径，避免各自
    切词导致「按 A 切分路由、按 B 切分检索」的错配。
    """

    parts = [p for p in query.split() if p]
    if parts:
        return parts
    stripped = query.strip()
    return [stripped] if stripped else []


def _fts_query(query: str) -> str:
    """构建 MATCH 词元：切词后各自双引号包裹并转义内部引号。"""

    return " ".join('"' + p.replace('"', '""') + '"' for p in _tokens(query))


def _min_token_len(query: str) -> int:
    """查询串切词后的最短词元长度（trigram 路由判据）。"""

    return min((len(p) for p in _tokens(query)), default=0)


def scope_sql(
    allowed_sessions: set[tuple[str, str]],
    alias: str = "c",
) -> tuple[str, list[object]]:
    """把调用方查好的会话白名单绑定到索引 SQL，必须放在 LIMIT 前。"""
    if not allowed_sessions:
        return " AND 0", []
    return (
        (f" AND ({alias}.source, {alias}.session_id) IN "
         "(SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))"),
        [json.dumps(sorted(allowed_sessions))],
    )


async def sync_fts(db: aiosqlite.Connection, rows: list[ChunkRow]) -> None:
    """同步 FTS 行（先删后插保幂等；表未启用时静默跳过）。"""

    if not await get_meta(db, "fts_tokenizer"):
        return
    # upsert_chunks 可能保留库中身份，调用方快照不是落库结果；只使用去重键，
    # 每批 INSERT ... SELECT 从 rag_chunks 取值，避免逐行回读和身份分叉。
    keys = list(dict.fromkeys((row.source, row.msg_id) for row in rows))
    cursor = await db.executemany(
        "DELETE FROM rag_fts WHERE source = ? AND msg_id = ?", keys,
    )
    await cursor.close()
    cursor = await db.executemany(
        "INSERT INTO rag_fts(content, sender_name, group_name, source, msg_id) "
        "SELECT content, sender_name, group_name, source, msg_id FROM rag_chunks "
        "WHERE source = ? AND msg_id = ?",
        keys,
    )
    await cursor.close()


async def fts_search(
    db: aiosqlite.Connection,
    query: str,
    limit: int,
    allowed_sessions: set[tuple[str, str]],
) -> list[ChunkRow]:
    """关键词召回：全部词元 >=3 字走 FTS MATCH（rank 排序），否则 LIKE 兜底。

    trigram 最小匹配长度按「词元」计——整串够长但含 2 字词（「开会 吗」）
    时 FTS 会零命中，必须整体降级；多词兜底为逐词 AND 链（整串含空格会
    必然失配）。
    """

    cleaned = query.strip()
    if not cleaned:
        return []
    use_fts = _min_token_len(cleaned) >= 3 and bool(await get_meta(db, "fts_tokenizer"))
    order = " ORDER BY rank LIMIT ?"
    params: list[object]
    if use_fts:
        # 实测注意：JOIN 场景下 MATCH 只认 FTS 原表名，用别名会报 no such column
        sql = (
            "SELECT c.* FROM rag_fts f "
            "JOIN rag_chunks c ON c.source = f.source AND c.msg_id = f.msg_id "
            "WHERE rag_fts MATCH ?"
        )
        params = [_fts_query(cleaned)]
    else:
        tokens = _tokens(cleaned)
        like_clause = " AND ".join(
            "c.content LIKE '%' || ? || '%' ESCAPE ?" for _ in tokens
        )
        sql = "SELECT c.* FROM rag_chunks c WHERE " + like_clause
        params = []
        for tok in tokens:
            params.extend([_like_escape(tok), _BS])
        order = " ORDER BY c.msg_time DESC LIMIT ?"
    scope_clause, scope_params = scope_sql(allowed_sessions)
    sql += scope_clause
    params.extend(scope_params)
    sql += order
    params.append(limit)
    rows = await fetch_all(db, sql, params)
    return [chunk_from_row(r) for r in rows]


# ---------------------------------------------------------------- 写入侧 --


async def upsert_chunks(
    db: aiosqlite.Connection,
    rows: list[ChunkRow],
    *,
    sender_id_fill_only: bool = False,
    clear_skipped: bool = False,
    authoritative_item_id: bool = False,
) -> None:
    """批量 upsert 索引行；回填仅补空身份，实时重处理仍覆盖为最新身份。

    clear_skipped 时清除同名跳过账本，与本批 chunk 写入同进同退。
    authoritative_item_id=True 表示调用方已持存储锁从核心权威核验归属，
    允许将已删卡/失联的 chunk 归属直接清空为 ""，不被旧 UUID 抵消。
    本函数只写入，不提交或回滚；存储对象负责整个索引单元的终态。
    """

    if not rows:
        return
    cursor = await db.executemany(
        "INSERT INTO rag_chunks(source, msg_id, session_id, group_name, "
        "sender_name, msg_time, content, item_id, sender_id) "
        "VALUES(?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source, msg_id) DO UPDATE SET "
        "session_id=excluded.session_id, group_name=excluded.group_name, "
        "msg_time=excluded.msg_time, "
        "content=excluded.content, "
        # item_id 条件覆盖：非权威调用遇空串保留既有值（避免独立单测或无关联回填清掉引用）；
        # 权威调用（journal 恢复持核心锁核验后）允许空串覆盖，避免保留已删除卡片的悬空 UUID。
        "item_id=CASE WHEN excluded.item_id='' AND NOT ? THEN rag_chunks.item_id "
        "ELSE excluded.item_id END, "
        # 回填在锁外等待嵌入，快照中的非空身份也可能落后于实时重索引；
        # 只补空值才能保住实时身份，实时写入则仍允许非空新值覆盖旧值。
        # 两种模式都不让空输入擦掉已知身份，避免假名化退化为显示名猜测。
        # 仅在保留非空既有 ID 时保留姓名，避免化名与还原姓名来自不同的人；
        # 两侧 ID 都空时必须更新姓名，否则缺 ID 的发送者改名后永远用旧名。
        "sender_name=CASE WHEN rag_chunks.sender_id<>'' "
        "AND (excluded.sender_id='' OR ?) THEN rag_chunks.sender_name "
        "ELSE excluded.sender_name END, "
        "sender_id=CASE WHEN excluded.sender_id='' "
        "OR (? AND rag_chunks.sender_id<>'') THEN rag_chunks.sender_id "
        "ELSE excluded.sender_id END",
        [
            (
                r.source, r.msg_id, r.session_id, r.group_name,
                r.sender_name, r.msg_time, r.content, r.item_id, r.sender_id,
                authoritative_item_id,
                sender_id_fill_only,
                sender_id_fill_only,
            )
            for r in rows
        ],
    )
    await cursor.close()
    if clear_skipped:
        cursor = await db.executemany(
            "DELETE FROM rag_skipped WHERE source = ? AND msg_id = ?",
            [(row.source, row.msg_id) for row in rows],
        )
        await cursor.close()


async def delete_embeddings(
    db: aiosqlite.Connection, keys: list[tuple[str, str]],
) -> int:
    """按 (source, msg_id) 批量删除向量行；返回删除行数。

    正文被改写却没有同时写入新向量时用：旧向量再也证明不了与新正文同版本，
    留着它会把旧分数贴到新正文上。
    """

    if not keys:
        return 0
    cursor = await db.executemany(
        "DELETE FROM rag_chunk_embeddings WHERE source = ? AND msg_id = ?", list(keys)
    )
    deleted = int(cursor.rowcount or 0)
    await cursor.close()
    return deleted


async def upsert_embeddings(
    db: aiosqlite.Connection,
    items: list[tuple[str, str]],
    vectors: list[list[float]],
    model: str,
    created_at: str,
) -> None:
    """批量写入向量（model 变更后旧行自然失配，由回填触发整体重嵌入）。"""

    if not items:
        return
    cursor = await db.executemany(
        "INSERT INTO rag_chunk_embeddings(source, msg_id, model, embedding, created_at) "
        "VALUES(?,?,?,?,?) "
        "ON CONFLICT(source, msg_id) DO UPDATE SET "
        "model=excluded.model, embedding=excluded.embedding, "
        "created_at=excluded.created_at",
        [(s, m, model, json.dumps(v), created_at) for (s, m), v in zip(items, vectors)],
    )
    await cursor.close()


# ---------------------------------------------------------------- 读取侧 --


async def fetch_new_embeddings(
    db: aiosqlite.Connection,
    model: str,
    since_created_at: str,
    allowed_sessions: set[tuple[str, str]],
) -> tuple[list[dict], str]:
    """按 created_at 水位增量拉取当前模型的向量行（供引擎缓存增量填充）。

    水位比较用闭区间 >=：秒级精度下同秒提交的行不会被永久跳过
    （entries 按 key 覆盖天然幂等，代价只是边界行重复拉取一次）。
    返回 (raw_rows, max_created_at)；raw_rows 含 chunks 字段、model、created_at 与 embedding 原文，JSON 解析由调用方放到工作线程（避免冻结事件循环）。
    """

    sql = (
        "SELECT c.source, c.msg_id, c.session_id, c.group_name, c.sender_name,"
        " c.msg_time, c.content, c.item_id, c.sender_id, e.model, e.embedding, e.created_at"
        " FROM rag_chunk_embeddings e"
        " JOIN rag_chunks c ON c.source = e.source AND c.msg_id = e.msg_id"
        " WHERE e.model = ? AND e.created_at >= ?"
    )
    params: list[object] = [model, since_created_at]
    scope_clause, scope_params = scope_sql(allowed_sessions)
    sql += scope_clause
    params.extend(scope_params)
    rows = [dict(r) for r in await fetch_all(db, sql, params)]
    max_created = max((r["created_at"] for r in rows), default=since_created_at)
    return rows, max_created


def parse_embedding_rows(
    raw_rows: list[dict],
) -> tuple[list[tuple[ChunkRow, np.ndarray]], list[tuple[str, str, str, str, str]]]:
    """纯函数：解析向量行为 float32 ndarray（可放工作线程执行）。

    返回 (entries, bad_rows)；脏 JSON 行不进 entries，返回完整快照版本 (source, msg_id, model, created_at, embedding) 供调用方精确删除。
    ON CONFLICT 会改写模型、时间戳与向量原文；缺少任一字段都可能让锁外解析后的清理误删实时重嵌入的新版本。
    """

    entries: list[tuple[ChunkRow, np.ndarray]] = []
    bad_rows: list[tuple[str, str, str, str, str]] = []
    for r in raw_rows:
        try:
            vec = json.loads(r["embedding"])
            if not isinstance(vec, list):
                raise TypeError("embedding 非数组")
            floats = np.asarray(vec, dtype=np.float32)
        except (json.JSONDecodeError, TypeError, ValueError):
            bad_rows.append((
                r["source"], r["msg_id"], r["model"], r["created_at"], r["embedding"]
            ))
            continue
        # 与 FTS 腿同一条投影读取器：两条腿返回的身份字段必须同形（sender_id
        # 只加在一侧时，向量命中拿不到身份、只有 FTS 命中能假名化）。
        entries.append((chunk_from_row(r), floats))
    return entries, bad_rows


async def count_status(db: aiosqlite.Connection) -> dict[str, object]:
    """状态汇总（/api/rag/status 用）；chunks 只计带正文的行。

    出域清理会保留只带路由的占位行，它们没有检索内容；若计入正文行数，
    界面会在清空后仍显示「索引 1 行、向量 0 条」这类自相矛盾的读数。
    """

    out: dict[str, object] = {}
    row = await fetch_one(db, "SELECT COUNT(*) AS c FROM rag_chunks WHERE content <> ''")
    out["rag_chunks"] = row["c"] if row else 0
    row = await fetch_one(db, "SELECT COUNT(*) AS c FROM rag_chunk_embeddings")
    out["rag_chunk_embeddings"] = row["c"] if row else 0
    out["fts_tokenizer"] = await get_meta(db, "fts_tokenizer") or ""
    return out


async def gc_orphans(
    db: aiosqlite.Connection, raw_keys: set[tuple[str, str]],
) -> int:
    """核心宿主集合由调用方提供，索引内部级联清理在同一事务内完成。"""
    chunks = await fetch_all(db, "SELECT source, msg_id, content <> '' AS has_content FROM rag_chunks")
    orphan_keys = [(row["source"], row["msg_id"]) for row in chunks
                   if (row["source"], row["msg_id"]) not in raw_keys]
    await delete_chunks(db, orphan_keys)
    removed = len(orphan_keys)
    skipped = await fetch_all(db, "SELECT source, msg_id FROM rag_skipped")
    # 只有带正文的 chunk 才算「已入索引」；出域留下的路由占位行正文为空，
    # 若把它当成已索引，账本每轮都会被清掉，回填随即重新选中并反复消耗预算。
    # 这里只取布尔标志，不把整库正文搬进内存。
    indexed_keys = {(row["source"], row["msg_id"]) for row in chunks
                    if row["has_content"]} - set(orphan_keys)
    stale = [(row["source"], row["msg_id"]) for row in skipped
             if (row["source"], row["msg_id"]) not in raw_keys
             or (row["source"], row["msg_id"]) in indexed_keys]
    await clear_skipped(db, stale)
    removed += len(stale)
    tables = ["rag_chunk_embeddings"]
    if await get_meta(db, "fts_tokenizer"):
        tables.append("rag_fts")
    for table in tables:
        predicate = (
            f" WHERE NOT EXISTS (SELECT 1 FROM rag_chunks c WHERE c.source = {table}.source "
            f"AND c.msg_id = {table}.msg_id)"
        )
        row = await fetch_one(db, "SELECT COUNT(*) AS c FROM " + table + predicate)
        removed += int(row["c"]) if row else 0
        cursor = await db.execute("DELETE FROM " + table + predicate)
        await cursor.close()
    return removed


async def redirect_chunk_item_ids(
    db: aiosqlite.Connection, redirects: dict[str, str]
) -> int:
    """按重定向表批量更新既有 rag_chunks.item_id（仅改归属，不动正文/路由/向量）。"""
    pairs = [
        (target, old)
        for old, target in redirects.items()
        if old and target and old != target
    ]
    if not pairs:
        return 0
    updated = 0
    for target, old in pairs:
        cursor = await db.execute(
            "UPDATE rag_chunks SET item_id = ? WHERE item_id = ?",
            (target, old),
        )
        updated += int(cursor.rowcount or 0)
        await cursor.close()
    return updated


async def reconcile_chunk_item_ids(
    db: aiosqlite.Connection, core_item_map: dict[tuple[str, str], str]
) -> int:
    """以核心库权威 (source, msg_id) → item_id 对账修正既有 rag_chunks.item_id。

    仅更新与核心权威不一致的非空正文 chunk；绝不修改正文、会话路由或触发嵌入。
    """
    rows = await fetch_all(
        db,
        "SELECT source, msg_id, item_id FROM rag_chunks WHERE content <> ''",
    )
    updates: list[tuple[str, str, str]] = []
    for row in rows:
        key = (str(row["source"]), str(row["msg_id"]))
        current = str(row["item_id"] or "")
        expected = core_item_map.get(key, "")
        if expected != current:
            updates.append((expected, key[0], key[1]))
    if not updates:
        return 0
    cursor = await db.executemany(
        "UPDATE rag_chunks SET item_id = ? WHERE source = ? AND msg_id = ?",
        updates,
    )
    updated = int(cursor.rowcount or 0)
    await cursor.close()
    return updated


async def backfill_candidates(
    db: aiosqlite.Connection, core_rows: list[dict], model: str,
    allowed_sessions: set[tuple[str, str]], limit: int,
) -> list[dict]:
    """按核心键批次反连接；归属按已提交路由判定，正文页再排除空正文。

    raw 只有首次路由，用它判作用域会让已迁移到别的会话的消息漏索引，
    也会让出域消息借旧会话复活；库中还没有 chunk 时才回退 raw。
    """
    if not core_rows or limit <= 0:
        return []
    states = {}
    for start in range(0, len(core_rows), 400):
        batch = core_rows[start:start + 400]
        placeholders = ", ".join("(?, ?)" for _ in batch)
        rows = await fetch_all(
            db, "SELECT k.column1 AS source,k.column2 AS msg_id,c.content AS chunk_content,"
            "c.session_id AS chunk_session,e.model,"
            f"s.msg_id AS skipped_id FROM (VALUES {placeholders}) k "
            "LEFT JOIN rag_chunks c ON c.source=k.column1 AND c.msg_id=k.column2 "
            "LEFT JOIN rag_chunk_embeddings e ON e.source=k.column1 AND e.msg_id=k.column2 "
            "LEFT JOIN rag_skipped s ON s.source=k.column1 AND s.msg_id=k.column2 "
            "WHERE s.msg_id IS NULL AND (c.msg_id IS NULL OR e.model IS NULL OR e.model<>?)",
            [*[value for row in batch for value in (row["source"], row["msg_id"])], model],
        )
        states.update({(row["source"], row["msg_id"]): row for row in rows})
    selected: list[dict] = []
    for raw in core_rows:
        key = (raw["source"], raw["msg_id"])
        state = states.get(key)
        if state is None:
            continue
        # 归属看已提交路由：raw 只有首次路由，拿它判作用域会让已迁移的会话
        # 漏索引、并让出域消息在旧会话里复活。首次建索引时 chunk 还不存在，
        # 此时才回退 raw。
        route_session = state["chunk_session"]
        if route_session is None:
            # 只有「库中没有这一行」才是首次建索引；空会话是已提交的脏路由，
            # 不可检索，但不能因此借 raw 首次路由拿回权限。
            route_session = raw["session_id"]
        if (raw["source"], route_session) not in allowed_sessions:
            continue
        chunk_content = state["chunk_content"]
        if "raw_content" in raw and not any((content or "").strip(" \t") for content in
                                           (raw["archived_content"], chunk_content, raw["raw_content"])):
            continue
        selected.append({**raw, "chunk_content": chunk_content})
        if len(selected) >= limit:
            break
    return selected


async def skipped_recheck_keys(
    db: aiosqlite.Connection, after: tuple[str, str] | None, limit: int,
) -> list[tuple[str, str]]:
    """稳定键分页，不携带正文；已有正文的登记不占复核页。"""
    sql = (
        "SELECT k.source,k.msg_id FROM rag_skipped k WHERE NOT EXISTS "
        "(SELECT 1 FROM rag_chunks c WHERE c.source=k.source AND c.msg_id=k.msg_id "
        "AND c.content <> '')"
    )
    parameters: list[object] = []
    if after is not None:
        sql += " AND (k.source,k.msg_id) > (?,?)"
        parameters.extend(after)
    rows = await fetch_all(db, sql + " ORDER BY k.source,k.msg_id LIMIT ?", [*parameters, limit])
    return [(row["source"], row["msg_id"]) for row in rows]


async def skipped_recheck_candidates(
    db: aiosqlite.Connection,
    contents: dict[tuple[str, str], tuple[str, str]],
    after: tuple[str, str] | None, limit: int,
) -> list[dict]:
    """核心档案差异由调用方提供，保留跳过账本的稳定键轮转语义。"""
    if not contents or limit <= 0:
        return []
    placeholders = ", ".join("(?, ?)" for _ in contents)
    rows = await fetch_all(
        db, "SELECT k.source, k.msg_id FROM rag_skipped k "
        "WHERE NOT EXISTS (SELECT 1 FROM rag_chunks c "
        "WHERE c.source=k.source AND c.msg_id=k.msg_id AND c.content <> '') "
        f"AND (k.source,k.msg_id) IN (VALUES {placeholders}) ORDER BY k.source,k.msg_id",
        [value for key in contents for value in key],
    )
    selected: list[dict] = []
    for row in rows:
        key = (row["source"], row["msg_id"])
        if after is not None and key <= after:
            continue
        archive, raw = contents.get(key, ("", ""))
        if not archive.strip(" ") or archive.strip(" ") == raw.strip(" "):
            continue
        selected.append({"source": key[0], "msg_id": key[1], "content": archive})
        if len(selected) >= limit:
            break
    return selected
