"""索引清单的落盘、隔离与恢复租约协议。"""

import errno
import hashlib
import json
import logging
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread, local
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from briefdesk.plugins.rag import journal as journal_module
from briefdesk.plugins.rag.journal import JournalIOError, JournalLease, RagJournal


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "data"))
    return RagJournal(tmp_path / "database.sqlite")


@pytest.fixture
def directory_fsyncs(monkeypatch):
    synced = []
    descriptors = {}
    real_open, real_fsync, real_close = os.open, os.fsync, os.close
    proxy = SimpleNamespace(**vars(os))
    proxy.name = "posix"

    def open_directory(path, flags, *args, **kwargs):
        if flags == os.O_RDONLY and Path(path).is_dir():
            descriptor = 1000000 + len(descriptors)
            descriptors[descriptor] = Path(path)
            return descriptor
        return real_open(path, flags, *args, **kwargs)

    def fsync(descriptor):
        if descriptor in descriptors:
            synced.append(descriptors[descriptor])
        else:
            real_fsync(descriptor)

    def close(descriptor):
        if descriptor not in descriptors:
            real_close(descriptor)

    proxy.open, proxy.fsync, proxy.close = open_directory, fsync, close
    monkeypatch.setattr(journal_module, "os", proxy)
    return synced


def test_atomic_write_and_roundtrip(journal, tmp_path):
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            real_fsync(descriptor)
            events.append("directory-fsync")
            return
        assert os.fstat(descriptor).st_size > 0
        real_fsync(descriptor)
        events.append("fsync")

    def replace(source, destination):
        assert Path(source).parent == journal.directory
        assert json.loads(Path(source).read_text(encoding="utf-8"))["keys"]
        events.append("replace")
        real_replace(source, destination)

    with patch.object(journal_module.os, "fsync", fsync), patch.object(journal_module.os, "replace", replace):
        journal.append([("source-a", "虚构消息"), ("source-a", "虚构消息")])
        journal.append([("source-a", "虚构消息"), ("source-b", "second")])
    assert [event for event in events if event != "directory-fsync"] == ["fsync", "replace", "fsync", "replace"]
    if os.name == "posix":
        assert events[-1] == "directory-fsync"
    assert RagJournal(tmp_path / "database.sqlite").read() == [
        ("source-a", "虚构消息", 1), ("source-b", "second", 2),
    ]
    identity = os.path.normcase(os.path.realpath(tmp_path / "database.sqlite"))
    assert journal.directory == tmp_path / "data" / "rag" / hashlib.sha256(identity.encode()).hexdigest()[:16]
    assert list(journal.directory.iterdir()) == [journal.path]


def test_ack_keeps_empty_manifest(journal, tmp_path):
    journal.record([("source", "first"), ("source", "second")])
    journal.ack([("source", "first"), ("source", "unknown")])
    assert journal.read() == [("source", "second", 1)]
    restarted = RagJournal(tmp_path / "database.sqlite")
    assert restarted.read() == [("source", "second", 1)]
    restarted.ack([("source", "second")])
    assert journal.read() == []
    assert journal.path.is_file()
    assert json.loads(journal.path.read_text(encoding="utf-8")) == {"v": 1, "seq": 1, "keys": []}


def test_limit_keeps_oldest_and_warns(journal, caplog):
    journal.append([("source", "oldest")])
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError, match="超限.*丢弃 3"):
        journal.record([("source", f"new-{index}") for index in range(journal_module.MAX_KEYS + 2)])
    assert len(journal.read()) == journal_module.MAX_KEYS
    assert journal.read()[0] == ("source", "oldest", 1)
    assert journal.read()[-1][1] == f"new-{journal_module.MAX_KEYS - 2}"
    assert "丢弃 3" in caplog.text


