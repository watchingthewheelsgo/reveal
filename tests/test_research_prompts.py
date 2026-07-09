import unittest
from types import SimpleNamespace
from typing import Any, cast

from config import settings as settings_module
from server.research.prompts import (
    agent_allowed_tools,
    agent_message_prompt,
    agent_system_prompt,
    ticker_prompt,
)


class AgentToolAccessTest(unittest.TestCase):
    def setUp(self):
        self.original_enabled_capabilities = settings_module.global_settings.enabled_capabilities
        self.original_disabled_capabilities = settings_module.global_settings.disabled_capabilities
        settings_module.global_settings.enabled_capabilities = []
        settings_module.global_settings.disabled_capabilities = []

    def tearDown(self):
        settings_module.global_settings.enabled_capabilities = self.original_enabled_capabilities
        settings_module.global_settings.disabled_capabilities = self.original_disabled_capabilities

    def test_agent_always_gets_full_tool_set_for_planning(self):
        tools = agent_allowed_tools()

        self.assertIn("WebSearch", tools)
        self.assertIn("WebFetch", tools)
        self.assertIn("mcp__reveal__stock_quote", tools)
        self.assertIn("mcp__reveal__verified_market_snapshot", tools)
        self.assertIn("mcp__reveal__twitter_watch_add", tools)
        self.assertIn("mcp__reveal__reddit_watch_add", tools)
        self.assertIn("mcp__reveal__technical_watch_add", tools)
        self.assertIn("mcp__reveal__scheduled_task_create", tools)
        self.assertIn("mcp__reveal__portfolio_holding_add", tools)
        self.assertIn("mcp__reveal__opportunity_brief", tools)

    def test_prompt_requires_agent_planning_instead_of_keyword_routing(self):
        prompt = agent_system_prompt(agent_allowed_tools())

        self.assertIn("先基于用户意图制定 plan", prompt)
        self.assertIn("不要用关键词猜测任务类型", prompt)
        self.assertIn("不要建议用户改用 /research", prompt)
        self.assertIn("不要写冗长背景报告", prompt)
        self.assertIn("证伪条件", prompt)
        self.assertIn("verified_market_snapshot", prompt)

    def test_ticker_prompt_compiles_tradingagents_inspired_workflow(self):
        prompt = ticker_prompt("nvda", "AI capex catalyst")

        self.assertIn("Reveal Research Workflow", prompt)
        self.assertIn("TradingAgents", prompt)
        self.assertIn("ResearchState", prompt)
        self.assertIn('"mode": "ticker"', prompt)
        self.assertIn("verified_market_snapshot", prompt)
        self.assertIn("EvidencePlan", prompt)
        self.assertIn("AnalystPasses", prompt)
        self.assertIn("Technical Analyst", prompt)
        self.assertIn("Risk Reviewer", prompt)
        self.assertIn("NO_DATA_AVAILABLE", prompt)
        self.assertIn("REVEAL_METADATA", prompt)
        self.assertIn("AI capex catalyst", prompt)

    def test_disabled_capabilities_are_not_named_in_agent_prompts(self):
        settings_module.global_settings.disabled_capabilities = [
            "stock.verified_snapshot",
            "stock.watch",
            "portfolio.holding_marker",
            "stock.technical_watch",
            "reddit.watch",
            "task.schedule",
        ]
        topic = SimpleNamespace(topic="", source_query="chat", chat_id="chat-1")

        system_prompt = agent_system_prompt(agent_allowed_tools())
        message_prompt = agent_message_prompt(cast(Any, topic), "分析 NVDA")
        research_prompt = ticker_prompt("nvda", "")

        for prompt in (system_prompt, message_prompt, research_prompt):
            self.assertNotIn("verified_market_snapshot", prompt)
            self.assertNotIn("stock_watch_add", prompt)
            self.assertNotIn("technical_watch_add", prompt)
            self.assertNotIn("portfolio_holding_add", prompt)
            self.assertNotIn("reddit_watch_add", prompt)
            self.assertNotIn("scheduled_task_create", prompt)
        self.assertIn("当前启用", message_prompt)


if __name__ == "__main__":
    unittest.main()
