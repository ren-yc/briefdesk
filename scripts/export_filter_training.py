"""classify 用例与观察记录 → 规范筛选训练记录（`filter-record-v1`）。

筛选判定器（「筛选」阶段：一条消息该不该入简报）的训练数据由导出器只产出
**canonical 数据**，不渲染 prompt：判定器的 prompt 契约由生产筛选模块定义，
在导出脚本里另抄一份模板只会立刻与生产漂移。因此每条记录带
`"schema": "filter-record-v1"` 与固定结构，manifest 的 `prompt_template_id`
标注 `pending.stage4`——训练侧据此知道 prompt 尚未绑定。

记录结构：

    {"schema": "filter-record-v1", "task": "filter",
     "input": {"content", "sender_name", "group_name", "source", "timestamp"},
     "label": {"include", "category", "key", "quote"},
     "provenance": {"case_id", "origin", "batch_fingerprint", "feature"}}

两类来源：

- classify 用例文件（`--source cases|both`）：`expected` 里出现的 index 标
  `include=true`（category 取期望），其余消息标 `include=false`；
- classify 观察落盘（`--source observations|both`，由 recorder 节律导出写到
  用户数据目录 `training/`）：只读 join 本地 `raw_messages` 取完整正文、
  发送者与群名。join 缺失计入 manifest 的 `missing_content`，不静默丢；
  `uncertain` / `error` 观察不入训（只计数）。

纪律：每条记录过共享脱敏单点（一致假名化 + 掩码 + PII 自检）；`key` /
`quote` 缺失在 manifest 显式计数。观察指纹在**读取阶段**即校验：类型必须
str、strip 后非空、形状为 16 位小写 hex——空白计 `missing_fingerprint`、形状
不符计 `unsafe_fingerprint`，两者都不进后续 join（校验早于 dry-run 的延迟
join）；观察自带 case_id 必须匹配派生形状（无长数字段），否则整条跳过并计
`unsafe_observation_id`——保留原值、不改写标识。recorder 来源的
classify 用例 `expected` 只保留 include，其余条目可能是 exclude 也可能是
uncertain/error，无法从用例文件区分——这类条目跳过并计数，不改标负样本；
正确标签走观察落盘通道。
观察文件的路径与 sha256 也写进 manifest（只导出观察时 `source_files` 为空，
没有这份摘要就无从追溯输入）。`--dry-run` 不写输出、不写假名化注册表，也不
打开原文库：观察记录的 join 推迟到正式导出，避免 WAL 库的只读连接在库目录
创建 `-wal`/`-shm` 辅助文件。

用法：
  python scripts/export_filter_training.py --out <目录或 .jsonl 文件>
  python scripts/export_filter_training.py --source cases --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

# 源码直跑引导：`python scripts/export_filter_training.py` 时 sys.path[0] 是
# scripts/，仓库根既提供 `scripts` 包、也决定导入哪一份 `briefdesk`（editable
# 安装可能指向别的工作树）。路径已在搜索路径时不重复插入，包内导入不受影响。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    # 仅源码直跑时引导；作为 scripts.* 包导入时不改搜索路径（不污染库内导入）
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk.plugins.benchmark.schema import ClassifyCase
from briefdesk.plugins.benchmark.store import stable_case_id
from briefdesk.pseudonym import PseudonymError
from scripts.export_training_common import (
    FILTER_RECORD_SCHEMA_VERSION,
    CaseLibrary,
    TrainingExportError,
    TrainingSanitizer,
    TrustedIdentifiers,
    assert_no_pii,
    build_manifest,
    configure_stdio,
    default_cases_dirs,
    default_training_dir,
    derived_case_id_is_safe,
    fingerprint_is_safe,
    load_cases,
    manual_case_id_is_safe,
    report_case_library,
    resolve_output_path,
    scrub_text,
    sha256_file,
    write_export_pair,
)

DEFAULT_OUTPUT_NAME = "filter_training.jsonl"
# 筛选判定器的 prompt 契约由生产筛选模块定义：导出器只产 canonical 数据，
# manifest 里显式标注「prompt 尚未绑定」，训练侧不能把它当成可直接训练的一对样本。
PROMPT_TEMPLATE_ID = "pending.stage4"
SUPPORTED_SOURCES: tuple[str, ...] = ("cases", "observations", "both")
_TRAINING_OUTCOME_KEEP: tuple[str, ...] = ("include", "exclude")
_TRAINING_OUTCOME_COUNT: tuple[str, ...] = ("uncertain", "error")


class ObservationJoinError(TrainingExportError):
    """观察记录与本地原文库 join 失败（库缺失/表缺失）；按错误退出，不猜内容。"""


def _provenance(
    *,
    case_id: str,
    origin: str,
    batch_fingerprint: str,
    feature: str = "classify",
) -> dict[str, str]:
    return {
        "case_id": case_id,
        "origin": origin,
        "batch_fingerprint": batch_fingerprint,
        "feature": feature,
    }


def _label(*, include: bool, category: str, key: str, quote: str) -> dict[str, Any]:
    """规范标签四字段；文本字段同过脱敏，防止 AI 摘录里夹带 PII。"""
    return {
        "include": include,
        "category": scrub_text(category) if include else "",
        "key": scrub_text(key),
        "quote": scrub_text(quote),
    }


def _record(
    *,
    input_fields: dict[str, Any],
    label: dict[str, Any],
    provenance: dict[str, str],
) -> dict[str, Any]:
    return {
        "schema": FILTER_RECORD_SCHEMA_VERSION,
        "task": "filter",
        "input": input_fields,
        "label": label,
        "provenance": provenance,
    }


async def build_case_records(
    library: CaseLibrary,
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], TrustedIdentifiers]:
    """classify 用例 → 规范记录 + 可信白名单（expected index 即 include 真值）。

    标识校验（保留原值、不转换）：case id 必须与按批内消息 id 集重算的
    `store.stable_case_id` 逐字节一致（派生形状）或属于受控手写 id 形状，
    否则整例跳过并计 `case_id_mismatch`/`unsafe_case_id`；批次指纹必须通过
    「16 位小写 hex + 无长数字段」闸门，否则整例跳过计 `unsafe_fingerprint`。
    第三态纪律按来源区分：manual/cards 用例 expected 之外的 index 是数据集
    语义里的「非入选」；recorder 用例的 expected 只收 include，非 expected
    条目可能是 exclude 或 uncertain/error，一律跳过并计数（正确标签走观察
    落盘通道）。
    """
    records: list[dict[str, Any]] = []
    trusted = TrustedIdentifiers()
    for item in library.for_feature("classify"):
        case = item.case
        assert isinstance(case, ClassifyCase)
        expected_id = stable_case_id(
            "classify", sorted(msg.msg_id for msg in case.messages)
        )
        # 先过形状闸门（含无长数字段），再比对重算值：重算相等不能绕过闸门
        if derived_case_id_is_safe(case.id):
            if case.id != expected_id:
                skipped["case_id_mismatch"] = (
                    skipped.get("case_id_mismatch", 0) + 1
                )
                continue
        elif manual_case_id_is_safe(case.id):
            pass  # 手写数据集 id：无法重算但形状受控，原样保留
        else:
            skipped["unsafe_case_id"] = (
                skipped.get("unsafe_case_id", 0) + 1
            )
            continue
        fingerprint = case.batch_fingerprint
        if not fingerprint_is_safe(fingerprint):
            skipped["unsafe_fingerprint"] = (
                skipped.get("unsafe_fingerprint", 0) + 1
            )
            continue
        expected = {entry.index: entry for entry in case.expected}
        out_of_range = sum(
            1 for index in expected if index >= len(case.messages)
        )
        if out_of_range:
            skipped["expected_index_out_of_range"] = (
                skipped.get("expected_index_out_of_range", 0) + out_of_range
            )
        for index, msg in enumerate(case.messages):
            expected_entry = expected.get(index)
            include = expected_entry is not None
            if not include and case.origin == "recorder":
                # 第三态不可从 recorder 用例文件区分：不入训、不猜负标签
                skipped["unconfirmed_recorder_outcome"] = (
                    skipped.get("unconfirmed_recorder_outcome", 0) + 1
                )
                continue
            input_fields = await sanitizer.canonical_input(
                content=msg.content,
                sender_name=msg.sender_name,
                sender_id=msg.sender_id,
                session_id=msg.session_id,
                group_name=msg.group_name,
                source=msg.source,
                timestamp=msg.timestamp,
            )
            label = _label(
                include=include,
                category=expected_entry.category if expected_entry else "",
                key="",
                quote="",
            )
            if not label["key"]:
                skipped["missing_key"] = skipped.get("missing_key", 0) + 1
            if not label["quote"]:
                skipped["missing_quote"] = skipped.get("missing_quote", 0) + 1
            records.append(
                _record(
                    input_fields=input_fields,
                    label=label,
                    provenance=_provenance(
                        case_id=case.id,
                        origin=case.origin,
                        batch_fingerprint=fingerprint,
                    ),
                )
            )
            trusted = trusted.with_case_id(case.id)
            trusted = trusted.with_fingerprint(fingerprint)
    return records, trusted


def load_observations(
    observations_dirs: list[Path],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """读取观察落盘文件（`classify_observations-YYYYMMDD.jsonl`）。

    返回 (观察记录, 来源文件摘要, 读取统计)。坏行/缺必填字段的行跳过并计数；
    文件不可读也计数后继续（一个坏文件不该让整批数据失明，但计数必须可见）。
    指纹校验放在这里（早于 dry-run 的 join 延迟）：类型必须 str、strip 后
    非空，形状必须是 16 位小写 hex——空白计入 `missing_fingerprint`、形状
    不符/含长数字段计入 `unsafe_fingerprint`，两者都不进后续 join 与训练记录。

    来源文件摘要（路径 + sha256 + 行数）进 manifest：只导出观察时
    `source_files` 为空，没有这份摘要就无从追溯训练数据来自哪几个文件。
    """
    observations: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    stats = {
        "files": 0,
        "lines": 0,
        "invalid": 0,
        "unreadable_files": 0,
        "valid": 0,
        "missing_fingerprint": 0,
        "unsafe_fingerprint": 0,
    }
    seen_dirs: set[Path] = set()
    for raw_dir in observations_dirs:
        base = Path(raw_dir)
        if not base.is_dir() or base in seen_dirs:
            continue
        seen_dirs.add(base)
        for path in sorted(base.glob("classify_observations-*.jsonl")):
            stats["files"] += 1
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                stats["unreadable_files"] += 1
                continue
            file_lines = 0
            file_valid = 0
            file_invalid = 0
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                file_lines += 1
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError:
                    file_invalid += 1
                    continue
                if not isinstance(raw, dict):
                    file_invalid += 1
                    continue
                if not raw.get("source") or not raw.get("msg_id"):
                    file_invalid += 1
                    continue
                raw_fingerprint = raw.get("batch_fingerprint")
                if (
                    not isinstance(raw_fingerprint, str)
                    or not raw_fingerprint.strip()
                ):
                    stats["missing_fingerprint"] += 1
                    continue
                # strip 只用于判空白缺失；校验与输出都用原值——带首尾空白的
                # 指纹不是来源文件原值，写入会改值让评测侧互斥失效，整条拒绝
                if (
                    raw_fingerprint != raw_fingerprint.strip()
                    or not fingerprint_is_safe(raw_fingerprint)
                ):
                    stats["unsafe_fingerprint"] += 1
                    continue
                observations.append(raw)
                file_valid += 1
            stats["lines"] += file_lines
            stats["invalid"] += file_invalid
            stats["valid"] += file_valid
            files.append(
                {
                    "path": str(path),
                    "sha256": sha256_file(path),
                    "lines": file_lines,
                    "valid": file_valid,
                    "invalid": file_invalid,
                }
            )
    return observations, files, stats


def _database_path(explicit: str | None) -> Path:
    """运行时数据库路径：显式参数优先，否则用应用同一份配置解析口径。"""
    if explicit:
        return Path(explicit).expanduser()
    from briefdesk.config import config

    return Path(config.db_path)


class RawMessageReader:
    """只读打开本地原文库，按 (source, msg_id) 查完整正文与展示身份。

    只读是硬约束：导出脚本不该在用户数据库上留任何写机会（SQLite 的 URI
    `mode=ro` 打开，写入会直接报错，而不是靠调用方自觉）。库/表缺失时抛
    `ObservationJoinError`——观察记录的正文在哪里是确定的，猜一个空正文
    写进训练数据比失败更糟。

    WAL 副作用边界：`mode=ro` 只保证**数据库内容**不可写；生产库是 WAL 模式，
    SQLite 的只读连接在需要时仍可能在库目录创建或更新 `-shm`/`-wal` 辅助文件
    （不属于数据写入，但确实会落盘）。本脚本接受这一已知副作用以换取可读的
    最新数据；需要绝对零文件副作用的场景（`--dry-run`）不打开数据库。
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        if not self._db_path.is_file():
            raise ObservationJoinError(
                f"原文库不存在，无法 join 观察记录正文：{self._db_path}"
                "（可用 --db-path 指定，或先用 --source cases 导出）"
            )
        try:
            uri = self._db_path.resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as error:
            raise ObservationJoinError(
                f"原文库只读打开失败：{self._db_path}（{error}）"
            ) from error
        return self._conn

    def lookup(self, source: str, msg_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT content, sender_name, sender_id, session_id, group_name,"
                " timestamp FROM raw_messages WHERE source = ? AND msg_id = ?",
                (source, msg_id),
            ).fetchone()
        except sqlite3.Error as error:
            raise ObservationJoinError(
                f"原文库查询失败（{self._db_path}）：{error}"
            ) from error
        if row is None:
            return None
        return {
            "content": row[0] or "",
            "sender_name": row[1] or "",
            "sender_id": row[2] or "",
            "session_id": row[3] or "",
            "group_name": row[4] or "",
            "timestamp": int(row[5] or 0),
        }

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


