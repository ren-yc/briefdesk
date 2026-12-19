"""从 CHANGELOG.md 提取指定版本节并生成索引式 GitHub Release 正文。

由 `.github/workflows/github-release.yml` 在推送正式 `vX.Y.Z` tag 后调用，也可本地直跑预演：

    python scripts/release_notes.py --tag=v0.2.0 --prev-tag v0.1.0 --out /tmp/notes.md

仅依赖 Python 标准库（工作流无需安装第三方依赖），并强校验：
1. tag 形态必须为严格正式版 `vX.Y.Z`（试发版按 AGENTS.md 约定不落库、不建正式 tag）；
2. 去掉 `v` 前缀的版本号必须等于 `pyproject.toml` 的静态 `[project].version`；
3. `CHANGELOG.md` 必须存在唯一且非空的 `## [<version>]` 节（跳过围栏内伪标题，拒绝重复节）；
4. 可选校验该版本已在 PyPI 上架且返回有效元数据与分发文件（`--verify-pypi`）；
5. 结合 `origin/master` 上全部已合并正式 tag 计算 `is_latest`，防止补推旧 tag 劫持 Latest。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
DEFAULT_REPO_SLUG = "ren-yc/briefdesk"
PROJECT_NAME = "briefdesk"
PYPI_JSON_BASE = "https://pypi.org/pypi"

_STABLE_VERSION_RE = re.compile(
    r"\A(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)\Z"
)
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class ReleaseNotesError(RuntimeError):
    """校验或提取失败：携带可直接定位的中文说明。"""


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def parse_tag(tag: str) -> tuple[str, tuple[int, int, int]]:
    """校验正式 release tag 形态，返回 ``(version, (major, minor, patch))``。"""
    if not tag.startswith("v"):
        raise ReleaseNotesError(f"tag 必须以小写 'v' 开头，实际收到: {tag!r}")
    version = tag[1:]
    match = _STABLE_VERSION_RE.match(version)
    if not match:
        raise ReleaseNotesError(
            f"不支持的 release tag 形态: {tag!r}（本仓仅对正式版 vX.Y.Z 自动创建 GitHub Release）"
        )
    semver = (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))
    return version, semver


def _stable_tuple(tag: str) -> tuple[int, int, int] | None:
    if not tag.startswith("v"):
        return None
    match = _STABLE_VERSION_RE.match(tag[1:])
    if not match:
        return None
    return (int(match.group("major")), int(match.group("minor")), int(match.group("patch")))


def find_previous_tag(current_tag: str, candidate_tags: list[str]) -> str | None:
    """从候选 tag 列表中选出语义化版本严格小于当前版本的最近一个正式 `vX.Y.Z` tag。"""
    _, current_semver = parse_tag(current_tag)
    eligible: list[tuple[tuple[int, int, int], str]] = []
    for raw in candidate_tags:
        name = raw.strip()
        if not name or name == current_tag:
            continue
        parsed = _stable_tuple(name)
        if parsed is not None and parsed < current_semver:
            eligible.append((parsed, name))
    if not eligible:
        return None
    eligible.sort(key=lambda item: item[0])
    return eligible[-1][1]


def compute_is_latest(current_tag: str, master_tags: list[str]) -> bool:
    """判断当前正式 tag 是否为 `origin/master` 已知正式版本中的最高版本。"""
    _, current_semver = parse_tag(current_tag)
    for raw in master_tags:
        parsed = _stable_tuple(raw.strip())
        if parsed is not None and parsed > current_semver:
            return False
    return True


def read_pyproject_version(pyproject: Path) -> str:
    """读取 `pyproject.toml` 中的 `[project].version`。"""
    if not pyproject.is_file():
        raise ReleaseNotesError(f"找不到 pyproject.toml: {pyproject}")
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseNotesError(f"读取或解析 pyproject.toml 失败（{pyproject}）: {exc}") from exc
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version.strip():
        raise ReleaseNotesError(f"pyproject.toml 缺少有效的 [project].version: {pyproject}")
    return version.strip()


def extract_changelog_section(changelog_text: str, version: str) -> str:
    """从 `CHANGELOG.md` 提取唯一且非空的 `## [<version>]` 节正文（跳过代码围栏内伪标题）。"""
    normalized = changelog_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    target_re = re.compile(rf"^##\s+\[{re.escape(version)}\](?:\s|$)")
    section_break_re = re.compile(r"^#{1,2}\s+")

    in_fence: str | None = None
    matched_sections: list[tuple[int, int]] = []
    current_start: int | None = None

    for idx, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker, rest = fence_match.group(1), fence_match.group(2)
            if in_fence is None:
                # CommonMark 规范：反引号围栏的 info string 不能包含反引号
                if marker[0] == "`" and "`" in rest:
                    pass
                else:
                    in_fence = marker
                    continue
            elif marker[0] == in_fence[0] and len(marker) >= len(in_fence) and not rest.strip():
                in_fence = None
                continue
        if in_fence is not None:
            continue

        if target_re.match(line):
            if current_start is not None:
                matched_sections.append((current_start, idx))
            current_start = idx + 1
        elif current_start is not None and section_break_re.match(line):
            matched_sections.append((current_start, idx))
            current_start = None

    if current_start is not None:
        matched_sections.append((current_start, len(lines)))

    if not matched_sections:
        raise ReleaseNotesError(f"CHANGELOG.md 中未找到版本节 `## [{version}]`")
    if len(matched_sections) > 1:
        raise ReleaseNotesError(f"CHANGELOG.md 中重复出现 {len(matched_sections)} 个 `## [{version}]` 节")

    start_idx, end_idx = matched_sections[0]
    body = "\n".join(lines[start_idx:end_idx]).strip()
    if not body:
        raise ReleaseNotesError(f"CHANGELOG.md 中 `## [{version}]` 节正文为空")
    return body


def verify_pypi_version(
    version: str,
    *,
    package: str = PROJECT_NAME,
    base_url: str = PYPI_JSON_BASE,
    attempts: int = 3,
    retry_delay: float = 3.0,
    timeout: float = 15.0,
    opener: Any = None,
) -> None:
    """确认目标版本已在 PyPI 上架，且 JSON 元数据版本与分发产物均非空有效。"""
    url = f"{base_url.rstrip('/')}/{package}/{version}/json"
    fetch = opener or urllib.request.urlopen
    last_error: Exception | None = None

    for attempt in range(1, max(1, attempts) + 1):
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "briefdesk-release-notes"},
        )
        try:
            with fetch(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    last_error = ReleaseNotesError(f"PyPI 返回非 200 状态码（{status}）: {url}")
                else:
                    raw = resp.read()
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ReleaseNotesError(f"PyPI 响应不是 JSON 对象: {url}")
                    info = payload.get("info")
                    info_version = info.get("version") if isinstance(info, dict) else None
                    urls = payload.get("urls")
                    if info_version != version:
                        raise ReleaseNotesError(
                            f"PyPI 返回版本 ({info_version!r}) 与目标版本 ({version!r}) 不一致: {url}"
                        )
                    if not isinstance(urls, list) or not urls:
                        raise ReleaseNotesError(f"PyPI {package} {version} 缺少分发产物列表（urls 为空）: {url}")
                    return
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ReleaseNotesError(
                    f"PyPI 尚未发现 {package} {version}（{url} 返回 404）："
                    "请先运行 publish.yml 上传并验证通过后再推送正式 tag"
                ) from exc
            last_error = exc
        except ReleaseNotesError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_error = exc

        if attempt < attempts and retry_delay > 0:
            time.sleep(retry_delay)

    raise ReleaseNotesError(f"校验 PyPI 版本失败（{url}）: {last_error}")


def render_release_notes(
    *,
    tag: str,
    version: str,
    section_body: str,
    repo_slug: str = DEFAULT_REPO_SLUG,
    prev_tag: str | None = None,
    package: str = PROJECT_NAME,
) -> str:
    """渲染无附件索引式 Release 正文。"""
    header = (
        f"PyPI 发布页：https://pypi.org/project/{package}/{version}/"
        f" · 安装命令：`pip install {package}=={version}`"
    )
    if prev_tag:
        footer = f"**Full Changelog**: https://github.com/{repo_slug}/compare/{prev_tag}...{tag}"
    else:
        footer = f"完整变更日志见 [CHANGELOG.md](https://github.com/{repo_slug}/blob/master/CHANGELOG.md)。"
    return f"{header}\n\n{section_body.strip()}\n\n{footer}\n"


def _read_lines(path: Path, label: str) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseNotesError(f"读取 {label} 失败（{path}）: {exc}") from exc


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="校验正式 release tag 并从 CHANGELOG.md 生成索引式 Release 正文")
    parser.add_argument("--tag", required=True, help="Git tag 名称，仅接受正式版 vX.Y.Z（如 v0.3.0）")
    parser.add_argument("--out", type=Path, help="输出 Markdown 文件路径（无 BOM UTF-8）；省略则输出到 stdout")
    parser.add_argument("--json-meta", type=Path, help="可选：输出 JSON 元数据路径（tag/version/is_latest/prev_tag）")
    parser.add_argument("--changelog", type=Path, default=REPO / "CHANGELOG.md", help="CHANGELOG.md 路径")
    parser.add_argument("--pyproject", type=Path, default=REPO / "pyproject.toml", help="pyproject.toml 路径")
    parser.add_argument("--repo", default=DEFAULT_REPO_SLUG, help="GitHub 仓库 slug（owner/repo）")
    parser.add_argument("--prev-tag", default="", help="显式指定上一正式 tag；省略时可配合 --candidate-tags-file 计算")
    parser.add_argument(
        "--candidate-tags-file",
        type=Path,
        help="每行一个候选 tag 的文件路径（须来自 git tag --merged <tag_commit> --list 'v*'，避免混入无关分支/上游 tag）",
    )
    parser.add_argument(
        "--master-tags-file",
        type=Path,
        help="origin/master 上全部已合并 v* tag 清单（用于计算 is_latest；省略时默认 is_latest=True）",
    )
    parser.add_argument("--verify-pypi", action="store_true", help="校验该版本已在 PyPI 上架且产物非空（404 直接阻断）")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    args = _build_parser().parse_args(argv)
    try:
        version, _ = parse_tag(args.tag)
        pyproject_version = read_pyproject_version(args.pyproject)
        if version != pyproject_version:
            raise ReleaseNotesError(
                f"tag 版本 ({version}) 与 pyproject.toml 版本 ({pyproject_version}) 不一致："
                "tag 必须指向含对应版本号的正式发布提交"
            )

        if not args.changelog.is_file():
            raise ReleaseNotesError(f"找不到 CHANGELOG.md: {args.changelog}")
        try:
            changelog_text = args.changelog.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ReleaseNotesError(f"读取 CHANGELOG.md 失败（{args.changelog}）: {exc}") from exc
        section_body = extract_changelog_section(changelog_text, version)

        if args.verify_pypi:
            verify_pypi_version(version)

        prev_tag: str | None = args.prev_tag.strip() or None
        if prev_tag is None and args.candidate_tags_file is not None:
            candidates = _read_lines(args.candidate_tags_file, "候选 tag 清单")
            prev_tag = find_previous_tag(args.tag, candidates)

        is_latest = True
        if args.master_tags_file is not None:
            master_tags = _read_lines(args.master_tags_file, "master tag 清单")
            is_latest = compute_is_latest(args.tag, master_tags)

        notes = render_release_notes(
            tag=args.tag,
            version=version,
            section_body=section_body,
            repo_slug=args.repo,
            prev_tag=prev_tag,
        )

        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(notes.encode("utf-8"))
        else:
            sys.stdout.write(notes)

        if args.json_meta is not None:
            args.json_meta.parent.mkdir(parents=True, exist_ok=True)
            meta = {
                "tag": args.tag,
                "version": version,
                "is_latest": is_latest,
                "prev_tag": prev_tag,
            }
            args.json_meta.write_bytes((json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return 0
    except ReleaseNotesError as exc:
        print(f"[release-notes] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
