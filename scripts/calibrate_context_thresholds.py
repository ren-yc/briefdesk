"""只读分析本地群聊关联影子记录，不修改配置或生成输出文件。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from briefdesk import paths
from briefdesk.context.calibration import calibrate, read_jsonl, shadow_files


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow", action="append", type=Path)
    parser.add_argument("--labels", action="append", type=Path, default=[])
    parser.add_argument("--task", choices=("recall", "attach", "both"), default="both")
    parser.add_argument("--target-tpr", type=float, default=0.995)
    parser.add_argument("--min-positives", type=int, default=200)
    parser.add_argument("--min-negatives", type=int, default=200)
    parser.add_argument("--allow-small-sample", action="store_true")
    parser.add_argument("--expected-embedding-model")
    parser.add_argument("--expected-embedding-dim", type=int)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        records = read_jsonl(shadow_files(args.shadow or [paths.user_data_dir() / "context_shadow"]))
        labels = read_jsonl(args.labels)
        report, code = calibrate(
            records, labels, task=args.task, target_tpr=args.target_tpr,
            min_positives=args.min_positives, min_negatives=args.min_negatives,
            allow_small_sample=args.allow_small_sample,
            expected_embedding_model=args.expected_embedding_model,
            expected_embedding_dim=args.expected_embedding_dim,
        )
    except (OSError, ValueError, TypeError):
        report = {"error": "输入读取或校验失败，拒绝数值建议", "bad_rows": 1,
                  "recommended_recall_threshold": None, "recommended_attach_threshold": None}
        code = 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
