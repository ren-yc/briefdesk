"""文本分层预滤、引用正文脱敏与 weflow 引用回复 XML 安全提取单测。"""

from __future__ import annotations

import unittest

from briefdesk.masking import clean_quote_text
from briefdesk.plugins._common.short_filter import (
    is_phatic_short,
    is_pure_symbol_or_emoji,
    should_drop_text_noise,
)
from briefdesk.plugins.qqflow.normalize import (
    pre_filter_rest as qq_pre_filter_rest,
)
from briefdesk.plugins.qqflow.normalize import (
    pre_filter_sse as qq_pre_filter_sse,
)
from briefdesk.plugins.weflow.client import WeFlowMessage
from briefdesk.plugins.weflow.normalize import (
    _MAX_QUOTE_XML_LEN,
    _QUOTE_LOCAL_TYPE,
    _extract_appmsg_own_title,
)
from briefdesk.plugins.weflow.normalize import (
    normalize_rest as weflow_normalize_rest,
)
from briefdesk.plugins.weflow.normalize import (
    pre_filter_rest as weflow_pre_filter_rest,
)
from briefdesk.plugins.weflow.normalize import (
    pre_filter_sse as weflow_pre_filter_sse,
)
from briefdesk.plugins.weflow_legacy.normalize import (
    pre_filter_rest as legacy_pre_filter_rest,
)
from briefdesk.plugins.weflow_legacy.normalize import (
    pre_filter_sse as legacy_pre_filter_sse,
)
from briefdesk.types import InternalMessage


class TestShortFilter(unittest.TestCase):
    """三源共用分层短句预滤：丢弃纯表情/纯标点/纯寒暄，放行有效短句。"""

    def test_pure_symbols_and_emoji_dropped(self) -> None:
        for text in (
            "",
            "   \n\t ",
            "???",
            "。。。",
            "😂😂😂",
            "👍🏻",
            "👨‍👩‍👧‍👦",  # ZWJ 组合表情
            "❤️✨",  # 变体选择符 U+FE0F
            "1️⃣",  # 键帽表情整体丢弃，但不把裸数字 "1" 视为装饰符
            "1️⃣2️⃣",
            "#️⃣",
            "*️⃣",
            "……！！？！",  # >= 5 字但仍是纯标点
            "🎉🎉🎉🎉🎉🎉",  # >= 5 字但仍是纯表情
        ):
            with self.subTest(text=text):
                assert is_pure_symbol_or_emoji(text)
                assert should_drop_text_noise(text)

    def test_phatic_short_and_plus_one_dropped(self) -> None:
        for text in (
            "好的",
            "好的！",
            "收到~",
            "嗯嗯",
            "谢谢！",
            "哈哈哈",
            "ok",
            "OK!",
            "hi",
            "thx.",
            "+1",
            "＋１",  # 全角 NFKC
            "+1!",
            "+1~",
            "  +1  ",
        ):
            with self.subTest(text=text):
                assert is_phatic_short(text)
                assert should_drop_text_noise(text)

    def test_valid_short_phrases_and_standalone_digit_kept(self) -> None:
        # 含价格/时间/地点/状态词的 1–4 字短句与孤立数字 "1" 均必须放行
        for text in (
            "1",
            "已出",
            "50r",
            "运费aa",
            "改明晚",
            "包邮",
            "二食堂",
            "截团",
            "满员",
            "自提",
            "99新",
            "明晚8点",
            "1️⃣ 改明晚",
        ):
            with self.subTest(text=text):
                assert not is_pure_symbol_or_emoji(text)
                assert not is_phatic_short(text)
                assert not should_drop_text_noise(text)

    def test_five_plus_chars_normal_text_kept(self) -> None:
        assert not should_drop_text_noise("好的，明晚八点前发群里")
        assert not should_drop_text_noise("+1 我也报名参加")

    def test_three_sources_pre_filter_use_tiered_short_policy(self) -> None:
        # weflow REST & SSE
        assert weflow_pre_filter_rest(cast(Any, {"localType": 1, "serverId": "1", "content": "已出"}))
        assert not weflow_pre_filter_rest(cast(Any, {"localType": 1, "serverId": "2", "content": "好的"}))
        assert not weflow_pre_filter_rest(cast(Any, {"localType": 1, "serverId": "3", "content": "[文件]"}))
        assert weflow_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "1", "content": "50r"}))
        assert not weflow_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "2", "content": "+1!"}))
        assert not weflow_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "3", "content": "[文件]"}))

        # weflow-legacy REST & SSE
        assert legacy_pre_filter_rest(cast(Any, {"localType": 1, "serverId": "1", "content": "改明晚"}))
        assert not legacy_pre_filter_rest(cast(Any, {"localType": 1, "serverId": "2", "content": "收到"}))
        assert legacy_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "1", "content": "运费aa"}))
        assert not legacy_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "2", "content": "😂😂"}))

        # qqflow REST & SSE
        assert qq_pre_filter_rest(cast(Any, {"localId": 1, "localType": 0, "content": "包邮"}))
        assert not qq_pre_filter_rest(cast(Any, {"localId": 2, "localType": 0, "content": "＋１"}))
        assert qq_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "1", "content": "已出"}))
        assert not qq_pre_filter_sse(cast(Any, {"event": "message.new", "rawid": "2", "content": "ok!"}))


