"""独立索引连接；所有写入由单元事务发布，未决队列整条隔离。"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from threading import Thread
from typing import Any, cast

import aiosqlite

from briefdesk import paths
from briefdesk.plugins.rag.db import count_status, fetch_all, fetch_one
from briefdesk.plugins.rag.journal import DirectoryDurability

SETTLEMENT_TIMEOUT = 5.0
CLOSE_TIMEOUT = 5.0
WORKER_JOIN_TIMEOUT = 1.0
logger = logging.getLogger(__name__)
INDEX_TABLES = frozenset({
    "rag_chunks", "rag_chunk_embeddings", "rag_meta", "rag_skipped", "rag_fts",
    "rag_fts_data", "rag_fts_idx", "rag_fts_content", "rag_fts_docsize", "rag_fts_config",
})
_SQL_VIEW: ContextVar[object | None] = ContextVar("rag_sql_view", default=None)


class _GuardedCursor:
    def __init__(self, view: _GuardedConnection, cursor: aiosqlite.Cursor) -> None:
        self._view = view
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        self._view.require_active()
        return self._cursor.rowcount

    async def fetchone(self) -> aiosqlite.Row | None:
        self._view.require_active()
        row = await self._cursor.fetchone()
        self._view.require_active()
        return row

    async def fetchall(self) -> list[aiosqlite.Row]:
        self._view.require_active()
        rows = await self._cursor.fetchall()
        self._view.require_active()
        return list(rows)

    async def close(self) -> None:
        await self._cursor.close()


class _GuardedConnection:
    def __init__(
        self, storage: RagStorage, connection: aiosqlite.Connection, *, writable: bool,
    ) -> None:
        self._storage = storage
        self._connection = connection
        self._writable = writable
        self.active = True

    def require_active(self) -> None:
        self._storage.require_usable()
        if not self.active:
            raise RuntimeError("索引连接视图已离开存储单元")

    def _check(self, sql: str) -> None:
        self.require_active()
        if not self._writable and not sql.lstrip().upper().startswith(("SELECT ", "PRAGMA TABLE_INFO(")):
            raise RuntimeError("索引写入必须在单元事务内执行")

    def _execute_guarded(self, execute: Callable[..., Any], *arguments: Any, **keywords: Any) -> Any:
        denied = False

        def authorize(action: int, *arguments: object) -> int:
            nonlocal denied
            if action in {sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}:
                denied = True
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection = self._connection._conn
        connection.set_authorizer(authorize)
        try:
            return execute(*arguments, **keywords)
        except sqlite3.DatabaseError as failure:
            if denied:
                raise RuntimeError("索引事务终态只能由存储对象管理") from failure
            raise
        finally:
            connection.set_authorizer(None)

    async def execute(self, sql: str, parameters: object = ()) -> aiosqlite.Cursor:
        self._check(sql)
        token = _SQL_VIEW.set(self)
        try:
            cursor = await self._connection.execute(sql, parameters)
        finally:
            _SQL_VIEW.reset(token)
        self.require_active()
        return cast(aiosqlite.Cursor, _GuardedCursor(self, cursor))

    async def executemany(self, sql: str, parameters: object) -> aiosqlite.Cursor:
        self._check(sql)
        token = _SQL_VIEW.set(self)
        try:
            cursor = await self._connection.executemany(sql, parameters)
        finally:
            _SQL_VIEW.reset(token)
        self.require_active()
        return cast(aiosqlite.Cursor, _GuardedCursor(self, cursor))


class RagStorage:
    def __init__(
        self, core_db_path: str | os.PathLike[str],
        *, data_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self.directory = paths.rag_index_dir(core_db_path, data_root=data_root)
        self.path = self.directory / "index.sqlite"
        self._directory_durability = DirectoryDurability(self.directory)
        self.lock = asyncio.Lock()
        self._connection: aiosqlite.Connection | None = None
        self._connect_task: asyncio.Task[aiosqlite.Connection] | None = None
        self._closed = False
        self._quarantined = False
        self._has_schema = False
        self.reason = ""
        self._close_task: asyncio.Task[None] | None = None
        self._snapshot: dict[str, object] = {
            "rag_chunks": 0, "rag_chunk_embeddings": 0, "fts_tokenizer": "",
        }

    @property
    def is_quarantined(self) -> bool:
        return self._quarantined

    @property
    def is_closed(self) -> bool:
        return self._closed

    @property
    def status_snapshot(self) -> dict[str, object]:
        return dict(self._snapshot)

    def generation(self) -> str | None:
        """核心世代绑定的接缝；当前不声明任何世代兼容性。"""
        return None

    async def publish(self, generation: str) -> None:
        """暂存索引校验与发布的接缝；尚未实现，不能假装发布成功。"""
        raise NotImplementedError("索引迁移发布协议尚未实现")

    def require_usable(self) -> None:
        if self._quarantined:
            raise RuntimeError(f"RAG 索引连接已隔离：{self.reason}；请重启应用")
        if self._closed:
            raise RuntimeError("RAG 索引存储已关闭，拒绝重建连接")

    async def _open_locked(self) -> aiosqlite.Connection:
        self.require_usable()
        if self._connection is None:
            await asyncio.to_thread(self._directory_durability._ensure_directory)
            self.require_usable()
            connection = aiosqlite.connect(self.path, isolation_level=None)
            self._connection = connection

            async def initialize() -> aiosqlite.Connection:
                return await connection

            self._connect_task = asyncio.create_task(initialize(), name="rag-index-connect")
            try:
                await asyncio.shield(self._connect_task)
                self.require_usable()
                execute = connection._execute

                async def guarded_execute(function: Callable[..., Any], *arguments: Any, **keywords: Any) -> Any:
                    view = _SQL_VIEW.get()
                    if isinstance(view, _GuardedConnection) and arguments and isinstance(arguments[0], str):
                        return await execute(view._execute_guarded, function, *arguments, **keywords)
                    return await execute(function, *arguments, **keywords)

                cast(Any, connection)._execute = guarded_execute
                connection.row_factory = aiosqlite.Row
                await self._validate_schema(connection)
                for pragma in ("journal_mode=WAL", "synchronous=NORMAL", "busy_timeout=5000"):
                    self.require_usable()
                    cursor = await connection.execute("PRAGMA " + pragma)
                    await cursor.close()
            except BaseException:
                self.quarantine("索引连接初始化未完成")
                raise
        return self._connection

    async def open(self) -> None:
        async with self.read():
            pass

    @asynccontextmanager
    async def read(self) -> AsyncIterator[aiosqlite.Connection]:
        self.require_usable()
        async with self.lock:
            connection = await self._open_locked()
            view = _GuardedConnection(self, connection, writable=False)
            try:
                yield cast(aiosqlite.Connection, view)
            except BaseException:
                view.active = False
                await self._settle(connection)
                raise
            finally:
                view.active = False

    async def _validate_schema(self, connection: aiosqlite.Connection) -> None:
        tables = await fetch_all(connection, "SELECT name FROM sqlite_schema WHERE type='table'")
        if any(row["name"] not in INDEX_TABLES and not row["name"].startswith("sqlite_")
               for row in tables):
            raise RuntimeError("索引文件含非 RAG 表，拒绝改写或加载")

    async def _settle(
        self, connection: aiosqlite.Connection,
        on_failure: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> None:
        async def drain() -> None:
            await fetch_one(connection, "SELECT 1")
            if connection.in_transaction:
                await connection.rollback()
            if connection.in_transaction:
                raise RuntimeError("索引事务回滚后仍打开")
            if self._has_schema:
                snapshot = await count_status(connection)
                self._snapshot = snapshot
            if on_failure is not None:
                view = _GuardedConnection(self, connection, writable=False)
                try:
                    await on_failure(cast(aiosqlite.Connection, view))
                finally:
                    view.active = False

        tasks: set[asyncio.Task[None]] = set()
        task = asyncio.create_task(drain(), name="rag-index-settle")
        tasks.add(task)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SETTLEMENT_TIMEOUT
        settlement_deadline = deadline - SETTLEMENT_TIMEOUT / 5
        cancellation_retries = 0
        confirmed = False
        try:
            while True:
                try:
                    finished, _ = await asyncio.wait(
                        {task}, timeout=max(0.0, settlement_deadline - loop.time()),
                    )
                    if not finished:
                        self.reason = "索引事务收尾超过截止时间"
                        break
                    if task.cancelled():
                        raise asyncio.CancelledError
                    confirmed = task.exception() is None
                    break
                except asyncio.CancelledError:
                    cancellation_retries += 1
                    if cancellation_retries > 3:
                        self.reason = "索引事务收尾取消重试耗尽"
                        break
                    if loop.time() >= settlement_deadline:
                        self.reason = "索引事务收尾超过截止时间"
                        break
                    if task.cancelled():
                        task = asyncio.create_task(drain(), name="rag-index-settle")
                        tasks.add(task)
        finally:
            if not confirmed:
                self.quarantine(self.reason or "索引队列或事务终态未确认")
                error = None if task.cancelled() or not task.done() else task.exception()
                logger.error("rag: 坏向量清理事务收尾失败：%s；请重启应用", self.reason, exc_info=error)
                for pending in tasks:
                    if not pending.done():
                        pending.cancel()
                while any(not pending.done() for pending in tasks) and loop.time() < deadline:
                    try:
                        await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
                        break
                    except asyncio.CancelledError:
                        continue
            for pending in tasks:
                pending.add_done_callback(self._observe_task)

    @staticmethod
    def _observe_task(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    @asynccontextmanager
    async def transaction(
        self, *, on_failure: Callable[[aiosqlite.Connection], Awaitable[None]] | None = None,
    ) -> AsyncIterator[aiosqlite.Connection]:
        self.require_usable()
        async with self.lock:
            connection = await self._open_locked()
            view = _GuardedConnection(self, connection, writable=True)
            try:
                cursor = await connection.execute("BEGIN")
                await cursor.close()
                yield cast(aiosqlite.Connection, view)
                view.active = False
                await self._validate_schema(connection)
                snapshot = await count_status(connection)
                self.require_usable()
                await connection.commit()
                self._snapshot = snapshot
                self._has_schema = True
            except BaseException:
                view.active = False
                await self._settle(connection, on_failure)
                raise
            finally:
                view.active = False

    def _start_close(self) -> None:
        if self._connection is not None and self._close_task is None:
            self._close_task = asyncio.create_task(
                self._close_connection(), name="rag-index-close",
            )
            self._close_task.add_done_callback(self._observe_task)

    async def _close_connection(self) -> None:
        if self._connection is None:
            return
        try:
            if self._connect_task is not None:
                try:
                    await asyncio.shield(self._connect_task)
                except Exception:
                    logger.exception("rag: 初始化失败后回收索引连接")
            await self._connection.close()
        finally:
            worker = getattr(self._connection, "_thread", self._connection)
            if isinstance(worker, Thread) and worker.ident is not None:
                await asyncio.to_thread(worker.join, WORKER_JOIN_TIMEOUT)
                if worker.is_alive():
                    reason = "索引 worker 未能回收：真实 join 等待超时"
                    self.quarantine(reason)
                    logger.error("rag: %s，连接已隔离", reason)
                    raise RuntimeError(f"{reason}，连接已隔离")

    def quarantine(self, reason: str) -> None:
        if not self._quarantined:
            self.reason = reason
        self._quarantined = True
        self._start_close()

    async def close(self) -> None:
        self._closed = True
        if self._close_task is None:
            async def close_locked() -> None:
                async with self.lock:
                    await self._close_connection()

            self._close_task = asyncio.create_task(close_locked(), name="rag-index-close")
            self._close_task.add_done_callback(self._observe_task)
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await asyncio.shield(self._close_task)
        except TimeoutError as failure:
            self.quarantine("索引 worker 关闭超时")
            raise RuntimeError("索引 worker 关闭超时，连接已隔离") from failure
