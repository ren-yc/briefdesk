"""把 dedup / merge 用例导出为监督微调 JSONL（生产 prompt 单点复用）。

用途：训练数据构建里的判官（去重/合并）监督样本。每条记录是
`{"task", "messages", "target", "provenance"}` 一行，`messages` 的 system/user
消息**直接复用生产判官代码**——system prompt 从引擎模块 import，user 消息走
生产同一条组装函数。导出侧不复制模板：模板与生产各存一份时，改生产忘了改
导出，训练数据就变成另一套输入格式，SFT 学到的判官 prompt 与线上不一致。

输入口径与基准运行器（`plugins/benchmark/engine.py`）一致，用 `card_fields`
取卡片标题/正文；recorder 导出的 merge 用例 content 即生产判官实际看到的
desc，因此这两类数据上的导出消息与生产发送逐字节相同。merge 描述先对完整
文本脱敏、再走生产 `_clip_desc` 的 400 字截断（顺序反了会让跨截断线的密钥
留下无法识别的残片），dedup 多候选正例因逐候选真值未声明而跳过计数。

标题重拟（title）用例**不导出**：标题生成不按红线做窄域微调，只保留评测。
输出记录不含原文完整敏感信息前会过共享脱敏单点（掩码 + PII 自检），因此
导出成功的前提是整批记录都通过自检；命中即中止、不写半批。

用法：
  python scripts/export_judge_training.py --out <目录或 .jsonl 文件>
  python scripts/export_judge_training.py --dry-run [--cases-dir DIR ...]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# 源码直跑引导：`python scripts/export_judge_training.py` 时 sys.path[0] 是
# scripts/，仓库根既提供 `scripts` 包、也决定导入哪一份 `briefdesk`（editable
# 安装可能指向别的工作树）。路径已在搜索路径时不重复插入，包内导入不受影响。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    # 仅源码直跑时引导；作为 scripts.* 包导入时不改搜索路径（不污染库内导入）
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk.plugins.benchmark.schema import (
    DedupCase,
    MergeCase,
    card_fields,
)
from briefdesk.plugins.benchmark.store import stable_case_id
from briefdesk.plugins.dedup.engine import (
    JUDGE_PROMPT as DEDUP_JUDGE_PROMPT,
)
from briefdesk.plugins.dedup.engine import (
    _build_judge_user_message as _build_dedup_user_message,
)
from briefdesk.plugins.merge.engine import (
    JUDGE_PROMPT as MERGE_JUDGE_PROMPT,
)
from briefdesk.plugins.merge.engine import (
    _build_judge_user_message as _build_merge_user_message,
)
from briefdesk.plugins.merge.engine import _clip_desc
from scripts.export_training_common import (
    CaseLibrary,
    LoadedCase,
    TrainingExportError,
    TrustedIdentifiers,
    assert_no_pii,
    build_manifest,
    configure_stdio,
    default_cases_dirs,
    derived_case_id_is_safe,
    fingerprint_is_safe,
    load_cases,
    manual_case_id_is_safe,
    report_case_library,
    resolve_output_path,
    scrub_text,
    write_export_pair,
)

# manifest 的 prompt 来源标识：训练样本的 prompt 直接来自生产代码，而非本脚本
# 内置模板；改生产 prompt 后应重导数据，manifest 里没有更细的版本号可依赖。
PROMPT_TEMPLATE_ID = "prod.judge.dedup+merge"
DEFAULT_OUTPUT_NAME = "judge_training.jsonl"
TASKS: tuple[str, ...] = ("dedup", "merge")


def _messages(system: str, user: str) -> list[dict[str, str]]:
    """判官请求的 messages 形状（与生产 chat 调用一致）。"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _provenance(
    item: LoadedCase, *, case_id: str, fingerprint: str
) -> dict[str, str]:
    """记录来源：来源用例 id / origin / 批次指纹 / 功能（全部原样保留）。"""
    return {
        "case_id": case_id,
        "origin": item.case.origin,
        "batch_fingerprint": fingerprint,
        "feature": item.feature,
    }


def _verify_case_id(
    case_id: str, expected: str
) -> tuple[str | None, str | None]:
    """校验用例 id 并返回原值；不通过返回 (None, skipped 分类)。

    规则（保留原值，不转换）：
    - 先通过派生形状闸门（`case-` + 16 位小写 hex 且无长数字段），再核对与
      按 feature 重算的 `store.stable_case_id` 一致 → 通过；
    - 匹配派生形状闸门但不等 → `case_id_mismatch`（冒充/错配）；
    - 匹配手写数据集 id 形状 → 通过（无法重算但形状受控）；
    - 其余 → `unsafe_case_id`。
    """
    # 先过形状闸门（含无长数字段），再比对重算值：真实哈希也不能豁免闸门
    if derived_case_id_is_safe(case_id):
        if case_id == expected:
            return case_id, None
        return None, "case_id_mismatch"
    if manual_case_id_is_safe(case_id):
        return case_id, None
    return None, "unsafe_case_id"


