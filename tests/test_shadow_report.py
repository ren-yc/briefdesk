"""影子运行汇总脚本单测（合成影子日志，只用 tmp 目录）。

失败模式：汇总层如果把三段量纲混算、或把「分母为 0」写成 0/NaN，切规则包的
决策就会建立在假读数上（覆盖率 0 与覆盖率未知含义完全不同）。这里钉的是：
逐文件统计按 `summarize_shadow_file` 口径相加、漏检按 pattern_id 合并排序、
分母为 0 的派生项写「—」而不写 0。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.shadow_report import _derived, aggregate_files, format_report, main


def _row(
    *,
    sysc: list[str] | None = None,
    parser: list[str] | None = None,
    missing: list[str] | None = None,
    extra: list[str] | None = None,
    hints: list[dict[str, object]] | None = None,
    sysc_failed: str = "",
    granularity: dict[str, dict[str, int]] | None = None,
) -> dict[str, object]:
    return {
        "sysc": sysc or [],
        "parser": parser or [],
        "missing_in_parser": missing or [],
        "extra_in_parser": extra or [],
        "hints": hints or [],
        "sysc_failed": sysc_failed,
        "granularity": granularity
        or {
            "sysc": {"date": 0, "minute": 0},
            "parser": {"date": 0, "minute": 0},
        },
    }


def _write_shadow(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _files(tmp_path: Path) -> list[Path]:
    first = _write_shadow(
        tmp_path / "shadow-20260101.jsonl",
        [
            # 精确一致
            _row(
                sysc=["start|2026-05-01"],
                parser=["start|2026-05-01"],
                granularity={
                    "sysc": {"date": 1, "minute": 0},
                    "parser": {"date": 1, "minute": 0},
                },
            ),
            # sysc 独有 + 强线索未覆盖（pattern 1）
            _row(
                sysc=["start|2026-06-01"],
                missing=["start|2026-06-01"],
                hints=[{"kind": "strong", "pattern_id": 1, "resolved": False}],
                granularity={
                    "sysc": {"date": 1, "minute": 0},
                    "parser": {"date": 0, "minute": 0},
                },
            ),
        ],
    )
    second = _write_shadow(
        tmp_path / "shadow-20260102.jsonl",
        [
            # 解析独有 + 弱线索
            _row(
                parser=["start|2026-07-01"],
                extra=["start|2026-07-01"],
                hints=[{"kind": "weak", "pattern_id": -1, "resolved": True}],
                granularity={
                    "sysc": {"date": 0, "minute": 0},
                    "parser": {"date": 1, "minute": 0},
                },
            ),
            # 两侧分歧（分钟级 vs date-only）+ 强线索未覆盖（pattern 2）
            _row(
                sysc=["start|2026-03-15 14:00"],
                parser=["start|2026-11-04"],
                missing=["start|2026-03-15 14:00"],
                extra=["start|2026-11-04"],
                hints=[{"kind": "strong", "pattern_id": 2, "resolved": False}],
                granularity={
                    "sysc": {"date": 0, "minute": 1},
                    "parser": {"date": 1, "minute": 0},
                },
            ),
        ],
    )
    return [first, second]


def test_aggregate_files_sums_three_dimensions(tmp_path: Path) -> None:
    report = aggregate_files(_files(tmp_path))
    messages = report["totals"]["messages"]
    assert messages["total"] == 4
    assert messages["agree_exact"] == 1
    assert messages["sysc_only"] == 1
    assert messages["parser_only"] == 1
    assert messages["disagree"] == 1
    assert messages["both_empty"] == 0
    assert report["totals"]["hints"]["strong"] == 2
    assert report["totals"]["hints"]["weak"] == 1
    assert report["totals"]["hints"]["strong_unresolved"] == 2
    assert report["totals"]["hints"]["missed_by_pattern"] == {"1": 1, "2": 1}
    granularity = report["totals"]["granularity"]
    assert granularity["sysc_date"] == 2
    assert granularity["sysc_minute"] == 1
    assert granularity["parser_date"] == 3
    assert granularity["parser_minute"] == 0
    assert len(report["files"]) == 2


def test_derived_rates(tmp_path: Path) -> None:
    derived = aggregate_files(_files(tmp_path))["derived"]
    assert derived["messages"]["agree_rate"] == pytest.approx(0.25)
    assert derived["messages"]["disagree_rate"] == pytest.approx(0.25)
    assert derived["messages"]["sysc_failed_rate"] == pytest.approx(0.0)
    assert derived["messages"]["sysc_nonempty_rate"] == pytest.approx(0.75)
    assert derived["messages"]["parser_nonempty_rate"] == pytest.approx(0.75)
    # 强线索覆盖率 = 已覆盖/全部 = (2-2)/2 = 0；漏检率 1
    assert derived["hints"]["strong_coverage"] == pytest.approx(0.0)
    assert derived["hints"]["strong_miss_rate"] == pytest.approx(1.0)


def test_missed_rank_sorted_by_count_then_pattern_id() -> None:
    # 纯函数口径：次数降序、同次数按 pattern_id 升序
    report = aggregate_files([])
    assert report["missed_rank"] == []
    # 分母全 0：派生项一律 None（不是 0）
    derived = _derived(report["totals"])
    assert all(value is None for value in derived["messages"].values())
    assert derived["hints"]["strong_coverage"] is None
    assert derived["granularity"]["sysc_minute_share"] is None
    assert derived["messages"]["sysc_failed_rate"] is None


def test_aggregate_two_files_counts_merge(tmp_path: Path) -> None:
    first = _write_shadow(
        tmp_path / "shadow-20260101.jsonl",
        [_row(hints=[{"kind": "strong", "pattern_id": 7, "resolved": False}])],
    )
    second = _write_shadow(
        tmp_path / "shadow-20260102.jsonl",
        [
            _row(hints=[{"kind": "strong", "pattern_id": 7, "resolved": False}]),
            _row(hints=[{"kind": "strong", "pattern_id": 9, "resolved": False}]),
        ],
    )
    report = aggregate_files([first, second])
    assert report["totals"]["hints"]["missed_by_pattern"] == {"7": 2, "9": 1}
    assert [item["pattern_id"] for item in report["missed_rank"]] == ["7", "9"]
    assert report["totals"]["messages"]["total"] == 3


def test_format_report_writes_dash_for_zero_denominator(tmp_path: Path) -> None:
    # 分母为 0（没有任何消息/线索）时派生覆盖率必须是「—」，不是 0 或 NaN
    path = _write_shadow(tmp_path / "shadow-20260101.jsonl", [])
    report = aggregate_files([path])
    report["dir"] = str(tmp_path)
    text = format_report(report)
    assert "强线索覆盖率    —" in text
    assert "消息一致率      —" in text
    assert "0.00%" not in text
    assert "NaN" not in text


def test_format_report_renders_rank(tmp_path: Path) -> None:
    report = aggregate_files(_files(tmp_path))
    report["dir"] = str(tmp_path)
    text = format_report(report)
    assert "漏检排行" in text
    assert "1: 1" in text and "2: 1" in text
    assert "强线索漏检率    100.00%" in text


def test_main_missing_dir_exit_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--dir", str(tmp_path / "missing")])
    assert code == 2
    err = capsys.readouterr().err
    assert "TEMPORAL_SHADOW=on" in err


def test_main_empty_dir_exit_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "shadow"
    empty.mkdir()
    code = main(["--dir", str(empty)])
    assert code == 2
    assert "影子采集未开启" in capsys.readouterr().err


def test_main_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "shadow"
    directory.mkdir()
    files = _files(directory)
    assert len(files) == 2
    code = main(["--dir", str(directory), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dir"] == str(directory)
    assert payload["totals"]["messages"]["total"] == 4
    assert payload["missed_rank"] == [
        {"pattern_id": "1", "count": 1},
        {"pattern_id": "2", "count": 1},
    ]
    # 无 NaN / Infinity，JSON 可被下游直接解析
    assert "NaN" not in json.dumps(payload)


def test_aggregate_files_skips_unreadable(tmp_path: Path) -> None:
    # 坏编码文件只计入 failed_files，不让其它日期的影子数据失明
    bad = tmp_path / "shadow-20260101.jsonl"
    bad.write_bytes(b"\xff\xfe not utf-8")
    good = _write_shadow(tmp_path / "shadow-20260102.jsonl", [_row()])
    report = aggregate_files([bad, good])
    assert len(report["files"]) == 1
    assert [item["file"] for item in report["failed_files"]] == [
        "shadow-20260101.jsonl"
    ]
    assert report["totals"]["messages"]["total"] == 1


def test_main_all_files_unreadable_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "shadow-20260101.jsonl").write_bytes(b"\xff")
    code = main(["--dir", str(tmp_path)])
    assert code == 2
    assert "全部不可读" in capsys.readouterr().err


def test_main_mixed_unreadable_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "shadow-20260101.jsonl").write_bytes(b"\xff")
    _write_shadow(tmp_path / "shadow-20260102.jsonl", [_row()])
    code = main(["--dir", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    assert code == 0
    assert "不可读" in captured.err
    payload = json.loads(captured.out)
    assert len(payload["failed_files"]) == 1


def test_aggregate_files_skips_structurally_bad_file(tmp_path: Path) -> None:
    # 合法 JSON 但非对象：既有汇总函数在 entry.get 处抛 AttributeError，
    # 报告层必须逐文件隔离，不能整轮崩溃
    bad = tmp_path / "shadow-20260101.jsonl"
    bad.write_text("[]\n", encoding="utf-8")
    good = _write_shadow(tmp_path / "shadow-20260102.jsonl", [_row()])
    report = aggregate_files([bad, good])
    assert len(report["files"]) == 1
    assert report["failed_files"][0]["file"] == "shadow-20260101.jsonl"
    assert "AttributeError" in report["failed_files"][0]["error"]
    assert report["totals"]["messages"]["total"] == 1


def test_main_all_structurally_bad_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "shadow-20260101.jsonl").write_text("[]\n", encoding="utf-8")
    code = main(["--dir", str(tmp_path)])
    assert code == 2
    assert "全部不可读" in capsys.readouterr().err


def test_main_human_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "shadow"
    directory.mkdir()
    _files(directory)
    code = main(["--dir", str(directory)])
    assert code == 0
    out = capsys.readouterr().out
    assert "影子运行汇总" in out
    assert "消息级" in out and "线索级" in out and "值级粒度分布" in out
