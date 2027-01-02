"""判官训练导出（scripts/export_judge_training.py）的单元测试。

核心回归：导出组装的 messages 与生产判官实际发送的消息**逐字节一致**——
训练样本的 prompt 一旦与生产漂移，SFT 学到的输入格式就与线上不同。逐字节
断言通过 mock `chat` 捕获生产调用参数（不联网、不调 AI）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from briefdesk import attach_judge as ATTACH_ENGINE
from briefdesk.plugins import dedup as dedup_pkg
from briefdesk.plugins import merge as merge_pkg
from briefdesk.plugins.benchmark.schema import card_fields
from briefdesk.plugins.benchmark.store import stable_case_id
from briefdesk.pseudonym import Pseudonymizer, PseudonymLockError
from scripts import export_judge_training as judge_export
from scripts.export_training_common import PIILeakError

DEDUP_ENGINE = dedup_pkg.engine
MERGE_ENGINE = merge_pkg.engine


def _dedup_id(item_msg_id: str, query_msg_id: str) -> str:
    """按导出侧重算口径生成 dedup case id（与 stable_case_id 单点一致）。"""
    return stable_case_id("dedup", [item_msg_id, query_msg_id])


def _merge_id(head_msg_id: str, tail_msg_id: str) -> str:
    return stable_case_id("merge", [head_msg_id, tail_msg_id])


def _write_cases(cases_dir: Path) -> None:
    cases_dir.mkdir(parents=True, exist_ok=True)
    dedup = {
        "feature": "dedup",
        "cases": [
            {
                "id": _dedup_id("item-1", "query-1"),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "items": [
                    {
                        "msg_id": "item-1",
                        "content": "摄影社招新面试，周三下午3点，体育馆",
                        "title": "摄影社招新",
                    }
                ],
                "query": {"msg_id": "query-1", "content": "摄影社周三三点体育馆招新"},
                "expected": {"same": True},
            },
            {
                "id": _dedup_id("item-2", "query-2"),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "items": [{"msg_id": "item-2", "content": "出二手自行车"}],
                "query": {"msg_id": "query-2", "content": "收考研数学书"},
                "expected": {"same": False},
            },
        ],
    }
    merge = {
        "feature": "merge",
        "cases": [
            {
                "id": _merge_id("h1", "t1"),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "head": {"msg_id": "h1", "content": "塔卡沙a6方格团购", "title": "团购"},
                "tail": {"msg_id": "t1", "content": "5本45元，运费aa", "title": "补充"},
                "expected": {"merge": True},
            }
        ],
    }
    title = {
        "feature": "title",
        "cases": [
            {
                "id": "t1",
                "message": {"msg_id": "t", "content": "合并后的内容"},
                "old_title": "旧标题",
                "expected": {"title": "新标题"},
            }
        ],
    }
    for name, payload in (
        ("dedup.json", dedup),
        ("merge.json", merge),
        ("title.json", title),
    ):
        (cases_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


def _load_library(cases_dir: Path):
    return judge_export.load_cases([cases_dir], features=judge_export.TASKS)


def _dedup_case(cases_dir: Path):
    library = _load_library(cases_dir)
    item = library.for_feature("dedup")[0]
    return item.case


def _record_for(
    records: list[dict[str, Any]], task: str
) -> dict[str, Any]:
    return next(record for record in records if record["task"] == task)


class TestPromptSingleSource:
    """导出 prompt 直接来自生产代码：逐字节一致 + 标签解析契约一致。"""

    def test_production_user_message_literal_snapshot(self) -> None:
        # 独立字面量快照：生产函数与导出共用同一定义时，两边一起漂移仍会让
        # 「互相比较」的一致性测试变绿；这里钉死用户消息的逐字节形态（换行、
        # 全角冒号、字段顺序），生产模板一改就必须显式更新快照。
        dedup_user = DEDUP_ENGINE._build_judge_user_message(
            "标题A", "内容A", "标题B", "内容B"
        )
        assert dedup_user == (
            "消息A：\n标题：标题A\n内容：内容A\n\n"
            "消息B：\n标题：标题B\n内容：内容B"
        )
        merge_user = MERGE_ENGINE._build_judge_user_message(
            "标题A", "描述A", "标题B", "描述B"
        )
        assert merge_user == (
            "卡片A（先出现）：\n标题：标题A\n内容：描述A\n\n"
            "卡片B（后出现）：\n标题：标题B\n内容：描述B\n\n"
            "关联线索：发送者=未知；时间差=未知"
        )
        attach_user = ATTACH_ENGINE._build_attach_user_message(
            "头卡标题",
            "头卡描述",
            "后续补充",
            same_sender=True,
            delta_seconds=300,
            is_reply_to_head=True,
        )
        assert attach_user == (
            "活跃头卡：\n标题：头卡标题\n内容：头卡描述\n\n"
            "后续消息：\n内容：后续补充\n\n"
            "关联线索：发送者=同一发送者；时间差=5分钟；引用头卡=是"
        )

    async def test_dedup_messages_byte_equal_to_production(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        library = _load_library(cases_dir)
        records, _counts, _skipped, _fps = judge_export.build_records(library)
        record = _record_for(records, "dedup")
        case = _dedup_case(cases_dir)
        title_a, quote_a = card_fields(case.items[0])
        title_b, quote_b = card_fields(case.query)

        captured: dict[str, Any] = {}

        async def fake_chat(**kwargs: object) -> SimpleNamespace:
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"same": true}'),
                        finish_reason="stop",
                    )
                ]
            )

        monkeypatch.setattr(DEDUP_ENGINE, "chat", fake_chat)
        engine = DEDUP_ENGINE.DedupEngine()
        verdict = await engine._ask_ai(
            DEDUP_ENGINE.CachedItem(
                id="candidate-1", title=title_a, source_quote=quote_a
            ),
            title_b,
            quote_b,
        )
        assert verdict is True
        # 生产发送的 messages 与导出记录的 messages 必须逐字节一致
        assert captured["messages"] == record["messages"]
        user_message = record["messages"][1]["content"]  # type: ignore[index]
        assert user_message.startswith("消息A：\n标题：")
        assert "\n内容：" in user_message
        assert "\n\n消息B：\n标题：" in user_message
        assert record["messages"][0]["content"] is DEDUP_ENGINE.JUDGE_PROMPT  # type: ignore[index]

    async def test_merge_messages_byte_equal_to_production(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        library = _load_library(cases_dir)
        records, _counts, _skipped, _fps = judge_export.build_records(library)
        record = _record_for(records, "merge")
        case = library.for_feature("merge")[0].case
        head_title, head_content = card_fields(case.head)
        tail_title, tail_content = card_fields(case.tail)

        captured: dict[str, Any] = {}

        async def fake_chat(**kwargs: object) -> SimpleNamespace:
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"merge": true}'),
                        finish_reason="stop",
                    )
                ]
            )

        monkeypatch.setattr(MERGE_ENGINE, "chat", fake_chat)
        verdict = await MERGE_ENGINE.judge_merge(
            head_title, head_content, tail_title, tail_content
        )
        assert verdict is True
        assert captured["messages"] == record["messages"]
        message = captured["messages"][1]["content"]
        assert "卡片A（先出现）：" in message
        assert "卡片B（后出现）：" in message

    async def test_merge_long_description_clipped_like_production(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 回归位：生产 judge_merge 会把描述截到 400 字再组装；导出若送全文，
        # 训练样本的 user 消息就与生产实际发送不一致（标签对应不同证据）
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        long_desc = "长描述" * 200  # 600 字，超过 400 截断线
        payload = {
            "feature": "merge",
            "cases": [
                {
                    "id": _merge_id("h", "t"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "head": {"msg_id": "h", "title": "长头卡", "content": long_desc},
                    "tail": {"msg_id": "t", "title": "尾卡", "content": "短尾"},
                    "expected": {"merge": False},
                }
            ],
        }
        (cases_dir / "merge.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        library = _load_library(cases_dir)
        records, _counts, _skipped, _fps = judge_export.build_records(library)
        record = _record_for(records, "merge")
        case = library.for_feature("merge")[0].case
        head_title, head_content = card_fields(case.head)
        tail_title, tail_content = card_fields(case.tail)

        captured: dict[str, Any] = {}

        async def fake_chat(**kwargs: object) -> SimpleNamespace:
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"merge": false}'),
                        finish_reason="stop",
                    )
                ]
            )

        monkeypatch.setattr(MERGE_ENGINE, "chat", fake_chat)
        await MERGE_ENGINE.judge_merge(
            head_title, head_content, tail_title, tail_content
        )
        assert captured["messages"] == record["messages"]
        user = captured["messages"][1]["content"]
        assert long_desc not in user
        assert long_desc[:400] in user

    def test_targets_parse_with_production_parsers(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        # 用源用例的 expected.same 作对照：断言右侧若从导出记录自身的 target
        # 反推，导出器把所有 dedup 标签都写成 true 时测试仍会通过
        source_expected: dict[str, bool] = {}
        for filename in ("dedup.json", "merge.json"):
            payload = json.loads(
                (cases_dir / filename).read_text(encoding="utf-8")
            )
            for case in payload["cases"]:
                expected = case["expected"]
                source_expected[case["id"]] = bool(
                    expected.get("same", expected.get("merge"))
                )
        records, counts, _skipped, _fps = judge_export.build_records(
            _load_library(cases_dir)
        )
        assert counts == {"dedup": 2, "merge": 1, "attach": 0}
        for record in records:
            case_id = record["provenance"]["case_id"]
            if record["task"] == "dedup":
                assert (
                    DEDUP_ENGINE.DedupEngine._parse_same(
                        record["target"], repair=False
                    )
                    is source_expected[case_id]
                )
            else:
                assert MERGE_ENGINE._parse_merge(record["target"], repair=False) is True


class TestRecords:
    """记录结构与幂等：JSONL 字段齐全、空内容跳过、重复导出一致。"""

    def test_jsonl_structure_and_provenance(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        out = tmp_path / "out"
        rc = judge_export.main(
            ["--out", str(out), "--cases-dir", str(cases_dir)]
        )
        assert rc == 0
        path = out / "judge_training.jsonl"
        rows = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert len(rows) == 3
        assert [row["task"] for row in rows] == ["dedup", "dedup", "merge"]
        for row in rows:
            assert set(row) == {"task", "messages", "target", "provenance"}
            assert [message["role"] for message in row["messages"]] == [
                "system",
                "user",
            ]
            provenance = row["provenance"]
            assert set(provenance) == {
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
            assert provenance["feature"] == row["task"]
            # title 用例不导出（标题生成不做窄域微调，只留评测）
            assert row["task"] in ("dedup", "merge", "attach")
        assert "title.json" not in {
            Path(manifest_file["path"]).name
            for manifest_file in json.loads(
                (out / "judge_training.jsonl.manifest.json").read_text(
                    encoding="utf-8"
                )
            )["source_files"]
        }

    def test_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        out = tmp_path / "out"
        rc = judge_export.main(
            ["--out", str(out), "--cases-dir", str(cases_dir), "--dry-run"]
        )
        assert rc == 0
        assert not (out / "judge_training.jsonl").exists()

    @pytest.mark.parametrize("fmt", ["sft", "canonical"])
    def test_registry_failure_preserves_export_pair(
        self, fmt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "user"))
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        # 已有可导出的去重记录，再在合并记录注册时失败，不能写出前半批。
        merge = cases_dir / "merge.json"
        payload = json.loads(merge.read_bytes())
        payload["cases"][0]["head"].update(sender_name="虚构甲", content="不应输出的原文")
        merge.write_text(json.dumps(payload), encoding="utf-8")
        out = tmp_path / "out"
        out.mkdir()
        data = out / "judge_training.jsonl"
        manifest = out / "judge_training.jsonl.manifest.json"
        data.write_bytes(b'{"old": true}\n')
        manifest.write_bytes(b'{"records": 1}\n')
        before = {path: path.read_bytes() for path in out.iterdir()}
        attempts: list[str] = []

        async def fail_alias(
            self: Pseudonymizer, kind: str, identity_key: str, display_name: str
        ) -> str:
            attempts.append(display_name)
            raise PseudonymLockError(f"内部异常详情：{display_name} / {identity_key}")

        monkeypatch.setattr(Pseudonymizer, "alias_for", fail_alias)
        rc = judge_export.main(["--cases-dir", str(cases_dir), "--out", str(out), "--format", fmt])
        assert rc == 2 and attempts == ["虚构甲"]
        captured = capsys.readouterr()
        diagnostic = captured.out + captured.err
        assert "假名注册失败" in diagnostic
        for text in ("Traceback", "虚构甲", "不应输出的原文", "内部异常详情"):
            assert text not in diagnostic
        assert {path: path.read_bytes() for path in out.iterdir()} == before

    def test_idempotent_bytes(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        out = tmp_path / "out"
        assert judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)]) == 0
        first = (out / "judge_training.jsonl").read_bytes()
        assert judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)]) == 0
        assert (out / "judge_training.jsonl").read_bytes() == first

    def test_empty_content_skipped_and_counted(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": _dedup_id("i", "q"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i", "content": ""}],
                    "query": {"msg_id": "q", "content": ""},
                    "expected": {"same": False},
                },
                {
                    "id": _dedup_id("i2", "q2"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i2", "content": "甲内容"}],
                    "query": {"msg_id": "q2", "content": "乙内容"},
                    "expected": {"same": False},
                },
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        assert judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)]) == 0
        rows = (out / "judge_training.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        assert len(rows) == 1
        manifest = json.loads(
            (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"] == {"empty_content": 1}
        assert manifest["records"] == 1

    def test_no_cases_exit_two(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(empty)])
        assert rc == 2
        assert not (out / "judge_training.jsonl").exists()

    def test_bad_case_reported_and_others_exported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        broken = {
            "feature": "dedup",
            "cases": [{"id": "missing-expected"}],
        }
        (cases_dir / "dedup.broken.json").write_text(
            json.dumps(broken, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 0
        printed = capsys.readouterr().out
        assert "非法用例 1 条" in printed
        # 诊断只带文件名/下标/字段路径/错误类型，不回显未校验的用例 id
        assert "dedup.broken.json" in printed
        assert "用例下标 0" in printed
        assert "字段 items" in printed
        assert "missing" in printed
        assert "missing-expected" not in printed

    def test_pii_self_check_aborts(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": _dedup_id("i", "q"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [
                        {
                            "msg_id": "i",
                            "content": "接口密钥填 <your-api-key> 即可",
                            "title": "密钥",
                        }
                    ],
                    "query": {"msg_id": "q", "content": "用哪个密钥"},
                    "expected": {"same": False},
                }
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 2
        assert not (out / "judge_training.jsonl").exists()

    def test_unsafe_case_id_gate_rejects_and_counts(self, tmp_path: Path) -> None:
        # 回归位：手机号冒充的 case id 在标识闸门被拒并计数，同文件的有效用例
        # 正常导出——证明拒绝发生在闸门，而不是「没有可导出记录」提前返回 2
        valid_id = _dedup_id("i", "q")
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": valid_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i", "content": "甲内容"}],
                    "query": {"msg_id": "q", "content": "乙内容"},
                    "expected": {"same": False},
                },
                {
                    "id": "13800138000",  # 不受控标识：整例拒绝并计数
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "a", "content": "丙内容"}],
                    "query": {"msg_id": "b", "content": "丁内容"},
                    "expected": {"same": False},
                },
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 0
        written = (out / "judge_training.jsonl").read_text(encoding="utf-8")
        assert "13800138000" not in written
        assert valid_id in written
        manifest = json.loads(
            (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"]["unsafe_case_id"] == 1

    def test_final_pii_audit_rejects_unsafe_identifier(self) -> None:
        # 回归位：最终 PII 自检独立于标识闸门——含不安全标识符的完整记录直接
        # 送 assert_no_pii 必须抛 PIILeakError。不能靠 CLI 返回 2 间接覆盖：
        # 没有可导出记录时 CLI 在自检之前就已返回。
        record = {
            "task": "dedup",
            "messages": [
                {"role": "system", "content": "系统提示"},
                {"role": "user", "content": "消息A"},
            ],
            "target": '{"same": false}',
            "provenance": {
                "case_id": "13800138000",
                "origin": "manual",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "feature": "dedup",
            },
        }
        with pytest.raises(PIILeakError, match="PII 自检"):
            judge_export.assert_no_pii(record)

    def test_foreign_valid_shaped_id_not_trusted(self, tmp_path: Path) -> None:
        # 回归位：形状合法但非重算值的外来 id（合成号码补 hex）不得授信——
        # 有效用例正常导出，冒充用例整例拒绝并计数
        spoof_id = "case-abc13812345678de"
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        valid_id = _dedup_id("i1", "q1")
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": valid_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i1", "content": "甲内容"}],
                    "query": {"msg_id": "q1", "content": "乙内容"},
                    "expected": {"same": False},
                },
                {
                    "id": spoof_id,
                    "origin": "cards",
                    "items": [{"msg_id": "i2", "content": "丙内容"}],
                    "query": {"msg_id": "q2", "content": "丁内容"},
                    "expected": {"same": False},
                },
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 0
        written = (out / "judge_training.jsonl").read_text(encoding="utf-8")
        assert spoof_id not in written
        assert valid_id in written
        manifest = json.loads(
            (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"]["unsafe_case_id"] == 1
        assert valid_id in written  # 真实重算 id 不误杀

    def test_recomputed_id_with_long_digit_run_skipped(
        self, tmp_path: Path
    ) -> None:
        # 回归位：重算一致也不能绕过形状闸门——真实 stable_case_id 恰含 12 位
        # 连续数字段时按最终口径整例跳过计 unsafe_case_id（同一查表算法，
        # 重算值两次一致只是说明它确实是派生 id，不改变闸门判定）
        def _find_long_digit_pair() -> tuple[str, str, str]:
            for n in range(5000):
                item_id, query_id = f"i{n}", f"q{n}"
                candidate = stable_case_id("dedup", [item_id, query_id])
                if re.search(r"[0-9]{11,}", candidate):
                    return item_id, query_id, candidate
            raise AssertionError("未找到含长数字段的派生 id（查表范围过小）")

        item_id, query_id, long_id = _find_long_digit_pair()
        assert long_id == stable_case_id("dedup", [item_id, query_id])
        normal_id = _dedup_id("ok1", "ok2")
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": normal_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "ok1", "content": "甲内容"}],
                    "query": {"msg_id": "ok2", "content": "乙内容"},
                    "expected": {"same": False},
                },
                {
                    "id": long_id,
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": item_id, "content": "丙内容"}],
                    "query": {"msg_id": query_id, "content": "丁内容"},
                    "expected": {"same": False},
                },
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 0
        written = (out / "judge_training.jsonl").read_text(encoding="utf-8")
        assert long_id not in written
        manifest = json.loads(
            (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"]["unsafe_case_id"] == 1

    def test_foreign_valid_shaped_fingerprint_skipped(
        self, tmp_path: Path
    ) -> None:
        # 同形指纹（16 位 hex 但含 11 位连续数字）不转换、也不输出：整例跳过
        # 并计 unsafe_fingerprint；合法指纹用例照常导出且 provenance 与源文件
        # 逐字节相同
        spoof_fingerprint = "abc13812345678de"
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": _dedup_id("i", "q"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i", "content": "甲内容"}],
                    "query": {"msg_id": "q", "content": "乙内容"},
                    "expected": {"same": False},
                },
                {
                    "id": _dedup_id("i2", "q2"),
                    "origin": "cards",
                    "batch_fingerprint": spoof_fingerprint,
                    "items": [{"msg_id": "i2", "content": "丙内容"}],
                    "query": {"msg_id": "q2", "content": "丁内容"},
                    "expected": {"same": False},
                },
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 0
        written = (out / "judge_training.jsonl").read_text(encoding="utf-8")
        assert spoof_fingerprint not in written
        rows = [json.loads(line) for line in written.splitlines()]
        assert rows[0]["provenance"]["batch_fingerprint"] == "a1b2c3d4e5f60718"
        manifest = json.loads(
            (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["skipped"]["unsafe_fingerprint"] == 1
        assert spoof_fingerprint not in manifest["fingerprints"]

    def test_provenance_matches_source_file_bytes(self, tmp_path: Path) -> None:
        # 训练记录的 case id / 指纹必须与来源用例文件逐字节相同（不重映射）
        # （不重映射），评测侧 --training-ids/--training-fingerprints 才成立
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        out = tmp_path / "out"
        assert judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)]) == 0
        source_by_id: dict[str, dict[str, Any]] = {}
        for filename in ("dedup.json", "merge.json"):
            source = json.loads(
                (cases_dir / filename).read_text(encoding="utf-8")
            )
            for case in source["cases"]:
                source_by_id[case["id"]] = case
        rows = [
            json.loads(line)
            for line in (out / "judge_training.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        for row in rows:
            provenance = row["provenance"]
            source_case = source_by_id[provenance["case_id"]]
            assert provenance["case_id"] == source_case["id"]
            assert (
                provenance["batch_fingerprint"]
                == source_case["batch_fingerprint"]
            )

    def test_split_residue_in_full_judge_message_aborts(
        self, tmp_path: Path
    ) -> None:
        # 回归位：自检跑在最终 judge messages 上——带 ASCII 前文的占位符残片
        # 必须在完整 user 消息里被识别并中止
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        payload = {
            "feature": "dedup",
            "cases": [
                {
                    "id": _dedup_id("i", "q"),
                    "origin": "cards",
                    "batch_fingerprint": "a1b2c3d4e5f60718",
                    "items": [{"msg_id": "i", "content": "甲内容"}],
                    "query": {
                        "msg_id": "q",
                        "content": (
                            "note: abcdefghij[PHONE]klmno[EMAIL]pqrstuvwxy"
                        ),
                    },
                    "expected": {"same": False},
                }
            ],
        }
        (cases_dir / "dedup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        out = tmp_path / "out"
        rc = judge_export.main(["--out", str(out), "--cases-dir", str(cases_dir)])
        assert rc == 2
        assert not (out / "judge_training.jsonl").exists()

    def test_output_path_in_repo_rejected(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_cases(cases_dir)
        rc = judge_export.main(
            [
                "--out",
                str(Path(__file__).resolve().parents[1] / "tmp_judge_export"),
                "--cases-dir",
                str(cases_dir),
            ]
        )
        assert rc == 2


def _write_multi_item_cases(cases_dir: Path, *, expected_same: bool) -> None:
    cases_dir.mkdir()
    payload = {
        "feature": "dedup",
        "cases": [
            {
                "id": _dedup_id("i1", "q"),
                "origin": "cards",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "items": [
                    {"msg_id": "i1", "content": "甲内容"},
                    {"msg_id": "i2", "content": "乙内容"},
                ],
                "query": {"msg_id": "q", "content": "丙内容"},
                "expected": {"same": expected_same},
            }
        ],
    }
    (cases_dir / "dedup.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def test_multi_item_positive_case_skipped(tmp_path: Path) -> None:
    # 回归位：正例只声明「与某个候选重复」，没声明是哪一条——把第一条候选标成
    # same=true 会制造错误训练真值，必须跳过并计数
    cases_dir = tmp_path / "cases"
    _write_multi_item_cases(cases_dir, expected_same=True)
    records, counts, skipped, _fps = judge_export.build_records(
        _load_library(cases_dir)
    )
    assert records == []
    assert counts["dedup"] == 0
    assert skipped == {"multi_item_positive_ambiguous": 1}


def test_multi_item_negative_case_exports_first_candidate(tmp_path: Path) -> None:
    # 负例整批判为不同 → 与每个候选都不同，逐候选真值无歧义；只导第一条并
    # 计数被忽略的候选
    cases_dir = tmp_path / "cases"
    _write_multi_item_cases(cases_dir, expected_same=False)
    records, counts, skipped, _fps = judge_export.build_records(
        _load_library(cases_dir)
    )
    assert counts["dedup"] == 1
    assert skipped["extra_items_ignored"] == 1
    user = records[0]["messages"][1]["content"]  # type: ignore[index]
    assert "甲内容" in user
    assert "乙内容" not in user


def test_unstamped_cases_use_loader_derived_fingerprint(tmp_path: Path) -> None:
    # 回归位：手写/示例用例没有 batch_fingerprint 戳记；只读原始字段会把整批
    # 计成 unsafe_fingerprint 并让命令返回 2。缺失时用加载器按来源文件派生的
    # 稳定指纹，非空但不安全的显式指纹仍拒绝（另一用例覆盖）。
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    dedup_payload = {
        "feature": "dedup",
        "cases": [
            {
                "id": _dedup_id("i", "q"),
                "origin": "cards",
                "items": [{"msg_id": "i", "content": "甲内容"}],
                "query": {"msg_id": "q", "content": "乙内容"},
                "expected": {"same": False},
            }
        ],
    }
    merge_payload = {
        "feature": "merge",
        "cases": [
            {
                "id": _merge_id("h", "t"),
                "origin": "cards",
                "head": {"msg_id": "h", "content": "头内容"},
                "tail": {"msg_id": "t", "content": "尾内容"},
                "expected": {"merge": True},
            }
        ],
    }
    (cases_dir / "dedup.json").write_text(
        json.dumps(dedup_payload, ensure_ascii=False), encoding="utf-8"
    )
    (cases_dir / "merge.json").write_text(
        json.dumps(merge_payload, ensure_ascii=False), encoding="utf-8"
    )
    library = _load_library(cases_dir)
    records, counts, skipped, fingerprints = judge_export.build_records(library)
    assert counts == {"dedup": 1, "merge": 1, "attach": 0}
    assert skipped == {}
    by_id = {item.case.id: item for item in library.cases}
    for record in records:
        provenance = record["provenance"]
        source = by_id[provenance["case_id"]]
        assert provenance["batch_fingerprint"] == source.batch_fingerprint
        assert source.batch_fingerprint
    assert sorted(fingerprints.batch_fingerprints) == sorted(
        item.batch_fingerprint for item in library.cases
    )


def test_package_examples_export(tmp_path: Path) -> None:
    # 回归位：用户用例目录为空时默认扫描落到包内示例；示例没有
    # batch_fingerprint，修复前默认导出与 --dry-run 都把 6 条全跳过并返回 2
    from briefdesk.plugins.benchmark.store import PACKAGE_CASES_DIR

    out = tmp_path / "out"
    rc = judge_export.main(
        ["--out", str(out), "--cases-dir", str(PACKAGE_CASES_DIR)]
    )
    assert rc == 0
    path = out / "judge_training.jsonl"
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").split("\n")
        if line
    ]
    assert len(rows) == 10
    assert {row["provenance"]["feature"] for row in rows} == {"dedup", "merge", "attach"}
    manifest = json.loads(
        (out / "judge_training.jsonl.manifest.json").read_text(encoding="utf-8")
    )
    assert "unsafe_fingerprint" not in manifest["skipped"]
    assert all(row["provenance"]["batch_fingerprint"] for row in rows)


def test_merge_secret_crossing_clip_boundary_scrubbed_before_clip(
    tmp_path: Path,
) -> None:
    # 回归位：无前缀高熵密钥横跨生产 400 字截断线时，必须先对完整描述脱敏、
    # 再截断；先截断会把密钥切成 <32 字符残片，既不再触发高熵规则也没有
    # [TOKEN] 占位符可供识别。
    token = "9fK2mQ7xR4tY8pL1zN6wB3vC5dH0jS2gA7eU4iO9kM"
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    payload = {
        "feature": "merge",
        "cases": [
            {
                "id": _merge_id("h", "t"),
                "origin": "cards",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "head": {
                    "msg_id": "h",
                    "title": "头卡",
                    "content": "长" * 390 + token + "尾",
                },
                "tail": {"msg_id": "t", "title": "尾卡", "content": "短尾"},
                "expected": {"merge": False},
            }
        ],
    }
    (cases_dir / "merge.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    records, counts, _skipped, _fps = judge_export.build_records(
        _load_library(cases_dir)
    )
    assert counts == {"dedup": 0, "merge": 1, "attach": 0}
    user = records[0]["messages"][1]["content"]  # type: ignore[index]
    assert "[TOKEN]" in user
    assert token[:10] not in user  # 截断残片不得漏出
    # 未命中脱敏规则的长描述仍按生产 400 字截断（本用例只剩占位符与前后文）
    assert len(user) < 1000


def test_out_must_not_overwrite_source_case(tmp_path: Path) -> None:
    # 回归位：--out 指向本次扫描的用例文件时会先读后覆盖，命令仍返回 0——
    # 下一次扫描已读不到原始用例。暂存前按数据/manifest 目标与输入文件比对拒绝。
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    payload = {
        "feature": "dedup",
        "cases": [
            {
                "id": _dedup_id("i", "q"),
                "origin": "cards",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "items": [{"msg_id": "i", "content": "甲内容"}],
                "query": {"msg_id": "q", "content": "乙内容"},
                "expected": {"same": False},
            }
        ],
    }
    source = cases_dir / "dedup.json"
    source.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    original = source.read_bytes()
    rc = judge_export.main(["--out", str(source), "--cases-dir", str(cases_dir)])
    assert rc == 2
    assert source.read_bytes() == original
    assert not (cases_dir / "dedup.json.manifest.json").exists()