@pytest.mark.parametrize("payload", [b"not-json", b"\xff", b'{"v":1,"seq":true,"keys":[]}'])
def test_corrupt_manifest_is_quarantined(journal, caplog, payload):
    journal.directory.mkdir(parents=True)
    journal.path.write_bytes(payload)
    with caplog.at_level(logging.WARNING):
        assert journal.read() == []
    quarantined = list(journal.directory.glob("pending.corrupt-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_bytes() == payload
    assert not journal.path.exists()
    assert "已隔离" in caplog.text
    assert journal.read() == []


def test_unknown_version_is_quarantined(journal, caplog):
    journal.directory.mkdir(parents=True)
    payload = '{"v":99,"seq":1,"keys":[["source","opaque",1]]}'
    journal.path.write_text(payload, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert journal.read() == []
    assert next(journal.directory.glob("pending.corrupt-*")).read_text(encoding="utf-8") == payload
    assert "未知" in caplog.text


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_write_failure_preserves_previous_manifest(journal, operation):
    journal.append([("source", "old")])
    before = journal.path.read_bytes()
    with (
        patch.object(journal_module.os, operation, side_effect=OSError("虚构磁盘故障")),
        pytest.raises(JournalIOError, match="虚构磁盘故障"),
    ):
        journal.append([("source", "new")])
    assert journal.path.read_bytes() == before
    assert list(journal.directory.iterdir()) == [journal.path]


def test_lease_competition_and_stale_takeover(journal, tmp_path, monkeypatch):
    clock = SimpleNamespace(now_ns=2_000_000_000_000_000_000)
    monkeypatch.setattr(journal_module, "time", SimpleNamespace(
        time=lambda: clock.now_ns / 1_000_000_000,
        time_ns=lambda: clock.now_ns,
    ))
    other = RagJournal(tmp_path / "database.sqlite")
    first = journal.acquire_lease()
    assert first is not None
    assert first.path.read_text(encoding="utf-8") == str(os.getpid())
    assert other.acquire_lease() is None
    clock.now_ns = first.stamp + journal_module.LEASE_SECONDS * 1_000_000_000
    assert other.acquire_lease() is None
    clock.now_ns += 1_000_000_000
    replacement = other.acquire_lease()
    assert replacement is not None
    assert replacement.stamp != first.stamp
    assert replacement.path.stat().st_mtime_ns == replacement.stamp
    first.release()
    assert replacement.path.exists()
    replacement.release()
    assert not replacement.path.exists()
    final = journal.acquire_lease()
    assert final is not None
    final.release()


@pytest.mark.parametrize("replacement", [False, True])
def test_lease_cleanup_when_guard_exit_fails(journal, monkeypatch, replacement):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard = journal._lease_guard
    waits = []

    @contextmanager
    def failing_guard(*, wait=True):
        waits.append(wait)
        with real_guard(wait=wait):
            yield
        if len(waits) != 1:
            return
        assert lease_path.read_text(encoding="utf-8") == str(os.getpid())
        if replacement:
            competitor = journal.directory / "competitor-lease"
            competitor.write_text("fictional competitor", encoding="utf-8")
            owned, current = lease_path.stat(), competitor.stat()
            assert (owned.st_ino, owned.st_dev) != (current.st_ino, current.st_dev)
            os.replace(competitor, lease_path)
        raise OSError("虚构租约守卫退出失败")

    with monkeypatch.context() as scoped:
        scoped.setattr(journal, "_lease_guard", failing_guard)
        with pytest.raises(JournalIOError, match="虚构租约守卫退出失败"):
            journal.acquire_lease()
    assert waits == [True, False]
    if replacement:
        assert lease_path.read_text(encoding="utf-8") == "fictional competitor"
    else:
        assert not lease_path.exists()
        lease = journal.acquire_lease()
        assert lease is not None
        lease.release()


def test_lease_cleanup_unlinks_under_guard(journal, monkeypatch):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard, real_unlink = journal._lease_guard, Path.unlink
    waits, unlinked = [], []

    @contextmanager
    def failing_guard(*, wait=True):
        waits.append(wait)
        with real_guard(wait=wait):
            yield
        if wait:
            raise OSError("虚构租约守卫退出失败")

    def guarded_unlink(path, *args, **kwargs):
        if path == lease_path:
            _assert_lease_guard_held(journal)
            unlinked.append(path)
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(journal, "_lease_guard", failing_guard)
        scoped.setattr(Path, "unlink", guarded_unlink)
        with pytest.raises(JournalIOError, match="虚构租约守卫退出失败"):
            journal.acquire_lease()
    assert waits == [True, False]
    assert unlinked == [lease_path]
    assert not lease_path.exists()


def test_lease_cleanup_keeps_file_when_guard_busy(journal, monkeypatch, caplog):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard = journal._lease_guard
    failure = OSError("虚构租约守卫退出失败")
    waits = []

    @contextmanager
    def busy_guard(*, wait=True):
        waits.append(wait)
        if not wait:
            raise JournalIOError("lease mutex is busy")
        with real_guard():
            yield
        raise failure

    monkeypatch.setattr(journal, "_lease_guard", busy_guard)
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    assert raised.value.__cause__ is failure
    assert str(raised.value) == str(failure)
    assert waits == [True, False]
    assert lease_path.is_file()
    assert lease_path.read_text(encoding="utf-8") == str(os.getpid())
    assert "保留文件交由后续年龄检查抢占" in caplog.text


def test_pending_discard_retried_on_next_acquire(journal, monkeypatch, caplog):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard, real_unlink = journal._lease_guard, Path.unlink
    failure = OSError("虚构租约守卫退出失败")
    waits, unlinked = [], []

    @contextmanager
    def flaky_guard(*, wait=True):
        waits.append(wait)
        if len(waits) == 2:
            assert wait is False
            raise OSError("虚构补偿互斥锁忙")
        with real_guard(wait=wait):
            yield
        if len(waits) == 1:
            raise failure

    def guarded_unlink(path, *args, **kwargs):
        if path == lease_path:
            _assert_lease_guard_held(journal)
            unlinked.append(path)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(journal, "_lease_guard", flaky_guard)
    monkeypatch.setattr(Path, "unlink", guarded_unlink)
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    assert raised.value.__cause__ is failure
    assert lease_path.is_file()
    assert unlinked == []
    assert len(journal._pending_discards) == 1
    pending_path, created, stamp = journal._pending_discards[0]
    current = lease_path.stat()
    assert pending_path == lease_path
    assert created is not None
    assert (created.st_dev, created.st_ino) == (current.st_dev, current.st_ino)
    assert stamp == current.st_mtime_ns

    lease = journal.acquire_lease()
    assert lease is not None
    assert waits == [True, False, False, True]
    assert unlinked == [lease_path]
    assert lease_path.read_text(encoding="utf-8") == str(os.getpid())
    assert journal._pending_discards == []
    assert sum("无法取得租约互斥锁" in record.getMessage() for record in caplog.records) == 1
    lease.release()


def test_pending_discard_survives_cleanup_failure(journal, monkeypatch):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard, real_unlink = journal._lease_guard, Path.unlink
    failure = OSError("虚构租约守卫退出失败")
    guard_calls, unlink_failed = [], []

    @contextmanager
    def flaky_guard(*, wait=True):
        guard_calls.append(wait)
        if len(guard_calls) == 2:
            raise OSError("虚构补偿互斥锁忙")
        with real_guard(wait=wait):
            yield
        if len(guard_calls) == 1:
            raise failure

    def failing_unlink(path, *args, **kwargs):
        if path == lease_path and not unlink_failed:
            unlink_failed.append(path)
            raise PermissionError("虚构删除失败")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(journal, "_lease_guard", flaky_guard)
    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    assert raised.value.__cause__ is failure
    assert len(journal._pending_discards) == 1

    # 重试进入锁内但删除失败：文件还在，身份必须继续保留，不能当成已了结。
    assert journal.acquire_lease() is None
    assert lease_path.is_file()
    assert len(journal._pending_discards) == 1

    lease = journal.acquire_lease()
    assert lease is not None
    assert journal._pending_discards == []
    lease.release()


def test_pending_discard_keeps_distinct_generations(journal):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    base = time.time_ns()
    lease_path.write_text("old", encoding="utf-8")
    os.utime(lease_path, ns=(base, base))
    old = lease_path.stat()
    lease_path.unlink()
    lease_path.write_text("new", encoding="utf-8")
    os.utime(lease_path, ns=(base + 1_000_000_000, base + 1_000_000_000))
    newer = lease_path.stat()
    assert old.st_mtime_ns != newer.st_mtime_ns

    journal._remember_discard(lease_path, old, old.st_mtime_ns)
    journal._remember_discard(lease_path, newer, newer.st_mtime_ns)
    # 旧代后到也不能顶掉新代：两份身份都要留着，否则新代的文件没人认领。
    journal._remember_discard(lease_path, old, old.st_mtime_ns)
    assert len(journal._pending_discards) == 2
    assert any(entry[2] == newer.st_mtime_ns for entry in journal._pending_discards)

    journal._retry_pending_discards()
    assert not lease_path.exists()
    assert journal._pending_discards == []


def test_pending_discard_distinguishes_same_stamp(journal):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    other = journal.directory / "competitor-lease"
    stamp = time.time_ns()
    lease_path.write_text("current", encoding="utf-8")
    other.write_text("older", encoding="utf-8")
    os.utime(lease_path, ns=(stamp, stamp))
    os.utime(other, ns=(stamp, stamp))
    current, older = lease_path.stat(), other.stat()
    assert (older.st_dev, older.st_ino) != (current.st_dev, current.st_ino)

    journal._remember_discard(lease_path, current, stamp)
    journal._remember_discard(lease_path, older, stamp)
    # 同时间戳但 inode 不同就是两代：只按时间戳去重会把当前代挤掉。
    assert len(journal._pending_discards) == 2

    journal._retry_pending_discards()
    assert not lease_path.exists()
    assert journal._pending_discards == []


def test_pending_discard_overflow_keeps_newest(journal):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    lease_path.write_text("current", encoding="utf-8")
    base = time.time_ns()
    stamps = [base + offset * 1_000_000_000 for offset in range(journal_module.MAX_PENDING_DISCARDS + 1)]
    # 当前代先到，更旧的代后来：按到达顺序截断会把它挤出队列。
    for nano in [stamps[-1], *stamps[:-1]]:
        os.utime(lease_path, ns=(nano, nano))
        journal._remember_discard(lease_path, lease_path.stat(), nano)

    kept = [entry[2] for entry in journal._pending_discards]
    assert len(kept) == journal_module.MAX_PENDING_DISCARDS
    assert stamps[-1] in kept
    assert stamps[0] not in kept


def test_failed_creation_retains_identity_when_unlink_fails(journal, monkeypatch):
    lease_path = journal.directory / "lease"
    real_unlink = Path.unlink
    failed = []

    def failing_unlink(path, *args, **kwargs):
        if path == lease_path and not failed:
            failed.append(path)
            raise PermissionError("虚构删除失败")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with (
        patch.object(journal_module.os, "utime", side_effect=OSError("虚构租约写失败")),
        pytest.raises(JournalIOError, match="虚构租约写失败"),
    ):
        journal.acquire_lease()
    # 创建失败要清理的文件没删掉：身份必须留住，否则下一轮会把它当成他人的有效租约。
    assert lease_path.is_file()
    assert len(journal._pending_discards) == 1

    lease = journal.acquire_lease()
    assert lease is not None
    assert journal._pending_discards == []
    lease.release()


def test_resolved_discard_is_not_requeued(journal, monkeypatch):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard = journal._lease_guard
    failure = OSError("虚构租约守卫退出失败")
    calls = []

    @contextmanager
    def flaky_guard(*, wait=True):
        calls.append(wait)
        with real_guard(wait=wait):
            yield
        if len(calls) == 1:
            raise failure
        # 补偿已经删掉文件，只是退出守卫时出错：不得把已了结的身份重新入队。
        raise OSError("虚构补偿守卫退出失败")

    monkeypatch.setattr(journal, "_lease_guard", flaky_guard)
    with pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    assert raised.value.__cause__ is failure
    assert calls == [True, False]
    assert not lease_path.exists()
    assert journal._pending_discards == []


def test_lease_cleanup_keeps_lease_with_reused_inode(journal):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    lease_path.write_text("fictional owner", encoding="utf-8")
    created = lease_path.stat()
    stamp = created.st_mtime_ns

    newer = stamp + 10_000_000_000
    os.utime(lease_path, ns=(newer, newer))
    assert lease_path.stat().st_mtime_ns != stamp
    journal._cleanup_failed_lease(lease_path, created, stamp)
    # 接管者的新文件可能复用同一个 inode：时间戳不同就不是本代文件，必须保留。
    assert lease_path.is_file()
    assert lease_path.read_text(encoding="utf-8") == "fictional owner"

    journal._cleanup_failed_lease(lease_path, created, lease_path.stat().st_mtime_ns)
    assert not lease_path.exists()


def test_lease_cleanup_keeps_original_error(journal, monkeypatch, caplog):
    from contextlib import contextmanager

    lease_path = journal.directory / "lease"
    real_guard = journal._lease_guard
    failure = OSError("虚构租约守卫退出失败")
    waits = []

    @contextmanager
    def broken_guard(*, wait=True):
        waits.append(wait)
        if not wait:
            raise OSError("虚构补偿加锁失败")
        with real_guard():
            yield
        raise failure

    monkeypatch.setattr(journal, "_lease_guard", broken_guard)
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    # 补偿自身出错（重取或清理失败）不得盖掉最初的失败：调用方要拿到原文与原因链。
    assert raised.value.__cause__ is failure
    assert str(raised.value) == str(failure)
    assert waits == [True, False]
    assert lease_path.is_file()
    assert "保留文件交由后续年龄检查抢占" in caplog.text


def test_lease_cleanup_warns_when_compensation_exit_fails(journal, monkeypatch, caplog):
    from contextlib import contextmanager

    real_guard = journal._lease_guard
    failure = OSError("虚构租约守卫退出失败")
    waits = []

    @contextmanager
    def flaky_guard(*, wait=True):
        waits.append(wait)
        with real_guard(wait=wait):
            yield
        if wait:
            raise failure
        raise OSError("虚构补偿守卫退出失败")

    monkeypatch.setattr(journal, "_lease_guard", flaky_guard)
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError) as raised:
        journal.acquire_lease()
    # 补偿已经删完文件、只是退出守卫时出错：不能记成「没拿到锁、文件还留着」。
    assert raised.value.__cause__ is failure
    assert waits == [True, False]
    assert "租约补偿清理后守卫退出失败" in caplog.text
    assert not (journal.directory / "lease").exists()


def test_lease_release_uses_guard(journal, monkeypatch):
    """释放也走互斥：mtime 检查与删除之间的挂起不能误删竞争者租约。"""
    from contextlib import contextmanager

    lease = journal.acquire_lease()
    assert lease is not None
    assert lease._guard is not None
    events: list[str] = []
    inside = {"active": False}
    real_guard = journal._lease_guard

    @contextmanager
    def recording_guard():
        events.append("enter")
        inside["active"] = True
        try:
            with real_guard():
                yield
        finally:
            inside["active"] = False
        events.append("exit")

    real_unlink = Path.unlink
    unlink_inside: list[bool] = []

    def tracking_unlink(self, *args, **kwargs):
        unlink_inside.append(inside["active"])
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", tracking_unlink)
    lease._guard = recording_guard
    lease.release()
    assert events == ["enter", "exit"]
    assert unlink_inside == [True]
    assert not lease.path.exists()


def test_lease_release_is_idempotent(journal):
    """文件已被清掉时重复释放静默返回，不把补释放路径卡成失败。"""
    lease = journal.acquire_lease()
    assert lease is not None
    lease.release()
    lease.release()
    assert not lease.path.exists()


def test_lease_guard_does_not_wrap_body_errors(journal):
    """守卫只转换自己的加锁失败，正文异常原样上抛。"""
    journal._ensure_directory()
    with pytest.raises(FileNotFoundError), journal._lease_guard():
        raise FileNotFoundError("synthetic missing lease")


def test_lease_guard_nonblocking_busy(journal):
    journal._ensure_directory()
    with journal._lease_guard():
        with (
            pytest.raises(JournalIOError, match="租约互斥被占用") as raised,
            journal._lease_guard(wait=False),
        ):
            pytest.fail("非阻塞守卫不得取得已持有的互斥锁")
        assert isinstance(raised.value.__cause__, OSError)
    with journal._lease_guard(wait=False):
        pass


@pytest.mark.skipif(os.name != "nt", reason="字节锁初始化只在 Windows 分支执行")
def test_lease_guard_tolerates_concurrent_byte_init(journal, monkeypatch):
    """首个并发初始化时写入首字节可能被竞争者的锁挡住，不应升级为恢复失败。"""
    state = {"failed": False}
    real_write = os.write

    def flaky_write(descriptor, data):
        if not state["failed"]:
            state["failed"] = True
            raise OSError(13, "synthetic access denied")
        return real_write(descriptor, data)

    monkeypatch.setattr(os, "write", flaky_write)
    journal._ensure_directory()
    with journal._lease_guard():
        pass
    assert state["failed"]


def _assert_lease_guard_held(journal):
    # 第二线程调度缓慢也会让等待超时；直接探测锁占用才能防止互斥断言空过。
    # 回归见 test_lease_guard_serializes_takeover、test_lease_guard_released_on_error。
    descriptor = os.open(journal.directory / "lease.lock", os.O_RDWR)
    try:
        with pytest.raises(OSError) as failure:
            if os.name == "posix":
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        assert failure.value.errno in (errno.EACCES, errno.EAGAIN)
    finally:
        os.close(descriptor)


def _lease_handoff(journal, other, monkeypatch):
    """真实非阻塞锁确认竞争，事件确认解锁，不等待内核重试间隔。"""
    released, blocked = Event(), Event()
    first_guard, second_guard = journal._lease_guard, other._lease_guard

    @contextmanager
    def releasing_guard(*, wait=True):
        try:
            with first_guard(wait=wait):
                yield
        finally:
            if wait:
                released.set()

    @contextmanager
    def competing_guard(*, wait=True):
        if wait and not released.is_set():
            with (
                pytest.raises(JournalIOError, match="租约互斥被占用"),
                second_guard(wait=False),
            ):
                pass
            blocked.set()
            assert released.wait(10)
        with second_guard(wait=False):
            yield

    monkeypatch.setattr(journal, "_lease_guard", releasing_guard)
    monkeypatch.setattr(other, "_lease_guard", competing_guard)
    return blocked


def test_lease_guard_serializes_takeover(journal, tmp_path, monkeypatch):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    lease_path.write_text("fictional previous owner", encoding="utf-8")
    stale = time.time() - journal_module.LEASE_SECONDS - 1
    os.utime(lease_path, (stale, stale))
    other = RagJournal(tmp_path / "database.sqlite")
    contention = _lease_handoff(journal, other, monkeypatch)
    owner = local()
    expired_checked, resume_first, second_started, second_entered = (Event() for _ in range(4))
    results = {}
    real_open, real_unlink = os.open, Path.unlink
    proxy = SimpleNamespace(**vars(os))
    proxy.getpid = lambda: owner.pid

    def open_lease(path, *args, **kwargs):
        if getattr(owner, "pid", None) == 202:
            if Path(path) == journal.directory / "lease.lock":
                second_started.set()
            elif Path(path) == lease_path:
                second_entered.set()
        return real_open(path, *args, **kwargs)

    def unlink(path, *args, **kwargs):
        if path == lease_path and getattr(owner, "pid", None) == 101:
            expired_checked.set()
            assert resume_first.wait(10)
        return real_unlink(path, *args, **kwargs)

    def acquire(candidate, pid):
        owner.pid = pid
        try:
            results[pid] = candidate.acquire_lease()
        except (OSError, AssertionError) as exc:
            results[pid] = exc

    proxy.open = open_lease
    monkeypatch.setattr(journal_module, "os", proxy)
    monkeypatch.setattr(Path, "unlink", unlink)
    first = Thread(target=acquire, args=(journal, 101), daemon=True)
    second = Thread(target=acquire, args=(other, 202), daemon=True)
    first.start()
    try:
        assert expired_checked.wait(10)
        second.start()
        assert second_started.wait(10)
        _assert_lease_guard_held(journal)
        assert contention.wait(10)
        assert not second_entered.is_set()
    finally:
        resume_first.set()
        for worker in (first, second):
            if worker.ident is not None:
                worker.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert sum(isinstance(result, JournalLease) for result in results.values()) == 1
    assert list(results.values()).count(None) == 1
    winner = results[101]
    assert isinstance(winner, JournalLease)
    assert winner.path == lease_path and winner.path.is_file()
    assert winner.path.read_text(encoding="utf-8") == "101"
    assert winner.stamp == lease_path.stat().st_mtime_ns
    winner.release()


def test_lease_guard_released_on_error(journal, tmp_path, monkeypatch):
    journal._ensure_directory()
    lease_path = journal.directory / "lease"
    other = RagJournal(tmp_path / "database.sqlite")
    contention = _lease_handoff(journal, other, monkeypatch)
    owner = local()
    creation_failed, resume_first, second_started, second_entered = (Event() for _ in range(4))
    results = {}
    real_open, real_utime = os.open, os.utime
    proxy = SimpleNamespace(**vars(os))
    proxy.getpid = lambda: owner.pid

    def open_lease(path, *args, **kwargs):
        if getattr(owner, "pid", None) == 202:
            if Path(path) == journal.directory / "lease.lock":
                second_started.set()
            elif Path(path) == lease_path:
                second_entered.set()
        return real_open(path, *args, **kwargs)

    def fail_creation(path, *args, **kwargs):
        if Path(path) == lease_path and getattr(owner, "pid", None) == 101:
            stale = time.time() - journal_module.LEASE_SECONDS - 1
            real_utime(path, (stale, stale))
            creation_failed.set()
            assert resume_first.wait(10)
            raise OSError("虚构租约创建失败")
        return real_utime(path, *args, **kwargs)

    def acquire(candidate, pid):
        owner.pid = pid
        try:
            results[pid] = candidate.acquire_lease()
        except (OSError, AssertionError) as exc:
            results[pid] = exc

    proxy.open, proxy.utime = open_lease, fail_creation
    monkeypatch.setattr(journal_module, "os", proxy)
    first = Thread(target=acquire, args=(journal, 101), daemon=True)
    second = Thread(target=acquire, args=(other, 202), daemon=True)
    first.start()
    try:
        assert creation_failed.wait(10)
        second.start()
        assert second_started.wait(10)
        _assert_lease_guard_held(journal)
        assert contention.wait(10)
        assert not second_entered.is_set()
    finally:
        resume_first.set()
        for worker in (first, second):
            if worker.ident is not None:
                worker.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert isinstance(results[101], JournalIOError)
    assert "虚构租约创建失败" in str(results[101])
    replacement = results[202]
    assert isinstance(replacement, JournalLease)
    assert replacement.path == lease_path and replacement.path.is_file()
    assert replacement.path.read_text(encoding="utf-8") == "202"
    assert replacement.stamp == lease_path.stat().st_mtime_ns
    replacement.release()


@pytest.mark.parametrize("platform", ["posix", "nt"])
@pytest.mark.parametrize("wait", [True, False])
def test_lease_guard_platform_protocol(journal, monkeypatch, platform, wait):
    journal._ensure_directory()
    proxy = SimpleNamespace(**vars(os))
    proxy.name = platform
    events = []
    descriptors = []

    def lock(descriptor, operation, *length):
        descriptors.append(descriptor)
        assert os.fstat(descriptor).st_size == (1 if platform == "nt" else 0)
        if platform == "nt":
            assert length == (1,)
            assert os.lseek(descriptor, 0, os.SEEK_CUR) == 0
        events.append(operation)

    monkeypatch.setitem(sys.modules, "fcntl", SimpleNamespace(flock=lock, LOCK_EX=1, LOCK_UN=2, LOCK_NB=4))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=lock, LK_LOCK=1, LK_UNLCK=2, LK_NBLCK=4))
    monkeypatch.setattr(journal_module, "os", proxy)
    operation = 1 if wait else (5 if platform == "posix" else 4)
    with journal._lease_guard(wait=wait):
        assert events == [operation]
    assert events == [operation, 2]
    assert descriptors[0] == descriptors[1]
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert (journal.directory / "lease.lock").is_file()
    assert not (journal.directory / "lease").exists()


