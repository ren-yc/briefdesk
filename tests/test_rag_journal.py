"""索引清单的落盘、隔离与恢复租约协议。"""

import hashlib
import json
import logging
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from briefdesk.plugins.rag import journal as journal_module
from briefdesk.plugins.rag.journal import JournalIOError, RagJournal


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "data"))
    return RagJournal(tmp_path / "database.sqlite")


def test_atomic_write_and_roundtrip(journal, tmp_path):
    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def fsync(descriptor):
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
    assert events == ["fsync", "replace", "fsync", "replace"]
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
    with caplog.at_level(logging.WARNING):
        journal.append([("source", f"new-{index}") for index in range(journal_module.MAX_KEYS + 2)])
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


def test_lease_competition_and_stale_takeover(journal, tmp_path):
    other = RagJournal(tmp_path / "database.sqlite")
    first = journal.acquire_lease()
    assert first is not None
    assert first.path.read_text(encoding="utf-8") == str(os.getpid())
    assert other.acquire_lease() is None
    stale = time.time() - journal_module.LEASE_SECONDS - 1
    os.utime(first.path, (stale, stale))
    replacement = other.acquire_lease()
    assert replacement is not None
    first.release()
    assert replacement.path.exists()
    replacement.release()
    assert not replacement.path.exists()
    final = journal.acquire_lease()
    assert final is not None
    final.release()


def test_missing_manifest_does_not_create_files(journal):
    assert journal.read() == []
    assert not journal.directory.exists()
