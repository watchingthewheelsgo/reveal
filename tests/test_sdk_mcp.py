import json
import unittest
from typing import Any, cast
from unittest.mock import patch

from config import settings as settings_module
from server.mcp import longbridge_query, market_skill_catalog
from server.research.sdk_mcp import _build_tools


class SdkMcpAdapterTest(unittest.TestCase):
    def setUp(self):
        self.original_enabled_capabilities = settings_module.global_settings.enabled_capabilities
        self.original_disabled_capabilities = settings_module.global_settings.disabled_capabilities
        settings_module.global_settings.enabled_capabilities = []
        settings_module.global_settings.disabled_capabilities = []

    def tearDown(self):
        settings_module.global_settings.enabled_capabilities = self.original_enabled_capabilities
        settings_module.global_settings.disabled_capabilities = self.original_disabled_capabilities

    def test_build_tools_exposes_reveal_capabilities(self):
        tools = {item.name: item for item in _build_tools()}

        self.assertIn("twitter_watch_list", tools)
        self.assertIn("twitter_watch_add", tools)
        self.assertIn("twitter_search", tools)
        self.assertIn("reddit_watch_list", tools)
        self.assertIn("reddit_watch_add", tools)
        self.assertIn("reddit_search", tools)
        self.assertIn("stock_quote", tools)
        self.assertIn("verified_market_snapshot", tools)
        self.assertIn("portfolio_holding_add", tools)
        self.assertIn("portfolio_holding_remove", tools)
        self.assertIn("stock_watch_add", tools)
        self.assertIn("technical_watch_add", tools)
        self.assertIn("technical_watch_report", tools)
        self.assertIn("longbridge_query", tools)
        self.assertIn("market_skill_catalog", tools)
        self.assertIn("scheduled_task_create", tools)
        self.assertIn("scheduled_task_list", tools)
        self.assertIn("scheduled_task_cancel", tools)
        self.assertIn("market_movers_check", tools)
        self.assertIn("market_movers_recent", tools)
        self.assertIn("opportunity_brief", tools)

    def test_build_tools_preserves_required_and_optional_parameters(self):
        tools = {item.name: item for item in _build_tools()}
        stock_quote_schema = cast(dict[str, Any], tools["stock_quote"].input_schema)
        snapshot_schema = cast(dict[str, Any], tools["verified_market_snapshot"].input_schema)
        watch_add_schema = cast(dict[str, Any], tools["twitter_watch_add"].input_schema)
        reddit_watch_add_schema = cast(dict[str, Any], tools["reddit_watch_add"].input_schema)
        twitter_search_schema = cast(dict[str, Any], tools["twitter_search"].input_schema)
        stock_watch_add_schema = cast(dict[str, Any], tools["stock_watch_add"].input_schema)
        technical_watch_add_schema = cast(dict[str, Any], tools["technical_watch_add"].input_schema)
        technical_watch_report_schema = cast(
            dict[str, Any], tools["technical_watch_report"].input_schema
        )
        longbridge_query_schema = cast(dict[str, Any], tools["longbridge_query"].input_schema)
        holding_add_schema = cast(dict[str, Any], tools["portfolio_holding_add"].input_schema)
        market_movers_check_schema = cast(dict[str, Any], tools["market_movers_check"].input_schema)
        opportunity_schema = cast(dict[str, Any], tools["opportunity_brief"].input_schema)

        self.assertEqual(stock_quote_schema["required"], ["ticker"])
        self.assertEqual(snapshot_schema["required"], ["ticker"])
        self.assertEqual(watch_add_schema["required"], ["username"])
        self.assertEqual(
            watch_add_schema["properties"]["backfill_limit"]["default"],
            10,
        )
        self.assertEqual(twitter_search_schema["required"], ["query"])
        self.assertEqual(reddit_watch_add_schema["required"], ["subreddit"])
        self.assertEqual(reddit_watch_add_schema["properties"]["backfill_limit"]["default"], 10)
        self.assertNotIn("username", twitter_search_schema.get("required", []))
        self.assertEqual(stock_watch_add_schema["required"], ["ticker", "chat_id"])
        self.assertEqual(stock_watch_add_schema["properties"]["threshold_pct"]["default"], 5.0)
        self.assertEqual(technical_watch_add_schema["required"], ["ticker", "chat_id"])
        self.assertEqual(technical_watch_add_schema["properties"]["platform"]["default"], "auto")
        self.assertEqual(technical_watch_report_schema["properties"]["chat_id"]["default"], "")
        self.assertEqual(longbridge_query_schema["required"], ["args"])
        self.assertEqual(holding_add_schema["required"], ["ticker"])
        self.assertEqual(holding_add_schema["properties"]["note"]["default"], "")
        self.assertEqual(market_movers_check_schema["properties"]["count"]["default"], 50)
        self.assertEqual(opportunity_schema["properties"]["lookback_minutes"]["default"], 60)
        self.assertEqual(opportunity_schema["properties"]["max_candidates"]["default"], 0)

    def test_build_tools_omits_disabled_capabilities(self):
        settings_module.global_settings.disabled_capabilities = ["stock.watch", "reddit.watch"]

        tools = {item.name: item for item in _build_tools()}

        self.assertNotIn("stock_watch_list", tools)
        self.assertNotIn("stock_watch_add", tools)
        self.assertNotIn("reddit_watch_list", tools)
        self.assertNotIn("reddit_search", tools)
        self.assertIn("stock_quote", tools)


class MarketSkillCatalogMcpTest(unittest.IsolatedAsyncioTestCase):
    async def test_market_skill_catalog_does_not_require_database(self):
        with patch("server.mcp._ensure_database", side_effect=RuntimeError("db unavailable")):
            payload = json.loads(await market_skill_catalog())

        self.assertIn("skills", payload)
        skill_ids = {skill["id"] for skill in payload["skills"]}
        self.assertIn("macro_policy", skill_ids)


class LongbridgeQueryMcpTest(unittest.IsolatedAsyncioTestCase):
    async def test_longbridge_query_uses_cli_helper(self):
        with patch(
            "server.stock.longbridge.run_longbridge_cli_json",
            return_value=[{"symbol": "RKLB.US", "close": "83.61"}],
        ) as query:
            payload = json.loads(await longbridge_query("kline RKLB.US --period day --count 1"))

        query.assert_awaited_once_with("kline RKLB.US --period day --count 1")
        self.assertEqual(payload, [{"symbol": "RKLB.US", "close": "83.61"}])


if __name__ == "__main__":
    unittest.main()