@pytest.mark.parametrize("platform", ["posix", "nt", "unsupported"])
@pytest.mark.parametrize("failure", ["locking", "import"])
def test_lease_guard_failure_closes_descriptor(journal, monkeypatch, platform, failure):
    journal._ensure_directory()
    proxy = SimpleNamespace(**vars(os))
    proxy.name = platform
    descriptors = []

    def open_lock(*args, **kwargs):
        descriptor = os.open(*args, **kwargs)
        descriptors.append(descriptor)
        return descriptor

    def fail_lock(*args):
        raise OSError("虚构租约互斥失败")

    proxy.open = open_lock
    monkeypatch.setitem(sys.modules, "fcntl", None if failure == "import" else SimpleNamespace(
        flock=fail_lock, LOCK_EX=1, LOCK_UN=2,
    ))
    monkeypatch.setitem(sys.modules, "msvcrt", None if failure == "import" else SimpleNamespace(
        locking=fail_lock, LK_LOCK=1, LK_UNLCK=2,
    ))
    monkeypatch.setattr(journal_module, "os", proxy)
    with pytest.raises(JournalIOError):
        journal.acquire_lease()
    assert len(descriptors) == 1
    with pytest.raises(OSError):
        os.fstat(descriptors[0])
    assert not (journal.directory / "lease").exists()


