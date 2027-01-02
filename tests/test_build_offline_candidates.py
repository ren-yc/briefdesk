"""离线会话窗候选构造脚本（scripts/build_offline_candidates.py）单元测试。"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from briefdesk.plugins.benchmark.schema import (
    AttachCase,
    ClassifyCase,
    compute_session_cluster,
    load_dataset_file,
    load_replay_dataset_file,
    parse_cases,
    parse_replay_cases,
)
from scripts import build_offline_candidates as builder

REPO_ROOT = Path(__file__).resolve().parents[1]


def _create_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE raw_messages (
            source TEXT NOT NULL,
            msg_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            group_name TEXT NOT NULL DEFAULT '',
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            article_url TEXT NOT NULL DEFAULT '',
            reply_to_msg_id TEXT NOT NULL DEFAULT '',
            reply_quote TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (source, msg_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE enriched_messages (
            source TEXT NOT NULL,
            msg_id TEXT NOT NULL,
            content TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE items (
            id TEXT PRIMARY KEY,
            category TEXT NOT NULL,
            title TEXT NOT NULL,
            key_info TEXT,
            subject TEXT,
            sender_name TEXT,
            source_quote TEXT,
            source_group TEXT,
            source TEXT,
            source_msg_id TEXT,
            session_id TEXT,
            msg_time INTEGER,
            is_verified INTEGER DEFAULT 0,
            image_urls TEXT DEFAULT '',
            start TEXT,
            end TEXT,
            extra_times TEXT DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE burst_members (
            burst_id TEXT NOT NULL,
            item_id TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            msg_id TEXT NOT NULL,
            member_idx INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (source, msg_id)
        )
        """
    )
    base_ts = 1775000000
    rows = [
        ("weflow", "m1", "sess-raw-01", "拼单群", "u1", "孙悦", "[图片]", base_ts, "", "", ""),
        ("weflow", "m2", "sess-raw-01", "拼单群", "u1", "孙悦", "每本9元运费aa", base_ts + 10, "", "", ""),
        ("weflow", "m3", "sess-raw-01", "拼单群", "u2", "李娜", "请问什么时候截团", base_ts + 40, "", "m1", ""),
        ("weflow", "m4", "sess-raw-01", "拼单群", "u1", "孙悦", "明晚8点截团", base_ts + 60, "", "m3", "请问什么时候截团"),
        ("weflow", "m5", "sess-raw-01", "拼单群", "u3", "路人", "收到", base_ts + 70, "", "", ""),
    ]
    conn.executemany(
        "INSERT INTO raw_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
    )
    # enriched_messages 应覆盖 raw 的纯图片占位符
    conn.execute(
        "INSERT INTO enriched_messages VALUES (?, ?, ?)",
        ("weflow", "m1", "[OCR]\nA6方格笔记本团购 4月10日开团"),
    )
    conn.execute(
        "INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "item-1",
            "交易",
            "A6方格笔记本团购",
            "9元, 运费aa",
            "笔记本团购",
            "孙悦",
            "[OCR]\nA6方格笔记本团购 4月10日开团\n每本9元运费aa",
            "拼单群",
            "weflow",
            "m1",
            "sess-raw-01",
            base_ts,
            0,
            "[]",
            "2026-04-10",
            "",
            "",
        ),
    )
    conn.executemany(
        "INSERT INTO burst_members VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("b1", "item-1", "weflow", "m1", 0, "2026-04-01"),
            ("b1", "item-1", "weflow", "m2", 1, "2026-04-01"),
        ],
    )
    conn.commit()
    conn.close()


