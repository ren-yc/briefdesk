"""benchmark 人工核对与验收分母标注 — 只读候选、显式 ids 才写入独立人工核对集。

为什么独立目录：网页导出的 `.fromweb.json` 期望来自管道自身判定（`origin=cards`），
混入验收分母会让指标对「管道一致性」虚高。人工核对集必须逐条由人确认后显式标注
`origin=manual`；源 fromweb 文件只读—— recorder 再次导出时按 `(origin, id)` 合并，
从 fromweb 里删改用例会和导出合并键打架、造成重复计数。确认用例复制到独立目录
`<manual-dir>/<feature>.json`，基准验收与分母统计都指向它：

    python -m briefdesk.plugins.benchmark.cli --feature <features> --cases-dir <manual-dir>
    python scripts/eval_denominators.py --cases-dir <manual-dir> --acceptance-only

安全边界：
- 默认动作只读盘点，把核对清单打印到 stdout，**不写任何文件**；
- `--interactive` 逐条显示候选的完整输入与期望（整数时间戳转本地时间），由人
  按键确认（`y` 通过 / `n` 不通过 / `s` 跳过 / `x` 放弃并退出 / `q` 结束并
  保存），不提供「全部通过」式批量确认；交互前预检输出路径与类别配置，
  已标注项按 `n`/`s` 保留现有版本不删除；每条通过的用例在确认时绑定当前
  内容摘要，保存仍走与 `--approve` 相同的校验、暂存、回滚与审计路径；
- 按 `n` 不通过后询问数字状态码（可多选：11–14 时间相关、21–23 类别相关、
  31–34 index 相关、41–44 输入质量、51–59 判定/其他）与可选备注；不通过
  记录追加到 `<manual-dir>/rejections.jsonl`（含 ts/feature/id/source/
  content_digest/codes/note，不存正文），与批准项同批原子提交，`x` 放弃
  整轮时一并丢弃；后续交互会显示「上次不通过」状态码与备注，`--list-rejections`
  只读列出记录并标注是否已通过；
- 写入必须显式 `--approve <ids-file>`（每行一个 id；行首 `#` 为注释，`#` 出现
  在其它位置按字面 id 保留），不提供 `--all`/范围式批量标记——验收分母的掺假
  风险全压在「人逐条确认」这一环；
- 同一 id 在候选中出现多次（cards/recorder 对同批数据会生成相同 id、内容不同）
  视为歧义：清单单独列出，审批提到这些 id 一律整批拒绝——ids 文件只有裸 id，
  无法确定核对的是哪一条，标注错来源会让验收分母失真；
- 清单为每条候选记录内容摘要；ids 文件写成 `<id> sha256:<摘要>` 时审批逐条
  比对——核对后网页重新导出会用同 id 覆盖期望，摘要不一致即整批拒绝并要求
  重新核对（只看 batch_fingerprint 不够：它按 id 集派生，看不到内容变化）；
- ids 文件出现未知 id、歧义 id、内容摘要不一致时整批拒绝并列出（部分写入会让
  人以为全都标完了）；
- 写入前逐条过 `store.validate_case`；既有核对集先完整校验（坏项/重复 id 拒绝
  合并覆盖，不静默丢弃重建）；
- 批量先全部暂存为同目录唯一临时文件、再逐个 `os.replace`，中途失败回滚已替换
  文件——不留「一个功能写了、另一个没写」的半批状态；audit 记录与数据同批提交；
- 合并写按 id 去重：同 id 重复标注不产生重复用例，源文件字节不变；
- 输出只允许落在用户数据目录内；路径逐条校验：符号链接/仓库工作区内/候选源
  文件/既有核对集/审计日志/拒绝记录目标一律拒绝；`--review-sheet` 不能写进候选目录
  （避免截断源 fromweb 文件）；
- 核对清单与人工核对集都用同目录唯一临时文件 + `os.replace` 提交：不截断与
  目标共享 inode 的硬链接（清单目标被硬链到工作区文件时，直接 `write_text`
  会连带改写工作区文件）；暂存/替换失败回滚，回滚自身失败时报告未恢复目标与
  恢复材料路径，回滚临时文件清理失败也要点名残留，不能静默丢；
- 每次成功写入把 audit 记录追加到 `<manual-dir>/annotations.log`（JSONL），
  可事后回溯「哪些用例何时被人确认」。

并发口径：本脚本面向单操作者（一个人逐条核对后标注），没有跨进程锁；多实例
同时标注时后提交者可能覆盖先提交者的合并结果。需要并发时先在外部串行化。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TypeGuard

# 使脚本可直接运行（python scripts/mark_benchmark_manual.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from briefdesk.plugins.benchmark.schema import FEATURES

_FEATURES: tuple[str, ...] = FEATURES
_ALL_REVIEW_FEATURES: tuple[str, ...] = (*_FEATURES, "replay")
# 输入预览截断长度：核对清单要能一眼扫过用例，长正文留在源文件里看。
_PREVIEW_CHARS = 80
# 人工核对集文件的固定说明（不带时间戳：同 id 重复标注要写出字节相同的文件，
# 时间与次数只进 audit 日志）。
_MANUAL_DESCRIPTION = (
    "人工核对用例（逐条人工确认后由网页导出候选复制而来，标注 origin=manual）"
)
_AUDIT_LOG_NAME = "annotations.log"
_REJECTION_LOG_NAME = "rejections.jsonl"
# 不通过状态码：两位数字，按时间/类别/index/输入质量/判定分组。码表是稳定的
# 统计口径；新增码只能追加，不能复用旧码表示不同原因。
_REJECTION_CODE_GROUPS: tuple[tuple[str, tuple[tuple[int, str], ...]], ...] = (
    (
        "时间相关",
        (
            (11, "时间缺失/未提取"),
            (12, "时间值错误"),
            (13, "时间锚点/相对时间换算错误"),
            (14, "时间格式/时区错误"),
        ),
    ),
    (
        "类别相关",
        (
            (21, "类别错误"),
            (22, "主体(subject)错误"),
            (23, "分类边界模糊/无法确定"),
        ),
    ),
    (
        "index 相关",
        (
            (31, "index 指向错误消息"),
            (32, "应分类消息漏标"),
            (33, "不应分类消息多标"),
            (34, "index 重复/越界/格式错误"),
        ),
    ),
    (
        "输入/质量",
        (
            (41, "正文缺失/截断/占位符"),
            (42, "候选重复/重复导出"),
            (43, "期望自相矛盾/格式错误"),
            (44, "非 benchmark/闲聊噪声"),
        ),
    ),
    (
        "判定/其他",
        (
            (51, "判定结果错误(same/merge/title/keywords)"),
            (52, "上下文不足无法判定"),
            (53, "样本歧义/无法唯一判定"),
            (59, "其他（需备注说明）"),
        ),
    ),
    (
        "上下文/聚合/附着",
        (
            (61, "上下文误召回（无关消息进入 context）"),
            (62, "上下文漏召回（缺失必要前文语境）"),
            (63, "连发聚合误拼（不同话题或发送者被误合并）"),
            (64, "连发聚合漏拼（同人连续补充被拆散）"),
            (65, "附着判定或目标错误（不应附着或指向错误头卡）"),
            (66, "关联漏召回（应附着但未召回目标头卡）"),
        ),
    ),
)
_REJECTION_CODES: dict[int, str] = {
    code: label for _group, items in _REJECTION_CODE_GROUPS for code, label in items
}
_REJECTION_CODE_STRS: frozenset[str] = frozenset(str(code) for code in _REJECTION_CODES)
_REJECTION_CODE_SPLIT_RE = re.compile(r"[\s,，、;；]+")
# ids 文件里可选的「内容摘要」尾标：`<id> sha256:<16 位十六进制>`。
# 十六进制长度与 batch_fingerprint 一致（16 位），人眼抄写成本低；非对抗场景
# 只用于发现「核对后候选被重新导出覆盖」，不做密码学承诺。
_DIGEST_RE = re.compile(r"^(?P<id>.+?)\s+(?P<digest>sha256:[0-9a-f]{16})$")


class SafetyError(Exception):
    """写入前安全校验失败（拒绝执行，不落任何字节）。"""


class WriteBatchError(Exception):
    """批量写入失败；rollback_failed 列出回滚未完成的目标（可能残留新内容）。"""

    def __init__(
        self,
        cause: OSError,
        rollback_failed: list[Path],
        recovery_dir: Path | None = None,
        leftovers: list[Path] | None = None,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.rollback_failed = rollback_failed
        self.recovery_dir = recovery_dir
        # 清理阶段失败、且确实仍留在磁盘上的路径（如实报告，不宣称已清理）
        self.leftovers = leftovers or []


class WriteFailure(Exception):
    """替换前阶段失败（暂存/恢复包创建）；leftovers 为清理未完成的残留路径。"""

    def __init__(self, cause: BaseException, leftovers: list[Path]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.leftovers = leftovers


# ── 路径安全 ──


def repo_root() -> Path:
    """仓库工作区根（脚本位于 <repo>/scripts/ 下）。"""
    return Path(__file__).resolve().parent.parent


def is_within(path: Path, parent: Path) -> bool:
    """path（解析符号链接后）是否等于 parent 或落在其下。"""
    try:
        path.resolve().relative_to(parent.resolve())
    except (ValueError, OSError):
        return False
    return True


def is_within_repo(path: Path) -> bool:
    """路径（解析符号链接后）是否落在仓库工作区内。"""
    return is_within(path, repo_root())


def ensure_outside_repo(path: Path, label: str) -> None:
    """输出路径落在仓库内一律拒绝：真实评测数据与核对清单不得进 git。"""
    if is_within_repo(path):
        raise SafetyError(f"{label}落在仓库工作区内，拒绝写入：{path}")


def _same_entity(left: Path, right: Path) -> bool:
    """两个路径是否指向同一实体（解析符号链接 + 设备号/inode 兜底）。

    只比较路径字符串/目录归属不够：`cases/classify.fromweb.json` 可以是指向
    `manual/classify.json` 的符号链接——目录检查通过、输出目标自身也不是链接，
    但替换 manual 文件会改变源用例文件被读取到的字节。必须按文件实体判定。
    """
    try:
        if left.resolve() == right.resolve():
            return True
    except OSError:
        pass
    try:
        if left.exists() and right.exists():
            left_stat = left.stat()
            right_stat = right.stat()
            if (left_stat.st_dev, left_stat.st_ino) == (
                right_stat.st_dev,
                right_stat.st_ino,
            ):
                return True
    except OSError:
        pass
    try:
        return left.samefile(right)
    except (OSError, NotImplementedError):
        return False


def _ensure_safe_write_path(path: Path, label: str) -> None:
    """写入目标的逐条检查：符号链接、目录、仓库工作区三类一律拒绝。

    符号链接可以指向仓库文件或源 fromweb 文件，`write_text`/`os.replace` 会
    穿透链接改写目标——只检查输出目录本身挡不住这类覆盖。
    """
    if path.is_symlink():
        raise SafetyError(f"{label}是符号链接，拒绝写入：{path}")
    if path.exists() and path.is_dir():
        raise SafetyError(f"{label}是目录，拒绝写入：{path}")
    ensure_outside_repo(path, label)


def _user_data_root() -> Path:
    from briefdesk import paths

    return paths.user_data_dir()


def _ensure_within_data_root(path: Path, label: str) -> None:
    """输出只允许落在用户数据目录内（真实核对数据不得写到别处再被误提交）。"""
    root = _user_data_root()
    if not is_within(path, root):
        raise SafetyError(
            f"{label}只允许写入用户数据目录内（{root}），拒绝写入：{path}"
        )


def _ensure_manual_dir_safe(manual_dir: Path, cases_dir: Path) -> None:
    """人工核对集目录：不得在仓库内、不得与候选目录重合/嵌套、须在用户数据目录内。"""
    ensure_outside_repo(manual_dir, "人工核对集目录")
    if is_within(manual_dir, cases_dir) or is_within(cases_dir, manual_dir):
        raise SafetyError(
            f"人工核对集目录不能与候选目录重合或嵌套，拒绝写入：{manual_dir}"
        )
    _ensure_within_data_root(manual_dir, "人工核对集目录")


def _source_paths(
    cases_dir: Path, replay_candidates: Path | None = None
) -> list[Path]:
    """候选源文件列表（存在或是链接即纳入：覆盖 fromweb、candidates 与 replay 候选）。"""
    paths: list[Path] = []
    for feature in _FEATURES:
        for suffix in (".fromweb.json", ".candidates.json"):
            path = cases_dir / f"{feature}{suffix}"
            if path.exists() or path.is_symlink():
                paths.append(path)
    for path in cases_dir.glob("*.candidates.json"):
        if path not in paths:
            paths.append(path)
    if replay_candidates is not None and (
        replay_candidates.exists() or replay_candidates.is_symlink()
    ):
        paths.append(replay_candidates)
    return paths


def _ensure_targets_not_source_aliases(
    targets: list[Path], source_paths: list[Path]
) -> None:
    """输出目标与任一源用例文件不得是同一实体（符号链接/硬链接/路径别名）。

    反例：`cases/classify.fromweb.json` 是指向 `manual/classify.json` 的符号
    链接——目录检查全过、输出目标自身也不是链接，但替换 manual 文件后，从
    fromweb 路径读到的字节一起被改了（源文件字节不变的承诺失效）。
    """
    for target in targets:
        for source in source_paths:
            if _same_entity(target, source):
                raise SafetyError(
                    "输出目标与源用例文件是同一实体（符号链接/硬链接/路径别名），"
                    f"拒绝写入：{target} ↔ {source}"
                )


# ── 候选读取（只读）──


def case_content_digest(case: dict[str, Any]) -> str:
    """用例内容摘要：规范化 JSON 的 sha256 前 16 位。

    核对清单把摘要打印在每条候选旁；ids 文件里写 `<id> sha256:<摘要>` 时审批
    会重算比对。规范化（键排序、紧凑分隔符）让摘要只随内容变化、不随文件
    缩进或键顺序变化——网页重新导出若用同 id 覆盖了 expected，摘要必变。
    回归见 tests/test_mark_benchmark_manual.py 的
    test_approve_rejects_changed_content_after_review 与
    test_review_sheet_records_content_digest。
    """
    material = json.dumps(
        case, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _valid_case_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _candidate_label(feature: str, case: dict[str, Any]) -> str:
    """候选来源标识：功能 + origin，歧义 id 的报错里能说清是哪一条。"""
    origin = case.get("origin")
    return f"{feature}（origin={origin or '未标'}）"


def _source_kind_of(case: dict[str, Any]) -> str:
    """读取候选 source_kind；缺失按 unknown 处理，绝不缺省视为 real。"""
    raw = case.get("source_kind")
    return str(raw).strip() if isinstance(raw, str) and raw.strip() else "unknown"


def load_candidates(
    cases_dir: Path,
    features: Sequence[str] | None = None,
    *,
    replay_candidates: Path | None = None,
) -> tuple[
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, dict[str, Any]],
    list[str],
    dict[str, list[str]],
]:
    """读取 `<cases-dir>/<feature>.fromweb.json` 候选用例。

    返回 (id → (feature, 用例), feature → 数据集元信息, 警告列表, 歧义 id 表)。
    `features` 非空时只读取指定功能的文件：先过滤再解析，未选中功能的坏文件
    不会产生无关警告，跨功能同 id 也不会把选中功能的候选挤成歧义条目。
    同一 id 在候选中出现多次时保留首个并记入歧义表：cards 与 recorder 导出对
    同一批消息会生成相同 id 但保存不同期望（导出文件按 `(origin, id)` 保留两条），
    ids 文件只有裸 id，审批无法判断人核对的是哪一条——提到歧义 id 必须整批拒绝，
    否则会把未经核对的那条标成 manual。回归见
    tests/test_mark_benchmark_manual.py 的
    test_ambiguous_id_rejected_by_approval 与
    test_load_candidates_tracks_ambiguous_ids。坏文件跳过并警告（一个坏文件不该
    让其余候选用例失明），但没有任何候选时由调用方报错退出。
    """
    candidates: dict[str, tuple[str, dict[str, Any]]] = {}
    sources: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    ambiguous: dict[str, list[str]] = {}

    def _ingest_file(feature: str, path: Path) -> None:
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            warnings.append(f"{path.name} 不可读，跳过：{e}")
            return
        if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
            warnings.append(f"{path.name} 结构非法（缺 cases 数组），跳过")
            return
        if ("feature" in raw and raw["feature"] != feature) or (feature == "replay" and raw.get("feature") != "replay"):
            raise SafetyError(f"候选数据集 {path.name} 的 feature 与入口 {feature!r} 冲突，整批拒绝")
        if feature not in sources:
            sources[feature] = {
                "path": path,
                "paths": [path],
                "categories": raw.get("categories"),
                "description": raw.get("description", ""),
            }
        else:
            sources[feature].setdefault("paths", [sources[feature]["path"]]).append(path)
            if sources[feature].get("categories") is None and raw.get("categories"):
                sources[feature]["categories"] = raw.get("categories")
        for entry in raw["cases"]:
            if not isinstance(entry, dict):
                continue
            case_id = entry.get("id")
            if not _valid_case_id(case_id):
                warnings.append(f"{path.name} 里有 id 缺失、为空或带首尾空白的用例，已跳过")
                continue
            if case_id in candidates:
                if case_id not in ambiguous:
                    first_feature, first_case = candidates[case_id]
                    ambiguous[case_id] = [_candidate_label(first_feature, first_case)]
                ambiguous[case_id].append(_candidate_label(feature, entry))
                warnings.append(
                    f"id {case_id} 在候选中重复（{' / '.join(ambiguous[case_id])}），"
                    "保留首个；ids 文件提到该 id 会整批拒绝（裸 id 无法消歧）"
                )
                continue
            candidates[case_id] = (feature, entry)
            sources[feature].setdefault("case_sources", {})[case_id] = {
                "path": path, "categories": raw.get("categories"),
            }

    if replay_candidates is not None:
        _ingest_file("replay", replay_candidates)
        return candidates, sources, warnings, ambiguous

    selected_features = (
        [feature for feature in _FEATURES if feature in set(features)]
        if features is not None
        else list(_FEATURES)
    )
    for feature in selected_features:
        _ingest_file(feature, cases_dir / f"{feature}.fromweb.json")
        _ingest_file(feature, cases_dir / f"{feature}.candidates.json")
    return candidates, sources, warnings, ambiguous


def _source_for_case(sources: dict[str, dict[str, Any]], feature: str, case_id: str) -> dict[str, Any]:
    meta = sources.get(feature, {})
    return meta.get("case_sources", {}).get(case_id, meta)  # type: ignore[no-any-return]


def _selected_sources(sources: dict[str, dict[str, Any]], selected: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """按实际选中项绑定路径与类别，禁止借用未选中文件的配置。"""
    result: dict[str, dict[str, Any]] = {}
    for feature, case_id in selected:
        meta = _source_for_case(sources, feature, case_id)
        current = result.setdefault(feature, {"paths": [], "categories": None})
        if meta.get("path") and meta["path"] not in current["paths"]:
            current["paths"].append(meta["path"])
        categories = _declared_categories(meta)
        if categories is not None:
            if current["categories"] is not None and current["categories"] != categories:
                raise SafetyError("所选候选来源的类别配置冲突，拒绝合并")
            current["categories"] = categories
    return result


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
    if feature == "attach":
        if not isinstance(expected, dict):
            return "（无期望）"
        parts = [f"attach={expected.get('attach')}"]
        if expected.get("expected_append_quote"):
            parts.append(f"追加={_truncate(str(expected['expected_append_quote']), 30)}")
        times = expected.get("expected_times")
        if isinstance(times, list) and times:
            parts.append(f"times={len(times)}")
        return "；".join(parts)
    if feature == "replay":
        cards = case.get("expected_cards")
        excl = case.get("expected_excluded_msg_ids")
        n_cards = len(cards) if isinstance(cards, list) else 0
        n_excl = len(excl) if isinstance(excl, list) else 0
        return f"期望卡 {n_cards} 张 / 期望排除 {n_excl} 条"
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
    elif feature == "attach":
        head = case.get("head")
        cand = case.get("candidate")
        head_text = str(head.get("content") or "") if isinstance(head, dict) else ""
        cand_text = str(cand.get("content") or "") if isinstance(cand, dict) else ""
        text = f"[头卡]{head_text} ← [候选]{cand_text}"
    elif feature == "replay":
        messages = case.get("messages")
        texts = [
            str(m.get("content") or "")
            for m in (messages if isinstance(messages, list) else [])
            if isinstance(m, dict)
        ]
        text = " / ".join(part for part in texts if part)
    else:
        message = case.get("message")
        text = str(message.get("content") or "") if isinstance(message, dict) else ""
    return _truncate(text)


def _format_message_block(message: Any, header: str) -> list[str]:
    """交互核对用：完整展示一条消息/卡片（不截断正文）。"""
    lines = [f"  {header}"]
    if not isinstance(message, dict):
        lines.append("    （非对象）")
        return lines
    title = message.get("title")
    if title:
        lines.append(f"    标题：{title}")
    key_info = message.get("key_info")
    if key_info:
        lines.append(f"    关键词：{key_info}")
    content = str(message.get("content") or "")
    if content == "":
        lines.append("    内容：（空）")
    else:
        content_lines = content.splitlines()
        lines.append(f"    内容：{content_lines[0]}")
        for extra_line in content_lines[1:]:
            lines.append(f"      {extra_line}")
    meta: list[str] = []
    for field, name in (
        ("sender_name", "发送者"),
        ("group_name", "群名"),
        ("timestamp", "时间"),
        ("msg_id", "消息 id"),
    ):
        value = message.get(field)
        if field == "timestamp":
            if value in (None, ""):
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if value <= 0:
                    continue
                try:
                    readable = time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(float(value))
                    )
                except (OverflowError, OSError, ValueError):
                    readable = ""
                meta.append(f"{name}={readable}（{value}）" if readable else f"{name}={value}")
            else:
                meta.append(f"{name}={value}")
            continue
        if value not in (None, ""):
            meta.append(f"{name}={value}")
    if meta:
        lines.append("    " + " ".join(meta))
    image_urls = message.get("image_urls")
    if isinstance(image_urls, list) and image_urls:
        lines.append("    图片：" + "、".join(str(url) for url in image_urls))
    article_url = message.get("article_url")
    if article_url:
        lines.append(f"    文章：{article_url}")
    reply_to = message.get("reply_to_msg_id")
    reply_quote = message.get("reply_quote")
    if reply_to or reply_quote:
        lines.append(
            f"    引用：reply_to={reply_to or '—'}；摘录={reply_quote or '—'}"
        )
    burst_ids = message.get("burst_msg_ids")
    if message.get("is_burst") or (isinstance(burst_ids, list) and len(burst_ids) > 1):
        lines.append(f"    连发成员：{burst_ids or '（已聚合）'}")
    for key in ("start", "end", "extra_times", "member_msg_ids"):
        if message.get(key):
            lines.append(f"    {key}：{json.dumps(message[key], ensure_ascii=False)}")
    return lines


def render_case_detail(feature: str, case: dict[str, Any]) -> str:
    """交互核对用的单条候选详情：完整输入、期望、来源与内容摘要。

    与核对清单的 80 字预览不同，人工核对需要看到完整正文与全部期望字段
    （尤其 classify 的多条消息与 times），否则只能靠打开源文件对照。
    """
    lines: list[str] = [
        f"功能：{feature}",
        f"id：{case.get('id')}",
        f"说明：{case.get('note') or '（无）'}",
        (
            f"来源：origin={case.get('origin') or '未标'}，"
            f"source_kind={_source_kind_of(case)}，"
            f"batch_fingerprint={case.get('batch_fingerprint') or '—'}"
        ),
        f"摘要：sha256:{case_content_digest(case)}",
    ]
    if case.get("session_cluster"):
        lines.append(f"会话簇：{case['session_cluster']}")
    if feature == "classify":
        if case.get("mode"):
            lines.append(f"切片 mode：{case['mode']}")
        context = case.get("context")
        if isinstance(context, list) and context:
            lines.append(f"只读上下文 context（{len(context)} 条）：")
            for index, ctx_msg in enumerate(context):
                lines.extend(_format_message_block(ctx_msg, f"ctx[{index}]"))
        messages = case.get("messages")
        message_list = messages if isinstance(messages, list) else []
        lines.append(f"消息（{len(message_list)} 条）：")
        for index, message in enumerate(message_list):
            lines.extend(_format_message_block(message, f"[{index}]"))
        expected = case.get("expected")
        expected_list = expected if isinstance(expected, list) else []
        if not expected_list:
            lines.append("期望：（无；全部消息视为闲聊/噪声）")
        else:
            lines.append("期望：")
            for item in expected_list:
                if not isinstance(item, dict):
                    lines.append(f"  - {item!r}")
                    continue
                fields = [
                    f"index={item.get('index')}",
                    f"分类={item.get('category') or '—'}",
                ]
                if item.get("subject"):
                    fields.append(f"主体={item['subject']}")
                if item.get("start"):
                    fields.append(f"start={item['start']}")
                if item.get("end"):
                    fields.append(f"end={item['end']}")
                times = item.get("times")
                if isinstance(times, list) and times:
                    rendered: list[str] = []
                    for point in times:
                        if isinstance(point, dict):
                            label = point.get("label") or ""
                            suffix = f"（{label}）" if label else ""
                            rendered.append(
                                f"{point.get('type')}={point.get('time')}{suffix}"
                            )
                        else:
                            rendered.append(str(point))
                    fields.append("times=[" + "；".join(rendered) + "]")
                lines.append("  - " + " ".join(fields))
            lines.append("  （expected 之外的 index 视为闲聊/噪声）")
    elif feature == "dedup":
        items = case.get("items")
        item_list = items if isinstance(items, list) else []
        lines.append(f"历史卡片 items（{len(item_list)} 张）：")
        for index, item in enumerate(item_list):
            lines.extend(_format_message_block(item, f"[{index}]"))
        lines.extend(_format_message_block(case.get("query"), "query（新消息）"))
        lines.append(f"期望：{_expected_summary(feature, case)}")
    elif feature == "merge":
        lines.extend(_format_message_block(case.get("head"), "head（先出现）"))
        lines.extend(_format_message_block(case.get("tail"), "tail（后出现）"))
        lines.append(f"期望：{_expected_summary(feature, case)}")
    elif feature == "attach":
        lines.append(f"是否引用头卡：{'是' if case.get('is_reply_to_head') else '否'}")
        lines.extend(_format_message_block(case.get("head"), "head（活跃头卡）"))
        lines.extend(_format_message_block(case.get("candidate"), "candidate（后续消息）"))
        pool = case.get("candidate_pool")
        if isinstance(pool, list) and pool:
            lines.append(f"候选头卡池 candidate_pool（{len(pool)} 张）：")
            for idx, card in enumerate(pool):
                lines.extend(_format_message_block(card, f"pool[{idx}]"))
        lines.append("三层期望：" + json.dumps(case.get("expected") or {}, ensure_ascii=False, sort_keys=True))
    elif feature == "replay":
        messages = case.get("messages")
        message_list = messages if isinstance(messages, list) else []
        lines.append(f"正序消息流（{len(message_list)} 条）：")
        for index, message in enumerate(message_list):
            lines.extend(_format_message_block(message, f"[{index}]"))
        for index, card in enumerate(case.get("expected_cards") or []):
            lines.append(f"期望卡 [{index}]：{json.dumps(card, ensure_ascii=False, sort_keys=True)}")
        lines.append("期望排除成员：" + json.dumps(case.get("expected_excluded_msg_ids") or [], ensure_ascii=False))
    else:
        lines.extend(_format_message_block(case.get("message"), "message"))
        if case.get("old_title"):
            lines.append(f"  old_title：{case['old_title']}")
        if case.get("key_info"):
            lines.append(f"  key_info：{case['key_info']}")
        lines.append(f"期望：{_expected_summary(feature, case)}")
    return "\n".join(lines)


def build_review_sheet(
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
    *,
    cases_dir: Path | None = None,
    ambiguous: dict[str, list[str]] | None = None,
    features: list[str] | None = None,
    replay_candidates: Path | None = None,
) -> str:
    """生成人工核对清单（Markdown 文本；只读，不落盘）。

    `cases_dir` 非空时把实际候选目录写进审批命令：用 `--cases-dir` 生成的清单
    照抄命令审批时，不带上该目录会去翻默认目录、白名单里的 id 反被判未知；
    `ambiguous` 非空时单独列出重复 id，审批提到它们会整批拒绝，避免核对的是
    一条、标注的是另一条（回归见 test_review_sheet_lists_ambiguous_ids 与
    test_review_sheet_includes_cases_dir_in_approval_command）。
    """
    by_feature: dict[str, list[tuple[str, dict[str, Any]]]] = {
        feature: [] for feature in _ALL_REVIEW_FEATURES
    }
    for case_id, (feature, case) in candidates.items():
        by_feature[feature].append((case_id, case))
    approve_cmd = "python scripts/mark_benchmark_manual.py --approve <ids-file>"
    interactive_cmd = "python scripts/mark_benchmark_manual.py --interactive"
    if replay_candidates is not None:
        approve_cmd += f' --replay-candidates "{replay_candidates}"'
        interactive_cmd += f' --replay-candidates "{replay_candidates}"'
    elif cases_dir is not None:
        approve_cmd += f' --cases-dir "{cases_dir}"'
        interactive_cmd += f' --cases-dir "{cases_dir}"'
    if features:
        feature_args = " ".join(
            f"--feature {feature}" for feature in dict.fromkeys(features)
        )
        approve_cmd += f" {feature_args}"
        interactive_cmd += f" {feature_args}"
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
    for feature in _ALL_REVIEW_FEATURES:
        meta = sources.get(feature)
        if meta is not None:
            lines.append(f"- {meta['path']}")
    lines.extend(
        [
            "",
            (
                "核对后把要保留的用例 id 每行一个写进 ids 文件（行首 `#` 为注释，"
                "`#` 出现在其它位置按字面 id 保留）；可把 id 与该条的「摘要」写在"
                "同一行（`<id> sha256:<摘要>`），审批时逐条核对摘要，候选内容被"
                "重新导出覆盖则整批拒绝，再执行："
            ),
            "",
            "```bash",
            approve_cmd,
            "```",
            "",
            (
                "也可以交互式逐条核对：终端会显示每条候选的完整输入、期望与摘要，"
                "按 `y` 通过 / `n` 不通过 / `s` 跳过 / `x` 放弃并退出 / `q` 结束"
                "并保存（每条通过仍需人工显式确认，可用 `--feature` 限定功能、"
                "`--limit N` 限制本轮条数；已标注且内容未变的用例默认跳过；按 `n` "
                "会追问数字状态码与可选备注并记入 `rejections.jsonl`，可用 "
                "`--list-rejections` 查看）："
            ),
            "",
            "```bash",
            interactive_cmd,
            "```",
            "",
        ]
    )
    if ambiguous:
        lines.extend(
            [
                "## 歧义 id（不可审批）",
                "",
                (
                    "以下 id 在候选中出现多次（不同来源或内容），ids 文件只有裸 id、"
                    "无法确定核对的是哪一条；审批提到它们会整批拒绝。请先在网页"
                    "清理候选、或按来源区分后重新导出："
                ),
                "",
            ]
        )
        for case_id, labels in ambiguous.items():
            lines.append(f"- `{case_id}` — {' / '.join(labels)}")
        lines.append("")
    for feature in _ALL_REVIEW_FEATURES:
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
            lines.append(f"  - 摘要：`sha256:{case_content_digest(case)}`")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ── ids 文件与人工核对集 ──


def parse_ids_file(
    path: Path, known_ids: set[str] | None = None
) -> list[tuple[str, str | None]]:
    """解析 ids 文件：每行一个 id（行首 `#` 为注释）；可附 `sha256:<摘要>`。

    返回 (id, 摘要或 None) 列表，保序去重。两条明确的解析规则：

    - 只有**行首** `#` 是注释。以前把 `#` 起至行尾都当注释，id 里的 `#`（如
      `case-a#2`）会被截成另一个合法 id（`case-a`）并被标注错用例；现在其它
      位置的 `#` 按字面保留，行尾 `# 注释` 会变成未知 id 整批拒绝，不会静默
      改标别的用例。回归见 test_parse_ids_file_full_line_comments_and_hash_ids
      与 test_approve_id_with_hash_marks_literal_case。
    - 行尾 `sha256:<16 位十六进制>` 是内容摘要，不是 id 的一部分。整行本身若
      恰是已知 id（`known_ids`），按字面 id 处理，避免把合法 id 拆成摘要。
      同一 id 出现多次但摘要不一致时拒绝：无法确定核对的是哪一版。
    """
    text = path.read_text(encoding="utf-8-sig")
    entries: dict[str, str | None] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line != raw_line:
            raise SafetyError("ids 文件中的用例行带首尾空白，不能自动裁剪后批准其它 ID")
        case_id = line
        digest: str | None = None
        if known_ids is None or line not in known_ids:
            matched = _DIGEST_RE.match(line)
            if matched:
                case_id = matched.group("id").strip()
                digest = matched.group("digest")
        if not case_id:
            continue
        if case_id in entries:
            if entries[case_id] != digest:
                raise SafetyError(
                    f"ids 文件里 id {case_id} 出现多次且内容摘要不一致，"
                    "无法确定核对的是哪一版，拒绝审批：请重新核对后重写 ids 文件"
                )
            continue
        entries[case_id] = digest
    return list(entries.items())


def build_manual_case(feature: str, source_case: dict[str, Any]) -> dict[str, Any]:
    """校验并构造人工核对用例：硬拒非 real 来源，固化 origin=manual / source_kind=real。"""
    from briefdesk.plugins.benchmark.schema import DatasetError
    from briefdesk.plugins.benchmark.store import validate_case

    if "feature" in source_case and source_case["feature"] != feature:
        raise DatasetError("候选显式 feature 与审批入口冲突")
    if not _valid_case_id(source_case.get("id")):
        raise DatasetError("用例 ID 必须是非空且无首尾空白的字符串")
    sk = _source_kind_of(source_case)
    if sk != "real":
        raise DatasetError(
            f"拒绝写入人工核对集：source_kind={sk!r}（仅允许 source_kind='real' 进入验收分母）"
        )
    validated = validate_case(feature, source_case)
    validated["origin"] = "manual"
    validated["source_kind"] = "real"
    return validated


def manual_path(manual_dir: Path, feature: str) -> Path:
    """某功能的人工核对集文件路径（CLI 文件模式优先读 `<feature>.json`）。"""
    return manual_dir / f"{feature}.json"


def _validate_existing_cases(
    feature: str, cases: list[Any], path: Path
) -> None:
    """既有核对集逐条校验：缺 id/重复 id/主体非法一律拒绝合并覆盖。

    静默过滤（旧实现会丢掉缺 id 的条目）等于在用户不知情时删数据；把非法项
    原样写回又会让基准加载链在后端报错。这里选择整批拒绝，让用户先处理文件。
    """
    from briefdesk.plugins.benchmark.store import parse_cases_with_errors

    seen: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise SafetyError(
                f"既有手工核对集第 {index} 条不是对象，拒绝合并覆盖：{path}"
            )
        case_id = case.get("id")
        if not _valid_case_id(case_id):
            raise SafetyError(
                f"既有手工核对集第 {index} 条缺合法 id，拒绝合并覆盖：{path}"
            )
        if case_id in seen:
            raise SafetyError(
                f"既有手工核对集存在重复 id {case_id}，拒绝合并覆盖：{path}"
            )
        seen.add(case_id)
    _parsed, errors = parse_cases_with_errors(feature, cases)
    if errors:
        raise SafetyError(
            "既有手工核对集用例校验失败，拒绝合并覆盖："
            + f"{path}\n" + "\n".join(errors)
        )


def _read_manual_payload(manual_dir: Path, feature: str) -> dict[str, Any] | None:
    """读既有人工核对集原始 JSON（缺失返回 None；坏文件/结构非法拒绝合并覆盖）。"""
    path = manual_path(manual_dir, feature)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        raise SafetyError(
            f"既有手工核对集不可读，拒绝合并覆盖（请手工修复或先备份后删除）："
            f"{path}（{e}）"
        ) from e
    if not isinstance(raw, dict) or not isinstance(raw.get("cases"), list):
        raise SafetyError(f"既有手工核对集结构非法（缺 cases 数组）：{path}")
    return raw


def read_manual_cases(manual_dir: Path, feature: str) -> list[dict[str, Any]]:
    """读既有手工核对集（缺失返回空）；坏文件/坏用例拒绝合并覆盖。"""
    raw = _read_manual_payload(manual_dir, feature)
    if raw is None:
        return []
    cases = raw["cases"]
    _validate_existing_cases(feature, cases, manual_path(manual_dir, feature))
    return [dict(case) for case in cases]


def read_manual_categories(manual_dir: Path, feature: str) -> list[Any] | None:
    """读既有核对集声明的类别配置（缺失/非列表返回 None）。

    候选导出不带 categories（网页导出只写 feature/description/cases），合并写时
    只取本次候选配置会让既有自定义类别配置凭空消失，下次评测按默认类别跑、
    期望类别对不上。保留规则：候选未声明 → 沿用既有；两边都声明且配置不同 →
    拒绝合并（避免在未核对的类别配置下继续评测旧用例）。回归见
    test_approve_preserves_existing_categories_when_candidate_omits 与
    test_approve_conflicting_categories_rejected。
    """
    raw = _read_manual_payload(manual_dir, feature)
    if raw is None:
        return None
    categories = raw.get("categories")
    return categories if isinstance(categories, list) else None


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


# ── 类别配置与待写数据集校验 ──


def _declared_categories(meta: dict[str, Any] | None) -> list[Any] | None:
    """候选数据集声明的类别配置（非空列表才算声明；缺失/空返回 None）。"""
    if not meta:
        return None
    categories = meta.get("categories")
    return categories if isinstance(categories, list) and categories else None


def _load_source_reviews(
    manual_dir: Path,
    candidates: dict[str, tuple[str, dict[str, Any]]],
    ambiguous: dict[str, list[str]],
    *,
    review_features: set[str],
) -> dict[tuple[str, str], tuple[str, str, str]]:
    """只采信有效最新规范审计，返回源 ID 到最终 ID、源摘要与最终摘要。"""
    from briefdesk.plugins.benchmark.schema import canonical_case_digest
    from scripts.eval_denominators import load_audit_digests

    path = manual_dir / _AUDIT_LOG_NAME
    if not path.exists():
        return {}
    latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    _, _legacy, corrupted = load_audit_digests([path], latest_rows=latest)
    if corrupted:
        raise SafetyError("人工审计日志损坏，请检查最终 ID 集合与内容摘要是否一致，修复后重审")
    # 整份日志仍需校验；只有本轮涉及的功能能用当前候选快照证明归属。
    visible: dict[tuple[str, str], set[str]] = {}
    for cid, (feature, case) in candidates.items():
        if feature in review_features:
            visible.setdefault((feature, case_content_digest(case)), set()).add(cid)
    result: dict[tuple[str, str], tuple[str, str, str]] = {}
    existing: dict[str, dict[str, dict[str, Any]]] = {}
    active_claims: dict[tuple[str, str], tuple[str, bool]] = {}
    previous_row = None
    for (feature, fid, digest), row in latest.items():
        if row is not previous_row:
            originals = row.get("original_ids", {})
            if not isinstance(originals, dict) or not originals.keys() <= row["content_digests"].keys():
                raise SafetyError("最新人工审计的原始 ID 映射键不属于本行最终集合")
            previous_row = row
        sources = row.get("source_digests")
        source_digest = sources.get(fid) if isinstance(sources, dict) else None
        if not isinstance(source_digest, str) or not re.fullmatch(r"[0-9a-f]{16}", source_digest):
            raise SafetyError("最新人工审计缺少合法源摘要，不能确认最终目标归属")
        if feature not in existing:
            existing[feature] = {case["id"]: case for case in read_manual_cases(manual_dir, feature)}
        current = existing[feature].get(fid)
        parents = current.get("parent_case_ids", []) if current is not None else []
        actions = row.get("actions")
        action = actions.get(fid) if isinstance(actions, dict) else None
        if fid in originals:
            original = originals[fid]
            if not _valid_case_id(original) or original == fid:
                raise SafetyError("最新人工审计的原始 ID 非法或指向自身，不能确认最终目标归属")
            if current is not None and original not in parents:
                raise SafetyError("最新人工审计的原始 ID 与已核定父血缘不一致")
            if action == "approve":
                raise SafetyError("最新人工审计的原始 ID 映射与未编辑审批矛盾")
        else:
            original = fid
        if feature in review_features and current is not None and parents and action != "approve":
            candidate = candidates.get(original)
            matches = visible.get((feature, source_digest), set())
            # 父列表保留了继承血缘，顺序不证明来源。多父或省略映射时，
            # 必须由唯一的原候选摘要作证；单父也不得覆盖指向其他候选的摘要。
            stale_single = not matches and original != fid and set(parents) == {original}
            if (
                not candidate or original in ambiguous or candidate[0] != feature
                or candidate[1].get("id") != original
                or candidate[1].get("feature", feature) != feature
                or _source_kind_of(candidate[1]) != "real"
                or (matches != {original} and not stale_single)
            ):
                raise SafetyError("最新人工审计的原始 ID 与源摘要无法唯一确认带父血缘的编辑目标归属")
            # 单父的源内容允许更新，但换头不能改变附着候选消息的身份。
            if feature == "attach":
                message = candidate[1].get("candidate")
                final_message = current["candidate"]
                if (
                    not isinstance(message, dict)
                    or message.get("source", "bench") != final_message.get("source", "bench")
                    or message.get("msg_id") != final_message["msg_id"]
                ):
                    raise SafetyError("最新人工审计的原始 ID 与最终附着候选消息不一致")
        active = current is not None and canonical_case_digest(feature, current) == digest
        key = (feature, original)
        previous_claim = active_claims.get(key)
        if previous_claim and previous_claim[0] != fid and previous_claim[1] and active:
            raise SafetyError("同一源存在多份有效最终核定记录，拒绝自动选取或覆盖")
        if previous_claim is None or active or not previous_claim[1]:
            result[key] = (fid, source_digest, digest)
            active_claims[key] = (fid, active)
    return result


def _validate_dataset_payload(payload: dict[str, Any], path: Path) -> None:
    """按基准加载链的顶层模型校验待写数据集（写盘前最后一道闸）。

    用例主体在合并前已逐条校验，但 `categories` 等顶层字段此前只检查「是非空
    列表」：`"categories": [null]` 能过这项检查、被写入，下次基准加载直接失败。
    这里用加载侧同一个 `DatasetFile` 校验，非法即整批拒绝、不写数据与 audit
    （回归见 test_approve_rejects_invalid_categories_payload）。
    """
    from pydantic import ValidationError

    from briefdesk.plugins.benchmark.schema import DatasetFile, ReplayDatasetFile

    try:
        if payload.get("feature") == "replay":
            ReplayDatasetFile.model_validate(payload)
        else:
            DatasetFile.model_validate(payload)
    except ValidationError as e:
        raise SafetyError(
            f"待写入数据集未通过基准加载模型校验，拒绝写入（{path}）：\n{e}"
        ) from e


# ── 批量原子写（暂存 → 替换 → 失败回滚）──


def _unique_temp_path(target: Path) -> Path:
    """目标同目录下的唯一临时文件（避免多实例共用固定 `.tmp` 互相覆盖）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    os.close(fd)
    return Path(name)