def test_missing_manifest_does_not_create_files(journal):
    assert journal.read() == []
    assert not journal.directory.exists()


@pytest.mark.parametrize("failure", [None, "creation", "replace"])
def test_posix_directory_fsync_orders_and_errors(journal, tmp_path, monkeypatch, failure):
    events = []
    directory_descriptor = 1000000
    real_open, real_fsync, real_close, real_replace = os.open, os.fsync, os.close, os.replace
    proxy = SimpleNamespace(**vars(os))
    proxy.name = "posix"

    def open_directory(path, flags, *args, **kwargs):
        if flags == os.O_RDONLY and Path(path).is_dir():
            events.append(("open", Path(path)))
            return directory_descriptor
        return real_open(path, flags, *args, **kwargs)

    def fsync(descriptor):
        if descriptor != directory_descriptor:
            events.append(("file-fsync", None))
            return real_fsync(descriptor)
        events.append(("directory-fsync", None))
        replaced = any(event[0] == "replace" for event in events)
        if (failure == "creation" and not replaced) or (failure == "replace" and replaced):
            raise OSError("虚构目录同步失败")

    def close(descriptor):
        if descriptor == directory_descriptor:
            events.append(("close", None))
        else:
            real_close(descriptor)

    def replace(source, destination):
        real_replace(source, destination)
        events.append(("replace", None))

    proxy.open, proxy.fsync, proxy.close, proxy.replace = open_directory, fsync, close, replace
    monkeypatch.setattr(journal_module, "os", proxy)
    if failure:
        with pytest.raises(JournalIOError, match="虚构目录同步失败"):
            journal.record([("source", "fictional")])
        assert events[-1][0] == "close"
        assert any(event[0] == "replace" for event in events) == (failure == "replace")
    else:
        journal.record([("source", "fictional")])
        assert [value for event, value in events if event == "open"] == [
            tmp_path, tmp_path / "data", tmp_path / "data" / "rag", journal.directory, journal.directory,
        ]
        assert [event for event, _ in events][-4:] == ["replace", "open", "directory-fsync", "close"]
        assert journal.read() == [("source", "fictional", 1)]


