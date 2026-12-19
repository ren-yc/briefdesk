"""scripts/release_notes.py 与 .github/workflows/github-release.yml 契约测试。"""

from __future__ import annotations

import codecs
import io
import json
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any, Self

import pytest

from scripts import release_notes as rn

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "github-release.yml"


def test_parse_tag_stable() -> None:
    assert rn.parse_tag("v0.2.0") == ("0.2.0", (0, 2, 0))
    assert rn.parse_tag("v1.12.3") == ("1.12.3", (1, 12, 3))


@pytest.mark.parametrize(
    "bad",
    [
        "0.2.0",
        "V0.2.0",
        "v0.2",
        "v0.2.0\n",
        "v0.2.0 ",
        "v0.2.0rc1",
        "v0.2.0a1",
        "v0.2.0.dev1",
        "v0.2.0.post1",
        "v0.2.0-rc.1",
        "v0.2.0;rm",
        "v01.0.0",
    ],
)
def test_parse_tag_rejects_non_stable_and_malformed(bad: str) -> None:
    with pytest.raises(rn.ReleaseNotesError):
        rn.parse_tag(bad)


def test_find_previous_tag_uses_semver_order_and_skips_non_stable() -> None:
    tags = ["v0.1.0", "v0.2.0", "v0.10.0", "v0.9.0", "v0.10.1rc1", "v0.11.0", "not-a-tag"]
    assert rn.find_previous_tag("v0.11.0", tags) == "v0.10.0"
    assert rn.find_previous_tag("v0.10.0", tags) == "v0.9.0"
    assert rn.find_previous_tag("v0.1.0", tags) is None


def test_compute_is_latest_prevents_old_tag_hijack() -> None:
    master_tags = ["v0.1.0", "v0.2.0", "v0.3.0", "v0.4.0rc1"]
    assert rn.compute_is_latest("v0.3.0", master_tags) is True
    assert rn.compute_is_latest("v0.4.0", master_tags) is True
    assert rn.compute_is_latest("v0.2.1", master_tags) is False
    assert rn.compute_is_latest("v0.1.0", master_tags) is False


def test_extract_changelog_section_exact_match_fences_bom_and_h1() -> None:
    sample = (
        "\ufeff# 更新日志\r\n\r\n"
        "## [Unreleased]\r\n\r\n待发布项\r\n\r\n"
        "## [0.2.0rc1] - 2026-11-10\r\n\r\n候选版内容\r\n\r\n"
        "## [0.2.0] - 2026-11-14\r\n\r\n"
        "总述一段。\r\n\r\n"
        "````markdown\r\n"
        "```python\r\n"
        "## [0.1.0] 四反引号围栏里的伪标题不应截断正文\r\n"
        "```\r\n"
        "````\r\n\r\n"
        "~~~\r\n"
        "## [0.0.1] 波浪线围栏里的伪标题不应截断正文\r\n"
        "~~~\r\n\r\n"
        "### 修复\r\n\r\n- 修了一处问题\r\n\r\n"
        "# 附录标题应截断\r\n\r\n附录内容。\r\n"
    )
    body = rn.extract_changelog_section(sample, "0.2.0")
    assert "总述一段。" in body
    assert "## [0.1.0] 四反引号围栏里的伪标题不应截断正文" in body
    assert "## [0.0.1] 波浪线围栏里的伪标题不应截断正文" in body
    assert "- 修了一处问题" in body
    assert "候选版内容" not in body
    assert "附录内容。" not in body


def test_extract_changelog_section_rejects_missing_empty_and_duplicate() -> None:
    with pytest.raises(rn.ReleaseNotesError, match="未找到版本节"):
        rn.extract_changelog_section("# 更新日志\n\n## [0.2.0]\n\n内容\n", "0.3.0")
    with pytest.raises(rn.ReleaseNotesError, match="正文为空"):
        rn.extract_changelog_section("# 更新日志\n\n## [0.3.0]\n\n## [0.2.0]\n\n内容\n", "0.3.0")
    with pytest.raises(rn.ReleaseNotesError, match="重复出现"):
        rn.extract_changelog_section("# 更新日志\n\n## [0.3.0]\n\n一段\n\n## [0.3.0]\n\n二段\n", "0.3.0")


