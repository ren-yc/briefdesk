"""classify 用例 time 回声点报告 — 期望时间与消息自身发送时间同源的测量缺陷（只读）。

回声点：classify 期望里的 `start` / `end` / `times[].time` 恰好等于该消息**自身
发送时间戳**换算出的日期（date-only）或分钟（分钟级）。这类期望通常来自导出时
把消息时间抄进了期望字段，而不是从正文语义提取时间——它测的是「回显时间戳」
而不是「理解时间表达」，会让时间提取指标虚高（任何回显策略都能拿满分），也说明
该用例需要人工重标。

本脚本只暴露缺陷：按文件/用例 id 列出回声点、总数与占比，`--json` 供脚本消费；
**不改任何期望值、不写任何文件**。扫描范围按基准文件加载优先级取每个目录下的
`classify.json`、`classify.fromweb.json`、`classify.example.json`（三者都存在时
分别扫描并在报告里按文件分行，便于判断哪份数据集需要重标）。

用法：
    python scripts/time_echo_report.py
    python scripts/time_echo_report.py --cases-dir <目录> --json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

# 使脚本可直接运行（python scripts/time_echo_report.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 每个目录下按基准加载优先级排列的 classify 文件名（CLI 单目录取名顺序同源）
_CLASSIFY_FILENAMES: tuple[str, ...] = (
    "classify.json",
    "classify.fromweb.json",
    "classify.example.json",
)


def timestamp_forms(ts: int) -> dict[str, str]:
    """消息发送时间戳的本地日期/分钟/秒三种字面形态（期望字段只可能是这三种）。"""
    local = time.localtime(ts)
    return {
        "date": time.strftime("%Y-%m-%d", local),
        "minute": time.strftime("%Y-%m-%d %H:%M", local),
        "second": time.strftime("%Y-%m-%d %H:%M:%S", local),
    }


def echo_kind(value: str, forms: dict[str, str]) -> str | None:
    """判断期望值是否为该消息发送时间的回声点；返回 "date" / "minute" / None。

    date-only 期望与发送日期相同记 `date`；带分钟（或带秒）的期望与发送时刻
    相同记 `minute`——两种粒度分开统计，因为「日期抄了但时刻没抄」与「整条
    时间都是抄的」对重标的影响不同。
    """
    stripped = value.strip()
    if not stripped:
        return None
    if stripped == forms["date"]:
        return "date"
    if stripped in (forms["minute"], forms["second"]):
        return "minute"
    return None


def expected_time_points(expected: Any) -> list[tuple[str, str]]:
    """一条 classify 期望里的全部非空时间字段：(字段名, 值)。

    字段名用于报告定位（`start` / `end` / `times[0]`），空串表示未标注时间、
    不参与比对（空期望不是回声点）。
    """
    points: list[tuple[str, str]] = []
    if expected.start:
        points.append(("start", expected.start))
    if expected.end:
        points.append(("end", expected.end))
    for index, point in enumerate(expected.times):
        if point.time:
            points.append((f"times[{index}]", point.time))
    return points


def scan_file(path: Path) -> dict[str, Any]:
    """扫描单份 classify 用例文件，返回回声点明细与统计（坏文件不抛错）。"""
    from briefdesk.plugins.benchmark.store import parse_cases_with_errors

    result: dict[str, Any] = {
        "file": path.name,
        "path": str(path),
        "cases": 0,
        "checked": 0,
        "skipped_no_timestamp": 0,
        "skipped_bad_timestamp": 0,
        "echoes": [],
        "errors": [],
    }
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        result["errors"].append(f"不可读：{e}")
        return result
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        result["errors"].append("结构非法（缺 cases 数组）")
        return result
    # 直接把原始数组交给校验器：它自己会把非对象元素记成 `cases[i] <非对象>`
    # 错误，并保留原数组下标。旧写法先过滤掉非对象再校验，会压缩下标——
    # `[null, 坏对象, 好对象]` 里的坏对象被报成 cases[0]（实际在 cases[1]），
    # main 打印的定位与源文件不符（回归见
    # test_scan_file_preserves_original_case_indexes）。
    raw_cases: list[Any] = raw["cases"]
    cases, errors = parse_cases_with_errors("classify", raw_cases)
    result["errors"].extend(errors)
    result["cases"] = len(cases)
    for case in cases:
        for expected in case.expected:
            if expected.index >= len(case.messages):
                # 期望指向不存在的消息：基准加载层不查越界，报告层跳过并留痕
                result["errors"].append(
                    f"用例 {case.id}: 期望 index={expected.index} 越界"
                    f"（messages {len(case.messages)} 条）"
                )
                continue
            message = case.messages[expected.index]
            points = expected_time_points(expected)
            if message.timestamp <= 0:
                # 消息无时间戳（0 = 未知）：无法判定回声，按「未核对」跳过
                result["skipped_no_timestamp"] += 1
                continue
            try:
                forms = timestamp_forms(message.timestamp)
            except (OverflowError, OSError, ValueError):
                # 时间戳超出平台可表示范围（数据集手工录入/转换产物常见）：
                # 换算不出本地日期就不可能判回声，按坏时间戳跳过并留痕。
                result["skipped_bad_timestamp"] += 1
                result["errors"].append(
                    f"用例 {case.id}: 时间戳超出可换算范围 {message.timestamp}"
                )
                continue
            for field, value in points:
                result["checked"] += 1
                kind = echo_kind(value, forms)
                if kind is None:
                    continue
                result["echoes"].append(
                    {
                        "case_id": case.id,
                        "index": expected.index,
                        "field": field,
                        "expected": value,
                        "message_time": forms["minute"],
                        "echo_kind": kind,
                    }
                )
    return result


def _ratio(value: int, denominator: int) -> float | None:
    """占比；分母为 0 返回 None（报告写「—」，不写 0/NaN）。"""
    return value / denominator if denominator > 0 else None


def _fmt_pct(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.2f}%"


def _file_line(entry: dict[str, Any]) -> str:
    echo_date = sum(1 for item in entry["echoes"] if item["echo_kind"] == "date")
    echo_minute = len(entry["echoes"]) - echo_date
    ratio = _ratio(len(entry["echoes"]), entry["checked"])
    line = (
        f"  {entry['path']}：用例 {entry['cases']}，可核对 {entry['checked']}，"
        f"回声 {len(entry['echoes'])}（{_fmt_pct(ratio)}）"
        f"：date-only {echo_date} / 分钟级 {echo_minute}"
    )
    if entry["skipped_no_timestamp"]:
        line += f"；无时间戳跳过 {entry['skipped_no_timestamp']} 条期望"
    if entry["skipped_bad_timestamp"]:
        line += f"；时间戳越界跳过 {entry['skipped_bad_timestamp']} 条期望"
    if entry["errors"]:
        line += f"；问题 {len(entry['errors'])} 处"
    return line


def format_report(report: dict[str, Any]) -> str:
    """人读报告：按文件统计 + 回声点明细 + 合计。"""
    totals = report["totals"]
    lines: list[str] = [
        "classify time 回声点报告（只读；不改任何期望值）",
        f"扫描目录: {'；'.join(report['dirs']) or '—'}",
        (
            f"扫描文件: {report['files']} 个；用例 {totals['cases']} 条；"
            f"可核对期望时间点 {totals['checked']} 个"
        ),
        "",
        "按文件：",
    ]
    if report.get("data"):
        for entry in report["data"]:
            lines.append(_file_line(entry))
    else:
        lines.append("  （无）")
    echo_files = [entry for entry in report.get("data", []) if entry["echoes"]]
    lines.append("")
    if echo_files:
        lines.append("回声点明细：")
        for entry in echo_files:
            for echo in entry["echoes"]:
                kind_label = "发送日期" if echo["echo_kind"] == "date" else "发送时刻"
                lines.append(
                    f"  {entry['file']} · {echo['case_id']} · index={echo['index']} · "
                    f"{echo['field']} = {echo['expected']}"
                    f"（= 消息{kind_label} {echo['message_time']}）"
                )
    else:
        lines.append("回声点明细：未发现回声点。")
    lines.append("")
    lines.append(
        f"合计：回声点 {totals['echo_total']} / 可核对 {totals['checked']}"
        f"（{_fmt_pct(totals['ratio'])}）"
        f"：date-only {totals['echo_date']} / 分钟级 {totals['echo_minute']}"
    )
    if totals["skipped_no_timestamp"] or totals["skipped_bad_timestamp"]:
        lines.append(
            f"跳过：无时间戳 {totals['skipped_no_timestamp']} 条期望 / "
            f"时间戳越界 {totals['skipped_bad_timestamp']} 条期望"
        )
    return "\n".join(lines)


def classify_files(dirs: list[Path]) -> list[Path]:
    """各目录下按优先级的 classify 文件（解析路径去重，保持目录传入顺序）。"""
    files: list[Path] = []
    seen: set[Path] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for name in _CLASSIFY_FILENAMES:
            path = directory / name
            if not path.is_file():
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            files.append(path)
    return files


def default_cases_dirs() -> list[Path]:
    """缺省扫描目录：用户用例目录优先、包内示例兜底（与基准 CLI 一致）。"""
    from briefdesk import paths
    from briefdesk.plugins.benchmark.store import PACKAGE_CASES_DIR

    return [paths.benchmark_cases_dir(), PACKAGE_CASES_DIR]


def build_report(dirs: list[Path], files: list[Path]) -> dict[str, Any]:
    """汇总扫描结果（纯函数：只读文件、不打印、不写盘）。"""
    data = [scan_file(path) for path in files]
    echo_date = sum(
        1 for entry in data for echo in entry["echoes"] if echo["echo_kind"] == "date"
    )
    echo_minute = sum(
        1 for entry in data for echo in entry["echoes"] if echo["echo_kind"] == "minute"
    )
    checked = sum(entry["checked"] for entry in data)
    totals = {
        "cases": sum(entry["cases"] for entry in data),
        "checked": checked,
        "echo_date": echo_date,
        "echo_minute": echo_minute,
        "echo_total": echo_date + echo_minute,
        "ratio": _ratio(echo_date + echo_minute, checked),
        "skipped_no_timestamp": sum(entry["skipped_no_timestamp"] for entry in data),
        "skipped_bad_timestamp": sum(entry["skipped_bad_timestamp"] for entry in data),
    }
    return {
        "dirs": [str(directory) for directory in dirs],
        "files": len(files),
        "data": data,
        "totals": totals,
    }


def _reconfigure_streams() -> None:
    """入口统一 UTF-8：避免中文在 GBK 管道（重定向）下输出崩溃。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(
        description="classify 用例 time 回声点报告（只读；不改期望值）",
    )
    parser.add_argument(
        "--cases-dir",
        type=Path,
        action="append",
        default=None,
        metavar="DIR",
        help="用例目录（可多次；缺省：用户用例目录 + 包内示例目录）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出 JSON（替代人读表）",
    )
    args = parser.parse_args(argv)

    dirs = [Path(directory) for directory in args.cases_dir] if args.cases_dir else default_cases_dirs()
    files = classify_files(dirs)
    if not files:
        print(
            "错误：扫不到 classify 用例文件（"
            + "；".join(str(directory) for directory in dirs)
            + "）——请核对 --cases-dir 或确认用例文件是否存在",
            file=sys.stderr,
        )
        return 2

    report = build_report(dirs, files)
    for entry in report["data"]:
        for error in entry["errors"]:
            print(f"警告：{entry['file']}：{error}", file=sys.stderr)
    if report["totals"]["cases"] == 0:
        print(
            "错误：扫不到可用的 classify 用例（文件存在但全部不可读/结构非法/校验失败）",
            file=sys.stderr,
        )
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
