import unittest
from typing import cast

from server.bot.base import BotAdapter
from server.research.progress import ResearchProgressReporter, _result_card


class FakeProgressAdapter:
    supports_message_edit = True

    def __init__(self):
        self.thread_cards = []
        self.quote_cards = []
        self.quote_messages = []
        self.messages = []
        self.sent_cards = []
        self.edits = []

    async def send_message(self, chat_id: str, text: str, **kwargs) -> None:
        self.messages.append((chat_id, text))

    async def send_card(self, chat_id: str, card: dict) -> None:
        self.sent_cards.append((chat_id, card))

    async def send_card_returning_id(self, chat_id: str, card: dict) -> str | None:
        self.sent_cards.append((chat_id, card))
        return "status-card"

    async def reply_card_in_thread(self, chat_id: str, message_id: str, card: dict) -> str | None:
        self.thread_cards.append((chat_id, message_id, card))
        return "result-card"

    async def reply_card_to_message(self, chat_id: str, message_id: str, card: dict) -> str | None:
        self.quote_cards.append((chat_id, message_id, card))
        return f"quote-card-{len(self.quote_cards)}"

    async def reply_to_message(self, chat_id: str, message_id: str, text: str) -> str | None:
        self.quote_messages.append((chat_id, message_id, text))
        return f"quote-message-{len(self.quote_messages)}"

    async def edit_message(self, chat_id: str, message_id: str, text: str) -> None:
        self.edits.append((chat_id, message_id, text))


class StrictTableLimitAdapter(FakeProgressAdapter):
    async def reply_card_in_thread(self, chat_id: str, message_id: str, card: dict) -> str | None:
        if str(card["elements"]).count("| --- | --- |") > 1:
            raise RuntimeError(
                "Feishu card reply failed: 230099 - Failed to create card content, "
                "ext=ErrCode: 11310; ErrMsg: card table number over limit; ErrorValue: table;"
            )
        return await super().reply_card_in_thread(chat_id, message_id, card)


