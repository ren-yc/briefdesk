"""classify time 回声点报告脚本单测（合成 classify 用例，只用 tmp 目录）。

失败模式：期望时间若从消息自身时间戳抄来（回声点），时间提取指标会被回显策略
刷满分，掩盖解析器真实缺陷。这里钉的是：时间戳换算口径（date-only / 分钟级）、
按用例定位明细、无时间戳消息跳过、坏文件不吞掉其它文件的统计。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.time_echo_report import (
    echo_kind,
    format_report,
    main,
    scan_file,
    timestamp_forms,
)


def _classify_payload(cases: list[dict[str, object]]) -> dict[str, object]:
    return {"feature": "classify", "description": "夹具数据集", "cases": cases}


def _case(
    case_id: str,
    *,
    timestamp: object,
    expected: list[dict[str, object]],
) -> dict[str, object]:
    return {
        "id": case_id,
        "note": "夹具",
        "origin": "manual",
        "messages": [
            {"msg_id": f"{case_id}-m1", "content": "正文", "timestamp": timestamp}
        ],
        "expected": expected,
    }


def _write_classify(directory: Path, cases: list[dict[str, object]], *, name: str = "classify.json") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        json.dumps(_classify_payload(cases), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def _echo_fixture(directory: Path) -> Path:
    """一份含三个回声点、一个无时间戳消息的 classify 数据集。"""
    return _write_classify(
        directory,
        [
            _case(
                "case-echo",
                timestamp="2026-04-05 14:30",
                expected=[
                    {
                        "index": 0,
                        "category": "活动通知",
                        "start": "2026-04-05",  # = 发送日期（date-only 回声）
                        "end": "2026-04-06",  # 不是回声
                        "times": [
                            {"type": "start", "time": "2026-04-05 14:30"},  # 分钟回声
                            {"type": "end", "time": "2026-04-05 14:30:00"},  # 带秒回声
                        ],
                    }
                ],
            ),
            _case(
                "case-clean",
                timestamp="2026-07-20 10:00",
                expected=[{"index": 0, "category": "活动通知", "start": "2026-07-31"}],
            ),
            _case(
                "case-no-timestamp",
                timestamp=0,
                expected=[{"index": 0, "category": "活动通知", "start": "2026-04-05"}],
            ),
        ],
    )


# ── 纯函数 ──


def test_timestamp_forms_and_echo_kind() -> None:
    import time

    ts = int(time.mktime(time.strptime("2026-04-05 14:30", "%Y-%m-%d %H:%M")))
    forms = timestamp_forms(ts)
    assert forms["date"] == "2026-04-05"
    assert forms["minute"] == "2026-04-05 14:30"
    assert forms["second"] == "2026-04-05 14:30:00"
    assert echo_kind("2026-04-05", forms) == "date"
    assert echo_kind("2026-04-05 14:30", forms) == "minute"
    assert echo_kind("2026-04-05 14:30:00", forms) == "minute"
    assert echo_kind("2026-04-06", forms) is None
    assert echo_kind("", forms) is None


# ── 单文件扫描 ──


def test_scan_file_counts_echo_points(tmp_path: Path) -> None:
    result = scan_file(_echo_fixture(tmp_path))
    assert result["cases"] == 3
    # 可核对的期望时间点：case-echo 4 个 + case-clean 1 个（无时间戳的跳过）
    assert result["checked"] == 5
    assert result["skipped_no_timestamp"] == 1
    echoes = result["echoes"]
    assert [(item["case_id"], item["field"], item["echo_kind"]) for item in echoes] == [
        ("case-echo", "start", "date"),
        ("case-echo", "times[0]", "minute"),
        ("case-echo", "times[1]", "minute"),
    ]


def test_scan_file_records_out_of_range_index(tmp_path: Path) -> None:
    """下标越界使整例无效，同例中可核对的时间点也不能计入报告。"""
    path = _write_classify(
        tmp_path,
        [
            _case(
                "case-bad-index",
                timestamp="2026-04-05 14:30",
                expected=[
                    {"index": 0, "category": "活动通知", "start": "2026-04-05"},
                    {"index": 3, "category": "活动通知"},
                ],
            )
        ],
    )
    before = path.read_bytes()
    result = scan_file(path)
    assert result["cases"] == 0
    assert result["checked"] == 0
    assert result["echoes"] == []
    (error,) = result["errors"]
    assert "cases[0] case-bad-index" in error and "index 越界" in error
    assert path.read_bytes() == before


def test_scan_file_preserves_original_case_indexes(tmp_path: Path) -> None:
    """非对象元素不能被静默过滤：错误位置要保留原数组下标。

    `[null, 坏对象, 好对象]` 若先删掉 null 再校验，坏对象会被报成 cases[0]
    （实际在 cases[1]），main 打印的定位与源文件不符；非对象本身也必须作为
    错误留痕，不能悄悄消失。
    """
    path = tmp_path / "classify.json"
    path.write_text(
        json.dumps(
            {
                "feature": "classify",
                "cases": [
                    None,
                    {"id": "broken"},
                    _case(
                        "case-ok",
                        timestamp="2026-04-05 14:30",
                        expected=[
                            {
                                "index": 0,
                                "category": "活动通知",
                                "start": "2026-04-05",
                            }
                        ],
                    ),
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    result = scan_file(path)
    assert result["cases"] == 1
    assert [echo["case_id"] for echo in result["echoes"]] == ["case-ok"]
    errors = "\n".join(result["errors"])
    assert "cases[0] <非对象>" in errors
    assert "cases[1] broken" in errors
    assert "cases[0] broken" not in errors


def test_scan_file_skips_out_of_range_timestamp(tmp_path: Path) -> None:
    # 手工录入/转换产物里的超界时间戳换算不出本地日期：跳过并留痕，不崩
    path = _write_classify(
        tmp_path,
        [
            _case(
                "case-huge",
                timestamp=10**18,
                expected=[{"index": 0, "category": "活动通知", "start": "2026-04-05"}],
            )
        ],
    )
    result = scan_file(path)
    assert result["skipped_bad_timestamp"] == 1
    assert result["checked"] == 0
    assert any("超出可换算范围" in error for error in result["errors"])


def test_scan_file_bad_json_does_not_raise(tmp_path: Path) -> None:
    path = tmp_path / "classify.json"
    path.write_text("{not json", encoding="utf-8")
    result = scan_file(path)
    assert result["cases"] == 0
    assert result["echoes"] == []
    assert result["errors"]


# ── CLI ──


def test_main_json_totals(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _echo_fixture(tmp_path)
    code = main(["--cases-dir", str(tmp_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    totals = report["totals"]
    assert report["files"] == 1
    assert totals["cases"] == 3
    assert totals["checked"] == 5
    assert totals["echo_date"] == 1
    assert totals["echo_minute"] == 2
    assert totals["echo_total"] == 3
    assert totals["ratio"] == pytest.approx(0.6)
    assert totals["skipped_no_timestamp"] == 1
    assert "NaN" not in json.dumps(report)


def test_main_human_report_lists_echo_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _echo_fixture(tmp_path)
    code = main(["--cases-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "回声点明细" in out
    assert "case-echo" in out and "index=0" in out
    assert "date-only 1 / 分钟级 2" in out
    # 只读承诺：不改期望值、目录里只有输入文件
    assert "不改任何期望值" in out
    assert {path.name for path in tmp_path.iterdir()} == {"classify.json"}


def test_main_scans_fromweb_and_example_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = [
        _case("case-a", timestamp="2026-04-05 14:30", expected=[{"index": 0, "category": "活动通知", "start": "2026-04-05"}])
    ]
    _write_classify(tmp_path, cases, name="classify.json")
    _write_classify(tmp_path, cases, name="classify.fromweb.json")
    _write_classify(tmp_path, cases, name="classify.example.json")
    code = main(["--cases-dir", str(tmp_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == 3
    assert [Path(entry["path"]).name for entry in report["data"]] == [
        "classify.json",
        "classify.fromweb.json",
        "classify.example.json",
    ]
    # 三份文件各有一个回声点（按文件分别统计，不合并到一处）
    assert report["totals"]["echo_total"] == 3


def test_main_empty_dir_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    code = main(["--cases-dir", str(empty)])
    assert code == 2
    assert "扫不到 classify 用例文件" in capsys.readouterr().err


def test_main_all_broken_files_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "classify.json").write_text("{not json", encoding="utf-8")
    path = _write_classify(
        tmp_path,
        [_case("bad", timestamp=0, expected=[{"index": 1, "category": "活动通知"}])],
        name="classify.fromweb.json",
    )
    before = path.read_bytes()
    code = main(["--cases-dir", str(tmp_path)])
    assert code == 2
    err = capsys.readouterr().err
    assert "classify.fromweb.json" in err and "index 越界" in err
    assert "扫不到可用的 classify 用例" in err
    assert path.read_bytes() == before


def test_main_skips_missing_dirs_and_scans_existing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _echo_fixture(tmp_path / "cases")
    code = main(
        ["--cases-dir", str(tmp_path / "missing"), "--cases-dir", str(tmp_path / "cases"), "--json"]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == 1
    assert report["totals"]["echo_total"] == 3


def test_format_report_no_echo_denominator_zero(tmp_path: Path) -> None:
    # 没有任何可核对期望时间点：占比写「—」而不是 0/NaN
    from scripts.time_echo_report import build_report

    path = _write_classify(tmp_path, [_case("case-empty", timestamp=0, expected=[])])
    report = build_report([tmp_path], [path])
    assert report["totals"]["checked"] == 0
    assert report["totals"]["ratio"] is None
    assert report["totals"]["echo_date"] == 0
    text = format_report(report)
    assert "未发现回声点" in text
    assert "—" in text


def test_main_entry_reconfigures_stdout_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """入口必须重配 stdout/stderr 为 UTF-8：严格 cp1252 流下打印中文不得崩。

    直接调用 `main` 入口而不是 helper——删掉 main 里的重配调用，本用例就会因
    UnicodeEncodeError 变红（CI 的 Windows runner 控制台就是 cp1252）。
    """
    import scripts.time_echo_report as module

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
    assert "扫不到 classify 用例文件" in err.text


def test_main_help_on_strict_cp1252_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--help` 走 stdout：严格 cp1252 的真实 TextIOWrapper 下必须自动重配 UTF-8。

    stderr 路径的回归看不到 stdout 漏配；这里直接让 argparse 的帮助文本打印到
    严格 cp1252 流——只重配 stderr（或完全不重配）时用例会抛 UnicodeEncodeError。
    """
    import io

    import scripts.time_echo_report as module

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
    assert "time 回声点报告" in text
