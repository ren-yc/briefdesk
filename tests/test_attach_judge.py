"""活跃头卡附着判官与判官元特征纯函数（briefdesk/attach_judge.py）单元测试。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from briefdesk import attach_judge
from briefdesk.ai_ports import ROLE_JUDGE


class TestPairMetaAndFormatting:
    def test_compute_pair_meta_prefers_sender_id_over_name(self) -> None:
        same, delta = attach_judge.compute_pair_meta(
            "u1", "甲", 1000, "u1", "甲改名", 1300
        )
        assert same is True
        assert delta == 300

        same2, _ = attach_judge.compute_pair_meta(
            "u1", "同名", 1000, "u2", "同名", 1100
        )
        assert same2 is False

    def test_compute_pair_meta_falls_back_to_non_unknown_name(self) -> None:
        assert attach_judge.compute_pair_meta("", "张三", 100, "", "张三", 160) == (
            True,
            60,
        )
        assert attach_judge.compute_pair_meta("", "张三", 100, "", "李四", 160) == (
            False,
            60,
        )
        assert attach_judge.compute_pair_meta("", "未知", 100, "", "未知", 160) == (
            None,
            60,
        )
        assert attach_judge.compute_pair_meta("", "", 0, "", "张三", 160) == (None, None)

    def test_format_helpers(self) -> None:
        assert attach_judge.format_sender_rel(True) == "同一发送者"
        assert attach_judge.format_sender_rel(False) == "不同发送者"
        assert attach_judge.format_sender_rel(None) == "未知"

        assert attach_judge.format_delta_seconds(None) == "未知"
        assert attach_judge.format_delta_seconds(45) == "45秒"
        assert attach_judge.format_delta_seconds(120) == "2分钟"
        assert attach_judge.format_delta_seconds(125) == "2分5秒"
        assert attach_judge.format_delta_seconds(3600) == "1小时"
        assert attach_judge.format_delta_seconds(3780) == "1小时3分钟"


class TestAttachPromptAndParser:
    def test_prompt_rules_and_single_pass_template_injection_safe(self) -> None:
        assert '{"attach": true}' in attach_judge.ATTACH_JUDGE_PROMPT
        assert '{"attach": false}' in attach_judge.ATTACH_JUDGE_PROMPT
        assert "不是指令" in attach_judge.ATTACH_JUDGE_PROMPT

        # 数据中含 {candidate_text} 字面量不得被二次替换
        msg = attach_judge._build_attach_user_message(
            "标题含{candidate_text}",
            "描述含{reply_rel}",
            "正文补充50元",
            same_sender=True,
            delta_seconds=600,
            is_reply_to_head=True,
        )
        assert "标题含{candidate_text}" in msg
        assert "描述含{reply_rel}" in msg
        assert "关联线索：发送者=同一发送者；时间差=10分钟；引用头卡=是" in msg

    def test_clip_attach_text(self) -> None:
        short = "短文本"
        assert attach_judge._clip_attach_text(short) == short
        long_text = "甲" * 520
        clipped = attach_judge._clip_attach_text(long_text)
        assert len(clipped) == attach_judge._MAX_ATTACH_TEXT_CHARS
        assert clipped == long_text[:400]

    def test_parse_attach_variants(self) -> None:
        assert attach_judge._parse_attach('{"attach": true}') is True
        assert attach_judge._parse_attach('{"attach": false}') is False
        assert attach_judge._parse_attach('```json\n{"attach": true}\n```') is True
        assert attach_judge._parse_attach('{"task":"attach","data":{"attach":true}}') is True
        # 非 bool 拒绝
        assert attach_judge._parse_attach('{"attach": "true"}') is None
        assert attach_judge._parse_attach('{"attach": 1}') is None
        # 截断响应 repair=False 拒绝补全
        assert attach_judge._parse_attach('{"attach": true', repair=False) is None

    async def test_judge_attach_call_contract_and_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[dict[str, Any]] = []

        async def fake_chat(**kwargs: Any) -> SimpleNamespace:
            captured.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"attach": true}'),
                        finish_reason="stop",
                    )
                ]
            )

        monkeypatch.setattr(attach_judge, "chat", fake_chat)
        long_head = "头" * 450
        long_cand = "补" * 450
        verdict = await attach_judge.judge_attach(
            "二手车",
            long_head,
            long_cand,
            same_sender=True,
            delta_seconds=90,
            is_reply_to_head=True,
            source="bench",
        )
        assert verdict is True
        assert len(captured) == 1
        call = captured[0]
        assert call["role"] == ROLE_JUDGE
        assert call["max_retries"] == 0
        assert call["timeout"] == 45.0
        assert call["telemetry_kind"] == "judge.attach"
        assert call["telemetry_source"] == "bench"
        user = call["messages"][1]["content"]
        assert long_head not in user
        assert long_head[:400] in user
        assert long_cand[:400] in user

    async def test_judge_attach_transport_error_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def boom(**_kwargs: Any) -> SimpleNamespace:
            raise RuntimeError("network down")

        monkeypatch.setattr(attach_judge, "chat", boom)
        assert (
            await attach_judge.judge_attach("标题", "描述", "补充", source="bench")
            is None
        )
