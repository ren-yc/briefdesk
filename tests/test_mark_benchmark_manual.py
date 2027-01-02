"""benchmark 人工核对标注脚本单测（合成 fromweb 夹具 + tmp 数据目录）。

失败模式：人工核对集是验收分母的唯一来源，写入路径若改源文件、或对未知 id
部分写入、或把数据写进仓库，验收口径会被污染且事后无法区分。这里钉的是：
默认只读不落盘（候选文件字节不变）、显式 ids 才写、同 id 幂等、仓库内路径拒绝、
audit 可回溯；另外钉住几条数据完整性边界——同 id 多来源必须整批拒绝、ids 里的
`#` 按字面保留、核对清单记录内容摘要且审批摘要不一致整批拒绝、类别配置不因
候选未声明而丢失、清单写入不截断硬链接、回滚临时文件清理与残留路径如实报告。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from briefdesk.plugins.benchmark.schema import canonical_case_digest
from scripts.eval_denominators import (
    acceptance_denominator,
    acceptance_denominator_detailed,
    collect_cases,
)
from scripts.mark_benchmark_manual import (
    _approve_entries,
    _prompt_edit_case,
    build_review_sheet,
    case_content_digest,
    load_candidates,
    main,
    merge_manual_cases,
    parse_ids_file,
    render_case_detail,
)

_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated_data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """人工核对集/核对清单只允许写进用户数据目录：把数据根重定向到 tmp。"""
    monkeypatch.setenv("BRIEFDESK_DATA_DIR", str(tmp_path / "data"))


# ── 夹具 ──


def _write_fromweb(
    cases_dir: Path, feature: str, cases: list[dict[str, object]], **extra: object
) -> Path:
    cases_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "feature": feature,
        "description": "夹具数据集",
        "cases": cases,
        **extra,
    }
    path = cases_dir / f"{feature}.fromweb.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def _classify_case(case_id: str = "case-cls-1") -> dict[str, object]:
    return {
        "id": case_id,
        "note": "团购通知应归活动通知",
        "origin": "cards",
        "source_kind": "real",
        "batch_fingerprint": "fp-cards",
        "messages": [
            {
                "msg_id": "m1",
                "content": "周六下午3点团购水果，接龙报名",
                "timestamp": "2026-05-01 14:30",
            },
            {"msg_id": "m2", "content": "闲聊一句"},
        ],
        "expected": [
            {
                "index": 0,
                "category": "活动通知",
                "subject": "团购水果",
                "start": "2026-05-03",
            }
        ],
    }


def _dedup_case(case_id: str = "case-dd-1") -> dict[str, object]:
    return {
        "id": case_id,
        "note": "两条不同消息不应去重",
        "origin": "cards",
        "source_kind": "real",
        "batch_fingerprint": "fp-cards",
        "items": [{"msg_id": "i1", "content": "历史卡片正文"}],
        "query": {"msg_id": "q1", "content": "新的另一条消息"},
        "expected": {"same": False},
    }


def _merge_case(case_id: str = "case-mg-1") -> dict[str, object]:
    return {
        "id": case_id,
        "note": "不同主体不应合并",
        "origin": "cards",
        "source_kind": "real",
        "batch_fingerprint": "fp-cards",
        "head": {"msg_id": "h1", "content": "卖苹果"},
        "tail": {"msg_id": "t1", "content": "卖香蕉"},
        "expected": {"merge": False},
    }


def _title_case(case_id: str = "case-tt-1") -> dict[str, object]:
    return {
        "id": case_id,
        "note": "标题需含关键信息",
        "origin": "cards",
        "source_kind": "real",
        "batch_fingerprint": "fp-cards",
        "message": {"msg_id": "t1", "content": "周五团购水果，需要的接龙"},
        "expected": {"keywords": ["团购"]},
    }


def _ids_file(tmp_path: Path, ids: list[str], *, name: str = "ids.txt") -> Path:
    path = tmp_path / name
    path.write_text("\n".join(ids) + "\n", encoding="utf-8")
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manual_payload(manual_dir: Path, feature: str) -> dict[str, Any]:
    raw = json.loads((manual_dir / f"{feature}.json").read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


# ── 核对清单（默认动作）──


def test_default_inventory_prints_without_writing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 数据根已在 autouse 夹具指到 tmp：默认人工核对集/清单路径都从那里求值
    cases = tmp_path / "cases"
    classify_source = _write_fromweb(cases, "classify", [_classify_case()])
    dedup_source = _write_fromweb(cases, "dedup", [_dedup_case()])
    before = {
        path.name: _sha256(path) for path in (classify_source, dedup_source)
    }

    code = main(["--cases-dir", str(cases)])
    out = capsys.readouterr().out
    assert code == 0
    # 清单要素：feature 分栏、id、note、期望摘要、80 字输入预览
    assert "## classify（1 条）" in out
    assert "case-cls-1" in out
    assert "团购通知应归活动通知" in out
    assert "期望：" in out and "分类=活动通知" in out
    assert "输入：" in out and "周六下午3点团购水果" in out
    # 只读承诺：不建 manual-cases、不改候选目录，候选文件内容逐字节不变
    # （只比文件名的话，原地改写源文件也能通过）。
    assert not (tmp_path / "data" / "benchmark" / "manual-cases").exists()
    assert {path.name for path in cases.iterdir()} == {
        "classify.fromweb.json",
        "dedup.fromweb.json",
    }
    after = {path.name: _sha256(path) for path in (classify_source, dedup_source)}
    assert after == before


def test_review_sheet_written_outside_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    sheet_path = tmp_path / "data" / "review" / "review.md"
    code = main(
        ["--cases-dir", str(cases), "--review-sheet", str(sheet_path)]
    )
    assert code == 0
    assert "核对清单已写入" in capsys.readouterr().out
    text = sheet_path.read_text(encoding="utf-8")
    assert "case-cls-1" in text


def test_review_sheet_dash_prints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    code = main(["--cases-dir", str(cases), "--review-sheet", "-"])
    out = capsys.readouterr().out
    assert code == 0
    assert "case-cls-1" in out
    assert "已写入" not in out


def test_review_sheet_inside_repo_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    target = _REPO / "review-should-not-exist.md"
    code = main(["--cases-dir", str(cases), "--review-sheet", str(target)])
    err = capsys.readouterr().err
    assert code == 2
    assert "仓库工作区" in err
    assert not target.exists()


def test_build_review_sheet_includes_all_features() -> None:
    candidates = {
        "c1": ("classify", _classify_case()),
        "d1": ("dedup", _dedup_case()),
        "m1": ("merge", _merge_case()),
        "t1": ("title", _title_case()),
    }
    sources = {
        feature: {"path": Path(f"{feature}.fromweb.json"), "categories": None}
        for feature in ("classify", "dedup", "merge", "title")
    }
    sheet = build_review_sheet(candidates, sources)
    for feature in ("classify", "dedup", "merge", "title"):
        assert f"## {feature}" in sheet
    assert "same=False" in sheet
    assert "merge=False" in sheet
    assert "keywords=团购" in sheet


# ── 显式标注 ──


def test_approve_writes_manual_cases_and_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    classify_source = _write_fromweb(cases, "classify", [_classify_case()])
    _write_fromweb(cases, "dedup", [_dedup_case()])
    before_hash = _sha256(classify_source)
    ids = _ids_file(tmp_path, ["case-cls-1"])
    manual_dir = tmp_path / "data" / "manual"

    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(ids),
        ]
    )
    captured = capsys.readouterr()
    out = captured.out
    assert code == 0
    # 显式审批给的裸 id 没有内容摘要：必须提示无法检测核对后内容变化
    assert "未附内容摘要" in captured.err
    # 验收命令必须是真正跑评测的入口，且按目录里实际存在的人工核对集指定
    # --feature；`briefdesk benchmark` 会去启动服务、不跑评测。
    expected_cmd = (
        "python -m briefdesk.plugins.benchmark.cli --feature classify "
        f'--cases-dir "{manual_dir}"'
    )
    assert expected_cmd in out
    # 输出命令里的同一组参数必须被评测 CLI 接受（--dry-run 只解析文件，不调 AI）
    from briefdesk.plugins.benchmark import cli as benchmark_cli

    assert (
        benchmark_cli.main(
            ["--feature", "classify", "--cases-dir", str(manual_dir), "--dry-run"]
        )
        == 0
    )
    capsys.readouterr()

    payload = _manual_payload(manual_dir, "classify")
    assert payload["feature"] == "classify"
    manual_cases = payload["cases"]
    assert isinstance(manual_cases, list) and len(manual_cases) == 1
    assert manual_cases[0]["origin"] == "manual"
    assert manual_cases[0]["batch_fingerprint"] == "fp-cards"
    # 源 fromweb 文件字节不变（只读承诺）
    assert _sha256(classify_source) == before_hash
    # dedup 没有确认用例：不生成空的人工核对集文件
    assert not (manual_dir / "dedup.json").exists()
    # 写出的用例能被基准加载链校验，且计入验收分母
    from briefdesk.plugins.benchmark.store import parse_cases_with_errors

    parsed, errors = parse_cases_with_errors("classify", manual_cases)
    assert not errors
    assert len(parsed) == 1
    cases_all, _seen, _bad = collect_cases([manual_dir])
    assert [case["id"] for case in acceptance_denominator(cases_all)] == ["case-cls-1"]
    # audit 记录：时间、来源文件、ids、计数
    audit_lines = (manual_dir / "annotations.log").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    audit = json.loads(audit_lines[0])
    assert audit["ids"] == ["case-cls-1"]
    assert audit["count"] == 1
    assert audit["sources"] == ["classify.fromweb.json"]
    assert audit["ts"]
    assert audit["written_files"] == [str(manual_dir / "classify.json")]
    # audit 记录最终落盘规范摘要（digest_version=2）及批准前候选摘要
    assert audit["digest_version"] == 2
    assert audit["content_digests"] == {
        "case-cls-1": canonical_case_digest("classify", payload["cases"][0])
    }
    assert audit["source_digests"] == {
        "case-cls-1": case_content_digest(_classify_case())
    }


def test_approve_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    ids = _ids_file(tmp_path, ["case-cls-1"])
    manual_dir = tmp_path / "data" / "manual"
    argv = [
        "--cases-dir",
        str(cases),
        "--manual-dir",
        str(manual_dir),
        "--approve",
        str(ids),
    ]
    assert main(argv) == 0
    first_hash = _sha256(manual_dir / "classify.json")
    capsys.readouterr()
    assert main(argv) == 0
    assert _sha256(manual_dir / "classify.json") == first_hash
    payload = _manual_payload(manual_dir, "classify")
    assert len(payload["cases"]) == 1
    # 每次显式标注都留审计记录（同 id 重复确认也要可回溯）
    audit_lines = (manual_dir / "annotations.log").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 2


def test_approve_merges_without_dropping_earlier_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a"), _classify_case("case-b")])
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    assert main([*base, "--approve", str(_ids_file(tmp_path, ["case-a"], name="a.txt"))]) == 0
    capsys.readouterr()
    assert main([*base, "--approve", str(_ids_file(tmp_path, ["case-b"], name="b.txt"))]) == 0
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a", "case-b"]
    assert all(case["origin"] == "manual" for case in payload["cases"])


def test_approve_preserves_classify_categories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    categories = [{"name": "活动通知", "prompt": "组织活动"}, {"name": "闲聊", "prompt": "无关"}]
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()], categories=categories)
    manual_dir = tmp_path / "data" / "manual"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    assert code == 0
    assert _manual_payload(manual_dir, "classify")["categories"] == categories


def test_approve_preserves_existing_categories_when_candidate_omits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """网页导出不写 categories：候选没声明时必须沿用既有类别配置。"""
    existing_categories = [
        {"name": "活动通知", "prompt": "组织活动"},
        {"name": "闲聊", "prompt": "无关"},
    ]
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-new")])
    manual_dir = tmp_path / "data" / "manual"
    _write_manual_payload(
        manual_dir,
        "classify",
        [_classify_case("case-old")],
        categories=existing_categories,
    )
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-new"]))
    )
    assert code == 0
    payload = _manual_payload(manual_dir, "classify")
    assert payload["categories"] == existing_categories
    assert [case["id"] for case in payload["cases"]] == ["case-old", "case-new"]


def test_approve_conflicting_categories_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """两边都声明类别且不一致：拒绝合并且不写任何目标，避免在未核对配置下评测旧用例。"""
    existing_categories = [{"name": "活动通知", "prompt": "组织活动"}]
    candidate_categories = [{"name": "闲聊", "prompt": "无关"}]
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-new")], categories=candidate_categories
    )
    manual_dir = tmp_path / "data" / "manual"
    legacy = _write_manual_payload(
        manual_dir,
        "classify",
        [_classify_case("case-old")],
        categories=existing_categories,
    )
    before = _sha256(legacy)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-new"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "类别配置" in err
    assert "拒绝合并" in err
    assert _sha256(legacy) == before
    assert not (manual_dir / "annotations.log").exists()


def test_approve_rejects_invalid_categories_payload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`categories: [null]` 能过长度的初检，但必须被加载侧模型拒绝、不落盘。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()], categories=[None])
    manual_dir = tmp_path / "data" / "manual"
    code = main(_approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"])))
    err = capsys.readouterr().err
    assert code == 2
    assert "未通过基准加载模型校验" in err
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()


def test_approve_all_feature_kinds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    _write_fromweb(cases, "dedup", [_dedup_case()])
    _write_fromweb(cases, "merge", [_merge_case()])
    _write_fromweb(cases, "title", [_title_case()])
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, ["case-cls-1", "case-dd-1", "case-mg-1", "case-tt-1"])
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(ids),
        ]
    )
    assert code == 0
    for feature in ("classify", "dedup", "merge", "title"):
        assert (manual_dir / f"{feature}.json").exists()
    cases_all, _seen, _bad = collect_cases([manual_dir])
    assert len(acceptance_denominator(cases_all)) == 4


def test_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
            "--dry-run",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "[dry-run]" in out
    assert "新增 1" in out
    assert not manual_dir.exists()


# ── 拒绝路径 ──


def test_unknown_ids_reject_whole_batch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, ["case-cls-1", "ghost-id"])
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(ids),
        ]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "ghost-id" in err
    assert "整批拒绝" in err
    assert not manual_dir.exists()


def test_invalid_case_rejected_before_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _classify_case()
    bad["messages"] = []  # ClassifyCase 要求 messages 至少 1 条
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [bad])
    manual_dir = tmp_path / "data" / "manual"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "未通过校验" in err
    assert not manual_dir.exists()


def test_manual_dir_inside_repo_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    target = _REPO / "manual-cases-should-not-exist"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(target),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "仓库工作区" in err
    assert not target.exists()


def test_empty_candidates_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    code = main(["--cases-dir", str(empty)])
    assert code == 2
    assert "没有可核对的候选" in capsys.readouterr().err


def test_corrupt_existing_manual_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    broken = manual_dir / "classify.json"
    broken.write_text("{not json", encoding="utf-8")
    before_hash = _sha256(broken)
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "拒绝合并覆盖" in err
    assert _sha256(broken) == before_hash


# ── 纯函数 ──


def test_parse_ids_file_full_line_comments_and_hash_ids(tmp_path: Path) -> None:
    path = tmp_path / "ids.txt"
    path.write_text(
        "# 人工核对确认（整行注释）\n"
        "case-a\n"
        "\n"
        "case-a#2\n"  # id 里的 `#` 按字面保留，不能被截成 case-a
        "case-a\n",
        encoding="utf-8",
    )
    assert parse_ids_file(path) == [("case-a", None), ("case-a#2", None)]


def test_parse_ids_file_reads_trailing_content_digest(tmp_path: Path) -> None:
    path = tmp_path / "ids.txt"
    path.write_text(
        "case-a sha256:0123456789abcdef\n"
        "case-b\n"
        "# 注释行\n",
        encoding="utf-8",
    )
    assert parse_ids_file(path) == [
        ("case-a", "sha256:0123456789abcdef"),
        ("case-b", None),
    ]


def test_parse_ids_file_conflicting_digests_rejected(tmp_path: Path) -> None:
    from scripts.mark_benchmark_manual import SafetyError

    path = tmp_path / "ids.txt"
    path.write_text(
        "case-a sha256:0123456789abcdef\ncase-a sha256:fedcba9876543210\n",
        encoding="utf-8",
    )
    with pytest.raises(SafetyError) as excinfo:
        parse_ids_file(path)
    assert "摘要不一致" in str(excinfo.value)


def test_load_candidates_warns_on_bad_file(tmp_path: Path) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    (cases / "merge.fromweb.json").write_text("{not json", encoding="utf-8")
    candidates, sources, warnings, ambiguous = load_candidates(cases)
    assert list(candidates) == ["case-cls-1"]
    assert "classify" in sources
    assert ambiguous == {}
    assert any("merge.fromweb.json" in warning for warning in warnings)


def test_load_candidates_tracks_ambiguous_ids(tmp_path: Path) -> None:
    """同一 id 的两条候选（cards/recorder 同批数据）必须记入歧义表。"""
    cards_case = _classify_case("dup-id")
    recorder_case = _classify_case("dup-id")
    recorder_case["origin"] = "recorder"
    recorder_case["expected"] = [{"index": 0, "category": "闲聊"}]
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [cards_case, recorder_case])
    candidates, _sources, warnings, ambiguous = load_candidates(cases)
    assert list(candidates) == ["dup-id"]
    assert "dup-id" in ambiguous
    assert len(ambiguous["dup-id"]) == 2
    assert any("dup-id" in warning for warning in warnings)


def test_ambiguous_id_rejected_by_approval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ids 文件只有裸 id：同 id 多来源时无法确定核对的是哪条，只能整批拒绝。"""
    cards_case = _classify_case("dup-id")
    recorder_case = _classify_case("dup-id")
    recorder_case["origin"] = "recorder"
    recorder_case["expected"] = [{"index": 0, "category": "闲聊"}]
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [cards_case, recorder_case])
    manual_dir = tmp_path / "data" / "manual"
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["dup-id"]))
    )
    err = capsys.readouterr().err
    assert code == 1
    assert "歧义" in err
    assert "整批拒绝" in err
    assert "dup-id" in err
    assert not manual_dir.exists()


