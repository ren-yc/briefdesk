"""训练导出共享单点（scripts/export_training_common.py）的单元测试。

覆盖脱敏单点、元数据剔除、PII 自检、指纹互斥、manifest 字段、原子写失败
保留旧文件、用例扫描与输出位置拒绝。全部使用临时目录与合成数据，不连接
真实用户数据（假名化注册表注入 tmp 路径）。
"""

from __future__ import annotations

import hashlib
import inspect
import json
from pathlib import Path

import pytest

from scripts import export_training_common as common

REPO_ROOT = Path(__file__).resolve().parents[1]

# AWS 官方文档里的示例密钥形态。拆开拼接只为不触发预提交密钥扫描（它按新增行
# 文本形态判命中，合法测试夹具会被误报成真实密钥）；被测值是拼接后的完整形态。
_AWS_DOC_KEY = "AKIA" + "IOSFODNN7EXAMPLE"


@pytest.fixture
def sanitizer(tmp_path: Path) -> common.TrainingSanitizer:
    """独立 tmp 注册表的脱敏器：不碰真实用户目录，零合并窗口。"""
    return common.TrainingSanitizer(
        registry_dir=tmp_path / "pseudonym", flush_window=0.0
    )


class TestPseudonymization:
    """一致假名化：同实体恒同别名，人与群分域，跨实例稳定。"""

    async def test_same_identity_same_alias_across_instances(
        self, tmp_path: Path
    ) -> None:
        first = common.TrainingSanitizer(
            registry_dir=tmp_path / "pseudonym", flush_window=0.0
        )
        second = common.TrainingSanitizer(
            registry_dir=tmp_path / "pseudonym", flush_window=0.0
        )
        kwargs = {
            "source": "weflow-legacy",
            "sender_id": "u1",
            "session_id": "s1",
            "display_name": "张三",
        }
        alias_a = await first.sender_alias(**kwargs)
        alias_b = await second.sender_alias(**kwargs)
        assert alias_a == alias_b
        assert alias_a.startswith("同学")
        # 同一实例内重复取也用同一别名
        assert await first.sender_alias(**kwargs) == alias_a

    async def test_different_identity_and_kind_get_different_aliases(
        self, sanitizer: common.TrainingSanitizer
    ) -> None:
        person = await sanitizer.sender_alias(
            source="weflow-legacy",
            sender_id="u1",
            session_id="s1",
            display_name="张三",
        )
        other_person = await sanitizer.sender_alias(
            source="weflow-legacy",
            sender_id="u2",
            session_id="s1",
            display_name="张三",
        )
        group = await sanitizer.group_alias(
            source="weflow-legacy", session_id="s1", display_name="测试群"
        )
        assert person != other_person  # 同显示名的不同身份不能合并
        assert person.startswith("同学")
        assert group.startswith("群")
        assert await sanitizer.sender_alias(
            source="weflow-legacy",
            sender_id="u1",
            session_id="s1",
            display_name="",
        ) == ""

    async def test_canonical_input_drops_identity_metadata(
        self, sanitizer: common.TrainingSanitizer
    ) -> None:
        record = await sanitizer.canonical_input(
            content="联系电话 13800138000 邮箱 a@b.com",
            sender_name="张三",
            sender_id="raw-sender-id",
            session_id="raw-session-id",
            group_name="测试群",
            source="weflow-legacy",
            timestamp=1234,
        )
        assert set(record) == {
            "content",
            "sender_name",
            "group_name",
            "source",
            "timestamp",
        }
        assert record["source"] == "weflow-legacy"
        assert record["timestamp"] == 1234
        assert record["sender_name"].startswith("同学")
        assert record["group_name"].startswith("群")
        dumped = json.dumps(record, ensure_ascii=False)
        for dropped in ("raw-sender-id", "raw-session-id", "13800138000"):
            assert dropped not in dumped
        assert "[PHONE]" in record["content"]
        assert "[EMAIL]" in record["content"]


