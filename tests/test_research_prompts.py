import unittest

from server.research.prompts import agent_allowed_tools, agent_system_prompt, ticker_prompt


class AgentToolAccessTest(unittest.TestCase):
    def test_agent_always_gets_full_tool_set_for_planning(self):
        tools = agent_allowed_tools()

        self.assertIn("WebSearch", tools)
        self.assertIn("WebFetch", tools)
        self.assertIn("mcp__reveal__stock_quote", tools)
        self.assertIn("mcp__reveal__verified_market_snapshot", tools)
        self.assertIn("mcp__reveal__twitter_watch_add", tools)
        self.assertIn("mcp__reveal__reddit_watch_add", tools)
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


if __name__ == "__main__":
    unittest.main()