@pytest.mark.parametrize("operation", ["write", "utime"])
def test_failed_lease_creation_removes_owned_file(journal, operation):
    if operation == "write":
        with patch.object(journal_module.os, "fdopen") as fdopen:
            fdopen.return_value.__enter__.return_value.write.side_effect = OSError("虚构租约写失败")
            with pytest.raises(JournalIOError, match="虚构租约写失败"):
                journal.acquire_lease()
    else:
        with (
            patch.object(journal_module.os, "utime", side_effect=OSError("虚构租约写失败")),
            pytest.raises(JournalIOError, match="虚构租约写失败"),
        ):
            journal.acquire_lease()
    assert not (journal.directory / "lease").exists()
    lease = journal.acquire_lease()
    assert lease is not None
    lease.release()


@pytest.mark.parametrize("changed", ["st_ino", "st_dev"])
def test_failed_lease_creation_preserves_replacement(journal, changed):
    real_stat = os.stat

    def replacement_stat(path, *args, **kwargs):
        current = real_stat(path, *args, **kwargs)
        if Path(path) != journal.directory / "lease":
            return current
        identity = {"st_ino": current.st_ino, "st_dev": current.st_dev, "st_mtime": current.st_mtime}
        identity[changed] += 1
        return SimpleNamespace(**identity)

    with (
        patch.object(journal_module.os, "stat", replacement_stat),
        patch.object(journal_module.os, "utime", side_effect=OSError("虚构竞争故障")),
        pytest.raises(JournalIOError, match="虚构竞争故障"),
    ):
        journal.acquire_lease()
    assert (journal.directory / "lease").is_file()


