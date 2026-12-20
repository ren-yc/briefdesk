"""独立索引库、单元发布、取消排水与连接隔离守卫。"""

import ast
import asyncio
import gc
import hashlib
import os
import re
import sqlite3
import weakref
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from briefdesk import paths
from briefdesk.plugins.rag import db as rag_db
from briefdesk.plugins.rag import engine as rag_engine
from briefdesk.plugins.rag import journal as rag_journal
from briefdesk.plugins.rag import storage as rag_storage
from briefdesk.plugins.rag.config import RagSettings
from briefdesk.plugins.rag.db import ChunkRow
from briefdesk.plugins.rag.engine import RagEngine
from briefdesk.plugins.rag.journal import (
    DirectoryDurability,
    JournalIOError,
    RagJournal,
)
from briefdesk.plugins.rag.storage import RagStorage

pytestmark = pytest.mark.usefixtures("rag_storage_clock")


def _connection_worker(connection):
    return getattr(connection, "_thread", connection)


@pytest.mark.parametrize("wrapped", [False, True])
def test_connection_worker_supports_legacy_and_wrapped_threads(wrapped):
    worker = Thread()
    connection = SimpleNamespace(_thread=worker) if wrapped else worker
    assert _connection_worker(connection) is worker


@pytest.fixture
async def index_store(tmp_path):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path / "data")
    try:
        async with store.transaction() as connection:
            await rag_db.ensure_rag_schema(connection)
            assert await rag_db.ensure_fts(connection)
        yield store
    finally:
        try:
            await store.close()
        finally:
            if store._connection is not None:
                await store._connection.close()


@pytest.fixture
async def index_engine(index_store, memory_db, tmp_path, monkeypatch):
    journal = RagJournal(tmp_path / "fictional-core.sqlite", data_root=tmp_path / "data")
    engine = RagEngine(RagSettings(backfill_days=-1), db_factory=AsyncMock(return_value=memory_db),
                       storage=index_store, journal=journal)
    monkeypatch.setattr("briefdesk.ai_ports.embed_model_name", lambda: "fictional-model")
    await engine.prepare()
    yield engine
    await engine.teardown()


def _chunk(msg_id="fictional-message", session_id="enabled", source="fictional-source", timestamp=1):
    return ChunkRow(source, msg_id, session_id, "虚构群", "虚构成员", timestamp, "虚构开会通知")


def _counts(path):
    with sqlite3.connect(path) as connection:
        return tuple(connection.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                     for table in ("rag_chunks", "rag_fts", "rag_chunk_embeddings"))


async def _seed_maintenance_facts(core, rows):
    cursor = await core.executemany(
        "INSERT INTO sessions(source,session_id,name,is_group,is_official,enabled) VALUES(?,?,?,?,?,?)",
        [("fictional-source", session, "虚构会话", 1, 0, enabled)
         for session, enabled in [("enabled", 1), ("disabled", 0)]],
    )
    await cursor.close()
    cursor = await core.executemany(
        "INSERT INTO raw_messages(source,msg_id,session_id,group_name,sender_id,sender_name,content,timestamp) "
        "VALUES(?,?,?,?,?,?,?,?)",
        [("fictional-source", key, session, "虚构群", "fictional-sender", "虚构成员", content, 1)
         for key, session, content in rows],
    )
    await cursor.close()
    await core.commit()


@pytest.mark.parametrize("recovery_fails", [False, True])
async def test_activate_recovers_dimensions_before_warming(index_engine, memory_db, monkeypatch, recovery_fails):
    from briefdesk.plugins.rag.plugin import RagPlugin

    engine = index_engine
    engine.settings.backfill_days = 0
    await _seed_maintenance_facts(memory_db, [
        ("pending-a", "enabled", "虚构待恢复正文"),
        ("pending-b", "enabled", "虚构待恢复正文"),
        ("confirmed", "enabled", "虚构已确认正文"),
    ])
    keys = [("fictional-source", key) for key in ("pending-a", "pending-b", "confirmed")]
    async with engine.storage.transaction() as index:
        await rag_db.upsert_chunks(index, [_chunk(key[1]) for key in keys])
        await rag_db.upsert_embeddings(index, keys, [[1.0, 0.0], [1.0, 0.0], [1.0, 0.0, 0.0]],
                                       "fictional-model", "old")
    engine._journal.record(keys[:2])
    embed = AsyncMock(side_effect=lambda texts: [[1.0, 0.0, 0.0] for text in texts])
    if recovery_fails:
        embed.side_effect = RuntimeError("虚构嵌入暂不可用")
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", embed)
    warmed = asyncio.Event()
    warm = engine.warm_vectors

    async def checked_warm(force_full=False):
        assert engine.recovery_ready
        assert engine._journal.read() == []
        await warm(force_full=force_full)
        warmed.set()

    monkeypatch.setattr(engine, "warm_vectors", checked_warm)
    plugin = RagPlugin()
    plugin._engine = engine
    monkeypatch.setattr(plugin, "_spawn_backfill", Mock())
    await plugin.activate(None)
    if recovery_fails:
        assert not warmed.is_set()
        assert not engine.recovery_ready
        async with engine.storage.read() as index:
            assert len(await rag_db.fetch_all(index, "SELECT * FROM rag_chunk_embeddings")) == 3
        embed.side_effect = lambda texts: [[1.0, 0.0, 0.0] for text in texts]
        maintenance = asyncio.create_task(plugin._maintenance_loop())
        try:
            await asyncio.wait_for(warmed.wait(), 5)
        finally:
            maintenance.cancel()
            await asyncio.gather(maintenance, return_exceptions=True)
    assert warmed.is_set()
    assert set(engine._vec_entries) == set(keys)
    async with engine.storage.read() as index:
        vectors = await rag_db.fetch_all(index, "SELECT * FROM rag_chunk_embeddings")
    assert len(vectors) == 3
    assert all(len(rag_db.json.loads(row["embedding"])) == 3 for row in vectors)


async def test_keyword_scope_remains_locked_while_waiting_for_index(index_engine, memory_db, monkeypatch):
    engine = index_engine
    monkeypatch.setattr(rag_engine, "storage_lock", asyncio.Lock())
    await _seed_maintenance_facts(memory_db, [("private", "enabled", "虚构开会通知")])
    async with engine.storage.transaction() as index:
        row = _chunk("private")
        await rag_db.upsert_chunks(index, [row])
        await rag_db.sync_fts(index, [row])
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", AsyncMock(side_effect=RuntimeError("虚构离线")))
    monkeypatch.setattr(engine, "_refresh_vector_cache", AsyncMock())
    scope_read = asyncio.Event()
    disable_attempted = asyncio.Event()
    disable_acquired = asyncio.Event()
    allowed_sessions = engine._allowed_sessions

    async def observed_scope(*args):
        allowed = await allowed_sessions(*args)
        scope_read.set()
        return allowed

    async def disable_session():
        disable_attempted.set()
        async with rag_engine.storage_lock:
            disable_acquired.set()
            await memory_db.execute("UPDATE sessions SET enabled=0")
            await memory_db.commit()

    monkeypatch.setattr(engine, "_allowed_sessions", observed_scope)
    await engine.storage.lock.acquire()
    retrieval = asyncio.create_task(engine.retrieve("开会"))
    disable = None
    try:
        await asyncio.wait_for(scope_read.wait(), 5)
        disable = asyncio.create_task(disable_session())
        await asyncio.wait_for(disable_attempted.wait(), 5)
        await asyncio.sleep(0)
        assert not disable_acquired.is_set()
        assert rag_engine.storage_lock.locked()
        assert not disable.done()
    finally:
        engine.storage.lock.release()
        await asyncio.wait_for(asyncio.gather(retrieval, *([disable] if disable else [])), 5)
    assert retrieval.result()
    assert await engine.retrieve("开会") is None