def test_review_sheet_lists_ambiguous_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cards_case = _classify_case("dup-id")
    recorder_case = _classify_case("dup-id")
    recorder_case["origin"] = "recorder"
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [cards_case, recorder_case])
    code = main(["--cases-dir", str(cases)])
    out = capsys.readouterr().out
    assert code == 0
    assert "歧义 id（不可审批）" in out
    assert "origin=cards" in out and "origin=recorder" in out


def test_review_sheet_includes_cases_dir_in_approval_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """清单里的审批命令必须带上实际候选目录，否则照抄命令会去翻默认目录。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    code = main(["--cases-dir", str(cases)])
    out = capsys.readouterr().out
    assert code == 0
    assert f'--cases-dir "{cases}"' in out


# ── 内容摘要（核对后候选被重新导出覆盖）──


def test_review_sheet_records_content_digest() -> None:
    case = _classify_case()
    sheet = build_review_sheet({"case-cls-1": ("classify", case)}, {})
    assert f"sha256:{case_content_digest(case)}" in sheet


def test_approve_accepts_matching_content_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    digest = case_content_digest(_classify_case())
    ids = _ids_file(tmp_path, [f"case-cls-1 sha256:{digest}"])
    code = main(_approve_argv(cases, manual_dir, ids))
    assert code == 0
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-cls-1"]
    # 摘要匹配时不应出现「无法确认内容」的警告
    assert "未提供内容摘要" not in capsys.readouterr().err


def test_approve_rejects_changed_content_after_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """核对后网页重新导出用同 id 覆盖期望：摘要不一致必须整批拒绝并要求重新核对。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    reviewed_digest = case_content_digest(_classify_case())
    # 重新导出：同 id、同消息成员，期望被网页改成另一个类别
    changed = _classify_case()
    changed["expected"] = [{"index": 0, "category": "闲聊"}]
    _write_fromweb(cases, "classify", [changed])
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, [f"case-cls-1 sha256:{reviewed_digest}"])
    code = main(_approve_argv(cases, manual_dir, ids))
    err = capsys.readouterr().err
    assert code == 1
    assert "摘要不一致" in err
    assert "重新核对" in err
    assert not manual_dir.exists()


def test_approve_id_with_hash_marks_literal_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """id 里的 `#` 按字面保留：`case-a#2` 不能被截成 `case-a` 标错用例。"""
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-a#2")]
    )
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, ["case-a#2"])
    code = main(_approve_argv(cases, manual_dir, ids))
    assert code == 0
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a#2"]