def test_directory_sync_retries_ancestors_after_failure(journal, tmp_path, monkeypatch):
    synced = []
    failing_ancestor = tmp_path / "data"
    fail = True

    def sync_directory(directory):
        synced.append(directory)
        if directory == failing_ancestor and fail:
            raise OSError("虚构祖先同步失败")

    monkeypatch.setattr(journal, "_sync_directory", sync_directory)
    with pytest.raises(JournalIOError, match="虚构祖先同步失败"):
        journal._write(1, [("source", "fictional", 1)])
    assert journal.directory.is_dir()
    assert not journal.path.exists()
    # 失败后保留整条待同步链：目录已经建出来了，只按存在性重算会漏掉从未同步过的目录项。
    assert journal._pending_directory_sync == [
        tmp_path, failing_ancestor, journal.directory.parent, journal.directory,
    ]

    fail = False
    synced.clear()
    journal._write(1, [("source", "fictional", 1)])
    assert synced == [
        tmp_path, failing_ancestor, journal.directory.parent, journal.directory, journal.directory,
    ]
    assert journal._pending_directory_sync == []
    assert journal.read() == [("source", "fictional", 1)]

    synced.clear()
    journal._write(2, [("source", "fictional", 2)])
    assert synced == [journal.directory]


@pytest.mark.parametrize("open_index_first", [False, True], ids=["journal-only", "index-then-journal"])
async def test_directory_chain_syncs_created_ancestors_only(tmp_path, directory_fsyncs, monkeypatch, open_index_first):
    from briefdesk.plugins.rag.storage import RagStorage

    data_root = tmp_path / "deep" / "nested" / "data"
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(data_root))
    journal = RagJournal(tmp_path / "database.sqlite")
    assert not data_root.exists()

    chain = [
        tmp_path, tmp_path / "deep", data_root.parent, data_root, data_root / "rag", journal.directory,
    ]
    store = RagStorage(tmp_path / "database.sqlite")
    try:
        if open_index_first:
            await store.open()
            assert directory_fsyncs == chain
        journal.record([("source", "fictional")])
    finally:
        await store.close()
    # 新建了几层就同步几层父目录项，而且只在创建处向上推进到既有祖先为止。
    assert directory_fsyncs == chain + [journal.directory]
    assert tmp_path.parent not in directory_fsyncs
    assert journal.read() == [("source", "fictional", 1)]