async def test_backfill_restores_core_card_links_on_empty_index(index_engine, memory_db, monkeypatch):
    await _seed_maintenance_facts(memory_db, [
        ("linked", "enabled", "虚构开会通知"), ("unlinked", "enabled", "虚构开会通知"),
    ])
    await memory_db.executemany(
        "INSERT INTO items(id,category,title,source_quote,source_group,source,source_msg_id,msg_time,created_at) "
        "VALUES(?,'活动通知','虚构卡片','虚构引文','虚构群',?,?,1,'fictional-time')",
        [("fictional-card", "fictional-source", "linked"),
         ("other-source-card", "other-source", "unlinked")],
    )
    await memory_db.commit()
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", AsyncMock(return_value=[[1.0, 0.0], [1.0, 0.0]]))
    assert await index_engine.backfill_step(1) == 2
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", AsyncMock(return_value=[[1.0, 0.0]]))
    hits = await index_engine.retrieve("开会")
    assert {hit.chunk.msg_id: hit.chunk.item_id for hit in hits} == {
        "linked": "fictional-card", "unlinked": "",
    }


@pytest.mark.parametrize("failure_at", ["body", "commit"])
async def test_skipped_recheck_cursor_stays_on_rolled_back_page(index_engine, memory_db, monkeypatch, failure_at):
    engine = index_engine
    monkeypatch.setattr(rag_engine, "_INDEX_KEYS_CHUNK", 1)
    monkeypatch.setattr(rag_engine, "_SKIPPED_RECHECK_BUDGET", 2)
    await _seed_maintenance_facts(memory_db, [(key, "enabled", "虚构正文") for key in ("a", "b", "c")])
    await memory_db.executemany("INSERT INTO enriched_messages VALUES(?,?,?,?)", [
        ("fictional-source", key, "虚构可复核正文", "fictional-time") for key in ("a", "b", "c")
    ])
    await memory_db.commit()
    async with engine.storage.transaction() as index:
        await rag_db.mark_skipped(index, [("fictional-source", key) for key in ("a", "b", "c")])
    clear = rag_engine.clear_skipped
    commit = engine.storage._connection.commit
    clearing = False

    async def failing_clear(*args):
        nonlocal clearing
        await clear(*args)
        clearing = True
        if failure_at == "body":
            raise RuntimeError("虚构复核事务失败")

    async def failing_commit():
        if clearing:
            raise RuntimeError("虚构复核事务失败")
        await commit()

    with monkeypatch.context() as failure:
        failure.setattr(rag_engine, "clear_skipped", failing_clear)
        if failure_at == "commit":
            failure.setattr(engine.storage._connection, "commit", failing_commit)
        with pytest.raises(RuntimeError, match="虚构复核事务失败"):
            await engine.maintenance_gc()
    assert engine._skipped_recheck_cursor is None
    async with engine.storage.read() as index:
        assert len(await rag_db.fetch_all(index, "SELECT * FROM rag_skipped")) == 3
    assert await engine.maintenance_gc() == 2
    assert engine._skipped_recheck_cursor == ("fictional-source", "b")
    async with engine.storage.read() as index:
        assert [row["msg_id"] for row in await rag_db.fetch_all(index, "SELECT * FROM rag_skipped")] == ["c"]


@pytest.mark.parametrize("keyword_path", ["fts", "like", "vectors"])
async def test_large_session_scope_uses_one_binding_before_limit(index_store, keyword_path):
    allowed = {("fictional-source", f"session-{number}") for number in range(17000)}
    allowed.add(("fictional-source", "可见\"会话"))
    clause, bindings = rag_db.scope_sql(allowed)
    async with index_store.transaction() as index:
        rows = [_chunk("hidden", "disabled", timestamp=99),
                _chunk("cross-source", "session-0", source="other-source", timestamp=98),
                _chunk("visible", "可见\"会话", timestamp=1)]
        await rag_db.upsert_chunks(index, rows)
        await rag_db.sync_fts(index, rows)
        await rag_db.upsert_embeddings(index, [(row.source, row.msg_id) for row in rows],
                                       [[1.0, 0.0]] * 3, "fictional-model", "stamp")
    await index_store._connection._execute(
        index_store._connection._conn.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32766,
    )
    async with index_store.read() as index:
        if keyword_path == "vectors":
            vectors, watermark = await rag_db.fetch_new_embeddings(index, "fictional-model", "", allowed)
            assert [row["msg_id"] for row in vectors] == ["visible"]
        hits = await rag_db.fts_search(index, "开会通知" if keyword_path == "fts" else "开会", 1, allowed)
        vectors, watermark = await rag_db.fetch_new_embeddings(index, "fictional-model", "", allowed)
        assert [row.msg_id for row in hits] == ["visible"]
        assert [row["msg_id"] for row in vectors] == ["visible"]
        assert watermark == "stamp"
        assert await rag_db.fts_search(index, "开会", 1, set()) == []
        assert await rag_db.fetch_new_embeddings(index, "fictional-model", "", set()) == ([], "")
    assert clause.count("?") == len(bindings) == 1
    assert len(rag_db.scope_sql({("fictional-source", "single")})[1]) == 1