def _write_bytes_atomic(
    path: Path, data: bytes, leftovers: list[Path] | None = None
) -> None:
    """同目录临时文件写好后 `os.replace` 目标：不截断共享 inode 的硬链接。

    直接 `write_text` 会改写目标 inode，目标若被硬链到工作区文件（`--review-sheet`
    的路径只校验目录归属，挡不住这种别名），写清单会连带改写工作区文件。替换
    目录项只更新目标这个名字，其它硬链接仍指向旧 inode。
    写入/替换失败时清理自己创建的临时文件；清理也失败时把临时路径追加到
    `leftovers`，让调用方如实报告（回归见 test_rollback_temp_file_cleanup_failure_reported
    与 test_review_sheet_hardlink_does_not_truncate_other_link）。
    """
    tmp = _unique_temp_path(path)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            if leftovers is not None:
                leftovers.append(tmp)
        raise


def _stage_writes(payloads: list[tuple[Path, bytes]]) -> list[tuple[Path, Path, bytes | None]]:
    """把全部目标写成唯一临时文件；返回 (目标, 临时文件, 旧内容或 None)。

    暂存阶段就做完全部路径检查与旧内容备份：任何一项失败都在落盘前清理临时
    文件，不产生半批写入。每个临时路径**创建后立即登记**再写入——否则写入
    中途失败（部分字节已落盘）时该文件不在清理清单里，会残留 `.tmp` 而错误
    却宣称「已清理」。
    """
    staged: list[tuple[Path, Path, bytes | None]] = []
    try:
        for path, data in payloads:
            _ensure_safe_write_path(path, "输出文件")
            previous = path.read_bytes() if path.exists() else None
            tmp = _unique_temp_path(path)
            staged.append((path, tmp, previous))
            tmp.write_bytes(data)
    except (OSError, SafetyError) as cause:
        leftovers = _discard_staged(staged)
        raise WriteFailure(cause, leftovers) from cause
    return staged


