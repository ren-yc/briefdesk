"""进程外索引意图清单；原子替换保留上一次完整记录，不依赖数据库提交。"""

from __future__ import annotations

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
from weakref import WeakValueDictionary

from briefdesk import paths

logger = logging.getLogger(__name__)
MAX_KEYS = 4096
# 待清理的租约身份上限：每代一条，正常路径下至多一两条；上限只防病态增长。
MAX_PENDING_DISCARDS = 8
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


class _DirectoryState:
    def __init__(self) -> None:
        self.lock = RLock()
        self.pending: list[Path] | None = None


_DIRECTORY_STATES: WeakValueDictionary[str, _DirectoryState] = WeakValueDictionary()
_PENDING_DIRECTORY_STATES: dict[str, _DirectoryState] = {}
_DIRECTORY_STATES_LOCK = RLock()


class DirectoryDurability:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        identity = self._directory_identity = os.path.normcase(os.path.realpath(directory))
        with _DIRECTORY_STATES_LOCK:
            state = _DIRECTORY_STATES.get(identity)
            if state is None:
                state = _DirectoryState()
                _DIRECTORY_STATES[identity] = state
        self._directory_state = state
        self._lock = state.lock
        # 待同步的目录项清单：None 表示同路径消费者还没算过，空列表表示已同步完成，
        # 非空表示上次同步失败、调用方下次写入时重试（已同步的层级重复同步无副作用）。
        with self._lock:
            if state.pending == []:
                state.pending = None

    @property
    def _pending_directory_sync(self) -> list[Path] | None:
        return self._directory_state.pending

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

    def _missing_directories(self) -> list[Path]:
        """自清单目录向上收集尚不存在的目录，最深一层在前；遇到已存在的目录即停。

        只按存在性推进，不按词法推到文件系统根：相对路径与符号链接数据根都能收敛，
        也只在真正新建目录的地方才碰到既有祖先。
        """
        missing: list[Path] = []
        directory = self.directory
        while not directory.is_dir():
            missing.append(directory)
            if directory.parent == directory:
                break
            directory = directory.parent
        return missing

    def _ensure_directory(self) -> None:
        with self._lock:
            try:
                if self._directory_state.pending is None:
                    # 先算再建：mkdir(parents=True) 可能建出几层之后才失败，那时目录已存在，
                    # 只按存在性重算会漏掉这些从未同步过的祖先。清单一旦算好就保留到成功为止。
                    #
                    # 新消费者接管时共享未完成链；已完成时重新同步三层应用自建目录，
                    # 目录已存在不代表目录项已持久化，否则崩溃后清单与它的父目录项仍可能一起消失。
                    # mkdir(parents=True) 可能新建数据根之上的目录，这些目录的父目录项同样要持久化，
                    # 同步范围到「第一个既有祖先」为止——它直接装着新建的目录，仍要同步父目录项；
                    # 再往上的既有祖先不参与，它们在数据根已存在时不会被打开，因此只可穿越而不可读的
                    # 上层目录不会把「索引照常可用」的安装变成全阻塞。
                    # 回归见 test_directory_chain_syncs_created_ancestors_only、
                    # test_journal_skips_unreadable_ancestor_above_data_root、test_mkdir_failure_keeps_chain_for_retry。
                    created = self._missing_directories()
                    self._directory_state.pending = list(dict.fromkeys([
                        *(directory.parent for directory in reversed(created)),
                        self.directory,
                        self.directory.parent,
                        self.directory.parent.parent,
                    ]))
                    with _DIRECTORY_STATES_LOCK:
                        _PENDING_DIRECTORY_STATES[self._directory_identity] = self._directory_state
                self.directory.mkdir(parents=True, exist_ok=True)
                for directory in self._directory_state.pending:
                    self._sync_directory(directory)
                self._directory_state.pending = []
                with _DIRECTORY_STATES_LOCK:
                    _PENDING_DIRECTORY_STATES.pop(self._directory_identity, None)
            except OSError as exc:
                raise JournalIOError(str(exc)) from exc


