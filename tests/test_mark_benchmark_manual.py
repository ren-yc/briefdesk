"""benchmark 人工核对标注脚本单测（合成 fromweb 夹具 + tmp 数据目录）。

失败模式：人工核对集是验收分母的唯一来源，写入路径若改源文件、或对未知 id
部分写入、或把数据写进仓库，验收口径会被污染且事后无法区分。这里钉的是：
默认只读不落盘、显式 ids 才写、源文件字节不变、同 id 幂等、仓库内路径拒绝、
audit 可回溯。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from scripts.eval_denominators import acceptance_denominator, collect_cases
from scripts.mark_benchmark_manual import (
    build_review_sheet,
    load_candidates,
    main,
    merge_manual_cases,
    parse_ids_file,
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
    _write_fromweb(cases, "classify", [_classify_case()])
    _write_fromweb(cases, "dedup", [_dedup_case()])

    code = main(["--cases-dir", str(cases)])
    out = capsys.readouterr().out
    assert code == 0
    # 清单要素：feature 分栏、id、note、期望摘要、80 字输入预览
    assert "## classify（1 条）" in out
    assert "case-cls-1" in out
    assert "团购通知应归活动通知" in out
    assert "期望：" in out and "分类=活动通知" in out
    assert "输入：" in out and "周六下午3点团购水果" in out
    # 只读承诺：不建 manual-cases、不改候选目录
    assert not (tmp_path / "data" / "benchmark" / "manual-cases").exists()
    assert {path.name for path in cases.iterdir()} == {
        "classify.fromweb.json",
        "dedup.fromweb.json",
    }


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
    out = capsys.readouterr().out
    assert code == 0
    assert "验收跑法" in out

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


def test_parse_ids_file_comments_and_dedup(tmp_path: Path) -> None:
    path = tmp_path / "ids.txt"
    path.write_text(
        "# 人工核对确认\n"
        "case-a\n"
        "\n"
        "case-b  # 行尾注释\n"
        "case-a\n",
        encoding="utf-8",
    )
    assert parse_ids_file(path) == ["case-a", "case-b"]


def test_load_candidates_warns_on_bad_file(tmp_path: Path) -> None:
    cases = tmp_path / "cases"
    _write_fromweb(cases, "classify", [_classify_case()])
    (cases / "merge.fromweb.json").write_text("{not json", encoding="utf-8")
    candidates, sources, warnings = load_candidates(cases)
    assert list(candidates) == ["case-cls-1"]
    assert "classify" in sources
    assert any("merge.fromweb.json" in warning for warning in warnings)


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


def _write_manual_payload(manual_dir: Path, feature: str, cases: list[Any]) -> Path:
    manual_dir.mkdir(parents=True, exist_ok=True)
    path = manual_dir / f"{feature}.json"
    path.write_text(
        json.dumps({"feature": feature, "cases": cases}, ensure_ascii=False, indent=2),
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

    def failing_restore(path: Path, previous: bytes | None) -> None:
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
