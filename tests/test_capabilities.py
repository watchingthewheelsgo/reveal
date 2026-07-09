import unittest
from unittest.mock import AsyncMock, patch

from config import settings as settings_module
from server.capabilities.market import get_verified_market_snapshot_payload
from server.capabilities.planner import capability_for_command, plan_from_command_route
from server.capabilities.registry import (
    agent_allowed_tools,
    agent_mcp_tool_names,
    format_agent_tool_catalog,
    format_capability_catalog,
    format_command_help,
    list_capabilities,
    list_external_services,
)


class CapabilityRegistryTest(unittest.TestCase):
    def setUp(self):
        self.original_enabled_capabilities = settings_module.global_settings.enabled_capabilities
        self.original_disabled_capabilities = settings_module.global_settings.disabled_capabilities
        settings_module.global_settings.enabled_capabilities = []
        settings_module.global_settings.disabled_capabilities = []

    def tearDown(self):
        settings_module.global_settings.enabled_capabilities = self.original_enabled_capabilities
        settings_module.global_settings.disabled_capabilities = self.original_disabled_capabilities

    def test_agent_tools_are_registered_capabilities(self):
        tools = set(agent_mcp_tool_names())

        self.assertIn("mcp__reveal__stock_quote", tools)
        self.assertIn("mcp__reveal__technical_analysis", tools)
        self.assertIn("mcp__reveal__verified_market_snapshot", tools)
        self.assertIn("mcp__reveal__stock_news", tools)
        self.assertIn("mcp__reveal__portfolio", tools)
        self.assertIn("mcp__reveal__portfolio_holding_add", tools)
        self.assertIn("mcp__reveal__portfolio_holding_remove", tools)
        self.assertIn("mcp__reveal__research_history", tools)
        self.assertIn("mcp__reveal__market_skill_catalog", tools)
        self.assertIn("mcp__reveal__stock_score", tools)
        self.assertIn("mcp__reveal__stock_watch_add", tools)
        self.assertIn("mcp__reveal__stock_watch_remove", tools)
        self.assertIn("mcp__reveal__technical_watch_list", tools)
        self.assertIn("mcp__reveal__technical_watch_add", tools)
        self.assertIn("mcp__reveal__technical_watch_report", tools)
        self.assertIn("mcp__reveal__longbridge_query", tools)
        self.assertIn("mcp__reveal__market_movers_check", tools)
        self.assertIn("mcp__reveal__market_movers_recent", tools)
        self.assertIn("mcp__reveal__system_status", tools)
        self.assertIn("mcp__reveal__capability_catalog", tools)
        self.assertIn("mcp__reveal__twitter_watch_list", tools)
        self.assertIn("mcp__reveal__twitter_latest", tools)
        self.assertIn("mcp__reveal__twitter_search", tools)
        self.assertIn("mcp__reveal__reddit_watch_list", tools)
        self.assertIn("mcp__reveal__reddit_watch_add", tools)
        self.assertIn("mcp__reveal__reddit_search", tools)
        self.assertIn("mcp__reveal__scheduled_task_create", tools)
        self.assertIn("mcp__reveal__scheduled_task_list", tools)
        self.assertIn("mcp__reveal__scheduled_task_cancel", tools)
        self.assertIn("mcp__reveal__trading_journal", tools)
        self.assertIn("mcp__reveal__pnl_summary", tools)
        self.assertIn("mcp__reveal__opportunity_brief", tools)
        self.assertLessEqual(tools, set(agent_allowed_tools()))

    def test_registered_commands_are_visible_in_help(self):
        help_text = format_command_help()

        for command in (
            "/portfolio",
            "/stock",
            "/ta",
            "/movers",
            "/research",
            "/x",
            "/reddit",
            "/topic",
            "/task",
            "/opportunities",
            "/alert",
        ):
            self.assertIn(command, help_text)
        for removed_command in (
            "/tools",
            "/quote",
            "/technical",
            "/news",
            "/score",
            "/track",
            "/history",
            "/deep",
            "/ask",
            "/thread",
            "/twatch",
            "/schedule",
            "/remind",
            "/briefing",
            "/digest",
            "/summary",
            "/log",
            "/journal",
            "/pnl",
        ):
            self.assertNotIn(removed_command, help_text)

    def test_capability_catalog_explains_entrypoint_layers(self):
        catalog = format_capability_catalog()
        capability_ids = {cap.id for cap in list_capabilities()}

        self.assertIn("核心实现函数", catalog)
        self.assertIn("自然语言", catalog)
        self.assertIn("Agent MCP", catalog)
        self.assertIn("External services", catalog)
        self.assertIn("stock.quote", capability_ids)
        self.assertIn("stock.verified_snapshot", capability_ids)
        self.assertIn("stock.watch", capability_ids)
        self.assertIn("stock.technical_watch", capability_ids)
        self.assertIn("portfolio.holding_marker", capability_ids)
        self.assertIn("market.movers", capability_ids)
        self.assertIn("research.ticker", capability_ids)
        self.assertIn("research.market_skills", capability_ids)
        self.assertIn("reddit.watch", capability_ids)
        self.assertIn("task.schedule", capability_ids)
        self.assertIn("briefing.opportunity", capability_ids)

    def test_agent_catalog_exposes_capabilities_and_service_backing(self):
        catalog = format_agent_tool_catalog()

        self.assertIn("Reveal system capabilities", catalog)
        self.assertIn("mcp__reveal__twitter_watch_list", catalog)
        self.assertIn("mcp__reveal__reddit_watch_add", catalog)
        self.assertIn("mcp__reveal__stock_watch_add", catalog)
        self.assertIn("mcp__reveal__technical_watch_add", catalog)
        self.assertIn("mcp__reveal__verified_market_snapshot", catalog)
        self.assertIn("mcp__reveal__portfolio_holding_add", catalog)
        self.assertIn("mcp__reveal__market_movers_check", catalog)
        self.assertIn("mcp__reveal__market_skill_catalog", catalog)
        self.assertIn("mcp__reveal__scheduled_task_create", catalog)
        self.assertIn("mcp__reveal__system_status", catalog)
        self.assertIn("mcp__reveal__opportunity_brief", catalog)
        self.assertIn("social.x_graphql", catalog)
        self.assertIn("social.reddit", catalog)
        self.assertIn("WebSearch", catalog)

    def test_external_services_are_registered(self):
        services = {service.id for service in list_external_services()}

        self.assertIn("bot.feishu", services)
        self.assertIn("llm.deepseek_agent", services)
        self.assertIn("market.finnhub", services)
        self.assertIn("market.longbridge", services)
        self.assertIn("social.vxtwitter", services)
        self.assertIn("social.reddit", services)

    def test_disabled_capabilities_are_hidden_from_help_catalog_and_agent_tools(self):
        settings_module.global_settings.disabled_capabilities = ["stock.watch", "twitter.watch"]

        capability_ids = {cap.id for cap in list_capabilities()}
        help_text = format_command_help()
        agent_catalog = format_agent_tool_catalog(agent_allowed_tools())
        tools = set(agent_mcp_tool_names())

        self.assertNotIn("stock.watch", capability_ids)
        self.assertNotIn("twitter.watch", capability_ids)
        self.assertNotIn("/stock", help_text)
        self.assertNotIn("/x", help_text)
        self.assertNotIn("mcp__reveal__stock_watch_add", tools)
        self.assertNotIn("mcp__reveal__twitter_watch_add", tools)
        self.assertNotIn("stock_watch_add", agent_catalog)
        self.assertNotIn("twitter_watch_add", agent_catalog)
        self.assertIsNone(capability_for_command("stock"))

    def test_enabled_capabilities_allowlist_hides_everything_else_but_help(self):
        settings_module.global_settings.enabled_capabilities = ["system.status", "stock.quote"]

        capability_ids = {cap.id for cap in list_capabilities()}
        help_text = format_command_help()
        tools = set(agent_mcp_tool_names())

        self.assertEqual(capability_ids, {"system.help", "system.status", "stock.quote"})
        self.assertIn("/status", help_text)
        self.assertNotIn("/stock", help_text)
        self.assertIn("mcp__reveal__stock_quote", tools)
        self.assertNotIn("mcp__reveal__stock_watch_add", tools)

    def test_technical_watch_allowlist_hides_legacy_features(self):
        settings_module.global_settings.enabled_capabilities = ["stock.technical_watch"]

        capability_ids = {cap.id for cap in list_capabilities()}
        help_text = format_command_help()
        tools = set(agent_mcp_tool_names())

        self.assertEqual(capability_ids, {"system.help", "stock.technical_watch"})
        self.assertIn("/ta", help_text)
        self.assertNotIn("/stock", help_text)
        self.assertNotIn("/research", help_text)
        self.assertIn("mcp__reveal__technical_watch_add", tools)
        self.assertIn("mcp__reveal__technical_watch_report", tools)
        self.assertIn("mcp__reveal__longbridge_query", tools)
        self.assertNotIn("mcp__reveal__stock_news", tools)
        self.assertNotIn("mcp__reveal__verified_market_snapshot", tools)