def _discard_staged(staged: list[tuple[Path, Path, bytes | None]]) -> list[Path]:
    """清理全部暂存文件；返回清理失败（仍残留）的路径。"""
    leftovers: list[Path] = []
    for _path, tmp, _previous in staged:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            leftovers.append(tmp)
    return leftovers


def _restore_file(
    path: Path, previous: bytes | None, leftovers: list[Path] | None = None
) -> None:
    """把目标恢复到提交前内容（不存在则删除）。

    恢复走同目录临时文件 + 替换；替换失败时清理自己创建的临时文件，清理也失败
    才记入 `leftovers`——回滚失败的错误必须如实点名残留临时文件，不能让「回滚
    未完成」的提示漏掉它（回归见 test_rollback_temp_file_cleanup_failure_reported）。
    """
    if previous is None:
        path.unlink(missing_ok=True)
        return
    _write_bytes_atomic(path, previous, leftovers)


def _write_manifest(recovery_dir: Path, manifest: list[dict[str, Any]]) -> None:
    (recovery_dir / "manifest.json").write_text(
        json.dumps({"targets": manifest}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _persist_recovery_material(
    staged: list[tuple[Path, Path, bytes | None]], parent: Path
) -> Path:
    """替换前把旧内容、待提交新内容与恢复清单持久化到用户数据目录。

    回滚发生在进程内存里并不可靠：进程被终止、二次恢复失败或 finally 清掉
    暂存文件后，旧内容/待提交内容就只存在于已消失的内存里。替换前先落恢复包，
    回滚未完成时保留并让调用方把路径报给操作者，是「不谎称已回滚」的前提。
    复制/写清单失败时清理半成品包并把异常抛给调用方（尚未替换任何目标）。
    恢复目录创建失败同样走 `WriteFailure`：暂存文件由 `_commit_writes` 统一
    清理并报告残留，不能抛出裸 `OSError` 让调用方误以为「暂存已清理」——目录
    配额耗尽正是 `/tmp` 或数据目录满时最常见的失败形态（回归见
    test_recovery_dir_creation_failure_cleans_staged）。
    """
    try:
        recovery_dir = Path(tempfile.mkdtemp(prefix=".rollback-", dir=parent))
    except OSError as cause:
        raise WriteFailure(cause, []) from cause
    try:
        manifest: list[dict[str, Any]] = []
        for index, (path, tmp, previous) in enumerate(staged):
            entry: dict[str, Any] = {
                "target": str(path),
                "backup": None,
                "pending": None,
            }
            if previous is not None:
                backup_name = f"{index:02d}-old-{path.name}"
                (recovery_dir / backup_name).write_bytes(previous)
                entry["backup"] = backup_name
            # 待提交的新内容也留一份：替换失败时 finally 会删掉暂存文件，恢复包
            # 里只有旧内容的话，操作者就看不到「本来要写什么」。复制失败必须
            # 在替换前拒绝整批——吞掉它会让恢复包与 CHANGELOG 承诺不一致。
            pending_name = f"{index:02d}-new-{path.name}"
            shutil.copyfile(tmp, recovery_dir / pending_name)
            entry["pending"] = pending_name
            manifest.append(entry)
        _write_manifest(recovery_dir, manifest)
    except OSError as cause:
        # 半成品恢复包必须清理；清理失败时把真实残留路径交给调用方报告，
        # 不能静默宣称已清理。
        try:
            shutil.rmtree(recovery_dir)
        except OSError:
            raise WriteFailure(cause, [recovery_dir]) from cause
        raise WriteFailure(cause, []) from cause
    return recovery_dir


def _commit_writes(
    staged: list[tuple[Path, Path, bytes | None]], recovery_parent: Path
) -> list[Path]:
    """逐个替换目标；任一替换失败回滚已替换文件，避免「写了一半」的状态。

    替换前先把旧内容、待提交内容与恢复清单持久化（失败则整体拒绝并清理）；
    回滚成功才清理恢复包。回滚本身也可能失败（磁盘故障、目标被占用）：此时
    保留恢复包、收集未恢复目标并抛 `WriteBatchError`，由调用方如实报告
    「回滚未完成」并给出恢复材料路径——不能无条件宣称已回滚。

    返回值为「收尾清理未完成、仍残留」的路径（成功提交后恢复包删不掉时由
    调用方警告；失败路径的残留经 `WriteBatchError.leftovers` 报告）。
    """
    try:
        recovery_dir = _persist_recovery_material(staged, recovery_parent)
    except WriteFailure as failure:
        # 恢复包半成品已在 _persist_recovery_material 里按实际结果报告；
        # 这里再清暂存文件并把清理失败并入同一份残留清单。
        failure.leftovers.extend(_discard_staged(staged))
        raise
    committed: list[tuple[Path, bytes | None]] = []
    try:
        for path, tmp, previous in staged:
            os.replace(tmp, path)
            committed.append((path, previous))
    except OSError as cause:
        rollback_failed: list[Path] = []
        # 回滚自己的临时文件清理失败也要报告（不能只报「回滚未完成」却把
        # `.tmp` 留在用户数据目录里说不清来源）。
        rollback_leftovers: list[Path] = []
        for path, previous in reversed(committed):
            try:
                _restore_file(path, previous, rollback_leftovers)
            except OSError:
                rollback_failed.append(path)
        leftovers = rollback_leftovers + _discard_staged(staged)
        if rollback_failed:
            # 回滚未完成：恢复包是刻意保留的恢复材料，不作为清理失败项
            raise WriteBatchError(
                cause, rollback_failed, recovery_dir, leftovers
            ) from cause
        # 回滚成功：清理恢复包；清理失败必须如实报告残留
        try:
            shutil.rmtree(recovery_dir)
        except OSError:
            leftovers.append(recovery_dir)
        raise WriteBatchError(cause, [], None, leftovers) from cause
    else:
        cleanup_leftovers: list[Path] = []
        try:
            shutil.rmtree(recovery_dir)
        except OSError:
            cleanup_leftovers.append(recovery_dir)
        return cleanup_leftovers
    finally:
        _discard_staged(staged)


def _json_payload_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


# ── 清单输出与默认目录 ──


def _ensure_review_sheet_safe(
    review_path: Path,
    cases_dir: Path,
    manual_dir: Path,
    replay_candidates: Path | None = None,
) -> None:
    """核对清单目标不能覆盖任何源用例文件/既有核对集/审计日志。

    源文件集合取 `_source_paths(cases_dir)`（目录下全部 `<feature>.fromweb.json`，
    含不可读/坏文件），而不是解析成功的 `sources`——坏源文件同样可能是指向清单
    目标的符号链接/硬链接，只保护成功解析的那几份会漏掉「写清单改变坏源文件
    读到的字节」这条路径。
    """
    _ensure_safe_write_path(review_path, "核对清单")
    if is_within(review_path, cases_dir):
        raise SafetyError(
            f"核对清单不能写进候选目录（可能截断/覆盖源用例文件）：{review_path}"
        )
    _ensure_within_data_root(review_path, "核对清单")
    for source in _source_paths(cases_dir, replay_candidates):
        if _same_entity(review_path, source):
            raise SafetyError(
                "核对清单路径与源用例文件是同一实体（符号链接/硬链接/路径别名），"
                f"拒绝写入：{review_path} ↔ {source}"
            )
    protected = [manual_path(manual_dir, feature) for feature in _ALL_REVIEW_FEATURES]
    protected.append(manual_dir / _AUDIT_LOG_NAME)
    protected.append(rejection_log_path(manual_dir))
    for item in protected:
        if _same_entity(review_path, item):
            raise SafetyError(f"核对清单路径与受保护文件重合，拒绝写入：{item}")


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


def rejection_log_path(manual_dir: Path) -> Path:
    """拒绝记录 JSONL 路径：与人工核对集同目录，随 --manual-dir 迁移。"""
    return manual_dir / _REJECTION_LOG_NAME


def _format_rejection_codes(codes: Any) -> str:
    """拒绝状态码的展示文本：空列表显示「—」，多个码用逗号分隔。"""
    if not isinstance(codes, list) or not codes:
        return "—"
    return ",".join(str(code) for code in codes)


def _format_rejection_code_table() -> str:
    """不通过状态码表（交互式 n 分支首次询问与 `?` 查看时打印）。"""
    lines = ["不通过状态码（可多选，空格或逗号分隔）："]
    for group, items in _REJECTION_CODE_GROUPS:
        rendered = "；".join(f"{code} {label}" for code, label in items)
        lines.append(f"  {group}：{rendered}")
    return "\n".join(lines)


def _parse_rejection_codes(raw: str) -> list[int]:
    """解析多个数字状态码；空输入返回 []，非法/未知码抛 ValueError。"""
    text = raw.strip()
    if not text:
        return []
    codes: list[int] = []
    invalid: list[str] = []
    for token in _REJECTION_CODE_SPLIT_RE.split(text):
        if not token:
            continue
        if token not in _REJECTION_CODE_STRS:
            invalid.append(token)
            continue
        code = int(token)
        if code not in codes:
            codes.append(code)
    if invalid:
        raise ValueError("、".join(invalid))
    return codes


def load_rejections(manual_dir: Path) -> list[dict[str, Any]]:
    """读取拒绝记录 JSONL（缺失返回空；坏文件/坏行拒绝放行）。"""
    path = rejection_log_path(manual_dir)
    if not path.exists():
        return []
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise SafetyError(f"拒绝记录不可读：{path}（{e}）") from e
    records: list[dict[str, Any]] = []
    for lineno, raw in enumerate(text.split("\n"), 1):
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as e:
            raise SafetyError(
                f"拒绝记录第 {lineno} 行不是合法 JSON：{path}（{e}）"
            ) from e
        if not isinstance(obj, dict):
            raise SafetyError(f"拒绝记录第 {lineno} 行不是对象：{path}")
        feature = obj.get("feature")
        case_id = obj.get("id")
        codes = obj.get("codes")
        note = obj.get("note", "")
        source = obj.get("source")
        digest = obj.get("content_digest")
        ts = obj.get("ts")
        if (
            feature not in _ALL_REVIEW_FEATURES
            or not isinstance(case_id, str)
            or not case_id
            or not isinstance(codes, list)
            or not all(
                isinstance(code, int) and not isinstance(code, bool) for code in codes
            )
            or not isinstance(note, str)
            or not isinstance(source, str)
            or not isinstance(digest, str)
            or not isinstance(ts, str)
        ):
            raise SafetyError(f"拒绝记录第 {lineno} 行结构非法：{path}")
        records.append(obj)
    return records


def _list_rejections(
    manual_dir: Path, features: list[str] | None = None
) -> int:
    """只读列出拒绝记录，并标注该用例当前是否已进入人工核对集。"""
    try:
        records = load_rejections(manual_dir)
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    if features:
        selected = set(features)
        records = [record for record in records if record["feature"] in selected]
    if not records:
        print(f"没有拒绝记录（{rejection_log_path(manual_dir)}）")
        return 0
    approved: dict[str, set[str] | None] = {}
    for feature in sorted({str(record["feature"]) for record in records}):
        try:
            approved[feature] = {
                str(case["id"]) for case in read_manual_cases(manual_dir, feature)
            }
        except SafetyError as e:
            approved[feature] = None
            print(
                f"警告：无法读取人工核对集判断是否已通过：{e}",
                file=sys.stderr,
            )
    print(f"拒绝记录 {len(records)} 条（{rejection_log_path(manual_dir)}）：")
    for record in records:
        feature = str(record["feature"])
        case_id = str(record["id"])
        approved_ids = approved.get(feature)
        if approved_ids is None:
            status = "状态未知"
        elif case_id in approved_ids:
            status = "已通过"
        else:
            status = "未通过"
        print(
            f"- {record.get('ts', '')} {feature} {case_id} [{status}] "
            f"状态码={_format_rejection_codes(record.get('codes'))} "
            f"摘要={record.get('content_digest', '—')} "
            f"来源={record.get('source', '—')}"
        )
        note = str(record.get("note") or "")
        if note:
            print(f"  备注：{note}")
    return 0


def _print_inventory(
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
    ambiguous: dict[str, list[str]],
    review_sheet: str | None,
    *,
    cases_dir: Path,
    manual_dir: Path,
    features: list[str] | None = None,
    replay_candidates: Path | None = None,
) -> int:
    """默认动作：生成核对清单并只打印（不写任何文件，除非显式 --review-sheet）。"""
    sheet = build_review_sheet(
        candidates,
        sources,
        cases_dir=cases_dir,
        ambiguous=ambiguous,
        features=features,
        replay_candidates=replay_candidates,
    )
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
        _ensure_review_sheet_safe(
            review_path, cases_dir, manual_dir, replay_candidates
        )
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    # 临时文件 + 替换而不是 write_text：目标可能被硬链到工作区文件，
    # write_text 会截断共享 inode、连带改写工作区。父目录创建（mkdtemp 前的
    # mkdir）也放在受控错误路径里：父路径是普通文件时不该抛 traceback。
    leftovers: list[Path] = []
    try:
        _write_bytes_atomic(review_path, sheet.encode("utf-8"), leftovers)
    except OSError as e:
        residual = (
            "；残留清理未完成（请手工删除）："
            + "、".join(str(path) for path in leftovers)
            if leftovers
            else ""
        )
        print(f"错误：核对清单写入失败：{e}{residual}", file=sys.stderr)
        return 2
    print(f"核对清单已写入：{review_path}")
    return 0


# ── 审批写入（ids 文件与交互式核对共用）──


def _approve_entries(
    entries: list[tuple[str, str | None]],
    *,
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
    ambiguous: dict[str, list[str]],
    cases_dir: Path,
    manual_dir: Path,
    dry_run: bool,
    rejections: list[dict[str, Any]] | None = None,
    edited_cases: dict[str, dict[str, Any]] | None = None,
    replay_candidates: Path | None = None,
) -> int:
    """校验一批显式确认的用例并写入人工核对集、audit 与拒绝记录。

    `entries` 为 `(id, 内容摘要或 None)`；交互式核对与 ids 文件走同一入口，
    保证未知 id、歧义 id、摘要不一致、校验失败、路径别名与回滚语义完全一致。
    `rejections` 为交互式不通过记录；批准项与拒绝记录进同一批暂存/提交，
    任一步失败整体回滚，避免只写了其中一侧。
    """
    from briefdesk.plugins.benchmark.schema import (
        DatasetError,
        canonical_case_digest,
    )

    ids = [case_id for case_id, _digest in entries]
    rejection_records = list(rejections or [])
    edited_map = dict(edited_cases or {})
    if not ids and not rejection_records:
        print("错误：没有要标注的用例", file=sys.stderr)
        return 2

    if not all(_valid_case_id(case_id) for case_id in ids):
        print("错误：原始 ID 必须是非空且无首尾空白的字符串，整批拒绝", file=sys.stderr)
        return 1
    unknown = [case_id for case_id in ids if case_id not in candidates]
    if unknown:
        print(
            f"错误：ids 文件包含 {len(unknown)} 个未知 id，整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for case_id in unknown:
            print(f"  - {case_id}", file=sys.stderr)
        if any("#" in case_id for case_id in unknown):
            print(
                "提示：`#` 只有在行首才是注释；行尾的 `# 注释` 现在按字面 id 处理，"
                "请核对 ids 文件格式。",
                file=sys.stderr,
            )
        return 1

    # 歧义 id：候选里同 id 有多条（cards/recorder 同批同 id、内容不同），裸 id
    # 无法判断人核对的是哪一条。标注错来源会让验收分母失真，只能整批拒绝。
    ambiguous_ids = [case_id for case_id in ids if case_id in ambiguous]
    if ambiguous_ids:
        print(
            f"错误：ids 文件包含 {len(ambiguous_ids)} 个歧义 id（同一 id 对应多个"
            "候选来源，裸 id 无法确定核对的是哪一条），整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for case_id in ambiguous_ids:
            print(f"  - {case_id}：{' / '.join(ambiguous[case_id])}", file=sys.stderr)
        return 1

    # 内容摘要校验：核对后网页重新导出会用同 id 覆盖期望，只比 id 会把没核对过
    # 的新期望标成 manual。没带摘要的 id 无法比对，至少要把风险提示出来。
    missing_digest = [case_id for case_id, digest in entries if digest is None]
    if missing_digest:
        print(
            "警告：以下 id 未附内容摘要（行尾 `sha256:<摘要>`），无法确认核对后"
            "候选内容没有被重新导出覆盖；建议从核对清单整行复制 "
            f"「id sha256:<摘要>」：{'、'.join(missing_digest)}",
            file=sys.stderr,
        )
    changed = [
        case_id
        for case_id, digest in entries
        if digest is not None
        and digest != f"sha256:{case_content_digest(candidates[case_id][1])}"
    ]
    if changed:
        print(
            f"错误：{len(changed)} 条候选内容与核对时的摘要不一致（核对后网页可能"
            "重新导出覆盖了期望），整批拒绝（未写入任何文件）——请重新核对：",
            file=sys.stderr,
        )
        for case_id in changed:
            print(f"  - {case_id}", file=sys.stderr)
        return 1

    # 硬闸门：source_kind != "real"（含 synthetic 与缺省 unknown）一律整批拒绝
    non_real = [
        (case_id, _source_kind_of(edited_map.get(case_id, candidates[case_id][1])))
        for case_id in ids
        if _source_kind_of(edited_map.get(case_id, candidates[case_id][1])) != "real"
    ]
    if non_real:
        print(
            f"错误：{len(non_real)} 条候选不是真实来源（source_kind != 'real'），"
            "禁止进入人工验收分母，整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for cid, sk in non_real:
            hint = "（历史数据未标注来源）" if sk == "unknown" else ""
            print(f"  - {cid}：source_kind={sk}{hint}", file=sys.stderr)
        return 1

    incoming: dict[str, list[dict[str, Any]]] = {
        feature: [] for feature in _ALL_REVIEW_FEATURES
    }
    invalid: list[str] = []
    final_records: list[tuple[str, str, str, dict[str, Any], dict[str, Any], bool]] = []
    seen_final_ids: dict[str, str] = {}
    for case_id in ids:
        feature, source_case = candidates[case_id]
        if source_case.get("id") != case_id:
            invalid.append(f"{case_id}: 原始 ID 与候选自身 ID 不一致")
            continue
        working = edited_map.get(case_id, source_case)
        is_edited = case_id in edited_map
        try:
            if is_edited and feature == "classify":
                # 原始内容摘要只证明候选未变，不能让修正稿掩盖非法的源下标。
                build_manual_case(feature, source_case)
            manual_case = build_manual_case(feature, working)
        except DatasetError as e:
            invalid.append(f"{case_id}: {e}")
            continue
        final_id = manual_case["id"]
        if final_id != case_id and case_id not in manual_case["parent_case_ids"]:
            invalid.append(f"{case_id}: 重新派生的目标缺少原始 ID 父血缘")
            continue
        if final_id in seen_final_ids:
            invalid.append(
                f"{case_id}: 修正后派生 id {final_id!r} 与本批另一条 {seen_final_ids[final_id]!r} 冲突"
            )
            continue
        seen_final_ids[final_id] = case_id
        incoming[feature].append(manual_case)
        final_records.append(
            (case_id, final_id, feature, source_case, manual_case, is_edited)
        )
    if invalid:
        print(
            f"错误：{len(invalid)} 条用例未通过校验，整批拒绝（未写入任何文件）：",
            file=sys.stderr,
        )
        for detail in invalid:
            print(f"  - {detail}", file=sys.stderr)
        return 1

    features = [feature for feature in _ALL_REVIEW_FEATURES if incoming[feature]]
    try:
        selected_sources = _selected_sources(sources, [(feat, orig) for orig, _fid, feat, _src, _mc, _ed in final_records])
    except SafetyError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    sources_used = sorted({Path(str(path)).name for meta in selected_sources.values() for path in meta["paths"]})
    # 先读齐所有既有核对集（坏文件/坏用例在这里暴露，避免写了前一个功能才发现
    # 后一个不可读，留下半批写入）。classify 另读既有类别配置：网页导出不写
    # categories，合并时只能靠既有文件保留自定义类别。
    try:
        existing_by_feature = {
            feature: read_manual_cases(manual_dir, feature) for feature in features
        }
        existing_categories_by_feature: dict[str, list[Any] | None] = {
            feat: read_manual_categories(manual_dir, feat)
            for feat in ("classify", "replay")
            if feat in features
        }
        source_reviews = _load_source_reviews(
            manual_dir, candidates, ambiguous,
            review_features=set(features) | {record["feature"] for record in rejection_records},
        )
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2

    for original, final_id, feature, _source, manual_case, _edited in final_records:
        existing = next((case for case in existing_by_feature[feature] if case["id"] == final_id), None)
        prior = source_reviews.get((feature, original))
        owned_target = False
        if prior is not None:
            previous_id, _source_digest, final_digest = prior
            previous = next((case for case in existing_by_feature[feature] if case["id"] == previous_id), None)
            if previous is not None:
                if canonical_case_digest(feature, previous) != final_digest:
                    print("错误：旧最终核定内容与最新审计不匹配，整批拒绝（未写入任何文件）", file=sys.stderr)
                    return 1
                if final_id != previous_id:
                    print(
                        f"错误：已有核定源 {original!r} 的最终 id 为 {previous_id!r}，"
                        f"再次批准不得改为 {final_id!r}；不支持自动迁移，整批拒绝（未写入任何文件）",
                        file=sys.stderr,
                    )
                    return 1
                owned_target = True
        owners = {key for key, review in source_reviews.items() if key[0] == feature and review[0] == final_id}
        if existing is not None and owners and owners != {(feature, original)}:
            print("错误：最终核定目标由其它源占有，整批拒绝（未写入任何文件）", file=sys.stderr)
            return 1
        if final_id != original and existing is not None and not owned_target:
            print(f"错误：修正后目标 id {final_id!r} 已有不同核定记录，拒绝覆盖（未写入任何文件）", file=sys.stderr)
            return 1

    plans: list[tuple[str, list[dict[str, Any]], int, int, int]] = []
    for feature in features:
        merged, added, updated, unchanged = merge_manual_cases(
            existing_by_feature[feature], incoming[feature]
        )
        plans.append((feature, merged, added, updated, unchanged))

    audit_path = manual_dir / _AUDIT_LOG_NAME
    output_targets = [manual_path(manual_dir, feature) for feature in features]
    if ids:
        output_targets.append(audit_path)
    rejection_path = rejection_log_path(manual_dir)
    if rejection_records:
        output_targets.append(rejection_path)
    # 预演不落盘，但必须和正式写入共享同一套目标检查：读既有集时悬空符号链接
    # 会被当作「文件不存在」，预演会打印一份去掉 --dry-run 就必然失败的计划；
    # 目标与源文件是同一实体时同理（回归见
    # test_dry_run_rejects_target_aliasing_source）。
    try:
        for target in output_targets:
            _ensure_safe_write_path(target, "输出文件")
        _ensure_targets_not_source_aliases(
            output_targets, _source_paths(cases_dir, replay_candidates)
        )
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2

    if dry_run:
        for feature, merged, added, updated, unchanged in plans:
            print(
                f"[dry-run] {feature}: 本次确认 {len(incoming[feature])} 条"
                f"（新增 {added} / 更新 {updated} / 未变 {unchanged}），"
                f"合并后共 {len(merged)} 条 → {manual_path(manual_dir, feature)}"
            )
            for case in incoming[feature]:
                print(f"[dry-run]   id={case['id']}")
                print("[dry-run]   " + json.dumps(case, ensure_ascii=False))
        if ids:
            print(f"[dry-run] 将追加 audit 记录：{audit_path}（ids {len(ids)} 条）")
        if rejection_records:
            print(
                f"[dry-run] 将追加拒绝记录：{rejection_path}"
                f"（{len(rejection_records)} 条）"
            )
        if ids and rejection_records:
            suffix = "（含 audit 日志与拒绝记录）"
        elif rejection_records:
            suffix = "（含拒绝记录）"
        else:
            suffix = "（含 audit 日志）"
        print(f"[dry-run] 未写入任何文件{suffix}。")
        return 0

    # 数据文件与 audit 记录进同一批：任一步失败整体回滚，不留「数据写了、
    # 审计没写」的不一致状态。审计采用整文件替换（读旧内容 + 追加一行）。
    try:
        payloads: list[tuple[Path, bytes]] = []
        for feature, merged, _added, _updated, _unchanged in plans:
            payload: dict[str, Any] = {
                "feature": feature,
                "description": _MANUAL_DESCRIPTION,
                "cases": merged,
            }
            if feature in ("classify", "replay"):
                # 网页导出不写 categories；候选没声明时保留既有类别配置，
                # 两边都声明且不一致则拒绝整批——在未核对的类别配置下继续
                # 评测旧用例，等于让指标对错口径。
                incoming_categories = _declared_categories(selected_sources.get(feature))
                existing_categories = existing_categories_by_feature.get(feature)
                if incoming_categories is not None:
                    if (
                        existing_categories is not None
                        and existing_categories != incoming_categories
                    ):
                        raise SafetyError(
                            "候选导出的类别配置与既有人工核对集不一致，拒绝合并"
                            "（请人工核对后统一类别配置，或先备份并删除旧核对集）："
                            f"{manual_path(manual_dir, feature)}"
                        )
                    payload["categories"] = incoming_categories
                elif existing_categories is not None:
                    payload["categories"] = existing_categories
            target_path = manual_path(manual_dir, feature)
            _validate_dataset_payload(payload, target_path)
            payloads.append((target_path, _json_payload_bytes(payload)))
        if ids:
            if audit_path.exists():
                previous_audit = audit_path.read_bytes()
                if previous_audit and not previous_audit.endswith(b"\n"):
                    previous_audit += b"\n"
            else:
                previous_audit = b""
            final_ids = [fid for _orig, fid, _feat, _src, _mc, _ed in final_records]
            original_ids_map = {
                fid: orig
                for orig, fid, _feat, _src, _mc, _ed in final_records
                if fid != orig
            }
            audit_entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "digest_version": 2,
                "ids": final_ids,
                "count": len(final_ids),
                "features": features,
                "case_features": {
                    fid: feat for _orig, fid, feat, _src, _mc, _ed in final_records
                },
                "sources": sources_used,
                "written_files": [
                    str(manual_path(manual_dir, feature)) for feature in features
                ],
                # 最终落盘规范摘要（与 eval_denominators 共用 canonical_case_digest）：
                # 覆盖 origin=manual / source_kind=real / 人工修正后的最终形态，防篡改。
                "content_digests": {
                    fid: canonical_case_digest(feat, mc)
                    for _orig, fid, feat, _src, mc, _ed in final_records
                },
                "source_digests": {
                    fid: case_content_digest(src)
                    for _orig, fid, _feat, src, _mc, _ed in final_records
                },
                "source_kinds": {
                    fid: "real" for _orig, fid, _feat, _src, _mc, _ed in final_records
                },
                "actions": {
                    fid: ("edit_approve" if is_ed else "approve")
                    for _orig, fid, _feat, _src, _mc, is_ed in final_records
                },
            }
            if original_ids_map:
                audit_entry["original_ids"] = original_ids_map
            audit_line = (
                json.dumps(audit_entry, ensure_ascii=False) + "\n"
            ).encode("utf-8")
            payloads.append((audit_path, previous_audit + audit_line))
        if rejection_records:
            if rejection_path.exists():
                previous_rejections = rejection_path.read_bytes()
                if previous_rejections and not previous_rejections.endswith(b"\n"):
                    previous_rejections += b"\n"
            else:
                previous_rejections = b""
            rejection_lines = b"".join(
                (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
                for record in rejection_records
            )
            payloads.append((rejection_path, previous_rejections + rejection_lines))
        staged = _stage_writes(payloads)
        cleanup_leftovers = _commit_writes(staged, manual_dir)
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    except WriteFailure as e:
        residual = "、".join(str(path) for path in e.leftovers)
        if e.leftovers:
            print(
                "错误：写入人工核对结果失败，未写入任何目标；但以下残留清理未完成"
                f"（请手工删除）：{residual}；原因：{e.cause}",
                file=sys.stderr,
            )
        else:
            print(
                f"错误：写入人工核对结果失败，未写入任何目标（暂存与恢复包已清理）："
                f"{e.cause}",
                file=sys.stderr,
            )
        return 2
    except WriteBatchError as e:
        if e.rollback_failed:
            leftovers = "、".join(str(path) for path in e.rollback_failed)
            recovery = (
                f"；恢复材料（提交前旧内容与 manifest.json）已保留：{e.recovery_dir}"
                if e.recovery_dir is not None
                else ""
            )
            residual = (
                "；另有清理未完成的残留（请手工删除）："
                + "、".join(str(path) for path in e.leftovers)
                if e.leftovers
                else ""
            )
            print(
                "错误：写入人工核对结果失败，且以下目标回滚未完成"
                f"（可能残留本次新内容，请手工核对后修复）：{leftovers}"
                f"{recovery}{residual}；原因：{e.cause}",
                file=sys.stderr,
            )
        else:
            residual = (
                "；但清理未完成，残留（请手工删除）："
                + "、".join(str(path) for path in e.leftovers)
                if e.leftovers
                else ""
            )
            print(
                f"错误：写入人工核对结果失败，已回滚本次写入{residual}：{e.cause}",
                file=sys.stderr,
            )
        return 2
    except OSError as e:  # 替换前读取旧内容等早期失败（尚未暂存任何目标）
        print(
            f"错误：写入人工核对结果失败，未写入任何目标：{e}",
            file=sys.stderr,
        )
        return 2

    if cleanup_leftovers:
        print(
            "警告：数据已写入，但恢复包清理未完成，残留（请手工删除）："
            + "、".join(str(path) for path in cleanup_leftovers),
            file=sys.stderr,
        )

    if ids:
        print(f"已标注 {len(ids)} 条用例：")
        for feature, merged, added, updated, unchanged in plans:
            print(
                f"  {feature}: 本次确认 {len(incoming[feature])} 条"
                f"（新增 {added} / 更新 {updated} / 未变 {unchanged}），"
                f"文件内共 {len(merged)} 条 → {manual_path(manual_dir, feature)}"
            )
        print(f"audit 记录已追加：{audit_path}")
        # 验收跑法必须用真正的评测入口：`briefdesk benchmark` 走服务启动逻辑、不跑
        # 评测；评测 CLI 缺省 `--feature all` 会去加载不存在的数据集（只批准分类
        # 用例时目录里只有 classify.json），因此按目录里实际存在的人工核对集生成
        # --feature 列表，输出可直接粘贴执行（回归见
        # test_approve_writes_manual_cases_and_audit 的 CLI --dry-run 校验）。
        accepted_features = [
            feature for feature in _FEATURES if manual_path(manual_dir, feature).exists()
        ]
        if accepted_features:
            print(
                "验收跑法：python -m briefdesk.plugins.benchmark.cli "
                f'--feature {" ".join(accepted_features)} --cases-dir "{manual_dir}"'
            )
        replay_manual = manual_path(manual_dir, "replay")
        if replay_manual.exists():
            print(
                "回放跑法：python -m briefdesk.plugins.benchmark.cli "
                f'--replay "{replay_manual}"'
            )
        print(
            "分母统计：python scripts/eval_denominators.py "
            f"--cases-dir {manual_dir} --acceptance-only"
        )
    if rejection_records:
        print(f"已记录 {len(rejection_records)} 条不通过 → {rejection_path}")
        print(
            "查看拒绝记录：python scripts/mark_benchmark_manual.py "
            f'--list-rejections --manual-dir "{manual_dir}"'
        )
    return 0


def _prompt_review_choice() -> str:
    """交互核对按键：y 通过 / e 修正期望并批准 / n 不通过 / s 跳过 / x 放弃 / q 结束并保存。"""
    while True:
        try:
            answer = input(
                "确认通过？[y]通过 / [e]修正期望并批准 / [n]不通过 / [s]跳过 / "
                "[x]放弃并退出 / [q]结束并保存："
            ).strip().lower()
        except EOFError:
            return "q"
        except UnicodeDecodeError:
            print("输入解码失败，请重新输入。")
            continue
        if answer in ("", "s"):
            return "s"
        if answer in ("y", "e", "n", "q", "x"):
            return answer
        print(
            "请输入 y（通过）/ e（修正并批准）/ n（不通过）/ s（跳过）/ "
            "x（放弃并退出）/ q（结束并保存）。"
        )


def _prompt_rejection_details(show_table: bool) -> tuple[list[int], str]:
    """按 n 后录入不通过状态码（可多个）与可选备注；回车均可跳过。"""
    if show_table:
        print(_format_rejection_code_table())
    codes: list[int] = []
    while True:
        try:
            raw = input(
                "不通过状态码（数字，可多个用空格/逗号分隔；? 查看码表；回车跳过）："
            ).strip()
        except UnicodeDecodeError:
            print("输入解码失败，请重新输入。")
            continue
        if raw == "?":
            print(_format_rejection_code_table())
            continue
        try:
            codes = _parse_rejection_codes(raw)
        except ValueError as e:
            print(f"未知或非法状态码：{e}；请输入码表中的数字（? 查看码表）。")
            continue
        break
    while True:
        try:
            note = input("不通过备注（可选，回车跳过）：").strip()
        except UnicodeDecodeError:
            print("输入解码失败，请重新输入。")
            continue
        return codes, note


def _parse_times_spec(raw: str) -> list[dict[str, str]]:
    """解析简洁时间点输入：`start=2026-04-15,end=2026-04-20`。"""
    out: list[dict[str, str]] = []
    for part in re.split(r"[,，;；]+", raw.strip()):
        item = part.strip()
        if not item or "=" not in item:
            continue
        tp, val = item.split("=", 1)
        tp = tp.strip()
        val = val.strip()
        if tp in ("start", "end") and val:
            out.append({"type": tp, "time": val})
    return out


def _parse_classify_index(raw: str, message_count: int) -> int:
    try:
        index = int(raw)
    except ValueError as exc:
        raise ValueError("消息 index 必须是整数") from exc
    if not 0 <= index < message_count:
        raise ValueError(f"消息 index 越界：{index}（须满足 0 <= index < {message_count}）")
    return index


def _prompt_edit_case(
    feature: str, case: dict[str, Any]
) -> dict[str, Any] | None:
    """交互式修正候选期望（含漏召回纠偏、切换 attach 目标头卡重派生 ID 与父血缘保留）。"""
    from briefdesk.plugins.benchmark.schema import DatasetError
    from briefdesk.plugins.benchmark.store import stable_case_id

    edited = copy.deepcopy(case)
    original_id = str(edited.get("id") or "")
    try:
        if feature == "classify":
            # 先拒绝重复下标，避免添加/覆盖或删除把多条矛盾期望悄悄合成一条。
            build_manual_case(feature, edited)
            message_count = len(edited["messages"])
            mode_in = input(
                f"切片 mode（当前 {edited.get('mode') or '未设'}；"
                "可选 standalone/burst/ctx_rescue/ctx_distractor；回车保留）："
            ).strip()
            if mode_in:
                edited["mode"] = mode_in
            act = input(
                "修改 expected？[a]添加/覆盖一条正例 / [d]删除指定 index 正例 / [c]清空为全噪声 / [回车]保留："
            ).strip().lower()
            if act == "c":
                edited["expected"] = []
            elif act == "d":
                del_idx = _parse_classify_index(input("要删除的正例消息 index：").strip(), message_count)
                edited["expected"] = [
                    e
                    for e in (edited.get("expected") or [])
                    if isinstance(e, dict) and e.get("index") != del_idx
                ]
            elif act == "a":
                idx_str = input("正例消息 index（默认 0）：").strip() or "0"
                idx = _parse_classify_index(idx_str, message_count)
                cat = input("期望类别 category（必填）：").strip()
                subj = input("期望主体 subject（可选，回车跳过）：").strip()
                start_val = input("期望开始时间 start（可选，回车跳过）：").strip()
                end_val = input("期望截止时间 end（可选，回车跳过）：").strip()
                times_raw = input(
                    "期望时间点列表 times（如 start=2026-04-15, end=2026-04-16，可选，回车跳过）："
                ).strip()
                new_exp: dict[str, Any] = {"index": idx, "category": cat}
                if subj:
                    new_exp["subject"] = subj
                if start_val:
                    new_exp["start"] = start_val
                if end_val:
                    new_exp["end"] = end_val
                if times_raw:
                    new_exp["times"] = _parse_times_spec(times_raw)
                cur_exp = [
                    e
                    for e in (edited.get("expected") or [])
                    if isinstance(e, dict) and e.get("index") != idx
                ]
                cur_exp.append(new_exp)
                cur_exp.sort(key=lambda e: int(e.get("index", 0)))
                edited["expected"] = cur_exp
        elif feature == "attach":
            pool = edited.get("candidate_pool")
            if isinstance(pool, list) and len(pool) >= 1:
                print("可选目标头卡：")
                for pidx, pcard in enumerate(pool):
                    if isinstance(pcard, dict):
                        print(
                            f"  [{pidx}] {pcard.get('msg_id')} · "
                            f"{pcard.get('title') or _truncate(str(pcard.get('content') or ''), 40)}"
                        )
                pick = input("替换 head 编号（回车保留当前 head）：").strip()
                if pick:
                    chosen = copy.deepcopy(pool[int(pick)])
                    edited["head"] = chosen
                    cand = edited.get("candidate") or {}
                    reply_id = str(cand.get("reply_to_msg_id") or "").strip()
                    edited["is_reply_to_head"] = bool(
                        reply_id and reply_id == str(chosen.get("msg_id") or "")
                    )
                    new_id = stable_case_id(
                        "attach",
                        [str(chosen.get("msg_id") or ""), str(cand.get("msg_id") or "")],
                    )
                    if new_id != original_id:
                        parents = list(edited.get("parent_case_ids") or [])
                        if original_id and original_id not in parents:
                            parents.append(original_id)
                        edited["parent_case_ids"] = parents
                        edited["id"] = new_id
            exp = dict(edited.get("expected") or {})
            att_in = input(
                f"期望 attach（当前 {exp.get('attach')}；y=true / n=false / 回车保留）："
            ).strip().lower()
            if att_in == "y":
                exp["attach"] = True
            elif att_in == "n":
                exp["attach"] = False
            recalled = input(
                f"独立召回期望 expected_candidate_recalled（当前 {exp.get('expected_candidate_recalled')}；y=true / n=false / u=未设 / 回车保留）："
            ).strip().lower()
            if recalled in ("y", "n", "u"):
                exp["expected_candidate_recalled"] = None if recalled == "u" else recalled == "y"
            append_q = input("expected_append_quote（可选，回车保留）：").strip()
            if append_q:
                exp["expected_append_quote"] = append_q
            times_raw = input(
                "expected_times（如 start=2026-04-15，可选，回车保留）："
            ).strip()
            if times_raw:
                exp["expected_times"] = _parse_times_spec(times_raw)
            edited["expected"] = exp
        elif feature == "dedup":
            val = input("期望 same（y=true / n=false / 回车保留）：").strip().lower()
            if val in ("y", "n"):
                edited["expected"] = {"same": val == "y"}
        elif feature == "merge":
            val = input("期望 merge（y=true / n=false / 回车保留）：").strip().lower()
            if val in ("y", "n"):
                edited["expected"] = {"merge": val == "y"}
        elif feature == "title":
            exp = dict(edited.get("expected") or {})
            title_in = input(
                f"期望标题 title（当前 {exp.get('title') or '未设'}；回车保留）："
            ).strip()
            if title_in:
                exp["title"] = title_in
            kw_raw = input("期望 keywords（逗号分隔，回车保留）：").strip()
            if kw_raw:
                kws = [k.strip() for k in re.split(r"[,，、]+", kw_raw) if k.strip()]
                exp["keywords"] = kws
            if title_in or kw_raw:
                edited["expected"] = exp
        elif feature == "replay":
            cards_raw = input("替换 expected_cards（JSON 列表，回车保留）：").strip()
            if cards_raw:
                edited["expected_cards"] = json.loads(cards_raw)
            excl_raw = input("替换 expected_excluded_msg_ids（逗号分隔，回车保留）：").strip()
            if excl_raw:
                edited["expected_excluded_msg_ids"] = [
                    x.strip() for x in re.split(r"[,，\s]+", excl_raw) if x.strip()
                ]
        note_in = input("修正备注 note（可选，回车保留）：").strip()
        if note_in:
            edited["note"] = note_in
        build_manual_case(feature, edited)
        return edited
    except (ValueError, IndexError, KeyError, json.JSONDecodeError, DatasetError) as exc:
        print(f"修正内容校验失败，已取消本次编辑：{exc}", file=sys.stderr)
        return None


def _run_interactive(
    *,
    candidates: dict[str, tuple[str, dict[str, Any]]],
    sources: dict[str, dict[str, Any]],
    ambiguous: dict[str, list[str]],
    cases_dir: Path,
    manual_dir: Path,
    limit: int | None,
    include_approved: bool,
    dry_run: bool,
    replay_candidates: Path | None = None,
) -> int:
    """交互式逐条核对：每条通过都由人显式按键，保存走同一审批写入路径。"""
    from briefdesk.plugins.benchmark.schema import DatasetError

    try:
        _ensure_manual_dir_safe(manual_dir, cases_dir)
        candidate_features = {feature for feature, _case in candidates.values()}
        # 交互核对是长时间人工投入：保存阶段才暴露的路径/类别错误提前到展示前
        # 失败，避免整轮审阅后才发现无法写入。
        output_targets = [
            manual_path(manual_dir, feature)
            for feature in _ALL_REVIEW_FEATURES
            if feature in candidate_features
        ]
        output_targets.append(manual_dir / _AUDIT_LOG_NAME)
        output_targets.append(rejection_log_path(manual_dir))
        for target in output_targets:
            _ensure_safe_write_path(target, "输出文件")
        _ensure_targets_not_source_aliases(
            output_targets, _source_paths(cases_dir, replay_candidates)
        )
        existing_by_feature = {
            feature: read_manual_cases(manual_dir, feature)
            for feature in _ALL_REVIEW_FEATURES
            if feature in candidate_features
        }
        previous_rejections = load_rejections(manual_dir)
        source_reviews = _load_source_reviews(
            manual_dir, candidates, ambiguous, review_features=candidate_features,
        )
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2

    existing_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for feature, cases in existing_by_feature.items():
        for case in cases:
            existing_by_key[(feature, str(case["id"]))] = case
    latest_rejection: dict[tuple[str, str], dict[str, Any]] = {}
    for record in previous_rejections:
        latest_rejection[(str(record["feature"]), str(record["id"]))] = record

    # candidates 是进入交互前一次性读入的内存快照：确认时绑定其内容摘要，保存
    # 时比对同一内存对象，保证「所见即所写」；交互期间磁盘上的 fromweb 被重新
    # 导出覆盖不会影响本轮，下一轮才会看到新内容。
    queue: list[tuple[str, str, dict[str, Any], bool, bool, dict[str, Any] | None]] = []
    ambiguous_skipped: list[str] = []
    non_real_skipped: list[tuple[str, str]] = []
    invalid: list[str] = []
    approved_skipped = 0
    for feature in _ALL_REVIEW_FEATURES:
        for case_id, (candidate_feature, case) in candidates.items():
            if candidate_feature != feature:
                continue
            if case_id in ambiguous:
                ambiguous_skipped.append(case_id)
                continue
            sk = _source_kind_of(case)
            if sk != "real":
                non_real_skipped.append((case_id, sk))
                continue
            try:
                manual_case = build_manual_case(feature, case)
            except DatasetError as e:
                invalid.append(f"{case_id}: {e}")
                continue
            source_review = source_reviews.get((feature, case_id))
            final_id = source_review[0] if source_review else case_id
            existing = existing_by_key.get((feature, final_id))
            already = existing is not None
            if source_review and existing is not None:
                from briefdesk.plugins.benchmark.schema import canonical_case_digest

                stale = not (
                    source_review[1] == case_content_digest(case)
                    and source_review[2] == canonical_case_digest(feature, existing)
                )
            else:
                stale = already and existing != manual_case
            if already and not stale and not include_approved:
                approved_skipped += 1
                continue
            queue.append(
                (
                    case_id,
                    feature,
                    case,
                    stale,
                    already,
                    latest_rejection.get((feature, case_id)),
                )
            )

    if ambiguous_skipped:
        print(
            f"跳过 {len(ambiguous_skipped)} 个歧义 id（裸 id 无法消歧，需先清理候选）："
            + "、".join(ambiguous_skipped),
            file=sys.stderr,
        )
    if non_real_skipped:
        print(
            f"跳过 {len(non_real_skipped)} 条非真实来源候选（source_kind != 'real'，禁止入验收分母）："
            + "、".join(f"{cid}({sk})" for cid, sk in non_real_skipped[:10]),
            file=sys.stderr,
        )
    if invalid:
        print(
            f"跳过 {len(invalid)} 条校验失败的候选（不能通过）：\n  - "
            + "\n  - ".join(invalid),
            file=sys.stderr,
        )
    if approved_skipped:
        print(
            f"跳过 {approved_skipped} 条已标注且内容未变的用例"
            "（加 --include-approved 可重新核对）。"
        )
    total_pending = len(queue)
    if limit is not None:
        queue = queue[:limit]
    if not queue:
        print("没有需要核对的候选。")
        return 0
    try:
        review_sources = _selected_sources(sources, [(feature, cid) for cid, feature, *_rest in queue])
        for cat_feat in ("classify", "replay"):
            if cat_feat not in review_sources:
                continue
            existing_categories = read_manual_categories(manual_dir, cat_feat)
            incoming_categories = _declared_categories(review_sources.get(cat_feat))
            if incoming_categories is not None and existing_categories is not None and incoming_categories != existing_categories:
                raise SafetyError("可审候选的类别配置与既有人工核对集不一致，拒绝合并")
            categories = incoming_categories if incoming_categories is not None else existing_categories
            if categories is not None:
                _validate_dataset_payload(
                    {"feature": cat_feat, "description": _MANUAL_DESCRIPTION, "categories": categories, "cases": []},
                    manual_path(manual_dir, cat_feat),
                )
    except SafetyError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if total_pending > len(queue):
        print(f"队列共 {total_pending} 条，本轮按 --limit 显示前 {len(queue)} 条。")

    approved: list[tuple[str, str | None]] = []
    edited_cases: dict[str, dict[str, Any]] = {}
    rejection_records: list[dict[str, Any]] = []
    skipped: list[str] = []
    discarded = False
    code_table_shown = False
    for index, (case_id, feature, case, stale, already, rejection) in enumerate(
        queue, 1
    ):
        print()
        print("=" * 64)
        if stale:
            suffix = "（已标注但内容有变化）"
        elif already:
            suffix = "（已标注且内容未变）"
        else:
            suffix = ""
        print(f"[{index}/{len(queue)}] {feature} · {case_id}{suffix}")
        review = source_reviews.get((feature, case_id))
        display_case = existing_by_key[(feature, review[0])] if already and not stale and review else case
        print(render_case_detail(feature, display_case))
        if rejection is not None:
            codes_text = _format_rejection_codes(rejection.get("codes"))
            note_text = str(rejection.get("note") or "（无备注）")
            digest_matches = rejection.get("content_digest") == (
                f"sha256:{case_content_digest(case)}"
            )
            stale_note = "" if digest_matches else "（候选内容已变化，原备注可能过期）"
            print(
                f"上次不通过{stale_note}：状态码 {codes_text}；备注：{note_text}"
            )
        if stale:
            print(
                "提示：源候选或最终核定内容已变化，需要重新确认；"
                "同最终 id 确认会覆盖旧版本，改变最终 id 会整批拒绝。选 n/s 会保留旧版本，不会删除。"
            )
            review = source_reviews.get((feature, case_id))
            if review and (previous := existing_by_key.get((feature, review[0]))) is not None:
                print("上次最终核定内容：")
                print(render_case_detail(feature, previous))
        elif already:
            print("提示：该用例已标注；选 n/s 会保留现有版本，不会删除。")
        try:
            choice = _prompt_review_choice()
            codes: list[int] = []
            note = ""
            if choice == "n":
                codes, note = _prompt_rejection_details(show_table=not code_table_shown)
            elif choice == "e":
                review = source_reviews.get((feature, case_id))
                edit_base = existing_by_key[(feature, review[0])] if already and not stale and review else case
                edited = _prompt_edit_case(feature, edit_base)
        except KeyboardInterrupt:
            if approved and rejection_records:
                print("\n收到中断，结束本轮并保存已确认的用例与不通过记录。")
            elif approved:
                print("\n收到中断，结束本轮并保存已确认的用例。")
            elif rejection_records:
                print("\n收到中断，结束本轮并保存不通过记录。")
            else:
                print("\n收到中断，结束本轮，未确认任何用例。")
            break
        except EOFError:
            if approved and rejection_records:
                print("\n输入结束，结束本轮并保存已确认的用例与不通过记录。")
            elif approved:
                print("\n输入结束，结束本轮并保存已确认的用例。")
            elif rejection_records:
                print("\n输入结束，结束本轮并保存不通过记录。")
            else:
                print("\n输入结束，结束本轮，未确认任何用例。")
            break
        if choice == "n":
            code_table_shown = True
        if choice == "y":
            review = source_reviews.get((feature, case_id))
            if already and not stale and review:
                edited_cases[case_id] = existing_by_key[(feature, review[0])]
            approved.append((case_id, f"sha256:{case_content_digest(case)}"))
        elif choice == "e":
            if edited is not None:
                print("修正后完整详情：")
                print(render_case_detail(feature, edited))
                try:
                    confirm = input("确认修正后真值并批准？[y]确认 / 其他取消：").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    confirm = ""
                if confirm == "y":
                    edited_cases[case_id] = edited
                    approved.append((case_id, f"sha256:{case_content_digest(case)}"))
                else:
                    skipped.append(case_id)
            else:
                skipped.append(case_id)
        elif choice == "n":
            src_name = (
                Path(str(_source_for_case(sources, feature, case_id)["path"])).name
                if _source_for_case(sources, feature, case_id).get("path")
                else f"{feature}.fromweb.json"
            )
            rejection_records.append(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "feature": feature,
                    "id": case_id,
                    "source": src_name,
                    "content_digest": f"sha256:{case_content_digest(case)}",
                    "codes": codes,
                    "note": note,
                }
            )
        elif choice == "s":
            skipped.append(case_id)
        elif choice == "x":
            discarded = True
            print("\n放弃本轮，不写入任何文件。")
            break
        else:
            if approved and rejection_records:
                print("\n结束本轮并保存已确认的用例与不通过记录。")
            elif approved:
                print("\n结束本轮并保存已确认的用例。")
            elif rejection_records:
                print("\n结束本轮并保存不通过记录。")
            else:
                print("\n结束本轮，未确认任何用例。")
            break

    reviewed = len(approved) + len(rejection_records) + len(skipped)
    remaining = len(queue) - reviewed
    print()
    print(
        f"本轮审阅 {reviewed} 条：通过 {len(approved)}，"
        f"不通过 {len(rejection_records)}，"
        f"跳过 {len(skipped)}；未处理 {remaining} 条。"
    )
    if total_pending > len(queue):
        print(f"队列外另有 {total_pending - len(queue)} 条未显示（--limit {limit}）。")
    if rejection_records:
        print("不通过：")
        for record in rejection_records:
            print(
                f"  - {record['id']}"
                f"（状态码 {_format_rejection_codes(record['codes'])}；"
                f"备注：{record['note'] or '（无备注）'}）"
            )
    if skipped:
        print("跳过：" + "、".join(skipped))
    if discarded:
        print("已放弃本轮确认结果，未写入任何文件。")
        return 0
    if not approved and not rejection_records:
        print("没有通过或不通过记录，未写入任何文件。")
        return 0
    return _approve_entries(
        approved,
        candidates=candidates,
        sources=sources,
        ambiguous=ambiguous,
        cases_dir=cases_dir,
        manual_dir=manual_dir,
        dry_run=dry_run,
        rejections=rejection_records,
        edited_cases=edited_cases,
        replay_candidates=replay_candidates,
    )


# ── CLI ──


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
    from briefdesk import paths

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
        help="人工核对集目录（缺省：用户数据目录 benchmark/manual-cases；只允许落在用户数据目录内）",
    )
    parser.add_argument(
        "--review-sheet",
        default=None,
        metavar="OUT|-",
        help="把核对清单写入该文件（须在用户数据目录内）；`-` 表示 stdout；缺省只打印，不写文件",
    )
    parser.add_argument(
        "--approve",
        type=Path,
        default=None,
        metavar="IDS_FILE",
        help="显式确认：ids 文件每行一个 id（行首 # 为注释；行尾可附 sha256:<摘要>）；"
        "不提供批量/范围标记",
    )
    parser.add_argument(
        "--interactive",
        "-i",
        action="store_true",
        help="交互式逐条核对：显示完整输入与期望，按 y 通过 / n 不通过 / s 跳过 / "
        "x 放弃并退出 / q 结束并保存；按 n 后录入数字状态码与可选备注；"
        "每条通过仍需人工显式确认并绑定内容摘要",
    )
    parser.add_argument(
        "--feature",
        action="append",
        choices=_FEATURES,
        default=None,
        help="只处理指定功能（可重复）；缺省全部",
    )
    parser.add_argument(
        "--replay-candidates",
        type=Path,
        default=None,
        metavar="FILE",
        help="指定离线会话流回放候选文件（如 replay.candidates.json），配合只读盘点、--approve 或 --interactive 核定写入 manual-cases/replay.json",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="交互式核对本次最多显示的候选条数（需与 --interactive 连用）",
    )
    parser.add_argument(
        "--include-approved",
        action="store_true",
        help="交互式核对时重新显示已标注且内容未变的用例（缺省跳过）",
    )
    parser.add_argument(
        "--list-rejections",
        action="store_true",
        help="只读列出拒绝记录（manual-dir/rejections.jsonl），并标注是否已通过",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将写入的内容与计数，不落盘（与 --approve 或 --interactive 连用）",
    )
    args = parser.parse_args(argv)

    if args.approve is not None and args.review_sheet is not None:
        print("错误：--approve 与 --review-sheet 不能同时使用", file=sys.stderr)
        return 2
    if args.interactive and args.approve is not None:
        print("错误：--interactive 与 --approve 不能同时使用", file=sys.stderr)
        return 2
    if args.interactive and args.review_sheet is not None:
        print("错误：--interactive 与 --review-sheet 不能同时使用", file=sys.stderr)
        return 2
    if args.limit is not None and not args.interactive:
        print("错误：--limit 只能与 --interactive 连用", file=sys.stderr)
        return 2
    if args.limit is not None and args.limit <= 0:
        print("错误：--limit 必须为正整数", file=sys.stderr)
        return 2
    if args.include_approved and not args.interactive:
        print("错误：--include-approved 只能与 --interactive 连用", file=sys.stderr)
        return 2
    if args.list_rejections and (
        args.approve is not None
        or args.interactive
        or args.review_sheet is not None
        or args.cases_dir is not None
        or args.replay_candidates is not None
        or args.dry_run
        or args.limit is not None
        or args.include_approved
    ):
        print(
            "错误：--list-rejections 只能只读列出拒绝记录，不能与 "
            "--cases-dir/核对/审批/预演参数同时使用",
            file=sys.stderr,
        )
        return 2
    if args.dry_run and args.review_sheet is not None:
        print("错误：--dry-run 不能与 --review-sheet 连用（预演不落盘）", file=sys.stderr)
        return 2

    cases_dir = args.cases_dir or paths.benchmark_cases_dir()
    manual_dir = args.manual_dir or _default_manual_dir()

    if args.list_rejections:
        return _list_rejections(manual_dir, args.feature)

    try:
        candidates, sources, warnings, ambiguous = load_candidates(
            cases_dir, args.feature, replay_candidates=args.replay_candidates
        )
    except SafetyError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    for warning in warnings:
        print(f"警告：{warning}", file=sys.stderr)
    if not candidates:
        feature_note = (
            f"（--feature 筛选：{'、'.join(dict.fromkeys(args.feature))}）"
            if args.feature
            else ""
        )
        print(
            f"错误：{cases_dir} 下没有可核对的候选（<feature>.fromweb.json 缺失或不可读）"
            f"——先在网页「导出当前列表为基准用例」，或检查 --cases-dir{feature_note}",
            file=sys.stderr,
        )
        return 2

    if args.approve is None and not args.interactive:
        code = _print_inventory(
            candidates,
            sources,
            ambiguous,
            args.review_sheet,
            cases_dir=cases_dir,
            manual_dir=manual_dir,
            features=args.feature,
            replay_candidates=args.replay_candidates,
        )
        if args.dry_run:
            print(
                "提示：--dry-run 未与 --approve 或 --interactive 连用，没有待写入内容。",
                file=sys.stderr,
            )
        return code

    if args.approve is None:
        return _run_interactive(
            candidates=candidates,
            sources=sources,
            ambiguous=ambiguous,
            cases_dir=cases_dir,
            manual_dir=manual_dir,
            limit=args.limit,
            include_approved=args.include_approved,
            dry_run=args.dry_run,
            replay_candidates=args.replay_candidates,
        )

    # ── 显式标注：先做完全部校验，再批量暂存/提交 ──
    try:
        _ensure_manual_dir_safe(manual_dir, cases_dir)
        # 传入已知 id：整行恰是已知 id 时按字面处理，不把 id 拆成「id + 摘要」。
        entries = parse_ids_file(args.approve, known_ids=set(candidates))
    except SafetyError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError) as e:
        print(f"错误：ids 文件不可读：{args.approve}（{e}）", file=sys.stderr)
        return 2
    if not entries:
        print(f"错误：ids 文件为空（{args.approve}）——没有要标注的用例", file=sys.stderr)
        return 2

    return _approve_entries(
        entries,
        candidates=candidates,
        sources=sources,
        ambiguous=ambiguous,
        cases_dir=cases_dir,
        manual_dir=manual_dir,
        dry_run=args.dry_run,
        replay_candidates=args.replay_candidates,
    )


if __name__ == "__main__":
    sys.exit(main())