def test_journal_skips_unreadable_ancestor_above_data_root(journal, tmp_path, monkeypatch):
    data_root = journal.directory.parent.parent
    data_root.mkdir(parents=True)
    synced = []

    def sync_directory(directory):
        if directory == tmp_path:
            raise PermissionError("虚构祖先不可读")
        synced.append(directory)

    monkeypatch.setattr(journal, "_sync_directory", sync_directory)
    journal.record([("source", "fictional")])
    # 数据根已存在时不再打开它之上的祖先：只可穿越、不可读的安装位置仍然可用。
    assert synced == [data_root, data_root / "rag", journal.directory, journal.directory]
    assert journal.read() == [("source", "fictional", 1)]


def test_mkdir_failure_keeps_chain_for_retry(tmp_path, directory_fsyncs, monkeypatch):
    data_root = tmp_path / "deep" / "nested" / "data"
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(data_root))
    journal = RagJournal(tmp_path / "database.sqlite")
    real_mkdir = Path.mkdir

    def partial_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        # 递归建目录建到一半才失败：这次创建的目录留在盘上，重试时按存在性重算会漏掉它们。
        if not (tmp_path / "deep").exists():
            real_mkdir(tmp_path / "deep", mode, True, True)
            raise OSError("虚构建目录失败")
        return real_mkdir(self, mode, parents, exist_ok)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "mkdir", partial_mkdir)
        with pytest.raises(JournalIOError, match="虚构建目录失败"):
            journal.record([("source", "fictional")])
    assert (tmp_path / "deep").is_dir()
    assert not data_root.exists()
    assert directory_fsyncs == []
    assert journal._pending_directory_sync == [
        tmp_path, tmp_path / "deep", data_root.parent, data_root, data_root / "rag", journal.directory,
    ]

    journal.record([("source", "fictional")])
    # 同一实例重试时仍同步首次算出的整条链，包含建目录失败前就已建好的那一层。
    assert directory_fsyncs == [
        tmp_path, tmp_path / "deep", data_root.parent, data_root, data_root / "rag", journal.directory,
        journal.directory,
    ]
    assert journal._pending_directory_sync == []
    assert journal.read() == [("source", "fictional", 1)]


