"""影子运行汇总 — 聚合 `temporal_shadow/` 每日 jsonl 的三段统计（只读）。

数据来源：进程以 `TEMPORAL_SHADOW=on` 启动后，时间解析器的影子采集把
「sysc 产出 vs 规则解析产出」的逐字段 diff 追加到用户数据目录
`temporal_shadow/shadow-YYYYMMDD.jsonl`（只记录不生效）。本脚本逐文件复用
`briefdesk.temporal.shadow.summarize_shadow_file` 的既有口径（为让计数与汇总
共用同一份已校验快照，按该口径本地汇总已解析记录，见 `_summarize_entries`），
再做跨文件聚合：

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


_STRING_FIELDS: tuple[str, ...] = ("source", "msg_id_hash", "sysc_failed", "ts")
_STRING_LIST_FIELDS: tuple[str, ...] = (
    "sysc",
    "parser",
    "missing_in_parser",
    "extra_in_parser",
)
_REQUIRED_FIELDS: tuple[str, ...] = (
    "sysc",
    "parser",
    "missing_in_parser",
    "extra_in_parser",
    "hints",
    "granularity",
)


class ShadowDataError(ValueError):
    """影子日志结构非法（无法参与统计）。"""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_shadow_entry(entry: Any) -> str | None:
    """校验一行影子日志的结构与已出现字段类型；返回错误描述或 None。

    汇总器（`summarize_shadow_file`）为了容错会跳坏行、容忍字段缺失，但
    「静默折算」会让报告看起来仍是干净的：坏文件计 0 条、字符串 `"false"` 被
    当成已覆盖、粒度字段给列表也不报错。报告层必须区分「数据说没有」与
    「数据坏了」，因此这里校验已出现字段的类型——布尔字段必须是 bool，粒度
    计数必须是 int，提示数组元素必须是对得上形状的对象；任何一条不符即整份
    文件计失败，而不是悄悄折成统计值。
    """
    if not isinstance(entry, dict):
        return "行不是 JSON 对象"
    missing = [field for field in _REQUIRED_FIELDS if field not in entry]
    if missing:
        return f"缺字段 {missing}"
    for field in _STRING_FIELDS:
        if field in entry and not isinstance(entry[field], str):
            return f"字段 {field} 应为字符串"
    if "anchor" in entry and not _is_int(entry["anchor"]):
        return "字段 anchor 应为整数"
    for field in _STRING_LIST_FIELDS:
        value = entry[field]
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            return f"字段 {field} 应为字符串数组"
    hints = entry["hints"]
    if not isinstance(hints, list):
        return "字段 hints 应为数组"
    for index, hint in enumerate(hints):
        if not isinstance(hint, dict):
            return f"hints[{index}] 应为对象"
        if "kind" in hint and not isinstance(hint["kind"], str):
            return f"hints[{index}].kind 应为字符串"
        if "pattern_id" in hint and (
            isinstance(hint["pattern_id"], bool)
            or not isinstance(hint["pattern_id"], (int, str))
        ):
            return f"hints[{index}].pattern_id 应为整数或字符串"
        if "position" in hint and not _is_int(hint["position"]):
            return f"hints[{index}].position 应为整数"
        if "resolved" in hint and not isinstance(hint["resolved"], bool):
            return (
                f"hints[{index}].resolved 应为布尔"
                '（字符串 "false" 不能当作已覆盖）'
            )
    granularity = entry["granularity"]
    if not isinstance(granularity, dict):
        return "字段 granularity 应为对象"
    for side in ("sysc", "parser"):
        if side not in granularity:
            return f"granularity 缺 {side} 子对象"
        side_values = granularity[side]
        if not isinstance(side_values, dict):
            return f"granularity.{side} 应为对象"
        for key in ("date", "minute"):
            if key not in side_values:
                return f"granularity.{side} 缺 {key}"
            if not _is_int(side_values[key]):
                return f"granularity.{side}.{key} 应为整数"
    return None


def _validate_shadow_file(path: Path) -> list[dict[str, Any]]:
    """逐行校验影子日志；返回校验通过的记录（空日志/全空白行返回空列表）。

    任何坏行/非法结构都让整份文件计失败；返回的记录列表既用于计数（``len``）
    也用于汇总——单次读文件得到同一份快照，避免校验后采集进程又追加记录，
    使「有效记录数」与「消息总数」来自两次不同读取。空列表用于区分「空日志」
    （没有任何记录，不能算成功统计）与「有效记录但两侧皆空」的消息。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ShadowDataError(f"文件不可读：{e}") from e
    # 只按物理换行 \n 拆记录：str.splitlines() 还会在 U+2028/U+2029/U+0085 等
    # Unicode 行边界拆行，而这些字符可以合法出现在 JSON 字符串里（生产端
    # ensure_ascii=False 会原样写出）。按 splitlines 拆会把一条合法记录劈成两段
    # 非法 JSON、整份文件被误计失败（回归见
    # test_unicode_line_separators_inside_json_string_do_not_split_record）。
    # read_text 的通用换行已把 \r\n / \r 归一为 \n，按 "\n" 拆分即物理行。
    records: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(text.split("\n"), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as e:
            raise ShadowDataError(f"第 {lineno} 行不是合法 JSON：{e}") from e
        error = validate_shadow_entry(entry)
        if error is not None:
            raise ShadowDataError(f"第 {lineno} 行：{error}")
        records.append(entry)
    return records


def _summarize_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """在已校验快照上做与 `summarize_shadow_file` 同口径的三段汇总。

    为什么不用包内 `summarize_shadow_file(path)`：它自己重新打开文件，而影子
    采集进程在运行中持续追加当日日志——校验与汇总各读一次会看到不同内容，
    报告可能同时写出「有效记录 1 条」与「消息总数 2 条」却返回成功（回归见
    test_records_and_totals_share_one_validated_snapshot）。这里只消费
    `_validate_shadow_file` 同一份解析结果；与包内汇总器的口径等价由
    test_local_summary_matches_package_summarizer 钉住，两份口径一旦漂移该用例
    变红。
    """
    total = len(entries)
    both_empty = 0
    sysc_only = 0
    parser_only = 0
    agree_exact = 0
    disagree = 0
    sysc_failed = 0
    strong_hints = 0
    weak_hints = 0
    strong_unresolved = 0
    missed_by_pattern: dict[str, int] = {}
    granularity: dict[str, int] = {
        "sysc_date": 0,
        "sysc_minute": 0,
        "parser_date": 0,
        "parser_minute": 0,
    }
    for entry in entries:
        if entry.get("sysc_failed"):
            sysc_failed += 1
        sysc = entry["sysc"]
        parser = entry["parser"]
        missing = entry["missing_in_parser"]
        extra = entry["extra_in_parser"]
        if not sysc and not parser:
            both_empty += 1
        elif not missing and not extra:
            agree_exact += 1
        elif sysc and not parser:
            sysc_only += 1
        elif parser and not sysc:
            parser_only += 1
        else:
            disagree += 1
        for hint in entry["hints"]:
            if hint.get("kind") == "strong":
                strong_hints += 1
                if not hint.get("resolved"):
                    strong_unresolved += 1
                    pattern_id = str(hint.get("pattern_id", "?"))
                    missed_by_pattern[pattern_id] = (
                        missed_by_pattern.get(pattern_id, 0) + 1
                    )
            else:
                weak_hints += 1
        side = entry["granularity"]
        granularity["sysc_date"] += side["sysc"]["date"]
        granularity["sysc_minute"] += side["sysc"]["minute"]
        granularity["parser_date"] += side["parser"]["date"]
        granularity["parser_minute"] += side["parser"]["minute"]
    return {
        "messages": {
            "total": total,
            "agree_exact": agree_exact,
            "disagree": disagree,
            "both_empty": both_empty,
            "sysc_only": sysc_only,
            "parser_only": parser_only,
            "sysc_failed": sysc_failed,
        },
        "hints": {
            "strong": strong_hints,
            "weak": weak_hints,
            "strong_unresolved": strong_unresolved,
            "missed_by_pattern": dict(sorted(missed_by_pattern.items())),
        },
        "granularity": granularity,
    }


def aggregate_files(paths: list[Path]) -> dict[str, Any]:
    """逐文件校验 + 汇总再聚合（跨文件计数相加；漏检按 pattern_id 合并）。

    单文件不可读、结构非法或没有任何有效记录时只计入 failed_files 并继续——
    一个坏日志不该让其余日期的影子数据失明；成功文件数为 0 时由调用方按
    「无可用输入」退出 2。计数与汇总都取自 `_validate_shadow_file` 的同一份
    快照，不重复打开日志。
    """
    per_file: list[dict[str, Any]] = []
    failed_files: list[dict[str, Any]] = []
    totals = _empty_totals()
    missed_by_pattern: dict[str, int] = {}
    records = 0
    for path in paths:
        try:
            entries = _validate_shadow_file(path)
            if not entries:
                raise ShadowDataError(
                    "文件没有任何有效记录（空日志或全空白行）"
                )
            summary = _summarize_entries(entries)
        except Exception as e:  # noqa: BLE001 — 单份报告故障不拖垮整轮汇总
            # 结构校验已覆盖「合法 JSON 但字段类型不对」；这里兜底汇总器的
            # 其它运行时异常。报告工具只读，逐文件隔离并把详情留痕，比整轮
            # 崩溃或静默丢文件都诚实。
            failed_files.append(
                {
                    "file": path.name,
                    "path": str(path),
                    "error": f"{type(e).__name__}: {e}",
                }
            )
            continue
        records += len(entries)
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
        "records": records,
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
        f"文件: {len(report['files'])} 个（有效记录 {report.get('records', 0)} 条）",
    ]
    if report.get("failed_files"):
        failed = report["failed_files"]
        lines.append(
            f"失败文件（读取/结构校验/空日志，已跳过）: {len(failed)} 个（"
            + "、".join(item["file"] for item in failed)
            + "）"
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


def _reconfigure_streams() -> None:
    """入口统一 UTF-8：避免中文/「—」在 GBK 管道（重定向）下输出崩溃。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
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
            "警告：影子日志不可读、结构非法或没有有效记录，已跳过："
            f"{failed['path']}（{failed['error']}）",
            file=sys.stderr,
        )
    if not report["files"] or report["records"] == 0:
        print(
            f"错误：{len(report['failed_files'])} 个 shadow-*.jsonl 全部不可读、结构非法"
            "或没有有效记录——请检查文件编码/内容（报告层不会把坏行或空日志"
            "静默折算成统计值）",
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