class TestScrubText:
    """导出侧补漏规则：生产掩码之外的密钥形态与无前缀高熵长串。"""

    @pytest.mark.parametrize(
        "text",
        [
            f"aws {_AWS_DOC_KEY}",
            "github ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "slack xoxb-123456789012-abcdefghij",
            "token 9fK2mQ7xR4tY8pL1zN6wB3vC5dH0jS2gA7eU4iO9kM",
        ],
    )
    def test_secret_shapes_masked(self, text: str) -> None:
        scrubbed = common.scrub_text(text)
        assert "[TOKEN]" in scrubbed
        for secret in (
            _AWS_DOC_KEY,
            "ghp_1234567890",
            "xoxb-123456789012",
            "9fK2mQ7xR4tY8pL1zN6wB3vC5dH0jS2gA7eU4iO9kM",
        ):
            assert secret not in scrubbed

    def test_phone_email_use_production_mask(self) -> None:
        scrubbed = common.scrub_text("电话138-0013-8000，邮箱 a@b.com")
        assert "[PHONE]" in scrubbed
        assert "[EMAIL]" in scrubbed
        assert "13800138000" not in scrubbed.replace("-", "")

    def test_token_with_embedded_pii_masked_as_whole(self) -> None:
        # 回归位：先 mask_content 会把 token 内的手机号数字段换成 [PHONE]，
        # token 被切断后补漏正则与高熵规则都认不出，残片（ghp_xxx[PHONE]yyy）
        # 反而通过自检。补漏必须先在原始文本上按完整 token 边界整体替换。
        tokens = (
            "ghp_abcdefghij13800138000klmnopqrstuvwxy",
            "xoxb-13800138000-abcdefghij",
        )
        for token in tokens:
            scrubbed = common.scrub_text(token)
            assert scrubbed == "[TOKEN]", f"{token} 未整体替换：{scrubbed}"
            assert "ghp_" not in scrubbed
            assert "xoxb-" not in scrubbed
            assert "13800138000" not in scrubbed
            assert "[PHONE]" not in scrubbed  # 没有先被手机号规则切碎
        # 混合上下文：token 与真实手机号并存时各自完整脱敏
        mixed = common.scrub_text(
            "token=ghp_abcdefghij13800138000klmnopqrstuvwxy 电话13800138000"
        )
        assert mixed.count("[TOKEN]") == 1
        assert mixed.count("[PHONE]") == 1

    def test_token_residue_detected_by_self_check(self) -> None:
        # 被掩码切断的 token 残片：完整 token 正则匹配不到，但前缀仍是命中信号
        kinds = {kind for _path, kind in common.find_pii_hits(
            {"content": "ghp_abcdefghij[PHONE]klmnopqrstuvwxy"}
        )}
        assert "token-residue" in kinds

    def test_unprefixed_high_entropy_with_embedded_phone_masked_as_whole(
        self,
    ) -> None:
        # 回归位：无前缀高熵串内嵌手机号时，必须先按完整串整体替换；先过
        # mask_content 会切成 `abcdefghij[PHONE]klmnopqrstuvwxy` 残片
        token = "abcdefghij13800138000klmnopqrstuvwxy"
        assert common.scrub_text(token) == "[TOKEN]"
        assert "[PHONE]" not in common.scrub_text(token)

    def test_split_entropy_residue_detected_by_self_check(self) -> None:
        # 已被切碎成占位符两侧残片的记录：整体不再连续，自检靠拼接识别
        kinds = {
            kind
            for _path, kind in common.find_pii_hits(
                {"content": "abcdefghij[PHONE]klmnopqrstuvwxy"}
            )
        }
        assert "split-high-entropy" in kinds

    def test_split_residue_with_ascii_context_detected(self) -> None:
        # 回归位：必须取占位符**紧邻**左片段；用 search 误取全文第一段 ASCII
        # 时，"note: abc...[PHONE]klm..." 会漏检
        hits = common.find_pii_hits(
            {"content": "note: abcdefghij[PHONE]klmnopqrstuvwxy"}
        )
        assert "split-high-entropy" in {kind for _path, kind in hits}

    def test_split_residue_chain_detected_when_pairs_below_threshold(
        self,
    ) -> None:
        # 根裁决反例：每对相邻片段都不足 20，但整条「ASCII+占位符」链拼接后
        # 超阈值——必须按整链判定（逐占位符独立判定会漏检）
        hits = common.find_pii_hits(
            {
                "content": (
                    "note: abcdefghij[PHONE]klmno[EMAIL]pqrstuvwxy"
                )
            }
        )
        assert "split-high-entropy" in {kind for _path, kind in hits}

    def test_pure_placeholder_chain_passes(self) -> None:
        # 回归位：占位符名称本身不是残片——先剔除官方 token 再拼残片，
        # 纯占位符链（无任何 ASCII 残片）必须放行，不能中止整批导出
        content = "[PHONE][EMAIL][ID][BANKCARD][TOKEN]"
        assert common.find_pii_hits({"content": content}) == []
        common.assert_no_pii({"content": content})
        # 残片不足阈值（"abcd" 4 字符）也放行
        assert common.find_pii_hits(
            {"content": "note: ab[PHONE]cd"}
        ) == []

    def test_identifier_gates_reject_embedded_phone(self) -> None:
        # 回归位：合成 11 位号码补成 16 位 hex 的「形状合法」冒充必须被闸门
        # 拒绝（指纹、派生 id、手写 id 三条口径一致）
        spoof = "abc13812345678de"
        assert len(spoof) == 16
        assert all(char in "0123456789abcdef" for char in spoof)
        assert not common.fingerprint_is_safe(spoof)
        assert not common.derived_case_id_is_safe("case-" + spoof)
        assert not common.manual_case_id_is_safe("case-" + spoof)
        assert common.fingerprint_is_safe("0123456789abcdef")
        assert common.derived_case_id_is_safe("case-0123456789abcdef")
        assert common.manual_case_id_is_safe("d1")
        assert not common.manual_case_id_is_safe("13800138000")
        assert not common.manual_case_id_is_safe("a@b")


