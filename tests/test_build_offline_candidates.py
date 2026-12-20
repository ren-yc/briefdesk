"""离线会话窗候选构造脚本（scripts/build_offline_candidates.py）单元测试。"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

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