class ResearchProgressReporterTest(unittest.IsolatedAsyncioTestCase):
    async def test_finish_replies_with_result_card(self):
        adapter = FakeProgressAdapter()
        reporter = ResearchProgressReporter(cast(BotAdapter, adapter), "chat-1", "root-msg")

        await reporter.start("Agent 处理中...")
        result_id = await reporter.finish("这是研究结论")

        self.assertEqual(result_id, "result-card")
        self.assertEqual(adapter.thread_cards[-1][1], "root-msg")
        result_card = adapter.thread_cards[-1][2]
        self.assertEqual(result_card["header"]["template"], "green")
        self.assertEqual(result_card["header"]["title"]["content"], "Reveal · 研究结果")
        self.assertEqual(result_card["elements"][0]["tag"], "note")
        self.assertIn("继续回复这条结果即可追问", str(result_card["elements"][0]))
        self.assertIn("研究流程", str(result_card["elements"]))
        self.assertIn("这是研究结论", str(result_card["elements"]))
        self.assertFalse(adapter.messages)

    async def test_finish_quotes_source_message_without_thread(self):
        adapter = FakeProgressAdapter()
        reporter = ResearchProgressReporter(
            cast(BotAdapter, adapter),
            "chat-1",
            quote_message_id="user-msg",
        )

        await reporter.start("Agent 处理中...")
        result_id = await reporter.finish("这是研究结论")

        self.assertEqual(result_id, "quote-card-2")
        self.assertEqual([item[1] for item in adapter.quote_cards], ["user-msg", "user-msg"])
        self.assertEqual(adapter.edits[0][1], "quote-card-1")
        self.assertEqual(adapter.thread_cards, [])
        result_card = adapter.quote_cards[-1][2]
        self.assertIn("继续回复这条结果即可追问", str(result_card["elements"][0]))

    async def test_progress_updates_show_research_stages(self):
        adapter = FakeProgressAdapter()
        reporter = ResearchProgressReporter(cast(BotAdapter, adapter), "chat-1", "root-msg")

        await reporter.start("Agent 处理中...")
        await reporter.on_progress("tool_use", "工具: verified_market_snapshot")
        await reporter.on_progress("tool_use", "工具: market_skill_catalog")

        self.assertGreaterEqual(len(adapter.edits), 2)
        latest_edit = adapter.edits[-1][2]
        self.assertIn("Planner", latest_edit)
        self.assertIn("Evidence", latest_edit)
        self.assertIn("Analyst", latest_edit)
        self.assertIn("Risk Reviewer", latest_edit)
        self.assertIn("verified_market_snapshot", adapter.edits[-2][2])
        self.assertIn("market_skill_catalog", latest_edit)

    async def test_result_card_structures_markdown_body(self):
        card = _result_card(
            "## 结论\n\n- NVDA 继续观察\n- 留意盘前成交量\n\n普通段落说明。",
            step_count=3,
            elapsed_seconds=12.3,
        )

        body = card["elements"]
        rendered = str(body)

        self.assertIn("## 结论", rendered)
        self.assertIn("- NVDA 继续观察", rendered)
        self.assertIn("- 留意盘前成交量", rendered)
        self.assertIn("普通段落说明。", rendered)

    async def test_result_card_renders_markdown_table(self):
        card = _result_card(
            "| Ticker | Move | Reason |\n"
            "| --- | --- | --- |\n"
            "| NVDA | +5.2% | 盘前成交放大 |\n"
            "| TSLA | -3.1% | 指引下调 |",
            step_count=2,
            elapsed_seconds=8.0,
        )

        rendered = str(card["elements"])

        self.assertIn("tag': 'markdown'", rendered)
        self.assertIn("Ticker", rendered)
        self.assertIn("| --- | --- | --- |", rendered)
        self.assertIn("NVDA", rendered)
        self.assertIn("盘前成交放大", rendered)

    async def test_finish_groups_multiple_tables_into_fewer_cards(self):
        adapter = FakeProgressAdapter()
        reporter = ResearchProgressReporter(cast(BotAdapter, adapter), "chat-1", "root-msg")
        result = (
            "前言\n\n"
            "| 指标 | 数值 |\n| --- | --- |\n| 成交量 | 放大 |\n\n"
            "中段\n\n"
            "| 公司 | 变化 |\n| --- | --- |\n| RKLB | +12% |\n\n"
            "尾段\n\n"
            "| 风险 | 说明 |\n| --- | --- |\n| 波动 | 较高 |"
        )

        result_id = await reporter.finish(result)

        self.assertEqual(result_id, "result-card")
        self.assertEqual(len(adapter.thread_cards), 1)
        card = adapter.thread_cards[0][2]
        self.assertEqual(card["title"], "Reveal · 研究结果")
        self.assertEqual(str(card["elements"]).count("| --- | --- |"), 3)

    async def test_finish_retries_with_safe_split_when_feishu_table_limit_fails(self):
        adapter = StrictTableLimitAdapter()
        reporter = ResearchProgressReporter(cast(BotAdapter, adapter), "chat-1", "root-msg")
        result = (
            "前言\n\n"
            "| 指标 | 数值 |\n| --- | --- |\n| 成交量 | 放大 |\n\n"
            "中段\n\n"
            "| 公司 | 变化 |\n| --- | --- |\n| RKLB | +12% |\n\n"
            "尾段\n\n"
            "| 风险 | 说明 |\n| --- | --- |\n| 波动 | 较高 |"
        )

        result_id = await reporter.finish(result)

        self.assertEqual(result_id, "result-card")
        self.assertEqual(len(adapter.thread_cards), 3)
        for _, message_id, card in adapter.thread_cards:
            self.assertEqual(message_id, "root-msg")
            self.assertEqual(card["title"], "Reveal · 研究结果")
            self.assertLessEqual(str(card["elements"]).count("| --- | --- |"), 1)

    async def test_result_card_does_not_replace_long_body_with_truncation_notice(self):
        long_body = "\n\n".join(
            f"## 第 {index} 段\n\n这是第 {index} 段内容。" for index in range(30)
        )

        card = _result_card(long_body, step_count=9, elapsed_seconds=42.0)
        rendered = str(card["elements"])

        self.assertIn("## 第 29 段", rendered)
        self.assertIn("这是第 29 段内容。", rendered)
        self.assertNotIn("内容较长，已截断", rendered)

    async def test_error_sends_failure_reason_card(self):
        adapter = FakeProgressAdapter()
        reporter = ResearchProgressReporter(cast(BotAdapter, adapter), "chat-1", "root-msg")

        await reporter.error("Agent 处理失败: Reached maximum number of turns (20)")

        self.assertEqual(len(adapter.thread_cards), 1)
        error_card = adapter.thread_cards[0][2]
        self.assertEqual(error_card["title"], "Reveal · 处理失败")
        rendered = str(error_card["elements"])
        self.assertIn("失败原因: Agent 处理失败: Reached maximum number of turns (20)", rendered)


if __name__ == "__main__":
    unittest.main()
