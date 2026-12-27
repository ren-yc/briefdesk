"""把 classify 用例与观察记录导出为 filter-record-v2 canonical JSONL（含上下文、连发与切片模式）。

筛选判定器（「筛选」阶段：一条消息该不该入简报）的训练数据由导出器只产出
**canonical 数据**，不渲染 prompt：判定器的 prompt 契约由生产筛选模块定义，
在导出脚本里另抄一份模板只会立刻与生产漂移。因此每条记录带
`"schema": "filter-record-v2"` 与固定结构，manifest 的 `prompt_template_id`
标注 `pending.stage4`——训练侧据此知道 prompt 尚未绑定。

记录结构：

    {"schema": "filter-record-v2", "task": "filter",
     "input": {"content", "sender_name", "group_name", "source", "timestamp",
               "context", "burst_count", "is_burst", "mode"},
     "label": {"include", "category", "key", "quote"},
     "provenance": {"case_id", "origin", "source_kind", "batch_fingerprint", "feature",
                    "session_keys", "session_clusters", "session_cluster", "evidence_keys",
                    "incomplete_evidence"}}

有父血缘时 `provenance` 另含 `parent_case_ids` 或 `parent_fingerprints`。

两类来源：

- classify 用例文件（`--source cases|both`）：拒绝待审候选及 `manual` 验收用例；
  `expected` 里的 index 标 `include=true`（category 取期望），未列出的消息仅在
  `cards` / `synthetic` 用例中标 `include=false`；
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
正确标签走观察落盘通道。同批同例的 recorder 消息和成功观察共享实体替换表，
不互相追加正文。`both` 模式按批次指纹、用例 ID 与 `(source, msg_id)` 识别
重叠，优先保留 join 成功的观察及双方证据，观察不可用时保留用例记录；
同批 exclude 只走观察通道。
观察文件的路径与 sha256 也写进 manifest（只导出观察时 `source_files` 为空，
没有这份摘要就无从追溯输入）。观察文件与训练记录都只按 LF 拆行：正文里的
U+2028/U+2029/U+0085 不是记录分隔符，按 `splitlines()` 拆会把完整记录切成
坏行。`--dry-run` 不写输出、不写假名化注册表，也不打开原文库：观察记录的
join 推迟到正式导出，避免 WAL 库的只读连接在库目录创建 `-wal`/`-shm`
辅助文件。`--out` 指向本次读入的用例/观察文件或 join 的原文库时拒绝写出：
否则训练记录会覆盖源数据，下一次导出把训练记录当坏观察/坏用例。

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

# 源码直跑引导：`python scripts/export_filter_training.py` 时 sys.path[0] 是
# scripts/，仓库根既提供 `scripts` 包、也决定导入哪一份 `briefdesk`（editable
# 安装可能指向别的工作树）。路径已在搜索路径时不重复插入，包内导入不受影响。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, "") and str(_REPO_ROOT) not in sys.path:
    # 仅源码直跑时引导；作为 scripts.* 包导入时不改搜索路径（不污染库内导入）
    sys.path.insert(0, str(_REPO_ROOT))

from briefdesk.plugins.benchmark.schema import (
    ClassifyCase,
    compute_session_cluster,
    compute_session_key,
    extract_case_evidence,
    safe_prefixed_hash,
)
from briefdesk.plugins.benchmark.store import classify_case_identity, stable_case_id
from briefdesk.pseudonym import PseudonymError
from scripts.export_training_common import (
    FILTER_RECORD_SCHEMA_VERSION,
    TRAINING_EVIDENCE_HELP,
    CaseLibrary,
    CaseSanitizeContext,
    TrainingExportError,
    TrainingSanitizer,
    TrustedIdentifiers,
    assert_no_pii,
    build_manifest,
    configure_stdio,
    count_classify_validation_errors,
    default_cases_dirs,
    default_training_dir,
    derived_case_id_is_safe,
    fingerprint_is_safe,
    load_cases,
    manual_case_id_is_safe,
    provenance_validation_reason,
    report_case_library,
    resolve_output_path,
    scrub_text_with_context,
    sha256_bytes,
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


@dataclass
class _JoinedObservation:
    """已通过 join 和成员校验的一条观察。仅自身成员和显式上下文可用于正文。"""

    identity: tuple[str, str, str]
    fingerprint: str
    observation: dict[str, Any]
    raw: dict[str, Any]
    context_rows: list[dict[str, Any]]
    burst_member_rows: list[dict[str, Any]]
    trusted: TrustedIdentifiers
    incomplete: bool


@dataclass
class _ObservationGroup:
    """同批同例只准备一次替换表；证据则按源消息逐条匹配。"""

    members: dict[tuple[str, str], _JoinedObservation] = field(default_factory=dict)
    context: CaseSanitizeContext | None = None

    async def prepare_context(
        self, sanitizer: TrainingSanitizer, case_messages: list[dict[str, Any]]
    ) -> CaseSanitizeContext:
        if self.context is None:
            entities = list(case_messages)
            for row in self.members.values():
                entities.extend(row.context_rows)
                entities.extend(row.burst_member_rows)
            self.context = await sanitizer.prepare_case_context(entities)
        return self.context


def _provenance(
    *,
    case_id: str,
    origin: str,
    batch_fingerprint: str,
    feature: str = "classify",
    source_kind: str = "unknown",
    trusted: TrustedIdentifiers,
    incomplete_evidence: bool,
) -> dict[str, Any]:
    s_clusters = sorted(trusted.session_clusters)
    out: dict[str, Any] = {
        "case_id": case_id,
        "origin": origin,
        "source_kind": source_kind,
        "batch_fingerprint": batch_fingerprint,
        "feature": feature,
        "session_keys": sorted(trusted.session_keys),
        "session_clusters": s_clusters,
        "session_cluster": s_clusters[0] if s_clusters else "",
        "evidence_keys": sorted(trusted.evidence_keys),
        "incomplete_evidence": incomplete_evidence,
    }
    if trusted.parent_case_ids:
        out["parent_case_ids"] = sorted(trusted.parent_case_ids)
    if trusted.parent_fingerprints:
        out["parent_fingerprints"] = sorted(trusted.parent_fingerprints)
    return out


def _label(
    *,
    include: bool,
    category: str,
    key: str,
    quote: str,
    case_ctx: CaseSanitizeContext | None = None,
) -> dict[str, Any]:
    """规范标签四字段；文本字段同过脱敏，防止 AI 摘录里夹带 PII。"""
    return {
        "include": include,
        "category": scrub_text_with_context(category, case_ctx) if include else "",
        "key": scrub_text_with_context(key, case_ctx),
        "quote": scrub_text_with_context(quote, case_ctx),
    }


def _record(
    *,
    input_fields: dict[str, Any],
    label: dict[str, Any],
    provenance: dict[str, Any],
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
    *,
    _groups: dict[tuple[str, str], _ObservationGroup] | None = None,
) -> tuple[list[dict[str, Any]], TrustedIdentifiers, list[tuple[str, str, str]]]:
    """classify 用例 → 规范记录 + 可信白名单（expected index 即 include 真值）。

    标识校验（保留原值、不转换）：case id 必须与按批内消息 id 集重算的
    `store.stable_case_id` 逐字节一致（派生形状）或属于受控手写 id 形状，
    否则整例跳过并计 `case_id_mismatch`/`unsafe_case_id`；批次指纹必须通过
    「16 位小写 hex + 无长数字段」闸门，否则整例跳过计 `unsafe_fingerprint`。
    指纹取 `item.batch_fingerprint`（用例自带戳记优先，缺失时回退加载器按
    来源文件派生的稳定值）：包内示例/手写用例没有戳记，直读原始字段会把
    它们全部计成 `unsafe_fingerprint` 并让命令返回 2；非空但不安全的显式
    指纹仍原样进闸门被拒绝。
    第三态纪律按来源区分：cards/synthetic 用例 expected 之外的 index 是数据集
    语义里的「非入选」；recorder 用例的 expected 只收 include，非 expected
    条目可能是 exclude 或 uncertain/error，一律跳过并计数（正确标签走观察
    落盘通道）。

    在字典化期望之前重新校验可变模型：重复下标会覆盖先前标签，越界会把
    正例变成负例，布尔值和浮点数还可能误匹配整数键。任何非法期望整例拒绝。
    回归：`tests/test_export_filter_training.py` 的
    `test_unstamped_case_uses_loader_derived_fingerprint` 与
    `test_duplicate_expected_index_rejected_and_counted`。

    第三个返回值是与记录逐条对齐的来源身份 `(case_id, source, msg_id)`。
    混合导出时先向同批同例的已关联观察传递证据，再仅为未覆盖的消息生成记录。
    """
    records: list[dict[str, Any]] = []
    identities: list[tuple[str, str, str]] = []
    trusted = TrustedIdentifiers()
    for key, count in library.skipped.items():
        skipped[key] = skipped.get(key, 0) + count
    for item in library.for_feature("classify"):
        try:
            case = ClassifyCase.model_validate(item.case)
        except ValidationError as error:
            count_classify_validation_errors(error, skipped)
            continue
        if case.origin == "manual":
            # 黄金验收集（origin=manual）永不入训：硬拒并显式计数，无绕过开关
            skipped["acceptance_case_forbidden"] = (
                skipped.get("acceptance_case_forbidden", 0) + 1
            )
            continue
        if reason := provenance_validation_reason(case):
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        raw_case_dict = case.model_dump(exclude_none=True)
        expected_id = stable_case_id(
            "classify",
            classify_case_identity(
                raw_case_dict.get("messages") or [],
                raw_case_dict.get("context") or [],
            ),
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
        fingerprint = item.batch_fingerprint
        if not fingerprint_is_safe(fingerprint):
            skipped["unsafe_fingerprint"] = (
                skipped.get("unsafe_fingerprint", 0) + 1
            )
            continue
        expected = {entry.index: entry for entry in case.expected}
        evidence = extract_case_evidence("classify", case)
        case_trusted = TrustedIdentifiers().with_case_id(case.id).with_fingerprint(fingerprint)
        case_trusted = case_trusted.with_provenance_evidence(
            session_keys=evidence.session_keys,
            session_clusters=evidence.session_clusters,
            evidence_keys=evidence.message_keys,
            parent_case_ids=case.parent_case_ids,
            parent_fingerprints=case.parent_fingerprints,
        )
        incomplete = evidence.incomplete_evidence or not evidence.session_keys or not evidence.session_clusters
        group = _groups.get((fingerprint, case.id)) if _groups and case.origin == "recorder" else None
        all_case_msgs = [*raw_case_dict["context"], *raw_case_dict["messages"]]
        case_ctx = (
            await group.prepare_context(sanitizer, all_case_msgs)
            if group else await sanitizer.prepare_case_context(all_case_msgs)
        )
        sanitized_context: list[dict[str, Any]] = []
        for ctx_msg in case.context:
            sanitized_context.append(
                await sanitizer.canonical_input(
                    content=ctx_msg.content,
                    sender_name=ctx_msg.sender_name,
                    sender_id=ctx_msg.sender_id,
                    session_id=ctx_msg.session_id,
                    group_name=ctx_msg.group_name,
                    source=ctx_msg.source,
                    timestamp=ctx_msg.timestamp,
                    case_ctx=case_ctx,
                )
            )
        resolved_mode = case.resolved_mode()
        for index, msg in enumerate(case.messages):
            expected_entry = expected.get(index)
            include = expected_entry is not None
            joined = group.members.get((msg.source, msg.msg_id)) if group else None
            if joined is not None:
                # 双方可各自带有独占成员、日桶或父血缘；一侧证据残缺不能被另一侧补成完整。
                joined.trusted = joined.trusted.merge(case_trusted)
                joined.incomplete = joined.incomplete or incomplete
            if not include and case.origin == "recorder":
                # 第三态不可从 recorder 用例文件区分：不入训、不猜负标签
                skipped["unconfirmed_recorder_outcome"] = (
                    skipped.get("unconfirmed_recorder_outcome", 0) + 1
                )
                continue
            if joined is not None:
                skipped["overlapped_by_observation"] = skipped.get("overlapped_by_observation", 0) + 1
                continue
            input_fields = await sanitizer.canonical_input(
                content=msg.content,
                sender_name=msg.sender_name,
                sender_id=msg.sender_id,
                session_id=msg.session_id,
                group_name=msg.group_name,
                source=msg.source,
                timestamp=msg.timestamp,
                case_ctx=case_ctx,
            )
            burst_ids = msg.burst_msg_ids or msg.member_msg_ids
            burst_count = max(1, len(burst_ids)) if (msg.is_burst or len(burst_ids) >= 2) else 1
            input_fields["context"] = list(sanitized_context)
            input_fields["burst_count"] = burst_count
            input_fields["is_burst"] = bool(msg.is_burst or burst_count >= 2)
            input_fields["mode"] = resolved_mode
            label = _label(
                include=include,
                category=expected_entry.category if expected_entry else "",
                key="",
                quote="",
                case_ctx=case_ctx,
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
                        source_kind=case.source_kind,
                        trusted=case_trusted,
                        incomplete_evidence=incomplete,
                    ),
                )
            )
            identities.append((case.id, msg.source, msg.msg_id))
            trusted = trusted.merge(case_trusted)
    return records, trusted, identities


def load_observations(
    observations_dirs: list[Path],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """读取观察落盘文件（`classify_observations-YYYYMMDD.jsonl`）。

    返回 (观察记录, 来源文件摘要, 读取统计)。坏行/缺必填字段的行跳过并计数；
    文件不可读（含非 UTF-8 解码失败）也计数后继续——一个坏文件不该让整批
    数据失明，但计数必须可见。指纹校验放在这里（早于 dry-run 的 join 延迟）：
    类型必须 str、strip 后非空，形状必须是 16 位小写 hex——空白计入
    `missing_fingerprint`、形状不符/含长数字段计入 `unsafe_fingerprint`，
    两者都不进后续 join 与训练记录。

    来源文件摘要（路径 + sha256 + 行数）进 manifest：只导出观察时
    `source_files` 为空，没有这份摘要就无从追溯训练数据来自哪几个文件。

    两层「一次读取」纪律：
    - 每个文件只读一次字节，解码、拆行与 `sha256` 都取自同一份字节——否则
      recorder 在读完与算摘要之间追加一行，会出现「计数一行、摘要两行」的
      来源错配；
    - 只按 LF 拆行（不用 `str.splitlines()`）：JSON 字符串里的 U+2028/U+2029/
      U+0085 不是记录分隔符，按它们拆开会把一条完整记录切成坏行，该观察被
      丢弃后同源评测用例可能重新进入对照分母。
    回归：`tests/test_export_filter_training.py` 的
    `test_observation_source_digest_uses_single_read`、
    `test_observation_with_u2028_kept_as_one_record` 与
    `test_undecodable_observation_file_counted_and_skipped`。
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
                raw_bytes = path.read_bytes()
                text = raw_bytes.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                # 解码失败按「不可读」计数后继续：单个半截文件不该让整批失明
                stats["unreadable_files"] += 1
                continue
            file_lines = 0
            file_valid = 0
            file_invalid = 0
            for line in text.split("\n"):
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
                if reason := _observation_source_reason(raw):
                    stats[reason] = stats.get(reason, 0) + 1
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
                    # 摘要与本次解码/计数共用同一份字节（不二次读盘）
                    "sha256": sha256_bytes(raw_bytes),
                    "lines": file_lines,
                    "valid": file_valid,
                    "invalid": file_invalid,
                }
            )
    return observations, files, stats


