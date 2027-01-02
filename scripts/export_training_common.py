"""训练数据导出共享单点 — 用例读取、脱敏、指纹互斥、manifest 与原子写。

本模块只被导出脚本（`export_judge_training` / `export_filter_training`）复用，
自身没有 CLI。把「怎么读用例、怎么脱敏、怎么写盘」收在一处的原因与失败模式：

- **脱敏单点**：训练数据会离开本机（送云训练），任何一处漏脱敏都是不可回收的
  泄漏。假名化（`briefdesk.pseudonym.Pseudonymizer`）与第一道掩码
  （`briefdesk.masking.mask_content`）各只有一个实现，导出侧只调用、不重写；
  密钥与无前缀高熵串在**原始文本**阶段按完整候选整体替换（先于掩码，避免串
  被数字规则切断后留下残片），写盘前再过一遍 PII 自检，命中即中止。自检对
  `provenance.case_id`/`batch_fingerprint` 的豁免白名单只由写入侧 builder 返回：
  保留原值 + 严格形状闸门 + 重算一致性校验，校验失败整例跳过并计数；外来文本
  里的 hex 冒充即使形状合法也进不了白名单。
- **元数据剔除**：canonical 消息的基础字段为正文、脱敏后发送者名与群名、
  来源和时间戳，各任务另加上下文或卡片等字段。`session_id` / `sender_id` / 原始 `msg_id` /
  `article_url` 一律不出现在导出记录里——它们本身就是可关联的身份信息。
- **顺序原子写**：数据 JSONL 与 manifest 各写临时文件，按「数据 → manifest」
  顺序替换，manifest 失败时回滚数据；manifest 带 `data_sha256` 供消费端强
  校验，回滚也失败时保留可恢复材料并在错误里给出路径。这不是跨文件事务，
  崩溃/并发下仍可能不一致，一致性由消费端校验数据摘要兜底。
- **防假绿**：扫不到用例 / 记录为空时脚本层按退出码 2 失败，由调用方显式报告，
  不把「什么都没导出」伪装成成功。

输出目录默认 `paths.user_data_dir()/training/`（用户数据目录，不入仓库、不进
wheel）；显式 `--out` 落在仓库工作区内会被拒绝（`.git` 祖先或源码树根）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from briefdesk import paths
from briefdesk.masking import (
    BANKCARD_PLACEHOLDER,
    EMAIL_PLACEHOLDER,
    ID_PLACEHOLDER,
    PHONE_PLACEHOLDER,
    TOKEN_PLACEHOLDER,
    clean_display_name,
    mask_content,
)
from briefdesk.plugins.benchmark import store as bench_store
from briefdesk.plugins.benchmark.schema import (  # noqa: F401 — 供脚本侧单点再导出
    FEATURES,
    BaseCase,
    CaseEvidence,
    compute_session_cluster,
    compute_session_key,
    extract_case_evidence,
    get_case_model,
    safe_prefixed_hash,
)
from briefdesk.pseudonym import (
    KIND_GROUP,
    KIND_PERSON,
    Pseudonymizer,
    group_identity_key,
    person_identity_key,
)

logger = logging.getLogger(__name__)

# manifest 结构版本：训练侧按它判断字段是否齐全（缺字段必须在 manifest 里显式
# 计数，不允许静默省略）。
MANIFEST_SCHEMA_VERSION = "training-export-manifest-v1"
# 脱敏策略独立于清单结构和证据版本。v2 在掩码与假名化上增加全例名称对齐、
# 单遍替换、歧义占位符与标识闸门；旧策略产物须重导，不能只改清单标记。
MASKING_POLICY_VERSION = "training-export-v2"
# 规范筛选记录结构版本（v2 增加只读上下文、连发与切片模式；v1 保留常量供兼容识别）。
FILTER_RECORD_V1_SCHEMA_VERSION = "filter-record-v1"
FILTER_RECORD_SCHEMA_VERSION = "filter-record-v2"
# 规范判官未渲染未截断种子结构版本。
JUDGE_CANONICAL_SCHEMA_VERSION = "judge-canonical-v1"
# 两个导出器都提供同一套互斥证据；单独的 ID 清单不能替代训练产物。
TRAINING_EVIDENCE_HELP = (
    "待审候选与 manual 验收用例不入训。跨任务全证据互斥请向 eval_denominators.py "
    "提供训练 JSONL 或 manifest；仅有 ID 或指纹清单时只能只读排查。"
)
# 训练数据默认落在用户数据目录下，不进仓库、不进 wheel。
TRAINING_SUBDIR = "training"

# 同名歧义人物/群在自由正文中的受控中性占位符（不猜测指向、绝不原样放行真实姓名）。
PERSON_PLACEHOLDER = "[PERSON]"
GROUP_PLACEHOLDER = "[GROUP]"

# 官方掩码占位符：PII 自检的允许清单。它们是脱敏的产物（不是真实形态），
# 再次命中「像 PII」才说明掩码之后又漏出了新形态。
MASK_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        EMAIL_PLACEHOLDER,
        ID_PLACEHOLDER,
        BANKCARD_PLACEHOLDER,
        PHONE_PLACEHOLDER,
        TOKEN_PLACEHOLDER,
        PERSON_PLACEHOLDER,
        GROUP_PLACEHOLDER,
    }
)

# 生产掩码（mask_content）未覆盖的密钥形态，导出侧补齐。与生产掩码同一处理
# 方式：整体替换成 [TOKEN]，不保留前缀可识别片段（前缀本身也是线索）。
# **必须先于 mask_content 在原始文本上做整 token 替换**：token 内部可能嵌
# 手机号/银行卡形态的数字段，先掩码会把 token 切断，后续正则再也认不出完整
# token，残片（`ghp_xxx[PHONE]yyy`）会被自检当成已脱敏文本放行。
_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key", re.compile(r"(?<![A-Za-z0-9])(AKIA[0-9A-Z]{16})(?![A-Za-z0-9])")),
    ("github-token", re.compile(r"(?<![A-Za-z0-9])(ghp_[A-Za-z0-9]{20,})")),
    ("slack-token", re.compile(r"(?<![A-Za-z0-9])(xox[baprs]-[A-Za-z0-9-]{10,})")),
    # 与 briefdesk.masking._MASK_RE 保持一致，不附加前置非字母数字断言，
    # 防止紧贴字母/中文前缀的密钥（如 `xsk-...`）绕过预掩并在后续昵称替换时被切碎。
    ("openai-style-key", re.compile(r"(sk-[A-Za-z0-9_-]{16,})")),
    (
        "jwt-token",
        re.compile(
            r"(eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+)"
        ),
    ),
)

# 已知密钥前缀：自检的兜底形态。完整 token 可能被掩码切断成
# `ghp_abc[PHONE]def`，此时上面的整 token 正则与高熵规则都匹配不到；只要最终
# 记录里还出现这些前缀，就说明有残片漏出（前缀本身也是线索），按命中中止。
_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:AKIA|ghp_|xox[baprs]-)|sk-(?=[^\s]{12,})|eyJ[A-Za-z0-9_-]*\["
)
_PLACEHOLDER_SPLIT_RE = re.compile(
    "("
    + "|".join(re.escape(p) for p in sorted(MASK_PLACEHOLDERS, key=len, reverse=True))
    + ")"
)

# 标识与指纹的严格形状闸门（**保留原值，不生成/转换任何新
# 值**）。训练记录里的 provenance 必须与来源评测用例文件逐字节相同，这样
# eval_denominators 的指纹/ID 互斥才能在合并批次与观察来源下成立。
#   - 指纹：`^[0-9a-f]{16}$` 且不含 11 位以上连续数字；
#   - 派生用例 id：`^case-[0-9a-f]{16}$` 且不含长数字段；
#   - 手写数据集 id：`^[A-Za-z][A-Za-z0-9._-]{0,63}$`（无空格、无 @、无长数字段）。
# 正规哈希偶发 11 位连续数字的概率极低，命中即视为冒充/不可信（合成号码补
# hex 的形态正是这条）；校验失败一律跳过整例并计数，绝不改写标识。
DERIVED_CASE_ID_RE = re.compile(r"case-[0-9a-f]{16}")
MANUAL_CASE_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")
FINGERPRINT_SHAPE_RE = re.compile(r"[0-9a-f]{16}")
EVIDENCE_KEY_RE = re.compile(r"mid-[0-9a-f]{16}")
SESSION_KEY_RE = re.compile(r"sess-[0-9a-f]{16}")
SESSION_CLUSTER_RE = re.compile(r"sc-[0-9a-f]{12}")
_LONG_DIGIT_RUN_RE = re.compile(r"[0-9]{11,}")


def fingerprint_is_safe(value: object) -> bool:
    """指纹闸门：16 位小写 hex 且不含 11 位以上连续数字。"""
    if not isinstance(value, str):
        return False
    if FINGERPRINT_SHAPE_RE.fullmatch(value) is None:
        return False
    return _LONG_DIGIT_RUN_RE.search(value) is None


def derived_case_id_is_safe(value: object) -> bool:
    """派生用例 id 闸门：`case-` + 16 位小写 hex 且不含长数字段。"""
    if not isinstance(value, str):
        return False
    if DERIVED_CASE_ID_RE.fullmatch(value) is None:
        return False
    return _LONG_DIGIT_RUN_RE.search(value) is None


def manual_case_id_is_safe(value: object) -> bool:
    """手写数据集 id 闸门：字母开头、≤64 位标识符字符、无长数字段且自身不触发 PII/密钥/高熵。

    安全不变量：任何通过本闸门的手写 id 必须满足 `_pii_kinds(value) == []` 且
    `not _is_high_entropy(value)`（严格 fail-closed，与 `assert_no_pii` 单点同口径）。
    不使用针对 ≥32 字符随机串的启发式放行，从而从根源上杜绝任何分段 hex/base32/随机密钥
    经 `TrustedIdentifiers` 白名单绕过写盘前 PII 自检。
    """
    if not isinstance(value, str):
        return False
    if MANUAL_CASE_ID_RE.fullmatch(value) is None:
        return False
    if _LONG_DIGIT_RUN_RE.search(value) is not None:
        return False
    if _is_high_entropy(value):
        return False
    return not _pii_kinds(value)


def evidence_key_is_safe(value: object) -> bool:
    """消息证据哈希闸门：`mid-` + 16 位小写 hex 且无 11 位连续数字。"""
    if not isinstance(value, str):
        return False
    if EVIDENCE_KEY_RE.fullmatch(value) is None:
        return False
    return _LONG_DIGIT_RUN_RE.search(value) is None


def session_key_is_safe(value: object) -> bool:
    """会话级保守互斥键闸门：`sess-` + 16 位小写 hex 且无 11 位连续数字。"""
    if not isinstance(value, str):
        return False
    if SESSION_KEY_RE.fullmatch(value) is None:
        return False
    return _LONG_DIGIT_RUN_RE.search(value) is None


def session_cluster_is_safe(value: object) -> bool:
    """日桶会话簇闸门：`sc-` + 12 位小写 hex 且无 11 位连续数字。"""
    if not isinstance(value, str):
        return False
    if SESSION_CLUSTER_RE.fullmatch(value) is None:
        return False
    return _LONG_DIGIT_RUN_RE.search(value) is None


def safe_case_id_for_provenance(value: object) -> bool:
    """受控来源标识闸门：满足派生形状或合法手写形状。"""
    return derived_case_id_is_safe(value) or manual_case_id_is_safe(value)


def provenance_validation_reason(case: BaseCase) -> str | None:
    """显式溯源值必须通过形状与内容闸门，不合法时整例拒导而非仅取消豁免。"""
    if case.session_cluster and not session_cluster_is_safe(case.session_cluster):
        return "unsafe_session_cluster"
    if any(not safe_case_id_for_provenance(value) for value in case.parent_case_ids):
        return "unsafe_parent_case_id"
    if any(not fingerprint_is_safe(value) for value in case.parent_fingerprints):
        return "unsafe_parent_fingerprint"
    return None


# 无前缀高熵长串：token 形态的候选（含大小写、数字、少量 URL-safe 符号）。
# 是否替换由 `_is_high_entropy` 的长度 + 香农熵判定——纯小写随机串
# （base32/hex 密钥）同样命中；自然语言长串字符重复度高、熵低，很少误伤。
_HIGH_ENTROPY_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_+\-/=])[A-Za-z0-9_+\-/=]{32,}(?![A-Za-z0-9_+\-/=])"
)
_HIGH_ENTROPY_MIN_BITS = 3.5
# 被占位符切碎的无前缀高熵 token：把「连续 ASCII 片段 + 官方占位符」组成的
# 整链作为判定单位（如 `abc[PHONE]def[EMAIL]ghi`），拼接链内全部 ASCII 残片
# 后按长度 ≥20 且熵 ≥3.5 判定。链不跨空白/正文边界（ASCII 与占位符之外即
# 断链），单占位符与多占位符共用同一逻辑。
_SPLIT_MIN_TOTAL = 20
_OFFICIAL_PLACEHOLDER_PATTERN = r"\[(?:PHONE|EMAIL|ID|BANKCARD|TOKEN|PERSON|GROUP)\]"
_RESIDUE_CHAIN_RE = re.compile(
    rf"(?:[A-Za-z0-9_+\-/=]+|{_OFFICIAL_PLACEHOLDER_PATTERN})+"
)
_CHAIN_ASCII_RE = re.compile(r"[A-Za-z0-9_+\-/=]+")
_CHAIN_PLACEHOLDER_RE = re.compile(_OFFICIAL_PLACEHOLDER_PATTERN)

# 文档占位符形态（`<your-api-key>` 一类）：导出数据里出现说明正文夹带了这类
# 「看起来已脱敏」的写法，真实值可能被替换进去过、也可能就是文档原样；按
# fail-closed 当命中处理（`MASK_PLACEHOLDERS` 是允许清单，不在此列）。
_DOC_PLACEHOLDER_RE = re.compile(
    r"<[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+>"
)

# ── 异常 ──


class TrainingExportError(Exception):
    """导出失败基类：脚本入口据此返回退出码 2（可操作的失败，不静默跳过）。"""


class PIILeakError(TrainingExportError):
    """写盘前 PII 自检不通过：列出字段路径与命中类型，中止整批导出。"""


class OutputLocationError(TrainingExportError):
    """输出位置不可接受（如落在仓库工作区）。"""


class OutputWriteError(TrainingExportError):
    """原子写失败：旧文件保持不变，错误信息带路径。"""


class FingerprintLeakError(TrainingExportError):
    """训练批次指纹与评测批次指纹重叠：评测分母被同源数据污染。"""


# ── 通用小工具 ──


def configure_stdio() -> None:
    """入口把 stdout/stderr 重配为 UTF-8：非 ASCII 进度输出在 ANSI 控制台不崩。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):  # pragma: no cover — 流不支持重配
                pass