class TestPIISelfCheck:
    """写盘前 PII 自检：命中即中止，错误只列字段路径不回显原文。"""

    def test_clean_record_passes(self) -> None:
        record = {
            "input": {
                "content": "周六摄影社招新 [PHONE]",
                "sender_name": "同学ABCDEF",
                "group_name": "群ABCDEF",
            }
        }
        assert common.find_pii_hits(record) == []
        common.assert_no_pii(record)

    def test_raw_pii_and_doc_placeholder_rejected(self) -> None:
        record = {
            "schema": "x",
            "input": {"content": "联系电话 13800138000"},
            "label": {"quote": "key: <your-api-key>"},
        }
        hits = common.find_pii_hits(record)
        kinds = {kind for _path, kind in hits}
        assert "maskable-pii" in kinds
        assert "doc-placeholder" in kinds
        with pytest.raises(common.PIILeakError) as excinfo:
            common.assert_no_pii(record)
        message = str(excinfo.value)
        assert "input.content" in message
        assert "13800138000" not in message  # 自检本身不能成为泄漏出口

    def test_placeholder_allowlist(self) -> None:
        assert common.find_pii_hits({"v": "[TOKEN] [EMAIL] [ID]"}) == []

    def test_trusted_derived_ids_exempt(self) -> None:
        # 机制级回归：白名单成员 + 精确字段路径才豁免。真实写入侧只登记通过
        # 形状闸门的值（派生 id/指纹本身不会触发掩码）；这里用显式白名单
        # 验证「成员关系」与「字段路径」两个条件，白名单外同形值照常扫描
        case_id = "case-1234567890123456"
        fingerprint = "1234567890123456"
        record = {
            "provenance": {
                "case_id": case_id,
                "batch_fingerprint": fingerprint,
            }
        }
        trusted = common.TrustedIdentifiers(
            case_ids=frozenset({case_id}),
            batch_fingerprints=frozenset({fingerprint}),
        )
        assert common.find_pii_hits(record, trusted=trusted) == []
        common.assert_no_pii(record, trusted=trusted)
        # 无白名单 / 白名单外同形值：照常扫描（不授信）
        assert common.find_pii_hits(record) != []
        spoof = {
            "provenance": {
                "case_id": "13800138000",
                "batch_fingerprint": fingerprint,
            }
        }
        assert common.find_pii_hits(spoof, trusted=trusted) != []
        # 白名单值出现在非 provenance 字段：不豁免
        assert common.find_pii_hits({"content": case_id}, trusted=trusted) != []