def _verify_fingerprint(fingerprint: str) -> tuple[str | None, str | None]:
    """校验来源指纹并返回原值；不通过返回 (None, "unsafe_fingerprint")。"""
    if fingerprint_is_safe(fingerprint):
        return fingerprint, None
    return None, "unsafe_fingerprint"


def _item_fingerprint(item: LoadedCase) -> tuple[str | None, str | None]:
    """取用例指纹并过形状闸门：用例自带戳记优先，缺失时用加载器派生值。

    包内示例与手写用例没有 `export_fromweb` 的戳记（`case.batch_fingerprint`
    为空串）；只读原始字段会把整批示例当成 `unsafe_fingerprint` 拒绝，默认
    导出与 `--dry-run` 直接返回 2。加载器已按来源文件合法用例 id 集派生稳定
    指纹（见 `LoadedCase.batch_fingerprint`），缺失时用它，最终值仍要过闸门。
    非空但形状不安全的原始指纹不回退：冒充值必须被拒绝，不能被派生值掩盖。
    回归：`tests/test_export_judge_training.py` 的
    `test_unstamped_cases_use_loader_derived_fingerprint` 与
    `test_package_examples_export`。
    """
    return _verify_fingerprint(item.batch_fingerprint)


def _empty_card(title: str, content: str) -> bool:
    """卡片两侧都没有可判文本：生产判官没有输入可判，样本无意义。"""
    return not (title.strip() or content.strip())


def build_dedup_record(
    item: LoadedCase,
) -> tuple[dict[str, Any] | None, str | None, tuple[str, str] | None]:
    """DedupCase → (训练记录, 跳过原因, 已核验标识)；标识与记录分离返回。

    判官视角：消息A = 已存在候选（items 第一条），消息B = 被判定的新消息。
    case id 必须与按 identity `[候选 msg_id, query msg_id]` 重算的
    `store.stable_case_id` 逐字节一致（或为受控手写 id）；批次指纹通过严格
    形状闸门后**原样保留**——两者都要与来源用例文件逐字节相同，评测侧
    `--training-ids/--training-fingerprints` 互斥才能成立。多候选正例跳过。
    """
    case = item.case
    assert isinstance(case, DedupCase)
    expected_id = stable_case_id(
        "dedup", [case.items[0].msg_id, case.query.msg_id]
    )
    case_id, reason = _verify_case_id(case.id, expected_id)
    if reason is not None:
        return None, reason, None
    assert case_id is not None
    fingerprint, reason = _item_fingerprint(item)
    if reason is not None or fingerprint is None:
        return None, reason or "unsafe_fingerprint", None
    if len(case.items) > 1 and case.expected.same:
        return None, "multi_item_positive_ambiguous", None
    title_a, quote_a = card_fields(case.items[0])
    title_b, quote_b = card_fields(case.query)
    if _empty_card(title_a, quote_a) or _empty_card(title_b, quote_b):
        return None, "empty_content", None
    user = _build_dedup_user_message(
        scrub_text(title_a), scrub_text(quote_a), scrub_text(title_b), scrub_text(quote_b)
    )
    record = {
        "task": "dedup",
        "messages": _messages(DEDUP_JUDGE_PROMPT, user),
        "target": json.dumps({"same": case.expected.same}),
        "provenance": _provenance(
            item, case_id=case_id, fingerprint=fingerprint
        ),
    }
    return record, None, (case_id, fingerprint)


def build_merge_record(
    item: LoadedCase,
) -> tuple[dict[str, Any] | None, str | None, tuple[str, str] | None]:
    """MergeCase → (训练记录, 跳过原因, 已核验标识)。

    case id 必须与按 `[head.msg_id, tail.msg_id]` 重算的 `stable_case_id`
    逐字节一致（或受控手写 id）；描述先对完整文本脱敏、再走生产同一条
    `_clip_desc` 截断：生产 `judge_merge` 对超长描述截到 400 字，导出若送
    全文，训练样本的 user 消息就与生产实际发送不一致。

    脱敏必须在截断**之前**对完整描述执行：无前缀高熵密钥横跨第 400 个字符
    时，先截断会把密钥切成不足 32 字符的残片，残片既不再触发高熵规则、也
    没有 `[TOKEN]` 占位符可供自检识别；随后按「生产 400 字截断」再限长。
    未命中脱敏规则的长描述，结果与生产截断逐字节相同。
    回归：`tests/test_export_judge_training.py` 的
    `test_merge_secret_crossing_clip_boundary_scrubbed_before_clip`。
    """
    case = item.case
    assert isinstance(case, MergeCase)
    expected_id = stable_case_id(
        "merge", [case.head.msg_id, case.tail.msg_id]
    )
    case_id, reason = _verify_case_id(case.id, expected_id)
    if reason is not None:
        return None, reason, None
    assert case_id is not None
    fingerprint, reason = _item_fingerprint(item)
    if reason is not None or fingerprint is None:
        return None, reason or "unsafe_fingerprint", None
    title_a, desc_a = card_fields(case.head)
    title_b, desc_b = card_fields(case.tail)
    if _empty_card(title_a, desc_a) or _empty_card(title_b, desc_b):
        return None, "empty_content", None
    user = _build_merge_user_message(
        scrub_text(title_a),
        _clip_desc(scrub_text(desc_a)),
        scrub_text(title_b),
        _clip_desc(scrub_text(desc_b)),
    )
    record = {
        "task": "merge",
        "messages": _messages(MERGE_JUDGE_PROMPT, user),
        "target": json.dumps({"merge": case.expected.merge}),
        "provenance": _provenance(
            item, case_id=case_id, fingerprint=fingerprint
        ),
    }
    return record, None, (case_id, fingerprint)


