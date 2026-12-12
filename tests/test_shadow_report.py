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


def test_unicode_line_separators_inside_json_string_do_not_split_record(
    tmp_path: Path,
) -> None:
    """JSON 字符串内的 U+2028/U+2029/U+0085 不能当行边界拆记录。

    这些字符在 JSON 字符串里合法，生产端 `ensure_ascii=False` 会原样写出；
    按 `str.splitlines()` 拆行会把一条合法记录劈成两段非法 JSON，整份文件被
    误计失败、命令退出 2。
    """
    row = _row()
    row["source"] = "a\u2028b\u2029c\u0085d"
    path = tmp_path / "shadow-20260101.jsonl"
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    report = aggregate_files([path])
    assert report["failed_files"] == []
    assert report["records"] == 1
    assert report["totals"]["messages"]["total"] == 1


def test_records_and_totals_share_one_validated_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """校验后日志被追加时，记录数与汇总数必须来自同一份快照。

    影子采集在应用运行中持续追加当日日志；若校验与汇总各读一次文件，会组合出
    「有效记录 1 条、消息总数 2 条」的假一致报告并返回成功。这里在校验返回后
    立刻追加一条记录，模拟两次读取之间的写入。
    """
    import scripts.shadow_report as module

    path = _write_shadow(tmp_path / "shadow-20260101.jsonl", [_row()])
    real_validate = module._validate_shadow_file

    def _validate_then_append(target: Path) -> list[dict[str, object]]:
        entries = real_validate(target)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_row(), ensure_ascii=False) + "\n")
        return entries

    monkeypatch.setattr(module, "_validate_shadow_file", _validate_then_append)
    report = module.aggregate_files([path])
    assert report["records"] == 1
    assert report["totals"]["messages"]["total"] == 1


def test_local_summary_matches_package_summarizer(tmp_path: Path) -> None:
    """本地快照汇总与包内 `summarize_shadow_file` 的口径必须一致。

    为让计数与汇总共用同一份快照，脚本按包内口径本地汇总已解析记录；两份实现
    一旦漂移，报告数就会与包内 diff 报告不一致，故逐文件对拍。
    """
    from briefdesk.temporal.shadow import summarize_shadow_file
    from scripts.shadow_report import _summarize_entries, _validate_shadow_file

    for path in _files(tmp_path):
        entries = _validate_shadow_file(path)
        assert _summarize_entries(entries) == summarize_shadow_file(path)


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
    # 合法 JSON 但非对象：报告层显式结构校验必须整份文件计失败
    bad = tmp_path / "shadow-20260101.jsonl"
    bad.write_text("[]\n", encoding="utf-8")
    good = _write_shadow(tmp_path / "shadow-20260102.jsonl", [_row()])
    report = aggregate_files([bad, good])
    assert len(report["files"]) == 1
    assert report["failed_files"][0]["file"] == "shadow-20260101.jsonl"
    assert "行不是 JSON 对象" in report["failed_files"][0]["error"]
    assert report["totals"]["messages"]["total"] == 1