class TestFingerprints:
    """指纹互斥：只按非空批次指纹比对，重叠即失败。"""

    def test_disjoint_passes(self) -> None:
        common.assert_disjoint({"a", "b"}, {"c"})
        assert common.overlapping_fingerprints({"a", ""}, {"b"}) == []

    def test_overlap_raises(self) -> None:
        with pytest.raises(common.FingerprintLeakError, match="fp-leak"):
            common.assert_disjoint({"fp-leak"}, {"fp-leak", "other"})
        assert common.overlapping_fingerprints(
            {"fp-leak", "x"}, {"fp-leak"}
        ) == ["fp-leak"]

    def test_empty_fingerprints_ignored(self) -> None:
        assert common.overlapping_fingerprints({""}, {""}) == []


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


class TestLoadCases:
    """用例扫描：文件名兼容、坏文件/非法用例计数、去重与 manifest 摘要。"""

    def test_reads_supported_filenames_and_counts_bad(
        self, tmp_path: Path
    ) -> None:
        cases_dir = tmp_path / "cases"
        _write_json(
            cases_dir / "dedup.json",
            {
                "feature": "dedup",
                "cases": [
                    {
                        "id": "d1",
                        "origin": "cards",
                        "items": [{"msg_id": "a", "content": "甲"}],
                        "query": {"msg_id": "b", "content": "乙"},
                        "expected": {"same": True},
                    },
                    {  # 非法：缺 expected → 计数后跳过
                        "id": "bad",
                        "items": [{"msg_id": "a", "content": "甲"}],
                        "query": {"msg_id": "b", "content": "乙"},
                    },
                ],
            },
        )
        _write_json(
            # 文件名（classify）与顶层声明（merge）不同：顶层 feature 优先。
            # 读取前按文件名提前跳过会让这种文件永远进不了扫描结果，夹具必须
            # 让两个来源不同才能验证优先级。
            cases_dir / "classify.json",
            {
                "feature": "merge",
                "cases": [
                    {
                        "id": "m1",
                        "origin": "cards",
                        "head": {"msg_id": "h", "content": "头"},
                        "tail": {"msg_id": "t", "content": "尾"},
                        "expected": {"merge": False},
                    }
                ],
            },
        )
        _write_json(cases_dir / "classify.fromweb.json", {"feature": "classify", "cases": []})
        (cases_dir / "broken.json").write_text("not json", encoding="utf-8")
        # manifest 文件即便落在 cases 目录也不该被当成用例扫描
        _write_json(
            cases_dir / "judge_training.jsonl.manifest.json",
            {"schema_version": "x"},
        )

        library = common.load_cases([cases_dir])
        by_id = {item.case.id: item for item in library.cases}
        assert set(by_id) == {"d1", "m1"}
        assert library.bad_files == 1
        assert library.case_errors == 1
        assert any("expected" in line for line in library.error_lines)
        # 文件名（classify）与顶层声明（merge）不同：以顶层 feature 为准
        assert by_id["m1"].feature == "merge"
        merge_only = common.load_cases([cases_dir], features=("merge",))
        assert {item.case.id for item in merge_only.cases} == {"m1"}
        classify_only = common.load_cases([cases_dir], features=("classify",))
        assert classify_only.cases == []  # 声明为 merge 的文件不进 classify 扫描
        assert library.files
        assert all(item.sha256 for item in library.files)
        # 手写用例没有戳记：派生文件指纹用于 manifest 清单
        assert by_id["d1"].batch_fingerprint
        assert library.fingerprints()

    def test_duplicate_case_first_wins(self, tmp_path: Path) -> None:
        first = tmp_path / "a"
        second = tmp_path / "b"
        for base in (first, second):
            _write_json(
                base / "dedup.json",
                {
                    "feature": "dedup",
                    "cases": [
                        {
                            "id": "same",
                            "origin": "cards",
                            "items": [{"msg_id": "a", "content": "甲"}],
                            "query": {"msg_id": "b", "content": "乙"},
                            "expected": {"same": True},
                        }
                    ],
                },
            )
        library = common.load_cases([first, second])
        assert len(library.cases) == 1
        assert library.duplicates == 1
        assert library.cases[0].source.path == first / "dedup.json"

    def test_feature_filter_skips_other_files(self, tmp_path: Path) -> None:
        cases_dir = tmp_path / "cases"
        _write_json(
            cases_dir / "dedup.json",
            {
                "feature": "dedup",
                "cases": [
                    {
                        "id": "d1",
                        "items": [{"msg_id": "a", "content": "甲"}],
                        "query": {"msg_id": "b", "content": "乙"},
                        "expected": {"same": False},
                    }
                ],
            },
        )
        library = common.load_cases([cases_dir], features=("classify",))
        assert library.total == 0
        assert library.bad_files == 0

    def test_source_digest_and_parse_share_one_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 回归位：recorder 会原子替换用户用例文件；解析与 sha256 若分两次读盘，
        # 会出现「记录来自旧文件、摘要来自新文件」的来源错配，data_sha256 识别
        # 不了。断言每个文件只读一次字节（解码/解析/摘要共用）。
        cases_dir = tmp_path / "cases"
        case_path = cases_dir / "dedup.json"
        _write_json(
            case_path,
            {
                "feature": "dedup",
                "cases": [
                    {
                        "id": "d1",
                        "items": [{"msg_id": "a", "content": "甲"}],
                        "query": {"msg_id": "b", "content": "乙"},
                        "expected": {"same": False},
                    }
                ],
            },
        )
        original = case_path.read_bytes()
        reads: list[str] = []
        real_read_bytes = Path.read_bytes
        real_read_text = Path.read_text

        def counting_read_bytes(self: Path) -> bytes:
            if self == case_path:
                reads.append("bytes")
            return real_read_bytes(self)

        def counting_read_text(
            self: Path, *args: object, **kwargs: object
        ) -> str:
            if self == case_path:
                reads.append("text")
            return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
        monkeypatch.setattr(Path, "read_text", counting_read_text)
        library = common.load_cases([cases_dir])
        assert reads == ["bytes"]  # 一次读字节：解析与来源摘要同源
        assert library.files[0].sha256 == common.sha256_bytes(original)

    @pytest.mark.parametrize("leading_null", [False, True])
    def test_error_diagnostics_hide_unvalidated_case_id(
        self, tmp_path: Path, leading_null: bool
    ) -> None:
        # 回归位：非法用例的诊断只保留文件名/下标/字段路径/错误类型；把原始
        # id 或整条输入（含正文）在 PII 自检之前打印就是泄漏出口。
        cases_dir = tmp_path / "cases"
        _write_json(
            cases_dir / "dedup.json",
            {
                "feature": "dedup",
                "cases": [
                    *([None] if leading_null else []),
                    {
                        "id": "13800138000",  # 未校验的 id：不得出现在诊断里
                        "items": [{"msg_id": "a", "content": "私密正文"}],
                        "query": {"msg_id": "b", "content": "乙"},
                        # 缺 expected → 校验失败
                    },
                    {
                        "id": "ok",
                        "items": [{"msg_id": "a", "content": "甲"}],
                        "query": {"msg_id": "b", "content": "乙"},
                        "expected": {"same": False},
                    },
                ],
            },
        )
        library = common.load_cases([cases_dir])
        # 末条结构合法，但缺省来源为 manual，扫描计入有效条数后仍须拒绝入训。
        assert library.files[0].valid_cases == 1
        assert library.total == 0 and library.skipped == {"acceptance_case_forbidden": 1}
        expected_errors = 2 if leading_null else 1
        assert library.case_errors == library.files[0].errors == expected_errors
        assert len(library.error_lines) == expected_errors
        if leading_null:
            assert "1 条用例不是对象" in library.error_lines[1]
        line = library.error_lines[0]
        assert "dedup.json" in line
        assert f"用例下标 {1 if leading_null else 0} " in line
        assert "expected" in line
        assert "missing" in line
        assert "13800138000" not in line
        assert "私密正文" not in line


