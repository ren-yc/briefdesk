"""benchmark 人工核对与验收分母标注 — 只读候选、显式 ids 才写入独立人工核对集。

为什么独立目录：网页导出的 `.fromweb.json` 期望来自管道自身判定（`origin=cards`），
混入验收分母会让指标对「管道一致性」虚高。人工核对集必须逐条由人确认后显式标注
`origin=manual`；源 fromweb 文件只读—— recorder 再次导出时按 `(origin, id)` 合并，
从 fromweb 里删改用例会和导出合并键打架、造成重复计数。确认用例复制到独立目录
`<manual-dir>/<feature>.json`，基准验收与分母统计都指向它：

    briefdesk benchmark --cases-dir <manual-dir>
    python scripts/eval_denominators.py --cases-dir <manual-dir> --acceptance-only

安全边界：
- 默认动作只读盘点，把核对清单打印到 stdout，**不写任何文件**；
- 写入必须显式 `--approve <ids-file>`（每行一个 id，`#` 开头为注释），不提供
  `--all`/范围式批量标记——验收分母的掺假风险全压在「人逐条确认」这一环；
- ids 文件出现未知 id 时整批拒绝并列出（部分写入会让人以为全都标完了）；
- 写入前逐条过 `store.validate_case`，任一条非法整批拒绝；
- 合并写按 id 去重：同 id 重复标注不产生重复用例，源文件字节不变；
- 目标路径落在仓库工作区内一律拒绝写入（真实评测数据不得进 git）；
- 每次成功写入把 audit 记录追加到 `<manual-dir>/annotations.log`（JSONL），
  可事后回溯「哪些用例何时被人确认」。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

# 使脚本可直接运行（python scripts/mark_benchmark_manual.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_FEATURES: tuple[str, ...] = ("classify", "dedup", "merge", "title")
# 输入预览截断长度：核对清单要能一眼扫过用例，长正文留在源文件里看。
_PREVIEW_CHARS = 80
# 人工核对集文件的固定说明（不带时间戳：同 id 重复标注要写出字节相同的文件，
# 时间与次数只进 audit 日志）。
_MANUAL_DESCRIPTION = (
    "人工核对用例（逐条人工确认后由网页导出候选复制而来，标注 origin=manual）"
)
_AUDIT_LOG_NAME = "annotations.log"


class SafetyError(Exception):
    """写入前安全校验失败（拒绝执行，不落任何字节）。"""


def repo_root() -> Path:
    """仓库工作区根（脚本位于 <repo>/scripts/ 下）。"""
    return Path(__file__).resolve().parent.parent


def is_within_repo(path: Path) -> bool:
    """路径（解析符号链接后）是否落在仓库工作区内。"""
    try:
        path.resolve().relative_to(repo_root().resolve())
    except ValueError:
        return False
    return True


def ensure_outside_repo(path: Path, label: str) -> None:
    """输出路径落在仓库内一律拒绝：真实评测数据与核对清单不得进 git。"""
    if is_within_repo(path):
        raise SafetyError(f"{label}落在仓库工作区内，拒绝写入：{path}")


# ── 候选读取（只读）──


def load_candidates(
    cases_dir: Path,
) -> tuple[
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, dict[str, Any]],
    list[str],
]:
    """读取 `<cases-dir>/<feature>.fromweb.json` 候选用例。

    返回 (id → (feature, 用例), feature → 数据集元信息, 警告列表)。id 跨功能
    重复时保留首个并警告：ids 文件只有裸 id，歧义无法安全消解。坏文件跳过并
    警告（一个坏文件不该让其余候选用例失明），但没有任何候选时由调用方报错退出。
    """
    candidates: dict[str, tuple[str, dict[str, Any]]] = {}
    sources: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for feature in _FEATURES:
        path = cases_dir / f"{feature}.fromweb.json"
        if not path.exists():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            warnings.append(f"{path.name} 不可读，跳过：{e}")
            continue
        if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
            warnings.append(f"{path.name} 结构非法（缺 cases 数组），跳过")
            continue
        sources[feature] = {
            "path": path,
            "categories": raw.get("categories"),
            "description": raw.get("description", ""),
        }
        for entry in raw["cases"]:
            if not isinstance(entry, dict):
                continue
            case_id = entry.get("id")
            if not isinstance(case_id, str) or not case_id:
                warnings.append(f"{path.name} 里有缺 id 的用例，已跳过")
                continue
            if case_id in candidates:
                warnings.append(
                    f"id {case_id} 在多个候选文件中重复"
                    f"（{candidates[case_id][0]} / {feature}），保留首个"
                )
                continue
            candidates[case_id] = (feature, entry)
    return candidates, sources, warnings


# ── 核对清单（默认动作；只读）──


def _truncate(text: str, limit: int = _PREVIEW_CHARS) -> str:
    """摘要单行化并截断（核对清单给终端/编辑器看，不保留换行）。"""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _expected_summary(feature: str, case: dict[str, Any]) -> str:
    """期望摘要：按功能取最能判断对错的那几个字段。"""
    expected = case.get("expected")
    if feature == "classify":
        items = expected if isinstance(expected, list) else []
        parts: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            fields = [f"index={item.get('index')}", f"分类={item.get('category') or '—'}"]
            if item.get("subject"):
                fields.append(f"主体={item['subject']}")
            if item.get("start"):
                fields.append(f"start={item['start']}")
            if item.get("end"):
                fields.append(f"end={item['end']}")
            times = item.get("times")
            if isinstance(times, list) and times:
                fields.append(f"times={len(times)}")
            parts.append(" ".join(fields))
        return "；".join(parts) if parts else "（无期望）"
    if feature == "dedup":
        same = expected.get("same") if isinstance(expected, dict) else None
        return f"same={same}"
    if feature == "merge":
        merge = expected.get("merge") if isinstance(expected, dict) else None
        return f"merge={merge}"
    title = expected.get("title") if isinstance(expected, dict) else None
    keywords = expected.get("keywords") if isinstance(expected, dict) else None
    parts = []
    if title:
        parts.append(f"title={title}")
    if isinstance(keywords, list) and keywords:
        parts.append("keywords=" + "、".join(str(word) for word in keywords))
    return "；".join(parts) if parts else "（无期望）"


def _input_preview(feature: str, case: dict[str, Any]) -> str:
    """输入预览：该功能判官实际看到的正文（截断 80 字）。"""
    if feature == "classify":
        messages = case.get("messages")
        texts = [
            str(message.get("content") or "")
            for message in (messages if isinstance(messages, list) else [])
            if isinstance(message, dict)
        ]
        text = " / ".join(part for part in texts if part)
    elif feature == "dedup":
        query = case.get("query")
        text = str(query.get("content") or "") if isinstance(query, dict) else ""
    elif feature == "merge":
        head = case.get("head")
        tail = case.get("tail")
        head_text = str(head.get("content") or "") if isinstance(head, dict) else ""
        tail_text = str(tail.get("content") or "") if isinstance(tail, dict) else ""
        text = f"{head_text} → {tail_text}"
    else:
        message = case.get("message")
        text = str(message.get("content") or "") if isinstance(message, dict) else ""
    return _truncate(text)


def build_review_sheet(
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
) -> str:
    """生成人工核对清单（Markdown 文本；只读，不落盘）。"""
    by_feature: dict[str, list[tuple[str, dict[str, Any]]]] = {
        feature: [] for feature in _FEATURES
    }
    for case_id, (feature, case) in candidates.items():
        by_feature[feature].append((case_id, case))
    lines: list[str] = [
        "# Benchmark 人工核对清单",
        "",
        (
            "> 只读盘点：本清单默认只打印到终端，不写任何文件；清单含候选消息片段"
            "（真实聊天内容），另存时只放用户数据目录，勿提交版本库。"
        ),
        "",
        f"候选用例 {len(candidates)} 条，来源：",
    ]
    for feature in _FEATURES:
        meta = sources.get(feature)
        if meta is not None:
            lines.append(f"- {meta['path']}")
    lines.extend(
        [
            "",
            "核对后把要保留的用例 id 每行一个写进 ids 文件（`#` 开头为注释），再执行：",
            "",
            "```bash",
            "python scripts/mark_benchmark_manual.py --approve <ids-file>",
            "```",
            "",
        ]
    )
    for feature in _FEATURES:
        items = by_feature[feature]
        if not items:
            continue
        lines.append(f"## {feature}（{len(items)} 条）")
        lines.append("")
        for case_id, case in items:
            note = str(case.get("note") or "（无说明）")
            lines.append(f"- `{case_id}` — {note}")
            lines.append(f"  - 期望：{_expected_summary(feature, case)}")
            lines.append(f"  - 输入：{_input_preview(feature, case) or '（空）'}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ── ids 文件与人工核对集写入 ──


def parse_ids_file(path: Path) -> list[str]:
    """解析 ids 文件：每行一个 id，`#` 起至行尾为注释；保序去重。"""
    text = path.read_text(encoding="utf-8-sig")
    ids: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line in seen:
            continue
        seen.add(line)
        ids.append(line)
    return ids


def build_manual_case(feature: str, source_case: dict[str, Any]) -> dict[str, Any]:
    """校验并构造人工核对用例：保留源用例内容，origin 覆盖为 manual。"""
    from briefdesk.plugins.benchmark.store import validate_case

    validated = validate_case(feature, source_case)
    validated["id"] = str(source_case["id"])
    validated["origin"] = "manual"
    return validated


def manual_path(manual_dir: Path, feature: str) -> Path:
    """某功能的人工核对集文件路径（CLI 文件模式优先读 `<feature>.json`）。"""
    return manual_dir / f"{feature}.json"


def read_manual_cases(manual_dir: Path, feature: str) -> list[dict[str, Any]]:
    """读既有手工核对集（缺失返回空）；坏文件拒绝合并覆盖而不是静默重建。"""
    path = manual_path(manual_dir, feature)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        raise SafetyError(
            f"既有手工核对集不可读，拒绝合并覆盖（请手工修复或先备份后删除）："
            f"{path}（{e}）"
        ) from e
    cases = raw.get("cases") if isinstance(raw, dict) else None
    if not isinstance(cases, list):
        raise SafetyError(f"既有手工核对集结构非法（缺 cases 数组）：{path}")
    return [
        dict(case)
        for case in cases
        if isinstance(case, dict) and isinstance(case.get("id"), str) and case["id"]
    ]


def merge_manual_cases(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int, int, int]:
    """按 id 合并（新覆盖旧、旧保留），返回 (结果, 新增数, 更新数, 未变数)。

    幂等：同一批 ids 重复标注时 incoming 与 existing 内容相同 → 未变，文件字节
    不变；不同批次只追加各自确认的用例，不丢历史标注。
    """
    by_id = {str(case["id"]): case for case in existing}
    order = [str(case["id"]) for case in existing]
    added = 0
    updated = 0
    unchanged = 0
    for case in incoming:
        case_id = str(case["id"])
        if case_id in by_id:
            if by_id[case_id] == case:
                unchanged += 1
            else:
                updated += 1
            by_id[case_id] = case
        else:
            added += 1
            order.append(case_id)
            by_id[case_id] = case
    return [by_id[case_id] for case_id in order], added, updated, unchanged


def write_manual_file(
    manual_dir: Path,
    feature: str,
    cases: list[dict[str, Any]],
    *,
    categories: object = None,
) -> Path:
    """原子写 `<manual-dir>/<feature>.json`（tmp + os.replace）。"""
    payload: dict[str, Any] = {
        "feature": feature,
        "description": _MANUAL_DESCRIPTION,
        "cases": cases,
    }
    # classify 数据集可声明自定义类别；候选源里若声明了就一并带过去，否则基准
    # 会按默认类别跑，与导出时的期望类别对不上。
    if feature == "classify" and isinstance(categories, list) and categories:
        payload["categories"] = categories
    path = manual_path(manual_dir, feature)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)
    return path


def append_audit(
    manual_dir: Path,
    *,
    ids: list[str],
    features: list[str],
    sources: list[str],
    written: list[str],
) -> Path:
    """追加一条标注 audit 记录（JSONL；不含消息正文）。"""
    log_path = manual_dir / _AUDIT_LOG_NAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ids": ids,
        "count": len(ids),
        "features": features,
        "sources": sources,
        "written_files": written,
    }
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return log_path


def _default_manual_dir() -> Path:
    from briefdesk import paths

    return paths.user_data_dir() / "benchmark" / "manual-cases"


def _default_review_sheet() -> Path:
    from briefdesk import paths

    return (
        paths.benchmark_data_dir()
        / "review"
        / f"review-{time.strftime('%Y%m%d')}.md"
    )


def _print_inventory(
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
    review_sheet: str | None,
) -> int:
    """默认动作：生成核对清单并只打印（不写任何文件）。"""
    sheet = build_review_sheet(candidates, sources)
    if review_sheet is None or review_sheet == "-":
        print(sheet)
        if review_sheet is None:
            print(
                "（只读盘点，未写任何文件；需要留存时加 `--review-sheet <path>`，"
                f"建议位置：{_default_review_sheet()}）"
            )
        return 0
    review_path = Path(review_sheet)
    try:
        ensure_outside_repo(review_path, "核对清单")
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    review_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        review_path.write_text(sheet, encoding="utf-8")
    except OSError as e:
        print(f"错误：核对清单写入失败：{e}", file=sys.stderr)
        return 2
    print(f"核对清单已写入：{review_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    from briefdesk import paths
    from briefdesk.plugins.benchmark.schema import DatasetError

    parser = argparse.ArgumentParser(
        description="benchmark 人工核对与验收分母标注（默认只读盘点，不写文件）",
    )
    parser.add_argument(
        "--cases-dir",
        type=Path,
        default=None,
        help="候选来源目录（缺省：用户数据目录 benchmark/cases）",
    )
    parser.add_argument(
        "--manual-dir",
        type=Path,
        default=None,
        help="人工核对集目录（缺省：用户数据目录 benchmark/manual-cases）",
    )
    parser.add_argument(
        "--review-sheet",
        default=None,
        metavar="OUT|-",
        help="把核对清单写入该文件；`-` 表示 stdout（缺省只打印到 stdout，不写文件）",
    )
    parser.add_argument(
        "--approve",
        type=Path,
        default=None,
        metavar="IDS_FILE",
        help="显式确认：ids 文件每行一个 id（# 开头为注释）；不提供批量/范围标记",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="与 --approve 连用：只打印将写入的内容与计数，不落盘",
    )
    args = parser.parse_args(argv)

    if args.approve is not None and args.review_sheet is not None:
        print("错误：--approve 与 --review-sheet 不能同时使用", file=sys.stderr)
        return 2

    cases_dir = args.cases_dir or paths.benchmark_cases_dir()
    manual_dir = args.manual_dir or _default_manual_dir()

    candidates, sources, warnings = load_candidates(cases_dir)
    for warning in warnings:
        print(f"警告：{warning}", file=sys.stderr)
    if not candidates:
        print(
            f"错误：{cases_dir} 下没有可核对的候选（<feature>.fromweb.json 缺失或不可读）"
            "——先在网页「导出当前列表为基准用例」，或检查 --cases-dir",
            file=sys.stderr,
        )
        return 2

    if args.approve is None:
        code = _print_inventory(candidates, sources, args.review_sheet)
        if args.dry_run:
            print("提示：--dry-run 未与 --approve 连用，没有待写入内容。", file=sys.stderr)
        return code

    # ── 显式标注：先做完全部校验，再原子落盘 ──
    try:
        ensure_outside_repo(manual_dir, "人工核对集目录")
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    try:
        ids = parse_ids_file(args.approve)
    except (OSError, UnicodeDecodeError) as e:
        print(f"错误：ids 文件不可读：{args.approve}（{e}）", file=sys.stderr)
        return 2
    if not ids:
        print(f"错误：ids 文件为空（{args.approve}）——没有要标注的用例", file=sys.stderr)
        return 2

    unknown = [case_id for case_id in ids if case_id not in candidates]
    if unknown:
        print(
            f"错误：ids 文件包含 {len(unknown)} 个未知 id，整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for case_id in unknown:
            print(f"  - {case_id}", file=sys.stderr)
        return 1

    incoming: dict[str, list[dict[str, Any]]] = {feature: [] for feature in _FEATURES}
    invalid: list[str] = []
    for case_id in ids:
        feature, source_case = candidates[case_id]
        try:
            incoming[feature].append(build_manual_case(feature, source_case))
        except DatasetError as e:
            invalid.append(f"{case_id}: {e}")
    if invalid:
        print(
            f"错误：{len(invalid)} 条用例未通过校验，整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for detail in invalid:
            print(f"  - {detail}", file=sys.stderr)
        return 1

    features = [feature for feature in _FEATURES if incoming[feature]]
    sources_used = sorted(
        f"{candidates[case_id][0]}.fromweb.json" for case_id in ids
    )
    # 先读齐所有既有核对集（坏文件在这里暴露，避免写了前一个功能才发现后一个
    # 不可读，留下半批写入），再统一落盘——每个文件原子替换，整批先校验后写。
    try:
        existing_by_feature = {
            feature: read_manual_cases(manual_dir, feature) for feature in features
        }
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2

    if args.dry_run:
        for feature in features:
            merged, added, updated, unchanged = merge_manual_cases(
                existing_by_feature[feature], incoming[feature]
            )
            print(
                f"[dry-run] {feature}: 本次确认 {len(incoming[feature])} 条"
                f"（新增 {added} / 更新 {updated} / 未变 {unchanged}），"
                f"合并后共 {len(merged)} 条 → {manual_path(manual_dir, feature)}"
            )
        print("[dry-run] 未写入任何文件（含 audit 日志）。")
        return 0

    written: list[str] = []
    print(f"已标注 {len(ids)} 条用例：")
    try:
        for feature in features:
            merged, added, updated, unchanged = merge_manual_cases(
                existing_by_feature[feature], incoming[feature]
            )
            meta = sources.get(feature) or {}
            path = write_manual_file(
                manual_dir,
                feature,
                merged,
                categories=meta.get("categories"),
            )
            written.append(str(path))
            print(
                f"  {feature}: 本次确认 {len(incoming[feature])} 条"
                f"（新增 {added} / 更新 {updated} / 未变 {unchanged}），"
                f"文件内共 {len(merged)} 条 → {path}"
            )
    except OSError as e:
        print(f"错误：写入人工核对集失败：{e}", file=sys.stderr)
        return 2

    try:
        log_path = append_audit(
            manual_dir,
            ids=ids,
            features=features,
            sources=sources_used,
            written=written,
        )
    except OSError as e:
        print(
            f"错误：人工核对集已写入，但 audit 记录追加失败：{e}",
            file=sys.stderr,
        )
        return 2
    print(f"audit 记录已追加：{log_path}")
    print(f"验收跑法：briefdesk benchmark --cases-dir {manual_dir}")
    print(
        "分母统计：python scripts/eval_denominators.py "
        f"--cases-dir {manual_dir} --acceptance-only"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