async def build_observation_records(
    observations: list[dict[str, Any]],
    reader: RawMessageReader,
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], TrustedIdentifiers]:
    """观察落盘记录 → 规范记录 + 可信白名单；无法核验则跳过计数。

    **保留原值、不转换**：观察来源无法重算，case id 必须匹配派生形状
    （`^case-[0-9a-f]{16}$` 且无长数字段），否则整条跳过计
    `unsafe_observation_id`；指纹已在 `load_observations`/这里通过严格闸门，
    不过则计 `unsafe_fingerprint`。id/指纹与来源观察文件逐字节相同，评测侧
    `--training-fingerprints/--training-ids` 才能正确剔除同源样本。
    uncertain/error 不入训；join 缺失计 `missing_content`。
    """
    records: list[dict[str, Any]] = []
    trusted = TrustedIdentifiers()
    seen_keys: set[tuple[str, str, str]] = set()
    for observation in observations:
        outcome = str(observation.get("outcome") or "")
        if outcome in _TRAINING_OUTCOME_COUNT:
            skipped[outcome] = skipped.get(outcome, 0) + 1
            continue
        if outcome not in _TRAINING_OUTCOME_KEEP:
            skipped["invalid_outcome"] = skipped.get("invalid_outcome", 0) + 1
            continue
        source = str(observation.get("source") or "")
        msg_id = str(observation.get("msg_id") or "")
        raw_fingerprint = observation.get("batch_fingerprint")
        if not isinstance(raw_fingerprint, str) or not raw_fingerprint.strip():
            skipped["missing_fingerprint"] = (
                skipped.get("missing_fingerprint", 0) + 1
            )
            continue
        # 输出必须与来源逐字节一致：strip 只用于判空白缺失，带首尾空白的
        # 原值不是合法指纹（写入会改值导致评测侧互斥失效），整条跳过计数
        if raw_fingerprint != raw_fingerprint.strip() or not (
            fingerprint_is_safe(raw_fingerprint)
        ):
            skipped["unsafe_fingerprint"] = (
                skipped.get("unsafe_fingerprint", 0) + 1
            )
            continue
        batch_fingerprint = raw_fingerprint
        claimed_case_id = observation.get("case_id")
        if not isinstance(claimed_case_id, str) or not (
            derived_case_id_is_safe(claimed_case_id)
        ):
            # 观察来源无法重算：形状闸门不过则跳过并计数，绝不改写成新 id
            skipped["unsafe_observation_id"] = (
                skipped.get("unsafe_observation_id", 0) + 1
            )
            continue
        dedupe_key = (batch_fingerprint, source, msg_id)
        if dedupe_key in seen_keys:
            skipped["duplicate_observation"] = (
                skipped.get("duplicate_observation", 0) + 1
            )
            continue
        seen_keys.add(dedupe_key)
        raw = reader.lookup(source, msg_id)
        if raw is None:
            # join 缺失可能是原文已删/换库：只计数，不拿观察里的残缺字段凑一条
            skipped["missing_content"] = skipped.get("missing_content", 0) + 1
            continue
        input_fields = await sanitizer.canonical_input(
            content=raw["content"],
            sender_name=raw["sender_name"],
            sender_id=raw["sender_id"],
            session_id=raw["session_id"],
            group_name=raw["group_name"],
            source=source,
            timestamp=raw["timestamp"],
        )
        include = outcome == "include"
        label = _label(
            include=include,
            category=str(observation.get("category") or ""),
            key=str(observation.get("key") or ""),
            quote=str(observation.get("quote") or ""),
        )
        if not label["key"]:
            skipped["missing_key"] = skipped.get("missing_key", 0) + 1
        if not label["quote"]:
            skipped["missing_quote"] = skipped.get("missing_quote", 0) + 1
        records.append(
            _record(
                input_fields=input_fields,
                label=label,
                provenance=_provenance(
                    case_id=claimed_case_id,
                    origin="recorder",
                    batch_fingerprint=batch_fingerprint,
                ),
            )
        )
        trusted = trusted.with_case_id(claimed_case_id)
        trusted = trusted.with_fingerprint(batch_fingerprint)
    return records, trusted