def utc_now_iso() -> str:
    """当前 UTC 时间（秒级 ISO 8601）：manifest 的 created_at。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def default_training_dir() -> Path:
    """训练数据默认目录（用户数据目录下；每次调用求值，跟随运行期覆盖）。"""
    return paths.user_data_dir() / TRAINING_SUBDIR


def default_cases_dirs() -> list[Path]:
    """用例目录缺省值：用户用例目录 + 包内只读示例目录（与其它工具同口径）。"""
    return [paths.benchmark_cases_dir(), bench_store.PACKAGE_CASES_DIR]


def _source_tree_root(module_file: Path | None = None) -> Path | None:
    """从模块文件位置发现源码树根（`<root>/scripts/<module>.py` → `<root>`）。

    判据以文件系统为准：根目录存在 `pyproject.toml` 才可能是源码树；wheel
    场景返回 None。`module_file` 只用于测试注入「假源码树位置」，默认是对
    本模块自身位置的真实发现——测试不得替换整个发现函数，否则真实发现路径
    永远不被覆盖。
    """
    file_path = Path(module_file) if module_file is not None else Path(__file__)
    root = file_path.resolve().parent.parent
    return root if (root / "pyproject.toml").is_file() else None


def ensure_outside_repo(
    path: Path, *, source_module: Path | None = None
) -> Path:
    """把输出路径规范化并拒绝仓库工作区；返回绝对化后的路径。

    两种判据都走：任一层祖先有 `.git`（正常 clone），或落在源码树根之下
    （解包后的 sdist 没有 `.git`）。源码树发现起点可注入（测试模拟真实目录
    结构，覆盖真实发现逻辑）。命中即报错——训练数据写进仓库工作区，下一次
    `git add .` 会把真实群聊内容带进提交。
    """
    resolved = Path(path).expanduser().resolve()
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            raise OutputLocationError(
                f"输出路径落在 git 工作区内，拒绝写入：{resolved}"
                "（训练数据必须写在仓库之外，避免被提交）"
            )
    root = _source_tree_root(source_module)
    if root is not None and (resolved == root or root in resolved.parents):
        raise OutputLocationError(
            f"输出路径落在源码树内，拒绝写入：{resolved}"
            "（训练数据必须写在仓库之外，避免被提交）"
        )
    return resolved


def resolve_output_path(
    out: str | os.PathLike[str] | None,
    default_name: str,
    *,
    source_module: Path | None = None,
) -> Path:
    """解析 `--out`：以 `.jsonl`/`.json` 结尾视为文件，其余视为目录。

    目录形态会拼上 `default_name`；缺省（None）落在用户数据目录的 `training/`。
    返回值已过仓库工作区校验；`source_module` 仅测试注入源码树发现起点。
    """
    if out is None:
        target = default_training_dir() / default_name
    else:
        candidate = Path(out).expanduser()
        if candidate.suffix.lower() in (".jsonl", ".json"):
            target = candidate
        else:
            target = candidate / default_name
    return ensure_outside_repo(target, source_module=source_module)


# ── 原子写 ──


def _replace_file(tmp_name: str, path: Path) -> None:
    """临时文件 → 目标；独立成函数便于测试注入替换失败（旧文件须保留）。"""
    os.replace(tmp_name, path)


def _write_temp_payload(path: Path, payload: bytes) -> str:
    """同目录临时文件写完并 fsync，返回临时文件名（调用方负责替换/清理）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:  # pragma: no cover — 清理失败不覆盖原始错误
            pass
        raise
    return tmp_name


