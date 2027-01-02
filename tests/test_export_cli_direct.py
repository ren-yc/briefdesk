"""三个导出脚本的「源码直跑」回归：无 PYTHONPATH 时按文档命令可执行。

失败模式：脚本放在 `scripts/` 下时 `sys.path[0]` 是 `scripts/`，仓库根的
`scripts` 包与 `briefdesk` 都不可见——文档里的 `python scripts/xxx.py` 在干净
环境里直接 ImportError。三个入口都必须自带源码根引导，且引导要幂等（包内
导入不重复插入、不遮蔽已安装包）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from briefdesk.plugins.benchmark.store import stable_case_id

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_cases(cases_dir: Path) -> None:
    cases_dir.mkdir(parents=True, exist_ok=True)
    dedup = {
        "feature": "dedup",
        "cases": [
            {
                "id": stable_case_id("dedup", ["a", "b"]),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "items": [{"msg_id": "a", "content": "甲内容"}],
                "query": {"msg_id": "b", "content": "乙内容"},
                "expected": {"same": False},
            }
        ],
    }
    merge = {
        "feature": "merge",
        "cases": [
            {
                "id": stable_case_id("merge", ["h", "t"]),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "head": {"msg_id": "h", "content": "头内容"},
                "tail": {"msg_id": "t", "content": "尾内容"},
                "expected": {"merge": False},
            }
        ],
    }
    classify = {
        "feature": "classify",
        "cases": [
            {
                "id": stable_case_id("classify", ["m"]),
                "origin": "cards",
                "source_kind": "real",
                "batch_fingerprint": "a1b2c3d4e5f60718",
                "messages": [
                    {
                        "msg_id": "m",
                        "content": "周六摄影社招新",
                        "sender_name": "甲",
                        "sender_id": "u1",
                        "session_id": "s1",
                        "group_name": "测试群",
                        "timestamp": 100,
                        "source": "weflow-legacy",
                    }
                ],
                "expected": [{"index": 0, "category": "活动通知"}],
            },
            {
                "id": "c-recorder",
                "origin": "recorder",
                "source_kind": "real",
                "batch_fingerprint": "0123456789abcdef",
                "messages": [{"msg_id": "m2", "content": "内容"}],
                "expected": [],
            },
        ],
    }
    for name, payload in (
        ("dedup.json", dedup),
        ("merge.json", merge),
        ("classify.fromweb.json", classify),
    ):
        (cases_dir / name).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )


def _clean_env(tmp_path: Path) -> dict[str, str]:
    """模拟用户环境：无 PYTHONPATH，数据目录全部重定向到 tmp。"""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["BRIEFDESK_DATA_DIR"] = str(tmp_path / "user-data")
    env["BRIEFDESK_CACHE_DIR"] = str(tmp_path / "cache")
    env["BRIEFDESK_SETTINGS_FILE"] = str(tmp_path / "settings.env")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run(
    script: Path, args: list[str], *, cwd: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )


@pytest.mark.parametrize("exporter,fmt", [("filter", None), ("judge", "sft"), ("judge", "canonical")])
def test_export_help_matches_records_and_manifest(
    exporter: str, fmt: str | None, tmp_path: Path
) -> None:
    cases_dir = tmp_path / "cases"
    _write_cases(cases_dir)
    script = REPO_ROOT / "scripts" / f"export_{exporter}_training.py"
    env = _clean_env(tmp_path)
    help_result = _run(script, ["--help"], cwd=tmp_path, env=env)
    assert help_result.returncode == 0, help_result.stderr
    help_text = "".join(help_result.stdout.split())
    assert "全证据互斥" in help_text and "JSONL或manifest" in help_text
    out = tmp_path / "training.jsonl"
    args = ["--cases-dir", str(cases_dir), "--out", str(out)]
    args.extend(["--format", fmt] if fmt else ["--source", "cases"])
    result = _run(script, args, cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr + result.stdout
    rows = [json.loads(line) for line in out.read_bytes().split(b"\n") if line]
    manifest = json.loads((tmp_path / "training.jsonl.manifest.json").read_bytes())
    assert manifest["records"] == len(rows) > 0
    assert manifest["masking_policy_version"] == "training-export-v2"
    assert manifest["evidence_version"] == 2
    if fmt is None:
        assert manifest["filter_record_schema"] == "filter-record-v2"
        assert "filter-record-v1" not in help_text and "canonical" in help_text
        assert all(row["schema"] == manifest["filter_record_schema"] for row in rows)
        assert manifest["filter_record_schema"] in help_text
    else:
        assert manifest["format"] == fmt
        assert "--format{sft,canonical}" in help_text
        assert "预留attach采集" in help_text
        assert set(manifest["counts"]) == {"dedup", "merge", "attach"}
        assert "dedup/merge/attach" in help_text
        if fmt == "canonical":
            assert all(row["schema"] == "judge-canonical-v1" for row in rows)
            assert rows[0]["schema"] in help_text
        else:
            assert all("messages" in row and "schema" not in row for row in rows)


def test_judge_export_runs_directly_without_pythonpath(tmp_path: Path) -> None:
    cases_dir = tmp_path / "cases"
    _write_cases(cases_dir)
    out = tmp_path / "out"
    result = _run(
        REPO_ROOT / "scripts" / "export_judge_training.py",
        ["--dry-run", "--cases-dir", str(cases_dir), "--out", str(out)],
        cwd=tmp_path,
        env=_clean_env(tmp_path),
    )
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    assert "计划导出" in result.stdout
    assert not out.exists()


def test_filter_export_runs_directly_without_pythonpath(tmp_path: Path) -> None:
    cases_dir = tmp_path / "cases"
    _write_cases(cases_dir)
    out = tmp_path / "out"
    result = _run(
        REPO_ROOT / "scripts" / "export_filter_training.py",
        [
            "--dry-run",
            "--source",
            "cases",
            "--cases-dir",
            str(cases_dir),
            "--out",
            str(out),
        ],
        cwd=tmp_path,
        env=_clean_env(tmp_path),
    )
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    assert "计划导出" in result.stdout
    assert not out.exists()


def test_eval_denominators_runs_directly_without_pythonpath(
    tmp_path: Path,
) -> None:
    cases_dir = tmp_path / "cases"
    _write_cases(cases_dir)
    out = tmp_path / "comparison"
    result = _run(
        REPO_ROOT / "scripts" / "eval_denominators.py",
        [
            "--cases-dir",
            str(cases_dir),
            "--comparison-only",
            "--out",
            str(out),
        ],
        cwd=tmp_path,
        env=_clean_env(tmp_path),
    )
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    written = out / "comparison_denominator.jsonl"
    assert written.is_file()
    rows = [json.loads(line) for line in written.read_text(encoding="utf-8").splitlines()]
    assert [row["id"] for row in rows] == ["c-recorder"]


def test_package_import_does_not_mutate_sys_path(tmp_path: Path) -> None:
    """包内导入不得改 sys.path：引导只在 __package__ 为空（源码直跑）时执行。"""
    script = (
        "import sys\n"
        "before = list(sys.path)\n"
        "import scripts.export_judge_training\n"
        "import scripts.export_filter_training\n"
        "import scripts.eval_denominators\n"
        "import scripts.build_offline_candidates\n"
        "assert sys.path == before, (before, sys.path)\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=_clean_env(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, f"stderr={result.stderr}\nstdout={result.stdout}"
    assert "ok" in result.stdout