async def build_records(
    *,
    library: CaseLibrary,
    observations: list[dict[str, Any]],
    reader: RawMessageReader,
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], dict[str, int], TrustedIdentifiers]:
    """构造全部规范记录；返回 (记录, 按来源条数, 写入侧可信白名单)。"""
    records: list[dict[str, Any]] = []
    counts = {"cases": 0, "observations": 0}
    trusted = TrustedIdentifiers()
    if library.total:
        case_records, case_trusted = await build_case_records(
            library, sanitizer, skipped
        )
        records.extend(case_records)
        counts["cases"] = len(case_records)
        trusted = case_trusted
    if observations:
        observation_records, observation_trusted = await build_observation_records(
            observations, reader, sanitizer, skipped
        )
        records.extend(observation_records)
        counts["observations"] = len(observation_records)
        trusted = TrustedIdentifiers(
            case_ids=trusted.case_ids | observation_trusted.case_ids,
            batch_fingerprints=(
                trusted.batch_fingerprints
                | observation_trusted.batch_fingerprints
            ),
        )
    return records, counts, trusted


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
        help="classify 用例目录（可多次）；缺省 = 用户用例目录 + 包内示例目录",
    )
    parser.add_argument(
        "--observations-dir",
        action="append",
        default=None,
        help="classify 观察落盘目录（可多次）；缺省 = 用户数据目录 training/",
    )
    parser.add_argument(
        "--source",
        choices=SUPPORTED_SOURCES,
        default="both",
        help="数据来源：cases 用例文件 / observations 观察落盘 / both（默认）",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="原文库路径（只读，仅 observations 需要）；缺省用应用的 DB_PATH 解析",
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

    skipped: dict[str, int] = {}
    use_cases = args.source in ("cases", "both")
    use_observations = args.source in ("observations", "both")

    library = CaseLibrary()
    if use_cases:
        cases_dirs: list[Path] = (
            [Path(item) for item in args.cases_dir]
            if args.cases_dir
            else default_cases_dirs()
        )
        library = load_cases(cases_dirs, features=("classify",))
        report_case_library(library, scope="筛选训练用例扫描")
    observations: list[dict[str, Any]] = []
    observation_files: list[dict[str, Any]] = []
    if use_observations:
        observations_dirs: list[Path] = (
            [Path(item) for item in args.observations_dir]
            if args.observations_dir
            else [default_training_dir()]
        )
        observations, observation_files, obs_stats = load_observations(
            observations_dirs
        )
        print(
            f"观察落盘扫描：观察 {len(observations)} 条"
            f"（文件 {obs_stats['files']} 个，行 {obs_stats['lines']} 行，"
            f"坏行 {obs_stats['invalid']} 条，不可读文件 {obs_stats['unreadable_files']} 个，"
            f"缺指纹 {obs_stats['missing_fingerprint']} 条，"
            f"不安全指纹 {obs_stats['unsafe_fingerprint']} 条）"
        )
        if obs_stats["invalid"]:
            skipped["invalid_observation"] = obs_stats["invalid"]
        if obs_stats["unreadable_files"]:
            skipped["unreadable_observation_files"] = obs_stats["unreadable_files"]
        # 指纹校验在 load 阶段完成（早于 dry-run 的 join 延迟）：计数照常进
        # 摘要与 manifest，两种坏指纹都不进入后续训练记录
        if obs_stats["missing_fingerprint"]:
            skipped["missing_fingerprint"] = obs_stats["missing_fingerprint"]
        if obs_stats["unsafe_fingerprint"]:
            skipped["unsafe_fingerprint"] = obs_stats["unsafe_fingerprint"]

    if not library.total and not observations:
        print(
            "未扫描到任何 classify 用例或观察记录——请核对 --cases-dir /"
            " --observations-dir（空集导出按错误退出，不写空文件）"
        )
        return 2

    pending_observations = len(observations)
    if args.dry_run and observations:
        # dry-run 不打开原文库：WAL 库的只读连接在辅助文件缺失时仍可能在库
        # 目录创建 -wal/-shm，与「不写任何文件」的承诺冲突
        print(
            f"dry-run：跳过原文库 join，{pending_observations} 条观察记录的正文"
            "未展开（正式导出会逐条只读 join raw_messages）"
        )
        observations = []

    reader = RawMessageReader(_database_path(args.db_path))
    # dry-run 承诺「不写任何文件」：假名化注册表是持久化写（新身份会建/改
    # mapping.json 与锁文件），干跑时换成不落盘的文本掩码实现，计数语义不变
    sanitizer = TrainingSanitizer(pseudonymize_names=not args.dry_run)
    try:
        records, counts, trusted = asyncio.run(
            build_records(
                library=library,
                observations=observations,
                reader=reader,
                sanitizer=sanitizer,
                skipped=skipped,
            )
        )
    except (TrainingExportError, PseudonymError) as error:
        print(f"导出失败：{error}")
        return 2
    finally:
        reader.close()

    print(f"计划导出 {len(records)} 条筛选训练记录 → {output}")
    print(
        f"  按来源：cases {counts['cases']} 条、observations {counts['observations']} 条"
    )
    if skipped:
        print("  跳过/缺失：" + "、".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    if not records:
        if args.dry_run and pending_observations:
            print(
                f"dry-run：另有 {pending_observations} 条观察候选记录未展开"
                "（未打开原文库做 join）"
            )
            return 0
        print("没有任何可导出的记录（全部用例被跳过），不写文件")
        return 2
    if args.dry_run:
        return 0
    try:
        # 可信标识白名单来自写入侧 builder 独立返回的已核验值（不由记录
        # provenance 反推）；正文与外来文本里的 hex 串不在白名单内，照常扫描
        assert_no_pii(records, trusted=trusted)
        manifest = build_manifest(
            task="filter",
            output=output,
            records=len(records),
            counts=counts,
            fingerprints=sorted(trusted.batch_fingerprints),
            prompt_template_id=PROMPT_TEMPLATE_ID,
            skipped=skipped,
            uncertain=int(skipped.get("uncertain", 0))
            + int(skipped.get("error", 0)),
            files=library.files,
            bad_files=library.bad_files,
            case_errors=library.case_errors,
            extra={
                "filter_record_schema": FILTER_RECORD_SCHEMA_VERSION,
                "missing_key": int(skipped.get("missing_key", 0)),
                "missing_quote": int(skipped.get("missing_quote", 0)),
                "observation_files": observation_files,
            },
        )
        _data_written, manifest_written = write_export_pair(
            output, records, manifest
        )
    except TrainingExportError as error:
        print(f"导出失败：{error}")
        return 2
    print(f"已写入 {len(records)} 条 → {output}")
    print(f"manifest → {manifest_written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