class RagJournal(DirectoryDurability):
    def __init__(
        self, db_path: str | os.PathLike[str],
        *, data_root: str | os.PathLike[str] | None = None,
    ) -> None:
        # 相对覆盖路径在构造时锚定为绝对路径：否则进程 chdir 之后清单会落到另一个目录，
        # 而目录项同步也会停在 `.` 上看不到数据根之上的新目录。
        super().__init__(paths.rag_index_dir(db_path, data_root=data_root))
        self.path = self.directory / "pending.json"
        # 租约清理未取得互斥锁时留待下次获取重试；文件仍在，必须保留身份以免误删接管者。
        self._pending_discards: list[tuple[Path, os.stat_result | None, int]] = []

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
    def _lease_guard(self, *, wait: bool = True) -> Iterator[None]:
        """租约协议串行化；锁文件只做互斥，不承载租约状态。

        没有互斥时，失败清理与过期抢占会交错，极端挂起后可能误删竞争者租约。wait=False 只尝试一次
        就抛 JournalIOError，让补偿路径在残留自锁上不阻塞、直接保留现场。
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
                    fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))  # type: ignore[attr-defined]
                except OSError as exc:
                    message = str(exc) if wait else f"租约互斥被占用：{exc}"
                    raise JournalIOError(message) from exc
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
                    operation = msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK  # type: ignore[attr-defined]
                    msvcrt.locking(descriptor, operation, 1)  # type: ignore[attr-defined]
                except OSError as exc:
                    message = str(exc) if wait else f"租约互斥被占用：{exc}"
                    raise JournalIOError(message) from exc
                try:
                    yield
                finally:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                raise JournalIOError("当前平台不支持租约互斥")
        finally:
            os.close(descriptor)

    @staticmethod
    def _cleanup_failed_lease(path: Path, created: os.stat_result | None, stamp: int | None = None) -> bool:
        """按归属清理失败租约；返回 False 表示清理本身出错、文件可能仍在，调用方应保留待办。"""
        # 先按年龄保留可能已被接管的过期文件；fstat 成功时还必须核对设备号与 inode。
        # 设备号与 inode 会被文件系统复用，mtime 纳秒值一起比对才能区分「本次创建」与「接管者新建」，
        # 否则补偿挂起到租约过期后，接管者的新文件可能顶着同一个 inode 被删掉。
        # fstat 失败没有身份快照，守卫内按未过期年龄清理，避免空租约阻塞重试。
        try:
            current = os.stat(path)
            if time.time() - current.st_mtime > LEASE_SECONDS:
                logger.warning("rag: 失败租约可能已过期，保留文件交由后续抢占")
                return True
            same_identity = created is None or (created.st_ino, created.st_dev) == (current.st_ino, current.st_dev)
            same_generation = stamp is None or current.st_mtime_ns == stamp
            if same_identity and same_generation:
                path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            logger.warning("rag: 失败租约清理失败", exc_info=True)
            return False

    @staticmethod
    def _same_snapshot(left: os.stat_result | None, right: os.stat_result | None) -> bool:
        if left is None or right is None:
            return left is right
        return (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino)

    def _cleanup_failed_creation(self, path: Path, created: os.stat_result | None) -> None:
        """创建失败时清理本次写的文件；清理本身失败就把身份留待后续维护重试。

        此时仍在租约守卫内，观察到的设备号、inode 与 mtime 就是本代文件；
        首次删除成功不必入队，删除失败则入队，避免残留文件被下一轮当成他人的有效租约、
        让恢复干等到租约过期。回归见 test_failed_creation_retains_identity_when_unlink_fails。
        """
        try:
            current = os.stat(path)
        except OSError:
            current = None
        # 观测用的 stat 可能是测试桩，缺 st_mtime_ns 时按无时间戳处理（只按身份与年龄判断）。
        stamp = getattr(current, "st_mtime_ns", None) if current is not None else None
        identity = created if created is not None else current
        if self._cleanup_failed_lease(path, identity, stamp):
            return
        if stamp is not None:
            self._remember_discard(path, identity, stamp)

    def _remember_discard(self, path: Path, created: os.stat_result | None, stamp: int) -> None:
        # 同一路径的不同代必须并存：按路径替换、或只按时间戳去重，都可能把仍在盘上的那一代顶掉，
        # 下一轮重试只认被留下的身份、把真正还在的文件放走。身份按设备号、inode 与时间戳整体比较。
        # 溢出时按时间戳保新弃旧：淘汰最旧一代顶多让它等过期抢占，淘汰最新一代等于白记一笔。
        # 同实例可能有其他协程/线程在写队列，入队、排序与截断都在实例锁内完成。
        with self._lock:
            if not any(
                entry[0] == path and entry[2] == stamp and self._same_snapshot(entry[1], created)
                for entry in self._pending_discards
            ):
                self._pending_discards.append((path, created, stamp))
                self._pending_discards.sort(key=lambda entry: entry[2])
                del self._pending_discards[:-MAX_PENDING_DISCARDS]

    def _discard_lease(self, path: Path, created: os.stat_result | None, stamp: int) -> None:
        # 补偿检查后若挂起至租约过期，竞争者会接管，锁外删除会误删它的新租约。
        # 退出失败可能残留自己的锁，只能非阻塞重取；重取或清理自身出错都保留文件与身份，
        # 不能让补偿路径的异常盖掉最初的失败（调用方要收到原文与原因链）。
        # 清理已经删掉文件、只是守卫退出失败时不得重新入队：下一代可能复用同一组身份，
        # 再按旧快照删除就会误删接管者。
        # 回归见 test_lease_cleanup_unlinks_under_guard、test_lease_cleanup_keeps_file_when_guard_busy、
        # test_lease_cleanup_keeps_lease_with_reused_inode、test_lease_cleanup_keeps_original_error、
        # test_pending_discard_retried_on_next_acquire、test_pending_discard_survives_cleanup_failure、
        # test_resolved_discard_is_not_requeued。
        entered = False
        cleanup_ran = False
        resolved = True
        try:
            with self._lease_guard(wait=False):
                entered = True
                resolved = self._cleanup_failed_lease(path, created, stamp)
                cleanup_ran = True
        except OSError:
            if not (cleanup_ran and resolved):
                self._remember_discard(path, created, stamp)
            if entered:
                logger.warning("rag: 租约补偿清理后守卫退出失败，文件是否残留交由后续年龄检查抢占", exc_info=True)
            else:
                logger.warning("rag: 无法取得租约互斥锁，保留文件交由后续年龄检查抢占", exc_info=True)
            return
        if not resolved:
            # 清理失败不能当成已了结：文件还在，丢掉身份就得等租约过期才能再碰它。
            self._remember_discard(path, created, stamp)

    def _retry_pending_discards(self) -> None:
        with self._lock:
            pending, self._pending_discards = self._pending_discards, []
        for path, created, stamp in pending:
            self._discard_lease(path, created, stamp)

    def acquire_lease(self) -> JournalLease | None:
        path = self.directory / "lease"
        created: os.stat_result | None = None
        lease: JournalLease | None = None
        try:
            self._ensure_directory()
            self._retry_pending_discards()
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
                    try:
                        try:
                            created = os.fstat(descriptor)
                            with os.fdopen(descriptor, "w", encoding="utf-8", closefd=False) as handle:
                                handle.write(str(os.getpid()))
                            now = time.time_ns()
                            os.utime(path, ns=(now, now))
                            stamp = path.stat().st_mtime_ns
                        finally:
                            os.close(descriptor)
                    except OSError:
                        self._cleanup_failed_creation(path, created)
                        raise
                    lease = JournalLease(path, stamp, guard=self._lease_guard)
                    break
            return lease
        except OSError as exc:
            if lease is not None:
                self._discard_lease(path, created, lease.stamp)
            raise JournalIOError(str(exc)) from exc