class CapabilityPlannerTest(unittest.TestCase):
    def setUp(self):
        self.original_enabled_capabilities = settings_module.global_settings.enabled_capabilities
        self.original_disabled_capabilities = settings_module.global_settings.disabled_capabilities
        settings_module.global_settings.enabled_capabilities = []
        settings_module.global_settings.disabled_capabilities = []

    def tearDown(self):
        settings_module.global_settings.enabled_capabilities = self.original_enabled_capabilities
        settings_module.global_settings.disabled_capabilities = self.original_disabled_capabilities

    def test_command_route_compiles_to_planned_action(self):
        plan = plan_from_command_route(
            {"command": "research", "args": ["NVDA"]},
            "研究 NVDA",
        )

        self.assertEqual(plan.capability_id, "research.ticker")
        self.assertEqual(plan.command, "research")
        self.assertEqual(plan.args, ["NVDA"])
        self.assertFalse(plan.needs_confirmation)

    def test_command_lookup_uses_capability_registry(self):
        cap = capability_for_command("research")

        self.assertIsNotNone(cap)
        assert cap is not None
        self.assertEqual(cap.id, "research.ticker")


class VerifiedMarketSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_marks_missing_data_without_fabricating_fields(self):
        with (
            patch(
                "server.capabilities.market.get_stock_quote_payload",
                new=AsyncMock(return_value={"ticker": "NVDA", "price": 100.0}),
            ),
            patch(
                "server.capabilities.market.get_technical_analysis_payload",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "server.capabilities.market.get_stock_news_payload",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "server.capabilities.market.get_research_history_payload",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "server.capabilities.market.get_portfolio_payload",
                new=AsyncMock(return_value=[{"ticker": "NVDA", "portfolio_marker": True}]),
            ),
        ):
            snapshot = await get_verified_market_snapshot_payload("nvda")

        self.assertEqual(snapshot["ticker"], "NVDA")
        self.assertEqual(snapshot["status"], "partial")
        self.assertEqual(snapshot["quote"], {"ticker": "NVDA", "price": 100.0})
        self.assertIsNone(snapshot["technical"])
        self.assertEqual(
            snapshot["portfolio_matches"],
            [{"ticker": "NVDA", "portfolio_marker": True}],
        )
        self.assertIn("technical", snapshot["missing_data"])
        self.assertIn("news", snapshot["missing_data"])
        self.assertIn("Do not estimate", snapshot["source_of_truth"])


if __name__ == "__main__":
    unittest.main()