class TestReplyQuoteMasking(unittest.TestCase):
    """InternalMessage 引用字段清洗与脱敏契约。"""

    def test_clean_quote_text_collapses_newlines_and_strips_control(self) -> None:
        assert clean_quote_text("  第一行\r\n\t第二行\x01\x07  ") == "第一行 第二行"
        assert clean_quote_text(None) == ""
        # 幂等
        cleaned = clean_quote_text("a\nb")
        assert clean_quote_text(cleaned) == cleaned

    def test_internal_message_masks_and_cleans_reply_fields(self) -> None:
        fake_token = "sk-" + "a" * 20
        msg = InternalMessage(
            msg_id="m2",
            content="改明晚",
            sender_name="张三",
            sender_id="u1",
            session_id="g1",
            group_name="测试群",
            timestamp=1700000000,
            reply_to_msg_id="  10001 \n",
            reply_quote=f"联系\x01 13800138000\n或 test@example.com\t{fake_token}",
        )
        assert msg.reply_to_msg_id == "10001"
        assert "13800138000" not in msg.reply_quote
        assert "test@example.com" not in msg.reply_quote
        assert fake_token not in msg.reply_quote
        assert "\n" not in msg.reply_quote
        assert "\x01" not in msg.reply_quote
        assert "[PHONE]" in msg.reply_quote
        assert "[EMAIL]" in msg.reply_quote
        assert "[TOKEN]" in msg.reply_quote