async def test_backfill_pages_keys_before_budget_and_reads_only_candidate_bodies(index_engine, memory_db, monkeypatch):
    engine = index_engine
    monkeypatch.setattr(rag_engine, "_INDEX_KEYS_CHUNK", 3)
    engine.settings.backfill_budget_per_cycle = 2
    await _seed_maintenance_facts(memory_db, [
        ("a-hidden", "disabled", "虚构正文"), ("b-indexed", "enabled", "虚构正文"),
        ("c-skipped", "enabled", "[图片]"), ("d-empty", "enabled", ""),
        ("e-visible", "enabled", "虚构通知"), ("f-empty", "enabled", " \t"),
        ("g-visible", "enabled", "虚构通知"), ("h-visible", "enabled", "虚构通知"),
    ])
    async with engine.storage.transaction() as connection:
        await rag_db.upsert_chunks(connection, [_chunk("b-indexed")])
        await rag_db.upsert_embeddings(connection, [("fictional-source", "b-indexed")],
                                       [[1.0, 0.0]], "fictional-model", "stamp")
        await rag_db.mark_skipped(connection, [("fictional-source", "c-skipped")])
    fetch = rag_db.fetch_all
    pages, bodies, index_batches = [], [], []
    writer_ran = asyncio.Event()
    writers = []

    async def realtime_writer():
        async with rag_engine.storage_lock:
            writer_ran.set()

    async def checked_fetch(connection, sql, parameters=()):
        if "FROM sessions" in sql:
            return await fetch(connection, sql, parameters)
        if (
            "r.content AS raw_content" not in sql
            and ("JOIN burst_members" in sql or "JOIN items i" in sql)
        ):
            return await fetch(connection, sql, parameters)
        if connection is memory_db:
            assert not engine.storage.lock.locked()
            if "r.content AS raw_content" in sql:
                assert sql.startswith("WITH candidate_keys(source,msg_id) AS (VALUES ")
                assert "FROM candidate_keys k JOIN raw_messages r" in sql
                assert len(parameters) <= 4
            else:
                assert "LIMIT ?" in sql and parameters[-1] == 3
                assert "ORDER BY timestamp DESC,source,msg_id" in sql
                if pages:
                    assert writer_ran.is_set()
                else:
                    writers.append(asyncio.create_task(realtime_writer()))
        elif "FROM (VALUES " in sql:
            assert len(parameters) <= 7
            index_batches.append((len(parameters) - 1) // 2)
        result = await fetch(connection, sql, parameters)
        if connection is memory_db:
            (bodies if "r.content AS raw_content" in sql else pages).append(len(result))
        return result

    async def embed(texts):
        return [[1.0, 0.0] for text in texts]

    monkeypatch.setattr(rag_engine, "fetch_all", checked_fetch)
    monkeypatch.setattr(rag_db, "fetch_all", checked_fetch)
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", embed)
    try:
        assert await engine.backfill_step(1) == 2
    finally:
        await asyncio.gather(*writers)
    assert pages == [3, 3, 2]
    assert max(bodies) <= 2 and sum(bodies) == 4
    assert max(index_batches) <= 3
    async with engine.storage.read() as connection:
        rows = await fetch(connection, "SELECT msg_id FROM rag_chunks ORDER BY msg_id")
    assert [row["msg_id"] for row in rows] == ["b-indexed", "e-visible", "g-visible"]


@pytest.mark.parametrize("with_skipped", [False, True])
async def test_gc_reads_only_pending_archive_pages(index_engine, memory_db, monkeypatch, with_skipped):
    engine = index_engine
    monkeypatch.setattr(rag_engine, "_INDEX_KEYS_CHUNK", 2)
    monkeypatch.setattr(rag_engine, "_SKIPPED_RECHECK_BUDGET", 2)
    await _seed_maintenance_facts(memory_db, [(key, "enabled", "[图片]") for key in "abcdefgh"])
    cursor = await memory_db.executemany(
        "INSERT INTO enriched_messages(source,msg_id,content,created_at) VALUES(?,?,?,?)",
        [("fictional-source", key, "[图片]" if key == "a" else
          "[OCR]\n[占位符]" if key == "b" else "虚构档案正文", "stamp") for key in "abcdefgh"],
    )
    await cursor.close()
    await memory_db.commit()
    if with_skipped:
        async with engine.storage.transaction() as connection:
            await rag_db.mark_skipped(connection, [("fictional-source", key) for key in "abcde"])
    fetch = rag_engine.fetch_all
    read_keys = []

    async def checked_fetch(connection, sql, parameters=()):
        if "FROM enriched_messages" in sql:
            assert with_skipped
            assert " IN (VALUES " in sql and len(parameters) <= 4
            assert not engine.storage.lock.locked()
            read_keys.append(list(parameters)[1::2])
        return await fetch(connection, sql, parameters)

    monkeypatch.setattr(rag_engine, "fetch_all", checked_fetch)
    assert await engine.maintenance_gc() == int(with_skipped)
    assert read_keys == ([["a", "b"], ["c", "d"]] if with_skipped else [])
    assert engine._skipped_recheck_cursor == (("fictional-source", "c") if with_skipped else None)


async def test_gc_rechecks_pending_key_after_content_read(index_engine, memory_db, monkeypatch):
    await _seed_maintenance_facts(memory_db, [("recover", "enabled", "[图片]")])
    cursor = await memory_db.execute(
        "INSERT INTO enriched_messages VALUES(?,?,?,?)",
        ("fictional-source", "recover", "虚构档案正文", "stamp"),
    )
    await cursor.close()
    async with index_engine.storage.transaction() as connection:
        await rag_db.mark_skipped(connection, [("fictional-source", "recover")])
    fetch = rag_engine.fetch_all

    async def replaced_candidate(connection, sql, parameters=()):
        result = await fetch(connection, sql, parameters)
        if "FROM enriched_messages" in sql:
            async with index_engine.storage.transaction() as index:
                await rag_db.upsert_chunks(index, [_chunk("recover")])
        return result

    monkeypatch.setattr(rag_engine, "fetch_all", replaced_candidate)
    assert await index_engine.maintenance_gc() == 0
    async with index_engine.storage.read() as connection:
        assert await rag_db.fetch_one(connection, "SELECT 1 FROM rag_skipped WHERE msg_id='recover'")


@pytest.mark.parametrize("sql", [
    "COMMIT;", "END;", "ROLLBACK;", "BEGIN;", "SAVEPOINT fictional;", "RELEASE fictional;",
    "/* 虚构注释 */COMMIT;", "-- 虚构注释\nROLLBACK;", ";COMMIT;", "COMMIT/* 虚构注释 */;",
])
async def test_view_rejects_sqlite_transaction_statements(index_store, sql):
    async with index_store.transaction() as connection:
        await rag_db.upsert_chunks(connection, [_chunk("guarded")])
        with pytest.raises(RuntimeError, match="事务终态只能"):
            await connection.execute(sql)
        assert index_store._connection.in_transaction
        cursor = await connection.execute("SELECT 'COMMIT;' AS text")
        assert (await cursor.fetchone())["text"] == "COMMIT;"
        await cursor.close()
    assert _counts(index_store.path)[0] == 1


@pytest.mark.parametrize("terminal", ["closed", "quarantined"])
async def test_directory_sync_runs_off_loop_and_rechecks_terminal_state(tmp_path, monkeypatch, terminal):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    loop_thread = get_ident()
    entered, release = Event(), Event()
    syncing_threads = []
    connect = Mock(wraps=rag_storage.aiosqlite.connect)
    monkeypatch.setattr(rag_storage.aiosqlite, "connect", connect)

    def blocked_sync(directory):
        syncing_threads.append(get_ident())
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(blocked_sync))
    opener = asyncio.create_task(store.open())
    closer = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert all(thread != loop_thread for thread in syncing_threads)
        if terminal == "closed":
            closer = asyncio.create_task(store.close())
            await asyncio.sleep(0)
            assert store.is_closed
        else:
            store.quarantine("虚构目录同步期间隔离")
        release.set()
        with pytest.raises(RuntimeError, match="关闭|隔离"):
            await asyncio.wait_for(opener, 2)
        connect.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(opener, *([closer] if closer else []), return_exceptions=True)
        await store.close()


async def test_cancelled_initial_connect_is_drained_with_legacy_cancel_semantics(tmp_path, monkeypatch):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    entered, release = Event(), Event()
    connections, initializing = [], []
    connect = rag_storage.aiosqlite.connect

    async def legacy_connect(connection):
        initializing.append(asyncio.current_task())
        future = asyncio.get_running_loop().create_future()
        connection._tx.put_nowait((future, connection._connector))
        try:
            connection._connection = await future
        except Exception:
            connection._connection = None
            raise
        return connection

    def delayed_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connector = connection._connector

        def delayed_connector():
            entered.set()
            assert release.wait(3)
            return connector()

        connection._connector = delayed_connector
        connections.append(connection)
        return connection

    monkeypatch.setattr(rag_storage.aiosqlite.Connection, "_connect", legacy_connect)
    monkeypatch.setattr(rag_storage.aiosqlite, "connect", delayed_connect)
    opener = asyncio.create_task(store.open())
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        opener.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opener, 1)
        assert store.is_quarantined
        assert not initializing[0].cancelled()
        release.set()
        await asyncio.wait_for(store.close(), 2)
        worker = _connection_worker(connections[0])
        assert not worker.is_alive()
    finally:
        release.set()
        await asyncio.gather(opener, return_exceptions=True)
        if connections:
            connection = connections[0]
            worker = _connection_worker(connection)
            if worker.is_alive():
                if hasattr(connection, "stop"):
                    connection.stop()
                else:
                    connection._stop_running()
                await asyncio.to_thread(worker.join, 2)
        if store._close_task is not None:
            await asyncio.gather(store._close_task, return_exceptions=True)


async def test_index_fixture_setup_failure_closes_connection(tmp_path, monkeypatch):
    stores = []
    storage_type = RagStorage

    def tracked_store(*args, **kwargs):
        store = storage_type(*args, **kwargs)
        stores.append(store)
        return store

    monkeypatch.setattr(__import__(__name__, fromlist=["RagStorage"]), "RagStorage", tracked_store)
    monkeypatch.setattr(rag_db, "ensure_fts", AsyncMock(return_value=False))
    fixture = index_store.__wrapped__(tmp_path)
    try:
        with pytest.raises(AssertionError):
            await anext(fixture)
        assert stores[0].is_closed
        worker = _connection_worker(stores[0]._connection)
        assert not worker.is_alive()
    finally:
        await fixture.aclose()
        for store in stores:
            await store.close()


async def test_index_path_reuses_journal_key_and_storage_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", "relative-data")
    core = tmp_path / "fictional-core.sqlite"
    expected = hashlib.sha256(os.path.normcase(os.path.realpath(core)).encode("utf-8")).hexdigest()[:16]
    journal = RagJournal("fictional-core.sqlite")
    store = RagStorage(core)
    assert store.directory == journal.directory == (tmp_path / "relative-data" / "rag" / expected)
    assert store.path.name == "index.sqlite"
    assert paths.rag_index_dir(core, data_root=tmp_path / "benchmark") == tmp_path / "benchmark" / "rag" / expected
    assert RagJournal(core, data_root=tmp_path / "benchmark").directory == paths.rag_index_dir(core, data_root=tmp_path / "benchmark")
    assert store.generation() is None
    with pytest.raises(NotImplementedError):
        await store.publish("fictional-generation")
    await store.close()


