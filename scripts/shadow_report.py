"""影子运行汇总 — 聚合 `temporal_shadow/` 每日 jsonl 的三段统计（只读）。

数据来源：进程以 `TEMPORAL_SHADOW=on` 启动后，时间解析器的影子采集把
「sysc 产出 vs 规则解析产出」的逐字段 diff 追加到用户数据目录
`temporal_shadow/shadow-YYYYMMDD.jsonl`（只记录不生效）。本脚本逐文件复用
`briefdesk.temporal.shadow.summarize_shadow_file` 的既有口径，再做跨文件聚合：

- 消息级：总数 / 精确一致 / 分歧 / 两侧皆空 / sysc 独有 / 解析独有 / sysc 失败；
- 线索级：强/弱线索条数、强线索未覆盖数、按 `pattern_id` 的漏检排行（解析器
  最该顶上的词法线索没被覆盖，是切规则包前要补的词表依据）；
- 值级：sysc 与解析两侧的 date-only / 分钟级粒度分布。

三段量纲不同（消息 / 线索 / 值），只聚合各自的计数，不跨量纲求比值；派生覆盖率
（一致率、线索覆盖率等）单独一栏，**分母为 0 时写「—」**——写 0 会被读成
「覆盖率 0」，NaN 更会让下游 JSON 解析失败。

只读：本脚本不写任何文件，也不改解析器行为。

用法：
    python scripts/shadow_report.py
    python scripts/shadow_report.py --dir <shadow 目录> --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 使脚本可直接运行（python scripts/shadow_report.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_MESSAGE_KEYS: tuple[str, ...] = (
    "total",
    "agree_exact",
    "disagree",
    "both_empty",
    "sysc_only",
    "parser_only",
    "sysc_failed",
)
_GRANULARITY_KEYS: tuple[str, ...] = (
    "sysc_date",
    "sysc_minute",
    "parser_date",
    "parser_minute",
)


def _ratio(numerator: int, denominator: int) -> float | None:
    """派生比率；分母为 0 返回 None（报告层写「—」，不写 0/NaN）。"""
    if denominator <= 0:
        return None
    return numerator / denominator


def _empty_totals() -> dict[str, Any]:
    return {
        "messages": {key: 0 for key in _MESSAGE_KEYS},
        "hints": {"strong": 0, "weak": 0, "strong_unresolved": 0},
        "granularity": {key: 0 for key in _GRANULARITY_KEYS},
    }


def _derived(totals: dict[str, Any]) -> dict[str, Any]:
    """从聚合计数派生覆盖率；分母为 0 的项为 None。"""
    messages = totals["messages"]
    hints = totals["hints"]
    granularity = totals["granularity"]
    total = messages["total"]
    strong = hints["strong"]
    sysc_values = granularity["sysc_date"] + granularity["sysc_minute"]
    parser_values = granularity["parser_date"] + granularity["parser_minute"]
    return {
        "messages": {
            "agree_rate": _ratio(messages["agree_exact"], total),
            "disagree_rate": _ratio(messages["disagree"], total),
            "sysc_failed_rate": _ratio(messages["sysc_failed"], total),
            # 「非空覆盖率」= 该侧产出时间点的消息占全部消息的比例；两侧非空但
            # 值不同（disagree）仍算该侧有产出，所以三项相加而不是只算 agree。
            "sysc_nonempty_rate": _ratio(
                messages["agree_exact"] + messages["disagree"] + messages["sysc_only"],
                total,
            ),
            "parser_nonempty_rate": _ratio(
                messages["agree_exact"] + messages["disagree"] + messages["parser_only"],
                total,
            ),
        },
        "hints": {
            # 强线索覆盖率 = 已被解析器覆盖的强线索占全部强线索（漏检率的补）
            "strong_coverage": _ratio(strong - hints["strong_unresolved"], strong),
            "strong_miss_rate": _ratio(hints["strong_unresolved"], strong),
        },
        "granularity": {
            "sysc_minute_share": _ratio(granularity["sysc_minute"], sysc_values),
            "parser_minute_share": _ratio(granularity["parser_minute"], parser_values),
        },
    }


def aggregate_files(paths: list[Path]) -> dict[str, Any]:
    """逐文件汇总再聚合（跨文件计数相加；漏检按 pattern_id 合并）。

    单文件读不出来（IO/编码错误）只计入 failed_files 并继续——一个坏日志不该
    让其余日期的影子数据失明；成功文件数为 0 时由调用方按「无可用输入」退出 2。
    """
    from briefdesk.temporal.shadow import summarize_shadow_file

    per_file: list[dict[str, Any]] = []
    failed_files: list[dict[str, Any]] = []
    totals = _empty_totals()
    missed_by_pattern: dict[str, int] = {}
    for path in paths:
        try:
            summary = summarize_shadow_file(path)
        except Exception as e:  # noqa: BLE001 — 单份报告故障不拖垮整轮汇总
            # 汇总函数假定每行是对象；日志里混入 `[]` 一类合法 JSON 会在
            # `entry.get` 处抛 AttributeError，非法 hints/granularity 也可能抛
            # 类型错误。报告工具只读，逐文件隔离全部异常并把详情留痕，比整轮
            # 崩溃或静默丢文件都诚实。
            failed_files.append(
                {
                    "file": path.name,
                    "path": str(path),
                    "error": f"{type(e).__name__}: {e}",
                }
            )
            continue
        per_file.append({"file": path.name, "path": str(path), **summary})
        for key in _MESSAGE_KEYS:
            totals["messages"][key] += summary["messages"][key]
        for key in ("strong", "weak", "strong_unresolved"):
            totals["hints"][key] += summary["hints"][key]
        for pattern_id, count in summary["hints"]["missed_by_pattern"].items():
            missed_by_pattern[pattern_id] = missed_by_pattern.get(pattern_id, 0) + count
        for key in _GRANULARITY_KEYS:
            totals["granularity"][key] += summary["granularity"][key]
    totals["hints"]["missed_by_pattern"] = dict(sorted(missed_by_pattern.items()))
    # 漏检排行：次数降序、同次数按 pattern_id 升序（确定性输出，便于对拍）
    missed_rank = sorted(
        missed_by_pattern.items(), key=lambda item: (-item[1], item[0])
    )
    return {
        "dir": "",
        "files": per_file,
        "failed_files": failed_files,
        "totals": totals,
        "derived": _derived(totals),
        "missed_rank": [
            {"pattern_id": pattern_id, "count": count}
            for pattern_id, count in missed_rank
        ],
    }


def _fmt_pct(value: float | None) -> str:
    """覆盖率格式化：无定义（None）写「—」，不写 0 或 NaN。"""
    if value is None:
        return "—"
    return f"{value * 100:.2f}%"


def format_report(report: dict[str, Any]) -> str:
    """人读报告：消息级 / 线索级 / 值级分栏，派生覆盖率单列。"""
    totals = report["totals"]
    derived = report["derived"]
    messages = totals["messages"]
    hints = totals["hints"]
    granularity = totals["granularity"]
    lines: list[str] = [
        "影子运行汇总（只读；解析器只记录不生效）",
        f"目录: {report['dir']}",
        f"文件: {len(report['files'])} 个",
    ]
    if report.get("failed_files"):
        failed = report["failed_files"]
        lines.append(
            f"不可读文件: {len(failed)} 个（"
            + "、".join(item["file"] for item in failed)
            + "）——已跳过"
        )
    lines.extend([""])
    lines.append(f"消息级（共 {messages['total']} 条）")
    labels = {
        "total": "消息总数",
        "agree_exact": "精确一致",
        "disagree": "两侧分歧",
        "both_empty": "两侧皆空",
        "sysc_only": "sysc 独有",
        "parser_only": "解析独有",
        "sysc_failed": "sysc 失败",
    }
    for key in _MESSAGE_KEYS:
        lines.append(f"  {labels[key]:<8}{messages[key]:>8}")
    lines.append("")
    lines.append("派生覆盖率（分母为 0 写「—」）")
    lines.append(f"  消息一致率      {_fmt_pct(derived['messages']['agree_rate'])}")
    lines.append(f"  消息分歧率      {_fmt_pct(derived['messages']['disagree_rate'])}")
    lines.append(f"  sysc 失败率     {_fmt_pct(derived['messages']['sysc_failed_rate'])}")
    lines.append(f"  sysc 非空覆盖   {_fmt_pct(derived['messages']['sysc_nonempty_rate'])}")
    lines.append(f"  解析非空覆盖    {_fmt_pct(derived['messages']['parser_nonempty_rate'])}")
    lines.append(
        f"  强线索覆盖率    {_fmt_pct(derived['hints']['strong_coverage'])}"
    )
    lines.append(
        f"  强线索漏检率    {_fmt_pct(derived['hints']['strong_miss_rate'])}"
    )
    lines.append("")
    lines.append(
        f"线索级（强 {hints['strong']} / 弱 {hints['weak']} / "
        f"强线索未覆盖 {hints['strong_unresolved']}）"
    )
    if report["missed_rank"]:
        lines.append("  漏检排行（pattern_id: 次数）")
        for item in report["missed_rank"]:
            lines.append(f"    {item['pattern_id']}: {item['count']}")
    else:
        lines.append("  漏检排行：无（没有未覆盖的强线索）")
    lines.append("")
    lines.append("值级粒度分布")
    lines.append(f"  sysc    date={granularity['sysc_date']}  minute={granularity['sysc_minute']}")
    lines.append(
        f"  parser  date={granularity['parser_date']}  "
        f"minute={granularity['parser_minute']}"
    )
    lines.append(
        f"  分钟级占比：sysc {_fmt_pct(derived['granularity']['sysc_minute_share'])}；"
        f"parser {_fmt_pct(derived['granularity']['parser_minute_share'])}"
    )
    return "\n".join(lines)


def shadow_files(directory: Path) -> list[Path]:
    """目录下全部 shadow-*.jsonl（严格命名，按文件名排序：日期自然有序）。"""
    return sorted(directory.glob("shadow-*.jsonl"))


def main(argv: list[str] | None = None) -> int:
    from briefdesk.temporal import shadow as temporal_shadow

    parser = argparse.ArgumentParser(
        description="影子运行汇总（读用户数据目录 temporal_shadow/；只读）",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=None,
        help="影子日志目录（缺省：用户数据目录 temporal_shadow/）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出 JSON（替代人读表）",
    )
    args = parser.parse_args(argv)

    directory = args.dir or temporal_shadow.shadow_dir()
    if not directory.is_dir():
        print(
            f"错误：影子目录不存在：{directory}——"
            "影子采集未开启：以进程环境变量 TEMPORAL_SHADOW=on 启动后再积累数据",
            file=sys.stderr,
        )
        return 2
    files = shadow_files(directory)
    if not files:
        print(
            f"错误：{directory} 下没有 shadow-*.jsonl——"
            "影子采集未开启：以进程环境变量 TEMPORAL_SHADOW=on 启动",
            file=sys.stderr,
        )
        return 2

    report = aggregate_files(files)
    report["dir"] = str(directory)
    for failed in report["failed_files"]:
        print(
            f"警告：影子日志不可读，已跳过：{failed['path']}（{failed['error']}）",
            file=sys.stderr,
        )
    if not report["files"]:
        print(
            f"错误：{len(report['failed_files'])} 个 shadow-*.jsonl 全部不可读——"
            "请检查文件编码/权限",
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