def test_verify_pypi_version_validates_payload_retry_and_404() -> None:
    class _JsonResp:
        status = 200

        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    valid_payload = json.dumps(
        {"info": {"version": "0.2.0"}, "urls": [{"filename": "briefdesk-0.2.0-py3-none-any.whl"}]}
    ).encode("utf-8")

    calls = 0

    def _flaky_opener(req: Any, timeout: float = 0.0) -> _JsonResp:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise urllib.error.URLError("temporary network blip")
        return _JsonResp(valid_payload)

    rn.verify_pypi_version("0.2.0", attempts=2, retry_delay=0.0, opener=_flaky_opener)
    assert calls == 2

    # 404 不应无意义重试，只请求一次即失败
    not_found_calls = 0

    def _not_found(req: Any, timeout: float = 0.0) -> Any:
        nonlocal not_found_calls
        not_found_calls += 1
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", Message(), io.BytesIO(b""))

    with pytest.raises(rn.ReleaseNotesError, match="返回 404"):
        rn.verify_pypi_version("9.9.9", attempts=3, retry_delay=0.0, opener=_not_found)
    assert not_found_calls == 1

    # 5xx 应重试直至耗尽
    server_err_calls = 0

    def _server_err(req: Any, timeout: float = 0.0) -> Any:
        nonlocal server_err_calls
        server_err_calls += 1
        raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", Message(), io.BytesIO(b""))

    with pytest.raises(rn.ReleaseNotesError, match="校验 PyPI 版本失败"):
        rn.verify_pypi_version("0.2.0", attempts=2, retry_delay=0.0, opener=_server_err)
    assert server_err_calls == 2

    # 200 但版本不符或 urls 为空必须拒绝
    wrong_ver = json.dumps({"info": {"version": "0.1.0"}, "urls": [{"filename": "x"}]}).encode("utf-8")
    with pytest.raises(rn.ReleaseNotesError, match="不一致"):
        rn.verify_pypi_version("0.2.0", attempts=2, retry_delay=0.0, opener=lambda r, timeout=0: _JsonResp(wrong_ver))

    empty_urls = json.dumps({"info": {"version": "0.2.0"}, "urls": []}).encode("utf-8")
    with pytest.raises(rn.ReleaseNotesError, match="urls 为空"):
        rn.verify_pypi_version("0.2.0", attempts=2, retry_delay=0.0, opener=lambda r, timeout=0: _JsonResp(empty_urls))

    # 200 但返回非 JSON（如代理 HTML 拦截页）必须拒绝
    with pytest.raises(rn.ReleaseNotesError, match="校验 PyPI 版本失败"):
        rn.verify_pypi_version("0.2.0", attempts=1, retry_delay=0.0, opener=lambda r, timeout=0: _JsonResp(b"<html>"))


def test_cli_generates_utf8_no_bom_notes_and_latest_meta(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "briefdesk"\nversion = "0.2.1"\n', encoding="utf-8")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# 更新日志\n\n## [0.2.1] - 2026-12-20\n\n### 修复\n\n- 补丁修复。\n", encoding="utf-8")
    merged_tags = tmp_path / "merged.txt"
    merged_tags.write_text("v0.1.0\nv0.2.0\nv0.2.1\n", encoding="utf-8")
    master_tags = tmp_path / "master.txt"
    master_tags.write_text("v0.1.0\nv0.2.0\nv0.2.1\nv0.3.0\n", encoding="utf-8")
    out_md = tmp_path / "notes.md"
    out_meta = tmp_path / "meta.json"

    rc = rn.main(
        [
            "--tag=v0.2.1",
            "--pyproject",
            str(pyproject),
            "--changelog",
            str(changelog),
            "--candidate-tags-file",
            str(merged_tags),
            "--master-tags-file",
            str(master_tags),
            "--out",
            str(out_md),
            "--json-meta",
            str(out_meta),
        ]
    )
    assert rc == 0
    raw = out_md.read_bytes()
    assert not raw.startswith(codecs.BOM_UTF8)
    text = raw.decode("utf-8")
    assert "https://pypi.org/project/briefdesk/0.2.1/" in text
    assert "`pip install briefdesk==0.2.1`" in text
    assert "- 补丁修复。" in text
    assert "**Full Changelog**: https://github.com/ren-yc/briefdesk/compare/v0.2.0...v0.2.1" in text

    meta = json.loads(out_meta.read_text(encoding="utf-8"))
    assert meta == {"tag": "v0.2.1", "version": "0.2.1", "is_latest": False, "prev_tag": "v0.2.0"}


def test_cli_stdout_first_release_and_error_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "briefdesk"\nversion = "0.1.0"\n', encoding="utf-8")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# 更新日志\n\n## [0.1.0]\n\n首版说明。\n", encoding="utf-8")

    # 无 prev_tag 时应回退 CHANGELOG.md 链接，输出到 stdout
    rc = rn.main(["--tag=v0.1.0", "--pyproject", str(pyproject), "--changelog", str(changelog)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "完整变更日志见 [CHANGELOG.md]" in out

    # 版本不一致返回 1
    rc_mismatch = rn.main(["--tag=v0.2.0", "--pyproject", str(pyproject), "--changelog", str(changelog)])
    assert rc_mismatch == 1
    assert "不一致" in capsys.readouterr().err

    # 缺失 candidate-tags-file 返回 1 而非裸 traceback
    rc_missing = rn.main(
        [
            "--tag=v0.1.0",
            "--pyproject",
            str(pyproject),
            "--changelog",
            str(changelog),
            "--candidate-tags-file",
            str(tmp_path / "missing.txt"),
        ]
    )
    assert rc_missing == 1
    assert "读取 候选 tag 清单 失败" in capsys.readouterr().err


def test_workflow_static_security_and_contract() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "permissions: {}" in text
    assert "contents: write" in text
    assert "refs/remotes/origin/master" in text
    assert "HTTP 404" in text
    assert "--latest=false" in text
    assert "sys.argv[1]" in text
    assert "gh release view" not in text

    # 按 run: 行的实际缩进动态解析块边界，严禁在 run 块内直接内插 ${{ ... }}
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        stripped = line.lstrip()
        if stripped.startswith("run:"):
            run_indent = len(line) - len(stripped)
            assert "${{" not in stripped, f"run 行禁止直接内插表达式: {line}"
            idx += 1
            while idx < len(lines):
                sub = lines[idx]
                if sub.strip() and (len(sub) - len(sub.lstrip())) <= run_indent:
                    break
                assert "${{" not in sub, f"run 块禁止直接内插表达式: {sub}"
                idx += 1
            continue
        idx += 1