@pytest.mark.parametrize("failure_at", ["mkdir", "sync"])
async def test_index_directory_failure_retains_chain_before_journal_write(tmp_path, monkeypatch, failure_at):
    data_root = tmp_path / "new-parent" / "new-data"
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=data_root)
    journal = RagJournal(tmp_path / "fictional-core.sqlite", data_root=data_root)
    synced = []
    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(synced.append))
    chain = [tmp_path, data_root.parent, data_root, data_root / "rag", store.directory]
    real_mkdir = Path.mkdir

    def partial_mkdir(directory, mode=0o777, parents=False, exist_ok=False):
        real_mkdir(data_root.parent, mode, True, True)
        raise OSError("虚构建目录中途失败")

    def failed_sync(directory):
        raise OSError("虚构目录同步失败")

    try:
        with monkeypatch.context() as failure:
            if failure_at == "mkdir":
                failure.setattr(Path, "mkdir", partial_mkdir)
            else:
                failure.setattr(DirectoryDurability, "_sync_directory", staticmethod(failed_sync))
            with pytest.raises(JournalIOError, match="虚构"):
                await store.open()
        assert store._connection is None
        assert data_root.parent.is_dir()
        assert store._directory_durability._pending_directory_sync == chain
        assert not journal.path.exists()
        await store.open()
        assert synced == chain
        assert store._directory_durability._pending_directory_sync == []
        journal.record([("fictional-source", "fictional-message")])
        assert synced == chain + [store.directory]
    finally:
        await store.close()


@pytest.mark.parametrize("consumer", ["journal", "new-journal", "new-store"])
async def test_directory_sync_failure_survives_consumer_handoff(tmp_path, monkeypatch, consumer):
    core = tmp_path / "fictional-core.sqlite"
    data_root = tmp_path / "new-parent" / "new-data"
    store = RagStorage(core, data_root=data_root)
    journal = RagJournal(core, data_root=data_root)
    durability = store._directory_durability
    chain = [tmp_path, data_root.parent, data_root, data_root / "rag", store.directory]
    attempts = []
    fail = True

    def sync_directory(directory):
        attempts.append(directory)
        if directory == tmp_path and fail:
            raise OSError("虚构首个祖先同步失败")

    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(sync_directory))
    try:
        with pytest.raises(JournalIOError, match="虚构首个祖先同步失败"):
            await store.open()
        assert durability._pending_directory_sync == chain
        assert attempts == [tmp_path]
        if consumer == "new-store":
            await store.close()
            store = RagStorage(core, data_root=data_root)
            successor = store._directory_durability
        else:
            if consumer == "new-journal":
                journal = RagJournal(core, data_root=data_root)
            successor = journal
        assert successor._pending_directory_sync == chain
        assert successor._lock is durability._lock
        assert successor._directory_state is durability._directory_state
        with pytest.raises(JournalIOError, match="虚构首个祖先同步失败"):
            if consumer == "new-store":
                await store.open()
            else:
                journal.record([("fictional-source", "fictional-message")])
        assert attempts == [tmp_path, tmp_path]
        assert successor._pending_directory_sync == durability._pending_directory_sync == chain
        assert not journal.path.exists()
        assert store._connection is None

        fail = False
        if consumer == "new-store":
            await store.open()
            assert attempts == [tmp_path, tmp_path] + chain
        else:
            journal.record([("fictional-source", "fictional-message")])
            assert attempts == [tmp_path, tmp_path] + chain + [store.directory]
            assert journal.read() == [("fictional-source", "fictional-message", 1)]
        assert successor._pending_directory_sync == durability._pending_directory_sync == []
    finally:
        await store.close()


async def test_completed_directory_states_are_collected(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(synced.append))
    gc.collect()
    stores = []
    journals = []
    states = []
    for index in range(64):
        core = tmp_path / f"fictional-core-{index}.sqlite"
        data_root = tmp_path / f"data-{index}"
        store = RagStorage(core, data_root=data_root)
        journal = RagJournal(core, data_root=data_root)
        try:
            await store.open()
            journal.record([("fictional-source", "fictional-message")])
            assert journal._pending_directory_sync == []
        finally:
            await store.close()
        stores.append(store)
        journals.append(journal)
        states.append(weakref.ref(journal._directory_state))
    registered = len(rag_journal._DIRECTORY_STATES)
    del store, journal
    stores.clear()
    journals.clear()
    gc.collect()
    assert all(state() is None for state in states)
    assert len(rag_journal._DIRECTORY_STATES) <= registered - len(states)

    reopened = RagJournal(core, data_root=data_root)
    assert reopened._pending_directory_sync is None
    synced.clear()
    reopened.record([("fictional-source", "fictional-message")])
    assert synced == [reopened.directory, reopened.directory.parent, reopened.directory.parent.parent,
                      reopened.directory]


@pytest.mark.parametrize("failure_at", ["mkdir", "sync"])
@pytest.mark.parametrize("consumer", ["journal", "store"])
async def test_pending_directory_state_survives_collection(tmp_path, monkeypatch, failure_at, consumer):
    core = tmp_path / "fictional-core.sqlite"
    data_root = tmp_path / "new-parent" / "new-data"
    store = RagStorage(core, data_root=data_root)
    chain = [tmp_path, data_root.parent, data_root, data_root / "rag", store.directory]
    attempts = []
    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(attempts.append))
    real_mkdir = Path.mkdir

    def partial_mkdir(directory, mode=0o777, parents=False, exist_ok=False):
        real_mkdir(data_root.parent, mode, True, True)
        raise OSError("虚构建目录中途失败")

    def failed_sync(directory):
        attempts.append(directory)
        if directory == data_root.parent:
            raise OSError("虚构目录同步失败")

    with monkeypatch.context() as failure:
        if failure_at == "mkdir":
            failure.setattr(Path, "mkdir", partial_mkdir)
        else:
            failure.setattr(DirectoryDurability, "_sync_directory", staticmethod(failed_sync))
        with pytest.raises(JournalIOError, match="虚构"):
            await store.open()
    state = weakref.ref(store._directory_durability._directory_state)
    identity = os.path.normcase(os.path.realpath(store.directory))
    await store.close()
    del store
    for index in range(64):
        pressure = DirectoryDurability(tmp_path / f"pressure-{index}" / "rag" / "fictional-key")
        pressure._ensure_directory()
    del pressure
    gc.collect()
    assert state() is not None
    assert rag_journal._DIRECTORY_STATES[identity] is state()
    assert state().pending == chain

    successor = RagStorage(core, data_root=data_root) if consumer == "store" else RagJournal(core, data_root=data_root)
    durability = successor._directory_durability if consumer == "store" else successor
    assert durability._directory_state is state()
    attempts.clear()
    try:
        with monkeypatch.context() as failure:
            failure.setattr(DirectoryDurability, "_sync_directory", staticmethod(failed_sync))
            with pytest.raises(JournalIOError, match="虚构目录同步失败"):
                if consumer == "store":
                    await successor.open()
                else:
                    successor.record([("fictional-source", "fictional-message")])
        assert attempts == chain[:2]
        assert durability._pending_directory_sync == chain
        assert not (durability.directory / "pending.json").exists()
        attempts.clear()
        if consumer == "store":
            await successor.open()
            assert attempts == chain
        else:
            successor.record([("fictional-source", "fictional-message")])
            assert attempts == chain + [durability.directory]
        assert durability._pending_directory_sync == []
    finally:
        if consumer == "store":
            await successor.close()
    del durability, successor
    gc.collect()
    assert state() is None
    assert identity not in rag_journal._DIRECTORY_STATES


