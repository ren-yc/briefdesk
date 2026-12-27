"""筛选训练导出（scripts/export_filter_training.py）的单元测试。

覆盖：classify 用例的 include/exclude 标签、观察落盘 + 只读原文库 join、
uncertain/error 排除、key/quote 缺失计数、join 缺失计数、脱敏生效与 PII
自检中止。全部使用合成用例、临时 SQLite 与临时目录。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from briefdesk import paths
from briefdesk.plugins.benchmark.schema import ClassifyCase, safe_prefixed_hash
from briefdesk.plugins.benchmark.store import stable_case_id
from scripts import eval_denominators as eval_denom
from scripts import export_filter_training as filter_export


def _classify_id(msg_ids: list[str]) -> str:
    """按导出侧重算口径生成 classify case id。"""
    return stable_case_id("classify", sorted(msg_ids))


@pytest.fixture(autouse=True)
def _isolate_user_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """假名化注册表与默认目录落到 tmp：不碰真实用户目录。"""
    monkeypatch.setattr(
        paths, "user_data_dir", lambda: tmp_path / "user-data"
    )
    # 导出脚本按批处理，生产默认 5 秒合并窗口会把新身份的提交等满一个窗口；
    # 测试注入零窗口，避免每个用例多等数秒（语义不变：仍是同一注册表路径）
    from scripts import export_training_common as common

    def _fast_sanitizer(**kwargs: object) -> common.TrainingSanitizer:
        return common.TrainingSanitizer(flush_window=0.0, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(filter_export, "TrainingSanitizer", _fast_sanitizer)


def _write_classify_cases(cases_dir: Path) -> None:
    cases_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "feature": "classify",
        "cases": [
            {
                "id": _classify_id(["m1", "m2"]),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "messages": [
                    {
                        "msg_id": "m1",
                        "content": "周六摄影社招新，电话13800138000",
                        "sender_name": "张三",
                        "sender_id": "raw-sender-id",
                        "session_id": "raw-session-id",
                        "group_name": "测试群",
                        "timestamp": 100,
                        "source": "weflow-legacy",
                    },
                    {
                        "msg_id": "m2",
                        "content": "哈哈哈这个表情包",
                        "sender_name": "李四",
                        "sender_id": "raw-sender-id-2",
                        "session_id": "raw-session-id",
                        "group_name": "测试群",
                        "timestamp": 200,
                        "source": "weflow-legacy",
                    },
                ],
                "expected": [{"index": 0, "category": "活动通知"}],
            }
        ],
    }
    (cases_dir / "classify.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _make_raw_db(db_path: Path, rows: list[dict[str, object]]) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE raw_messages ("
        "source TEXT NOT NULL, msg_id TEXT NOT NULL, session_id TEXT NOT NULL,"
        "group_name TEXT NOT NULL, sender_id TEXT NOT NULL,"
        "sender_name TEXT NOT NULL DEFAULT '', content TEXT NOT NULL,"
        "timestamp INTEGER NOT NULL, article_url TEXT NOT NULL DEFAULT '',"
        "PRIMARY KEY (source, msg_id))"
    )
    for row in rows:
        conn.execute(
            "INSERT INTO raw_messages (source, msg_id, session_id, group_name,"
            " sender_id, sender_name, content, timestamp)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["source"],
                row["msg_id"],
                row["session_id"],
                row["group_name"],
                row["sender_id"],
                row["sender_name"],
                row["content"],
                row["timestamp"],
            ),
        )
    conn.commit()
    conn.close()


def _write_observations(observations_dir: Path, rows: list[dict[str, object]]) -> Path:
    observations_dir.mkdir(parents=True, exist_ok=True)
    path = observations_dir / "classify_observations-20260101.jsonl"
    path.write_text(
        "".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in rows
        ),
        encoding="utf-8",
    )
    return path


def _observation(
    *,
    msg_id: str,
    outcome: str,
    category: str = "",
    key: str = "",
    quote: str = "",
    batch_fingerprint: str = "0123456789abcdef",
    case_id: str = "case-0123456789abcdef",
) -> dict[str, object]:
    return {
        "ts": 1000,
        "source": "weflow-legacy",
        "msg_id": msg_id,
        "case_id": case_id,
        "outcome": outcome,
        "category": category,
        "key": key,
        "quote": quote,
        "batch_fingerprint": batch_fingerprint,
    }


def _read_records(out: Path) -> list[dict[str, Any]]:
    path = out / "filter_training.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _read_manifest(out: Path) -> dict[str, Any]:
    return json.loads(
        (out / "filter_training.jsonl.manifest.json").read_text(encoding="utf-8")
    )


class TestCaseSource:
    """classify 用例 → include/exclude 标签 + canonical 结构。"""

    def test_labels_and_canonical_input(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_classify_cases(cases_dir)
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 2
        for record in records:
            assert record["schema"] == "filter-record-v2"
            assert record["task"] == "filter"
            assert set(record["input"]) == {
                "content",
                "sender_name",
                "group_name",
                "source",
                "timestamp",
                "context",
                "burst_count",
                "is_burst",
                "mode",
            }
            assert set(record["label"]) == {"include", "category", "key", "quote"}
            assert set(record["provenance"]) == {
                "case_id",
                "origin",
                "source_kind",
                "batch_fingerprint",
                "feature",
                "session_keys",
                "session_clusters",
                "session_cluster",
                "evidence_keys",
                "incomplete_evidence",
            }
        include, exclude = records
        assert include["label"]["include"] is True
        assert include["label"]["category"] == "活动通知"
        assert exclude["label"]["include"] is False
        assert exclude["label"]["category"] == ""
        assert "[PHONE]" in include["input"]["content"]
        assert include["input"]["sender_name"].startswith("同学")
        assert include["input"]["group_name"].startswith("群")
        dumped = json.dumps(records, ensure_ascii=False)
        # 元数据剔除：原始消息/发送者/会话 id 不进导出记录
        for raw in ("raw-sender-id", "raw-session-id", "13800138000"):
            assert raw not in dumped
        manifest = _read_manifest(out)
        assert manifest["prompt_template_id"] == "pending.stage4"
        assert manifest["counts"] == {"cases": 2, "observations": 0}
        assert manifest["missing_key"] == 2
        assert manifest["missing_quote"] == 2

    def test_case_provenance_matches_source_file_bytes(
        self, tmp_path: Path
    ) -> None:
        # 训练记录 case id / 指纹必须与来源用例文件逐字节相同（不重映射）
        cases_dir = tmp_path / "cases"
        _write_classify_cases(cases_dir)
        source = json.loads(
            (cases_dir / "classify.json").read_text(encoding="utf-8")
        )
        source_case = source["cases"][0]
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        for record in _read_records(out):
            assert record["provenance"]["case_id"] == source_case["id"]
            assert (
                record["provenance"]["batch_fingerprint"]
                == source_case["batch_fingerprint"]
            )

    def test_merged_batch_fingerprints_exclusion(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 合并批次：同一文件里旧批 {A,B} 与新批 {C} 各有自己的指纹；训练记录
        # 逐字节保留原指纹后，eval_denominators 传训练指纹可把三条全部剔除
        from scripts.eval_denominators import main as eval_main

        def _classify_case(case_id: str, fingerprint: str, msg_id: str) -> dict:
            return {
                "id": case_id,
                "origin": "recorder",
                "source_kind": "real",
                "batch_fingerprint": fingerprint,
                "messages": [
                    {
                        "msg_id": msg_id,
                        "content": f"内容 {msg_id}",
                        "sender_name": "甲",
                        "sender_id": "u1",
                        "session_id": f"session-{fingerprint}",
                        "group_name": "测试群",
                        "timestamp": 100,
                        "source": "weflow-legacy",
                    }
                ],
                "expected": [{"index": 0, "category": "活动通知"}],
            }

        old_fp = "a1b2c3d4e5f60718"
        new_fp = "0f0e0d0c0b0a0908"
        cases = [
            _classify_case(_classify_id(["ma"]), old_fp, "ma"),
            _classify_case(_classify_id(["mb"]), old_fp, "mb"),
            _classify_case(_classify_id(["mc"]), new_fp, "mc"),
        ]
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        (cases_dir / "classify.fromweb.json").write_text(
            json.dumps(
                {"feature": "classify", "cases": cases}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        out = tmp_path / "out"
        assert (
            filter_export.main(
                [
                    "--out",
                    str(out),
                    "--cases-dir",
                    str(cases_dir),
                    "--source",
                    "cases",
                ]
            )
            == 0
        )
        records = _read_records(out)
        assert {r["provenance"]["batch_fingerprint"] for r in records} == {
            old_fp,
            new_fp,
        }
        # 训练指纹清单（来自 manifest/记录）应能把评测侧同源批全部剔除
        fp_file = tmp_path / "training-fps.txt"
        fp_file.write_text(old_fp + "\n" + new_fp + "\n", encoding="utf-8")
        comparison_out = tmp_path / "comparison"
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--training-fingerprints",
                f"@{fp_file}",
                "--out",
                str(comparison_out),
            ]
        )
        assert rc == 2  # 全被剔除 → 对照分母为空，按错误退出（证明剔除生效）
        assert "对照实验分母为空" in capsys.readouterr().out
        assert not (comparison_out / "comparison_denominator.jsonl").exists()
        # 只剔除旧批时新批 C 保留；单维度清单仍能只读核对，但不能写出。
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--training-fingerprints",
                old_fp,
            ]
        )
        assert rc == 0
        text = capsys.readouterr().out
        assert "认证降级" in text and f"fp={new_fp}  n=1" in text and old_fp not in text
        # --training-ids 直接读训练 JSONL（load_training_ids 取 provenance.
        # case_id）：三条训练记录全传时对照分母为空；只传旧批两条时保留 C
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--training-ids",
                f"@{out / 'filter_training.jsonl'}",
                "--out",
                str(comparison_out),
            ]
        )
        assert rc == 2
        assert "对照实验分母为空" in capsys.readouterr().out
        old_ids_file = tmp_path / "old-ids.jsonl"
        old_ids_file.write_text(
            "\n".join(
                line
                for line in (out / "filter_training.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if old_fp in line
            )
            + "\n",
            encoding="utf-8",
        )
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--training-ids",
                f"@{old_ids_file}",
            ]
        )
        assert rc == 0
        text = capsys.readouterr().out
        assert "认证降级" in text and f"fp={new_fp}  n=1" in text and old_fp not in text
        assert not comparison_out.exists()
        # 同一份文件按全证据协议读取，独立会话中的新批可写出。
        assert eval_main([
            "--cases-dir", str(cases_dir), "--comparison-only",
            "--training-jsonl", str(old_ids_file), "--out", str(comparison_out),
        ]) == 0
        assert "全证据防泄漏互斥校验通过" in capsys.readouterr().out
        kept = [
            json.loads(line)
            for line in (comparison_out / "comparison_denominator.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        assert [row["batch_fingerprint"] for row in kept] == [new_fp]

    def test_case_id_mismatch_skipped_not_output(self, tmp_path: Path) -> None:
        # 回归位：派生形状合法但与重算值不一致 → 整例跳过、不输出、不登记
        # 白名单（此前只计数未 continue 是缺陷）
        mismatch_id = "case-abcdefabcdefabcd"
        valid_id = _classify_id(["vm1"])
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": valid_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "vm1",
                            "content": "周六摄影社招新",
                            "sender_name": "甲",
                            "sender_id": "u1",
                            "session_id": "s1",
                            "group_name": "测试群",
                            "timestamp": 100,
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                },
                {
                    "id": mismatch_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "vm2",
                            "content": "冒充用例",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [],
                },
            ],
        }
        (cases_dir / "classify.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        written = (out / "filter_training.jsonl").read_text(encoding="utf-8")
        assert mismatch_id not in written
        assert valid_id in written
        manifest = _read_manifest(out)
        assert manifest["skipped"]["case_id_mismatch"] == 1

    def test_classify_recomputed_id_with_long_digit_run_skipped(
        self, tmp_path: Path
    ) -> None:
        # 回归位：classify 派生 id 重算一致但含长数字段时同样按闸门跳过
        def _find_long_digit_msg() -> tuple[str, str]:
            for n in range(5000):
                msg_id = f"m{n}"
                candidate = stable_case_id("classify", [msg_id])
                if re.search(r"[0-9]{11,}", candidate):
                    return msg_id, candidate
            raise AssertionError("未找到含长数字段的派生 id（查表范围过小）")

        msg_id, long_id = _find_long_digit_msg()
        assert long_id == stable_case_id("classify", [msg_id])
        normal_id = _classify_id(["ok"])
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": normal_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "ok",
                            "content": "正常消息",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [],
                },
                {
                    "id": long_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": msg_id,
                            "content": "长数字段消息",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [],
                },
            ],
        }
        (cases_dir / "classify.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        written = (out / "filter_training.jsonl").read_text(encoding="utf-8")
        assert long_id not in written
        assert _read_manifest(out)["skipped"]["unsafe_case_id"] == 1

    def test_source_cases_ignores_observations(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_classify_cases(cases_dir)
        observations_dir = tmp_path / "observations"
        _write_observations(observations_dir, [_observation(msg_id="m1", outcome="include")])
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--observations-dir",
                str(observations_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        assert _read_manifest(out)["counts"] == {"cases": 2, "observations": 0}


    def test_foreign_valid_shaped_case_id_rejected(self, tmp_path: Path) -> None:
        # 回归位：classify 用例 id 必须与按批内 msg_id 集重算的 stable_case_id
        # 一致；形状合法但非重算值的冒充 id 整例拒绝并计数，有效用例照常导出
        valid_id = _classify_id(["vm1"])
        spoof_id = "case-abc13812345678de"
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": valid_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "vm1",
                            "content": "周六摄影社招新",
                            "sender_name": "张三",
                            "sender_id": "u1",
                            "session_id": "s1",
                            "group_name": "测试群",
                            "timestamp": 100,
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                },
                {
                    "id": spoof_id,
                    "origin": "cards",
                    "messages": [
                        {
                            "msg_id": "vm2",
                            "content": "冒充用例",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [],
                },
            ],
        }
        (cases_dir / "classify.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert records[0]["provenance"]["case_id"] == valid_id
        assert spoof_id not in json.dumps(records, ensure_ascii=False)
        manifest = _read_manifest(out)
        assert manifest["skipped"]["unsafe_case_id"] == 1

    def test_unstamped_case_uses_loader_derived_fingerprint(
        self, tmp_path: Path
    ) -> None:
        # 回归位：示例/手写 classify 用例没有 batch_fingerprint；只读原始字段会
        # 把整批计成 unsafe_fingerprint 并返回 2。缺失时用加载器按来源文件派生
        # 的稳定指纹，已有戳记仍优先。
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        case_id = _classify_id(["m1"])
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": case_id,
                    "origin": "cards",
                    # 不提供 batch_fingerprint
                    "messages": [
                        {
                            "msg_id": "m1",
                            "content": "周六摄影社招新",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                }
            ],
        }
        (cases_dir / "classify.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        library = filter_export.load_cases(
            [cases_dir], features=("classify",)
        )
        expected_fingerprint = library.for_feature("classify")[
            0
        ].batch_fingerprint
        assert expected_fingerprint
        records = _read_records(out)
        assert {record["provenance"]["batch_fingerprint"] for record in records} == {
            expected_fingerprint
        }
        assert _read_manifest(out)["fingerprints"] == [expected_fingerprint]

    def test_duplicate_expected_index_rejected_and_counted(
        self, tmp_path: Path
    ) -> None:
        # 回归位：同一 index 出现两条分类期望时字典化会保留最后一条，交换
        # entries 顺序就改变训练真值；这类用例整例拒绝并计数，同文件其他
        # 用例照常导出。
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        bad_id = _classify_id(["m1", "m2"])
        good_id = _classify_id(["m3"])
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": bad_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {"msg_id": "m1", "content": "甲", "source": "weflow-legacy"},
                        {"msg_id": "m2", "content": "乙", "source": "weflow-legacy"},
                    ],
                    "expected": [
                        {"index": 0, "category": "交易"},
                        {"index": 0, "category": "学术"},
                    ],
                },
                {
                    "id": good_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {"msg_id": "m3", "content": "丙", "source": "weflow-legacy"}
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                },
            ],
        }
        (cases_dir / "classify.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert [record["provenance"]["case_id"] for record in records] == [good_id]
        assert _read_manifest(out)["skipped"]["duplicate_expected_index"] == 1

    def test_out_of_range_expected_indexes_reject_case_and_count_each(self, tmp_path: Path) -> None:
        case = {
            "id": _classify_id(["only"]), "origin": "cards",
            "messages": [{"msg_id": "only", "content": "活动"}],
            "expected": [{"index": i, "category": "活动通知"} for i in (0, 1, 2)],
        }
        (tmp_path / "classify.json").write_text(
            json.dumps({"feature": "classify", "cases": [case]}), encoding="utf-8"
        )
        library = filter_export.load_cases([tmp_path], features=("classify",))
        assert library.total == 0
        assert library.skipped["expected_index_out_of_range"] == 2

    @pytest.mark.parametrize("indexes,reason", [
        ([1], "expected_index_out_of_range"), ([1, 2], "expected_index_out_of_range"),
        ([-1], "expected_index_out_of_range"), ([False], "invalid_expected_index"),
        ([True], "invalid_expected_index"), (["0"], "invalid_expected_index"),
        ([0.0], "invalid_expected_index"), ([0, 0], "duplicate_expected_index"),
    ])
    async def test_builder_revalidates_mutated_expected_indexes(
        self, tmp_path: Path, indexes: list[object], reason: str
    ) -> None:
        bad = {
            "id": "bad", "origin": "cards", "batch_fingerprint": "abcdefabcdefabcd",
            "parent_case_ids": ["bad-parent"],
            "messages": [{"msg_id": "bad-message", "content": "不应导出", "session_id": "bad-room", "timestamp": 100}],
            "expected": [{"index": 0, "category": "活动通知"}],
        }
        good = {
            "id": "valid", "origin": "cards", "batch_fingerprint": "abcdabcdabcdabcd",
            "messages": [{"msg_id": mid, "content": mid} for mid in ("first", "last")],
            "expected": [{"index": 1, "category": "学术"}],
        }
        path = tmp_path / "classify.json"
        path.write_text(json.dumps({"feature": "classify", "cases": [bad, good]}), encoding="utf-8")
        library = filter_export.load_cases([tmp_path])
        case = library.cases[0].case
        assert isinstance(case, ClassifyCase)
        case.expected = [case.expected[0].model_copy(update={"index": i}) for i in indexes]
        skipped: dict[str, int] = {}
        rows, trusted, identities = await filter_export.build_case_records(
            library, filter_export.TrainingSanitizer(pseudonymize_names=False), skipped
        )
        assert [row["label"]["include"] for row in rows] == [False, True]
        assert identities == [("valid", "bench", "first"), ("valid", "bench", "last")]
        assert trusted.case_ids == {"valid"} and trusted.batch_fingerprints == {good["batch_fingerprint"]}
        assert not trusted.parent_case_ids and not trusted.session_keys and not trusted.session_clusters
        assert trusted.evidence_keys == set(rows[0]["provenance"]["evidence_keys"])
        bad["expected"] = [{"index": i, "category": "活动通知"} for i in indexes]
        path.write_text(json.dumps({"feature": "classify", "cases": [bad]}), encoding="utf-8")
        scanned = filter_export.load_cases([tmp_path])
        assert scanned.total == 0
        assert skipped[reason] == scanned.skipped[reason] == (1 if reason == "duplicate_expected_index" else len(indexes))


class TestObservationSource:
    """观察落盘 join 原文库：uncertain/error 排除、缺失计数、脱敏。"""

    def test_join_and_filters(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1",
                    outcome="include",
                    category="活动通知",
                    key="招新",
                    quote="摄影社招新",
                ),
                _observation(msg_id="m2", outcome="exclude"),
                _observation(msg_id="m3", outcome="uncertain"),
                _observation(msg_id="m4", outcome="error"),
                _observation(msg_id="m-missing", outcome="include"),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "周六摄影社招新，电话13800138000",
                    "timestamp": 100,
                },
                {
                    "source": "weflow-legacy",
                    "msg_id": "m2",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u2",
                    "sender_name": "李四",
                    "content": "哈哈哈",
                    "timestamp": 200,
                },
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 2
        included, excluded = records
        assert included["label"] == {
            "include": True,
            "category": "活动通知",
            "key": "招新",
            "quote": "摄影社招新",
        }
        assert excluded["label"]["include"] is False
        assert "[PHONE]" in included["input"]["content"]
        assert included["provenance"]["origin"] == "recorder"
        assert included["provenance"]["batch_fingerprint"] == "0123456789abcdef"
        manifest = _read_manifest(out)
        assert manifest["counts"] == {"cases": 0, "observations": 2}
        assert manifest["uncertain"] == 2
        assert manifest["skipped"]["missing_content"] == 1
        assert manifest["skipped"]["missing_key"] == 1
        assert manifest["skipped"]["missing_quote"] == 1

    def test_duplicate_observations_deduped(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        row = _observation(msg_id="m1", outcome="exclude")
        _write_observations(observations_dir, [row, dict(row)])
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        assert len(_read_records(out)) == 1
        assert _read_manifest(out)["skipped"]["duplicate_observation"] == 1

    def test_unsafe_observation_id_skipped(self, tmp_path: Path) -> None:
        # 回归位：观察来源无法重算，id 必须匹配派生形状；不匹配整条跳过并计
        # unsafe_observation_id（保留原值，不改写为新 id）
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1", outcome="exclude", case_id="case-from-export"
                ),
                _observation(
                    msg_id="m2",
                    outcome="exclude",
                    case_id="case-0123456789abcdef",
                ),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert records[0]["provenance"]["case_id"] == "case-0123456789abcdef"
        assert "case-from-export" not in json.dumps(records, ensure_ascii=False)
        assert _read_manifest(out)["skipped"]["unsafe_observation_id"] == 1

    def test_foreign_valid_shaped_observation_id_skipped(
        self, tmp_path: Path
    ) -> None:
        # 同形 id（含 11 位连续数字）不转换、不输出：整条跳过并计数
        spoof_id = "case-abc13812345678de"
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(msg_id="m1", outcome="exclude", case_id=spoof_id),
                _observation(msg_id="m2", outcome="exclude"),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert spoof_id not in json.dumps(records, ensure_ascii=False)
        assert _read_manifest(out)["skipped"]["unsafe_observation_id"] == 1

    def test_recorder_origin_third_state_not_labeled_exclude(
        self, tmp_path: Path
    ) -> None:
        # 回归位：recorder 用例的 expected 只收 include，非 expected 条目可能是
        # exclude 也可能是 uncertain/error——不能一律标成负样本入训
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "classify",
            "origin": "recorder",
            "cases": [
                {
                    "id": _classify_id(["m1", "m2"]),
                    "origin": "recorder",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "m1",
                            "content": "周六摄影社招新",
                            "sender_name": "张三",
                            "sender_id": "u1",
                            "session_id": "s1",
                            "group_name": "测试群",
                            "timestamp": 100,
                            "source": "weflow-legacy",
                        },
                        {
                            "msg_id": "m2",
                            "content": "可能相关的消息",
                            "sender_name": "李四",
                            "sender_id": "u2",
                            "session_id": "s1",
                            "group_name": "测试群",
                            "timestamp": 200,
                            "source": "weflow-legacy",
                        },
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                }
            ],
        }
        (cases_dir / "classify.fromweb.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [_observation(msg_id="m2", outcome="exclude")],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m2",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u2",
                    "sender_name": "李四",
                    "content": "可能相关的消息",
                    "timestamp": 200,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        # 用例通道只出 include；exclude 标签来自观察通道
        assert len(records) == 2
        assert records[0]["label"]["include"] is True
        assert records[1]["label"]["include"] is False
        manifest = _read_manifest(out)
        assert manifest["skipped"]["unconfirmed_recorder_outcome"] == 1

    def test_observation_source_fingerprint_exclusion(
        self, tmp_path: Path
    ) -> None:
        # 观察来源同样保留原指纹：训练记录指纹与评测用例文件一致，
        # eval_denominators 传该指纹即可剔除同源评测用例
        from scripts.eval_denominators import main as eval_main

        fingerprint = "a1b2c3d4e5f60718"
        msg_id = "m1"
        case_id = stable_case_id("classify", [msg_id])
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        (cases_dir / "classify.fromweb.json").write_text(
            json.dumps(
                {
                    "feature": "classify",
                    "cases": [
                        {
                            "id": case_id,
                            "origin": "recorder",
                            "source_kind": "real",
                            "batch_fingerprint": fingerprint,
                            "messages": [{"msg_id": msg_id, "content": "内容"}],
                            "expected": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id=msg_id,
                    outcome="exclude",
                    batch_fingerprint=fingerprint,
                    case_id=case_id,
                )
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        assert (
            filter_export.main(
                [
                    "--out",
                    str(out),
                    "--source",
                    "observations",
                    "--observations-dir",
                    str(observations_dir),
                    "--db-path",
                    str(db_path),
                ]
            )
            == 0
        )
        records = _read_records(out)
        assert records[0]["provenance"]["case_id"] == case_id
        assert records[0]["provenance"]["batch_fingerprint"] == fingerprint
        # 前置对照：不传任何排除条件时该 recorder 用例必须进入对照分母清单。
        # 否则「评测器提前丢弃 expected 为空用例」与「按指纹剔除成功」都会
        # 得到空清单 + exit 2，无法区分两种原因。
        control_out = tmp_path / "comparison-control"
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--out",
                str(control_out),
            ]
        )
        assert rc == 0
        control_rows = [
            json.loads(line)
            for line in (control_out / "comparison_denominator.jsonl")
            .read_text(encoding="utf-8")
            .split("\n")
            if line
        ]
        assert [row["id"] for row in control_rows] == [case_id]
        # 用训练记录中的指纹 + 新输出路径验证该用例被剔除
        filtered_out = tmp_path / "comparison-filtered"
        rc = eval_main(
            [
                "--cases-dir",
                str(cases_dir),
                "--comparison-only",
                "--training-fingerprints",
                fingerprint,
                "--out",
                str(filtered_out),
            ]
        )
        assert rc == 2  # 同源评测用例被训练指纹剔除 → 对照分母为空
        assert not (filtered_out / "comparison_denominator.jsonl").exists()

    def test_manifest_records_observation_source_files(
        self, tmp_path: Path
    ) -> None:
        # 仅观察导出时 source_files 为空；观察文件路径与 sha256 必须进 manifest
        observations_dir = tmp_path / "observations"
        obs_path = _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="exclude")]
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        manifest = _read_manifest(out)
        assert manifest["source_files"] == []
        observation_files = manifest["observation_files"]
        assert len(observation_files) == 1
        assert observation_files[0]["path"] == str(obs_path)
        assert observation_files[0]["sha256"] == hashlib.sha256(
            obs_path.read_bytes()
        ).hexdigest()
        assert observation_files[0]["valid"] == 1

    def test_observation_source_digest_uses_single_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 回归位：recorder 在读完与算摘要之间追加一行时，「计数一行、摘要两行」
        # 会造成来源摘要与解析内容错配；解析/计数/摘要必须共用一次读取的字节。
        observations_dir = tmp_path / "observations"
        obs_path = _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="exclude")]
        )
        original = obs_path.read_bytes()
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        reads: list[str] = []
        real_read_bytes = Path.read_bytes
        real_read_text = Path.read_text

        def counting_read_bytes(self: Path) -> bytes:
            if self == obs_path:
                reads.append("bytes")
            return real_read_bytes(self)

        def counting_read_text(
            self: Path, *args: object, **kwargs: object
        ) -> str:
            if self == obs_path:
                reads.append("text")
            return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
        monkeypatch.setattr(Path, "read_text", counting_read_text)
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        assert reads == ["bytes"]  # 一次读字节：解行/计数/摘要同源
        manifest = _read_manifest(out)
        assert manifest["observation_files"][0]["sha256"] == hashlib.sha256(
            original
        ).hexdigest()

    def test_observation_with_u2028_kept_as_one_record(
        self, tmp_path: Path
    ) -> None:
        # 回归位：JSON 字符串里的 U+2028 不是记录分隔符；按 splitlines 拆行会
        # 把一条完整观察切成两条坏行，该观察被丢弃后同源评测用例可能重新
        # 进入对照分母。
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1",
                    outcome="include",
                    category="活动通知",
                    key="招新",
                    quote="第一行\u2028第二行",
                )
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        raw = (out / "filter_training.jsonl").read_text(encoding="utf-8")
        lines = [line for line in raw.split("\n") if line]
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert "\u2028" in record["label"]["quote"]

    def test_undecodable_observation_file_counted_and_skipped(
        self, tmp_path: Path
    ) -> None:
        # 回归位：观察文件末尾半个 UTF-8 字符会让解码抛 UnicodeDecodeError；
        # 只捕获 OSError 时异常传播到 CLI，同目录正常文件也无法导出。应计入
        # unreadable_files 后继续扫描。
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="exclude")]
        )
        broken = observations_dir / "classify_observations-20260102.jsonl"
        broken.write_bytes(b'{"msg_id": "m2"}\n\xff\xfe')
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        assert len(_read_records(out)) == 1  # 正常文件照常导出
        manifest = _read_manifest(out)
        assert manifest["skipped"]["unreadable_observation_files"] == 1
        assert len(manifest["observation_files"]) == 1

    def test_out_must_not_overwrite_observation_input(
        self, tmp_path: Path
    ) -> None:
        # 回归位：--out 指向本次读入的观察文件时会先读后覆盖，命令返回 0，
        # 下一次导出把训练记录当坏观察。暂存前必须按输入文件比对拒绝。
        observations_dir = tmp_path / "observations"
        obs_path = _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="exclude")]
        )
        original = obs_path.read_bytes()
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        rc = filter_export.main(
            [
                "--out",
                str(obs_path),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2
        assert obs_path.read_bytes() == original
        assert not (observations_dir / f"{obs_path.name}.manifest.json").exists()

    def test_out_must_not_overwrite_joined_database(
        self, tmp_path: Path
    ) -> None:
        # 回归位：--out 指向参与 join 的原文库时同样必须拒绝（库文件名可带
        # .json 后缀，路径分类会把它当输出文件），否则训练记录覆盖用户数据库。
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="include")]
        )
        db_path = tmp_path / "raw.json"  # SQLite 文件名后缀任意
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        original = db_path.read_bytes()
        rc = filter_export.main(
            [
                "--out",
                str(db_path),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2
        assert db_path.read_bytes() == original
        assert not Path(str(db_path) + ".manifest.json").exists()

    def test_dry_run_writes_no_files(self, tmp_path: Path) -> None:
        # dry-run 承诺不写任何文件：输出目录与假名化注册表都不应出现
        cases_dir = tmp_path / "cases"
        _write_classify_cases(cases_dir)
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--source",
                "cases",
                "--dry-run",
            ]
        )
        assert rc == 0
        assert not out.exists()
        assert not (tmp_path / "user-data" / "pseudonym").exists()

    def test_dry_run_observations_skips_database(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 观察来源的 dry-run 不打开原文库：只读连接在 WAL 库上仍可能创建
        # -wal/-shm；这里用不存在的库路径证明 dry-run 不触碰库文件
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="include")]
        )
        absent_db = tmp_path / "absent.sqlite"
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(absent_db),
                "--dry-run",
            ]
        )
        printed = capsys.readouterr().out
        assert rc == 0
        assert "跳过原文库 join" in printed
        assert not absent_db.exists()
        assert not out.exists()
        assert not (tmp_path / "user-data" / "pseudonym").exists()

    def test_missing_fingerprint_skipped(self, tmp_path: Path) -> None:
        # 回归位：无批次指纹的观察无法做训练/评测互斥，必须显式跳过计数，
        # 不能导出空指纹记录、也不能从 manifest 指纹清单里静默消失
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(msg_id="m1", outcome="include", batch_fingerprint=""),
                _observation(msg_id="m2", outcome="exclude"),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert records[0]["provenance"]["batch_fingerprint"] == "0123456789abcdef"
        manifest = _read_manifest(out)
        assert manifest["skipped"]["missing_fingerprint"] == 1
        assert manifest["fingerprints"] == ["0123456789abcdef"]

    def test_blank_and_non_string_fingerprint_skipped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 回归位：空白指纹与非 str 类型都按 missing_fingerprint 处理，不进训练
        observations_dir = tmp_path / "observations"
        rows = [
            _observation(msg_id="m1", outcome="include", batch_fingerprint="   "),
            _observation(msg_id="m2", outcome="include", batch_fingerprint="  "),
            _observation(msg_id="m3", outcome="include"),
        ]
        rows[2]["batch_fingerprint"] = 12345  # 非 str：类型校验必须拦住
        _write_observations(observations_dir, rows)
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2", "m3")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2  # 全部被拒：空集导出按错误退出
        assert not (out / "filter_training.jsonl").exists()
        # 摘要必须把三条「缺指纹」与零条「不安全指纹」分开计数：把整数指纹
        # 误计成不安全指纹时退出码与输出仍相同，只有计数能区分
        printed = capsys.readouterr().out
        assert "缺指纹 3 条" in printed
        assert "不安全指纹 0 条" in printed

    def test_unsafe_fingerprint_rejected(self, tmp_path: Path) -> None:
        # 回归位：外来指纹形状（如手机号冒充）整条跳过并计 unsafe_fingerprint；
        # 保留原值口径下只有受控 16 位 hex 才能进 provenance
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1", outcome="exclude", batch_fingerprint="13800138000"
                ),
                _observation(msg_id="m2", outcome="exclude"),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert records[0]["provenance"]["batch_fingerprint"] == "0123456789abcdef"
        manifest = _read_manifest(out)
        assert manifest["skipped"]["unsafe_fingerprint"] == 1
        assert "13800138000" not in json.dumps(records, ensure_ascii=False)

    def test_dry_run_counts_bad_fingerprints_without_join(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 指纹校验早于 dry-run 的 join 延迟：坏指纹计数在干跑报告中可见
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(msg_id="m1", outcome="include", batch_fingerprint=""),
                _observation(
                    msg_id="m2", outcome="include", batch_fingerprint="not-a-fp"
                ),
                _observation(msg_id="m3", outcome="exclude"),
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(tmp_path / "absent.sqlite"),  # dry-run 不应打开它
                "--dry-run",
            ]
        )
        printed = capsys.readouterr().out
        assert rc == 0
        assert "缺指纹 1 条" in printed
        assert "不安全指纹 1 条" in printed
        assert not (tmp_path / "absent.sqlite").exists()
        assert not out.exists()

    def test_all_missing_fingerprint_exit_two(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [_observation(msg_id="m1", outcome="include", batch_fingerprint="")],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2
        assert not (out / "filter_training.jsonl").exists()

    def test_wal_read_only_join_does_not_mutate_database(
        self, tmp_path: Path
    ) -> None:
        """WAL 库上的只读 join：能读到已提交数据，且不写数据库内容。

        副作用边界：`mode=ro` 只保证数据库内容不可写；WAL 模式下 SQLite 的
        只读连接仍可能创建/更新 `-shm` 辅助文件（已知、可接受）。本用例保持
        写连接打开以制造真实 WAL 场景，断言主库字节不变、行数据不变。
        """
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [_observation(msg_id="m1", outcome="include", category="交易")],
        )
        db_path = tmp_path / "wal.sqlite"
        writer = sqlite3.connect(db_path)
        try:
            assert (
                writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            )
            writer.execute(
                "CREATE TABLE raw_messages ("
                "source TEXT NOT NULL, msg_id TEXT NOT NULL,"
                "session_id TEXT NOT NULL, group_name TEXT NOT NULL,"
                "sender_id TEXT NOT NULL, sender_name TEXT NOT NULL DEFAULT '',"
                "content TEXT NOT NULL, timestamp INTEGER NOT NULL,"
                "article_url TEXT NOT NULL DEFAULT '',"
                "PRIMARY KEY (source, msg_id))"
            )
            writer.execute(
                "INSERT INTO raw_messages (source, msg_id, session_id,"
                " group_name, sender_id, sender_name, content, timestamp)"
                " VALUES ('weflow-legacy', 'm1', 's1', '测试群', 'u1', '张三',"
                " 'WAL 里的内容', 100)"
            )
            writer.commit()
            before = hashlib.sha256(db_path.read_bytes()).hexdigest()
            out = tmp_path / "out"
            rc = filter_export.main(
                [
                    "--out",
                    str(out),
                    "--source",
                    "observations",
                    "--observations-dir",
                    str(observations_dir),
                    "--db-path",
                    str(db_path),
                ]
            )
            assert rc == 0
            records = _read_records(out)
            assert records[0]["input"]["content"] == "WAL 里的内容"
            # 数据库内容未被只读连接改写（WAL 模式可能留下辅助文件，非数据写入）
            assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before
            row = writer.execute(
                "SELECT content FROM raw_messages WHERE source='weflow-legacy'"
                " AND msg_id='m1'"
            ).fetchone()
            assert row == ("WAL 里的内容",)
        finally:
            writer.close()

    def test_whitespace_padded_observation_fingerprint_skipped(
        self, tmp_path: Path
    ) -> None:
        # 回归位：strip 只用于判空白缺失；带首尾空白的原值不是来源指纹，
        # 写入会改值导致评测侧互斥失效 → 整条跳过并计 unsafe_fingerprint
        padded = " a1b2c3d4e5f60718 "
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1", outcome="exclude", batch_fingerprint=padded
                ),
                _observation(
                    msg_id="m2",
                    outcome="exclude",
                    batch_fingerprint="a1b2c3d4e5f60718",
                ),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        # 输出指纹与来源原值逐字节一致（未被 strip 改写）
        assert (
            records[0]["provenance"]["batch_fingerprint"]
            == "a1b2c3d4e5f60718"
        )
        assert _read_manifest(out)["skipped"]["unsafe_fingerprint"] == 1

    def test_unsafe_observation_fingerprint_skipped(
        self, tmp_path: Path
    ) -> None:
        # 回归位：同形指纹（16 位 hex 但含 11 位连续数字）不输出：整条跳过并
        # 计 unsafe_fingerprint；合法指纹记录原样保留
        spoof_fingerprint = "abc13812345678de"
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1",
                    outcome="exclude",
                    batch_fingerprint=spoof_fingerprint,
                ),
                _observation(msg_id="m2", outcome="exclude"),
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": msg_id,
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
                for msg_id in ("m1", "m2")
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert (
            records[0]["provenance"]["batch_fingerprint"]
            == "0123456789abcdef"
        )
        assert spoof_fingerprint not in json.dumps(records, ensure_ascii=False)
        assert _read_manifest(out)["skipped"]["unsafe_fingerprint"] == 1

    def test_split_residue_in_observation_label_aborts(
        self, tmp_path: Path
    ) -> None:
        # 回归位：自检覆盖观察 label/quote——带 ASCII 前文的占位符残片必须中止
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1",
                    outcome="exclude",
                    quote=(
                        "note: abcdefghij[PHONE]klmno[EMAIL]pqrstuvwxy"
                    ),
                )
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2
        assert not (out / "filter_training.jsonl").exists()

    def test_missing_db_exits_two(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="include")]
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(tmp_path / "absent.sqlite"),
            ]
        )
        assert rc == 2
        assert not (out / "filter_training.jsonl").exists()

    def test_read_only_join_does_not_modify_database(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [_observation(msg_id="m1", outcome="include", category="交易")],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "内容",
                    "timestamp": 100,
                }
            ],
        )
        before = hashlib.sha256(db_path.read_bytes()).hexdigest()
        out = tmp_path / "out"
        assert (
            filter_export.main(
                [
                    "--out",
                    str(out),
                    "--source",
                    "observations",
                    "--observations-dir",
                    str(observations_dir),
                    "--db-path",
                    str(db_path),
                ]
            )
            == 0
        )
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before


def _recorder_message(msg_id: str, name: str, content: str) -> dict[str, Any]:
    return {
        "source": "weflow-legacy", "msg_id": msg_id, "session_id": "room", "group_name": "虚构测试群",
        "sender_id": "person-" + msg_id, "sender_name": name, "content": content, "timestamp": 100,
    }


def _export_recorder(
    tmp_path: Path, messages: list[dict[str, Any]], raw: list[dict[str, Any]],
    observations: list[dict[str, Any]], *, source: str = "both", case_fields: dict[str, Any] | None = None,
) -> Path:
    cases = tmp_path / "cases"
    cases.mkdir()
    case_id = _classify_id([msg["msg_id"] for msg in messages])
    fingerprint = "a1b2c3d4e5f60718"
    case = {
        "id": case_id, "origin": "recorder", "source_kind": "real", "batch_fingerprint": fingerprint,
        "messages": messages, "expected": [{"index": i, "category": "活动通知"} for i in range(len(messages))],
        **(case_fields or {}),
    }
    (cases / "classify.fromweb.json").write_text(json.dumps({"feature": "classify", "cases": [case]}), encoding="utf-8")
    obs_dir = tmp_path / "observations"
    _write_observations(obs_dir, [
        {**_observation(msg_id=row["msg_id"], outcome="include", category="活动通知",
                        case_id=case_id, batch_fingerprint=fingerprint), **row}
        for row in observations
    ])
    db = tmp_path / "raw.sqlite"
    _make_raw_db(db, raw)
    out = tmp_path / "out"
    args = ["--cases-dir", str(cases), "--observations-dir", str(obs_dir), "--db-path", str(db), "--out", str(out)]
    if source != "both":
        args.extend(["--source", source])
    assert filter_export.main(args) == 0
    return out


def _assert_manifest_evidence(records: list[dict[str, Any]], manifest: dict[str, Any]) -> None:
    provenance = [record["provenance"] for record in records]
    assert manifest["records"] == len(records)
    assert manifest["case_ids"] == sorted({p["case_id"] for p in provenance})
    assert manifest["fingerprints"] == sorted({p["batch_fingerprint"] for p in provenance})
    assert manifest["incomplete_evidence_records"] == sum(p["incomplete_evidence"] for p in provenance)
    for field in ("parent_case_ids", "parent_fingerprints", "session_keys", "session_clusters", "evidence_keys"):
        assert manifest[field] == sorted({item for p in provenance for item in p.get(field, [])})


class TestMixedSourcesAndSafety:
    """both 来源合并、PII 自检中止、空集退出码。"""

    @pytest.mark.parametrize("source", ["both", "observations"])
    @pytest.mark.parametrize("ambiguous", [False, True])
    def test_independent_observations_share_case_entities_only(
        self, tmp_path: Path, source: str, ambiguous: bool
    ) -> None:
        mention = "@虚构乙名"
        messages = [
            _recorder_message("first", "虚构乙名" if ambiguous else "虚构甲名", "甲段请找" + mention),
            _recorder_message("last", "虚构乙名", "乙段独立正文"),
        ]
        out = _export_recorder(
            tmp_path, [{**msg, "sender_id": ""} for msg in messages], messages,
            [{"msg_id": "first", "key": mention, "quote": "请找" + mention}, {"msg_id": "last"}], source=source,
        )
        first, last = _read_records(out)
        assert first["input"]["sender_name"] != last["input"]["sender_name"]
        replacement = "[PERSON]" if ambiguous else last["input"]["sender_name"]
        assert first["input"]["content"] == "甲段请找@" + replacement
        assert first["label"]["key"] == "@" + replacement
        assert first["label"]["quote"] == "请找@" + replacement
        assert last["input"]["content"] == "乙段独立正文"
        assert first["input"]["context"] == last["input"]["context"] == []
        assert "虚构乙名" not in json.dumps([first, last], ensure_ascii=False)
        manifest = _read_manifest(out)
        _assert_manifest_evidence([first, last], manifest)
        assert manifest["counts"] == {"cases": 0, "observations": 2}
        assert manifest["skipped"].get("overlapped_by_observation", 0) == (2 if source == "both" else 0)

    def test_only_valid_same_batch_and_case_observations_share_entities(self, tmp_path: Path) -> None:
        primary = _recorder_message("primary", "虚构甲名", "请找@虚构甲名")
        raw = [primary] + [
            _recorder_message(mid, "虚构甲名", "独立正文")
            for mid in ("other-case", "other-batch", "invalid", "untrusted")
        ]
        raw.append({**_recorder_message("foreign", "虚构甲名", "不同会话"), "session_id": "another"})
        out = _export_recorder(tmp_path, [primary], raw, [
            {"msg_id": "other-case", "case_id": _classify_id(["other-case"])},
            {"msg_id": "invalid", "context_msg_ids": ["foreign"]},
            {"msg_id": "untrusted", "origin": "manual"},
            {"msg_id": "primary"},
            {"msg_id": "other-batch", "batch_fingerprint": "abcdefabcdefabcd"},
        ], case_fields={"parent_case_ids": ["parent-sample"]})
        records = _read_records(out)
        other_case, current, other_batch = records
        assert current["input"]["content"] == "请找@" + current["input"]["sender_name"]
        assert current["provenance"]["parent_case_ids"] == ["parent-sample"]
        assert all("parent_case_ids" not in row["provenance"] for row in (other_case, other_batch))
        manifest = _read_manifest(out)
        assert manifest["skipped"]["invalid_context_members"] == 1
        assert manifest["skipped"]["acceptance_case_forbidden"] == 1
        _assert_manifest_evidence(records, manifest)

    def test_case_fallback_and_join_share_entities_in_both_directions(self, tmp_path: Path) -> None:
        messages = [
            _recorder_message("first", "", "用例甲段"),
            _recorder_message("last", "虚构乙名", "乙段@虚构甲名"),
        ]
        raw = [_recorder_message("first", "虚构甲名", "甲段@虚构乙名")]
        out = _export_recorder(tmp_path, messages, raw, [
            {"msg_id": "first", "key": "虚构乙名", "quote": "@虚构乙名"}, {"msg_id": "last"},
        ])
        fallback, joined = _read_records(out)
        assert fallback["input"]["content"] == "乙段@" + joined["input"]["sender_name"]
        assert joined["input"]["content"] == "甲段@" + fallback["input"]["sender_name"]
        assert joined["label"]["quote"] == "@" + fallback["input"]["sender_name"]
        assert joined["label"]["key"] == fallback["input"]["sender_name"]
        assert fallback["input"]["context"] == joined["input"]["context"] == []
        assert _read_manifest(out)["skipped"]["missing_content"] == 1

    @pytest.mark.parametrize("collision", ["parent_case_ids", "parent_fingerprints", "case-member", "observation-member"])
    def test_joined_evidence_matches_manifest_and_disjoint_cli(
        self, tmp_path: Path, collision: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        primary = _recorder_message("primary", "虚构甲名", "活动消息")
        case_msg = dict(primary)
        observation: dict[str, Any] = {"msg_id": "primary", "key": "活动", "quote": "活动消息"}
        raw = [primary]
        fields: dict[str, list[str]] = {}
        evaluation: dict[str, Any] = {
            "id": "independent", "origin": "cards", "source_kind": "real", "batch_fingerprint": "abcdefabcdefabcd",
            "messages": [{**primary, "msg_id": "independent", "session_id": "independent-room"}],
        }
        incomplete = collision.endswith("-member")
        if incomplete:
            case_msg.update(member_msg_ids=["primary", "case-member"], is_burst=True)
            extra = _recorder_message("observation-member", "虚构乙名", "观察上下文")
            raw.append(extra)
            observation["context_msg_ids"] = ["observation-member"]
            # 两个方向各有一侧缺时间戳；合并后即使另一侧有日桶，也不能宣称完整。
            (case_msg if collision == "case-member" else extra)["timestamp"] = 0
            evaluation["messages"][0]["msg_id"] = collision
        else:
            fields[collision] = [evaluation["id" if collision == "parent_case_ids" else "batch_fingerprint"]]
        out = _export_recorder(tmp_path, [case_msg], raw, [observation], case_fields=fields)
        records = _read_records(out)
        assert len(records) == 1 and records[0]["label"]["key"] == "活动"
        prov = records[0]["provenance"]
        manifest = _read_manifest(out)
        assert manifest["counts"] == {"cases": 0, "observations": 1}
        assert manifest["skipped"]["overlapped_by_observation"] == 1
        _assert_manifest_evidence(records, manifest)
        for field, values in fields.items():
            assert prov[field] == values
        if incomplete:
            assert set(prov["evidence_keys"]) == {
                safe_prefixed_hash("mid-", "weflow-legacy|" + mid, hex_len=16)
                for mid in ("primary", "case-member", "observation-member")
            }
        assert prov["incomplete_evidence"] is incomplete
        eval_dir = tmp_path / "evaluation"
        eval_dir.mkdir()
        eval_file = eval_dir / "classify.json"
        for expected in (1, 0):
            eval_file.write_text(json.dumps({"feature": "classify", "cases": [evaluation]}), encoding="utf-8")
            for option, path in (("--training-jsonl", out / "filter_training.jsonl"),
                                 ("--training-manifest", out / "filter_training.jsonl.manifest.json")):
                capsys.readouterr()
                assert eval_denom.main(["--cases-dir", str(eval_dir), option, str(path)]) == expected
                assert ("认证降级" in capsys.readouterr().out) is incomplete
            evaluation.update(id="unrelated", batch_fingerprint="dcbaabcdefabcdef")
            evaluation["messages"][0]["msg_id"] = "unrelated"

    def test_source_both_combines(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_classify_cases(cases_dir)
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [_observation(msg_id="m9", outcome="exclude")],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m9",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u9",
                    "sender_name": "王五",
                    "content": "内容九",
                    "timestamp": 900,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        assert _read_manifest(out)["counts"] == {"cases": 2, "observations": 1}

    def test_source_both_prefers_joined_observation_over_case_record(
        self, tmp_path: Path
    ) -> None:
        # 回归位：同一次 recorder include 既进用例文件 expected，也写观察落盘；
        # both 模式曾各生成一条记录（用例记录缺 key/quote）。按
        # (case_id, source, msg_id) 识别重叠，优先保留 join 成功的观察记录；
        # 观察不可用时仍保留用例记录（另一用例覆盖 manual 来源不受影响）。
        case_id = _classify_id(["m1"])
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "classify",
            "cases": [
                {
                    "id": case_id,
                    "origin": "recorder",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "messages": [
                        {
                            "msg_id": "m1",
                            "content": "周六摄影社招新",
                            "source": "weflow-legacy",
                        }
                    ],
                    "expected": [{"index": 0, "category": "活动通知"}],
                }
            ],
        }
        (cases_dir / "classify.fromweb.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir,
            [
                _observation(
                    msg_id="m1",
                    outcome="include",
                    category="活动通知",
                    key="招新",
                    quote="摄影社招新",
                    case_id=case_id,
                    batch_fingerprint="a1b2c3d4e5f60718",
                )
            ],
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "周六摄影社招新",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(cases_dir),
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 0
        records = _read_records(out)
        assert len(records) == 1
        assert records[0]["label"]["key"] == "招新"
        assert records[0]["label"]["quote"] == "摄影社招新"
        manifest = _read_manifest(out)
        assert manifest["counts"] == {"cases": 0, "observations": 1}
        assert manifest["skipped"]["overlapped_by_observation"] == 1

    def test_pii_self_check_aborts_on_doc_placeholder(self, tmp_path: Path) -> None:
        observations_dir = tmp_path / "observations"
        _write_observations(
            observations_dir, [_observation(msg_id="m1", outcome="include")]
        )
        db_path = tmp_path / "db.sqlite"
        _make_raw_db(
            db_path,
            [
                {
                    "source": "weflow-legacy",
                    "msg_id": "m1",
                    "session_id": "s1",
                    "group_name": "测试群",
                    "sender_id": "u1",
                    "sender_name": "张三",
                    "content": "把密钥换成 <your-api-key> 再发",
                    "timestamp": 100,
                }
            ],
        )
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--source",
                "observations",
                "--observations-dir",
                str(observations_dir),
                "--db-path",
                str(db_path),
            ]
        )
        assert rc == 2
        assert not (out / "filter_training.jsonl").exists()

    def test_no_inputs_exit_two(self, tmp_path: Path) -> None:
        empty_cases = tmp_path / "cases"
        empty_cases.mkdir()
        empty_obs = tmp_path / "obs"
        empty_obs.mkdir()
        out = tmp_path / "out"
        rc = filter_export.main(
            [
                "--out",
                str(out),
                "--cases-dir",
                str(empty_cases),
                "--observations-dir",
                str(empty_obs),
            ]
        )
        assert rc == 2
        assert not (out / "filter_training.jsonl").exists()
