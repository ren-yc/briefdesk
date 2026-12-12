"""评测分母双口径工具 — 验收分母与对照实验分母的分开导出与指纹互斥校验。

双口径约定（**两套口径不可混用**）：
- **验收分母**：只认人工核对用例（origin=manual）——benchmark 验收门的
  唯一分母；fromweb 自标用例（期望=管道自身判定）与合成用例永不入内。
- **对照实验分母**：recorder 观察导出的 held-out 子集（批次指纹与入训
  记录互斥、可选 id 级对撞）——联合 vs 独立 adapter 对照实验专用，不与
  验收分母混用；它衡量的是「同源观察数据上的相对差异」，不是验收指标。

本脚本提供三个只读/单点写出的能力：
  1. 汇总：扫描用例目录，按 (feature, origin, batch_fingerprint) 分组计数；
  2. 互斥校验：给定训练记录的指纹清单（文件或逗号分隔），验证评测集里
     没有任何用例与入训记录共享指纹（泄漏 = 评测分母被同源数据污染，
     指标会虚高，属硬性失败）；
  3. 对照实验分母导出（`--comparison-only` + `--out`）：选 origin=recorder
     的用例，剔除与入训批次共享指纹的批（`--training-fingerprints`）及
     id 级交集（`--training-ids`），输出 JSONL 清单供对照实验专用。该模式
     采集保留同 id 的跨来源记录（store 合并键是 (origin, id)）；验收分母的
     去重口径与退出码保持不变。

用例来源字段（origin/batch_fingerprint）由 export_fromweb 单点写入
（origin=cards；指纹按批内容派生——同一构造路径的同批用例重导同指纹，
与入训记录共享指纹的用例即判泄漏）。跨构造路径（recorder 构造 vs cards
构造同一底层数据）按功能分界：classify/merge 的 id 都以消息 id 集为材料、
同源共享指纹；dedup/title 两侧 id 口径不同、不共享——这两类的跨路径
同源互斥请用入训时的 id 清单做 id 级对撞。人工核对数据集手工维护
origin=manual；训练数据构建侧记录入训批次的指纹清单。
注意指纹是整批口径：批次增删用例后指纹改变，新旧批次交集成员不再共享
旧批指纹——成员级互斥同样以入训 id 清单对撞（`--training-ids`）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 源码直跑引导：`python scripts/eval_denominators.py` 时 sys.path[0] 是
# scripts/，仓库根既提供 `scripts` 包、也决定导入哪一份 `briefdesk`（editable
# 安装可能指向别的工作树）。路径已在搜索路径时不重复插入，包内导入不受影响。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    # 仅源码直跑时引导；作为 scripts.* 包导入时不改搜索路径（不污染库内导入）
    sys.path.insert(0, str(_REPO_ROOT))


def collect_cases(
    cases_dirs: list[Path],
    *,
    keep_origins: bool = False,
) -> tuple[list[dict[str, object]], int, int]:
    """扫描目录下全部 *.json 数据集，展平为用例列表。

    返回 (用例列表, 扫描文件数, 坏文件数)。非法/损坏文件跳过（计数并
    继续）——汇总工具不应因一个坏文件失明全部；但坏文件数会在 main 输出，
    全部目录为空/缺失时 main 按错误退出（防「扫不到=通过」的假绿）。

    去重键默认是 (feature, id)（首个文件胜出，命名序）——同一用例的多份
    副本只计一次，与既有验收口径一致。`keep_origins=True` 把 origin 纳入
    去重键：对照实验分母需要保留同 id 的 cards/recorder 两条记录（store 的
    合并键就是 (origin, id)），否则后出现的 recorder 来源会被当成重复丢掉。
    两种键只在对照模式切换，验收分母的采集口径保持原样。
    """
    cases: list[dict[str, object]] = []
    seen_files = 0
    bad_files = 0
    seen: set[Path] = set()
    for base in cases_dirs:
        if not base.is_dir() or base in seen:
            continue
        seen.add(base)
        for path in sorted(base.glob("*.json")):
            seen_files += 1
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
            except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                bad_files += 1
                continue
            if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
                bad_files += 1
                continue
            # 文件名形态：<feature>.json（手写数据集）或 <feature>.fromweb.json
            # （导出文件）；stem 剥掉 .json 保留 fromweb 标记供缺省归类
            stem = path.name[: -len(".json")]
            feature = str(raw.get("feature") or stem.removesuffix(".fromweb"))
            # 存量缺省：origin 字段出现之前的文件没有该键。fromweb 文件是
            # export_fromweb 产物（来源 cards）——期望=管道自身判定，方向
            # 明确可缺省；**非 fromweb 文件一律归 unmarked（不入验收分母）**：
            # 无标注的手写/示例文件无法证明经过人工核对，fail-open 进分母
            # 会让指标虚高（宁可分母偏小也不掺假）。缺省只补给**无键**的
            # 用例，显式 origin 永不覆盖。
            default_origin = "cards" if stem.endswith(".fromweb") else "unmarked"
            for entry in raw["cases"]:
                if not isinstance(entry, dict):
                    continue
                item = dict(entry)
                item.setdefault("feature", feature)
                item.setdefault("origin", default_origin)
                item["_file"] = path.name
                cases.append(item)
    # 去重：首个文件胜出（sorted 已按文件名定序）。默认按 (feature, id)（与
    # 既有汇总/验收口径一致）；对照实验分母保留跨来源的同 id 记录——store
    # 的合并键是 (origin, id)，只按 id 去重会丢掉后出现的 recorder 来源。
    deduped: dict[tuple[object, ...], dict[str, object]] = {}
    for case in cases:
        feature = str(case.get("feature", "?"))
        case_id = case.get("id")
        if keep_origins:
            key: tuple[object, ...] = (feature, case_id, str(case.get("origin", "?")))
        else:
            key = (feature, case_id)
        deduped.setdefault(key, case)
    return list(deduped.values()), seen_files, bad_files


def summarize(
    cases: list[dict[str, object]],
) -> list[tuple[str, str, str, int]]:
    """按 (feature, origin, fingerprint) 分组计数，排序返回。"""
    counts: dict[tuple[str, str, str], int] = {}
    for case in cases:
        feature = str(case.get("feature", "?"))
        origin = str(case.get("origin", "manual"))
        fingerprint = str(case.get("batch_fingerprint", ""))
        key = (feature, origin, fingerprint)
        counts[key] = counts.get(key, 0) + 1
    return sorted((k[0], k[1], k[2], n) for k, n in counts.items())


def acceptance_denominator(
    cases: list[dict[str, object]],
) -> list[dict[str, object]]:
    """验收分母 = 仅人工核对用例（origin=manual）。

    注意：origin 缺失时**不**在此处缺省——collect_cases 已按来源文件名
    补过缺省（fromweb 文件 → cards）。fromweb 自标（cards）与合成
    （synthetic）用例的期望来自管道自身判定，混入验收分母会让指标对
    「管道一致性」虚高——按批次级切分纪律硬性排除。
    """
    return [c for c in cases if c.get("origin") == "manual"]


def comparison_denominator(
    cases: list[dict[str, object]],
    *,
    exclude_fingerprints: set[str] | None = None,
    exclude_ids: set[str] | None = None,
) -> list[dict[str, object]]:
    """对照实验分母 = 观察导出的 recorder 用例，剔除与入训记录同源的部分。

    与验收分母（`acceptance_denominator`）互斥的两套口径：这里选
    origin=recorder（期望=管道处理时点的判定），再剔除批次指纹与入训记录
    重叠的批（`batch_fingerprint ∈ exclude_fingerprints`）和 id 级交集
    （`id ∈ exclude_ids`）。空指纹不参与比对（历史用例可能没有戳记，不能
    证明同源、也不能凭空值判泄漏）。
    """
    excluded_fingerprints = exclude_fingerprints or set()
    excluded_ids = exclude_ids or set()
    kept: list[dict[str, object]] = []
    for case in cases:
        if case.get("origin") != "recorder":
            continue
        fingerprint = str(case.get("batch_fingerprint") or "")
        if fingerprint and fingerprint in excluded_fingerprints:
            continue
        if str(case.get("id")) in excluded_ids:
            continue
        kept.append(case)
    return kept


def load_training_fingerprints(raw: str) -> set[str]:
    """解析入训批次指纹：逗号分隔清单，或 `@文件`（每行一个）。

    文件按 LF 拆行（不用 `str.splitlines()`）：这里虽是纯文本清单，仍与训练
    JSONL 的读入口径保持一致，避免正文里的 U+2028 被当成行分隔符。
    文件不可读时 OSError 原样抛出，由 `main` 转成可操作的错误输出与退出码。
    """
    if not raw.startswith("@"):
        return {item.strip() for item in raw.split(",") if item.strip()}
    path = Path(raw[1:])
    lines = path.read_text(encoding="utf-8").split("\n")
    return {line.strip() for line in lines if line.strip()}


def load_training_ids(raw: str) -> set[str]:
    """解析入训 id 清单：逗号分隔，或 `@文件`（纯 id 行或训练记录 JSONL）。

    训练记录 JSONL 取自导出脚本的产出：优先取记录里的 `id`，没有时取
    `provenance.case_id`——两者都能与评测用例的 `id` 做成员级对撞。
    认不出 id 的行跳过（清单里混入注释/空行不影响比对）。
    纯文本行若恰好是合法 JSON 标量（`true`/`false`/`null`/数字），保留原始
    行作为 ID：这些字符串本身符合受支持的手写 ID 形状（筛选训练导出也接受
    它们，含 origin=recorder 的用例），丢弃会让同一个入训 ID 改用 `@文件`
    提供时重新进入对照分母，且清单里还有其它有效 ID 时不会打印缺排除清单
    的警告。
    JSONL 只按 LF 拆行：正文里有 U+2028 的训练记录用 `str.splitlines()` 会被
    切成不含 `provenance.case_id` 的碎片，该 ID 静默漏出排除集合。
    回归：`tests/test_eval_denominators.py` 的
    `test_load_training_ids_keeps_json_scalar_lines` 与
    `test_load_training_ids_u2028_keeps_record_boundary`。
    """
    if not raw.startswith("@"):
        return {item.strip() for item in raw.split(",") if item.strip()}
    path = Path(raw[1:])
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            ids.add(line)
            continue
        if isinstance(payload, str):
            ids.add(payload)
        elif isinstance(payload, dict):
            direct = payload.get("id")
            if isinstance(direct, str) and direct:
                ids.add(direct)
                continue
            provenance = payload.get("provenance")
            if isinstance(provenance, dict):
                case_id = provenance.get("case_id")
                if isinstance(case_id, str) and case_id:
                    ids.add(case_id)
        else:
            # JSON 标量（布尔/null/数字）：不是记录外壳，按纯文本 ID 行处理
            ids.add(line)
    return ids


def check_disjoint(
    cases: list[dict[str, object]], training_fingerprints: set[str]
) -> list[str]:
    """指纹互斥校验：返回违规描述列表（空 = 无泄漏）。

    与入训记录共享 batch_fingerprint 的用例（无论 origin）一律判泄漏。
    """
    violations: list[str] = []
    for case in cases:
        fp = str(case.get("batch_fingerprint", ""))
        if fp and fp in training_fingerprints:
            violations.append(
                f"泄漏: 用例 {case.get('id', '?')}（origin={case.get('origin', 'manual')}，"
                f"文件 {case.get('_file', '?')}）与入训记录共享指纹 {fp}"
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--cases-dir",
        action="append",
        default=None,
        help="用例目录（可多次）；缺省 = 用户数据目录 + 包内示例目录",
    )
    parser.add_argument(
        "--training-fingerprints",
        default="",
        help="入训记录的批次指纹（逗号分隔清单或 @文件路径）；提供即做互斥校验，"
        "对照实验分母模式下同时用于剔除同源批",
    )
    parser.add_argument(
        "--acceptance-only",
        action="store_true",
        help="只看验收分母（origin=manual）",
    )
    parser.add_argument(
        "--comparison-only",
        action="store_true",
        help="只看对照实验分母（origin=recorder，剔除入训同源）；"
        "与 --acceptance-only 互斥，两套口径不可混用",
    )
    parser.add_argument(
        "--training-ids",
        default="",
        help="入训记录 id 清单（逗号分隔或 @文件；纯 id 行或训练记录 JSONL），"
        "对照实验分母模式下做成员级剔除；需与 --comparison-only 同用",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="对照实验分母 JSONL 清单输出路径（文件或目录）；"
        "需与 --comparison-only 同用；缺省不写文件",
    )
    args = parser.parse_args(argv)

    if args.acceptance_only and args.comparison_only:
        print(
            "验收分母与对照实验分母是两套口径，不能同时筛选——"
            "验收只认人工核对用例，对照实验只认观察导出用例"
        )
        return 2
    if args.out and not args.comparison_only:
        print("--out 只用于导出对照实验分母清单，必须与 --comparison-only 同时使用")
        return 2
    if args.training_ids and not args.comparison_only:
        print("--training-ids 只用于对照实验分母的成员级剔除，必须与 --comparison-only 同时使用")
        return 2

    if args.cases_dir:
        dirs = [Path(p) for p in args.cases_dir]
    else:
        from briefdesk import paths
        from briefdesk.plugins.benchmark.store import PACKAGE_CASES_DIR

        dirs = [paths.benchmark_cases_dir(), PACKAGE_CASES_DIR]

    cases, seen_files, bad_files = collect_cases(
        dirs, keep_origins=args.comparison_only
    )
    existing_dirs = [d for d in dirs if d.is_dir()]
    if not cases:
        # 防假绿：扫不到任何用例时互斥校验毫无意义——按错误退出并说明原因
        print(
            f"未扫描到任何用例（目录 {len(dirs)} 个、存在 {len(existing_dirs)} 个、"
            f"扫描文件 {seen_files} 个、坏文件 {bad_files} 个）——"
            "请核对 --cases-dir 或确认用例文件是否存在"
        )
        return 2
    unmarked = sum(1 for c in cases if c.get("origin") == "unmarked")
    if unmarked:
        print(
            f"警告：{unmarked} 条用例无 origin 标注（unmarked），不入验收分母——"
            "人工核对数据集请显式标注 origin=manual"
        )

    training_fingerprints: set[str] = set()
    if args.training_fingerprints:
        try:
            training_fingerprints = load_training_fingerprints(
                args.training_fingerprints
            )
        except OSError as e:
            print(f"指纹清单不可读：{args.training_fingerprints[1:]}（{e}）")
            return 2
    training_ids: set[str] = set()
    if args.training_ids:
        try:
            training_ids = load_training_ids(args.training_ids)
        except OSError as e:
            print(f"id 清单不可读：{args.training_ids[1:]}（{e}）")
            return 2

    if args.acceptance_only:
        cases = acceptance_denominator(cases)
        if not cases:
            print(
                "验收分母为空（origin=manual 的用例为 0 条）——人工核对用例需显式"
                "标注 origin=manual；unmarked/cards/recorder 一律不入分母"
            )
            return 2
    elif args.comparison_only:
        cases = comparison_denominator(
            cases,
            exclude_fingerprints=training_fingerprints,
            exclude_ids=training_ids,
        )
        if not cases:
            print(
                "对照实验分母为空（origin=recorder 的用例经入训批次指纹/id 剔除后"
                "为 0 条）——请核对 --training-fingerprints/--training-ids，或先"
                "用 recorder 生成观察导出用例；空集不写文件"
            )
            return 2
        if not training_fingerprints and not training_ids:
            print(
                "警告：未提供 --training-fingerprints / --training-ids，"
                "对照实验分母未剔除入训同源数据（指标可能因数据泄漏虚高）"
            )
        if args.out:
            from scripts.export_training_common import (
                TrainingExportError,
                resolve_output_path,
                write_jsonl,
            )

            try:
                out_path = resolve_output_path(
                    args.out, "comparison_denominator.jsonl"
                )
                write_jsonl(
                    out_path,
                    [
                        {
                            "feature": str(case.get("feature", "?")),
                            "id": str(case.get("id", "")),
                            "origin": str(case.get("origin", "")),
                            "batch_fingerprint": str(
                                case.get("batch_fingerprint", "")
                            ),
                        }
                        for case in cases
                    ],
                )
            except TrainingExportError as error:
                print(f"对照实验分母清单写出失败：{error}")
                return 2
            print(
                f"对照实验分母清单已写入：{out_path}"
                f"（{len(cases)} 条，仅供联合 vs 独立 adapter 对照实验）"
            )

    groups = summarize(cases)
    if args.acceptance_only:
        scope = "验收分母（origin=manual）"
    elif args.comparison_only:
        scope = "对照实验分母（origin=recorder，已剔除入训同源）"
    else:
        scope = "全部用例"
    print(f"{scope}合计：{len(cases)}（扫描文件 {seen_files}，坏文件 {bad_files}）")
    for feature, origin, fingerprint, count in groups:
        print(f"  feature={feature}  origin={origin}  fp={fingerprint or '-'}  n={count}")
    if bad_files:
        print(f"警告：{bad_files} 个文件损坏/结构非法被跳过（不影响本次统计）")

    if training_fingerprints:
        violations = check_disjoint(cases, training_fingerprints)
        if violations:
            print("指纹互斥校验失败：")
            for v in violations:
                print(f"  - {v}")
            return 1
        if args.acceptance_only:
            scope_note = "（仅对筛后验收分母校验）"
        elif args.comparison_only:
            scope_note = "（对筛后对照实验分母校验）"
        else:
            scope_note = "（对全部用例校验）"
        print(f"指纹互斥校验通过{scope_note}（比对 {len(training_fingerprints)} 个入训指纹）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