async def test_directory_sync_holds_shared_lock_until_chain_finishes(tmp_path, monkeypatch):
    core = tmp_path / "fictional-core.sqlite"
    data_root = tmp_path / "new-parent" / "new-data"
    store = RagStorage(core, data_root=data_root)
    journal = RagJournal(core, data_root=data_root)
    entered = Event()
    release = Event()
    started = Event()
    completed = Event()
    synced = []

    def sync_directory(directory):
        synced.append(directory)
        if directory == tmp_path and not entered.is_set():
            entered.set()
            assert release.wait(3)

    def record():
        started.set()
        journal.record([("fictional-source", "fictional-message")])
        completed.set()

    monkeypatch.setattr(DirectoryDurability, "_sync_directory", staticmethod(sync_directory))
    worker = asyncio.create_task(asyncio.to_thread(store._directory_durability._ensure_directory))
    consumer = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        consumer = asyncio.create_task(asyncio.to_thread(record))
        assert await asyncio.to_thread(started.wait, 2)
        assert not await asyncio.to_thread(completed.wait, 0.2)
        assert not consumer.done()
        assert not journal.path.exists()
        assert synced == [tmp_path]
    finally:
        release.set()
        await asyncio.gather(worker, *([consumer] if consumer is not None else []))
        await store.close()
    assert completed.is_set()
    assert synced == [tmp_path, data_root.parent, data_root, data_root / "rag", store.directory,
                      journal.directory]
    assert journal.read() == [("fictional-source", "fictional-message", 1)]


async def test_prepare_creates_only_index_tables_without_committing_core(memory_db, tmp_path, monkeypatch):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    engine = RagEngine(RagSettings(), db_factory=AsyncMock(return_value=memory_db), storage=store)
    cursor = await memory_db.execute("INSERT INTO sessions(source,session_id,name,is_group,is_official,enabled) VALUES('fictional','pending','虚构',1,0,1)")
    await cursor.close()
    assert memory_db.in_transaction
    monkeypatch.setattr("briefdesk.db.init_schema", AsyncMock(side_effect=AssertionError("核心不可初始化")))
    try:
        await engine.prepare()
        assert await engine._ensure_db_ready() is None
        assert memory_db.in_transaction
        with sqlite3.connect(store.path) as connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert tables == {"rag_chunks", "rag_chunk_embeddings", "rag_meta", "rag_skipped", "rag_fts",
                              "rag_fts_data", "rag_fts_idx", "rag_fts_content", "rag_fts_docsize", "rag_fts_config"}
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert not await rag_db.fetch_all(memory_db, "SELECT name FROM sqlite_master WHERE name LIKE 'rag_%'")
        await memory_db.rollback()
    finally:
        await engine.teardown()


@pytest.mark.parametrize("table", ["raw_messages", "rag_core_facts"])
async def test_foreign_index_tables_are_quarantined_without_core_writes(tmp_path, table):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path / "data")
    store.directory.mkdir(parents=True)
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"CREATE TABLE {table}(msg_id TEXT)")
    try:
        with pytest.raises(RuntimeError, match="非 RAG 表"):
            await store.open()
        assert store.is_quarantined
    finally:
        await store.close()
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [(table,)]


async def test_unit_publishes_all_legs_once_without_library_commits(index_store, monkeypatch):
    raw = index_store._connection
    commit = AsyncMock(wraps=raw.commit)
    monkeypatch.setattr(raw, "commit", commit)
    row = _chunk()
    async with index_store.transaction() as connection:
        await rag_db.upsert_chunks(connection, [row])
        await rag_db.sync_fts(connection, [row])
        await rag_db.upsert_embeddings(connection, [(row.source, row.msg_id)], [[1.0, 0.0]], "fictional-model", "stamp")
        await rag_db.set_meta(connection, "fictional-meta", "value")
        await rag_db.mark_skipped(connection, [("fictional-source", "skipped")])
        assert commit.await_count == 0
        assert _counts(index_store.path) == (0, 0, 0)
        assert index_store.status_snapshot["rag_chunks"] == 0
    assert commit.await_count == 1
    assert _counts(index_store.path) == (1, 1, 1)
    assert index_store.status_snapshot["rag_chunks"] == 1
    async with index_store.read() as connection:
        with pytest.raises(RuntimeError, match="单元事务"):
            await rag_db.delete_chunks(connection, [(row.source, row.msg_id)])


@pytest.mark.parametrize("phase", ["chunks", "fts", "embeddings", "cancelled"])
async def test_failed_unit_rolls_back_every_leg_and_retains_intent(index_engine, monkeypatch, phase):
    engine = index_engine
    row = _chunk()
    key = (row.source, row.msg_id)
    async with engine.storage.transaction() as connection:
        await rag_db.mark_skipped(connection, [key])
    target = {"chunks": "upsert_chunks", "fts": "sync_fts", "embeddings": "upsert_embeddings", "cancelled": "upsert_embeddings"}[phase]
    original = getattr(rag_engine, target)

    async def fail_after_write(*args, **kwargs):
        await original(*args, **kwargs)
        if phase == "cancelled":
            raise asyncio.CancelledError
        raise RuntimeError("模拟索引单元中断")

    monkeypatch.setattr(rag_engine, target, fail_after_write)
    with pytest.raises(asyncio.CancelledError if phase == "cancelled" else RuntimeError):
        await engine._persist_chunks([row], [key], [[1.0, 0.0]], "fictional-model")
    assert _counts(engine.storage.path) == (0, 0, 0)
    assert not engine.storage.is_quarantined
    assert engine._journal.read() == [(*key, 1)]
    async with engine.storage.read() as connection:
        assert len(await rag_db.fetch_all(connection, "SELECT * FROM rag_skipped")) == 1


@pytest.mark.parametrize("commit_state", ["not-queued", "committed", "queued"])
async def test_cancelled_commit_confirms_whole_unit_without_ack(index_engine, monkeypatch, commit_state):
    engine = index_engine
    row = _chunk()
    key = (row.source, row.msg_id)
    async with engine.storage.transaction() as connection:
        await rag_db.mark_skipped(connection, [key])
    raw = engine.storage._connection
    real_commit = raw.commit
    entered = asyncio.Event()
    worker_entered = Event()
    release_worker = Event()
    blocker = None

    def block_worker():
        worker_entered.set()
        release_worker.wait(3)

    async def paused_commit():
        nonlocal blocker
        if commit_state == "committed":
            await real_commit()
        if commit_state == "queued":
            blocker = asyncio.create_task(raw._execute(block_worker))
            assert await asyncio.to_thread(worker_entered.wait, 2)
            entered.set()
            await real_commit()
            return
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(raw, "commit", paused_commit)
    writer = asyncio.create_task(engine._persist_chunks([row], [key], [[1.0, 0.0]], "fictional-model"))
    await asyncio.wait_for(entered.wait(), 2)
    writer.cancel()
    release_worker.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(writer, 2)
    if blocker is not None:
        await blocker
    expected = int(commit_state != "not-queued")
    assert _counts(engine.storage.path) == (expected, expected, expected)
    assert engine.storage.status_snapshot["rag_chunks"] == expected
    assert not engine.storage.is_quarantined
    assert engine._journal.read() == [(*key, 1)]
    async with engine.storage.read() as connection:
        assert len(await rag_db.fetch_all(connection, "SELECT * FROM rag_skipped")) == 1 - expected


