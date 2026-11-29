"""进程外索引意图清单；原子替换保留上一次完整记录，不依赖数据库提交。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Iterable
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
    def __init__(self, path: Path, stamp: int) -> None:
        self.path = path
        self.stamp = stamp

    def release(self) -> None:
        try:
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
            self.directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory, delete=False,
            ) as handle:
                temporary = handle.name
                json.dump({"v": 1, "seq": seq, "keys": keys}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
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
            if len(pending) > MAX_KEYS:
                logger.warning("rag: 清单超限，丢弃 %d 个最新键，不做全量重建", len(pending) - MAX_KEYS)
                pending = pending[:MAX_KEYS]
            self._write(seq, pending)

    def record(self, keys: Iterable[Key]) -> None:
        self.append(keys)

    def ack(self, keys: Iterable[Key]) -> None:
        with self._lock:
            seq, pending = self._load()
            acknowledged = set(keys)
            self._write(seq, [entry for entry in pending if entry[:2] not in acknowledged])

    def acquire_lease(self) -> JournalLease | None:
        path = self.directory / "lease"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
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
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(str(os.getpid()))
                now = time.time_ns()
                os.utime(path, ns=(now, now))
                return JournalLease(path, path.stat().st_mtime_ns)
            return None
        except OSError as exc:
            raise JournalIOError(str(exc)) from exc