def _observation_source_reason(observation: dict[str, Any]) -> str | None:
    """原生无来源观察兼容 recorder/real；显式矛盾来源在 join/去重前拒绝。"""
    if observation.get("origin") == "manual":
        return "acceptance_case_forbidden"
    if "origin" in observation and observation["origin"] != "recorder":
        return "invalid_observation_source"
    if "source_kind" in observation and observation["source_kind"] != "real":
        return "invalid_observation_source"
    return None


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
        self._tables: set[str] | None = None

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

    def _has_table(self, name: str) -> bool:
        conn = self._connect()
        if self._tables is None:
            try:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            except sqlite3.Error as error:
                raise ObservationJoinError(
                    f"原文库元信息查询失败（{self._db_path}）：{error}"
                ) from error
            self._tables = {str(r[0]) for r in rows}
        return name in self._tables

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
        content = row[0] or ""
        if self._has_table("enriched_messages"):
            try:
                enriched = conn.execute(
                    "SELECT content FROM enriched_messages WHERE source = ? AND msg_id = ?",
                    (source, msg_id),
                ).fetchone()
            except sqlite3.Error as error:
                raise ObservationJoinError(
                    f"富化正文档案查询失败（{self._db_path}）：{error}"
                ) from error
            if enriched is not None and enriched[0]:
                content = str(enriched[0])
        return {
            "content": content,
            "sender_name": row[1] or "",
            "sender_id": row[2] or "",
            "session_id": row[3] or "",
            "group_name": row[4] or "",
            "timestamp": int(row[5] or 0),
        }

    def is_multi_member_burst(self, source: str, msg_id: str) -> bool:
        """核查 (source, msg_id) 在 burst_members 中是否隶属多成员聚合单元。"""
        if not self._has_table("burst_members"):
            return False
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM burst_members b1 "
                "JOIN burst_members b2 ON b1.source = b2.source AND b1.burst_id = b2.burst_id "
                "WHERE b1.source = ? AND b1.msg_id = ?",
                (source, msg_id),
            ).fetchone()
        except sqlite3.Error as error:
            raise ObservationJoinError(
                f"聚合关系查询失败（{self._db_path}）：{error}"
            ) from error
        return bool(row and int(row[0] or 0) > 1)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._tables = None


