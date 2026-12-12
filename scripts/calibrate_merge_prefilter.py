"""merge 预筛阈值标定 — 余弦-真值明细的 ROC/分位与安全下限候选（只读）。

数据来源：用户数据目录 `telemetry/` 下由遥测 flush 落盘的 `cosine_truth-*.jsonl`
（行格式 `{"boot","seq","source","cosine","verdict"}`；内存态重启即丢，只有落盘
文件能跨重启标定）。每行是一次「预筛放行后由判官给出真值」的候选对：余弦为候选
对的相似度，`verdict=true/false` 为「应合并 / 不应合并」的真值，判定未知的行
（`verdict` 非 bool）不参与 ROC 但单独计数。

为什么只给候选值：生产预筛语义是「余弦低于阈值直接判不合并、不经 AI」
（`MERGE_PREFILTER_THRESHOLD`，默认 -1 关闭），漏掉真合并会直接拉低合并判定
质量。因此阈值取向是**安全下限**——在保 TPR ≥ 目标（默认 99.5%）的约束下取
最高可行阈值，用尽量少的判官调用换取尽量小的真阳性漏检；本脚本只输出候选与
对照数据，**绝不写配置、不自动改 `MERGE_PREFILTER_THRESHOLD`**，确认后由人手工
写入启动配置。样本不足时拒绝给建议（小样本的分位不稳定，阈值会随补齐样本漂移）。

采集前提：日志不含旧门限值，脚本无法判断候选是否已被旧预筛过滤过。若采集期间
预筛已启用，低于旧门限的候选根本不会落盘，样本只代表「旧门放行」的子集，推荐值
与 TPR 只是旧门放宽样本上的条件比例，不代表完整总体。因此 JSON
（`recommendation_precondition` 字段）与人读报告都显式声明：推荐值只对关闭预筛
期间采集的日志成立；不要用启用预筛期间的日志拍完整总体阈值，也不要由数据反推
旧门限。

去重：按行内 `(boot, seq)` 二元组去重（boot 是进程启动批次号、seq 进程内自增，
重启后 seq 复用，只有两者联合才唯一）。缺其中一者的历史行无法对账，按独立行
计入而不是丢弃——真值样本本来就稀缺，静默丢样本比少去重更伤标定。

用法：
    python scripts/calibrate_merge_prefilter.py
    python scripts/calibrate_merge_prefilter.py --json
    python scripts/calibrate_merge_prefilter.py --allow-small-sample
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

# 使脚本可直接运行（python scripts/calibrate_merge_prefilter.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 分位对照表：低分位看负样本尾部、高分位看正样本头部，两表并排才能判断两类的
# 可分性；极端分位（0/100）就是最小/最大值。
_PERCENTILES: tuple[int, ...] = (0, 1, 5, 10, 25, 50, 75, 90, 95, 99, 100)
# 阈值网格覆盖配置允许的完整区间 [-1, 1]（余弦相似度理论范围，生产阈值
# `ge=-1.0, le=1.0`）：负余弦在嵌入相似度里是真实存在的，只表 0–1 会把
# 「低分位负样本都可行」的区间藏起来。人读表步长 0.1（21 行），JSON ROC
# 用 0.01 细网格。
_TABLE_MIN = -1.0
_TABLE_STEP = 0.1
_ROC_MIN = -1.0
_ROC_STEP = 0.01
# 目标 TPR 的对照三档：同时给出 99%/99.5%/99.9% 的可行阈值，让「收紧到 99.9%
# 要多放多少候选过门」有数据可看，而不是只信一个默认值。
_REFERENCE_TARGETS: tuple[float, ...] = (0.99, 0.995, 0.999)
# 日志不含采集期的旧门限值，脚本无法反推（也不该猜）：若采集期间
# MERGE_PREFILTER_THRESHOLD 已启用，低于旧门限的候选不会落盘，样本只代表「旧门
# 放行」的子集——此时 TPR≈1 只是旧门放宽样本上的条件比例，不能当作完整总体的
# 安全依据。因此 JSON 与人读报告都显式声明推荐值的适用范围（回归见
# test_report_declares_recommendation_precondition）。
_RECOMMENDATION_PRECONDITION = (
    "推荐阈值只对关闭预筛（MERGE_PREFILTER_THRESHOLD < 0）期间采集的日志成立；"
    "若日志采集时预筛已启用，样本只含旧门限放行的候选，TPR 只是「旧门放宽样本上"
    "的条件比例」，不能当作完整总体的安全依据。"
)


def percentile(sorted_values: list[float], pct: float) -> float:
    """线性内插分位数（sorted_values 升序；空列表返回 0.0）。

    与遥测模块同一插值口径：下标 = (n-1) * pct / 100，不足一格按比例混合。
    空列表返回 0.0 只为函数可组合，调用方应先判空（报告里空分位写「—」）。
    """
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct / 100.0
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1 - frac) + sorted_values[high] * frac


def quantile_row(positives: list[float], negatives: list[float], pct: float) -> dict[str, float]:
    """单个分位下两类余弦的对照值（列表需已升序、非空）。"""
    return {
        "percentile": float(pct),
        "same": percentile(positives, pct),
        "diff": percentile(negatives, pct),
    }


def metrics_at_threshold(
    positives: list[float], negatives: list[float], threshold: float
) -> dict[str, Any]:
    """阈值 t 下的混淆矩阵与派生指标；放行 = 余弦 ≥ t。

    与生产预筛互补：生产在 `cos < threshold` 时直接判不合并，故「放行」即
    `cos >= threshold`——等级相同也算放行（门是 `<` 一侧关）。
    precision / pass_rate 的分母可能为 0（阈值高到无人放行），此时返回 None，
    由报告层写「—」：0 会伪装成「精确率 0」，None 才是「无定义」。
    """
    tp = sum(1 for value in positives if value >= threshold)
    fp = sum(1 for value in negatives if value >= threshold)
    n_pos = len(positives)
    n_neg = len(negatives)
    passed = tp + fp
    return {
        "threshold": threshold,
        "tp": tp,
        "fp": fp,
        "fn": n_pos - tp,
        "tn": n_neg - fp,
        "tpr": tp / n_pos if n_pos else None,
        "fpr": fp / n_neg if n_neg else None,
        "precision": tp / passed if passed else None,
        "pass_rate": passed / (n_pos + n_neg) if (n_pos + n_neg) else None,
    }


def _config_value(
    positives: list[float],
    negatives: list[float],
    threshold: float,
    target_tpr: float,
    digits: int = 4,
) -> tuple[float, dict[str, Any]]:
    """给出不超过精确阈值、且实测 TPR 达标的十进制短值（供人工抄写配置）。

    只做「浮点乘法后向下取整」不够：`round(threshold * 10**digits)` 再除回来
    的双重舍入可能得到比 threshold 略大的浮点值（如 0.10289999999999999 会被
    算成 0.1029），抄进配置后反而抬高阈值、TPR 跌破目标。这里先用整数格点
    逼近，再按实测 TPR 逐格下调直到达标——返回值 ≤ 阈值是安全方向，TPR 单调
    不减，因此结果必然满足约束。
    """
    factor = 10**digits
    scaled = round(threshold * factor)
    while scaled / factor > threshold:
        scaled -= 1
    while True:
        value = scaled / factor
        metrics = metrics_at_threshold(positives, negatives, value)
        if metrics["tpr"] is None or metrics["tpr"] >= target_tpr:
            return value, metrics
        scaled -= 1


def _required_passes(n_pos: int, target_tpr: float) -> int | None:
    """满足 TPR ≥ target 的最少放行真阳性条数；不可行返回 None。

    目标是「比例」而样本数是整数：`target * n` 直接按二进制浮点算会在整数边界
    上偏一位（如 0.28 * 225 = 63.00000000000001 → 向上取整成 64，白丢一条
    放行名额，推荐阈值因此低于真正的最高可行值）。这里用十进制字符串构造
    `Fraction` 做精确乘积再向上取整，然后用实测浮点比例向下校正：某一档若
    「再少放行一条」仍然达标就继续收紧，保证推荐的是**最高可行阈值**。
    """
    from fractions import Fraction

    if n_pos <= 0:
        return None
    exact = Fraction(str(target_tpr)) * n_pos
    need = max(1, math.ceil(exact))
    while need > 1 and (need - 1) / n_pos >= target_tpr:
        need -= 1
    while need <= n_pos and need / n_pos < target_tpr:
        need += 1
    return need if need <= n_pos else None


def select_threshold(
    positives: list[float], negatives: list[float], target_tpr: float
) -> dict[str, Any] | None:
    """TPR ≥ target_tpr 约束下取最高阈值（安全下限）；无可行阈值返回 None。

    推导：放行判定是「余弦 ≥ t」，TPR(t) = #{pos ≥ t} / n。要让 t 最高而又
    满足 TPR ≥ target，放行真阳性的条数最少要 `ceil(target * n)`（精确十进制
    乘积后取整，见 `_required_passes`），对应阈值就是正样本降序的第 need 个值。
    同分并列时实际 TPR 可能略高于目标——这是数据本身的粒度，不是算错；无法用
    更高观测值再满足约束了，故取到的是**最高可行阈值**（最优性由回归
    `test_select_threshold_highest_feasible` 钉住）。

    结果同时带 `config_value`（可直接抄进配置的十进制短值）与 `config_metrics`
    （该抄写值下的实测指标）：抄写值 ≤ 精确阈值且实测 TPR 达标，故抄写不会让
    安全约束失效。负阈值意味着生产配置语义是「预筛关闭」，结果用
    `config_enabled=False` 标注，报告层不得把它当作已启用的门限。
    """
    n_pos = len(positives)
    need = _required_passes(n_pos, target_tpr)
    if need is None:
        return None
    ordered = sorted(positives, reverse=True)
    threshold = ordered[need - 1]
    result = metrics_at_threshold(positives, negatives, threshold)
    result["target_tpr"] = target_tpr
    config_value, config_metrics = _config_value(
        positives, negatives, threshold, target_tpr
    )
    result["config_value"] = config_value
    result["config_metrics"] = config_metrics
    # 生产侧 `MERGE_PREFILTER_THRESHOLD >= 0` 才启用预筛；负值只是「保持关闭」。
    result["config_enabled"] = config_value >= 0.0
    return result


def load_truth_rows(paths: list[Path]) -> dict[str, Any]:
    """读取并清洗余弦-真值明细。

    返回 {"rows": [(cosine, verdict)], "files", "unreadable_files", "bad_lines",
    "duplicate_rows", "skipped_non_bool_verdict"}。坏行 = JSON 解析失败（含超长
    整数触发的 ValueError）/ 非对象 / cosine 缺失、溢出或非有限数；`verdict` 非
    bool 的行单列计数（这是「判定未知」的合法记录，不是坏行）。`(boot, seq)` 齐全
    的行参与跨重启去重，缺任一者的行按独立样本计入。整份文件读不出来（IO/编码
    错误）计入 unreadable_files 并跳过——一个坏文件不该让其余日期的标定数据失明。
    """
    rows: list[tuple[float, bool]] = []
    seen: set[tuple[str, int]] = set()
    scanned_files = 0
    unreadable_files = 0
    bad_lines = 0
    duplicate_rows = 0
    skipped_non_bool = 0
    for path in paths:
        scanned_files += 1
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            unreadable_files += 1
            continue
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                # json.JSONDecodeError 是 ValueError 子类，原有坏行处理不变；额外
                # 接住 ValueError 是因为 CPython 3.11+ 的整数位数上限（默认 4300
                # 位）在 json 解码内部抛裸 ValueError——只接 JSONDecodeError 时，
                # 一行超长整数会中断整轮标定，后续正常行与文件全部不进入报告
                # （回归见 test_load_truth_rows_survives_json_integer_digit_limit）。
                bad_lines += 1
                continue
            if not isinstance(entry, dict):
                bad_lines += 1
                continue
            verdict = entry.get("verdict")
            if not isinstance(verdict, bool):
                skipped_non_bool += 1
                continue
            cosine_raw = entry.get("cosine")
            if isinstance(cosine_raw, bool):
                bad_lines += 1
                continue
            # JSON 的 cosine 只可能是数字或字符串；先显式收窄再交给 float()，
            # 让「非数字字段按坏行跳过」的行为对类型检查可见，也避免把
            # None/对象悄悄交给 float() 才抛 TypeError。
            if not isinstance(cosine_raw, (int, float, str)):
                bad_lines += 1
                continue
            try:
                cosine = float(cosine_raw)
            except (TypeError, ValueError, OverflowError):
                # OverflowError：310 位以上的整数能通过 JSON 解码与类型收窄，但
                # 超出双精度可表示范围时 float() 抛 OverflowError（不是
                # ValueError）；不接住会让一行坏数据中断整轮标定（回归见
                # test_load_truth_rows_survives_huge_integer_cosine）。
                bad_lines += 1
                continue
            if not math.isfinite(cosine):
                bad_lines += 1
                continue
            # 余弦相似度理论范围是 [-1, 1]；超界只可能是浮点误差，按边界
            # 收敛——否则推荐阈值会落到配置校验（le=1.0）拒绝的区间。
            cosine = max(-1.0, min(1.0, cosine))
            boot = entry.get("boot")
            seq = entry.get("seq")
            if (
                isinstance(boot, str)
                and boot
                and isinstance(seq, int)
                and not isinstance(seq, bool)
            ):
                key = (boot, seq)
                if key in seen:
                    duplicate_rows += 1
                    continue
                seen.add(key)
            rows.append((cosine, verdict))
    return {
        "rows": rows,
        "files": scanned_files,
        "unreadable_files": unreadable_files,
        "bad_lines": bad_lines,
        "duplicate_rows": duplicate_rows,
        "skipped_non_bool_verdict": skipped_non_bool,
    }


def _threshold_table(positives: list[float], negatives: list[float]) -> list[dict[str, Any]]:
    """固定步长网格上的阈值-指标表（人读用；覆盖 [-1, 1] 全区间）。"""
    steps = round((1.0 - _TABLE_MIN) / _TABLE_STEP)
    return [
        metrics_at_threshold(
            positives, negatives, round(_TABLE_MIN + i * _TABLE_STEP, 2)
        )
        for i in range(steps + 1)
    ]


def _roc_curve(positives: list[float], negatives: list[float]) -> list[dict[str, Any]]:
    """JSON 输出用的细网格 ROC（步长 0.01；真实阈值可从推荐结果里取精确值）。"""
    steps = round((1.0 - _ROC_MIN) / _ROC_STEP)
    return [
        metrics_at_threshold(positives, negatives, round(_ROC_MIN + i * _ROC_STEP, 2))
        for i in range(steps + 1)
    ]


def build_report(
    rows_info: dict[str, Any],
    *,
    telemetry_dir: Path,
    target_tpr: float,
    min_positives: int,
    min_negatives: int,
    allow_small_sample: bool,
) -> dict[str, Any]:
    """把清洗后的明细汇总成可序列化报告（不打印、不写盘）。"""
    rows: list[tuple[float, bool]] = rows_info["rows"]
    positives = sorted(cosine for cosine, verdict in rows if verdict)
    negatives = sorted(cosine for cosine, verdict in rows if not verdict)
    small_sample = len(positives) < min_positives or len(negatives) < min_negatives
    report: dict[str, Any] = {
        "telemetry_dir": str(telemetry_dir),
        "files": rows_info["files"],
        "rows": {
            "valid": len(rows),
            "unreadable_files": rows_info["unreadable_files"],
            "bad_lines": rows_info["bad_lines"],
            "duplicate_rows": rows_info["duplicate_rows"],
            "skipped_non_bool_verdict": rows_info["skipped_non_bool_verdict"],
        },
        "samples": {
            "same_true": len(positives),
            "diff_true": len(negatives),
            "min_positives": min_positives,
            "min_negatives": min_negatives,
            "target_tpr": target_tpr,
            "small_sample": small_sample,
            "allow_small_sample": allow_small_sample,
        },
        "quantiles": [
            quantile_row(positives, negatives, pct) for pct in _PERCENTILES
        ],
        "threshold_table": _threshold_table(positives, negatives),
        "roc": _roc_curve(positives, negatives),
        "recommended": None,
        "recommendation_precondition": _RECOMMENDATION_PRECONDITION,
        "alternatives": [],
        "notes": [
            "只读：本脚本不写配置、不自动改 MERGE_PREFILTER_THRESHOLD，确认后手工写入启动配置。",
            "放行语义 = 余弦 ≥ 阈值（生产在 cos < 阈值 时直接判不合并、不经 AI）。",
            "推荐值是最高可行阈值：在 TPR ≥ 目标 的约束下取最高阈值；同分并列时实际 TPR 可略高于目标。",
            "配置抄写值（config_value）经实测 TPR 校正，保证抄写后 TPR 不跌破目标。",
            "生产侧只有 MERGE_PREFILTER_THRESHOLD ≥ 0 才启用预筛；推荐值为负表示「保持关闭」，此时报告里的 FPR/放行占比只是数据侧理论值，不是已启用门限的实际指标。",
        ],
    }
    recommended = select_threshold(positives, negatives, target_tpr)
    report["recommended"] = recommended
    for target in _REFERENCE_TARGETS:
        chosen = select_threshold(positives, negatives, target)
        report["alternatives"].append(
            {
                "target_tpr": target,
                "threshold": chosen["threshold"] if chosen is not None else None,
                "config_value": chosen["config_value"] if chosen is not None else None,
                "config_enabled": (
                    chosen["config_enabled"] if chosen is not None else None
                ),
            }
        )
    return report


def _fmt(value: float | None, digits: int = 3) -> str:
    """比率格式化：无定义（None）写「—」，不写 0 或 NaN。"""
    if value is None:
        return "—"
    return f"{value:.{digits}f}"


def format_report(report: dict[str, Any]) -> str:
    """人读报告（表格 + 推荐值 + 三档对照）。"""
    samples = report["samples"]
    rows = report["rows"]
    lines: list[str] = [
        "merge 预筛阈值标定（只读；不写配置）",
        f"遥测目录: {report['telemetry_dir']}",
        (
            f"扫描文件: {report['files']} 个（不可读 {rows['unreadable_files']} 个）；"
            f"有效行 {rows['valid']} 条"
            f"（坏行 {rows['bad_lines']}，重复行 {rows['duplicate_rows']}，"
            f"verdict 非 bool 跳过 {rows['skipped_non_bool_verdict']}）"
        ),
        f"真值样本: SAME {samples['same_true']} 条 / DIFF {samples['diff_true']} 条",
    ]
    if samples["small_sample"]:
        lines.append(
            "⚠ 样本不足（要求 SAME ≥ "
            f"{samples['min_positives']}、DIFF ≥ {samples['min_negatives']}）："
            "以下推荐值仅供观察，不能据此拍阈值。"
        )
    lines.append("")
    lines.append("余弦分位")
    lines.append(f"  {'分位':<6}{'SAME':>10}{'DIFF':>10}")
    for row in report["quantiles"]:
        lines.append(
            f"  p{int(row['percentile']):<5}{row['same']:>10.4f}{row['diff']:>10.4f}"
        )
    lines.append("")
    lines.append("阈值-指标（放行 = 余弦 ≥ 阈值）")
    lines.append(f"  {'阈值':<6}{'TPR':>8}{'FPR':>8}{'精确率':>9}{'放行占比':>10}")
    for row in report["threshold_table"]:
        lines.append(
            f"  {row['threshold']:<6.2f}{_fmt(row['tpr']):>8}{_fmt(row['fpr']):>8}"
            f"{_fmt(row['precision']):>9}{_fmt(row['pass_rate']):>10}"
        )
    lines.append("")
    recommended = report["recommended"]
    if recommended is None:
        lines.append(
            "无法给出推荐阈值：正样本不足或目标 TPR 不可达（需要更多 SAME 真值）。"
        )
    else:
        config_metrics = recommended["config_metrics"]
        metrics_label = (
            "抄写值实际指标"
            if recommended["config_enabled"]
            else "数据侧理论指标（生产预筛关闭，不生效）"
        )
        lines.append(
            "推荐阈值（TPR ≥ "
            f"{recommended['target_tpr']:.3%} 约束下取最高可行，安全下限）: "
            f"{recommended['config_value']:.4f}（可直接抄进配置；"
            f"精确值 {recommended['threshold']:.6g}）"
        )
        lines.append(
            f"  {metrics_label}: TPR={_fmt(config_metrics['tpr'])}"
            f"（SAME 放行 {config_metrics['tp']}/{samples['same_true']}）；"
            f"FPR={_fmt(config_metrics['fpr'])}；"
            f"精确率={_fmt(config_metrics['precision'])}；"
            f"放行占比={_fmt(config_metrics['pass_rate'])}"
        )
        if not recommended["config_enabled"]:
            lines.append(
                "  ⚠ 推荐阈值为负：生产侧 `MERGE_PREFILTER_THRESHOLD < 0` 表示预筛关闭"
                "（阈值必须 ≥ 0 才启用），应保持关闭并继续积累样本；上面的 FPR/精确率/"
                "放行占比是数据侧理论值，不是已启用门限的实际指标。"
            )
        # 推荐值旁边直接写采集前提：人读报告若只给 TPR 数字，很容易把「旧门放行
        # 样本上的条件比例」误读成完整总体的安全依据（回归见
        # test_report_declares_recommendation_precondition）。
        lines.append(f"  ⚠ 采集前提：{_RECOMMENDATION_PRECONDITION}")
        lines.append("三档目标对照: " + "；".join(
            f"TPR≥{item['target_tpr']:.3%} → 阈值 "
            + ("—" if item["config_value"] is None else f"{item['config_value']:.4f}")
            + ("（关闭）" if item.get("config_enabled") is False else "")
            for item in report["alternatives"]
        ))
    lines.append("")
    lines.append("注意：本脚本不写配置；确认后手工设置 MERGE_PREFILTER_THRESHOLD。")
    return "\n".join(lines)


def _truth_files(telemetry_dir: Path) -> list[Path]:
    """目录下全部 cosine_truth-*.jsonl（严格命名，按文件名排序）。"""
    return sorted(telemetry_dir.glob("cosine_truth-*.jsonl"))


def _reconfigure_streams() -> None:
    """入口统一 UTF-8：避免中文/⚠ 在 GBK 管道（重定向）下输出崩溃。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _reconfigure_streams()
    from briefdesk import telemetry

    parser = argparse.ArgumentParser(
        description="merge 预筛阈值 ROC 标定（读遥测落盘的余弦-真值明细；只读）",
    )
    parser.add_argument(
        "--telemetry-dir",
        type=Path,
        default=None,
        help="遥测落盘目录（缺省：用户数据目录 telemetry/）",
    )
    parser.add_argument(
        "--target-tpr",
        type=float,
        default=0.995,
        help="安全下限约束：TPR 至少达到该比例（默认 0.995）",
    )
    parser.add_argument(
        "--min-positives",
        type=int,
        default=200,
        help="SAME 真值最少条数（默认 200；不足时退出码 2）",
    )
    parser.add_argument(
        "--min-negatives",
        type=int,
        default=200,
        help="DIFF 真值最少条数（默认 200；不足时退出码 2）",
    )
    parser.add_argument(
        "--allow-small-sample",
        action="store_true",
        help="样本不足也输出（显式承担小样本风险；JSON 标 small_sample=true）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出 JSON（替代人读表）",
    )
    args = parser.parse_args(argv)

    if not 0.0 < args.target_tpr <= 1.0:
        print(f"错误：--target-tpr 必须在 (0, 1] 内：{args.target_tpr}", file=sys.stderr)
        return 2
    if args.min_positives < 0 or args.min_negatives < 0:
        print("错误：--min-positives / --min-negatives 不能为负", file=sys.stderr)
        return 2

    telemetry_dir = args.telemetry_dir or telemetry.telemetry_dir()
    if not telemetry_dir.is_dir():
        print(
            f"错误：遥测目录不存在：{telemetry_dir}——"
            "先开启 TELEMETRY_ENABLED 并产生合并判定流量，再运行标定",
            file=sys.stderr,
        )
        return 2
    files = _truth_files(telemetry_dir)
    if not files:
        print(
            f"错误：{telemetry_dir} 下没有 cosine_truth-*.jsonl——"
            "余弦-真值明细尚未落盘（遥测关闭、或还没有判官放行的合并候选）",
            file=sys.stderr,
        )
        return 2

    rows_info = load_truth_rows(files)
    rows: list[tuple[float, bool]] = rows_info["rows"]
    n_pos = sum(1 for _cosine, verdict in rows if verdict)
    n_neg = len(rows) - n_pos
    if not rows or n_pos == 0 or n_neg == 0:
        print(
            f"错误：无有效真值（有效行 {len(rows)}：SAME {n_pos} / DIFF {n_neg}；"
            f"不可读文件 {rows_info['unreadable_files']} 个）——"
            "ROC 需要正负样本各至少 1 条；verdict 非 bool 的行是「判定未知」，不计入",
            file=sys.stderr,
        )
        return 2

    small_sample = n_pos < args.min_positives or n_neg < args.min_negatives
    if small_sample and not args.allow_small_sample:
        print(
            f"错误：样本不足，不能拍阈值（SAME {n_pos} < {args.min_positives} "
            f"或 DIFF {n_neg} < {args.min_negatives}）。"
            "继续积累判官放行的合并候选，或加 --allow-small-sample 强制输出观察值",
            file=sys.stderr,
        )
        return 2

    report = build_report(
        rows_info,
        telemetry_dir=telemetry_dir,
        target_tpr=args.target_tpr,
        min_positives=args.min_positives,
        min_negatives=args.min_negatives,
        allow_small_sample=args.allow_small_sample,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(format_report(report))
    # 显著警告两个通道都打：--json 消费方拿机器读数，人仍要在终端看见风险提示
    if report["samples"]["small_sample"]:
        print(
            "⚠ 小样本警告：以上推荐值不可用于生产配置，仅用于观察数据形态。",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