_BUILDERS = {
    "dedup": build_dedup_record,
    "merge": build_merge_record,
}


def build_records(
    library: CaseLibrary,
) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, int], TrustedIdentifiers]:
    """按功能顺序构造全部记录；返回 (记录, 各任务条数, 跳过计数, 可信白名单)。

    可信白名单由 builder 随记录**分开返回**的已核验标识构成，绝不从
    `record.provenance` 反推。记录顺序只由用例加载顺序决定，同一输入重复
    导出得到逐字节相同的 JSONL（幂等）。
    """
    records: list[dict[str, Any]] = []
    counts = {"dedup": 0, "merge": 0}
    skipped: dict[str, int] = {}
    trusted = TrustedIdentifiers()
    for feature in TASKS:
        for item in library.for_feature(feature):
            record, reason, verified = _BUILDERS[feature](item)
            if record is None:
                key = reason or "unknown"
                skipped[key] = skipped.get(key, 0) + 1
                continue
            if feature == "dedup" and isinstance(item.case, DedupCase):
                ignored = len(item.case.items) - 1
                if ignored:
                    skipped["extra_items_ignored"] = (
                        skipped.get("extra_items_ignored", 0) + ignored
                    )
            records.append(record)
            counts[feature] += 1
            assert verified is not None
            trusted = trusted.with_case_id(verified[0])
            trusted = trusted.with_fingerprint(verified[1])
    return records, counts, skipped, trusted


def _print_plan(
    records: list[dict[str, Any]],
    counts: dict[str, int],
    skipped: dict[str, int],
    output: Path,
    library: CaseLibrary,
) -> None:
    print(f"计划导出 {len(records)} 条判官训练记录 → {output}")
    print(f"  按任务：dedup {counts['dedup']} 条、merge {counts['merge']} 条")
    if skipped:
        print("  跳过：" + "、".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    if library.bad_files or library.case_errors:
        print(
            f"  注意：坏文件 {library.bad_files} 个、非法用例 {library.case_errors} 条"
            "（明细见上方扫描报告）"
        )


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out",
        default=None,
        help="输出文件或目录（目录形态拼默认文件名）；缺省 = 用户数据目录 training/",
    )
    parser.add_argument(
        "--cases-dir",
        action="append",
        default=None,
        help="用例目录（可多次）；缺省 = 用户用例目录 + 包内示例目录",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印计划与计数，不写任何文件",
    )
    args = parser.parse_args(argv)

    try:
        output = resolve_output_path(args.out, DEFAULT_OUTPUT_NAME)
    except TrainingExportError as error:
        print(f"输出位置不可用：{error}")
        return 2

    cases_dirs: list[Path] = (
        [Path(item) for item in args.cases_dir]
        if args.cases_dir
        else default_cases_dirs()
    )
    library = load_cases(cases_dirs, features=TASKS)
    report_case_library(library, scope="判官训练用例扫描")
    if library.total == 0:
        print(
            "未扫描到任何 dedup/merge 用例——请核对 --cases-dir 或确认用例文件"
            "是否存在（空集导出按错误退出，不写空文件）"
        )
        return 2
    records, counts, skipped, trusted = build_records(library)
    _print_plan(records, counts, skipped, output, library)
    if not records:
        print("没有任何可导出的记录（全部用例被跳过），不写文件")
        return 2
    if args.dry_run:
        return 0
    try:
        assert_no_pii(records, trusted=trusted)
        manifest = build_manifest(
            task="judge",
            output=output,
            records=len(records),
            counts=counts,
            fingerprints=sorted(trusted.batch_fingerprints),
            prompt_template_id=PROMPT_TEMPLATE_ID,
            skipped=skipped,
            files=library.files,
            bad_files=library.bad_files,
            case_errors=library.case_errors,
        )
        _data_written, manifest_written = write_export_pair(
            output, records, manifest, inputs=library.read_files
        )
    except TrainingExportError as error:
        print(f"导出失败：{error}")
        return 2
    print(f"已写入 {len(records)} 条 → {output}")
    print(f"manifest → {manifest_written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