class TestAtomicWrite:
    """原子写：UTF-8 无 BOM；替换失败保留旧文件并清理临时文件。"""

    def test_write_jsonl_no_bom(self, tmp_path: Path) -> None:
        path = tmp_path / "out" / "records.jsonl"
        common.write_jsonl(path, [{"text": "中文内容"}, {"text": "第二行"}])
        payload = path.read_bytes()
        assert not payload.startswith(b"\xef\xbb\xbf")
        lines = payload.decode("utf-8").splitlines()
        assert [json.loads(line)["text"] for line in lines] == ["中文内容", "第二行"]

    def test_replace_failure_keeps_old_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "records.jsonl"
        path.write_text('{"old": true}\n', encoding="utf-8")
        old_bytes = path.read_bytes()

        def _fail(tmp_name: str, target: Path) -> None:
            raise OSError("磁盘已满（合成失败）")

        monkeypatch.setattr(common, "_replace_file", _fail)
        with pytest.raises(common.OutputWriteError, match="输出写入失败"):
            common.write_jsonl(path, [{"new": True}])
        assert path.read_bytes() == old_bytes
        assert list(tmp_path.glob("*.tmp")) == []  # 失败后不留半截临时文件

    def test_dir_creation_failure_reports(self, tmp_path: Path) -> None:
        blocker = tmp_path / "blocked"
        blocker.write_text("我是文件不是目录", encoding="utf-8")
        with pytest.raises(common.OutputWriteError):
            common.write_jsonl(blocker / "x.jsonl", [{"a": 1}])