async def test_queued_sql_timeout_quarantines_whole_connection(index_engine, monkeypatch, rag_storage_clock):
    engine = index_engine
    store = engine.storage
    raw = store._connection
    entered = Event()
    release = Event()
    blocker = None

    def block_worker():
        entered.set()
        release.wait(3)

    async def blocked_embeddings(*args, **kwargs):
        nonlocal blocker
        blocker = asyncio.create_task(raw._execute(block_worker))
        await asyncio.to_thread(entered.wait, 2)
        await rag_db.upsert_embeddings(*args, **kwargs)

    monkeypatch.setattr(rag_engine, "upsert_embeddings", blocked_embeddings)
    row = _chunk()
    key = (row.source, row.msg_id)
    writer = asyncio.create_task(engine._persist_chunks([row], [key], [[1.0, 0.0]], "fictional-model"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        writer.cancel()
        deadline = await asyncio.wait_for(rag_storage_clock.wait_started.get(), 2)
        assert deadline == pytest.approx(rag_storage.SETTLEMENT_TIMEOUT * 0.8)
        rag_storage_clock.advance_to(deadline - 0.001)
        await asyncio.sleep(0)
        assert not writer.done() and not store.is_quarantined
        rag_storage_clock.advance_to(deadline)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(writer, 1)
        assert store.is_quarantined and engine.embed_settlement_failed
        assert store.reason == "索引事务收尾超过截止时间"
        assert engine._journal.read() == [(*key, 1)]
        assert _counts(store.path) == (0, 0, 0)
        later = _chunk("after-retirement")
        later_key = (later.source, later.msg_id)
        with pytest.raises(RuntimeError, match="隔离"):
            await engine._persist_chunks([later], [later_key], [[1.0, 0.0]], "fictional-model")
        assert {entry[:2] for entry in engine._journal.read()} == {key, later_key}
        assert _counts(store.path) == (0, 0, 0)
        with pytest.raises(RuntimeError, match="隔离"):
            await store.open()
        with pytest.raises(RuntimeError, match="隔离"):
            await engine.maintenance_gc()
    finally:
        release.set()
        await asyncio.gather(writer, return_exceptions=True)
        if blocker is not None:
            await asyncio.gather(blocker, return_exceptions=True)
        await store.close()
    assert _counts(store.path) == (0, 0, 0)


async def test_quarantined_status_is_memory_only_and_routes_stay_unavailable(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from briefdesk.plugins.rag import router

    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    engine = RagEngine(RagSettings(), storage=store)
    store.quarantine("模拟未决队列")
    monkeypatch.setattr(router, "get_engine", lambda: engine)
    monkeypatch.setattr(rag_storage.aiosqlite, "connect", Mock(side_effect=AssertionError("禁止重开索引")))
    status = await router.rag_status()
    assert status["chunks"] == status["embedded"] == 0
    assert not status["available"]
    assert not store.path.exists()
    with pytest.raises(HTTPException) as ask:
        await router.rag_ask(router.AskRequest(question="虚构问题"))
    with pytest.raises(HTTPException) as reindex:
        await router.rag_reindex()
    assert ask.value.status_code == reindex.value.status_code == 503
    await store.close()


@pytest.mark.parametrize("table", ["raw_messages", "rag_core_facts"])
async def test_transaction_rechecks_table_whitelist_before_commit(index_store, monkeypatch, table):
    connection = index_store._connection
    commit = AsyncMock(wraps=connection.commit)
    monkeypatch.setattr(connection, "commit", commit)
    before = index_store.status_snapshot
    with pytest.raises(RuntimeError, match="非 RAG 表"):
        async with index_store.transaction() as index:
            cursor = await index.execute(f"CREATE TABLE {table}(msg_id TEXT)")
            await cursor.close()
            await rag_db.upsert_chunks(index, [_chunk()])
    commit.assert_not_awaited()
    assert not index_store.is_quarantined
    assert not connection.in_transaction
    assert index_store.status_snapshot == before
    with sqlite3.connect(index_store.path) as independent:
        assert independent.execute("SELECT name FROM sqlite_schema WHERE name=?", (table,)).fetchone() is None
        assert independent.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0] == 0
    async with index_store.transaction() as index:
        await rag_db.upsert_chunks(index, [_chunk()])
    commit.assert_awaited_once()


@pytest.mark.parametrize("pause_at", ["schema-queue", "validation", "commit"])
async def test_successful_transaction_revokes_view_before_publication(index_store, monkeypatch, pause_at):
    entered = asyncio.Event()
    release = asyncio.Event()
    views = []
    connection = index_store._connection
    if pause_at == "schema-queue":
        owner, method = connection, "execute"
    elif pause_at == "validation":
        owner, method = index_store, "_validate_schema"
    else:
        owner, method = connection, "commit"
    operation = getattr(owner, method)

    async def paused_operation(*args, **kwargs):
        if pause_at == "schema-queue" and args[0] != "SELECT name FROM sqlite_schema WHERE type='table'":
            return await operation(*args, **kwargs)
        entered.set()
        await release.wait()
        return await operation(*args, **kwargs)

    async def write():
        async with index_store.transaction() as view:
            views.append(view)
            await rag_db.upsert_chunks(view, [_chunk()])

    monkeypatch.setattr(owner, method, paused_operation)
    writer = asyncio.create_task(write())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert index_store.lock.locked()
        assert not writer.done()
        with pytest.raises(RuntimeError, match="已离开存储单元"):
            await views[0].execute("CREATE TABLE raw_messages(msg_id TEXT)")
        with pytest.raises(RuntimeError, match="已离开存储单元"):
            await views[0].executemany(
                "INSERT INTO rag_skipped(source,msg_id) VALUES(?,?)",
                [("fictional-source", "fictional-stale-write")],
            )
        release.set()
        await asyncio.wait_for(writer, 2)
    finally:
        release.set()
        await asyncio.gather(writer, return_exceptions=True)
    assert not index_store.is_quarantined
    assert not connection.in_transaction
    with sqlite3.connect(index_store.path) as independent:
        assert independent.execute("SELECT name FROM sqlite_schema WHERE name='raw_messages'").fetchone() is None
        assert independent.execute("SELECT COUNT(*) FROM rag_skipped").fetchone()[0] == 0
        assert independent.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0] == 1


async def test_pending_begin_is_not_mistaken_for_finished_transaction(
    memory_db, tmp_path, monkeypatch, rag_storage_clock,
):
    core_path = tmp_path / "fictional-core.sqlite"
    store = RagStorage(core_path, data_root=tmp_path / "data")
    journal = RagJournal(core_path, data_root=tmp_path / "data")
    engine = RagEngine(RagSettings(), db_factory=AsyncMock(return_value=memory_db), storage=store, journal=journal)
    await store.open()
    raw = store._connection
    entered = Event()
    release = Event()
    begin_queued = asyncio.Event()
    real_execute = raw.execute

    def block_worker():
        entered.set()
        release.wait(3)

    async def observe_begin(sql, parameters=()):
        if sql == "BEGIN":
            begin_queued.set()
        return await real_execute(sql, parameters)

    monkeypatch.setattr(raw, "execute", observe_begin)
    blocker = asyncio.create_task(raw._execute(block_worker))
    row = _chunk()
    key = (row.source, row.msg_id)
    writer = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        writer = asyncio.create_task(engine._persist_chunks([row], [key], [[1.0, 0.0]], "fictional-model"))
        await asyncio.wait_for(begin_queued.wait(), 2)
        assert not raw.in_transaction
        writer.cancel()
        deadline = await asyncio.wait_for(rag_storage_clock.wait_started.get(), 2)
        assert deadline == pytest.approx(rag_storage.SETTLEMENT_TIMEOUT * 0.8)
        rag_storage_clock.advance_to(deadline)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(writer, 1)
        assert store.is_quarantined
        assert store.reason == "索引事务收尾超过截止时间"
        assert journal.read() == [(*key, 1)]
    finally:
        release.set()
        await blocker
        if writer is not None:
            await asyncio.gather(writer, return_exceptions=True)
        await engine.teardown()
    assert not _connection_worker(raw).is_alive()


async def test_quarantine_rejects_retained_views_and_close_never_revives(index_store, monkeypatch):
    async with index_store.read() as view:
        cursor = await view.execute("SELECT 1")
        index_store.quarantine("模拟隔离")
        with pytest.raises(RuntimeError, match="隔离"):
            await view.execute("SELECT 1")
        with pytest.raises(RuntimeError, match="隔离"):
            await cursor.fetchone()
        await cursor.close()
    await index_store.close()
    await index_store.close()
    assert not _connection_worker(index_store._connection).is_alive()
    monkeypatch.setattr(rag_storage.aiosqlite, "connect", Mock(side_effect=AssertionError("禁止复活")))
    with pytest.raises(RuntimeError, match="隔离"):
        async with index_store.transaction():
            pass
    fresh = RagStorage("fictional-never-opened.sqlite")
    await fresh.close()
    with pytest.raises(RuntimeError, match="关闭"):
        await fresh.open()


async def test_cancelled_close_still_reaps_index_worker(index_store, monkeypatch):
    raw = index_store._connection
    real_close = raw.close
    join = Mock(wraps=_connection_worker(raw).join)
    monkeypatch.setattr(_connection_worker(raw), "join", join)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def paused_close():
        entered.set()
        await release.wait()
        await real_close()

    monkeypatch.setattr(raw, "close", paused_close)
    closing = asyncio.create_task(index_store.close())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert index_store.is_closed
    finally:
        release.set()
        await index_store.close()
    assert not _connection_worker(raw).is_alive()
    join.assert_called_once()


async def test_close_unresponsive_worker_is_bounded_and_quarantined(tmp_path, monkeypatch, caplog):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    release = Event()
    worker = Thread(target=release.wait, name="fictional-stuck-index-worker")
    worker.start()
    store._connection = SimpleNamespace(_thread=worker, close=AsyncMock())
    monkeypatch.setattr(rag_storage, "WORKER_JOIN_TIMEOUT", 0.05)
    try:
        with pytest.raises(RuntimeError, match="索引 worker 未能回收"):
            await asyncio.wait_for(store.close(), 0.8)
        assert store.is_closed and store.is_quarantined
        assert "索引 worker 未能回收" in store.reason
        assert "索引 worker 未能回收" in caplog.text
        assert worker.is_alive()
        assert store._close_task.done()
        with pytest.raises(RuntimeError, match="隔离"):
            await store.open()
    finally:
        release.set()
        await asyncio.to_thread(worker.join, 2)
        await asyncio.gather(store._close_task, return_exceptions=True)
        assert not worker.is_alive()


async def test_close_timeout_quarantines_without_stalling_core(
    index_store, memory_db, monkeypatch, rag_storage_clock,
):
    raw = index_store._connection
    real_close = raw.close
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_close():
        entered.set()
        await release.wait()
        await real_close()

    monkeypatch.setattr(raw, "close", blocked_close)
    closing = asyncio.create_task(index_store.close())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        deadline = await asyncio.wait_for(rag_storage_clock.close_started.get(), 2)
        assert deadline == rag_storage.CLOSE_TIMEOUT
        rag_storage_clock.advance_to(deadline - 0.001)
        await asyncio.sleep(0)
        assert not closing.done() and not index_store.is_quarantined
        rag_storage_clock.advance_to(deadline)
        with pytest.raises(RuntimeError, match="关闭超时"):
            await asyncio.wait_for(closing, 1)
        assert index_store.is_closed and index_store.is_quarantined
        assert await rag_db.fetch_one(memory_db, "SELECT 1") is not None
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)
        await index_store.close()
    assert not _connection_worker(raw).is_alive()