def test_build_offline_candidates_reads_enriched_and_validates_all_features(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    before_bytes = db_path.read_bytes()

    out_dir = tmp_path / "offline-out"
    rc = builder.main(
        [
            "--db-path",
            str(db_path),
            "--out-dir",
            str(out_dir),
            "--window-minutes",
            "15",
            "--context-size",
            "2",
            "--debounce-seconds",
            "25",
        ]
    )
    assert rc == 0
    # 只读保证：原 DB 逐字节未修改
    assert db_path.read_bytes() == before_bytes

    cls_path = out_dir / "classify.candidates.json"
    att_path = out_dir / "attach.candidates.json"
    rp_path = out_dir / "replay.candidates.json"
    assert cls_path.is_file()
    assert att_path.is_file()
    assert rp_path.is_file()

    cls_cases = [c for c in parse_cases(load_dataset_file(cls_path)) if isinstance(c, ClassifyCase)]
    att_cases = [c for c in parse_cases(load_dataset_file(att_path)) if isinstance(c, AttachCase)]
    rp_cases = parse_replay_cases(load_replay_dataset_file(rp_path))

    assert len(cls_cases) >= 2
    expected_cluster = compute_session_cluster("weflow", "sess-raw-01", 1775000000)
    # 全部候选标 source_kind="real"、origin="cards"（绝不写 manual），且 session_cluster 不含明文 session_id
    for c in [*cls_cases, *att_cases, *rp_cases]:
        assert c.source_kind == "real"
        assert c.origin == "cards"
        assert c.session_cluster == expected_cluster
        assert "sess-raw-01" not in c.session_cluster

    # 第一条为 m1+m2 连发聚合且融合 enriched_messages OCR 正文
    burst_case = next(c for c in cls_cases if c.messages[0].msg_id == "m1")
    assert burst_case.mode == "burst"
    assert burst_case.messages[0].is_burst is True
    assert burst_case.messages[0].burst_msg_ids == ["m1", "m2"]
    assert "A6方格笔记本团购" in burst_case.messages[0].content
    assert "每本9元运费aa" in burst_case.messages[0].content

    # 后续未成卡消息（如 m4）携带前置只读 context，且可供人工 e 键纠偏漏召回
    m4_case = next(c for c in cls_cases if c.messages[0].msg_id == "m4")
    assert len(m4_case.context) >= 1
    assert m4_case.expected == []

    # attach 候选配对到活跃头卡 item-1（保留旧时间 start=2026-04-10 与成员证据）
    assert any(c.head.msg_id == "m1" and c.head.start == "2026-04-10" for c in att_cases)


def test_offline_connection_rejects_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    with (
        closing(builder._open_ro(db_path)) as reader,
        pytest.raises(sqlite3.OperationalError, match="readonly"),
    ):
        reader.execute("DELETE FROM items")


@pytest.mark.parametrize(
    ("commit_after", "commit_before"),
    [("enriched_messages", "raw_messages"), ("raw_messages", "burst_members"), ("burst_members", "items")],
)
def test_offline_candidates_share_one_wal_snapshot(
    tmp_path: Path, commit_after: str, commit_before: str,
) -> None:
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    with closing(sqlite3.connect(db_path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        # 把补充消息提前并单独成卡，后续未成卡的提问仍显式引用存活头卡。
        with writer:
            writer.execute(
                "UPDATE raw_messages SET timestamp = timestamp - 25, reply_to_msg_id = '', "
                "reply_quote = '' WHERE msg_id = 'm4'"
            )
            writer.execute(
                "INSERT INTO items (id, category, title, source_quote, source, source_msg_id, session_id, msg_time) "
                "SELECT 'item-2', '交易', content, content, source, msg_id, session_id, timestamp "
                "FROM raw_messages WHERE msg_id = 'm4'"
            )
        before = builder.build_offline_candidates(db_path)
        events: list[str] = []

        def absorb_before_select(sql: str) -> None:
            # trace 在语句执行前同步触发，写连接可在读连接的两次查询间原子提交。
            if f" FROM {commit_after} " in sql:
                events.append("read")
            if f" FROM {commit_before} " not in sql:
                return
            with writer:
                writer.execute(
                    "UPDATE items SET source_quote = source_quote || '，明晚8点截团' WHERE id = 'item-1'"
                )
                writer.execute(
                    "INSERT INTO burst_members VALUES ('m4', 'item-1', 'weflow', 'm4', 0, '2026-04-01')"
                )
                writer.execute("DELETE FROM items WHERE id = 'item-2'")
            events.append("committed")

        reader = builder._open_ro(db_path)
        reader.set_trace_callback(absorb_before_select)
        with patch.object(builder, "_open_ro", return_value=reader):
            during = builder.build_offline_candidates(db_path)
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            reader.execute("SELECT 1")
        after = builder.build_offline_candidates(db_path)

    assert events == ["read", "committed"]
    assert during == before  # 首次查询已固定快照；下一次构造才能看到合并。
    for result, merged in ((during, False), (after, True)):
        candidates = {c["candidate"]["msg_id"]: c for c in result["attach"]}
        assert "m4" not in candidates
        head = candidates["m3"]["head"]
        assert head["msg_id"] == "m1"
        assert ("明晚8点截团" in head["content"]) is merged
        members = {"m1", "m2", "m4"} if merged else {"m1", "m2"}
        assert set(head["member_msg_ids"]) == members
        (replay,) = result["replay"]
        assert "m4" not in replay["expected_excluded_msg_ids"]
        assert [set(c["required_msg_ids"]) for c in replay["expected_cards"]] == (
            [members] if merged else [members, {"m4"}]
        )


def test_build_offline_candidates_rejects_output_inside_repo(tmp_path: Path) -> None:
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    rc = builder.main(
        [
            "--db-path",
            str(db_path),
            "--out-dir",
            str(REPO_ROOT / "tmp_offline_forbidden"),
        ]
    )
    assert rc == 2


@pytest.mark.parametrize("entrypoint", ["writer", "cli"])
def test_offline_candidates_expand_home_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    expected = (home / "out").resolve()

    if entrypoint == "cli":
        with patch.object(builder, "write_offline_candidates", wraps=builder.write_offline_candidates) as writer:
            assert builder.main(["--db-path", str(db_path), "--out-dir", "~/out"]) == 0
        assert writer.call_args.args[0] == expected
    else:
        candidates = builder.build_offline_candidates(db_path)
        written = builder.write_offline_candidates(Path("~/out"), candidates)
        assert set(written) == {"classify", "attach", "replay"}
        assert all(path.parent == expected for path in written.values())
    assert len(list(expected.glob("*.candidates.json"))) == 3
    assert not (repo / "~").exists()


def test_build_offline_candidates_runs_directly_without_pythonpath(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.sqlite"
    _create_sample_db(db_path)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["BRIEFDESK_DATA_DIR"] = str(tmp_path / "data")
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "build_offline_candidates.py"),
            "--db-path",
            str(db_path),
            "--out-dir",
            str(tmp_path / "out"),
            "--dry-run",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "离线会话窗候选统计" in proc.stdout
    assert not (tmp_path / "out").exists()


def test_burst_tail_member_excluded_from_attach_and_old_reply_head_in_pool(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "burst_and_pool.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE raw_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT, msg_id TEXT, session_id TEXT, group_name TEXT,
            sender_id TEXT, sender_name TEXT, content TEXT, timestamp INTEGER,
            reply_to_msg_id TEXT DEFAULT '', image_urls TEXT DEFAULT ''
        );
        CREATE TABLE items (
            id TEXT PRIMARY KEY, category TEXT, title TEXT, key_info TEXT,
            subject TEXT, sender_name TEXT, source_quote TEXT, source_group TEXT,
            source TEXT, source_msg_id TEXT, session_id TEXT, msg_time INTEGER,
            is_verified INTEGER DEFAULT 0, image_urls TEXT DEFAULT '',
            start TEXT DEFAULT '', end TEXT DEFAULT '', extra_times TEXT DEFAULT ''
        );
        CREATE TABLE burst_members (
            item_id TEXT, source TEXT, msg_id TEXT, member_idx INTEGER
        );
        """
    )
    base_ts = 1770000000
    # 6 张活跃头卡，其中 h0 包含连发尾成员 h0_tail
    for i in range(6):
        mid = f"h{i}"
        ts = base_ts + i * 300
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("weflow", mid, "s1", "通知群", f"u{i}", f"发信人{i}", f"第{i}条重要通知内容", ts),
        )
        conn.execute(
            "INSERT INTO items (id, category, title, source_quote, source_group, source, source_msg_id, session_id, msg_time, is_verified) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (f"item-{i}", "活动通知", f"标题{i}", f"第{i}条重要通知内容", "通知群", "weflow", mid, "s1", ts),
        )
    # 连发尾成员 h0_tail（已归属 item-0）
    conn.execute(
        "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("weflow", "h0_tail", "s1", "通知群", "u0", "发信人0", "地点改到综合楼二楼", base_ts + 20),
    )
    conn.execute(
        "INSERT INTO burst_members VALUES ('item-0', 'weflow', 'h0', 0), ('item-0', 'weflow', 'h0_tail', 1)"
    )
    # 显式引用最早头卡 h0（早于最近 5 张活跃头卡 h1..h5）的新未成卡消息
    conn.execute(
        "INSERT INTO raw_messages (source, msg_id, session_id, group_name, sender_id, sender_name, content, timestamp, reply_to_msg_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("weflow", "reply_old", "s1", "通知群", "u0", "发信人0", "顺便补充报名链接在群公告", base_ts + 2000, "h0"),
    )
    conn.commit()
    conn.close()

    built = builder.build_offline_candidates(db_path, features=("attach", "replay"))
    attach_cand_ids = {c["candidate"]["msg_id"] for c in built["attach"]}
    assert "h0_tail" not in attach_cand_ids
    reply_cases = [c for c in built["attach"] if c["candidate"]["msg_id"] == "reply_old"]
    assert len(reply_cases) == 1
    assert reply_cases[0]["head"]["msg_id"] == "h0"
    pool_ids = {p["msg_id"] for p in reply_cases[0]["candidate_pool"]}
    assert "h0" in pool_ids
    # replay 候选中 h0_tail 已归属 item-0，不得落入 expected_excluded_msg_ids
    assert all("h0_tail" not in c["expected_excluded_msg_ids"] for c in built["replay"])