def test_relative_data_root_anchors_to_absolute_path(tmp_path, directory_fsyncs, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", "relative-data")
    journal = RagJournal(tmp_path / "database.sqlite")
    expected = tmp_path / "relative-data" / "rag" / journal.directory.name
    assert journal.directory == expected

    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    journal.record([("source", "fictional")])
    # 构造后 chdir 不改变清单位置：否则同步链会落在另一个目录上。
    assert directory_fsyncs == [
        tmp_path, tmp_path / "relative-data", tmp_path / "relative-data" / "rag", journal.directory,
        journal.directory,
    ]
    assert journal.read() == [("source", "fictional", 1)]
    assert (expected / "pending.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="符号链接需要额外权限")
def test_symlinked_data_root_syncs_through_alias(tmp_path, directory_fsyncs, monkeypatch):
    target_root = tmp_path / "target"
    data_root = target_root / "data"
    data_root.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(target_root, target_is_directory=True)
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(link / "data"))
    journal = RagJournal(tmp_path / "database.sqlite")
    assert journal.directory == link / "data" / "rag" / journal.directory.name

    journal.record([("source", "fictional")])
    # 只同步经别名建出的那几层：目标位置更上层的既有祖先不在同步范围。
    assert directory_fsyncs == [
        journal.directory.parent.parent, journal.directory.parent, journal.directory, journal.directory,
    ]
    assert tmp_path not in directory_fsyncs
    assert tmp_path / "target" not in directory_fsyncs
    assert journal.read() == [("source", "fictional", 1)]
    assert (data_root / "rag" / journal.directory.name / "pending.json").is_file()


def test_directory_chain_syncs_for_new_instance(journal, tmp_path, directory_fsyncs):
    journal.record([("source", "before-restart")])
    restarted = RagJournal(tmp_path / "database.sqlite")
    directory_fsyncs.clear()

    restarted.record([("source", "after-restart")])
    assert directory_fsyncs == [
        restarted.directory, restarted.directory.parent, restarted.directory.parent.parent, restarted.directory,
    ]
    assert restarted.read() == [("source", "before-restart", 1), ("source", "after-restart", 2)]

    directory_fsyncs.clear()
    restarted.record([("source", "same-instance")])
    assert directory_fsyncs == [restarted.directory]


def test_directory_chain_failure_retries_after_same_process_takeover(tmp_path, directory_fsyncs, monkeypatch):
    """同进程新实例接管共享登记；不证明进程重启后的待办持久化。"""
    data_root = tmp_path / "deep" / "nested" / "data"
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(data_root))
    journal = RagJournal(tmp_path / "database.sqlite")
    assert not data_root.exists()
    real_fsync = journal_module.os.fsync

    def fail_ancestor(descriptor):
        real_fsync(descriptor)
        if directory_fsyncs[-1] == tmp_path:
            raise OSError("虚构祖先同步失败")

    with monkeypatch.context() as failure:
        failure.setattr(journal_module.os, "fsync", fail_ancestor)
        with pytest.raises(JournalIOError, match="虚构祖先同步失败"):
            journal.record([("source", "fictional")])
    assert directory_fsyncs == [tmp_path]
    assert journal.directory.is_dir()
    assert not journal.path.exists()
    assert journal._pending_directory_sync == [
        tmp_path, tmp_path / "deep", data_root.parent, data_root, data_root / "rag", journal.directory,
    ]

    del journal
    successor = RagJournal(tmp_path / "database.sqlite")
    directory_fsyncs.clear()
    successor.record([("source", "fictional")])
    assert directory_fsyncs == [
        tmp_path, tmp_path / "deep", data_root.parent, data_root, data_root / "rag", successor.directory,
        successor.directory,
    ]
    assert successor._pending_directory_sync == []
    assert successor.read() == [("source", "fictional", 1)]


def test_failed_lease_creation_cleans_up_when_fstat_fails(journal, monkeypatch):
    lease_path = journal.directory / "lease"
    real_fstat = os.fstat
    failures = []

    def fail_lease_fstat(descriptor):
        current = real_fstat(descriptor)
        if lease_path.exists() and not failures:
            lease_stat = os.stat(lease_path)
            if (current.st_ino, current.st_dev) == (lease_stat.st_ino, lease_stat.st_dev):
                assert current.st_size == 0
                failures.append(descriptor)
                raise OSError("虚构租约 fstat 失败")
        return current

    monkeypatch.setattr(journal_module.os, "fstat", fail_lease_fstat)
    with pytest.raises(JournalIOError, match="虚构租约 fstat 失败"):
        journal.acquire_lease()
    assert len(failures) == 1
    assert not lease_path.exists()
    lease = journal.acquire_lease()
    assert lease is not None
    lease.release()


def test_failed_lease_creation_preserves_stale_when_fstat_fails(journal, monkeypatch, caplog):
    lease_path = journal.directory / "lease"
    real_fstat = os.fstat
    failures = []

    def fail_lease_fstat(descriptor):
        current = real_fstat(descriptor)
        if lease_path.exists() and not failures:
            lease_stat = os.stat(lease_path)
            if (current.st_ino, current.st_dev) == (lease_stat.st_ino, lease_stat.st_dev):
                assert current.st_size == 0
                stale = time.time() - journal_module.LEASE_SECONDS - 1
                os.utime(lease_path, (stale, stale))
                failures.append(descriptor)
                raise OSError("虚构租约 fstat 失败")
        return current

    monkeypatch.setattr(journal_module.os, "fstat", fail_lease_fstat)
    with caplog.at_level(logging.WARNING), pytest.raises(JournalIOError, match="虚构租约 fstat 失败"):
        journal.acquire_lease()
    assert len(failures) == 1
    assert lease_path.is_file()
    assert time.time() - lease_path.stat().st_mtime > journal_module.LEASE_SECONDS
    assert any(
        record.levelno == logging.WARNING and "可能已过期，保留文件交由后续抢占" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("replacement_timing", ["before-stat", "after-stat"])
def test_failed_lease_creation_preserves_stale_replacement(journal, monkeypatch, caplog, replacement_timing):
    real_stat, real_utime = os.stat, os.utime
    lease_path = journal.directory / "lease"
    now = time.time()
    identities = []

    def stat_during_cleanup(path, *args, **kwargs):
        current = real_stat(path, *args, **kwargs)
        if Path(path) != lease_path:
            return current
        replacement_path = journal.directory / "competitor-lease"
        replacement_path.write_text("fictional competitor", encoding="utf-8")
        stale = now - journal_module.LEASE_SECONDS - 1
        real_utime(replacement_path, (stale, stale))
        replacement = real_stat(replacement_path)
        identities.append((current.st_ino, replacement.st_ino))
        os.replace(replacement_path, lease_path)
        return current if replacement_timing == "after-stat" else replacement

    monkeypatch.setattr(journal_module.time, "time", lambda: now + journal_module.LEASE_SECONDS + 5)
    with (
        caplog.at_level(logging.WARNING),
        patch.object(journal_module.os, "stat", stat_during_cleanup),
        patch.object(journal_module.os, "utime", side_effect=OSError("虚构租约更新时间失败")),
        pytest.raises(JournalIOError, match="虚构租约更新时间失败"),
    ):
        journal.acquire_lease()
    assert identities and all(owned != replacement for owned, replacement in identities)
    assert lease_path.read_text(encoding="utf-8") == "fictional competitor"
    assert time.time() - lease_path.stat().st_mtime > journal_module.LEASE_SECONDS
    assert "可能已过期，保留文件交由后续抢占" in caplog.text