def test_silent_structure_errors_are_rejected(tmp_path: Path) -> None:
    """静默折算回归：坏行不能被当成「0 条」或「已覆盖」混进统计。"""
    # 非 JSON 行：旧汇总器静默跳过，该文件看起来是 0 条
    not_json = tmp_path / "shadow-20260101.jsonl"
    not_json.write_text("not json\n", encoding="utf-8")
    # 粒度字段给列表：`or {}` 把它吞成 0，旧逻辑不报错
    bad_granularity = tmp_path / "shadow-20260102.jsonl"
    bad_granularity.write_text(
        json.dumps(
            {
                "sysc": [],
                "parser": [],
                "missing_in_parser": [],
                "extra_in_parser": [],
                "hints": [],
                "granularity": {"sysc": [], "parser": {"date": 0, "minute": 0}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # 字符串 "false" 被当真值会算成已覆盖（覆盖率虚高到 100%）
    bad_resolved = tmp_path / "shadow-20260103.jsonl"
    bad_resolved.write_text(
        json.dumps(
            {
                "sysc": ["start|2026-05-01"],
                "parser": [],
                "missing_in_parser": ["start|2026-05-01"],
                "extra_in_parser": [],
                "hints": [
                    {"kind": "strong", "pattern_id": 1, "resolved": "false"}
                ],
                "granularity": {
                    "sysc": {"date": 1, "minute": 0},
                    "parser": {"date": 0, "minute": 0},
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    good = _write_shadow(tmp_path / "shadow-20260104.jsonl", [_row()])
    report = aggregate_files([not_json, bad_granularity, bad_resolved, good])
    failed = {item["file"]: item["error"] for item in report["failed_files"]}
    assert set(failed) == {
        "shadow-20260101.jsonl",
        "shadow-20260102.jsonl",
        "shadow-20260103.jsonl",
    }
    assert "不是合法 JSON" in failed["shadow-20260101.jsonl"]
    assert "granularity.sysc 应为对象" in failed["shadow-20260102.jsonl"]
    assert "resolved 应为布尔" in failed["shadow-20260103.jsonl"]
    # 有效文件照常计入，且没有被坏文件污染
    assert report["totals"]["messages"]["total"] == 1
    assert report["totals"]["hints"]["strong"] == 0


def test_main_mixed_failed_files_listed_separately(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "shadow-20260101.jsonl").write_text("not json\n", encoding="utf-8")
    (tmp_path / "shadow-20260102.jsonl").write_text("[]\n", encoding="utf-8")
    _write_shadow(tmp_path / "shadow-20260103.jsonl", [_row()])
    code = main(["--dir", str(tmp_path), "--json"])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out)
    assert [item["file"] for item in payload["failed_files"]] == [
        "shadow-20260101.jsonl",
        "shadow-20260102.jsonl",
    ]
    assert payload["totals"]["messages"]["total"] == 1
    # 人读通道也在成功清单外单列失败文件
    code = main(["--dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "失败文件（读取/结构校验/空日志，已跳过）: 2 个" in out


def test_main_all_structurally_bad_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "shadow-20260101.jsonl").write_text("not json\n", encoding="utf-8")
    code = main(["--dir", str(tmp_path)])
    assert code == 2
    assert "全部不可读" in capsys.readouterr().err


def test_blank_log_is_failed_not_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 全空白日志没有任何有效记录：不能当成功文件（否则 exit 0 假绿）
    path = tmp_path / "shadow-20260101.jsonl"
    path.write_text("\n\n", encoding="utf-8")
    report = aggregate_files([path])
    assert report["files"] == []
    assert "没有任何有效记录" in report["failed_files"][0]["error"]
    code = main(["--dir", str(tmp_path)])
    assert code == 2
    assert "没有有效记录" in capsys.readouterr().err


def test_valid_both_empty_message_distinct_from_empty_log(tmp_path: Path) -> None:
    # 有效的「两侧皆空」消息是 1 条记录，和空日志（0 条）必须区分
    path = _write_shadow(tmp_path / "shadow-20260101.jsonl", [_row()])
    report = aggregate_files([path])
    assert report["records"] == 1
    assert report["totals"]["messages"]["total"] == 1
    assert report["totals"]["messages"]["both_empty"] == 1
    assert report["failed_files"] == []
    code = main(["--dir", str(tmp_path)])
    assert code == 0


def test_mixed_blank_log_and_valid_file(tmp_path: Path) -> None:
    blank = tmp_path / "shadow-20260101.jsonl"
    blank.write_text("\n", encoding="utf-8")
    _write_shadow(tmp_path / "shadow-20260102.jsonl", [_row()])
    report = aggregate_files([blank, tmp_path / "shadow-20260102.jsonl"])
    assert [item["file"] for item in report["failed_files"]] == [
        "shadow-20260101.jsonl"
    ]
    assert report["files"][0]["messages"]["total"] == 1
    assert report["records"] == 1


def test_ts_type_validated(tmp_path: Path) -> None:
    bad = _row()
    bad["ts"] = []  # 时间字段类型不对：不能被当成合法记录
    path = _write_shadow(tmp_path / "shadow-20260101.jsonl", [bad])
    report = aggregate_files([path])
    assert report["files"] == []
    assert "字段 ts 应为字符串" in report["failed_files"][0]["error"]


def test_main_human_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "shadow"
    directory.mkdir()
    _files(directory)
    code = main(["--dir", str(directory)])
    assert code == 0
    out = capsys.readouterr().out
    assert "影子运行汇总" in out
    assert "消息级" in out and "线索级" in out and "值级粒度分布" in out


def test_main_entry_reconfigures_stdout_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """入口必须重配 stdout/stderr 为 UTF-8：严格 cp1252 流下打印中文不得崩。

    直接调用 `main` 入口而不是 helper——删掉 main 里的重配调用，本用例就会因
    UnicodeEncodeError 变红（CI 的 Windows runner 控制台就是 cp1252）。
    """
    import scripts.shadow_report as module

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
    code = module.main(["--dir", str(tmp_path / "missing")])
    assert code == 2
    assert "影子目录" in err.text


def test_main_help_on_strict_cp1252_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--help` 走 stdout：严格 cp1252 的真实 TextIOWrapper 下必须自动重配 UTF-8。

    stderr 路径的回归看不到 stdout 漏配；这里直接让 argparse 的帮助文本打印到
    严格 cp1252 流——只重配 stderr（或完全不重配）时用例会抛 UnicodeEncodeError。
    """
    import io

    import scripts.shadow_report as module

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
    assert "影子运行汇总" in text