def atomic_write_bytes(path: Path, payload: bytes) -> None:
    """同目录临时文件同步后原子替换；任何失败保留旧文件。

    目录先建：输出目录可能不存在。替换前失败时临时文件删除、目标不动；替换后
    才可能看到新文件——不存在「写了一半」的中间态。
    """
    tmp_name: str | None = None
    try:
        tmp_name = _write_temp_payload(path, payload)
        _replace_file(tmp_name, path)
        tmp_name = None
    except OSError as error:
        raise OutputWriteError(f"输出写入失败：{path}（{error}）") from error
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:  # pragma: no cover — 清理失败不覆盖原始错误
                pass


def jsonl_payload(rows: Iterable[Mapping[str, Any]]) -> bytes:
    """JSONL 字节（UTF-8 无 BOM，一行一条，`\\n` 结尾）。"""
    return "".join(
        json.dumps(dict(row), ensure_ascii=False) + "\n" for row in rows
    ).encode("utf-8")


def write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    """原子写 JSONL；调用方保证 rows 非空（空集应在写盘前按错误退出）。"""
    atomic_write_bytes(path, jsonl_payload(rows))


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写 JSON（manifest；`indent=2` 便于人工复核）。"""
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    atomic_write_bytes(path, text.encode("utf-8"))


def manifest_path(output: Path) -> Path:
    """manifest 路径：`<out>.manifest.json`（与输出文件同目录）。"""
    return output.with_name(output.name + ".manifest.json")


def _existing_bytes(path: Path) -> bytes | None:
    """读取既有输出文件内容；不存在返回 None，读失败按错误处理。"""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise OutputWriteError(
            f"既有输出文件不可读，拒绝成对覆盖：{path}（{error}）"
        ) from error


def _restore_bytes(path: Path, old_bytes: bytes | None) -> bool:
    """把文件回滚到 old_bytes（None = 删除）；成功返回 True、失败 False。"""
    try:
        if old_bytes is None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        else:
            tmp_name = _write_temp_payload(path, old_bytes)
            try:
                _replace_file(tmp_name, path)
            finally:
                try:
                    os.unlink(tmp_name)
                except OSError:  # pragma: no cover
                    pass
        return True
    except OSError:  # pragma: no cover — 回滚失败路径由调用方报状态
        return False


def _ensure_outputs_do_not_overlap_inputs(
    output: Path, manifest_file: Path, inputs: Iterable[Path]
) -> None:
    """输出目标与本次读入的输入文件重合时拒绝整批写出。

    为什么必须拒绝：导出脚本先读输入、再写输出。`--out` 指向本次扫描的用例
    文件或观察落盘文件时，路径检查只保证「在仓库外」，成对写仍会用训练记录
    原子替换掉原始数据；命令返回 0，但下一次导出已读不到原文件（源数据不可
    恢复）。失败模式：重复导出把上一轮训练记录当观察/用例加载，产出错误
    标签。独立的输出文件仍允许覆盖（幂等重导不变）。
    回归：`tests/test_export_training_common.py` 的
    `test_output_overlapping_input_rejected` 与
    `tests/test_export_judge_training.py` 的 `test_out_must_not_overwrite_source_case`、
    `tests/test_export_filter_training.py` 的
    `test_out_must_not_overwrite_observation_input`。
    """
    protected = {Path(item).resolve() for item in inputs}
    if not protected:
        return
    targets = {output.resolve(), manifest_file.resolve()}
    overlap = sorted(str(path) for path in targets & protected)
    if overlap:
        raise OutputLocationError(
            "输出目标与本次读入的输入文件重合，拒绝覆盖原始数据："
            + "、".join(overlap)
        )


def write_export_pair(
    output: Path,
    rows: Sequence[Mapping[str, Any]],
    manifest: Mapping[str, Any],
    *,
    inputs: Iterable[Path] = (),
) -> tuple[Path, Path]:
    """按「数据 → manifest」顺序提交数据 JSONL 与 manifest，并带数据摘要。

    两个文件各自原子替换，但**不是跨文件事务**：顺序提交仍可能被崩溃或并发
    打断。manifest 里写入 `data_sha256`（数据字节摘要），消费端读取训练数据
    前应校验它与数据文件摘要一致。manifest 替换失败时把数据回滚到旧内容
    （首次导出则删除）；连回滚也失败时保留新数据、旧 manifest 与**含新
    manifest 的临时文件**作为可恢复材料，错误信息给出该路径与状态。

    `inputs` 是本次导出实际读入的源文件（用例文件、观察落盘、join 的原文库）：
    暂存前先拒绝任一目标与它们重合，否则会用训练记录覆盖源数据（见
    `_ensure_outputs_do_not_overlap_inputs`）。
    """
    data_bytes = jsonl_payload(rows)
    stamped_manifest = dict(manifest)
    stamped_manifest["data_sha256"] = sha256_bytes(data_bytes)
    manifest_bytes = (
        json.dumps(stamped_manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    manifest_file = manifest_path(output)
    _ensure_outputs_do_not_overlap_inputs(output, manifest_file, inputs)
    old_data = _existing_bytes(output)
    data_tmp: str | None = None
    manifest_tmp: str | None = None
    keep_tmp: str | None = None
    try:
        try:
            data_tmp = _write_temp_payload(output, data_bytes)
            manifest_tmp = _write_temp_payload(manifest_file, manifest_bytes)
        except OSError as error:
            raise OutputWriteError(
                f"成对导出临时文件写入失败：{output}（{error}）"
            ) from error
        try:
            _replace_file(data_tmp, output)
        except OSError as error:
            raise OutputWriteError(
                f"数据文件写入失败（manifest 未动）：{output}（{error}）"
            ) from error
        data_tmp = None
        try:
            _replace_file(manifest_tmp, manifest_file)
        except OSError as error:
            kept = manifest_tmp
            manifest_tmp = None
            if _restore_bytes(output, old_data):
                # 回滚成功：失败现场（新 manifest 临时文件）已无价值，清理掉
                try:
                    os.unlink(kept)
                except OSError:  # pragma: no cover — 清理失败不影响状态判定
                    pass
                raise OutputWriteError(
                    "manifest 写入失败，数据文件已回滚到旧内容："
                    f"{manifest_file}（{error}）"
                ) from error
            keep_tmp = kept
            raise OutputWriteError(
                "manifest 写入失败且数据回滚失败："
                f"数据文件已更新为本次内容（{output}），旧 manifest 保持不变；"
                f"可恢复材料（新 manifest 临时文件）：{keep_tmp}（{error}）"
            ) from error
        manifest_tmp = None
        return output, manifest_file
    finally:
        for tmp in (data_tmp, manifest_tmp):
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:  # pragma: no cover
                    pass


# ── 脱敏单点 ──


def _shannon_entropy(text: str) -> float:
    """字符级香农熵（bit/字符）；空串返回 0。"""
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for char in text:
        counts[char] = counts.get(char, 0) + 1
    total = len(text)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _is_high_entropy(token: str) -> bool:
    """无前缀长串是否「像密钥」：长度够长且字符分布足够随机。

    判定只用长度与香农熵，不再要求「大小写 + 数字齐备」：lowercase 随机串
    （base32 密钥、随机 hex）可能一个数字/大写都没有，按字符类别硬性豁免会
    让它们原样进训练数据。自然语言里的连续 ASCII 长串（单词、拼音）字符重复
    度高、熵低，正常不会命中；即使误命中也只是替换成占位符，代价远小于漏放
    一条密钥。
    """
    if len(token) < 32:
        return False
    return _shannon_entropy(token) >= _HIGH_ENTROPY_MIN_BITS


def _high_entropy_replace(match: re.Match[str]) -> str:
    token = match.group(0)
    return TOKEN_PLACEHOLDER if _is_high_entropy(token) else token


def scrub_text(text: str | None) -> str:
    """导出侧脱敏：完整 token/高熵串整体替换 → 生产掩码 → 末次高熵兜底。

    顺序是**安全边界**：识别必须在原始文本上做完整候选匹配，命中即整段替换成
    `[TOKEN]`——无前缀高熵串/密钥串内部可能嵌手机号或银行卡形态的数字段，
    先过 `mask_content` 会把串切断（`abcdefghij[PHONE]klmnopqrstuvwxy`），
    后续规则与自检都认不出残片。因此：先补齐已知前缀 token，再整体替换高熵
    长串；然后才走生产 `mask_content`；最后再跑一次高熵兜底（防止掩码后出现
    新的可识别长串）。
    幂等：占位符不含触发规则的字符组合，二次调用不再变化。
    """
    value = text or ""
    for _name, pattern in _EXTRA_SECRET_PATTERNS:
        value = pattern.sub(TOKEN_PLACEHOLDER, value)
    value = _HIGH_ENTROPY_CANDIDATE_RE.sub(_high_entropy_replace, value)
    value = mask_content(value)
    return _HIGH_ENTROPY_CANDIDATE_RE.sub(_high_entropy_replace, value)


_UNKNOWN_DISPLAY_NAMES = frozenset({"", "未知"})


@dataclass(frozen=True)
class CaseSanitizeContext:
    """单条用例的共享脱敏上下文：同例实体对齐映射 + 正文受控名称替换表。"""

    # (source, session_id, clean_display_name) → 唯一无歧义 sender_id（仅单 ID 时对齐）
    aligned_sender_ids: Mapping[tuple[str, str, str], str] = field(default_factory=dict)
    # 正文受控名称替换对（按原文长度降序；无歧义替对应别名，同名歧义替 [PERSON]/[GROUP]）
    text_replacements: tuple[tuple[str, str], ...] = ()


def scrub_text_with_context(
    text: str | None, case_ctx: CaseSanitizeContext | None = None
) -> str:
    """先完整密钥/高熵整 token 替换 → 再受控姓名/群名替换 → 再生产掩码 → 末次高熵兜底。"""
    value = text or ""
    for _name, pattern in _EXTRA_SECRET_PATTERNS:
        value = pattern.sub(TOKEN_PLACEHOLDER, value)
    value = _HIGH_ENTROPY_CANDIDATE_RE.sub(_high_entropy_replace, value)
    if case_ctx and case_ctx.text_replacements:
        rep_map = {
            raw_name: replacement
            for raw_name, replacement in case_ctx.text_replacements
            if raw_name
        }
        if rep_map:
            # 先按官方占位符切段、仅在非占位符段内跑单遍名称正则替换：
            # 彻底杜绝形如 `[TOKEN]X` 的昵称吞掉官方占位符，也防止前次替换结果被二次误替。
            tokens = sorted(rep_map.keys(), key=lambda s: (-len(s), s))
            pattern = re.compile("|".join(re.escape(tok) for tok in tokens))
            parts = _PLACEHOLDER_SPLIT_RE.split(value)
            value = "".join(
                part
                if part in MASK_PLACEHOLDERS
                else pattern.sub(lambda m: rep_map[m.group(0)], part)
                for part in parts
            )
    value = mask_content(value)
    return _HIGH_ENTROPY_CANDIDATE_RE.sub(_high_entropy_replace, value)


class TrainingSanitizer:
    """导出用脱敏器：一致假名化 + 文本掩码（假名化注册表可注入）。

    注册表路径必须可注入（测试不得读写真实用户目录）；集合语义与生产
    `NameContext` 一致：同一身份（sender_id / session_id 派生）恒得同一别名，
    人与群分域。别名只在本次导出会话内稳定——注册表落在用户数据目录，重复
    导出同一安装仍得到同一别名。

    `flush_window` 默认 **0**（生产 `Pseudonymizer` 默认 5 秒合并窗口）：导出
    是批处理，逐个新身份等满一个窗口会让大目录导出成倍变慢；零窗口让每次
    别名提交立即完成，不再等待。
    """

    def __init__(
        self,
        *,
        registry_dir: Path | None = None,
        pseudonymize_names: bool = True,
        flush_window: float = 0.0,
        neutral_names: bool = False,
    ) -> None:
        self._neutral_names = neutral_names
        self._pseudonymizer: Pseudonymizer | None = None
        if pseudonymize_names:
            self._pseudonymizer = Pseudonymizer(
                registry_dir, flush_window=flush_window
            )

    async def sender_alias(
        self,
        *,
        source: str,
        sender_id: str,
        session_id: str,
        display_name: str,
    ) -> str:
        """发送者显示名 → 一致别名；空显示名返回空串（不登记、不发明占位）。"""
        name = clean_display_name(display_name)
        if not name:
            return ""
        if self._neutral_names:
            return PERSON_PLACEHOLDER
        if self._pseudonymizer is None:
            return scrub_text(name)
        key = person_identity_key(
            source=source,
            sender_id=sender_id,
            session_id=session_id,
            display_name=name,
        )
        return await self._pseudonymizer.alias_for(KIND_PERSON, key, name)

    async def group_alias(
        self, *, source: str, session_id: str, display_name: str
    ) -> str:
        """群显示名 → 一致别名；空显示名返回空串。"""
        name = clean_display_name(display_name)
        if not name:
            return ""
        if self._neutral_names:
            return GROUP_PLACEHOLDER
        if self._pseudonymizer is None:
            return scrub_text(name)
        key = group_identity_key(
            source=source, session_id=session_id, group_name=name
        )
        return await self._pseudonymizer.alias_for(KIND_GROUP, key, name)

    async def prepare_case_context(
        self, messages: Sequence[Mapping[str, Any]]
    ) -> CaseSanitizeContext:
        """扫描同例全部消息建立实体对齐与正文受控名称替换表。

        规则：
        - 同一 `(source, session_id)` 内，某真实显示名若**唯一对应 1 个**非空 `sender_id`，
          则同例缺 `sender_id` 的同名消息复用该 `sender_id` 产出一致假名；
        - 若同一真实显示名对应 `>= 2` 个不同 `sender_id`（同名歧义），身份元字段仍各自独立
          生成不同别名（严禁猜测合并），正文替换表统一将其映射为中性占位符 `[PERSON]`；
        - 群名同理：跨不同 `session_id` 的同名群在正文中统一替换为 `[GROUP]`。
        """
        name_to_ids: dict[tuple[str, str, str], set[str]] = {}
        global_person_ids: dict[str, set[str]] = {}
        person_entries: list[tuple[str, str, str, str]] = []
        group_to_sids: dict[str, set[str]] = {}
        group_entries: list[tuple[str, str, str]] = []

        for msg in messages:
            src = str(msg.get("source") or "").strip()
            sid = str(msg.get("session_id") or "").strip()
            sender_id = str(msg.get("sender_id") or "").strip()
            sender_name = clean_display_name(str(msg.get("sender_name") or ""))
            group_name = clean_display_name(str(msg.get("group_name") or ""))
            if sender_name and sender_name not in _UNKNOWN_DISPLAY_NAMES:
                key = (src, sid, sender_name)
                if sender_id:
                    name_to_ids.setdefault(key, set()).add(sender_id)
                    global_person_ids.setdefault(sender_name, set()).add(
                        f"{src}|{sender_id}"
                    )
                person_entries.append((src, sid, sender_id, sender_name))
            if group_name and group_name not in _UNKNOWN_DISPLAY_NAMES:
                if sid:
                    group_to_sids.setdefault(group_name, set()).add(f"{src}|{sid}")
                group_entries.append((src, sid, group_name))

        aligned: dict[tuple[str, str, str], str] = {
            k: next(iter(ids)) for k, ids in name_to_ids.items() if len(ids) == 1
        }

        person_name_aliases: dict[str, set[str]] = {}
        for src, sid, sender_id, sender_name in person_entries:
            eff_id = sender_id or aligned.get((src, sid, sender_name), "")
            alias = await self.sender_alias(
                source=src,
                sender_id=eff_id,
                session_id=sid,
                display_name=sender_name,
            )
            if alias:
                person_name_aliases.setdefault(sender_name, set()).add(alias)

        group_name_aliases: dict[str, set[str]] = {}
        for src, sid, group_name in group_entries:
            alias = await self.group_alias(
                source=src, session_id=sid, display_name=group_name
            )
            if alias:
                group_name_aliases.setdefault(group_name, set()).add(alias)

        replacements: dict[str, str] = {}
        for raw_name, aliases in person_name_aliases.items():
            if len(raw_name) < 2 or raw_name in MASK_PLACEHOLDERS:
                continue
            if len(global_person_ids.get(raw_name, ())) > 1 or len(aliases) > 1:
                replacements[raw_name] = PERSON_PLACEHOLDER
            else:
                replacements[raw_name] = next(iter(aliases))
        for raw_group, aliases in group_name_aliases.items():
            if len(raw_group) < 2 or raw_group in MASK_PLACEHOLDERS:
                continue
            if raw_group in replacements:
                # 人名与群名撞字时保守用 [PERSON]，绝不残留原文
                continue
            if len(group_to_sids.get(raw_group, ())) > 1 or len(aliases) > 1:
                replacements[raw_group] = GROUP_PLACEHOLDER
            else:
                replacements[raw_group] = next(iter(aliases))

        ordered = tuple(
            sorted(replacements.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        )
        return CaseSanitizeContext(
            aligned_sender_ids=aligned,
            text_replacements=ordered,
        )

    async def canonical_input(
        self,
        *,
        content: str | None,
        sender_name: str,
        sender_id: str,
        session_id: str,
        group_name: str,
        source: str,
        timestamp: int,
        case_ctx: CaseSanitizeContext | None = None,
    ) -> dict[str, Any]:
        """原始消息入口：正文只在这里净化一次，身份元数据独立对齐。"""
        return {
            "content": scrub_text_with_context(content, case_ctx),
            **await self.canonical_metadata(
                sender_name=sender_name,
                sender_id=sender_id,
                session_id=session_id,
                group_name=group_name,
                source=source,
                timestamp=timestamp,
                case_ctx=case_ctx,
            ),
        }

    async def canonical_metadata(
        self,
        *,
        sender_name: str,
        sender_id: str,
        session_id: str,
        group_name: str,
        source: str,
        timestamp: int,
        case_ctx: CaseSanitizeContext | None = None,
    ) -> dict[str, Any]:
        """只处理原始身份元数据，不接收已净化的卡片正文或标题。

        元数据剔除发生在这里：`sender_id` 与 `session_id` 只参与身份键计算，
        `article_url` 与本函数无关（调用方不传入）；输出字典的键集合就是
        净化的单点定义，导出记录不得另加身份字段。
        """
        eff_sender_id = (sender_id or "").strip()
        if not eff_sender_id and case_ctx is not None:
            clean_name = clean_display_name(sender_name)
            eff_sender_id = case_ctx.aligned_sender_ids.get(
                ((source or "").strip(), (session_id or "").strip(), clean_name), ""
            )
        return {
            "sender_name": await self.sender_alias(
                source=source,
                sender_id=eff_sender_id,
                session_id=session_id,
                display_name=sender_name,
            ),
            "group_name": await self.group_alias(
                source=source, session_id=session_id, display_name=group_name
            ),
            "source": (source or "").strip(),
            "timestamp": int(timestamp or 0),
        }


# ── PII 自检 ──


def _split_entropy_residue(text: str) -> bool:
    """「连续 ASCII 片段 + 官方占位符」整链拼接后是否仍像被切碎的密钥。

    无前缀高熵串被 `mask_content` 切碎后可能跨多个占位符
    （`abcdefghij[PHONE]klmno[EMAIL]pqrstuvwxy`）：逐对相邻片段可能各自不足
    阈值，但整链拼接后超阈值。因此把链内**全部** ASCII 残片拼起来统一判定：
    链 = 连续的 ASCII 片段与官方占位符（遇到空白/中文等非链字符即断开），
    至少含一个占位符；拼接长度 ≥20 且香农熵 ≥3.5 即认定为残片漏出。
    """
    for chain_match in _RESIDUE_CHAIN_RE.finditer(text):
        chain = chain_match.group(0)
        if _CHAIN_PLACEHOLDER_RE.search(chain) is None:
            continue
        # 先剔除官方占位符 token（否则占位符名称里的字母/长度会被算进
        # 残片，纯占位符链会被误判），只拼接真正的 ASCII 残片
        residual = _CHAIN_PLACEHOLDER_RE.sub("", chain)
        fragments = _CHAIN_ASCII_RE.findall(residual)
        if not fragments:
            continue
        combined = "".join(fragments)
        if (
            len(combined) >= _SPLIT_MIN_TOTAL
            and _shannon_entropy(combined) >= _HIGH_ENTROPY_MIN_BITS
        ):
            return True
    return False


def _pii_kinds(text: str) -> list[str]:
    """一段文本命中的 PII/密钥形态（去重后返回类型名，不回显原文）。"""
    kinds: list[str] = []
    if mask_content(text) != text:
        # 能再被生产掩码改写的文本说明第一道掩码没生效过（或导出新增了文本）
        kinds.append("maskable-pii")
    for name, pattern in _EXTRA_SECRET_PATTERNS:
        if pattern.search(text):
            kinds.append(name)
    if _TOKEN_PREFIX_RE.search(text):
        # 完整 token 被掩码切断的残片形态：前缀还在，说明有内容漏出
        kinds.append("token-residue")
    if any(
        _is_high_entropy(match.group(0))
        for match in _HIGH_ENTROPY_CANDIDATE_RE.finditer(text)
    ):
        kinds.append("high-entropy")
    if _split_entropy_residue(text):
        # 无前缀高熵串被占位符切碎：整体不再连续，靠两侧残片拼接识别
        kinds.append("split-high-entropy")
    for match in _DOC_PLACEHOLDER_RE.finditer(text):
        if match.group(0) not in MASK_PLACEHOLDERS:
            kinds.append("doc-placeholder")
    return kinds


@dataclass(frozen=True)
class TrustedIdentifiers:
    """本次导出写入侧已核验标识的精确值集合（保留原值，不改写）。

    **白名单只由导出脚本的 builder 单独返回，绝不由 `record.provenance` 或
    输入值反推**。登记条件只有两类：
    1. 用例来源：case id 通过严格形状闸门并与按 feature 重算的
       `store.stable_case_id` 逐字节一致（或属于允许的手写 id 形状）；批次
       指纹通过「16 位小写 hex + 无长数字段」闸门。值原样保留。
    2. 观察来源：无法重算，id/指纹通过同形状闸门后原样保留。

    PII 自检只对白名单内、且落在精确字段路径的值豁免；白名单外的值（包括
    形状合法但未通过校验的外来标识）照常扫描。
    """

    case_ids: frozenset[str] = frozenset()
    batch_fingerprints: frozenset[str] = frozenset()
    session_keys: frozenset[str] = frozenset()
    session_clusters: frozenset[str] = frozenset()
    evidence_keys: frozenset[str] = frozenset()
    parent_case_ids: frozenset[str] = frozenset()
    parent_fingerprints: frozenset[str] = frozenset()

    def with_case_id(self, value: str) -> TrustedIdentifiers:
        return TrustedIdentifiers(
            case_ids=self.case_ids | {value},
            batch_fingerprints=self.batch_fingerprints,
            session_keys=self.session_keys,
            session_clusters=self.session_clusters,
            evidence_keys=self.evidence_keys,
            parent_case_ids=self.parent_case_ids,
            parent_fingerprints=self.parent_fingerprints,
        )

    def with_fingerprint(self, value: str) -> TrustedIdentifiers:
        return TrustedIdentifiers(
            case_ids=self.case_ids,
            batch_fingerprints=self.batch_fingerprints | {value},
            session_keys=self.session_keys,
            session_clusters=self.session_clusters,
            evidence_keys=self.evidence_keys,
            parent_case_ids=self.parent_case_ids,
            parent_fingerprints=self.parent_fingerprints,
        )

    def with_provenance_evidence(
        self,
        *,
        session_keys: Iterable[str] = (),
        session_clusters: Iterable[str] = (),
        evidence_keys: Iterable[str] = (),
        parent_case_ids: Iterable[str] = (),
        parent_fingerprints: Iterable[str] = (),
    ) -> TrustedIdentifiers:
        return TrustedIdentifiers(
            case_ids=self.case_ids,
            batch_fingerprints=self.batch_fingerprints,
            session_keys=self.session_keys
            | {v for v in session_keys if session_key_is_safe(v)},
            session_clusters=self.session_clusters
            | {v for v in session_clusters if session_cluster_is_safe(v)},
            evidence_keys=self.evidence_keys
            | {v for v in evidence_keys if evidence_key_is_safe(v)},
            parent_case_ids=self.parent_case_ids
            | {v for v in parent_case_ids if safe_case_id_for_provenance(v)},
            parent_fingerprints=self.parent_fingerprints
            | {v for v in parent_fingerprints if fingerprint_is_safe(v)},
        )

    def merge(self, other: TrustedIdentifiers) -> TrustedIdentifiers:
        return TrustedIdentifiers(
            case_ids=self.case_ids | other.case_ids,
            batch_fingerprints=self.batch_fingerprints | other.batch_fingerprints,
            session_keys=self.session_keys | other.session_keys,
            session_clusters=self.session_clusters | other.session_clusters,
            evidence_keys=self.evidence_keys | other.evidence_keys,
            parent_case_ids=self.parent_case_ids | other.parent_case_ids,
            parent_fingerprints=self.parent_fingerprints | other.parent_fingerprints,
        )


_LIST_INDEX_RE = re.compile(r"\[\d+\]")


def _strip_record_index(path: str) -> str:
    """去掉记录数组包装后的路径：`[0].provenance.case_id` → `provenance.case_id`。"""
    while path.startswith("["):
        end = path.find("].")
        if end == -1:
            return path
        path = path[end + 2 :]
    return path


def _is_trusted_field(
    path: str, text: str, trusted: TrustedIdentifiers | None
) -> bool:
    """字段级豁免判定：精确字段路径 + 写入侧白名单成员，缺一不可。

    白名单本身只含写入侧已核验、原样保留的值（见 `TrustedIdentifiers`），
    因此这里不再叠加形状判断：校验在写入侧一次性完成，豁免只认成员关系。
    """
    if trusted is None:
        return False
    normalized = _strip_record_index(path)
    if normalized == "provenance.case_id":
        return text in trusted.case_ids
    if normalized == "provenance.batch_fingerprint":
        return text in trusted.batch_fingerprints
    if normalized == "provenance.session_cluster":
        return text in trusted.session_clusters
    list_norm = _LIST_INDEX_RE.sub("[*]", normalized)
    if list_norm == "provenance.session_keys[*]":
        return text in trusted.session_keys
    if list_norm == "provenance.session_clusters[*]":
        return text in trusted.session_clusters
    if list_norm == "provenance.evidence_keys[*]":
        return text in trusted.evidence_keys
    if list_norm == "provenance.parent_case_ids[*]":
        return text in trusted.parent_case_ids
    if list_norm == "provenance.parent_fingerprints[*]":
        return text in trusted.parent_fingerprints
    return False


def _iter_strings(value: Any, path: str) -> Iterable[tuple[str, str]]:
    """递归遍历记录里的字符串值，产出 (字段路径, 文本)。"""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for key, child in value.items():
            yield from _iter_strings(child, f"{path}.{key}" if path else str(key))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            yield from _iter_strings(child, f"{path}[{index}]")


def find_pii_hits(
    record: Any,
    *,
    trusted: TrustedIdentifiers | None = None,
) -> list[tuple[str, str]]:
    """返回 [(字段路径, 命中类型)]；空列表 = 通过。

    错误路径用于人工定位到具体字段，不打印命中原文（自检本身不能成为泄漏
    出口）。`<your-api-key>` 一类文档占位符也算命中，只有官方掩码占位符在
    允许清单内。`provenance.case_id` / `provenance.batch_fingerprint` 只在
    「精确字段路径 + 写入侧 builder 返回的可信白名单成员」同时成立时豁免——
    形状校验与重算一致性在写入侧完成，白名单外的外来标识照常扫描。
    """
    hits: list[tuple[str, str]] = []
    for path, text in _iter_strings(record, ""):
        if _is_trusted_field(path, text, trusted):
            continue
        for kind in _pii_kinds(text):
            hits.append((path or "<root>", kind))
    return hits


def assert_no_pii(
    record: Any,
    *,
    trusted: TrustedIdentifiers | None = None,
) -> None:
    """写盘前自检：命中即中止整批导出（不允许「先写后改」）。"""
    hits = find_pii_hits(record, trusted=trusted)
    if not hits:
        return
    detail = "；".join(
        f"{path} → {kind}" for path, kind in hits[:20]
    )
    more = f"（另有 {len(hits) - 20} 处）" if len(hits) > 20 else ""
    raise PIILeakError(
        f"导出记录 PII 自检未通过，已中止（{len(hits)} 处命中）：{detail}{more}"
    )


# ── 指纹与 provenance ──


def case_fingerprint(cases: Sequence[BaseCase]) -> str:
    """用例集的批次指纹（复用 `store.batch_fingerprint` 的内容派生口径）。

    `batch_fingerprint` 只读用例 id 集，模型先 `model_dump` 成文件同形状再交给
    单点实现——导出侧不复制指纹算法，避免两处口径漂移后互斥校验失效。
    """
    dumped = [case.model_dump(exclude_none=True) for case in cases]
    return bench_store.batch_fingerprint(dumped)


def overlapping_fingerprints(
    training_fingerprints: Iterable[str],
    eval_batch_fingerprints: Iterable[str],
) -> list[str]:
    """两组批次指纹的交集（空 = 无泄漏）；空串不参与比对。

    与 `scripts/eval_denominators.py` 的互斥口径一致：按批次指纹整体比对、
    不看 origin，任何来源与入训批共享指纹都算污染。整批口径的边界同样存在：
    批次增删用例后指纹改变，成员级互斥要叠加 id 级对撞（见
    `eval_denominators` 的 `--training-ids`）。
    """
    training = {fp for fp in training_fingerprints if fp}
    evaluation = {fp for fp in eval_batch_fingerprints if fp}
    return sorted(training & evaluation)


def assert_disjoint(
    training_fingerprints: Iterable[str],
    eval_batch_fingerprints: Iterable[str],
) -> None:
    """训练与评测的批次指纹必须互斥；重叠即抛 FingerprintLeakError。"""
    overlap = overlapping_fingerprints(
        training_fingerprints, eval_batch_fingerprints
    )
    if overlap:
        raise FingerprintLeakError(
            "训练与评测批次指纹重叠（评测分数会因同源数据虚高）："
            + "、".join(overlap)
        )


# ── 用例读取 ──


@dataclass(frozen=True)
class CaseFile:
    """一个已扫描的用例文件：来源路径、功能、内容摘要与校验统计。"""

    path: Path
    feature: str
    sha256: str
    raw_cases: int
    valid_cases: int
    errors: int
    fingerprint: str = ""


@dataclass(frozen=True)
class LoadedCase:
    """一条通过 schema 校验的用例 + 它来自哪个文件。"""

    feature: str
    case: BaseCase
    source: CaseFile

    @property
    def batch_fingerprint(self) -> str:
        """来源批次指纹：用例自带戳记优先，缺失时回退来源文件整体派生。

        手写/示例用例没有 `export_fromweb` 的单点戳记；用同文件合法用例 id 集
        派生一个稳定指纹，manifest 才能列出「这批数据来自哪个文件批次」。
        recorder 与 cards 导出的用例自带戳记，永远优先于派生值。

        判官/筛选导出必须用本属性选指纹而不是直读 `case.batch_fingerprint`：
        包内示例与手写用例没有戳记，直读空串会让整批按 `unsafe_fingerprint`
        拒绝（默认导出返回 2）。非空但形状不安全的原值仍原样交给形状闸门，
        不回退、不改写——外来指纹冒充必须被拒绝而不是被派生值掩盖。
        回归：`tests/test_export_judge_training.py` 的
        `test_unstamped_cases_use_loader_derived_fingerprint` 与
        `tests/test_export_filter_training.py` 的
        `test_unstamped_case_uses_loader_derived_fingerprint`。
        """
        return self.case.batch_fingerprint or self.source.fingerprint


@dataclass
class CaseLibrary:
    """一次用例扫描的结果（供导出脚本筛选与 manifest 计数）。"""

    files: list[CaseFile] = field(default_factory=list)
    cases: list[LoadedCase] = field(default_factory=list)
    read_files: list[Path] = field(default_factory=list)
    bad_files: int = 0
    case_errors: int = 0
    duplicates: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    error_lines: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.cases)

    def for_feature(self, feature: str) -> list[LoadedCase]:
        return [item for item in self.cases if item.feature == feature]

    def fingerprints(self) -> list[str]:
        """全部用例的来源批次指纹（用例自带优先，缺失回退文件派生）。"""
        values = {item.batch_fingerprint for item in self.cases}
        return sorted(fp for fp in values if fp)


def _feature_from_filename(path: Path) -> str | None:
    """文件名 → 功能名：`<feature>.json` / `.fromweb.json` / `.example.json` / `.candidates.json`。"""
    name = path.name
    if not name.endswith(".json"):
        return None
    stem = name[: -len(".json")]
    for suffix in (".fromweb", ".example", ".candidates"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    return stem if stem in (*FEATURES, "replay") else None


def _is_manifest_file(path: Path) -> bool:
    """跳过导出脚本自己写的 manifest（若用户把 training/ 当 cases-dir 传入）。"""
    return path.name.endswith(".manifest.json")


def _case_validation_error_line(
    filename: str, index: int, error: ValidationError
) -> str:
    """单条用例校验失败的脱敏诊断：文件名 / 下标 / 字段路径 / 错误类型。

    不打印 pydantic 的原始输入值：错误文本默认带 `input_value=...`（整条用例
    字典，含正文与未校验的 `id`），在 PII 自检之前打印就等于把原始数据写进
    终端/日志。这里只取结构化 `errors()` 的 loc 与 type。
    回归：`tests/test_export_training_common.py` 的
    `test_error_diagnostics_hide_unvalidated_case_id`。
    """
    details = error.errors()
    if details:  # pragma: no branch — ValidationError 必带至少一条明细
        first = details[0]
        location = ".".join(str(part) for part in first.get("loc", ())) or "<root>"
        kind = str(first.get("type") or "invalid")
    else:  # pragma: no cover — 防御：无明细时仍给出可定位信息
        location, kind = "<root>", "invalid"
    return f"{filename}：用例下标 {index} 字段 {location} 校验失败（{kind}）"


def count_classify_validation_errors(error: ValidationError, skipped: dict[str, int]) -> None:
    """扫描和构造标签共用的脱敏计数：重复按用例计，越界和类型错误按下标计。"""
    counted = False
    for detail in error.errors(include_input=False):
        reason = detail["type"]
        loc = detail["loc"]
        if len(loc) == 3 and loc[0] == "expected" and loc[2] == "index":
            reason = "expected_index_out_of_range" if reason == "greater_than_equal" else "invalid_expected_index"
        elif reason not in ("duplicate_expected_index", "expected_index_out_of_range"):
            continue
        count = detail.get("ctx", {}).get("count", 1)
        skipped[reason] = skipped.get(reason, 0) + count
        counted = True
    if not counted:
        skipped["invalid_classify_case"] = skipped.get("invalid_classify_case", 0) + 1


def load_cases(
    cases_dirs: Sequence[Path | str],
    *,
    features: Sequence[str] | None = None,
) -> CaseLibrary:
    """扫描多个用例目录，逐条按 schema 校验后返回可导出的用例集合。

    文件名兼容 `<feature>.json`、`<feature>.fromweb.json`、`<feature>.example.json`；
    文件顶层有合法 `feature` 字段时以它为准（**先读取、后按功能筛选**：同名
    文件顶层声明另一功能时以声明为准，读取前按文件名提前跳过会让这种文件
    永远进不了扫描结果）。坏文件（读不出/顶层结构非法）计数后跳过，单条非法
    用例记 error 后跳过——一个坏文件不该让整批导出失明，但也不允许静默：调用
    方必须把计数打印出来。用例按 (feature, id) 去重，先扫描到的胜出（目录顺序、
    文件名排序决定），与评测侧汇总工具同口径。
    回归：`tests/test_export_training_common.py` 的
    `test_reads_supported_filenames_and_counts_bad`（夹具文件名与顶层声明不同）。

    每个文件只读一次字节，解码、解析与 `source_files[].sha256` 都取自同一份
    字节：recorder 会原子替换用户用例文件，分两次读会让导出记录来自旧文件而
    摘要来自新文件，`data_sha256` 无法识别这种来源错配。
    回归：`tests/test_export_training_common.py` 的
    `test_source_digest_and_parse_share_one_read`。
    """
    wanted = set(features) if features is not None else set(FEATURES)
    library = CaseLibrary()
    seen_dirs: set[Path] = set()
    seen_cases: set[tuple[str, str]] = set()
    for raw_dir in cases_dirs:
        base = Path(raw_dir)
        if not base.is_dir() or base in seen_dirs:
            continue
        seen_dirs.add(base)
        for path in sorted(base.glob("*.json")):
            if _is_manifest_file(path):
                continue
            # 本次实际尝试读入的文件：导出写盘前据此拒绝「输出覆盖输入」
            library.read_files.append(path)
            try:
                raw_bytes = path.read_bytes()
            except OSError as error:
                library.bad_files += 1
                library.error_lines.append(f"坏文件 {path.name}：{error}")
                continue
            try:
                payload = json.loads(raw_bytes.decode("utf-8-sig"))
            except (json.JSONDecodeError, UnicodeDecodeError) as error:
                library.bad_files += 1
                library.error_lines.append(f"坏文件 {path.name}：{error}")
                continue
            if not isinstance(payload, dict) or not isinstance(
                payload.get("cases"), list
            ):
                library.bad_files += 1
                library.error_lines.append(
                    f"坏文件 {path.name}：顶层缺 cases 数组"
                )
                continue
            feature = _feature_from_filename(path)
            declared = payload.get("feature")
            if isinstance(declared, str) and declared in (*FEATURES, "replay"):
                feature = declared
            elif feature is None:
                library.bad_files += 1
                library.error_lines.append(
                    f"坏文件 {path.name}：无法从文件名或 feature 字段确定功能"
                )
                continue
            if feature not in wanted:
                continue
            if path.name.endswith(".candidates.json"):
                library.skipped["pending_candidate_forbidden"] = (
                    library.skipped.get("pending_candidate_forbidden", 0) + len(payload["cases"])
                )
                continue
            # 逐条校验走公开 schema.get_case_model，与 store 同源且不耦合私有映射；
            # 在原数组上编号，诊断只报原下标与错误结构，不回显未校验 id 或正文。
            model = get_case_model(feature)
            models: list[BaseCase] = []
            file_errors = 0
            non_object = 0
            for index, entry in enumerate(payload["cases"]):
                if not isinstance(entry, dict):
                    non_object += 1
                    continue
                try:
                    models.append(model.model_validate(entry))
                except ValidationError as error:
                    file_errors += 1
                    if feature == "classify":
                        count_classify_validation_errors(error, library.skipped)
                    library.error_lines.append(
                        _case_validation_error_line(path.name, index, error)
                    )
            library.case_errors += file_errors
            if non_object:
                library.case_errors += non_object
                library.error_lines.append(
                    f"{path.name}：{non_object} 条用例不是对象，已跳过"
                )
            valid = [case for case in models if isinstance(case, BaseCase)]
            # 解析与摘要共用本次读取的字节（不二次读盘）
            digest = sha256_bytes(raw_bytes)
            fingerprint = case_fingerprint(valid) if valid else ""
            case_file = CaseFile(
                path=path,
                feature=feature,
                sha256=digest,
                raw_cases=len(payload["cases"]),
                valid_cases=len(valid),
                errors=file_errors + non_object,
                fingerprint=fingerprint,
            )
            library.files.append(case_file)
            for case in valid:
                if case.origin == "manual":
                    library.skipped["acceptance_case_forbidden"] = (
                        library.skipped.get("acceptance_case_forbidden", 0) + 1
                    )
                    continue
                key = (feature, case.id)
                if key in seen_cases:
                    library.duplicates += 1
                    continue
                seen_cases.add(key)
                library.cases.append(
                    LoadedCase(feature=feature, case=case, source=case_file)
                )
    return library


def report_case_library(library: CaseLibrary, *, scope: str) -> None:
    """打印用例扫描摘要（坏文件/非法用例必须显式可见，不许静默）。"""
    print(
        f"{scope}：用例 {library.total} 条"
        f"（文件 {len(library.files)} 个，坏文件 {library.bad_files} 个，"
        f"非法用例 {library.case_errors} 条，重复 {library.duplicates} 条）"
    )
    if library.skipped:
        print("  跳过：" + "、".join(f"{key} {value}" for key, value in sorted(library.skipped.items())))
    if library.error_lines:  # pragma: no cover — 由 CLI 冒烟覆盖打印路径
        for line in library.error_lines[:20]:
            print(f"  - {line}")
        if len(library.error_lines) > 20:
            print(f"  ... 另有 {len(library.error_lines) - 20} 条错误明细")


def build_manifest(
    *,
    task: str,
    output: Path,
    records: int,
    counts: Mapping[str, int],
    fingerprints: Iterable[str],
    prompt_template_id: str,
    skipped: Mapping[str, int] | None = None,
    uncertain: int = 0,
    files: Sequence[CaseFile] = (),
    bad_files: int = 0,
    case_errors: int = 0,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造 manifest：来源文件摘要、条数、指纹清单、脱敏策略与跳过计数。

    `masking_policy_version` 只声明本次导出采用的脱敏策略，不改变清单结构或证据版本。
    缺字段不静默：`skipped` / `uncertain` / `missing_*` 一类计数由调用方显式
    传入并在 manifest 中保留 0 值——读 manifest 的人据此判断「确实没有」还是
    「忘了统计」。
    """
    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "created_at": utc_now_iso(),
        "task": task,
        "output": str(output),
        "records": records,
        "counts": dict(counts),
        "fingerprints": sorted({fp for fp in fingerprints if fp}),
        "prompt_template_id": prompt_template_id,
        "masking_policy_version": MASKING_POLICY_VERSION,
        "skipped": dict(skipped or {}),
        "uncertain": int(uncertain),
        "bad_files": bad_files,
        "case_errors": case_errors,
        "source_files": [
            {
                "path": str(item.path),
                "feature": item.feature,
                "sha256": item.sha256,
                "cases": item.valid_cases,
                "errors": item.errors,
            }
            for item in files
        ],
    }
    if extra:
        manifest.update(extra)
    return manifest


def write_manifest(output: Path, manifest: Mapping[str, Any]) -> Path:
    """把 manifest 原子写到 `<out>.manifest.json`，返回路径。"""
    path = manifest_path(output)
    write_json(path, manifest)
    return path