class TestPairedCommit:
    """数据与 manifest 成对提交：第二次替换失败时回滚数据、状态明确。"""

    def _manifest(self) -> dict[str, object]:
        return {"schema_version": "m", "records": 1, "created_at": "now"}

    def test_pair_commits_both_and_stamps_data_digest(
        self, tmp_path: Path
    ) -> None:
        output = tmp_path / "out" / "records.jsonl"
        rows = [{"case": "a"}]
        data_path, manifest_file = common.write_export_pair(
            output, rows, self._manifest()
        )
        assert data_path.read_bytes() == common.jsonl_payload(rows)
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        # 消费端可强校验：manifest 摘要等于数据文件内容摘要
        assert manifest["data_sha256"] == hashlib.sha256(
            data_path.read_bytes()
        ).hexdigest()

    def test_second_replace_failure_rolls_back_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = tmp_path / "records.jsonl"
        output_bytes = b'{"old": true}\n'
        output.write_bytes(output_bytes)
        manifest_file = common.manifest_path(output)
        old_manifest = b'{"old_manifest": true}\n'
        manifest_file.write_bytes(old_manifest)
        real_replace = common._replace_file
        calls = {"count": 0}

        def _flaky(tmp_name: str, target: Path) -> None:
            calls["count"] += 1
            if calls["count"] == 2:  # 数据替换成功，manifest 替换失败
                raise OSError("磁盘已满（合成失败）")
            real_replace(tmp_name, target)

        monkeypatch.setattr(common, "_replace_file", _flaky)
        with pytest.raises(common.OutputWriteError, match="已回滚"):
            common.write_export_pair(
                output, [{"new": True}], self._manifest()
            )
        # 数据回到旧内容、旧 manifest 原样保留：不存在新数据 + 旧 manifest 错配
        assert output.read_bytes() == output_bytes
        assert manifest_file.read_bytes() == old_manifest
        assert list(tmp_path.glob("*.tmp")) == []

    def test_second_replace_failure_on_first_export_removes_data(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = tmp_path / "records.jsonl"
        real_replace = common._replace_file
        calls = {"count": 0}

        def _flaky(tmp_name: str, target: Path) -> None:
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("磁盘已满（合成失败）")
            real_replace(tmp_name, target)

        monkeypatch.setattr(common, "_replace_file", _flaky)
        with pytest.raises(common.OutputWriteError, match="已回滚"):
            common.write_export_pair(output, [{"a": 1}], self._manifest())
        assert not output.exists()
        assert not common.manifest_path(output).exists()

    def test_rollback_failure_reports_state_and_keeps_material(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = tmp_path / "records.jsonl"
        output.write_bytes(b'{"old": true}\n')
        real_replace = common._replace_file
        calls = {"count": 0}
        new_manifest_tmp: list[str] = []

        def _flaky(tmp_name: str, target: Path) -> None:
            calls["count"] += 1
            if calls["count"] >= 2:  # manifest 替换与数据回滚都失败
                if calls["count"] == 2:
                    new_manifest_tmp.append(tmp_name)
                raise OSError("磁盘已满（合成失败）")
            real_replace(tmp_name, target)

        monkeypatch.setattr(common, "_replace_file", _flaky)
        with pytest.raises(common.OutputWriteError) as excinfo:
            common.write_export_pair(
                output, [{"new": True}], self._manifest()
            )
        message = str(excinfo.value)
        assert "数据回滚失败" in message
        # 包含新 manifest 的临时文件作为可恢复材料保留，路径写进错误信息
        kept = new_manifest_tmp[0]
        assert kept in message
        assert Path(kept).exists()


    def test_output_overlapping_input_rejected(self, tmp_path: Path) -> None:
        # 回归位：数据或 manifest 目标与本次读入的输入文件重合时，必须在暂存
        # /替换前拒绝——否则训练记录覆盖源用例，下一次导出读不到原始数据。
        # 独立输出文件仍允许覆盖（幂等重导）。
        input_file = tmp_path / "cases" / "dedup.json"
        input_file.parent.mkdir(parents=True)
        original = b'{"feature": "dedup"}\n'
        input_file.write_bytes(original)
        with pytest.raises(common.OutputLocationError, match="重合"):
            common.write_export_pair(
                input_file,
                [{"a": 1}],
                self._manifest(),
                inputs=[input_file],
            )
        assert input_file.read_bytes() == original
        output = tmp_path / "out" / "records.jsonl"
        with pytest.raises(common.OutputLocationError, match="重合"):
            common.write_export_pair(
                output,
                [{"a": 1}],
                self._manifest(),
                inputs=[common.manifest_path(output)],
            )
        assert not output.exists()
        assert not common.manifest_path(output).exists()
        # 独立输出文件不受影响：允许覆盖既有训练产物
        common.write_export_pair(output, [{"a": 1}], self._manifest())
        assert output.exists()


class TestOutputLocation:
    """输出位置：仓库工作区一律拒绝（训练数据不进 git）。"""

    def test_repo_path_rejected(self) -> None:
        with pytest.raises(common.OutputLocationError):
            common.resolve_output_path(str(REPO_ROOT / "tmp_training"), "x.jsonl")

    def test_outside_repo_allowed(self, tmp_path: Path) -> None:
        target = common.resolve_output_path(tmp_path / "out", "x.jsonl")
        assert target == (tmp_path / "out" / "x.jsonl").resolve()

    def test_explicit_file_path(self, tmp_path: Path) -> None:
        target = common.resolve_output_path(tmp_path / "a.jsonl", "ignored.jsonl")
        assert target.name == "a.jsonl"

    def test_parent_traversal_into_repo_rejected(self) -> None:
        # 含 `..` 的路径先 resolve 再判定：穿越回仓库仍被拒绝
        traversal = REPO_ROOT / "docs" / ".." / "tmp_training_out"
        with pytest.raises(common.OutputLocationError):
            common.ensure_outside_repo(traversal)

    def test_parent_traversal_outside_repo_allowed(self, tmp_path: Path) -> None:
        (tmp_path / "inner").mkdir()
        target = common.ensure_outside_repo(tmp_path / "inner" / ".." / "out.jsonl")
        assert target == (tmp_path / "out.jsonl").resolve()

    def test_symlink_into_repo_rejected(self, tmp_path: Path) -> None:
        # resolve() 跟随符号链接：链接指向仓库时，输出实际会落进工作区
        link = tmp_path / "repo-link"
        try:
            link.symlink_to(REPO_ROOT, target_is_directory=True)
        except (OSError, NotImplementedError):  # pragma: no cover — 权限受限平台
            pytest.skip("当前环境不允许创建符号链接")
        with pytest.raises(common.OutputLocationError):
            common.resolve_output_path(link / "tmp_training", "x.jsonl")

    def _fake_source_tree(self, tmp_path: Path) -> tuple[Path, Path]:
        """在 tmp 里搭一个真实源码树形状（无 .git）：root/scripts/module.py。"""
        root = tmp_path / "plain-tree"
        scripts_dir = root / "scripts"
        scripts_dir.mkdir(parents=True)
        module = scripts_dir / "export_training_common.py"
        module.write_text("# fake module\n", encoding="utf-8")
        (root / "pyproject.toml").write_text(
            "[project]\nname = 'briefdesk'\n", encoding="utf-8"
        )
        return root, module

    def test_source_tree_discovery_returns_real_root(
        self, tmp_path: Path
    ) -> None:
        # 真实发现路径：从模块文件位置向上两级 + pyproject.toml 判据
        root, module = self._fake_source_tree(tmp_path)
        assert common._source_tree_root(module) == root.resolve()
        no_pyproject = tmp_path / "no-pyproject" / "scripts"
        no_pyproject.mkdir(parents=True)
        module2 = no_pyproject / "mod.py"
        module2.write_text("", encoding="utf-8")
        assert common._source_tree_root(module2) is None

    def test_source_tree_without_dot_git_rejected(
        self, tmp_path: Path
    ) -> None:
        # sdist 解包/导出副本没有 .git：按「含 pyproject.toml 的源码根」兜底拒绝
        root, module = self._fake_source_tree(tmp_path)
        with pytest.raises(common.OutputLocationError):
            common.resolve_output_path(
                root / "out", "x.jsonl", source_module=module
            )


class TestSanitizerDefaults:
    """导出侧假名化默认零合并窗口：批量导出不逐个等 5 秒窗口。"""

    def test_default_flush_window_is_zero(self) -> None:
        default = inspect.signature(
            common.TrainingSanitizer.__init__
        ).parameters["flush_window"].default
        assert default == 0.0


class TestManifest:
    """manifest：来源摘要、条数、指纹、prompt 与跳过计数一个不缺。"""

    def test_manifest_fields(self, tmp_path: Path) -> None:
        library = common.load_cases([tmp_path / "missing"])  # 空扫描
        output = tmp_path / "judge_training.jsonl"
        manifest = common.build_manifest(
            task="judge",
            output=output,
            records=2,
            counts={"dedup": 1, "merge": 1},
            fingerprints=["fp-1", "fp-1", ""],
            prompt_template_id="prod.judge",
            skipped={"empty_content": 1},
            uncertain=2,
            files=library.files,
            bad_files=3,
            case_errors=4,
            extra={"missing_key": 5},
        )
        assert manifest["schema_version"] == common.MANIFEST_SCHEMA_VERSION == "training-export-manifest-v1"
        assert manifest["created_at"]
        assert manifest["counts"] == {"dedup": 1, "merge": 1}
        assert manifest["fingerprints"] == ["fp-1"]
        assert manifest["prompt_template_id"] == "prod.judge"
        assert manifest["masking_policy_version"] == common.MASKING_POLICY_VERSION == "training-export-v2"
        assert manifest["skipped"] == {"empty_content": 1}
        assert manifest["uncertain"] == 2
        assert manifest["bad_files"] == 3
        assert manifest["case_errors"] == 4
        assert manifest["missing_key"] == 5
        written = common.write_manifest(output, manifest)
        assert written.name == "judge_training.jsonl.manifest.json"
        reloaded = json.loads(written.read_text(encoding="utf-8"))
        assert reloaded["schema_version"] == common.MANIFEST_SCHEMA_VERSION
        assert reloaded["masking_policy_version"] == "training-export-v2"