@pytest.mark.parametrize("query", ["开会", "开会通知"])
async def test_scope_filters_before_limit_without_core_tables(index_store, query):
    rows = [_chunk("hidden-" + str(number), "disabled", timestamp=100 + number) for number in range(20)]
    rows += [_chunk("cross-source", source="other-source", timestamp=500), _chunk("visible")]
    async with index_store.transaction() as connection:
        await rag_db.upsert_chunks(connection, rows)
        await rag_db.sync_fts(connection, rows)
        await rag_db.upsert_embeddings(connection, [(row.source, row.msg_id) for row in rows],
                                       [[1.0, 0.0]] * len(rows), "fictional-model", "stamp")
    async with index_store.read() as connection:
        hits = await rag_db.fts_search(connection, query, 1, {("fictional-source", "enabled")})
        assert [row.msg_id for row in hits] == ["visible"]
        vectors, _ = await rag_db.fetch_new_embeddings(connection, "fictional-model", "", {("fictional-source", "enabled")})
        assert [row["msg_id"] for row in vectors] == ["visible"]
        assert not await rag_db.fts_search(connection, query, 1, set())


async def test_backfill_gc_and_sender_fill_use_supplied_core_facts(index_store):
    row = _chunk()
    preserved = _chunk("known-sender")
    preserved.sender_id = "fictional-known"
    async with index_store.transaction() as connection:
        await rag_db.upsert_chunks(connection, [row, preserved])
        await rag_db.ensure_rag_schema(connection, {(row.source, row.msg_id): "fictional-fill",
                                                  (preserved.source, preserved.msg_id): "fictional-older"})
        await rag_db.sync_fts(connection, [row, preserved])
        await rag_db.mark_skipped(connection, [(row.source, "skip")])
    facts = [{"source": "fictional-source", "msg_id": key, "session_id": session,
              "archived_content": None, "raw_content": "虚构正文"}
             for key, session in [("disabled-newer", "disabled"), ("skip", "enabled"), ("visible-new", "enabled")]]
    async with index_store.transaction() as connection:
        assert (await rag_db.fetch_one(connection, "SELECT sender_id FROM rag_chunks WHERE msg_id='fictional-message'"))["sender_id"] == "fictional-fill"
        assert (await rag_db.fetch_one(connection, "SELECT sender_id FROM rag_chunks WHERE msg_id='known-sender'"))["sender_id"] == "fictional-known"
        candidates = await rag_db.backfill_candidates(connection, facts, "fictional-model", {("fictional-source", "enabled")}, 1)
        assert [candidate["msg_id"] for candidate in candidates] == ["visible-new"]
        recovered = await rag_db.skipped_recheck_candidates(connection, {("fictional-source", "skip"): ("虚构档案", "[图片]")}, None, 1)
        assert [candidate["msg_id"] for candidate in recovered] == ["skip"]
        removed = await rag_db.gc_orphans(connection, {(row.source, row.msg_id)})
        assert removed == 3
    assert _counts(index_store.path) == (1, 1, 0)


async def test_index_quarantine_does_not_poison_dedup_connection(memory_db, index_store, monkeypatch):
    from briefdesk import db as core_db

    monkeypatch.setattr(core_db, "get_embed_db", AsyncMock(return_value=memory_db))
    index_store.quarantine("模拟索引故障")
    await core_db.upsert_embeddings([("fictional-item", "fictional-model", [1.0, 0.0])])
    assert await core_db.load_embeddings("fictional-model") == {"fictional-item": [1.0, 0.0]}
    assert not hasattr(core_db, "mark_embed_connection_unresolved")
    assert not core_db.get_embed_lock().locked()


def test_index_db_sql_never_mentions_core_tables():
    tree = ast.parse(Path(rag_db.__file__).read_text(encoding="utf-8"))
    core_reference = re.compile(
        r"\b(?:FROM|JOIN|UPDATE|INTO|TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+"
        r"(?:main\.)?(?:raw_messages|enriched_messages|sessions|items|item_embeddings)\b",
        re.IGNORECASE,
    )
    violations = [node.value for node in ast.walk(tree)
                  if isinstance(node, ast.Constant) and isinstance(node.value, str)
                  and core_reference.search(node.value)]
    assert violations == []


async def test_index_and_journal_call_one_shared_database_key(tmp_path, monkeypatch):
    key = Mock(return_value="fictional-shared-key")
    monkeypatch.setattr(paths, "rag_database_key", key)
    core = tmp_path / "fictional-core.sqlite"
    store = RagStorage(core, data_root=tmp_path)
    journal = RagJournal(core, data_root=tmp_path)
    assert store.directory == journal.directory == tmp_path / "rag" / "fictional-shared-key"
    assert key.call_args_list == [((core,),), ((core,),)]
    await store.close()


@pytest.mark.parametrize("unit", ["read", "transaction"])
async def test_cursor_cannot_outlive_its_storage_unit(index_store, monkeypatch, unit):
    async with getattr(index_store, unit)() as view:
        cursor = await view.execute("SELECT 1 AS value")
    fetch = AsyncMock(side_effect=AssertionError("离开锁后不得再提交游标读取"))
    monkeypatch.setattr(cursor._cursor, "fetchone", fetch)
    with pytest.raises(RuntimeError, match="已离开存储单元"):
        await cursor.fetchone()
    with pytest.raises(RuntimeError, match="已离开存储单元"):
        await cursor.fetchall()
    with pytest.raises(RuntimeError, match="已离开存储单元"):
        _ = cursor.rowcount
    with pytest.raises(RuntimeError, match="已离开存储单元"):
        await view.execute("SELECT 1")
    fetch.assert_not_awaited()
    await cursor.close()