def test_inline_hash_comment_is_unknown_id_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """行尾 `# 注释` 不再被截成合法 id：按字面 id 处理 → 未知 id 整批拒绝。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, ["case-cls-1  # 行尾注释"])
    code = main(_approve_argv(cases, manual_dir, ids))
    err = capsys.readouterr().err
    assert code == 1
    assert "未知 id" in err
    assert "只有在行首才是注释" in err
    assert not manual_dir.exists()


def test_merge_manual_cases_counts() -> None:
    existing = [{"id": "a", "origin": "manual"}, {"id": "b", "origin": "manual"}]
    incoming = [
        {"id": "b", "origin": "manual"},  # 未变
        {"id": "c", "origin": "manual"},  # 新增
        {"id": "a", "origin": "manual", "note": "更新"},  # 更新
    ]
    merged, added, updated, unchanged = merge_manual_cases(existing, incoming)
    assert [case["id"] for case in merged] == ["a", "b", "c"]
    assert (added, updated, unchanged) == (1, 1, 1)
    assert merged[0]["note"] == "更新"


# ── 写入安全：目标覆盖 / 符号链接 / 目录嵌套 ──


def test_review_sheet_cannot_overwrite_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    source = _write_fromweb(cases, "classify", [_classify_case()])
    before = _sha256(source)
    code = main(["--cases-dir", str(cases), "--review-sheet", str(source)])
    err = capsys.readouterr().err
    assert code == 2
    assert "候选目录" in err
    # 源文件字节不变（没有被截断成 Markdown）
    assert _sha256(source) == before


def test_review_sheet_inside_cases_dir_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    target = cases / "review.md"
    code = main(["--cases-dir", str(cases), "--review-sheet", str(target)])
    assert code == 2
    assert "候选目录" in capsys.readouterr().err
    assert not target.exists()


def test_review_sheet_parent_is_regular_file_returns_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """清单父路径是普通文件：返回受控错误 2，而不是抛 traceback。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    blocker = tmp_path / "data" / "review-blocker"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("普通文件，不能当目录", encoding="utf-8")
    code = main(
        ["--cases-dir", str(cases), "--review-sheet", str(blocker / "sheet.md")]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "核对清单写入失败" in err


def test_review_sheet_hardlink_does_not_truncate_other_link(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """清单目标与工作区文件是硬链接：写清单只能替换清单这一项，不能截断共享 inode。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    review_dir = tmp_path / "data" / "review"
    review_dir.mkdir(parents=True)
    sheet = review_dir / "sheet.md"
    workspace_file = tmp_path / "workspace-note.md"
    workspace_file.write_text("工作区文件内容，不能被截断", encoding="utf-8")
    try:
        os.link(workspace_file, sheet)
    except OSError:  # pragma: no cover — 跨卷等受限环境
        pytest.skip("当前环境不允许创建硬链接")
    before = _sha256(workspace_file)
    code = main(["--cases-dir", str(cases), "--review-sheet", str(sheet)])
    assert code == 0
    assert "核对清单已写入" in capsys.readouterr().out
    # 另一条硬链接指向的旧 inode 内容必须保持不变
    assert _sha256(workspace_file) == before
    assert workspace_file.read_text(encoding="utf-8") == "工作区文件内容，不能被截断"
    # 清单本身更新为新内容，且没有留下临时文件
    assert "case-cls-1" in sheet.read_text(encoding="utf-8")
    assert not [path for path in review_dir.iterdir() if path.suffix == ".tmp"]


def test_manual_dir_same_as_cases_dir_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    ids = _ids_file(tmp_path, ["case-cls-1"])
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(cases),
            "--approve",
            str(ids),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "重合或嵌套" in err
    assert {path.name for path in cases.iterdir()} == {"classify.fromweb.json"}


def test_symlink_manual_target_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    target = manual_dir / "classify.json"
    outside = tmp_path / "outside.json"
    try:
        os.symlink(outside, target)
    except (OSError, NotImplementedError):  # pragma: no cover — 权限受限平台
        pytest.skip("当前平台不允许创建符号链接")
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "符号链接" in err
    assert not outside.exists()


def test_symlink_guard_detects_link_without_privilege(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """符号链接保护不依赖建链权限：用桩让目标被判为链接，验证拒绝分支生效。"""
    from pathlib import Path as PathType

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    target = manual_dir / "classify.json"
    monkeypatch.setattr(PathType, "is_symlink", lambda self: self == target)
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "符号链接" in err
    assert not target.exists()


# ── 既有核对集校验 ──


def _write_manual_payload(
    manual_dir: Path, feature: str, cases: list[Any], **extra: object
) -> Path:
    manual_dir.mkdir(parents=True, exist_ok=True)
    path = manual_dir / f"{feature}.json"
    path.write_text(
        json.dumps(
            {"feature": feature, "cases": cases, **extra},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def test_existing_manual_duplicate_ids_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    legacy = manual_dir / "classify.json"
    _write_manual_payload(
        manual_dir, "classify", [_classify_case("case-old"), _classify_case("case-old")]
    )
    before = _sha256(legacy)
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "重复 id" in err
    assert _sha256(legacy) == before


def test_existing_manual_invalid_case_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    broken = _classify_case("case-broken")
    broken["messages"] = []  # 非法：ClassifyCase 要求至少一条消息
    legacy = _write_manual_payload(manual_dir, "classify", [broken])
    before = _sha256(legacy)
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "校验失败" in err
    assert _sha256(legacy) == before


# ── 批量一致性 ──


def test_batch_write_failure_rolls_back(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    _write_fromweb(cases, "dedup", [_dedup_case()])
    manual_dir = tmp_path / "data" / "manual"
    ids = _ids_file(tmp_path, ["case-cls-1", "case-dd-1"])
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 2:  # 第二个目标替换失败：模拟磁盘故障
            raise OSError("模拟磁盘故障")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(ids),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚" in err
    # 第一个已替换的目标被回滚，不留「写了一半」的人工核对集/审计
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "dedup.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    # 回滚成功时恢复包应清理，不在用户数据目录堆垃圾
    assert not list(manual_dir.glob(".rollback-*"))


# ── 输出目标与源文件是同一实体（别名）──


def test_manual_target_aliases_source_hardlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """源 fromweb 与人工核对集输出是同一实体时必须整批拒绝。

    反例：源文件与输出目标做硬链接（或源文件是指向输出目标的符号链接）——
    目录检查全过、输出目标自身不是链接，替换输出后从源路径读到的字节被一起
    改写，「源文件字节不变」承诺失效。硬链接在 Windows 上无需额外权限，能
    稳定覆盖同一实体判定。
    """
    cases = tmp_path / "cases"
    source = _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    target = manual_dir / "classify.json"
    try:
        os.link(source, target)  # 目标与源是同一实体（硬链接）
    except OSError:  # pragma: no cover — 跨卷等受限环境
        pytest.skip("当前环境不允许创建硬链接")
    before = _sha256(source)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err
    # 源文件（与目标同实体）字节未变
    assert _sha256(source) == before
    assert _sha256(target) == before


def test_manual_target_aliases_source_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """符号链接别名形态：cases/classify.fromweb.json → manual/classify.json。"""
    cases = tmp_path / "cases"
    cases.mkdir(parents=True)
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    target = manual_dir / "classify.json"
    payload = json.dumps(
        {"feature": "classify", "cases": [_classify_case()]},
        ensure_ascii=False,
        indent=2,
    )
    target.write_text(payload, encoding="utf-8")
    source = cases / "classify.fromweb.json"
    try:
        os.symlink(target, source)
    except (OSError, NotImplementedError):  # pragma: no cover — 权限受限平台
        pytest.skip("当前平台不允许创建符号链接")
    before = _sha256(target)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err
    assert _sha256(target) == before


def test_review_sheet_aliases_bad_source_hardlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """核对清单也要防「坏源文件」的实体别名。

    反例：classify 源有效、`cases/dedup.fromweb.json` 与清单目标文件是同一实体
    （内容 not json）——dedup 源解析失败不进 sources，只保护成功解析的源会漏掉
    它，写清单会改变 dedup 源读到的字节。
    """
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])  # 有效候选
    review_dir = tmp_path / "data" / "review"
    review_dir.mkdir(parents=True)
    sheet = review_dir / "sheet.md"
    sheet.write_text("not json", encoding="utf-8")
    bad_source = cases / "dedup.fromweb.json"
    try:
        os.link(sheet, bad_source)  # 坏源文件与清单目标是同一实体
    except OSError:  # pragma: no cover — 跨卷等受限环境
        pytest.skip("当前环境不允许创建硬链接")
    sheet_before = _sha256(sheet)
    source_before = _sha256(bad_source)
    code = main(["--cases-dir", str(cases), "--review-sheet", str(sheet)])
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err
    assert _sha256(sheet) == sheet_before
    assert _sha256(bad_source) == source_before


def test_review_sheet_aliases_bad_source_symlink(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """坏源文件是指向清单目标（内容 not json）的符号链接。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    review_dir = tmp_path / "data" / "review"
    review_dir.mkdir(parents=True)
    sheet = review_dir / "sheet.md"
    sheet.write_text("not json", encoding="utf-8")
    bad_source = cases / "dedup.fromweb.json"
    try:
        os.symlink(sheet, bad_source)
    except (OSError, NotImplementedError):  # pragma: no cover — 权限受限平台
        pytest.skip("当前平台不允许创建符号链接")
    before = _sha256(sheet)
    code = main(["--cases-dir", str(cases), "--review-sheet", str(sheet)])
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err
    assert _sha256(sheet) == before


# ── 恢复包创建失败 ──


def _assert_nothing_written(manual_dir: Path) -> None:
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    assert not list(manual_dir.glob(".rollback-*"))
    if manual_dir.exists():
        assert list(manual_dir.iterdir()) == []


def test_recovery_pending_copy_failure_rejects_before_replace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待提交内容复制失败必须在替换前整批拒绝（不能生成 pending 为空的包）。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"

    def failing_copy(src: object, dst: object) -> None:
        raise OSError("模拟待提交内容复制失败")

    monkeypatch.setattr(module.shutil, "copyfile", failing_copy)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未写入任何目标" in err
    _assert_nothing_written(manual_dir)


def test_recovery_manifest_failure_rejects_before_replace(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复清单写失败时目标未改变，且半成品包/暂存文件必须清理干净。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"

    def failing_manifest(recovery_dir: Path, manifest: list[dict[str, Any]]) -> None:
        raise OSError("模拟清单写失败")

    monkeypatch.setattr(module, "_write_manifest", failing_manifest)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未写入任何目标" in err
    _assert_nothing_written(manual_dir)


def test_recovery_dir_creation_failure_cleans_staged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复目录创建失败（目录配额耗尽等）必须走受控路径：清理暂存文件并如实报告。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"

    def failing_mkdtemp(prefix: str = "", dir: str | None = None) -> str:
        raise OSError("模拟恢复目录创建失败")

    monkeypatch.setattr(module.tempfile, "mkdtemp", failing_mkdtemp)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未写入任何目标" in err
    # 暂存文件已清理：错误文案不得宣称有残留，目录里也不能留 .tmp
    assert "暂存与恢复包已清理" in err
    assert "残留清理未完成" not in err
    _assert_nothing_written(manual_dir)


# ── dry-run 内容 ──


def test_dry_run_prints_content_and_rejects_review_sheet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
            "--dry-run",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    # 预演必须给出待写入内容与目标，而不是只有计数
    assert "id=case-cls-1" in out
    assert "周六下午3点团购水果" in out
    assert "将追加 audit 记录" in out
    assert not manual_dir.exists()

    review = tmp_path / "review.md"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--dry-run",
            "--review-sheet",
            str(review),
        ]
    )
    assert code == 2
    assert "不能与 --review-sheet" in capsys.readouterr().err
    assert not review.exists()


def test_dry_run_rejects_target_aliasing_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """预演也必须拒绝正式审批会拒绝的目标（输出与源文件同一实体）。"""
    cases = tmp_path / "cases"
    source = _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    target = manual_dir / "classify.json"
    try:
        os.link(source, target)  # 输出目标与源文件是同一实体（硬链接）
    except OSError:  # pragma: no cover — 跨卷等受限环境
        pytest.skip("当前环境不允许创建硬链接")
    before = _sha256(source)
    code = main(
        [
            *_approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"])),
            "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "同一实体" in captured.err
    assert "[dry-run]" not in captured.out
    assert _sha256(source) == before


def test_staging_partial_write_failure_leaves_no_tmp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第二份暂存文件「部分写入后抛错」：登记必须先于写入，失败后不留 .tmp。"""
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"

    real_write_bytes = Path.write_bytes
    calls = {"count": 0}

    def flaky_write_bytes(self: Path, data: bytes) -> int:
        calls["count"] += 1
        if calls["count"] == 2:  # 第二份暂存文件：先写一半再失败
            real_write_bytes(self, data[: max(1, len(data) // 2)])
            raise OSError("模拟暂存部分写入失败")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", flaky_write_bytes)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未写入任何目标" in err
    # 错误文案与实际残留一致：全部暂存文件已清理，目录里没有 .tmp 残留
    assert "暂存与恢复包已清理" in err
    assert "残留清理未完成" not in err
    if manual_dir.exists():
        assert list(manual_dir.iterdir()) == []


def test_recovery_cleanup_failure_reports_residue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复包创建失败且删除被拒：必须报告真实残留路径，不得宣称已清理。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"

    def failing_manifest(recovery_dir: Path, manifest: list[dict[str, Any]]) -> None:
        # 半成品 manifest：真实失败形态（已写入部分内容）
        (recovery_dir / "manifest.json").write_text(
            '{"targets": [', encoding="utf-8"
        )
        raise OSError("模拟 manifest 部分写入失败")

    def refusing_rmtree(path: object, *args: object, **kwargs: object) -> None:
        raise OSError("模拟删除被拒")

    monkeypatch.setattr(module, "_write_manifest", failing_manifest)
    monkeypatch.setattr(module.shutil, "rmtree", refusing_rmtree)
    code = main(
        _approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"]))
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未写入任何目标" in err
    # 不得无条件宣称已清理；必须给出真实残留路径
    assert "暂存与恢复包已清理" not in err
    assert "残留清理未完成" in err
    assert "请手工删除" in err
    recovery_dirs = list(manual_dir.glob(".rollback-*"))
    assert len(recovery_dirs) == 1
    assert str(recovery_dirs[0]) in err
    # 半成品 manifest 确实还在（报告与现实一致）
    assert (recovery_dirs[0] / "manifest.json").exists()
    # 数据目标未写入
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()


# ── 输出必须落在用户数据目录内 ──


def test_manual_dir_outside_data_root_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    outside = tmp_path / "outside-manual"
    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(outside),
            "--approve",
            str(_ids_file(tmp_path, ["case-cls-1"])),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "用户数据目录" in err
    assert not outside.exists()


def test_review_sheet_outside_data_root_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    target = tmp_path / "outside-review.md"
    code = main(["--cases-dir", str(cases), "--review-sheet", str(target)])
    err = capsys.readouterr().err
    assert code == 2
    assert "用户数据目录" in err
    assert not target.exists()


# ── 回滚准确性 ──


def _approve_argv(cases: Path, manual_dir: Path, ids: Path) -> list[str]:
    return [
        "--cases-dir",
        str(cases),
        "--manual-dir",
        str(manual_dir),
        "--approve",
        str(ids),
    ]


def test_audit_replace_failure_restores_previous_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    base = _approve_argv(
        cases, manual_dir, _ids_file(tmp_path, ["case-a"], name="a.txt")
    )
    assert main(base) == 0
    capsys.readouterr()
    manual_before = _sha256(manual_dir / "classify.json")
    audit_before = _sha256(manual_dir / "annotations.log")

    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 2:  # 审计替换失败：数据文件已替换成功
            raise OSError("模拟审计替换失败")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        _approve_argv(
            cases, manual_dir, _ids_file(tmp_path, ["case-b"], name="b.txt")
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "已回滚" in err
    # 数据文件与审计日志都回到提交前内容（不留「数据新、审计旧」）
    assert _sha256(manual_dir / "classify.json") == manual_before
    assert _sha256(manual_dir / "annotations.log") == audit_before


def test_rollback_failure_is_reported(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    assert (
        main(
            _approve_argv(
                cases, manual_dir, _ids_file(tmp_path, ["case-a"], name="a.txt")
            )
        )
        == 0
    )
    capsys.readouterr()
    manual_before = (manual_dir / "classify.json").read_bytes()
    audit_before = (manual_dir / "annotations.log").read_bytes()

    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟审计替换失败")
        real_replace(src, dst)

    def failing_restore(
        path: Path, previous: bytes | None, leftovers: list[Path] | None = None
    ) -> None:
        raise OSError("模拟恢复失败")

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    monkeypatch.setattr(module, "_restore_file", failing_restore)
    code = main(
        _approve_argv(
            cases, manual_dir, _ids_file(tmp_path, ["case-b"], name="b.txt")
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    # 回滚失败不能宣称已回滚：必须点名残留目标
    assert "回滚未完成" in err
    assert "已回滚本次写入" not in err
    assert "classify.json" in err
    # 恢复材料必须已落盘：旧内容 + manifest，且错误信息给出路径
    recovery_dirs = list(manual_dir.glob(".rollback-*"))
    assert len(recovery_dirs) == 1
    recovery_dir = recovery_dirs[0]
    assert str(recovery_dir) in err
    assert "恢复材料" in err
    manifest = json.loads((recovery_dir / "manifest.json").read_text(encoding="utf-8"))
    entries = manifest["targets"]
    target_entry = next(
        item for item in entries if Path(item["target"]).name == "classify.json"
    )
    backup_path = recovery_dir / target_entry["backup"]
    assert backup_path.read_bytes() == manual_before
    # 待提交的新内容也留在恢复包里（finally 删暂存文件后仍能核对「本来要写什么」）
    pending_path = recovery_dir / target_entry["pending"]
    pending_payload = json.loads(pending_path.read_text(encoding="utf-8"))
    assert [case["id"] for case in pending_payload["cases"]] == ["case-a", "case-b"]
    audit_entry = next(
        item for item in entries if Path(item["target"]).name == "annotations.log"
    )
    pending_audit = (recovery_dir / audit_entry["pending"]).read_text(encoding="utf-8")
    assert "case-b" in pending_audit
    # 数据文件处于「已替换但未恢复」状态；审计从未替换成功、保持旧内容
    manual_after = json.loads((manual_dir / "classify.json").read_text(encoding="utf-8"))
    assert [case["id"] for case in manual_after["cases"]] == ["case-a", "case-b"]
    assert (manual_dir / "annotations.log").read_bytes() == audit_before


def test_rollback_temp_file_cleaned_when_restore_replace_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回滚替换失败：回滚自己创建的临时文件必须清理，不能留 .tmp 在数据目录里。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    base = _approve_argv(
        cases, manual_dir, _ids_file(tmp_path, ["case-a"], name="a.txt")
    )
    assert main(base) == 0
    capsys.readouterr()
    manual_before = _sha256(manual_dir / "classify.json")

    created: list[Path] = []
    real_unique = module._unique_temp_path

    def recording_unique(target: Path) -> Path:
        path = real_unique(target)
        created.append(path)
        return path

    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:  # 审计替换失败 → 回滚 classify 的替换也失败
            raise OSError("模拟替换失败")
        real_replace(src, dst)

    monkeypatch.setattr(module, "_unique_temp_path", recording_unique)
    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        _approve_argv(
            cases, manual_dir, _ids_file(tmp_path, ["case-b"], name="b.txt")
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚未完成" in err
    # 最后一个临时文件是回滚时创建的那个：失败后必须已被清理
    rollback_tmp = created[-1]
    assert not rollback_tmp.exists()
    assert rollback_tmp not in [
        path for path in manual_dir.iterdir() if path.suffix == ".tmp"
    ]
    # 回滚失败语义未被破坏：数据文件仍是本次新内容（如实报告未恢复）
    assert _sha256(manual_dir / "classify.json") != manual_before


def test_rollback_temp_file_cleanup_failure_reported(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回滚临时文件清理也失败时：点名残留路径，且不覆盖原始替换错误。"""
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    base = _approve_argv(
        cases, manual_dir, _ids_file(tmp_path, ["case-a"], name="a.txt")
    )
    assert main(base) == 0
    capsys.readouterr()

    created: list[Path] = []
    real_unique = module._unique_temp_path

    def recording_unique(target: Path) -> Path:
        path = real_unique(target)
        created.append(path)
        return path

    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise OSError("模拟替换失败")
        real_replace(src, dst)

    def refusing_unlink(self: Path, *args: object, **kwargs: object) -> None:
        raise OSError("模拟删除被拒")

    monkeypatch.setattr(module, "_unique_temp_path", recording_unique)
    monkeypatch.setattr(module.os, "replace", flaky_replace)
    monkeypatch.setattr(Path, "unlink", refusing_unlink)
    code = main(
        _approve_argv(
            cases, manual_dir, _ids_file(tmp_path, ["case-b"], name="b.txt")
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚未完成" in err
    # 原始提交错误仍在（不能被清理错误覆盖掉）
    assert "模拟替换失败" in err
    # 回滚临时文件清理失败：路径必须出现在残留清单里
    rollback_tmp = created[-1]
    assert rollback_tmp.exists()
    assert str(rollback_tmp) in err
    assert "请手工删除" in err


def test_successful_commit_removes_recovery_material(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    assert (
        main(_approve_argv(cases, manual_dir, _ids_file(tmp_path, ["case-cls-1"])))
        == 0
    )
    capsys.readouterr()
    assert (manual_dir / "classify.json").exists()
    # 成功收尾后不残留恢复包
    assert not list(manual_dir.glob(".rollback-*"))


def test_main_entry_reconfigures_stdout_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """入口必须重配 stdout/stderr 为 UTF-8：严格 cp1252 流下打印中文不得崩。

    直接调用 `main` 入口而不是 helper——删掉 main 里的重配调用，本用例就会因
    UnicodeEncodeError 变红（CI 的 Windows runner 控制台就是 cp1252）。
    """
    import scripts.mark_benchmark_manual as module

    class _Cp1252Stream:
        def __init__(self) -> None:
            self.reconfigured = False
            self.text = ""

        def reconfigure(self, **kwargs: str) -> None:
            self.reconfigured = True

        def write(self, value: str) -> int:
            if not self.reconfigured:
                value.encode("cp1252")  # 未重配时中文/符号会抛 UnicodeEncodeError
            self.text += value
            return len(value)

        def flush(self) -> None:
            pass

    out, err = _Cp1252Stream(), _Cp1252Stream()
    monkeypatch.setattr(module.sys, "stdout", out)
    monkeypatch.setattr(module.sys, "stderr", err)
    code = module.main(["--cases-dir", str(tmp_path / "cases")])
    assert code == 2
    assert "没有可核对的候选" in err.text


def test_main_help_on_strict_cp1252_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--help` 走 stdout：严格 cp1252 的真实 TextIOWrapper 下必须自动重配 UTF-8。

    stderr 路径的回归看不到 stdout 漏配；这里直接让 argparse 的帮助文本打印到
    严格 cp1252 流——只重配 stderr（或完全不重配）时用例会抛 UnicodeEncodeError。
    """
    import io

    import scripts.mark_benchmark_manual as module

    out_buffer = io.BytesIO()
    err_buffer = io.BytesIO()
    stdout = io.TextIOWrapper(
        out_buffer, encoding="cp1252", errors="strict", newline="\n"
    )
    stderr = io.TextIOWrapper(
        err_buffer, encoding="cp1252", errors="strict", newline="\n"
    )
    monkeypatch.setattr(module.sys, "stdout", stdout)
    monkeypatch.setattr(module.sys, "stderr", stderr)
    with pytest.raises(SystemExit) as excinfo:
        module.main(["--help"])
    assert excinfo.value.code == 0
    stdout.flush()
    text = out_buffer.getvalue().decode("utf-8")
    assert "人工核对与验收分母标注" in text


# ── 交互式核对 ──


def _feed_input(monkeypatch: pytest.MonkeyPatch, answers: list[str]) -> None:
    """把内置 input 换成按序返回答案的桩（答案用完后抛 EOFError）。"""
    iterator = iter(answers)

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(iterator)
        except StopIteration as exc:
            raise EOFError from exc

    monkeypatch.setattr("builtins.input", fake_input)


@pytest.mark.parametrize("action,index,reason", [
    ("a", "1", "index 越界"), ("a", "-1", "index 越界"),
    ("d", "1", "index 越界"), ("a", "true", "index 必须是整数"),
])
def test_interactive_classify_invalid_index_stops_before_confirmation(
    action: str, index: str, reason: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    source = _classify_case("sample")
    source["messages"] = [{"msg_id": "only", "content": "活动通知"}]
    path = _write_fromweb(cases, "classify", [source])
    assert main(_approve_argv(cases, manual, _ids_file(tmp_path, ["sample"]))) == 0
    capsys.readouterr()
    before = {p: p.read_bytes() for p in (path, *manual.iterdir())}

    # 输入下标后就应停止，不能再询问类别、备注或批准。
    _feed_input(monkeypatch, ["e", "", action, index])
    args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
    assert main([*args, "--include-approved"]) == 0
    captured = capsys.readouterr()
    assert reason in captured.err and "通过 0" in captured.out
    assert "修正后完整详情" not in captured.out
    assert {p: p.read_bytes() for p in (path, *manual.iterdir())} == before


@pytest.mark.parametrize("indexes,reason", [([1], "index 越界"), ([0, 0], "index 重复")])
@pytest.mark.parametrize("route", ["interactive", "prompt", "batch", "edited", "source"])
def test_invalid_classify_indexes_cannot_be_approved(
    indexes: list[int], reason: str, route: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    _write_fromweb(cases, "classify", [_classify_case("prior")])
    assert main(_approve_argv(cases, manual, _ids_file(tmp_path, ["prior"]))) == 0
    capsys.readouterr()
    valid = _classify_case("sample")
    valid["messages"] = [{"msg_id": "only", "content": "活动通知"}]
    bad = {**valid, "expected": [{"index": i, "category": "学术"} for i in indexes]}
    source = valid if route == "edited" else bad
    candidates = [_classify_case("other"), source] if route == "batch" else [source]
    path = _write_fromweb(cases, "classify", candidates)
    before = {p: p.read_bytes() for p in (path, *manual.iterdir())}
    digest = f"sha256:{case_content_digest(source)}"
    if route == "interactive":
        _feed_input(monkeypatch, ["y"])
        assert main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]) == 0
    elif route == "prompt":
        _feed_input(monkeypatch, [])
        assert _prompt_edit_case("classify", source) is None
    elif route == "batch":
        ids = _ids_file(tmp_path, ["other", f"sample {digest}"])
        assert main(_approve_argv(cases, manual, ids)) == 1
    else:
        assert _approve_entries(
            [("sample", digest)], candidates={"sample": ("classify", source)}, sources={},
            ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False,
            edited_cases={"sample": bad if route == "edited" else valid},
        ) == 1
    assert reason in capsys.readouterr().err
    assert {p: p.read_bytes() for p in (path, *manual.iterdir())} == before
    collected, _, _ = collect_cases([manual])
    assert [case["id"] for case in acceptance_denominator(collected, verify_audit=True)] == ["prior"]


@pytest.mark.parametrize("indexes", [[2], [0, 0]])
def test_invalid_classify_indexes_excluded_despite_matching_old_digest(
    indexes: list[int], tmp_path: Path,
) -> None:
    from scripts.mark_benchmark_manual import build_manual_case

    # 模拟旧工具给已补齐默认值、但下标非法的用例签发了与内容完全匹配的摘要。
    case = build_manual_case("classify", _classify_case("sample"))
    assert case_content_digest(case) == canonical_case_digest("classify", case)
    case["expected"] = [{**case["expected"][0], "index": i} for i in indexes]
    row = {
        "digest_version": 2, "case_features": {"sample": "classify"},
        "content_digests": {"sample": case_content_digest(case)},
    }
    audit = tmp_path / "annotations.log"
    audit.write_text(json.dumps(row), encoding="utf-8")
    kept, stats = acceptance_denominator_detailed(
        [{**case, "feature": "classify"}], audit_paths=[audit], verify_audit=True,
    )
    assert not kept and stats["audit_digest_mismatch"] == 1


@pytest.mark.parametrize("indexes", [[], [0], [1], [1, 0]])
def test_valid_classify_indexes_are_approved_and_audited(
    indexes: list[int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    source = _classify_case("sample")
    source["expected"] = [{"index": i, "category": "活动通知"} for i in indexes]
    _write_fromweb(cases, "classify", [source])
    _feed_input(monkeypatch, ["e", "", "", "", "y"])
    assert main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]) == 0
    collected, _, _ = collect_cases([manual])
    accepted = acceptance_denominator(collected, verify_audit=True)
    assert len(accepted) == 1
    assert [entry["index"] for entry in accepted[0]["expected"]] == indexes


def test_interactive_approves_and_rejects_with_digest_and_full_detail(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    long_content = "很长的候选正文" + "甲" * 120 + "结尾"
    approved_case = _classify_case("case-yes")
    approved_case["messages"] = [
        {"msg_id": "m1", "content": long_content, "timestamp": "2026-05-01 14:30"}
    ]
    rejected_case = _classify_case("case-no")
    classify_source = _write_fromweb(cases, "classify", [approved_case, rejected_case])
    before_hash = _sha256(classify_source)
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "n", "12, 21", "start 应为 2026-05-04"])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    # 交互详情展示完整正文，不是清单里的 80 字预览
    assert long_content in captured.out
    assert "摘要：sha256:" in captured.out
    assert "通过 1，不通过 1" in captured.out
    assert "不通过状态码" in captured.out
    assert "12 时间值错误" in captured.out
    # 只有显式按 y 的用例进入人工核对集
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-yes"]
    assert payload["cases"][0]["origin"] == "manual"
    # 交互确认同样绑定当时的内容摘要并写 audit
    audit_lines = (manual_dir / "annotations.log").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    audit = json.loads(audit_lines[0])
    assert audit["ids"] == ["case-yes"]
    assert audit["digest_version"] == 2
    assert audit["content_digests"] == {
        "case-yes": canonical_case_digest("classify", payload["cases"][0])
    }
    assert audit["source_digests"] == {
        "case-yes": case_content_digest(approved_case)
    }
    rejection_lines = (
        manual_dir / "rejections.jsonl"
    ).read_text(encoding="utf-8").splitlines()
    assert len(rejection_lines) == 1
    rejection = json.loads(rejection_lines[0])
    assert rejection["feature"] == "classify"
    assert rejection["id"] == "case-no"
    assert rejection["source"] == "classify.fromweb.json"
    assert rejection["content_digest"] == (
        f"sha256:{case_content_digest(rejected_case)}"
    )
    assert rejection["codes"] == [12, 21]
    assert rejection["note"] == "start 应为 2026-05-04"
    assert rejection["ts"]
    assert "已记录 1 条不通过" in captured.out
    assert _sha256(classify_source) == before_hash


def test_interactive_quit_saves_confirmed_and_stops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [
            _classify_case("case-a"),
            _classify_case("case-b"),
            _classify_case("case-c"),
        ],
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "q"])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "[1/3]" in out
    assert "[2/3]" in out
    assert "[3/3]" not in out
    assert "未处理 2 条" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]


def test_interactive_eof_saves_confirmed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y"])
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "结束本轮并保存已确认的用例" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]


def test_interactive_keyboard_interrupt_saves_confirmed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    answers = iter(["y"])

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(answers)
        except StopIteration as exc:
            raise KeyboardInterrupt from exc

    monkeypatch.setattr("builtins.input", fake_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "收到中断，结束本轮并保存已确认的用例" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]


@pytest.mark.parametrize("interruption", [EOFError, KeyboardInterrupt])
def test_interactive_edit_interruption_saves_confirmed_and_discards_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], interruption: type[BaseException],
) -> None:
    cases = tmp_path / "cases"
    source = _write_fromweb(
        cases, "classify", [_classify_case(f"case-{letter}") for letter in "abcd"],
    )
    before = source.read_bytes()
    manual = tmp_path / "data" / "manual"
    answers = iter(["y", "n", "41", "正文缺失", "e", "ctx_rescue", "c"])

    def interrupted_input(_prompt: str = "") -> str:
        try:
            return next(answers)
        except StopIteration as exc:
            raise interruption from exc

    monkeypatch.setattr("builtins.input", interrupted_input)
    assert main(["--interactive", "--cases-dir", str(cases), "--manual-dir", str(manual)]) == 0
    out = capsys.readouterr().out
    assert "保存已确认的用例与不通过记录" in out and "[4/4]" not in out
    assert [case["id"] for case in _manual_payload(manual, "classify")["cases"]] == ["case-a"]
    audit = [json.loads(line) for line in (manual / "annotations.log").read_text(encoding="utf-8").splitlines()]
    assert len(audit) == 1 and audit[0]["ids"] == ["case-a"]
    rejections = [json.loads(line) for line in (manual / "rejections.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rejections) == 1 and rejections[0]["id"] == "case-b"
    assert rejections[0]["codes"] == [41] and rejections[0]["note"] == "正文缺失"
    assert source.read_bytes() == before


def test_interactive_invalid_input_reprompts_and_empty_skips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["z", "y", ""])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "请输入 y（通过）" in out
    assert "通过 1，不通过 0，跳过 1" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]


def test_interactive_skips_ambiguous_and_invalid_candidates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    valid = _classify_case("case-ok")
    invalid = _classify_case("case-bad")
    invalid["messages"] = []
    duplicate = _classify_case("case-dup")
    _write_fromweb(
        cases, "classify", [valid, invalid, duplicate, dict(duplicate)]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y"])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "歧义 id" in captured.err
    assert "校验失败" in captured.err
    assert "case-dup" not in captured.out
    assert "case-bad" not in captured.out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-ok"]


def test_interactive_feature_filter_and_limit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-cls"), _classify_case("case-cls-2")]
    )
    _write_fromweb(
        cases, "dedup", [_dedup_case("case-dd"), _dedup_case("case-dd-2")]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y"])

    code = main(
        [
            "--interactive",
            "--feature",
            "dedup",
            "--limit",
            "1",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "dedup · case-dd" in out
    assert "classify" not in out
    assert "case-dd-2" not in out
    assert "队列共 2 条，本轮按 --limit 显示前 1 条" in out
    assert "队列外另有 1 条未显示" in out
    payload = _manual_payload(manual_dir, "dedup")
    assert [case["id"] for case in payload["cases"]] == ["case-dd"]
    assert not (manual_dir / "classify.json").exists()


@pytest.mark.parametrize("damage", ["missing", "empty", "self"])
@pytest.mark.parametrize("route", ["interactive", "batch"])
def test_changed_head_requires_original_mapping_before_reapproval(
    damage: str, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness as Reviews,
    )
    from tests.test_judge_evidence_and_training_v2 import (
        TestTrainingExportBoundaryRepairs as Samples,
    )

    cases, manual, source, edited = Reviews.approved_changed_head(tmp_path, monkeypatch)
    audit_path = manual / "annotations.log"
    row = json.loads(audit_path.read_bytes())
    assert row.pop("original_ids") == {edited["id"]: source["id"]}
    if damage != "missing":
        row["original_ids"] = {} if damage == "empty" else {edited["id"]: edited["id"]}
    audit_path.write_text(json.dumps(row), encoding="utf-8")
    source["note"] = "源候选再次变化"
    Samples.write_cases(cases, "attach.candidates.json", "attach", [source])
    if route == "batch":
        # 有同名候选也不足以证明未改 ID，它的摘要不是审计中的源摘要。
        _write_fromweb(cases, "attach", [edited])
        _write_fromweb(cases, "dedup", [_dedup_case("unrelated")])
        args = _approve_argv(cases, manual, _ids_file(tmp_path, ["unrelated", source["id"]]))
    else:
        _feed_input(monkeypatch, ["y"])
        args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]

    before = Reviews.snapshot(manual)
    assert main(args) == 2
    assert Reviews.snapshot(manual) == before
    collected, _, _ = collect_cases([manual])
    assert [case["id"] for case in acceptance_denominator(collected, verify_audit=True)] == [edited["id"]]


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("route", ["interactive", "batch"])
def test_inherited_parent_cannot_replace_audited_source(
    changed: bool, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness as Reviews,
    )

    cases, manual, source, target = Reviews.approved_inherited_head(tmp_path, monkeypatch)
    log = manual / "annotations.log"
    row = json.loads(log.read_bytes())
    row["original_ids"][target["id"]] = "earlier"
    log.write_text(json.dumps(row), encoding="utf-8")
    if changed:
        source["note"] = "候选内容已变"
    # 错填的父项即使也可见、消息相同，仍然不是当时核对的源候选。
    inherited = {**source, "id": "earlier", "parent_case_ids": []}
    (cases / "attach.candidates.json").write_text(
        json.dumps({"feature": "attach", "cases": [source, inherited]}), encoding="utf-8",
    )
    if route == "batch":
        _write_fromweb(cases, "dedup", [_dedup_case("unrelated")])
        args = _approve_argv(cases, manual, _ids_file(tmp_path, ["unrelated", source["id"]]))
    else:
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("来源矛盾必须在展示前拒绝"))
        args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
    before = Reviews.snapshot(manual)
    assert main(args) == 2
    assert "源摘要" in capsys.readouterr().err
    assert Reviews.snapshot(manual) == before
    collected, _, _ = collect_cases([manual])
    assert [case["id"] for case in acceptance_denominator(collected, verify_audit=True)] == [target["id"]]


@pytest.mark.parametrize("evidence", ["changed", "ambiguous", "contradictory"])
def test_batch_checks_all_reviewed_targets_in_selected_feature(
    evidence: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness as Reviews,
    )

    setup = Reviews.approved_changed_head if evidence == "contradictory" else Reviews.approved_inherited_head
    cases, manual, source, target = setup(tmp_path, monkeypatch)
    other = {**source, "id": "independent", "parent_case_ids": []}
    if evidence == "changed":
        source["note"] = "多父目标已无匹配的源摘要"
    elif evidence == "ambiguous":
        _write_fromweb(cases, "attach", [source])
    else:
        log = manual / "annotations.log"
        row = json.loads(log.read_bytes())
        row["source_digests"][target["id"]] = case_content_digest(other)
        log.write_text(json.dumps(row), encoding="utf-8")
    (cases / "attach.candidates.json").write_text(
        json.dumps({"feature": "attach", "cases": [source, other]}), encoding="utf-8",
    )
    before = Reviews.snapshot(manual)
    assert main(_approve_argv(cases, manual, _ids_file(tmp_path, [other["id"]]))) == 2
    assert "源摘要" in capsys.readouterr().err
    assert Reviews.snapshot(manual) == before


def test_unique_source_digest_allows_same_target_with_inherited_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestReviewReapprovalAndCompleteness,
    )

    cases, manual, source, target = TestReviewReapprovalAndCompleteness.approved_inherited_head(tmp_path, monkeypatch)
    args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("来源未变应跳过"))
    assert main(args) == 0
    _feed_input(monkeypatch, ["e", "", "n", "", "", "", "", "y"])
    assert main([*args, "--include-approved"]) == 0
    saved, = _manual_payload(manual, "attach")["cases"]
    assert saved["id"] == target["id"] and saved["expected"]["attach"] is False
    first, second = (manual / "annotations.log").read_bytes().splitlines()
    assert json.loads(first)["original_ids"] == json.loads(second)["original_ids"] == {target["id"]: source["id"]}


@pytest.mark.parametrize("bad_id", ["", " \t", " leading", "trailing "])
@pytest.mark.parametrize("route", ["interactive", "batch", "original", "final"])
def test_approval_refuses_untrimmed_ids(
    bad_id: str, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    original = "valid" if route == "final" else bad_id
    source = _classify_case(original)
    _write_fromweb(cases, "classify", [source])
    if route == "interactive":
        _feed_input(monkeypatch, ["y"])
        assert main(["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]) == 2
    elif route == "batch":
        if original.strip():
            # 不应把选中的非法 ID 悄悄裁成另一个合法候选。
            _write_fromweb(cases, "classify", [source, _classify_case(original.strip())])
        assert main(_approve_argv(cases, manual, _ids_file(tmp_path, [original]))) != 0
    else:
        edited = _classify_case(bad_id if route == "final" else "valid")
        edited["parent_case_ids"] = [original]
        assert _approve_entries(
            [(original, None)], candidates={original: ("classify", source)}, sources={},
            ambiguous={}, cases_dir=cases, manual_dir=manual, dry_run=False,
            edited_cases={original: edited},
        ) == 1
    assert not manual.exists()


@pytest.mark.parametrize("inherited", [False, True])
def test_unchanged_id_can_be_reapproved_without_mapping_or_ids(
    inherited: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestTrainingExportBoundaryRepairs,
    )

    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    source = TestTrainingExportBoundaryRepairs.case("attach", id="unchanged")
    if inherited:
        source["parent_case_ids"] = ["earlier"]
    _write_fromweb(cases, "attach", [source])
    args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--interactive"]
    _feed_input(monkeypatch, ["e", "y", "", "", "", "", "y"])
    assert main(args) == 0
    log = manual / "annotations.log"
    row = json.loads(log.read_bytes())
    assert "original_ids" not in row and row.pop("ids") == ["unchanged"]
    log.write_text(json.dumps(row), encoding="utf-8")
    _feed_input(monkeypatch, ["y"])
    assert main([*args, "--include-approved"]) == 0
    assert len(log.read_text(encoding="utf-8").splitlines()) == 2
    assert _manual_payload(manual, "attach")["cases"][0]["expected"]["attach"] is True


@pytest.mark.parametrize("required,excluded,reason", [
    (["m", "m"], [], "重复"), (["m"], ["n", "n"], "重复"),
    (["m"], ["missing"], "本例"), (["m"], ["m"], "交叠"),
])
@pytest.mark.parametrize("route", ["interactive", "batch"])
def test_invalid_replay_truth_cannot_be_approved(
    required: list[str], excluded: list[str], reason: str, route: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    cases = tmp_path / "cases"
    cases.mkdir()
    manual = tmp_path / "data" / "manual"
    source: dict[str, Any] = {
        "id": "sample", "origin": "cards", "source_kind": "real",
        "messages": [{"msg_id": mid, "content": "活动通知"} for mid in ("m", "n")],
    }
    cards = [{"category": "活动通知", "required_msg_ids": required}]
    if route == "batch":
        source.update(expected_cards=cards, expected_excluded_msg_ids=excluded)
    path = _write_fromweb(tmp_path, "replay", [source])
    before = path.read_bytes()
    args = ["--cases-dir", str(cases), "--manual-dir", str(manual), "--replay-candidates", str(path)]
    if route == "interactive":
        _feed_input(monkeypatch, ["e", json.dumps(cards), ",".join(excluded), ""])
        assert main([*args, "--interactive"]) == 0
        captured = capsys.readouterr()
        assert "修正内容校验失败" in captured.err and "修正后完整详情" not in captured.out
    else:
        assert main([*args, "--approve", str(_ids_file(tmp_path, ["sample"]))]) == 1
        captured = capsys.readouterr()
    assert reason in captured.err
    assert path.read_bytes() == before
    assert not manual.exists() or not list(manual.iterdir())


@pytest.mark.parametrize("feature", ["classify", "replay"])
@pytest.mark.parametrize("route", ["interactive", "batch"])
def test_filtered_review_does_not_require_unrelated_attach_candidate(
    feature: str, route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_judge_evidence_and_training_v2 import (
        TestTrainingExportBoundaryRepairs,
    )

    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    source = TestTrainingExportBoundaryRepairs.case("attach", id="unchanged", parent_case_ids=["earlier"])
    _write_fromweb(cases, "attach", [source])
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual)]
    _feed_input(monkeypatch, ["e", "y", "", "", "", "", "y"])
    assert main([*base, "--interactive"]) == 0
    log = manual / "annotations.log"
    old_log = log.read_bytes()
    row = json.loads(old_log)
    assert row["actions"] == {"unchanged": "edit_approve"} and "original_ids" not in row
    old_attach = (manual / "attach.json").read_bytes()

    other = TestTrainingExportBoundaryRepairs.case("classify", id="independent")
    if feature == "replay":
        del other["expected"]
        other["expected_cards"] = []
        path = _write_fromweb(tmp_path, "replay", [other])
        args = [*base, "--replay-candidates", str(path)]
    else:
        _write_fromweb(cases, "classify", [other])
        args = [*base, "--feature", "classify"]
    if route == "interactive":
        _feed_input(monkeypatch, ["y"])
        args.append("--interactive")
    else:
        args.extend(["--approve", str(_ids_file(tmp_path, [other["id"]]))])
    assert main(args) == 0
    assert (manual / "attach.json").read_bytes() == old_attach
    assert log.read_bytes().startswith(old_log)
    assert [case["id"] for case in _manual_payload(manual, feature)["cases"]] == [other["id"]]
    collected, _, _ = collect_cases([manual])
    assert {c["id"] for c in acceptance_denominator(collected, verify_audit=True)} == {"unchanged", "independent"}

    # 筛选不豁免整份日志的结构校验。
    row["source_digests"] = {}
    log.write_bytes(json.dumps(row).encode() + b"\n" + log.read_bytes()[len(old_log):])
    before = {p: p.read_bytes() for p in manual.iterdir()}
    assert main(args) == 2
    assert {p: p.read_bytes() for p in manual.iterdir()} == before


@pytest.mark.parametrize("overrides", [
    None, {"original_ids": {"other": "source"}},
    {"ids": None}, {"ids": "case"}, {"ids": {"case": True}}, {"ids": [None]},
    {"ids": []}, {"ids": ["case", "case"]}, {"ids": ["other"]}, {"ids": ["case", "extra"]},
])
def test_latest_audit_invalid_final_ids_or_missing_source_refuses_review(
    overrides: dict[str, Any] | None, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cases = tmp_path / "cases"
    manual = tmp_path / "data" / "manual"
    _write_fromweb(cases, "classify", [_classify_case("case")])
    args = _approve_argv(cases, manual, _ids_file(tmp_path, ["case"]))
    assert main(args) == 0
    log = manual / "annotations.log"
    row = json.loads(log.read_bytes())
    del row["ids"]
    if overrides is None:
        row = {key: row[key] for key in ("digest_version", "case_features", "content_digests")}
    else:
        row.update(overrides)
    log.write_text(json.dumps(row), encoding="utf-8")
    before = {p: p.read_bytes() for p in manual.iterdir()}
    assert main(args) == 2
    assert "审计" in capsys.readouterr().err
    assert {p: p.read_bytes() for p in manual.iterdir()} == before


def test_interactive_skips_approved_by_default_and_rechecks_stale(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    assert main([*base, "--approve", str(_ids_file(tmp_path, ["case-a"]))]) == 0
    capsys.readouterr()

    # 已标注且内容未变的 case-a 默认跳过，只审 case-b
    _feed_input(monkeypatch, ["y"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "跳过 1 条已标注且内容未变的用例" in out
    assert "case-a" not in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a", "case-b"]

    # 候选内容变化后，同 id 重新进入队列并提示覆盖旧版本
    changed = _classify_case("case-a")
    changed["note"] = "候选内容已更新"
    _write_fromweb(cases, "classify", [changed, _classify_case("case-b")])
    _feed_input(monkeypatch, ["y"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "已标注但内容有变化" in out
    assert "确认会覆盖旧版本" in out
    assert "选 n/s 会保留旧版本，不会删除" in out
    payload = _manual_payload(manual_dir, "classify")
    case_a = next(case for case in payload["cases"] if case["id"] == "case-a")
    assert case_a["note"] == "候选内容已更新"


def test_interactive_include_approved_reexamines_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    assert main([*base, "--approve", str(_ids_file(tmp_path, ["case-a"]))]) == 0
    capsys.readouterr()
    before = _sha256(manual_dir / "classify.json")

    _feed_input(monkeypatch, ["n", "23", "边界不清"])
    assert main(["--interactive", "--include-approved", *base]) == 0
    out = capsys.readouterr().out
    assert "classify · case-a" in out
    assert "（已标注且内容未变）" in out
    assert "选 n/s 会保留现有版本，不会删除" in out
    assert "已记录 1 条不通过" in out
    assert _sha256(manual_dir / "classify.json") == before
    rejection = json.loads(
        (manual_dir / "rejections.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rejection["id"] == "case-a"
    assert rejection["codes"] == [23]
    assert rejection["note"] == "边界不清"


def test_interactive_dry_run_and_no_approval_write_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]

    _feed_input(monkeypatch, ["y"])
    assert main(["--interactive", "--dry-run", *base]) == 0
    out = capsys.readouterr().out
    assert "[dry-run]" in out
    assert not manual_dir.exists()

    _feed_input(monkeypatch, ["s"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "没有通过或不通过记录，未写入任何文件" in out
    assert not manual_dir.exists()


def test_interactive_flag_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    base = ["--cases-dir", str(cases)]
    ids = _ids_file(tmp_path, ["case-cls-1"])

    assert main(["--interactive", "--approve", str(ids), *base]) == 2
    assert "不能同时使用" in capsys.readouterr().err
    assert main(["--interactive", "--review-sheet", "-", *base]) == 2
    assert "不能同时使用" in capsys.readouterr().err
    assert main(["--limit", "1", *base]) == 2
    assert "--limit 只能与 --interactive 连用" in capsys.readouterr().err
    assert main(["--interactive", "--limit", "0", *base]) == 2
    assert "--limit 必须为正整数" in capsys.readouterr().err
    assert main(["--interactive", "--limit", "-1", *base]) == 2
    assert "--limit 必须为正整数" in capsys.readouterr().err
    assert main(["--include-approved", *base]) == 2
    assert "--include-approved 只能与 --interactive 连用" in capsys.readouterr().err


def test_render_case_detail_includes_full_fields_for_all_features() -> None:
    classify = _classify_case()
    classify["messages"] = [
        {
            "msg_id": "m1",
            "content": "第一行\n第二行",
            "timestamp": 1777617000,
            "image_urls": ["https://example.invalid/a.png"],
            "article_url": "https://example.invalid/post",
        },
        {"msg_id": "m2", "content": "闲聊一句", "timestamp": 0},
    ]
    classify["expected"] = [
        {
            "index": 0,
            "category": "活动通知",
            "subject": "团购水果",
            "start": "2026-05-03",
            "end": "2026-05-04",
            "times": [
                {"type": "start", "time": "2026-05-03 15:00", "label": "开始"}
            ],
        }
    ]
    classify_text = render_case_detail("classify", classify)
    assert "消息（2 条）" in classify_text
    assert "第一行\n      第二行" in classify_text
    assert "图片：https://example.invalid/a.png" in classify_text
    assert "文章：https://example.invalid/post" in classify_text
    readable = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1777617000))
    assert f"时间={readable}（1777617000）" in classify_text
    assert "时间=0" not in classify_text
    assert (
        "index=0 分类=活动通知 主体=团购水果 start=2026-05-03 end=2026-05-04"
        in classify_text
    )
    assert "times=[start=2026-05-03 15:00（开始）]" in classify_text
    assert "expected 之外的 index 视为闲聊/噪声" in classify_text

    empty_expected = _classify_case()
    empty_expected["expected"] = []
    assert "期望：（无；全部消息视为闲聊/噪声）" in render_case_detail(
        "classify", empty_expected
    )

    dedup_text = render_case_detail("dedup", _dedup_case())
    assert "历史卡片 items（1 张）" in dedup_text
    assert "query（新消息）" in dedup_text
    assert "期望：same=False" in dedup_text

    merge_text = render_case_detail("merge", _merge_case())
    assert "head（先出现）" in merge_text
    assert "tail（后出现）" in merge_text
    assert "期望：merge=False" in merge_text

    title_text = render_case_detail("title", _title_case())
    assert "message" in title_text
    assert "期望：keywords=团购" in title_text

    title_with_fields = _title_case()
    title_with_fields["old_title"] = "旧标题"
    title_with_fields["key_info"] = "关键词信息"
    title_with_fields["expected"] = {"title": "新标题"}
    title_with_fields_text = render_case_detail("title", title_with_fields)
    assert "old_title：旧标题" in title_with_fields_text
    assert "key_info：关键词信息" in title_with_fields_text
    assert "期望：title=新标题" in title_with_fields_text

    leading_blank = _classify_case()
    leading_blank["messages"] = [
        {"msg_id": "m1", "content": "\n第二行", "timestamp": "2026-05-01 14:30"}
    ]
    assert "    内容：\n      第二行" in render_case_detail("classify", leading_blank)


def test_interactive_discard_exit_writes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "x"])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "放弃本轮" in out
    assert "已放弃本轮确认结果，未写入任何文件" in out
    assert not manual_dir.exists()


def test_interactive_empty_queue_does_not_prompt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    assert main([*base, "--approve", str(_ids_file(tmp_path, ["case-a"]))]) == 0
    capsys.readouterr()

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("空队列不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(["--interactive", *base])
    out = capsys.readouterr().out
    assert code == 0
    assert "没有需要核对的候选。" in out


def test_interactive_precheck_rejects_conflicting_categories_before_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [_classify_case()],
        categories=[{"name": "候选类别"}],
    )
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    (manual_dir / "classify.json").write_text(
        json.dumps(
            {
                "feature": "classify",
                "description": "既有核对集",
                "categories": [{"name": "既有类别"}],
                "cases": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("预检失败不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "类别配置与既有人工核对集不一致" in err


def test_interactive_precheck_rejects_invalid_categories_before_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [_classify_case()],
        categories=[None],
    )
    manual_dir = tmp_path / "data" / "manual"

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("预检失败不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "未通过基准加载模型校验" in err


def test_interactive_rejects_unsafe_manual_dir_before_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("路径预检失败不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    outside = tmp_path / "outside"
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(outside),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "只允许写入用户数据目录内" in err

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(_REPO / "manual-should-not-exist"),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "仓库工作区" in err


def test_interactive_rejects_corrupt_existing_manual_before_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    (manual_dir / "classify.json").write_text("{bad json", encoding="utf-8")

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("既有核对集损坏不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "既有手工核对集不可读" in err


def test_interactive_cross_feature_duplicate_id_with_feature_filter(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("shared-id")])
    _write_fromweb(cases, "dedup", [_dedup_case("shared-id")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y"])

    code = main(
        [
            "--interactive",
            "--feature",
            "dedup",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "dedup · shared-id" in out
    payload = _manual_payload(manual_dir, "dedup")
    assert [case["id"] for case in payload["cases"]] == ["shared-id"]
    assert not (manual_dir / "classify.json").exists()


def test_feature_filter_ignores_unselected_bad_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    cases.mkdir(parents=True)
    (cases / "classify.fromweb.json").write_text("{bad json", encoding="utf-8")
    _write_fromweb(cases, "dedup", [_dedup_case("case-dd-1")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y"])

    code = main(
        [
            "--interactive",
            "--feature",
            "dedup",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "classify.fromweb.json" not in captured.err
    payload = _manual_payload(manual_dir, "dedup")
    assert [case["id"] for case in payload["cases"]] == ["case-dd-1"]


def test_interactive_multiple_features_single_audit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-cls-1")])
    _write_fromweb(cases, "dedup", [_dedup_case("case-dd-1")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "y"])

    code = main(
        [
            "--interactive",
            "--feature",
            "classify",
            "--feature",
            "dedup",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert [case["id"] for case in _manual_payload(manual_dir, "classify")["cases"]] == [
        "case-cls-1"
    ]
    assert [case["id"] for case in _manual_payload(manual_dir, "dedup")["cases"]] == [
        "case-dd-1"
    ]
    audit_lines = (manual_dir / "annotations.log").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    audit = json.loads(audit_lines[0])
    assert audit["ids"] == ["case-cls-1", "case-dd-1"]
    assert audit["features"] == ["classify", "dedup"]
    assert audit["count"] == 2


def test_interactive_uppercase_whitespace_and_s_skip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [
            _classify_case("case-a"),
            _classify_case("case-b"),
            _classify_case("case-c"),
        ],
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, [" S ", " Y ", " Q "])

    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "通过 1，不通过 0，跳过 1；未处理 1 条" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-b"]


def test_interactive_unicode_decode_error_reprompts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    calls = {"count": 0}
    answers = iter(["n", "", ""])

    def fake_input(_prompt: str = "") -> str:
        calls["count"] += 1
        if calls["count"] == 1:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad input")
        try:
            return next(answers)
        except StopIteration as exc:
            raise EOFError from exc

    monkeypatch.setattr("builtins.input", fake_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert calls["count"] == 4
    assert "输入解码失败，请重新输入" in out
    assert not (manual_dir / "classify.json").exists()
    rejection = json.loads(
        (manual_dir / "rejections.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rejection["id"] == "case-a"
    assert rejection["codes"] == []
    assert rejection["note"] == ""


def test_interactive_save_failure_rolls_back(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-cls-1")])
    _write_fromweb(cases, "dedup", [_dedup_case("case-dd-1")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "y"])
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟磁盘故障")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚" in err
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "dedup.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    assert not list(manual_dir.glob(".rollback-*"))


def test_review_sheet_interactive_command_includes_feature_filter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    code = main(
        ["--cases-dir", str(cases), "--feature", "classify", "--feature", "classify"]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "python scripts/mark_benchmark_manual.py --interactive" in out
    assert '--cases-dir "' + str(cases) + '" --feature classify' in out
    assert "--feature classify --feature classify" not in out


def test_interactive_keyboard_interrupt_before_approval_message(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"

    def fake_input(_prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", fake_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "收到中断，结束本轮，未确认任何用例" in out
    assert "保存已确认的用例" not in out
    assert not manual_dir.exists()


def test_interactive_quit_without_approval_message(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["q"])
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "结束本轮，未确认任何用例" in out
    assert not manual_dir.exists()


def test_interactive_precheck_rejects_source_alias_before_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    source = _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    try:
        os.link(source, manual_dir / "classify.json")
    except OSError as exc:
        pytest.skip(f"当前环境不支持硬链接：{exc}")

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("路径别名预检失败不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err


def test_interactive_rejection_code_prompt_rejects_unknown_and_supports_help(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["n", "?", "99", "12, 21 12", "备注"])
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "时间相关" in out
    assert "未知或非法状态码：99" in out
    rejection = json.loads(
        (manual_dir / "rejections.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert rejection["codes"] == [12, 21]
    assert rejection["note"] == "备注"


def test_interactive_rejection_only_list_and_later_approval(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    base = [
        "--cases-dir",
        str(cases),
        "--manual-dir",
        str(manual_dir),
    ]
    _feed_input(monkeypatch, ["n", "41", "正文缺失"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "已记录 1 条不通过" in out
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    assert (manual_dir / "rejections.jsonl").exists()

    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0
    listed = capsys.readouterr().out
    assert "拒绝记录 1 条" in listed
    assert "未通过" in listed
    assert "状态码=41" in listed
    assert "备注：正文缺失" in listed

    _feed_input(monkeypatch, ["y"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "上次不通过：状态码 41；备注：正文缺失" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]
    assert len(
        (manual_dir / "rejections.jsonl").read_text(encoding="utf-8").splitlines()
    ) == 1

    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0
    listed = capsys.readouterr().out
    assert "[已通过]" in listed


def test_interactive_rejection_discard_x_discards_records(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases, "classify", [_classify_case("case-a"), _classify_case("case-b")]
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["n", "12", "备注", "x"])
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "放弃本轮" in out
    assert not manual_dir.exists()


def test_interactive_rejection_dry_run_writes_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["n", "12", "备注"])
    code = main(
        [
            "--interactive",
            "--dry-run",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "[dry-run] 将追加拒绝记录" in out
    assert "未写入任何文件（含拒绝记录）" in out
    assert not manual_dir.exists()


def test_interactive_rejection_and_approval_atomic_rollback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-cls-1")])
    _write_fromweb(cases, "dedup", [_dedup_case("case-dd-1")])
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "n", "12", "备注"])
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("模拟磁盘故障")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚" in err
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    assert not (manual_dir / "rejections.jsonl").exists()
    assert not list(manual_dir.glob(".rollback-*"))


def test_interactive_previous_rejection_stale_note_when_candidate_changed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    _feed_input(monkeypatch, ["n", "12", "旧备注"])
    assert main(["--interactive", *base]) == 0
    capsys.readouterr()

    changed = _classify_case("case-a")
    changed["note"] = "候选已更新"
    _write_fromweb(cases, "classify", [changed])
    _feed_input(monkeypatch, ["s"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "上次不通过（候选内容已变化，原备注可能过期）：状态码 12；备注：旧备注" in out


def test_list_rejections_missing_corrupt_filter_and_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manual_dir = tmp_path / "data" / "manual"
    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0
    assert "没有拒绝记录" in capsys.readouterr().out

    assert (
        main(
            [
                "--list-rejections",
                "--interactive",
                "--manual-dir",
                str(manual_dir),
            ]
        )
        == 2
    )
    assert "--list-rejections" in capsys.readouterr().err

    manual_dir.mkdir(parents=True)
    records = [
        {
            "ts": "2026-12-19T10:00:00",
            "feature": "classify",
            "id": "c1",
            "source": "classify.fromweb.json",
            "content_digest": "sha256:0000000000000001",
            "codes": [12],
            "note": "n1",
        },
        {
            "ts": "2026-12-19T10:01:00",
            "feature": "dedup",
            "id": "d1",
            "source": "dedup.fromweb.json",
            "content_digest": "sha256:0000000000000002",
            "codes": [51],
            "note": "",
        },
    ]
    (manual_dir / "rejections.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    assert (
        main(
            [
                "--list-rejections",
                "--feature",
                "dedup",
                "--manual-dir",
                str(manual_dir),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "d1" in out and "状态码=51" in out
    assert "c1" not in out

    (manual_dir / "rejections.jsonl").write_text("{bad json", encoding="utf-8")
    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 2
    assert "拒绝记录" in capsys.readouterr().err


def test_interactive_rejection_log_alias_precheck(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    source = _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    try:
        os.link(source, manual_dir / "rejections.jsonl")
    except OSError as exc:
        pytest.skip(f"当前环境不支持硬链接：{exc}")

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("拒绝日志别名预检失败不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "同一实体" in err


def test_rejection_note_with_unicode_line_separators_roundtrips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    note = "含\u2028分隔\u2029和\u0085备注"
    _feed_input(monkeypatch, ["n", "12", note])
    assert (
        main(
            [
                "--interactive",
                "--cases-dir",
                str(cases),
                "--manual-dir",
                str(manual_dir),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0
    out = capsys.readouterr().out
    assert note in out
    _feed_input(monkeypatch, ["s"])
    assert (
        main(
            [
                "--interactive",
                "--cases-dir",
                str(cases),
                "--manual-dir",
                str(manual_dir),
            ]
        )
        == 0
    )
    assert "上次不通过" in capsys.readouterr().out


def test_interactive_eof_during_rejection_details_stops_without_rendering_next(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [
            _classify_case("case-a"),
            _classify_case("case-b"),
            _classify_case("case-c"),
        ],
    )
    manual_dir = tmp_path / "data" / "manual"
    _feed_input(monkeypatch, ["y", "n"])
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "[3/3]" not in out
    assert "输入结束，结束本轮并保存已确认的用例。" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]
    assert not (manual_dir / "rejections.jsonl").exists()


def test_interactive_keyboard_interrupt_during_rejection_details_stops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [
            _classify_case("case-a"),
            _classify_case("case-b"),
            _classify_case("case-c"),
        ],
    )
    manual_dir = tmp_path / "data" / "manual"
    answers = iter(["y", "n"])

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(answers)
        except StopIteration as exc:
            raise KeyboardInterrupt from exc

    monkeypatch.setattr("builtins.input", fake_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "[3/3]" not in out
    assert "收到中断，结束本轮并保存已确认的用例。" in out
    payload = _manual_payload(manual_dir, "classify")
    assert [case["id"] for case in payload["cases"]] == ["case-a"]
    assert not (manual_dir / "rejections.jsonl").exists()


def test_interactive_rejection_only_quit_and_interrupt_messages(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [_classify_case("case-a"), _classify_case("case-b")],
    )
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    _feed_input(monkeypatch, ["n", "12", "备注", "q"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "结束本轮并保存不通过记录" in out
    assert "已记录 1 条不通过" in out
    assert len(
        (manual_dir / "rejections.jsonl").read_text(encoding="utf-8").splitlines()
    ) == 1

    manual_dir2 = tmp_path / "data" / "manual2"
    answers = iter(["n", "12", "备注"])

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(answers)
        except StopIteration as exc:
            raise KeyboardInterrupt from exc

    monkeypatch.setattr("builtins.input", fake_input)
    assert (
        main(
            [
                "--interactive",
                "--cases-dir",
                str(cases),
                "--manual-dir",
                str(manual_dir2),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "收到中断，结束本轮并保存不通过记录" in out
    assert len(
        (manual_dir2 / "rejections.jsonl").read_text(encoding="utf-8").splitlines()
    ) == 1


def test_interactive_rejection_log_replace_failure_rolls_back_existing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mark_benchmark_manual as module

    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-cls-1")])
    _write_fromweb(cases, "dedup", [_dedup_case("case-dd-1")])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    previous = {
        "ts": "2026-12-19T10:00:00",
        "feature": "classify",
        "id": "old",
        "source": "classify.fromweb.json",
        "content_digest": "sha256:0000000000000001",
        "codes": [12],
        "note": "旧记录",
    }
    previous_bytes = (
        json.dumps(previous, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    (manual_dir / "rejections.jsonl").write_bytes(previous_bytes)
    _feed_input(monkeypatch, ["y", "n", "12", "新备注"])
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src: os.PathLike[str], dst: os.PathLike[str]) -> None:
        calls["count"] += 1
        if calls["count"] == 3:
            raise OSError("模拟拒绝日志替换失败")
        real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", flaky_replace)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "回滚" in err
    assert not (manual_dir / "classify.json").exists()
    assert not (manual_dir / "annotations.log").exists()
    assert (manual_dir / "rejections.jsonl").read_bytes() == previous_bytes
    assert not list(manual_dir.glob(".rollback-*"))


def test_load_rejections_validation_and_interactive_precheck(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    bad_payloads = [
        "[]\n",
        '{"feature":"classify"}\n',
        (
            '{"ts":"2026-12-19T10:00:00","feature":"classify","id":"c1",'
            '"source":"classify.fromweb.json","content_digest":"sha256:0000000000000001",'
            '"codes":[true],"note":""}\n'
        ),
    ]
    for payload in bad_payloads:
        (manual_dir / "rejections.jsonl").write_text(payload, encoding="utf-8")
        assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 2
        assert "拒绝记录" in capsys.readouterr().err

    (manual_dir / "rejections.jsonl").write_text("{bad json", encoding="utf-8")
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])

    def fail_input(_prompt: str = "") -> str:
        raise AssertionError("拒绝记录损坏不应进入输入")

    monkeypatch.setattr("builtins.input", fail_input)
    code = main(
        [
            "--interactive",
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
        ]
    )
    assert code == 2
    assert "拒绝记录" in capsys.readouterr().err


def test_review_sheet_cannot_alias_rejection_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case("case-a")])
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    rejection_log = manual_dir / "rejections.jsonl"
    rejection_log.write_text("", encoding="utf-8")
    review_path = tmp_path / "data" / "review.md"
    try:
        os.link(rejection_log, review_path)
    except OSError as exc:
        pytest.skip(f"当前环境不支持硬链接：{exc}")

    code = main(
        [
            "--cases-dir",
            str(cases),
            "--manual-dir",
            str(manual_dir),
            "--review-sheet",
            str(review_path),
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "受保护文件重合" in err


def test_interactive_rejection_latest_display_and_skip_does_not_consume_input(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(
        cases,
        "classify",
        [_classify_case("case-a"), _classify_case("case-b")],
    )
    manual_dir = tmp_path / "data" / "manual"
    base = ["--cases-dir", str(cases), "--manual-dir", str(manual_dir)]
    _feed_input(monkeypatch, ["n", "12", "first", "s"])
    assert main(["--interactive", *base]) == 0
    capsys.readouterr()
    _feed_input(monkeypatch, ["n", "21", "second", "s"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "上次不通过：状态码 12；备注：first" in out
    _feed_input(monkeypatch, ["s", "s"])
    assert main(["--interactive", *base]) == 0
    out = capsys.readouterr().out
    assert "上次不通过：状态码 21；备注：second" in out
    assert "备注：first" not in out


def test_list_rejections_corrupt_manual_marks_status_unknown_and_filters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manual_dir = tmp_path / "data" / "manual"
    manual_dir.mkdir(parents=True)
    records = [
        {
            "ts": "2026-12-19T10:00:00",
            "feature": "classify",
            "id": "c1",
            "source": "classify.fromweb.json",
            "content_digest": "sha256:0000000000000001",
            "codes": [12],
            "note": "",
        },
        {
            "ts": "2026-12-19T10:01:00",
            "feature": "dedup",
            "id": "d1",
            "source": "dedup.fromweb.json",
            "content_digest": "sha256:0000000000000002",
            "codes": [51],
            "note": "",
        },
    ]
    (manual_dir / "rejections.jsonl").write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    (manual_dir / "classify.json").write_text("{bad", encoding="utf-8")

    assert (
        main(
            [
                "--list-rejections",
                "--feature",
                "dedup",
                "--manual-dir",
                str(manual_dir),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "d1" in captured.out
    assert "classify" not in captured.err

    assert main(["--list-rejections", "--manual-dir", str(manual_dir)]) == 0
    captured = capsys.readouterr()
    assert "[状态未知]" in captured.out
    assert "无法读取人工核对集" in captured.err