async def build_observation_records(
    observations: list[dict[str, Any]],
    reader: RawMessageReader,
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], TrustedIdentifiers, list[tuple[str, str, str]]]:
    """观察落盘记录 → 规范记录 + 可信白名单；无法核验则跳过计数。

    **保留原值、不转换**：观察来源无法重算，case id 必须匹配派生形状
    （`^case-[0-9a-f]{16}$` 且无长数字段），否则整条跳过计
    `unsafe_observation_id`；指纹已在 `load_observations`/这里通过严格闸门，
    不过则计 `unsafe_fingerprint`。id/指纹与来源观察文件逐字节相同，评测侧
    `--training-fingerprints/--training-ids` 才能正确剔除同源样本。
    uncertain/error 不入训；join 缺失计 `missing_content`。

    第三个返回值是与记录逐条对齐的来源身份 `(case_id, source, msg_id)`：
    只有 join 成功的观察才写入它。
    回归：`tests/test_export_filter_training.py` 的
    `test_source_both_prefers_joined_observation_over_case_record`。
    """
    joined, groups = _join_observations(observations, reader, skipped)
    return await _render_observations(joined, groups, sanitizer, skipped)


def _join_observations(
    observations: list[dict[str, Any]], reader: RawMessageReader, skipped: dict[str, int]
) -> tuple[list[_JoinedObservation], dict[tuple[str, str], _ObservationGroup]]:
    """只将成功关联的观察纳入实体组；独立的有序列表保持跨组的输入顺序。"""
    joined: list[_JoinedObservation] = []
    groups: dict[tuple[str, str], _ObservationGroup] = {}
    seen_keys: set[tuple[str, str, str]] = set()
    for observation in observations:
        if reason := _observation_source_reason(observation):
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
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
        raw: dict[str, Any] | None
        burst_member_ids: list[str] = [msg_id]
        if "burst_msg_ids" in observation:
            # 按键存在性严格分流：显式带 burst_msg_ids（含空列表等坏形态）绝不降级单条路径
            raw_burst = observation["burst_msg_ids"]
            if (
                not isinstance(raw_burst, list)
                or len(raw_burst) < 2
                or any(
                    not isinstance(mid, str) or not mid or mid != mid.strip()
                    for mid in raw_burst
                )
                or len(set(raw_burst)) != len(raw_burst)
                or raw_burst[0] != msg_id
            ):
                skipped["invalid_burst_members"] = (
                    skipped.get("invalid_burst_members", 0) + 1
                )
                continue
            member_rows: list[dict[str, Any]] = []
            missing_member = False
            for mid in raw_burst:
                mraw = reader.lookup(source, mid)
                if mraw is None:
                    missing_member = True
                    break
                member_rows.append(mraw)
            if missing_member:
                skipped["missing_content"] = skipped.get("missing_content", 0) + 1
                continue
            head_raw = member_rows[0]
            head_session = str(head_raw.get("session_id") or "")
            head_group = str(head_raw.get("group_name") or "").strip()
            head_ts = head_raw.get("timestamp")
            valid_ts = (
                isinstance(head_ts, int)
                and not isinstance(head_ts, bool)
                and head_ts > 0
            )
            if (
                not head_session
                or not head_group
                or not valid_ts
                or any(str(m.get("session_id") or "") != head_session for m in member_rows)
                or not (
                    str(head_raw.get("sender_name") or "").strip()
                    or str(head_raw.get("sender_id") or "").strip()
                )
                or any(not str(m.get("content") or "") for m in member_rows)
            ):
                skipped["invalid_burst_members"] = (
                    skipped.get("invalid_burst_members", 0) + 1
                )
                continue
            raw = {
                **head_raw,
                "content": "\n".join(str(m["content"]) for m in member_rows),
            }
            burst_member_rows = [{**m, "source": source} for m in member_rows]
            burst_member_ids = list(raw_burst)
        else:
            if reader.is_multi_member_burst(source, msg_id):
                # 历史/残缺多成员观察缺少 burst_msg_ids：拒绝按单条头消息错配导出
                skipped["incomplete_burst_observation"] = (
                    skipped.get("incomplete_burst_observation", 0) + 1
                )
                continue
            raw = reader.lookup(source, msg_id)
            if raw is None:
                # join 缺失可能是原文已删/换库：只计数，不拿观察里的残缺字段凑一条
                skipped["missing_content"] = skipped.get("missing_content", 0) + 1
                continue
            burst_member_rows = [{**raw, "source": source}]

        context_rows: list[dict[str, Any]] = []
        context_ids: list[str] = []
        if "context_msg_ids" in observation:
            raw_ctx = observation["context_msg_ids"]
            if (
                not isinstance(raw_ctx, list)
                or not raw_ctx
                or any(
                    not isinstance(cid, str) or not cid or cid != cid.strip()
                    for cid in raw_ctx
                )
                or len(set(raw_ctx)) != len(raw_ctx)
                or bool(set(raw_ctx) & set(burst_member_ids))
            ):
                skipped["invalid_context_members"] = (
                    skipped.get("invalid_context_members", 0) + 1
                )
                continue
            ctx_missing = False
            ctx_invalid = False
            raw_session = str(raw.get("session_id") or "").strip()
            for cid in raw_ctx:
                craw = reader.lookup(source, cid)
                if craw is None:
                    ctx_missing = True
                    break
                if (
                    not raw_session
                    or str(craw.get("session_id") or "").strip() != raw_session
                ):
                    ctx_invalid = True
                    break
                context_rows.append({**craw, "source": source})
            if ctx_missing:
                skipped["missing_context_content"] = (
                    skipped.get("missing_context_content", 0) + 1
                )
                continue
            if ctx_invalid:
                skipped["invalid_context_members"] = (
                    skipped.get("invalid_context_members", 0) + 1
                )
                continue
            context_rows.sort(key=lambda r: int(r.get("timestamp") or 0))
            context_ids = list(raw_ctx)

        # 仅在成员与基础元数据校验全部通过后才占去重键，防止前序坏记录挡掉同键合法观察
        seen_keys.add(dedupe_key)
        obs_s_keys: set[str] = set()
        obs_s_clusters: set[str] = set()
        incomplete = False
        for row_item in (*context_rows, *burst_member_rows):
            rsid = str(row_item.get("session_id") or "")
            rts = int(row_item.get("timestamp") or 0)
            if not rsid or rts <= 0:
                incomplete = True
            if rsid:
                sk = compute_session_key(source, rsid)
                if sk:
                    obs_s_keys.add(sk)
                if rts > 0:
                    sc = compute_session_cluster(source, rsid, rts)
                    if sc:
                        obs_s_clusters.add(sc)
        obs_trusted = TrustedIdentifiers().with_case_id(claimed_case_id).with_fingerprint(batch_fingerprint)
        obs_trusted = obs_trusted.with_provenance_evidence(
            session_keys=obs_s_keys,
            session_clusters=obs_s_clusters,
            evidence_keys=(
                safe_prefixed_hash("mid-", f"{source}|{mid}", hex_len=16)
                for mid in (*burst_member_ids, *context_ids) if mid
            ),
        )
        row = _JoinedObservation(
            identity=(claimed_case_id, source, msg_id), fingerprint=batch_fingerprint,
            observation=observation, raw=raw, context_rows=context_rows,
            burst_member_rows=burst_member_rows, trusted=obs_trusted,
            incomplete=incomplete or not obs_s_keys or not obs_s_clusters,
        )
        joined.append(row)
        group = groups.setdefault((batch_fingerprint, claimed_case_id), _ObservationGroup())
        group.members[source, msg_id] = row
    return joined, groups