async def test_repeated_cancellation_waits_for_rollback_and_preserves_intent(index_engine, monkeypatch):
    engine = index_engine
    store = engine.storage
    rollback_entered = asyncio.Event()
    release_rollback = asyncio.Event()
    original_rollback = store._connection.rollback

    async def paused_rollback():
        rollback_entered.set()
        await release_rollback.wait()
        await original_rollback()

    monkeypatch.setattr(store._connection, "rollback", paused_rollback)
    monkeypatch.setattr(rag_engine, "sync_fts", AsyncMock(side_effect=asyncio.CancelledError))
    row = _chunk()
    key = (row.source, row.msg_id)
    writer = asyncio.create_task(engine._persist_chunks([row], [key], [[1.0, 0.0]], "fictional-model"))
    try:
        await asyncio.wait_for(rollback_entered.wait(), 2)
        writer.cancel()
        await asyncio.sleep(0)
        assert store.lock.locked()
        assert not writer.done()
        release_rollback.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(writer, 2)
    finally:
        release_rollback.set()
        await asyncio.gather(writer, return_exceptions=True)
    assert not store.is_quarantined
    assert not store._connection.in_transaction
    assert _counts(store.path) == (0, 0, 0)
    assert engine._journal.read() == [(*key, 1)]
    async with store.transaction() as connection:
        await rag_db.mark_skipped(connection, [(row.source, "later-unit")])
    assert _counts(store.path) == (0, 0, 0)


async def test_core_facts_are_never_read_under_index_lock(index_store, memory_db, tmp_path, monkeypatch):
    await _seed_maintenance_facts(memory_db, [("pending", "enabled", "虚构待恢复正文")])
    journal = RagJournal(tmp_path / "fictional-core.sqlite", data_root=tmp_path / "data")
    engine = RagEngine(RagSettings(backfill_days=-1), db_factory=AsyncMock(return_value=memory_db),
                       storage=index_store, journal=journal)
    execute = memory_db.execute
    queries = []

    async def checked_execute(*args, **kwargs):
        assert not index_store.lock.locked()
        queries.append(args[0])
        return await execute(*args, **kwargs)

    monkeypatch.setattr(memory_db, "execute", checked_execute)
    monkeypatch.setattr("briefdesk.ai_ports.embed_texts", AsyncMock(return_value=[[1.0, 0.0]]))
    monkeypatch.setattr("briefdesk.ai_ports.embed_model_name", lambda: "fictional-model")
    try:
        assert not engine.schema_ready
        await engine.prepare()
        assert any("SELECT source, msg_id, sender_id FROM raw_messages" in sql for sql in queries)
        queries.clear()
        journal.record([("fictional-source", "pending")])
        await engine.recover_pending()
        assert engine.recovery_ready
        assert any("SELECT * FROM raw_messages" in sql for sql in queries)
        assert journal.read() == []
        await engine.backfill_step(1)
        await engine.maintenance_gc()
        await engine.warm_vectors(force_full=True)
        await engine.retrieve("虚构问题")
    finally:
        await engine.teardown()


@pytest.mark.parametrize("failed_task", ["_backfill_task", "_gc_task"])
async def test_failed_plugin_task_still_closes_index_and_reaps_other_task(index_engine, failed_task):
    from briefdesk.plugins.rag.engine import get_engine, set_engine
    from briefdesk.plugins.rag.plugin import RagPlugin

    stopped = asyncio.Event()

    async def fail():
        raise RuntimeError("模拟维护任务退出失败")

    async def wait_for_shutdown():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    plugin = RagPlugin()
    plugin._engine = index_engine
    set_engine(index_engine)
    tasks = [asyncio.create_task(fail()), asyncio.create_task(wait_for_shutdown())]
    setattr(plugin, failed_task, tasks[0])
    setattr(plugin, "_gc_task" if failed_task == "_backfill_task" else "_backfill_task", tasks[1])
    index_engine._vec_watermark = "fictional-watermark"
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="维护任务退出失败"):
        await plugin.teardown()
    assert stopped.is_set()
    assert all(task.done() for task in tasks)
    assert index_engine.storage.is_closed
    assert not _connection_worker(index_engine.storage._connection).is_alive()
    assert index_engine._vec_watermark == ""
    assert plugin._engine is None and get_engine() is None


async def test_close_error_still_joins_the_index_worker(tmp_path, monkeypatch):
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    await store.open()
    connection = store._connection
    close = connection.close
    join = Mock(wraps=_connection_worker(connection).join)

    async def failed_close():
        await close()
        raise sqlite3.OperationalError("模拟关闭失败")

    monkeypatch.setattr(connection, "close", failed_close)
    monkeypatch.setattr(_connection_worker(connection), "join", join)
    with pytest.raises(sqlite3.OperationalError, match="关闭失败"):
        await store.close()
    assert store.is_closed
    assert not _connection_worker(connection).is_alive()
    join.assert_called_once()


@pytest.mark.parametrize("unit", ["read", "transaction"])
async def test_cancelled_unit_revokes_view_before_queue_settlement(index_store, monkeypatch, unit):
    entered = asyncio.Event()
    settlement_entered = asyncio.Event()
    release_settlement = asyncio.Event()
    views = []
    settle = index_store._settle

    async def paused_settle(connection, on_failure=None):
        settlement_entered.set()
        await release_settlement.wait()
        await settle(connection, on_failure)

    async def run_unit():
        async with getattr(index_store, unit)() as view:
            views.append(view)
            entered.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(index_store, "_settle", paused_settle)
    worker = asyncio.create_task(run_unit())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        worker.cancel()
        await asyncio.wait_for(settlement_entered.wait(), 2)
        assert index_store.lock.locked()
        with pytest.raises(RuntimeError, match="已离开存储单元"):
            await views[0].execute("SELECT 1")
        release_settlement.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 2)
    finally:
        release_settlement.set()
        await asyncio.gather(worker, return_exceptions=True)
    assert not index_store.is_quarantined
    assert not index_store._connection.in_transaction


async def test_quarantine_and_close_reuse_single_close_task_across_closing_window(
    tmp_path, monkeypatch, rag_storage_clock
):
    """隔离启动后台关闭后，store.close() 复用同一关闭任务，不与后台并发二次关闭。

    失败模式：aiosqlite worker 线程已执行完 sqlite3.Connection.close()、事件循环尚未把
    _connection 置 None 的窗口内，读 in_transaction 抛 ProgrammingError，而并发再次调用
    raw.close() 可能向已退出的 worker 投递 stop() 导致永久挂死。
    """
    store = RagStorage(tmp_path / "fictional-core.sqlite", data_root=tmp_path)
    close_calls = 0
    closing_window_reached = asyncio.Event()
    release_close_finally = asyncio.Event()
    closer = None
    try:
        await store.open()
        connection = store._connection
        assert connection is not None
        real_close = connection.close
        real_execute = connection._execute
        raw_close_fn = connection._conn.close

        async def counted_close():
            nonlocal close_calls
            close_calls += 1
            await real_close()

        async def paused_execute(fn, *args, **kwargs):
            result = await real_execute(fn, *args, **kwargs)
            if fn == raw_close_fn:
                closing_window_reached.set()
                await release_close_finally.wait()
            return result

        monkeypatch.setattr(connection, "close", counted_close)
        monkeypatch.setattr(connection, "_execute", paused_execute)

        store.quarantine("模拟收尾失败")
        close_task = store._close_task
        assert close_task is not None
        await asyncio.wait_for(closing_window_reached.wait(), timeout=5)
        assert store.is_quarantined
        assert connection._connection is not None
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            _ = connection.in_transaction

        closer = asyncio.create_task(store.close())
        await asyncio.wait_for(rag_storage_clock.close_started.get(), timeout=5)
        assert store.is_closed
        assert store._close_task is close_task
        assert not closer.done()
        assert close_calls == 1
        release_close_finally.set()
        await asyncio.wait_for(closer, timeout=5)
    finally:
        release_close_finally.set()
        if closer is not None and not closer.done():
            closer.cancel()
            await asyncio.wait_for(asyncio.gather(closer, return_exceptions=True), timeout=5)
        await asyncio.wait_for(asyncio.gather(store.close(), return_exceptions=True), timeout=5)

    assert close_calls == 1
    assert store.is_closed
    assert connection._connection is None
    assert not _connection_worker(connection).is_alive()