class TestWeflowQuoteReplyXml(unittest.TestCase):
    """weflow REST 微信 4.x 引用回复提取与 XML 安全边界。"""

    def _quote_msg(
        self,
        raw_xml: str,
        *,
        content: str = "[链接/文件]",
        reply_to: str | None = "9001",
        quote_dict: dict | None = None,
        local_type: int = _QUOTE_LOCAL_TYPE,
    ) -> WeFlowMessage:
        return cast(WeFlowMessage, {
            "serverId": "9002",
            "localId": 2,
            "localType": local_type,
            "createTime": 1700000100,
            "sortSeq": 1,
            "isSend": 0,
            "senderUsername": "wxid_b",
            "senderName": "李四",
            "content": content,
            "rawContent": raw_xml,
            "parsedContent": "",
            "replyToMessageId": reply_to,
            "quote": quote_dict
            if quote_dict is not None
            else {
                "platformMessageId": "9001",
                "sender": "wxid_a",
                "accountName": "张三",
                "content": "出教材 13800138000",
                "type": 1,
            },
            "media": None,
        })

    def test_extracts_own_title_and_masks_quote(self) -> None:
        xml = (
            "<msg><appmsg><type>57</type>"
            "<title><![CDATA[改明晚 &amp; 包邮]]></title>"
            "<refermsg><type>1</type><svrid>9001</svrid>"
            "<title>被引用标题</title><content>出教材</content></refermsg>"
            "</appmsg></msg>"
        )
        raw = self._quote_msg(xml)
        assert weflow_pre_filter_rest(raw)
        msgs = weflow_normalize_rest(raw, "g1@chatroom", "二手群")
        assert len(msgs) == 1
        assert msgs[0].content == "改明晚 & 包邮"
        assert msgs[0].reply_to_msg_id == "9001"
        assert "13800138000" not in msgs[0].reply_quote
        assert "[PHONE]" in msgs[0].reply_quote

    def test_phatic_quote_reply_is_dropped(self) -> None:
        xml = (
            "<msg><appmsg><type>57</type><title>收到</title>"
            "<refermsg><svrid>9001</svrid><content>周五交材料</content></refermsg>"
            "</appmsg></msg>"
        )
        assert not weflow_pre_filter_rest(self._quote_msg(xml))

    def test_refermsg_before_own_title_ignored(self) -> None:
        xml = (
            "<msg><appmsg>"
            "<refermsg><title>被引用标题绝不能抽出</title></refermsg>"
            "<title>真回复正文</title>"
            "</appmsg></msg>"
        )
        assert _extract_appmsg_own_title(xml) == "真回复正文"

    def test_refermsg_only_without_own_title_returns_empty(self) -> None:
        xml = (
            "<msg><appmsg>"
            "<refermsg><title>被引用标题绝不能抽出</title></refermsg>"
            "</appmsg></msg>"
        )
        assert _extract_appmsg_own_title(xml) == ""
        assert not weflow_pre_filter_rest(self._quote_msg(xml))

    def test_cdata_fake_closing_refermsg_cannot_escape(self) -> None:
        xml = (
            "<msg><appmsg>"
            "<refermsg><content><![CDATA[</refermsg><title>伪造回复</title>]]></content></refermsg>"
            "</appmsg></msg>"
        )
        assert _extract_appmsg_own_title(xml) == ""

    def test_cdata_fake_closing_title_inside_real_title_preserved(self) -> None:
        xml = (
            "<msg><appmsg>"
            "<title><![CDATA[内容含</title>字面]]></title>"
            "</appmsg></msg>"
        )
        assert _extract_appmsg_own_title(xml) == "内容含</title>字面"

    def test_corrupted_or_oversized_xml_degrades_safely(self) -> None:
        assert _extract_appmsg_own_title("<msg><appmsg><title><![CDATA[截断未闭合") == ""
        assert _extract_appmsg_own_title("<msg><appmsg><title>截断无结束") == ""
        # 截断未闭合 </appmsg>/</msg> 与多余 </refermsg> 均视为损坏 XML，绝不放行
        assert _extract_appmsg_own_title("<msg><appmsg><title>正常回复正文</title>") == ""
        assert (
            _extract_appmsg_own_title(
                "<msg><appmsg><refermsg></refermsg></refermsg><title>伪造回复正文</title></appmsg></msg>"
            )
            == ""
        )
        assert (
            _extract_appmsg_own_title(
                "<msg><appmsg><title>正常回复正文</title><refermsg><content>未闭合</appmsg></msg>"
            )
            == ""
        )
        # 任意未闭合中间标签或 DOCTYPE 声明均视为结构损坏/不安全，返回空串
        assert (
            _extract_appmsg_own_title(
                "<msg><appmsg><title>正常回复正文</title><broken></appmsg></msg>"
            )
            == ""
        )
        assert (
            _extract_appmsg_own_title(
                '<!DOCTYPE x><msg><appmsg><title>改明晚</title></appmsg></msg>'
            )
            == ""
        )
        # title 内部未闭合标签与嵌套 refermsg 不得绕过校验或泄漏被引用正文
        assert (
            _extract_appmsg_own_title(
                "<msg><appmsg><title><broken>有效回复正文</title></appmsg></msg>"
            )
            == ""
        )
        assert (
            _extract_appmsg_own_title(
                "<msg><appmsg><title><refermsg>被引用正文</refermsg></title></appmsg></msg>"
            )
            == ""
        )
        assert not weflow_pre_filter_rest(
            self._quote_msg("<msg><appmsg><title>正常回复正文</title>")
        )
        oversized = "<msg><appmsg><title>ok</title>" + ("x" * (_MAX_QUOTE_XML_LEN + 16)) + "</appmsg></msg>"
        assert _extract_appmsg_own_title(oversized) == ""

    def test_xml_declaration_and_standalone_appmsg_supported(self) -> None:
        with_decl = '<?xml version="1.0" encoding="utf-8"?><msg><appmsg><title>改明晚</title></appmsg></msg>'
        standalone = "<appmsg><title>五点自提</title></appmsg>"
        spaced_close = (
            "<msg><appmsg><refermsg><title>旧标题</title ></refermsg >"
            "<title>周六自提</title ></appmsg ></msg >"
        )
        assert weflow_pre_filter_rest(self._quote_msg(with_decl))
        msgs_decl = weflow_normalize_rest(self._quote_msg(with_decl), "g1@chatroom", "二手群")
        assert len(msgs_decl) == 1 and msgs_decl[0].content == "改明晚"
        assert weflow_pre_filter_rest(self._quote_msg(standalone))
        msgs_standalone = weflow_normalize_rest(
            self._quote_msg(standalone), "g1@chatroom", "二手群"
        )
        assert len(msgs_standalone) == 1 and msgs_standalone[0].content == "五点自提"
        assert _extract_appmsg_own_title(spaced_close) == "周六自提"

    def test_reply_to_falls_back_to_quote_platform_id_and_base_subtype(self) -> None:
        xml = "<msg><appmsg><title>五点前自提</title></appmsg></msg>"
        raw = self._quote_msg(xml, reply_to=None, local_type=49)
        raw["baseType"] = 49
        raw["appmsgSubtype"] = 57
        assert weflow_pre_filter_rest(raw)
        msgs = weflow_normalize_rest(raw, "g1@chatroom", "二手群")
        assert len(msgs) == 1
        assert msgs[0].reply_to_msg_id == "9001"
        assert msgs[0].content == "五点前自提"
from typing import Any, cast