async def _render_observations(
    joined: list[_JoinedObservation],
    groups: dict[tuple[str, str], _ObservationGroup],
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], TrustedIdentifiers, list[tuple[str, str, str]]]:
    records: list[dict[str, Any]] = []
    identities: list[tuple[str, str, str]] = []
    trusted = TrustedIdentifiers()
    for row in joined:
        claimed_case_id, source, _ = row.identity
        observation = row.observation
        raw = row.raw
        group = groups[row.fingerprint, claimed_case_id]
        case_ctx = await group.prepare_context(sanitizer, [])
        sanitized_context: list[dict[str, Any]] = []
        for craw in row.context_rows:
            sanitized_context.append(
                await sanitizer.canonical_input(
                    content=craw["content"],
                    sender_name=craw["sender_name"],
                    sender_id=craw["sender_id"],
                    session_id=craw["session_id"],
                    group_name=craw["group_name"],
                    source=source,
                    timestamp=craw["timestamp"],
                    case_ctx=case_ctx,
                )
            )
        input_fields = await sanitizer.canonical_input(
            content=raw["content"],
            sender_name=raw["sender_name"],
            sender_id=raw["sender_id"],
            session_id=raw["session_id"],
            group_name=raw["group_name"],
            source=source,
            timestamp=raw["timestamp"],
            case_ctx=case_ctx,
        )
        include = observation["outcome"] == "include"
        burst_count = len(row.burst_member_rows)
        input_fields["context"] = sanitized_context
        input_fields["burst_count"] = burst_count
        input_fields["is_burst"] = burst_count >= 2
        if burst_count >= 2:
            obs_mode = "burst"
        elif sanitized_context:
            obs_mode = "ctx_rescue" if include else "ctx_distractor"
        else:
            obs_mode = "standalone"
        input_fields["mode"] = obs_mode
        label = _label(
            include=include,
            category=str(observation.get("category") or ""),
            key=str(observation.get("key") or ""),
            quote=str(observation.get("quote") or ""),
            case_ctx=case_ctx,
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
                    batch_fingerprint=row.fingerprint,
                    source_kind="real",
                    trusted=row.trusted,
                    incomplete_evidence=row.incomplete,
                ),
            )
        )
        identities.append(row.identity)
        trusted = trusted.merge(row.trusted)
    return records, trusted, identities


