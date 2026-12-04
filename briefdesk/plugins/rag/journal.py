"""进程外索引意图清单；原子替换保留上一次完整记录，不依赖数据库提交。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from briefdesk import paths

logger = logging.getLogger(__name__)
MAX_KEYS = 4096
LEASE_SECONDS = 600
Key = tuple[str, str]
PendingKey = tuple[str, str, int]


class JournalIOError(OSError):
    """清单无法安全读写；调用方不得继续无意图记录的索引写入。"""


class JournalLease:
    def __init__(
        self,
        path: Path,
        stamp: int,
        guard: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> None:
        self.path = path
        self.stamp = stamp
        self._guard = guard

    def release(self) -> None:
        try:
            # 释放也在同一互斥里：mtime 检查与删除之间若被挂起超过租约时长，
            # 竞争者会合法接管该路径，随后 unlink 会删掉它的租约。
            scope = self._guard() if self._guard is not None else nullcontext()
            with scope:
                if self.path.stat().st_mtime_ns == self.stamp:
                    self.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc


class RagJournal:
    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        identity = os.path.normcase(os.path.realpath(db_path))
        db_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        self.directory = paths.user_data_dir() / "rag" / db_key
        self.path = self.directory / "pending.json"
        self._lock = RLock()
        self._pending_directory_syncs: set[Path] = set()

    @staticmethod
    def _sync_directory(directory: Path) -> None:
        if os.name != "posix":
            # Windows 无法用普通文件描述符打开目录；这里只同步清单文件本身。
            return
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _ensure_directory(self) -> None:
        for directory in sorted(self._pending_directory_syncs, key=lambda path: (len(path.parts), str(path))):
            self._sync_directory(directory)
        self._pending_directory_syncs.clear()
        missing: list[Path] = []
        directory = self.directory
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            for directory in reversed(missing):
                self._sync_directory(directory.parent)
        except OSError:
            self._pending_directory_syncs.update(directory.parent for directory in missing)
            raise

    def _load(self) -> tuple[int, list[PendingKey]]:
        try:
            text = self.path.read_bytes()
        except FileNotFoundError:
            return 0, []
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc
        try:
            data = json.loads(text.decode("utf-8"))
            if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1:
                raise ValueError("未知清单版本")
            seq = data.get("seq")
            keys = data.get("keys")
            if type(seq) is not int or seq < 0 or not isinstance(keys, list):
                raise ValueError("清单结构无效")
            pending: list[PendingKey] = []
            seen: set[Key] = set()
            for entry in keys:
                if (
                    not isinstance(entry, list) or len(entry) != 3
                    or not all(isinstance(value, str) and value for value in entry[:2])
                    or type(entry[2]) is not int or not 0 < entry[2] <= seq
                    or (entry[0], entry[1]) in seen
                ):
                    raise ValueError("清单键无效")
                seen.add((entry[0], entry[1]))
                pending.append((entry[0], entry[1], entry[2]))
            return seq, pending
        except (ValueError, UnicodeError) as exc:
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
            try:
                os.replace(self.path, self.directory / f"pending.corrupt-{stamp}")
                self._sync_directory(self.directory)
            except OSError as io_exc:
                raise JournalIOError(str(io_exc)) from io_exc
            logger.warning("rag: 清单损坏或版本未知，已隔离，不做全量重建：%s", exc)
            return 0, []

    def read(self) -> list[PendingKey]:
        with self._lock:
            return self._load()[1]

    def _write(self, seq: int, keys: list[PendingKey]) -> None:
        temporary: str | None = None
        try:
            self._ensure_directory()
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, delete=False,
            ) as handle:
                temporary = handle.name
                json.dump({"v": 1, "seq": seq, "keys": keys}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._sync_directory(self.directory)
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc
        finally:
            if temporary is not None:
                try:
                    Path(temporary).unlink(missing_ok=True)
                except OSError:
                    logger.warning("rag: 清单临时文件清理失败", exc_info=True)

    def append(self, keys: Iterable[Key]) -> None:
        with self._lock:
            seq, pending = self._load()
            seq += 1
            seen = {(source, msg_id) for source, msg_id, _ in pending}
            for source, msg_id in keys:
                if (source, msg_id) not in seen:
                    pending.append((source, msg_id, seq))
                    seen.add((source, msg_id))
            pending.sort(key=lambda entry: entry[2])
            dropped = max(0, len(pending) - MAX_KEYS)
            if dropped:
                logger.warning("rag: 清单超限，丢弃 %d 个最新键，不做全量重建", dropped)
                pending = pending[:MAX_KEYS]
            self._write(seq, pending)
            if dropped:
                raise JournalIOError(f"清单超限（上限 {MAX_KEYS}），丢弃 {dropped} 个最新键")

    def record(self, keys: Iterable[Key]) -> None:
        self.append(keys)

    def ack(self, keys: Iterable[Key]) -> None:
        with self._lock:
            seq, pending = self._load()
            acknowledged = set(keys)
            self._write(seq, [entry for entry in pending if entry[:2] not in acknowledged])

    @contextmanager
    def _lease_guard(self) -> Iterator[None]:
        """租约协议串行化；锁文件只做互斥，不承载租约状态。

        没有互斥时，失败清理与过期抢占会交错，极端挂起后可能误删竞争者租约。
        """
        try:
            descriptor = os.open(self.directory / "lease.lock", os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc
        try:
            if os.name == "posix":
                try:
                    import fcntl
                except ImportError as exc:  # pragma: no cover - POSIX 恒有
                    raise JournalIOError(str(exc)) from exc

                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX)  # type: ignore[attr-defined]
                except OSError as exc:
                    raise JournalIOError(str(exc)) from exc
                try:
                    yield
                finally:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)  # type: ignore[attr-defined]
            elif os.name == "nt":
                try:
                    import msvcrt
                except ImportError as exc:  # pragma: no cover - Windows 恒有
                    raise JournalIOError(str(exc)) from exc

                try:
                    if os.fstat(descriptor).st_size == 0:
                        os.write(descriptor, b"\0")
                except OSError:
                    # 首个并发初始化时竞争者可能已写入首字节并持锁；这次写入
                    # 失败不代表加锁失败，继续按字节锁串行化即可。
                    pass
                os.lseek(descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
                except OSError as exc:
                    raise JournalIOError(str(exc)) from exc
                try:
                    yield
                finally:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                raise JournalIOError("当前平台不支持租约互斥")
        finally:
            os.close(descriptor)

    def acquire_lease(self) -> JournalLease | None:
        path = self.directory / "lease"
        try:
            self._ensure_directory()
            with self._lease_guard():
                for _ in range(2):
                    try:
                        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    except FileExistsError:
                        try:
                            if time.time() - path.stat().st_mtime <= LEASE_SECONDS:
                                return None
                            path.unlink()
                        except FileNotFoundError:
                            pass
                        continue
                    created = None
                    try:
                        try:
                            created = os.fstat(descriptor)
                            with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as handle:
                                handle.write(str(os.getpid()))
                            now = time.time_ns()
                            os.utime(path, ns=(now, now))
                            return JournalLease(
                            path, path.stat().st_mtime_ns, guard=self._lease_guard
                        )
                        finally:
                            os.close(descriptor)
                    except OSError:
                        # 年龄与文件身份比较作为纵深防御，保留可能过期或被替换的文件。
                        try:
                            current = os.stat(path)
                            if time.time() - current.st_mtime > LEASE_SECONDS:
                                logger.warning("rag: 失败租约可能已过期，保留文件交由后续抢占")
                            elif created is not None and (created.st_ino, created.st_dev) == (current.st_ino, current.st_dev):
                                path.unlink()
                        except FileNotFoundError:
                            pass
                        except OSError:
                            logger.warning("rag: 失败租约清理失败", exc_info=True)
                        raise
            return None
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc
