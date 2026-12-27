"""scripts/eval_denominators.py 的单元测试（临时目录，不触真实用例）。"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from briefdesk.plugins.benchmark.schema import canonical_case_digest
from scripts import eval_denominators
from scripts.eval_denominators import (
    acceptance_denominator,
    acceptance_denominator_detailed,
    check_disjoint,
    collect_cases,
    comparison_denominator,
    load_training_ids,
    main,
    summarize,
)


def _write_dataset(
    path: Path, feature: str, cases: list[dict[str, object]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"feature": feature, "cases": cases}, ensure_ascii=False),
        encoding="utf-8",
    )


def test_collect_cases_flattens_and_skips_bad(tmp_path: Path) -> None:
    _write_dataset(
        tmp_path / "a" / "classify.fromweb.json",
        "classify",
        [
            {"id": "c1", "origin": "cards", "batch_fingerprint": "fp1"},
            {"id": "c2", "origin": "manual"},
        ],
    )
    _write_dataset(
        tmp_path / "a" / "dedup.json",
        "dedup",
        [{"id": "d1", "origin": "recorder", "batch_fingerprint": "fp2"}],
    )
    (tmp_path / "a" / "broken.json").write_text("not json", encoding="utf-8")
    (tmp_path / "a" / "x.tmp").write_text("{}", encoding="utf-8")
    cases, seen_files, bad_files = collect_cases([tmp_path / "a", tmp_path / "missing"])
    assert {c["id"] for c in cases} == {"c1", "c2", "d1"}
    assert all(c.get("_file") for c in cases)
    assert seen_files == 3  # broken.json 计入扫描数（x.tmp 不匹配 glob）
    assert bad_files == 1


def test_collect_cases_legacy_fromweb_defaults_to_cards(
    tmp_path: Path,
) -> None:
    # 回归位：字段出现前的存量 fromweb 文件无 origin 键——这些用例的期望
    # 来自管道自身判定，按来源文件名缺省为 cards，绝不冒充人工核对混进
    # 验收分母（曾因缺省 manual 整批误入验收分母）
    _write_dataset(
        tmp_path / "cases" / "classify.fromweb.json",
        "classify",
        [{"id": "old-1"}, {"id": "old-2", "origin": "manual"}],
    )
    cases, _seen, _bad = collect_cases([tmp_path / "cases"])
    by_id = {c["id"]: c for c in cases}
    assert by_id["old-1"]["origin"] == "cards"
    assert by_id["old-2"]["origin"] == "manual"  # 显式 origin 永不被缺省覆盖


def test_unmarked_non_fromweb_files_excluded_from_denominator(
    tmp_path: Path,
) -> None:
    # 回归位：无 origin 键的非 fromweb 文件（手写/示例模板）归 unmarked、
    # 不入验收分母——无法证明经过人工核对的数据 fail-open 进分母会让
    # 指标虚高（宁可分母偏小也不掺假）
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [{"id": "e1"}, {"id": "m1", "origin": "manual", "source_kind": "real"}],
    )
    cases, _seen, _bad = collect_cases([tmp_path / "cases"])
    by_id = {c["id"]: c for c in cases}
    assert by_id["e1"]["origin"] == "unmarked"
    assert {c["id"] for c in acceptance_denominator(cases)} == {"m1"}


def test_load_dataset_file_bad_encoding_and_json(tmp_path: Path) -> None:
    # 读取侧兜底回归位：坏编码/坏 JSON → 含路径与原因的 DatasetError
    #（CLI 面对坏文件应收到可操作的错误信息，而非裸 UnicodeDecodeError）
    from briefdesk.plugins.benchmark.schema import DatasetError, load_dataset_file

    gbk_file = tmp_path / "dedup.json"
    gbk_file.write_bytes('{"note": "中文"}'.encode("gbk"))
    with pytest.raises(DatasetError, match="UTF-8"):
        load_dataset_file(gbk_file)
    bad_json = tmp_path / "dedup2.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(DatasetError, match="JSON"):
        load_dataset_file(bad_json)


def test_summarize_groups_by_feature_origin_fingerprint() -> None:
    cases: list[dict[str, object]] = [
        {"feature": "classify", "origin": "cards", "batch_fingerprint": "fp1"},
        {"feature": "classify", "origin": "cards", "batch_fingerprint": "fp1"},
        {"feature": "dedup", "origin": "manual", "batch_fingerprint": ""},
    ]
    groups = summarize(cases)
    assert ("classify", "cards", "fp1", 2) in groups
    assert ("dedup", "manual", "", 1) in groups


def test_acceptance_denominator_only_manual() -> None:
    # collect_cases 已按来源文件名补过缺省：这里只测筛选取值本身
    # （无 origin 键的用例不该出现——fromweb 补 cards、其余补 manual）
    cases: list[dict[str, object]] = [
        {"id": "m", "origin": "manual", "source_kind": "real"},
        {"id": "m-unk", "origin": "manual", "source_kind": "unknown"},
        {"id": "m-syn", "origin": "manual", "source_kind": "synthetic"},
        {"id": "c", "origin": "cards", "source_kind": "real"},
        {"id": "s", "origin": "synthetic", "source_kind": "synthetic"},
    ]
    kept = acceptance_denominator(cases)
    assert {c["id"] for c in kept} == {"m"}


@pytest.mark.parametrize("damage", ["missing", "empty", "self"])
def test_verified_changed_head_excludes_reapproved_parent_despite_damaged_mapping(
    damage: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.mark_benchmark_manual import build_manual_case, case_content_digest
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness,
    )

    _, manual, source, edited = TestReviewReapprovalAndCompleteness.approved_changed_head(
        tmp_path, monkeypatch
    )
    log = manual / "annotations.log"
    row = json.loads(log.read_bytes())
    del row["original_ids"]
    if damage != "missing":
        row["original_ids"] = {} if damage == "empty" else {edited["id"]: edited["id"]}

    # 模拟旧审批工具已经将变化后的源再次写入，两个落盘摘要都能通过核验。
    source["note"] = "源候选再次变化"
    parent = build_manual_case("attach", source)
    target = json.loads((manual / "attach.json").read_bytes())["cases"][0]
    _write_dataset(manual / "attach.json", "attach", [parent, target])
    cid = source["id"]
    second = {
        "digest_version": 2, "ids": [cid], "case_features": {cid: "attach"},
        "content_digests": {cid: canonical_case_digest("attach", parent)},
        "source_digests": {cid: case_content_digest(source)}, "actions": {cid: "approve"},
    }
    log.write_text(json.dumps(row) + "\n" + json.dumps(second), encoding="utf-8")
    cases, _, _ = collect_cases([manual])
    kept, stats = acceptance_denominator_detailed(cases, verify_audit=True)
    assert [c["id"] for c in kept] == [edited["id"]]
    assert stats["superseded_parents"] == 1 and stats["audit_digest_mismatch"] == 0

    # 最终摘要已失效的目标无权排除源；只含功能与摘要的历史行仍能核验。
    target["note"] = "未经核定的修改"
    _write_dataset(manual / "attach.json", "attach", [parent, target])
    minimal = {key: second[key] for key in ("digest_version", "case_features", "content_digests")}
    log.write_text(json.dumps(row) + "\n" + json.dumps(minimal), encoding="utf-8")
    cases, _, _ = collect_cases([manual])
    assert [c["id"] for c in acceptance_denominator(cases, verify_audit=True)] == [cid]


@pytest.mark.parametrize("changed,minimal", [(False, False), (True, False), (True, True)])
def test_multi_parent_conflict_quarantines_both_verified_targets(
    changed: bool, minimal: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.mark_benchmark_manual import build_manual_case, case_content_digest
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness,
    )

    _, manual, source, target = TestReviewReapprovalAndCompleteness.approved_inherited_head(tmp_path, monkeypatch)
    log = manual / "annotations.log"
    row = json.loads(log.read_bytes())
    row["original_ids"][target["id"]] = "earlier"
    if minimal:
        row = {key: row[key] for key in ("digest_version", "case_features", "content_digests")}
    if changed:
        source["note"] = "重新导出后再次核定"
    # 旧工具已再次批准源；继承来的父项是另一条候选消息，不应被隔离。
    inherited = {
        **source, "id": "earlier", "parent_case_ids": [],
        "candidate": {**source["candidate"], "msg_id": "different-query"},
    }
    parents = [build_manual_case("attach", case) for case in (source, inherited)]
    second = {
        "digest_version": 2, "features": ["attach"], "ids": [c["id"] for c in parents],
        "content_digests": {c["id"]: canonical_case_digest("attach", c) for c in parents},
        "source_digests": {c["id"]: case_content_digest(c) for c in (source, inherited)},
        "actions": {c["id"]: "approve" for c in parents},
    }
    log.write_text(json.dumps(row) + "\n" + json.dumps(second), encoding="utf-8")
    _write_dataset(manual / "attach.json", "attach", [*parents, target])
    cases, _, _ = collect_cases([manual])
    assert len(cases) == 3
    for ordered in (cases, cases[::-1]):
        kept, stats = acceptance_denominator_detailed(ordered, verify_audit=True)
        assert [case["id"] for case in kept] == ["earlier"]
        assert stats["lineage_conflicts"] == 2
        assert stats["superseded_parents"] == stats["audit_digest_mismatch"] == stats["unaudited_manual"] == 0


def test_edited_attach_preserves_inherited_parent_with_different_candidate(tmp_path: Path) -> None:
    parent: dict[str, object] = {
        "id": "earlier", "origin": "manual", "source_kind": "real",
        "head": {"msg_id": "head", "content": "虚构头卡"},
        "candidate": {"msg_id": "first", "content": "第一条补充"},
        "expected": {"attach": True},
    }
    edited: dict[str, object] = {
        **parent, "id": "current", "parent_case_ids": ["earlier"],
        "candidate": {"msg_id": "second", "content": "第二条补充"},
    }
    _write_dataset(tmp_path / "attach.json", "attach", [parent, edited])
    audit = {
        "digest_version": 2, "features": ["attach"],
        "content_digests": {c["id"]: canonical_case_digest("attach", c) for c in (parent, edited)},
        "actions": {"earlier": "approve", "current": "edit_approve"},
    }
    (tmp_path / "annotations.log").write_text(json.dumps(audit), encoding="utf-8")
    cases, _, _ = collect_cases([tmp_path])
    assert acceptance_denominator(cases, verify_audit=True) == cases


@pytest.mark.parametrize("ids", ["case", {"case": True}, [["case"]], ["other"], ["case", "case"]])
def test_latest_final_id_list_must_match_digests(tmp_path: Path, ids: object) -> None:
    from scripts.eval_denominators import load_audit_digests

    log = tmp_path / "annotations.log"
    row = {"digest_version": 2, "case_features": {"case": "attach"}, "content_digests": {"case": "digest"}}
    good, bad = json.dumps(row), json.dumps({**row, "ids": ids})
    log.write_text(good + "\n" + bad, encoding="utf-8")
    assert load_audit_digests([log]) == ({}, 0, 1)
    log.write_text(bad + "\n" + good, encoding="utf-8")
    assert load_audit_digests([log]) == ({("attach", "case"): {"digest"}}, 0, 0)


def test_check_disjoint_flags_any_origin() -> None:
    cases: list[dict[str, object]] = [
        {"id": "a", "origin": "cards", "batch_fingerprint": "fp-shared"},
        {"id": "b", "origin": "manual", "batch_fingerprint": "fp-ok"},
        {"id": "c", "batch_fingerprint": ""},  # 无指纹不参与校验
    ]
    violations = check_disjoint(cases, {"fp-shared"})
    assert len(violations) == 1
    assert "a" in violations[0]
    assert check_disjoint(cases, {"fp-other"}) == []


def test_main_mutual_exclusion_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_dataset(
        tmp_path / "cases" / "classify.fromweb.json",
        "classify",
        [{"id": "c1", "origin": "cards", "batch_fingerprint": "fp-leak"}],
    )
    cases_dir = str(tmp_path / "cases")

    # 泄漏 → 1
    code = main(
        ["--cases-dir", cases_dir, "--training-fingerprints", "fp-leak,fp-x"]
    )
    assert code == 1
    # 干净 → 0
    code = main(
        ["--cases-dir", cases_dir, "--training-fingerprints", "fp-x"]
    )
    assert code == 0

    # @文件清单
    fp_file = tmp_path / "fps.txt"
    fp_file.write_text("fp-leak\n", encoding="utf-8")
    code = main(["--cases-dir", cases_dir, "--training-fingerprints", f"@{fp_file}"])
    assert code == 1

    # 清单不可读 → 2
    code = main(
        ["--cases-dir", cases_dir, "--training-fingerprints", f"@{tmp_path / 'nope.txt'}"]
    )
    assert code == 2


def test_main_empty_result_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 防假绿：扫不到用例 / 验收分母为空都按错误退出（exit 0 + 「通过」
    # 会把「扫不到」伪装成「校验通过」）
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    code = main(["--cases-dir", str(empty_dir), "--training-fingerprints", "fp-x"])
    out = capsys.readouterr().out
    assert code == 2
    assert "未扫描到任何用例" in out

    _write_dataset(
        tmp_path / "cases" / "classify.fromweb.json",
        "classify",
        [{"id": "c1", "origin": "cards", "batch_fingerprint": "fp-leak"}],
    )
    code = main(
        [
            "--cases-dir", str(tmp_path / "cases"),
            "--training-fingerprints", "fp-x",
            "--acceptance-only",
        ]
    )
    out = capsys.readouterr().out
    assert code == 2
    assert "验收分母为空" in out


def test_main_acceptance_only_filters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [
            {
                "id": "m1",
                "origin": "manual",
                "source_kind": "real",
                "batch_fingerprint": "fp-clean",
            },
            {
                "id": "c1",
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "fp-leak",
            },
        ],
    )
    # 验收分母只含 manual：cards 的泄漏用例被滤掉后校验通过（manual 用例
    # 指纹干净）；不加 --acceptance-only 时同样输入必须失败（对照断言在上一用例）
    code = main(
        [
            "--cases-dir", str(tmp_path / "cases"),
            "--training-fingerprints", "fp-leak",
            "--acceptance-only",
            "--no-audit-check",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "防泄漏互斥校验通过" in out
    assert "认证降级" in out and "全证据防泄漏互斥校验通过" not in out


# ── 对照实验分母（origin=recorder，剔除入训同源）──


def test_comparison_denominator_selects_recorder_and_excludes() -> None:
    cases: list[dict[str, object]] = [
        {"id": "r-train", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-train"},
        {"id": "r-id", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-eval"},
        {"id": "r-keep", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-eval2"},
        {"id": "r-unk", "origin": "recorder", "source_kind": "unknown", "batch_fingerprint": "fp-eval3"},
        {"id": "man", "origin": "manual", "source_kind": "real", "batch_fingerprint": "fp-clean"},
        {"id": "cards", "origin": "cards", "source_kind": "real", "batch_fingerprint": ""},
    ]
    kept = comparison_denominator(
        cases,
        exclude_fingerprints={"fp-train"},
        exclude_ids={"r-id"},
    )
    assert [case["id"] for case in kept] == ["r-keep"]
    # 不提供剔除清单时保留全部 real recorder 用例（调用方打印警告）
    assert len(comparison_denominator(cases)) == 3
    # 空指纹不参与比对（无法证明同源，也不能凭空值判泄漏）
    assert [
        case["id"]
        for case in comparison_denominator(
            [{"id": "x", "origin": "recorder", "source_kind": "real"}]
        )
    ] == ["x"]


def test_collect_cases_keeps_same_id_across_origins(tmp_path: Path) -> None:
    # store 的合并键是 (origin, id)，同一 id 的 cards 与 recorder 用例合法共存。
    # 默认去重键 (feature, id) 保持既有验收采集口径（首个胜出）；对照模式把
    # origin 纳入键，避免后出现的 recorder 来源被当成重复丢掉。
    _write_dataset(
        tmp_path / "cases" / "classify.fromweb.json",
        "classify",
        [
            {"id": "same-id", "origin": "cards", "source_kind": "real", "batch_fingerprint": "fp-cards"},
            {"id": "same-id", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-rec"},
        ],
    )
    default_cases, _seen, _bad = collect_cases([tmp_path / "cases"])
    assert [case["origin"] for case in default_cases] == ["cards"]
    cases, _seen, _bad = collect_cases([tmp_path / "cases"], keep_origins=True)
    assert sorted(str(case["origin"]) for case in cases) == ["cards", "recorder"]
    kept = comparison_denominator(cases)
    assert [(case["origin"], case["batch_fingerprint"]) for case in kept] == [
        ("recorder", "fp-rec")
    ]


def test_acceptance_dedupe_baseline_unchanged(tmp_path: Path) -> None:
    # 回归位：对照模式的跨来源保留不能改变验收口径。基线按 (feature, id)
    # 去重、cards 在前时 manual 同 id 被丢掉 → 验收分母为空、exit 2。
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [
            {"id": "same-id", "origin": "cards", "batch_fingerprint": "fp-cards"},
            {"id": "same-id", "origin": "manual", "batch_fingerprint": "fp-manual"},
        ],
    )
    cases = collect_cases([tmp_path / "cases"])[0]
    assert acceptance_denominator(cases) == []
    code = main(["--cases-dir", str(tmp_path / "cases"), "--acceptance-only"])
    assert code == 2


def test_load_training_ids_variants(tmp_path: Path) -> None:
    cli = Path(tmp_path / "ids.jsonl")
    cli.write_text(
        '{"task": "filter", "provenance": {"case_id": "case-a"}}\n'
        '{"id": "case-b"}\n'
        "plain-case-c\n",
        encoding="utf-8",
    )
    assert load_training_ids(f"@{cli}") == {"case-a", "case-b", "plain-case-c"}
    assert load_training_ids("x,y") == {"x", "y"}


def test_load_training_ids_keeps_json_scalar_lines(tmp_path: Path) -> None:
    # 回归位：纯 ID 行若恰好是合法 JSON 标量（true/false/null/数字），
    # json.loads 得到非 str/非 dict 值——曾被静默丢弃。这些字符串本身符合
    # 受支持的手写 ID 形状（逗号参数也保留它们），同一入训 ID 改用 @文件
    # 提供时不得重新进入对照分母。
    id_file = tmp_path / "ids.txt"
    id_file.write_text(
        "true\nfalse\nnull\n12345\ncase-b\n", encoding="utf-8"
    )
    assert load_training_ids(f"@{id_file}") == {
        "true",
        "false",
        "null",
        "12345",
        "case-b",
    }


def test_load_training_ids_u2028_keeps_record_boundary(tmp_path: Path) -> None:
    # 回归位：训练记录正文含 U+2028 时，splitlines 会把一条完整 JSONL 记录
    # 切成碎片，provenance.case_id 不在任何碎片里——该 ID 静默漏出排除集合，
    # 同源评测用例重新进入对照分母。
    record = {
        "task": "filter",
        "input": {"content": "第一行\u2028第二行"},
        "provenance": {"case_id": "case-a"},
    }
    id_file = tmp_path / "training.jsonl"
    id_file.write_text(
        json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    assert load_training_ids(f"@{id_file}") == {"case-a"}


def _training_provenance() -> dict[str, object]:
    return {
        "case_id": "training", "batch_fingerprint": "aaaa1111bbbb2222",
        "parent_case_ids": ["ancestor"], "parent_fingerprints": ["abcdabcdabcdabcd"],
        "evidence_keys": ["mid-abcdefabcdefabcd"], "session_keys": ["sess-abcdefabcdefabcd"],
        "session_clusters": ["sc-abcdefabcdef"], "incomplete_evidence": False,
    }


@pytest.fixture
def comparison_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    case_file = tmp_path / "cases" / "classify.json"
    _write_dataset(case_file, "classify", [{
        "id": "evaluation", "origin": "recorder", "source_kind": "real",
        "batch_fingerprint": "cccc3333dddd4444",
        "messages": [{"msg_id": "eval", "session_id": "eval", "timestamp": 100, "content": "测试"}],
        "expected": [],
    }])
    prov = _training_provenance()
    training = tmp_path / "training.jsonl"
    training.write_text(json.dumps({"provenance": prov}) + "\n", encoding="utf-8")
    manifest = tmp_path / "training.jsonl.manifest.json"
    manifest.write_text(json.dumps({
        "evidence_version": 2, "records": 1, "incomplete_evidence_records": 0,
        "case_ids": [prov["case_id"]], "fingerprints": [prov["batch_fingerprint"]],
        **{key: value for key, value in prov.items() if isinstance(value, list)},
    }), encoding="utf-8")
    return case_file, training, manifest


def _assert_no_export(
    args: list[str], out: Path, capsys: pytest.CaptureFixture[str], reason: str,
) -> None:
    for previous in (None, b"old output\r\n"):
        if previous is not None:
            out.write_bytes(previous)
        assert main([*args, "--out", str(out)]) == 2
        text = capsys.readouterr().out
        assert reason in text and "全证据防泄漏互斥校验通过" not in text
        assert "清单已写入" not in text
        if previous is None:
            assert not out.exists()
        else:
            assert out.read_bytes() == previous


@pytest.mark.parametrize("field,bad", [
    ("case_ids", []), ("case_ids", [""]), ("case_ids", ["   "]), ("case_ids", ["training", ""]),
    ("case_ids", None), ("fingerprints", None), ("fingerprints", []), ("fingerprints", [" "]),
    ("fingerprints", ["not-a-fingerprint"]), ("evidence_version", 2.0),
    ("evidence_keys", ["not-a-message"]), ("session_keys", None), ("session_clusters", [1]),
    ("parent_case_ids", None), ("parent_fingerprints", "bad"), ("records", True),
])
def test_damaged_manifest_cannot_use_parent_or_other_file_as_primary(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    field: str, bad: object, tmp_path: Path,
) -> None:
    case, training, manifest = comparison_inputs
    data = json.loads(manifest.read_bytes())
    data[field] = bad
    manifest.write_text(json.dumps(data), encoding="utf-8")
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-manifest", str(manifest)]
    assert main(args) == 2
    assert field in capsys.readouterr().out
    _assert_no_export([*args, "--training-jsonl", str(training)], tmp_path / "out.jsonl", capsys, field)


@pytest.mark.parametrize("missing", ["case_ids", "fingerprints", "evidence_version"])
def test_partial_manifest_keeps_collision_checks_but_cannot_export(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    missing: str, tmp_path: Path,
) -> None:
    case, _, manifest = comparison_inputs
    data = json.loads(manifest.read_bytes())
    del data[missing]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    args = ["--cases-dir", str(case.parent), "--training-manifest", str(manifest)]
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "认证降级" in text and "全证据防泄漏互斥校验通过" not in text
    _assert_no_export([*args, "--comparison-only"], tmp_path / "out.jsonl", capsys, "认证降级")
    data["parent_case_ids"] = ["evaluation"]
    manifest.write_text(json.dumps(data), encoding="utf-8")
    assert main(args) == 1
    text = capsys.readouterr().out
    assert "局部证据防泄漏互斥校验失败" in text and "case_id=evaluation" in text


@pytest.mark.parametrize("field,bad", [
    ("case_id", None), ("case_id", ""), ("case_id", "  "), ("case_id", "not an id"),
    ("batch_fingerprint", None), ("batch_fingerprint", ""), ("batch_fingerprint", "\t"),
    ("batch_fingerprint", "bad"), ("parent_case_ids", None), ("parent_fingerprints", [False]),
    ("evidence_keys", None), ("session_keys", ["bad"]), ("session_clusters", None),
    ("session_cluster", None), ("incomplete_evidence", None),
])
def test_damaged_jsonl_row_rejected_even_after_complete_row(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    field: str, bad: object, tmp_path: Path,
) -> None:
    case, training, _ = comparison_inputs
    with training.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"provenance": {**_training_provenance(), field: bad}}))
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-jsonl", str(training)]
    assert main(args) == 2
    assert "第 2 行" in capsys.readouterr().out
    _assert_no_export(args, tmp_path / "out.jsonl", capsys, field)


@pytest.mark.parametrize("field", ["case_id", "batch_fingerprint", "incomplete_evidence"])
def test_missing_jsonl_dimension_degrades_each_row_before_union(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    field: str, tmp_path: Path,
) -> None:
    case, training, manifest = comparison_inputs
    partial = _training_provenance()
    del partial[field]
    with training.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"provenance": partial}))
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-jsonl", str(training),
            "--training-manifest", str(manifest)]
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "认证降级" in text and "全证据防泄漏互斥校验通过" not in text
    _assert_no_export(args, tmp_path / "out.jsonl", capsys, "认证降级")


@pytest.mark.parametrize("option,clean,collision", [
    ("--training-ids", "training", "evaluation"),
    ("--training-fingerprints", "aaaa1111bbbb2222", "cccc3333dddd4444"),
])
def test_partial_evidence_still_filters_but_cannot_export(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    option: str, clean: str, collision: str, tmp_path: Path,
) -> None:
    case, _, _ = comparison_inputs
    args = ["--cases-dir", str(case.parent), "--comparison-only", option]
    assert main([*args, collision]) == 2
    assert "对照实验分母为空" in capsys.readouterr().out
    assert main([*args, clean]) == 0
    text = capsys.readouterr().out
    assert "认证降级" in text and "全证据防泄漏互斥校验通过" not in text
    _assert_no_export([*args, clean], tmp_path / "out.jsonl", capsys, "认证降级")
    _assert_no_export([*args, ""], tmp_path / "empty.jsonl", capsys, "认证降级")


@pytest.mark.parametrize("field", ["id", "batch_fingerprint", "messages"])
def test_incomplete_evaluation_cannot_rely_on_parent_keys(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    field: str, tmp_path: Path,
) -> None:
    case, training, _ = comparison_inputs
    row = json.loads(case.read_bytes())["cases"][0]
    row.update(parent_case_ids=[row["id"]], parent_fingerprints=[row["batch_fingerprint"]])
    del row[field]
    _write_dataset(case, "classify", [row])
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-jsonl", str(training)]
    _assert_no_export(args, tmp_path / "out.jsonl", capsys, "认证降级")


def test_empty_training_jsonl_cannot_fall_back_to_unfiltered_export(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    case, training, _ = comparison_inputs
    training.write_text(" \n\n", encoding="utf-8")
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-jsonl", str(training)]
    _assert_no_export(args, tmp_path / "out.jsonl", capsys, "不含记录")


@pytest.mark.parametrize("source", ["case", "training", "manifest", "ids", "fingerprints", "directory", "skipped"])
def test_comparison_output_cannot_replace_read_inputs(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    source: str, tmp_path: Path,
) -> None:
    case, training, manifest = comparison_inputs
    args = ["--cases-dir", str(case.parent), "--comparison-only", "--training-manifest", str(manifest)]
    if source == "directory":
        training = training.rename(tmp_path / "comparison_denominator.jsonl")
    args.extend(["--training-jsonl", str(training)])
    paths = {"case": case, "training": training, "manifest": manifest, "directory": tmp_path}
    if source in ("ids", "fingerprints"):
        paths[source] = tmp_path / "values.jsonl"
        paths[source].write_text("training\n", encoding="utf-8")
        args.extend([f"--training-{source}", f"@{paths[source]}"])
    if source == "skipped":
        # 扫描时读过但未贡献任何分母用例，也必须受保护。
        paths[source] = case.parent / "empty.json"
        _write_dataset(paths[source], "classify", [])
    before = {path: path.read_bytes() for path in paths.values() if path.is_file()}
    assert main([*args, "--out", str(paths[source])]) == 2
    text = capsys.readouterr().out
    assert "输入文件重合" in text and "清单已写入" not in text
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_comparison_output_rejects_input_alias(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    link: str, tmp_path: Path,
) -> None:
    case, training, _ = comparison_inputs
    alias = tmp_path / "alias.jsonl"
    try:
        if link == "symlink":
            alias.symlink_to(training)
        else:
            alias.hardlink_to(training)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"环境不支持 {link}：{exc}")
    before = training.read_bytes()
    assert main(["--cases-dir", str(case.parent), "--comparison-only",
                 "--training-jsonl", str(training), "--out", str(alias)]) == 2
    assert "输入文件重合" in capsys.readouterr().out
    assert alias.samefile(training) and alias.read_bytes() == training.read_bytes() == before


@pytest.mark.parametrize("previous", [None, b"old output\r\n"])
def test_final_disjoint_failure_never_writes_nonempty_comparison(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    previous: bytes | None, tmp_path: Path,
) -> None:
    case, training, _ = comparison_inputs
    out = tmp_path / "comparison.jsonl"
    if previous is not None:
        out.write_bytes(previous)
    with (
        patch.object(eval_denominators, "check_disjoint", return_value=["模拟同源冲突"]) as check,
        patch.object(eval_denominators, "write_jsonl", wraps=eval_denominators.write_jsonl) as write,
    ):
        assert main([
            "--cases-dir", str(case.parent), "--comparison-only",
            "--training-jsonl", str(training), "--out", str(out),
        ]) == 1
    check.assert_called_once()
    assert [row["id"] for row in check.call_args.args[0]] == ["evaluation"]
    write.assert_not_called()
    text = capsys.readouterr().out
    assert "全证据防泄漏互斥校验失败" in text and "模拟同源冲突" in text
    assert "清单已写入" not in text
    if previous is None:
        assert not out.exists()
    else:
        assert out.read_bytes() == previous


@pytest.mark.parametrize("option", ["--training-jsonl", "--training-manifest"])
def test_complete_evidence_allows_independent_output_replacement(
    comparison_inputs: tuple[Path, Path, Path], capsys: pytest.CaptureFixture[str],
    option: str, tmp_path: Path,
) -> None:
    case, training, manifest = comparison_inputs
    path = training if option == "--training-jsonl" else manifest
    out = tmp_path / "old.jsonl"
    out.write_bytes(b"old output\r\n")
    before = path.read_bytes()
    assert main(["--cases-dir", str(case.parent), "--comparison-only", option, str(path),
                 "--out", str(out)]) == 0
    assert "全证据防泄漏互斥校验通过" in capsys.readouterr().out
    assert json.loads(out.read_bytes())["id"] == "evaluation"
    assert path.read_bytes() == before


def test_main_comparison_only_exports_jsonl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    train_fp, eval_fp = "aaaa1111bbbb2222", "cccc3333dddd4444"
    _write_dataset(
        tmp_path / "cases" / "classify.fromweb.json",
        "classify",
        [
            {"id": "r1", "origin": "recorder", "source_kind": "real", "batch_fingerprint": train_fp},
            {
                "id": "r2", "origin": "recorder", "source_kind": "real", "batch_fingerprint": eval_fp,
                "messages": [{"msg_id": "other", "session_id": "other", "timestamp": 100, "content": "测试"}],
                "expected": [],
            },
            {"id": "r3", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-eval2"},
            {"id": "man", "origin": "manual", "source_kind": "real", "batch_fingerprint": "fp-clean"},
        ],
    )
    ids_file = tmp_path / "training-ids.jsonl"
    ids_file.write_text(
        '{"provenance": {"case_id": "r3"}}\n', encoding="utf-8"
    )
    out = tmp_path / "out"
    args = ["--cases-dir", str(tmp_path / "cases"), "--comparison-only"]
    partial = ["--training-fingerprints", train_fp, "--training-ids", f"@{ids_file}"]
    assert main([*args, *partial]) == 0
    printed = capsys.readouterr().out
    assert "认证降级" in printed and f"fp={eval_fp}  n=1" in printed
    assert f"fp={train_fp}" not in printed and "fp=fp-eval2" not in printed
    assert main([*args, *partial, "--out", str(out)]) == 2
    assert "全证据防泄漏互斥校验通过" not in capsys.readouterr().out
    assert not out.exists()

    # 同样的两处碰撞，完整训练记录应剔除二者并成功写出剩余用例。
    ids_file.write_text(json.dumps({"provenance": {
        **_training_provenance(), "case_id": "r3", "batch_fingerprint": train_fp,
    }}), encoding="utf-8")
    assert main([*args, "--training-jsonl", str(ids_file), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "对照实验分母" in printed and "全证据防泄漏互斥校验通过" in printed
    path = out / "comparison_denominator.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert rows == [
        {
            "feature": "classify",
            "id": "r2",
            "origin": "recorder",
            "source_kind": "real",
            "batch_fingerprint": eval_fp,
        }
    ]


def test_main_comparison_only_empty_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [{"id": "man", "origin": "manual", "batch_fingerprint": "fp-clean"}],
    )
    out = tmp_path / "out"
    code = main(
        [
            "--cases-dir", str(tmp_path / "cases"),
            "--comparison-only",
            "--out", str(out),
        ]
    )
    printed = capsys.readouterr().out
    assert code == 2
    assert "对照实验分母为空" in printed
    assert not (out / "comparison_denominator.jsonl").exists()


def test_acceptance_semantics_untouched_by_comparison_flag(
    tmp_path: Path,
) -> None:
    # 回归位：对照实验分母的加入不得改变验收分母的筛选与退出码
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [
            {"id": "m1", "origin": "manual", "source_kind": "real", "batch_fingerprint": "fp-clean"},
            {"id": "r1", "origin": "recorder", "source_kind": "real", "batch_fingerprint": "fp-leak"},
        ],
    )
    code = main(
        [
            "--cases-dir", str(tmp_path / "cases"),
            "--acceptance-only",
            "--no-audit-check",
            "--training-fingerprints", "fp-leak",
        ]
    )
    assert code == 0
    # 验收分母为空仍是 exit 2（原有语义）
    code = main(
        [
            "--cases-dir", str(tmp_path / "cases"),
            "--acceptance-only",
            "--no-audit-check",
        ]
    )
    assert code == 0  # 有 1 条 manual：非空


def test_incompatible_flag_combinations_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_dataset(
        tmp_path / "cases" / "dedup.json",
        "dedup",
        [{"id": "r1", "origin": "recorder", "batch_fingerprint": "fp"}],
    )
    cases_dir = str(tmp_path / "cases")
    assert main(["--cases-dir", cases_dir, "--acceptance-only", "--comparison-only"]) == 2
    assert main(["--cases-dir", cases_dir, "--out", str(tmp_path / "x.jsonl")]) == 2
    assert main(["--cases-dir", cases_dir, "--training-ids", "x"]) == 2
    out = capsys.readouterr().out
    assert "两套口径" in out or "必须与 --comparison-only" in out