async def build_records(
    *,
    library: CaseLibrary,
    observations: list[dict[str, Any]],
    reader: RawMessageReader,
    sanitizer: TrainingSanitizer,
    skipped: dict[str, int],
) -> tuple[list[dict[str, Any]], dict[str, int], TrustedIdentifiers]:
    """构造全部规范记录；返回 (记录, 按来源条数, 写入侧可信白名单)。

    先关联观察，再与同批 recorder 用例共享脱敏上下文。覆盖发生在生成标签和
    登记白名单之前，只有最终输出行的已验证证据进入清单；关联失败时保留用例行。
    回归：`tests/test_export_filter_training.py` 的
    `test_source_both_prefers_joined_observation_over_case_record`。
    """
    joined, groups = _join_observations(observations, reader, skipped)
    case_records, case_trusted, _ = await build_case_records(library, sanitizer, skipped, _groups=groups)
    observation_records, observation_trusted, _ = await _render_observations(joined, groups, sanitizer, skipped)
    records = case_records + observation_records
    counts = {
        "cases": len(case_records),
        "observations": len(observation_records),
    }
    return records, counts, case_trusted.merge(observation_trusted)


def main(argv: list[str] | None = None) -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], epilog=TRAINING_EVIDENCE_HELP
    )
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
        for key in ("acceptance_case_forbidden", "invalid_observation_source"):
            if obs_stats.get(key):
                skipped[key] = skipped.get(key, 0) + obs_stats[key]

    if not library.total and not observations:
        rejected = dict(skipped)
        for key, count in library.skipped.items():
            rejected[key] = rejected.get(key, 0) + count
        if rejected:
            print("跳过/缺失：" + "、".join(f"{key} {count}" for key, count in sorted(rejected.items())))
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

    db_path = _database_path(args.db_path)
    reader = RawMessageReader(db_path)
    # 本次导出实际读入的输入：用例文件、观察落盘、join 的原文库。写盘前据此
    # 拒绝 --out 覆盖源数据（例如 --out 指向观察文件会把训练记录覆盖到观察
    # 落盘上，下一次导出再把训练记录当坏观察）。
    source_inputs: list[Path] = list(library.read_files)
    source_inputs.extend(Path(item["path"]) for item in observation_files)
    if use_observations:
        source_inputs.append(db_path)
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
                "evidence_version": 2,
                "incomplete_evidence_records": sum(bool(record["provenance"]["incomplete_evidence"]) for record in records),
                "filter_record_schema": FILTER_RECORD_SCHEMA_VERSION,
                "missing_key": int(skipped.get("missing_key", 0)),
                "missing_quote": int(skipped.get("missing_quote", 0)),
                "observation_files": observation_files,
                "case_ids": sorted(trusted.case_ids),
                "evidence_keys": sorted(trusted.evidence_keys),
                "session_keys": sorted(trusted.session_keys),
                "session_clusters": sorted(trusted.session_clusters),
                "parent_case_ids": sorted(trusted.parent_case_ids),
                "parent_fingerprints": sorted(trusted.parent_fingerprints),
            },
        )
        _data_written, manifest_written = write_export_pair(
            output, records, manifest, inputs=source_inputs
        )
    except TrainingExportError as error:
        print(f"导出失败：{error}")
        return 2
    print(f"已写入 {len(records)} 条 → {output}")
    print(f"manifest → {manifest_written}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
