"""recorder 的 classify 观察落盘行为测试（用户数据目录 JSONL，合成数据）。

覆盖：与节律导出同触发批量追加、字段齐全且不落完整正文、关闭时零写入、
写盘失败不连坐用例导出、重复导出不产生重复行、上限丢弃与越界 index 跳过。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from briefdesk import paths
from briefdesk.plugins.benchmark import recorder as bench_recorder
from briefdesk.types import BatchContext, ClassifyObservation, InternalMessage


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Path]]:
    """隔离用户数据目录与用例目录，并复位记录器。"""
    data_dir = tmp_path / "user-data"
    cases_dir = tmp_path / "cases"
    monkeypatch.setattr(paths, "user_data_dir", lambda: data_dir)
    monkeypatch.setattr(paths, "benchmark_cases_dir", lambda: cases_dir)
    bench_recorder.reset()
    yield {"data": data_dir, "cases": cases_dir}
    bench_recorder.reset()


def _batch(
    *,
    observations: list[ClassifyObservation],
    contents: list[str] | None = None,
    msg_prefix: str = "m",
) -> BatchContext:
    texts = contents or ["周六摄影社招新，电话13800138000", "哈哈哈这个表情包"]
    messages = [
        InternalMessage(
            msg_id=f"{msg_prefix}{index}",
            content=text,
            sender_name=f"发送者{index}",
            sender_id=f"u{index}",
            session_id="s1",
            group_name="测试群",
            timestamp=100 + index,
            source="weflow-legacy",
        )
        for index, text in enumerate(texts)
    ]
    batch = BatchContext(messages=messages, client=Mock())
    batch.classify_checks = observations
    return batch


def _standard_batch() -> BatchContext:
    return _batch(
        observations=[
            ClassifyObservation(
                msg_index=0,
                outcome="include",
                category="活动通知",
                quote="摄影社招新",
                key="招新,摄影",
            ),
            ClassifyObservation(msg_index=1, outcome="exclude"),
        ]
    )


def _observation_files(data_dir: Path) -> list[Path]:
    return sorted((data_dir / "training").glob("classify_observations-*.jsonl"))


def _rows(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_export_recorded_writes_observations(env: dict[str, Path]) -> None:
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    result = await bench_recorder.export_recorded()
    assert result["observations"] == 2
    files = _observation_files(env["data"])
    assert len(files) == 1
    rows = _rows(files[0])
    assert len(rows) == 2
    for row in rows:
        assert set(row) == {
            "ts",
            "source",
            "msg_id",
            "case_id",
            "outcome",
            "category",
            "key",
            "quote",
            "batch_fingerprint",
        }
        assert row["source"] == "weflow-legacy"
        assert row["batch_fingerprint"]
        assert str(row["case_id"]).startswith("case-")  # 本批 classify 用例稳定 id
    # 观察批次指纹与评测用例文件同口径：后续仅凭训练指纹剔除同源评测数据才有效
    case_payload = json.loads(
        (env["cases"] / "classify.fromweb.json").read_text(encoding="utf-8")
    )
    case_fingerprint = case_payload["cases"][0]["batch_fingerprint"]
    assert {row["batch_fingerprint"] for row in rows} == {case_fingerprint}
    assert rows[0]["outcome"] == "include"
    assert rows[0]["category"] == "活动通知"
    assert rows[0]["key"] == "招新,摄影"
    assert rows[1]["outcome"] == "exclude"
    # 不落完整正文：观察文件里只有判定要素（导出侧按 (source, msg_id) join 原文）
    raw = files[0].read_text(encoding="utf-8")
    assert "周六摄影社招新" not in raw
    assert "13800138000" not in raw


async def test_multi_batch_accumulation_uses_export_fingerprint(
    env: dict[str, Path],
) -> None:
    # 回归位：两个批次累积后一次导出——观察若按「单批」算指纹会得到
    # H([a])/H([b])，而用例文件是 H([a,b])，训练指纹与评测指纹对不上
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    second = _batch(
        observations=[ClassifyObservation(msg_index=0, outcome="exclude")],
        contents=["另一条不同的消息"],
        msg_prefix="n",
    )
    bench_recorder.record_batch(second)
    result = await bench_recorder.export_recorded()
    assert result["observations"] == 3
    case_payload = json.loads(
        (env["cases"] / "classify.fromweb.json").read_text(encoding="utf-8")
    )
    assert len(case_payload["cases"]) == 2
    exported_fingerprint = case_payload["cases"][0]["batch_fingerprint"]
    assert len({case["batch_fingerprint"] for case in case_payload["cases"]}) == 1
    rows = _rows(_observation_files(env["data"])[0])
    assert {row["batch_fingerprint"] for row in rows} == {exported_fingerprint}


async def test_disabled_after_recording_does_not_write(
    env: dict[str, Path],
) -> None:
    # 记录开关关闭时不写、不建目录；缓冲保留到重新开启后随下一次导出落盘
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    bench_recorder.set_enabled(False)
    result = await bench_recorder.export_recorded()
    assert result["observations"] == 0
    assert not (env["data"] / "training").exists()
    assert bench_recorder.stats()["observations"] == 2  # 缓冲未被失败路径清空
    assert Path(result["paths"]["classify"]).exists()  # 基准用例导出不受影响
    case_payload = json.loads(
        (env["cases"] / "classify.fromweb.json").read_text(encoding="utf-8")
    )
    exported_fingerprint = case_payload["cases"][0]["batch_fingerprint"]
    # 重新开启后缓冲随下次导出落盘，指纹仍是已写出评测用例的整批口径
    bench_recorder.set_enabled(True)
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 2
    rows = _rows(_observation_files(env["data"])[0])
    assert len(rows) == 2
    assert {row["batch_fingerprint"] for row in rows} == {exported_fingerprint}


async def test_fingerprint_survives_flush_failure_and_retry(
    env: dict[str, Path],
) -> None:
    # 回归位：两批累积后观察落盘失败（用例已成功导出并清空）——重试时若按
    # 记录时点的单批指纹落盘，就与评测用例文件（整批指纹）对不上；缓冲里的
    # 指纹必须在导出时统一改写并跨失败/重试保留
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    bench_recorder.record_batch(
        _batch(
            observations=[ClassifyObservation(msg_index=0, outcome="exclude")],
            contents=["另一条不同的消息"],
            msg_prefix="n",
        )
    )
    with patch.object(
        bench_recorder,
        "_flush_observations",
        side_effect=RuntimeError("磁盘已满（合成失败）"),
    ):
        first = await bench_recorder.export_recorded()
    assert first["observations"] == 0
    assert first["total"] == 2  # 用例导出成功并清空
    case_payload = json.loads(
        (env["cases"] / "classify.fromweb.json").read_text(encoding="utf-8")
    )
    exported_fingerprint = case_payload["cases"][0]["batch_fingerprint"]
    # 重试：此时已无用例可导出，观察仍须用整批指纹落盘
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 3
    rows = _rows(_observation_files(env["data"])[0])
    assert {row["batch_fingerprint"] for row in rows} == {exported_fingerprint}


async def test_incomplete_tail_line_repaired_before_append(
    env: dict[str, Path],
) -> None:
    # 回归位：上次写盘失败留下无换行的半条记录时，重试不能把新记录粘上去
    training_dir = env["data"] / "training"
    training_dir.mkdir(parents=True)
    partial = training_dir / "classify_observations-20260101.jsonl"
    partial.write_text('{"broken": ', encoding="utf-8")  # 无换行的半条
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    with patch.object(
        bench_recorder,
        "_observation_path",
        lambda now=None: partial,
    ):
        result = await bench_recorder.export_recorded()
    assert result["observations"] == 2
    lines = partial.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    # 每行都是完整可解析的记录：半条尾行被截掉，新记录没有粘在坏行上
    assert [json.loads(line)["msg_id"] for line in lines] == ["m0", "m1"]


async def test_disabled_recorder_writes_nothing(env: dict[str, Path]) -> None:
    bench_recorder.reset()  # 关闭状态
    result = await bench_recorder.export_recorded()
    assert result["observations"] == 0
    assert not (env["data"] / "training").exists()


async def test_flush_failure_does_not_break_export(
    env: dict[str, Path],
) -> None:
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    with patch.object(
        bench_recorder,
        "_flush_observations",
        side_effect=RuntimeError("磁盘已满（合成失败）"),
    ):
        result = await bench_recorder.export_recorded()
    # 用例导出照常完成，观察记录失败只告警、不抛穿
    assert result["total"] == 1
    assert result["observations"] == 0
    assert Path(result["paths"]["classify"]).exists()
    # 观察留在内存等下次重试，没有被失败清空
    assert bench_recorder.stats()["observations"] == 2


async def test_repeated_export_no_duplicate_lines(env: dict[str, Path]) -> None:
    bench_recorder.set_enabled(True)
    batch = _standard_batch()
    bench_recorder.record_batch(batch)
    first = await bench_recorder.export_recorded()
    assert first["observations"] == 2
    files = _observation_files(env["data"])
    assert len(_rows(files[0])) == 2
    # 同一批再次记录并导出：按 (batch_fingerprint, source, msg_id) 去重
    bench_recorder.record_batch(batch)
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 0
    assert len(_rows(files[0])) == 2
    # 不同批（消息 id 不同）追加不覆盖
    other = _batch(
        observations=[ClassifyObservation(msg_index=0, outcome="exclude")],
        contents=["另一条消息"],
        msg_prefix="n",
    )
    bench_recorder.record_batch(other)
    third = await bench_recorder.export_recorded()
    assert third["observations"] == 1
    assert len(_rows(files[0])) == 3


async def test_scheduled_export_flushes_observations(env: dict[str, Path]) -> None:
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    assert await bench_recorder.scheduled_export() is None  # 首见锚定
    bench_recorder._last_scheduled_export -= bench_recorder._EXPORT_INTERVAL_SECONDS
    result = await bench_recorder.scheduled_export()
    assert result is not None
    assert result["observations"] == 2
    assert len(_rows(_observation_files(env["data"])[0])) == 2
    assert bench_recorder.stats()["observations"] == 0


async def test_observation_cap_drops_and_warns(
    env: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    bench_recorder.set_enabled(True)
    batch = _batch(
        observations=[
            ClassifyObservation(msg_index=index, outcome="exclude")
            for index in range(3)
        ],
        contents=["一", "二", "三"],
    )
    with patch.object(bench_recorder, "_MAX_OBSERVATIONS", 2):
        bench_recorder.record_batch(batch)
    assert bench_recorder.stats()["observations"] == 2
    assert any("观察落盘缓冲已达上限" in record.message for record in caplog.records)


async def test_out_of_range_observation_index_skipped(
    env: dict[str, Path],
) -> None:
    bench_recorder.set_enabled(True)
    batch = _batch(
        observations=[ClassifyObservation(msg_index=9, outcome="include")],
        contents=["只有一条消息"],
    )
    bench_recorder.record_batch(batch)
    assert bench_recorder.stats()["observations"] == 0


async def test_stats_total_and_clear_keep_legacy_count(
    env: dict[str, Path],
) -> None:
    # 回归位：stats.total 与 clear() 返回数保持旧口径（只算用例累积），
    # 观察数用独立字段暴露，避免无意改变既有 API 契约
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())  # 1 条 classify 用例 + 2 条观察
    state = bench_recorder.stats()
    assert state["total"] == sum(state["counts"].values()) == 1
    assert state["observations"] == 2
    assert bench_recorder.clear() == 1
    state = bench_recorder.stats()
    assert state["total"] == 0
    assert state["observations"] == 0


async def test_valid_tail_without_newline_preserved(env: dict[str, Path]) -> None:
    # 回归位：完整可解析但缺末尾换行的最后一条记录是有效数据，必须补分隔符
    # 保留；只有确实解析失败的半条才截断
    training_dir = env["data"] / "training"
    training_dir.mkdir(parents=True)
    path = training_dir / "classify_observations-20260101.jsonl"
    old_record = {
        "ts": 1,
        "source": "weflow-legacy",
        "msg_id": "old0",
        "case_id": "case-0000000000000000",
        "outcome": "exclude",
        "category": "",
        "key": "",
        "quote": "",
        "batch_fingerprint": "fp-old",
    }
    path.write_text(
        json.dumps(old_record, ensure_ascii=False), encoding="utf-8"
    )  # 无末尾换行
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    with patch.object(bench_recorder, "_observation_path", lambda now=None: path):
        result = await bench_recorder.export_recorded()
    assert result["observations"] == 2
    rows = _rows(path)
    assert len(rows) == 3
    assert rows[0]["msg_id"] == "old0"  # 有效尾行保留
    assert {row["msg_id"] for row in rows[1:]} == {"m0", "m1"}


async def test_partial_append_failure_retried_without_losing_rows(
    env: dict[str, Path],
) -> None:
    # 回归位：真实「部分追加成功后失败」路径——首行已落盘、异常抛穿，缓冲
    # 保留；重试按幂等键只补剩余行，既不重复也不丢记录
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    real_append = bench_recorder._append_observation_rows
    calls = {"count": 0}

    def flaky_append(path: Path, rows: list[dict[str, object]]) -> None:
        if calls["count"] == 0:
            calls["count"] = 1
            real_append(path, rows[:1])  # 首行写入成功
            raise OSError("磁盘已满（合成失败）")
        real_append(path, rows)

    with patch.object(bench_recorder, "_append_observation_rows", flaky_append):
        first = await bench_recorder.export_recorded()
    assert first["observations"] == 0
    assert bench_recorder.stats()["observations"] == 2  # 缓冲未清空
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 1  # 首行已在盘上，去重后只补剩余
    rows = _rows(_observation_files(env["data"])[0])
    assert [row["msg_id"] for row in rows] == ["m0", "m1"]


def _retry_batch(outcome: str, *, category: str = "") -> BatchContext:
    """同一条消息的两次判定（error → include）批次：消息身份与用例 id 相同。"""
    return _batch(
        observations=[
            ClassifyObservation(
                msg_index=0, outcome=outcome, category=category
            )
        ],
        contents=["同一条消息"],
    )


async def test_retry_success_replaces_error_observation(
    env: dict[str, Path],
) -> None:
    # 回归位：同一消息先记 error、backfill 重试成功记 include，两条观察物理键
    # 相同。只按 (batch_fingerprint, source, msg_id) 去重会保留先到的 error、
    # 丢掉成功结局，随后 clear 让成功观察永久消失。缓冲内合并必须确定结局优先。
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_retry_batch("error"))
    bench_recorder.record_batch(_retry_batch("include", category="活动通知"))
    result = await bench_recorder.export_recorded()
    assert result["observations"] == 1
    rows = _rows(_observation_files(env["data"])[0])
    assert [row["outcome"] for row in rows] == ["include"]
    assert rows[0]["category"] == "活动通知"


async def test_retry_success_appended_after_error_already_persisted(
    env: dict[str, Path],
) -> None:
    # 回归位：error 结局已落盘后，重试成功的同键观察必须能追加（覆盖失败
    # 尝试）；同结局重复导出仍不追加，确定结局不会被较晚的失败行降级。
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_retry_batch("error"))
    first = await bench_recorder.export_recorded()
    assert first["observations"] == 1
    path = _observation_files(env["data"])[0]
    assert [row["outcome"] for row in _rows(path)] == ["error"]
    bench_recorder.record_batch(_retry_batch("include", category="活动通知"))
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 1  # 成功结局覆盖盘上的失败结局
    rows = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").split("\n")
        if line
    ]
    assert [row["outcome"] for row in rows] == ["error", "include"]
    # 同结局重复导出：不追加重复行
    bench_recorder.record_batch(_retry_batch("include", category="活动通知"))
    third = await bench_recorder.export_recorded()
    assert third["observations"] == 0
    assert len(path.read_text(encoding="utf-8").split("\n")) == 3


async def test_u2028_in_quote_does_not_split_observation_record(
    env: dict[str, Path],
) -> None:
    # 回归位：正文里的 U+2028 不是 JSONL 记录分隔符；按 splitlines 读幂等键会
    # 把一条完整记录切成坏行，键丢失后重复导出追加重复行。
    bench_recorder.set_enabled(True)
    bench_recorder.record_batch(_standard_batch())
    first = await bench_recorder.export_recorded()
    assert first["observations"] == 2
    path = _observation_files(env["data"])[0]
    rows = _rows(path)
    rows[0]["quote"] = "第一行\u2028第二行"
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )
    bench_recorder.record_batch(_standard_batch())
    second = await bench_recorder.export_recorded()
    assert second["observations"] == 0  # 幂等键仍可读，不重复追加
    assert len(path.read_text(encoding="utf-8").split("\n")) == 3
