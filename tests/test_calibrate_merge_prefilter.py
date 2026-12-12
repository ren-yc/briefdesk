"""merge 预筛阈值标定脚本单测（全部合成余弦-真值明细，不碰真实遥测目录）。

失败模式：标定脚本若按样本随手报一个阈值，生产开启预筛后真合并会被静默拦掉
（拉低合并判定质量且无从察觉）。这里钉的是安全下限的判定口径——TPR ≥ 目标
约束下取**最高可行阈值**、样本不足拒绝拍值、`(boot, seq)` 去重与非法真值忽略。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.calibrate_merge_prefilter import (
    load_truth_rows,
    main,
    metrics_at_threshold,
    percentile,
    select_threshold,
)


def _write_truth(
    directory: Path,
    rows: list[dict[str, object]],
    *,
    name: str = "cosine_truth-20260101.jsonl",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _row(
    seq: int,
    cosine: object,
    verdict: object,
    *,
    boot: str = "boot0001",
) -> dict[str, object]:
    return {"boot": boot, "seq": seq, "source": "bench", "cosine": cosine, "verdict": verdict}


# ── 纯函数：分位 / 指标 / 选阈值 ──


def test_percentile_linear_interpolation() -> None:
    assert percentile([0.0, 1.0], 50) == pytest.approx(0.5)
    assert percentile([0.0, 10.0], 25) == pytest.approx(2.5)
    assert percentile([0.2], 99) == pytest.approx(0.2)
    # 空列表只为可组合返回 0.0（报告层对空分位写「—」，不调用此函数）
    assert percentile([], 50) == 0.0


def test_metrics_at_threshold_boundary() -> None:
    positives = [0.9, 0.5]
    negatives = [0.7, 0.1]
    # 放行 = 余弦 ≥ 阈值：与阈值相等的样本算放行（生产门是 cos < 阈值 才拦）
    metrics = metrics_at_threshold(positives, negatives, 0.7)
    assert metrics["tp"] == 1
    assert metrics["fp"] == 1
    assert metrics["tpr"] == pytest.approx(0.5)
    assert metrics["fpr"] == pytest.approx(0.5)
    assert metrics["precision"] == pytest.approx(0.5)
    assert metrics["pass_rate"] == pytest.approx(0.5)
    # 高到无人放行：精确率无定义（None，不写 0），放行占比是合法的 0
    empty = metrics_at_threshold(positives, negatives, 0.95)
    assert empty["precision"] is None
    assert empty["pass_rate"] == pytest.approx(0.0)


def test_select_threshold_highest_under_target() -> None:
    positives = [0.9, 0.8, 0.7, 0.6]
    negatives = [0.5, 0.3]
    # 目标 0.5 → 放行真阳性至少 2 条 → 阈值取正样本降序第 2 个
    chosen = select_threshold(positives, negatives, 0.5)
    assert chosen is not None
    assert chosen["threshold"] == pytest.approx(0.8)
    assert chosen["tpr"] == pytest.approx(0.5)
    # 目标 0.75 → 至少 3 条 → 0.7
    mid = select_threshold(positives, negatives, 0.75)
    assert mid is not None
    assert mid["threshold"] == pytest.approx(0.7)
    # 目标 1.0 → 全部正样本都必须放行 → 正样本最小值
    strict = select_threshold(positives, negatives, 1.0)
    assert strict is not None
    assert strict["threshold"] == pytest.approx(0.6)
    # 更高阈值必然不满足目标（安全下限的意义：不能再提高）
    for candidate in (0.9, 0.8):
        if candidate > chosen["threshold"]:
            assert metrics_at_threshold(positives, negatives, candidate)["tpr"] < 0.5


def test_select_threshold_config_value_survives_float_floor() -> None:
    """双重舍入回归：十进制短值不能算出比精确阈值略大的浮点。

    0.10289999999999999 若被「乘 10^4 再除回」算成 0.1029（浮点略大于原值），
    抄进配置会抬高阈值、TPR 跌回 0.99。抄写值必须 ≤ 精确阈值且实测达标。
    """
    positives = [0.0, 0.10289999999999999] + [0.9] * 198
    chosen = select_threshold(positives, [0.5], 0.995)
    assert chosen is not None
    assert chosen["config_value"] <= chosen["threshold"]
    assert chosen["config_metrics"]["tpr"] >= 0.995
    # 更广泛地扫一遍格点取值：抄写值一律不得抬高阈值
    grid = [i / 400 for i in range(400)]
    for target in (0.5, 0.995, 1.0):
        picked = select_threshold(grid, [0.0], target)
        assert picked is not None
        assert picked["config_value"] <= picked["threshold"]
        assert picked["config_metrics"]["tpr"] >= target


def test_select_threshold_highest_feasible_exact_rational() -> None:
    """目标×样本数落在整数边界时的最优性回归。

    225 个正样本、目标 0.28：精确十进制乘积是 63（TPR=63/225=0.28），按二进制
    浮点算会得到 63.00000000000001 → 向上取整 64，推荐阈值被无谓压到 161/225；
    真正最高可行阈值是 162/225=0.72（63/225 恰好达标，再高一条就不达标）。
    """
    positives = [i / 225 for i in range(225)]
    chosen = select_threshold(positives, [0.5], 0.28)
    assert chosen is not None
    assert chosen["threshold"] == pytest.approx(162 / 225)
    assert chosen["tpr"] >= 0.28
    # 最优性：任何更高观测阈值都不再满足约束
    higher = [value for value in positives if value > chosen["threshold"]]
    assert higher
    for candidate in higher:
        assert metrics_at_threshold(positives, [0.5], candidate)["tpr"] < 0.28


def test_select_threshold_negative_config_is_disabled() -> None:
    """负阈值在生产侧等于「预筛关闭」，必须显式标注而非当作已启用门限。"""
    positives = [-0.5, -0.4]
    negatives = [-0.9]
    chosen = select_threshold(positives, negatives, 1.0)
    assert chosen is not None
    assert chosen["threshold"] < 0
    assert chosen["config_value"] < 0
    assert chosen["config_enabled"] is False


def test_main_negative_recommendation_marked_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_truth(
        tmp_path,
        [
            _row(1, -0.5, True),
            _row(2, -0.4, True),
            _row(3, -0.9, False),
        ],
    )
    code = main(
        [
            "--telemetry-dir",
            str(tmp_path),
            "--min-positives",
            "1",
            "--min-negatives",
            "1",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "推荐阈值为负" in out
    assert "MERGE_PREFILTER_THRESHOLD < 0" in out
    assert "保持关闭" in out
    # 不得把理论派生指标说成已启用门限的实际指标：指标行本身也要标注
    assert "数据侧理论指标（生产预筛关闭，不生效）" in out


def test_select_threshold_handles_empty_positives() -> None:
    assert select_threshold([], [0.5], 0.995) is None


def test_select_threshold_never_below_target() -> None:
    """无取整容差：目标 × 样本数在整数边界附近时也不能少放行（TPR 严格达标）。"""
    import math

    for n in (3, 7, 200):
        positives = [i / n for i in range(n)]
        for target in (0.5, 0.9, 0.995, 1.0, math.nextafter(0.995, 1.0)):
            chosen = select_threshold(positives, [0.0], target)
            assert chosen is not None
            assert chosen["tpr"] >= target


def test_select_threshold_config_value_rounds_down() -> None:
    """抄进配置的四位小数值必须向下取整：向上舍入会让 TPR 跌破目标。"""
    positives = [0.60006, 0.9, 0.95]
    negatives = [0.1, 0.2]
    chosen = select_threshold(positives, negatives, 1.0)
    assert chosen is not None
    # 精确安全下限带多位小数；四舍五入成 0.6001 会漏掉一条真阳性
    assert chosen["threshold"] == pytest.approx(0.60006)
    assert chosen["config_value"] == pytest.approx(0.6)
    assert chosen["config_metrics"]["tp"] == 3
    assert chosen["config_metrics"]["tpr"] >= 1.0


# ── 读取：去重 / 忽略非法真值 ──


def test_load_truth_rows_dedupes_boot_seq(tmp_path: Path) -> None:
    first = _write_truth(
        tmp_path,
        [_row(1, 0.9, True), _row(2, 0.4, False)],
    )
    second = _write_truth(
        tmp_path,
        [
            _row(1, 0.9, True),  # 同 boot/seq：跨文件重复，必须去掉
            # 不同 boot、**相同 seq**：重启后 seq 复用，必须保留（去重键是
            # (boot, seq) 二元组，只按 seq 去重会把另一进程的样本误删）
            _row(1, 0.8, True, boot="boot0002"),
        ],
        name="cosine_truth-20260102.jsonl",
    )
    info = load_truth_rows([first, second])
    assert info["files"] == 2
    assert len(info["rows"]) == 3
    assert info["duplicate_rows"] == 1


def test_load_truth_rows_ignores_non_bool_verdict(tmp_path: Path) -> None:
    path = _write_truth(
        tmp_path,
        [
            _row(1, 0.9, True),
            _row(2, 0.8, "true"),  # 判定未知/序列化异常：非 bool 一律不进 ROC
            _row(3, 0.7, 1),
            _row(4, 0.6, None),
        ],
    )
    info = load_truth_rows([path])
    assert len(info["rows"]) == 1
    assert info["skipped_non_bool_verdict"] == 3


def test_load_truth_rows_skips_unreadable_file(tmp_path: Path) -> None:
    # 坏编码整份文件不可读：计入 unreadable_files 并跳过，不让它拖垮其它日期
    bad = tmp_path / "cosine_truth-20260101.jsonl"
    bad.write_bytes(b"\xff\xfe not utf-8")
    good = _write_truth(
        tmp_path, [_row(1, 0.9, True)], name="cosine_truth-20260102.jsonl"
    )
    info = load_truth_rows([bad, good])
    assert info["unreadable_files"] == 1
    assert len(info["rows"]) == 1


def test_load_truth_rows_counts_bad_lines(tmp_path: Path) -> None:
    path = tmp_path / "cosine_truth-20260101.jsonl"
    path.write_text(
        'not json\n'
        '[1, 2]\n'
        '{"boot": "b", "seq": 1, "cosine": "x", "verdict": true}\n'
        '{"boot": "b", "seq": 2, "cosine": null, "verdict": false}\n'
        '{"boot": "b", "seq": 3, "cosine": 0.5, "verdict": true}\n',
        encoding="utf-8",
    )
    info = load_truth_rows([path])
    assert len(info["rows"]) == 1
    assert info["bad_lines"] == 4


def test_load_truth_rows_survives_json_integer_digit_limit(tmp_path: Path) -> None:
    """超长整数行只计坏行，不中断整轮标定。

    CPython 3.11+ 对单个十进制整数默认限 4300 位，超出时 json 解码内部抛裸
    ValueError 而不是 JSONDecodeError；只接后者会让一行坏数据终止整轮标定，
    后续正常行与其它文件全部不进入报告。
    """
    path = tmp_path / "cosine_truth-20260101.jsonl"
    path.write_text(
        '{"boot": "b", "seq": 1, "cosine": ' + "1" * 5000 + ', "verdict": true}\n'
        '{"boot": "b", "seq": 2, "cosine": 0.9, "verdict": true}\n'
        '{"boot": "b", "seq": 3, "cosine": 0.4, "verdict": false}\n',
        encoding="utf-8",
    )
    info = load_truth_rows([path])
    assert len(info["rows"]) == 2
    assert info["bad_lines"] == 1


def test_load_truth_rows_survives_huge_integer_cosine(tmp_path: Path) -> None:
    """超双精度范围的整数余弦按坏行跳过，不中断整轮标定。

    `10**309` 只有 310 位十进制（未触发 json 的整数位数上限），能正常解码并
    通过类型收窄；但 float() 转换抛 OverflowError。不接住时一行坏数据就让后续
    正常行与文件全部缺失。
    """
    huge = "1" + "0" * 309
    path = tmp_path / "cosine_truth-20260101.jsonl"
    path.write_text(
        '{"boot": "b", "seq": 1, "cosine": ' + huge + ', "verdict": true}\n'
        '{"boot": "b", "seq": 2, "cosine": 0.9, "verdict": true}\n'
        '{"boot": "b", "seq": 3, "cosine": 0.4, "verdict": false}\n',
        encoding="utf-8",
    )
    info = load_truth_rows([path])
    assert len(info["rows"]) == 2
    assert info["bad_lines"] == 1


def test_load_truth_rows_clamps_out_of_range_cosine(tmp_path: Path) -> None:
    # 余弦相似度理论范围 [-1, 1]：浮点误差造成的越界按边界收敛，避免推荐阈值
    # 落到配置校验拒绝的区间
    path = _write_truth(tmp_path, [_row(1, 1.0005, True), _row(2, -1.2, False)])
    info = load_truth_rows([path])
    assert [round(cosine, 4) for cosine, _verdict in info["rows"]] == [1.0, -1.0]


# ── CLI：样本纪律与 JSON ──


def test_main_missing_dir_exit_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--telemetry-dir", str(tmp_path / "missing")])
    assert code == 2
    assert "遥测目录不存在" in capsys.readouterr().err


def test_main_no_files_exit_two(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "telemetry"
    empty.mkdir()
    code = main(["--telemetry-dir", str(empty)])
    assert code == 2
    assert "没有 cosine_truth" in capsys.readouterr().err


def test_main_no_valid_truth_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_truth(tmp_path, [_row(1, 0.9, None), _row(2, 0.4, "x")])
    code = main(["--telemetry-dir", str(tmp_path)])
    assert code == 2
    assert "无有效真值" in capsys.readouterr().err


def test_main_small_sample_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_truth(tmp_path, [_row(1, 0.9, True), _row(2, 0.4, False)])
    # 默认要求每类 ≥ 200 条：两条样本必须拒绝拍阈值
    code = main(["--telemetry-dir", str(tmp_path)])
    assert code == 2
    assert "样本不足" in capsys.readouterr().err


def test_main_allow_small_sample_marks_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_truth(
        tmp_path,
        [
            _row(1, 0.9, True),
            _row(2, 0.85, True),
            _row(3, 0.3, False),
            _row(4, 0.2, False),
        ],
    )
    code = main(["--telemetry-dir", str(tmp_path), "--allow-small-sample", "--json"])
    captured = capsys.readouterr()
    assert code == 0
    report = json.loads(captured.out)
    assert report["samples"]["small_sample"] is True
    assert report["samples"]["allow_small_sample"] is True
    # 显著警告进 stderr（JSON 通道保持纯净，标记留在 small_sample 字段）
    assert "小样本警告" in captured.err
    # 不写任何文件：目录里仍只有输入 jsonl
    assert {path.name for path in tmp_path.iterdir()} == {"cosine_truth-20260101.jsonl"}


def _write_large_truth(tmp_path: Path) -> None:
    """构造满足默认样本量（每类 ≥200）的合成明细。"""
    rows: list[dict[str, object]] = []
    for i in range(260):
        # 正样本余弦偏高（0.60–0.99），负样本偏低（0.10–0.70），两类有重叠区
        rows.append(_row(i + 1, 0.60 + (i % 40) * 0.01, True))
    for i in range(260):
        rows.append(_row(1000 + i, 0.10 + (i % 61) * 0.01, False))
    _write_truth(tmp_path, rows)


def test_main_json_recommendation_satisfies_tpr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_large_truth(tmp_path)
    code = main(["--telemetry-dir", str(tmp_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["samples"]["same_true"] == 260
    assert report["samples"]["diff_true"] == 260
    assert report["samples"]["small_sample"] is False
    recommended = report["recommended"]
    assert recommended is not None
    assert recommended["tpr"] >= 0.995
    # 抄写值向下取整且仍满足目标（配置里只能填十进制短小数）
    assert recommended["config_value"] <= recommended["threshold"]
    assert recommended["config_metrics"]["tpr"] >= 0.995
    assert recommended["config_enabled"] is True
    # JSON 里的替代目标三档齐全
    assert [item["target_tpr"] for item in report["alternatives"]] == [
        0.99,
        0.995,
        0.999,
    ]
    # 阈值表与分位表字段齐全，且不产生 NaN（含未定义精确率）
    assert report["quantiles"][0]["percentile"] == 0.0
    assert report["threshold_table"][0]["threshold"] == pytest.approx(-1.0)
    assert report["threshold_table"][-1]["threshold"] == pytest.approx(1.0)
    assert report["threshold_table"][-1]["precision"] is None
    assert len(report["roc"]) == 201
    assert "NaN" not in json.dumps(report)
    # 推荐阈值等于纯函数在同一数据上的选择
    positives = sorted(0.60 + (i % 40) * 0.01 for i in range(260))
    negatives = sorted(0.10 + (i % 61) * 0.01 for i in range(260))
    expected = select_threshold(positives, negatives, 0.995)
    assert expected is not None
    assert recommended["threshold"] == pytest.approx(expected["threshold"])


def test_report_declares_recommendation_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """推荐值必须声明采集前提：日志不含旧门限，启用预筛期间的样本只是子集。

    若日志采集时预筛已启用，低于旧门限的候选不会落盘，此时 TPR≈1 只是「旧门
    放宽样本上的条件比例」而非完整总体安全依据；脚本无法反推旧门限，只能在
    JSON 与人读报告里显式声明推荐值只对关闭预筛期间采集的日志成立。
    """
    _write_large_truth(tmp_path)
    code = main(["--telemetry-dir", str(tmp_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    precondition = report["recommendation_precondition"]
    assert "关闭预筛" in precondition
    assert "旧门限放行" in precondition
    assert "条件比例" in precondition

    code = main(["--telemetry-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "采集前提" in out
    assert "关闭预筛" in out


def test_main_human_report_mentions_no_config_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_large_truth(tmp_path)
    code = main(["--telemetry-dir", str(tmp_path), "--min-positives", "1", "--min-negatives", "1"])
    captured = capsys.readouterr()
    assert code == 0
    assert "推荐阈值" in captured.out
    # 安全承诺写进报告本身：不写配置、阈值需人工确认
    assert "不写配置" in captured.out
    assert "MERGE_PREFILTER_THRESHOLD" in captured.out


def test_main_entry_reconfigures_stdout_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """入口必须重配 stdout/stderr 为 UTF-8：严格 cp1252 流下打印中文不得崩。

    直接调用 `main` 入口而不是 helper——删掉 main 里的重配调用，本用例就会因
    UnicodeEncodeError 变红（CI 的 Windows runner 控制台就是 cp1252）。
    """
    import scripts.calibrate_merge_prefilter as module

    class _Cp1252Stream:
        def __init__(self) -> None:
            self.reconfigured = False
            self.text = ""

        def reconfigure(self, **kwargs: str) -> None:
            self.reconfigured = True

        def write(self, value: str) -> int:
            if not self.reconfigured:
                value.encode("cp1252")  # 未重配时中文/符号会抛 UnicodeEncodeError
            self.text += value
            return len(value)

        def flush(self) -> None:
            pass

    out, err = _Cp1252Stream(), _Cp1252Stream()
    monkeypatch.setattr(module.sys, "stdout", out)
    monkeypatch.setattr(module.sys, "stderr", err)
    code = module.main(["--telemetry-dir", str(tmp_path / "missing")])
    assert code == 2
    assert "错误" in err.text


def test_main_help_on_strict_cp1252_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--help` 走 stdout：严格 cp1252 的真实 TextIOWrapper 下必须自动重配 UTF-8。

    stderr 路径的回归看不到 stdout 漏配；这里直接让 argparse 的帮助文本打印到
    严格 cp1252 流——只重配 stderr（或完全不重配）时用例会抛 UnicodeEncodeError。
    """
    import io

    import scripts.calibrate_merge_prefilter as module

    out_buffer = io.BytesIO()
    err_buffer = io.BytesIO()
    stdout = io.TextIOWrapper(
        out_buffer, encoding="cp1252", errors="strict", newline="\n"
    )
    stderr = io.TextIOWrapper(
        err_buffer, encoding="cp1252", errors="strict", newline="\n"
    )
    monkeypatch.setattr(module.sys, "stdout", stdout)
    monkeypatch.setattr(module.sys, "stderr", stderr)
    with pytest.raises(SystemExit) as excinfo:
        module.main(["--help"])
    assert excinfo.value.code == 0
    stdout.flush()
    text = out_buffer.getvalue().decode("utf-8")
    assert "预筛阈值" in text
