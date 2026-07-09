import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from server.stock import longbridge


class LongbridgeSdkOAuthCacheTest(unittest.TestCase):
    def test_sdk_oauth_token_data_uses_sdk_cache_schema(self):
        token = longbridge._sdk_oauth_token_data(
            {
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_in": 7200,
                "saved_at": 1_700_000_000,
                "client_id": "client-id",
            }
        )

        self.assertEqual(
            token,
            {
                "client_id": "client-id",
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "expires_at": 1_700_007_200,
            },
        )

    def test_sdk_oauth_cache_rewrites_legacy_reveal_token_schema(self):
        sdk_token = {
            "client_id": "client-id",
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": 1_700_007_200,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "reveal-oauth.json"
            token_path = Path(tmpdir) / "sdk-token"
            source_path.write_text("{}", encoding="utf-8")
            token_path.write_text(
                json.dumps(
                    {
                        "access_token": "access-token",
                        "refresh_token": "refresh-token",
                        "expires_in": 7200,
                        "saved_at": 1_700_000_000,
                        "client_id": "client-id",
                    }
                ),
                encoding="utf-8",
            )
            os.utime(source_path, (1, 1))
            os.utime(token_path, (2, 2))

            self.assertTrue(
                longbridge._sdk_oauth_cache_needs_write(token_path, source_path, sdk_token)
            )

    def test_sdk_oauth_cache_keeps_current_compact_token_schema(self):
        sdk_token = {
            "client_id": "client-id",
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "expires_at": 1_700_007_200,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            source_path = Path(tmpdir) / "reveal-oauth.json"
            token_path = Path(tmpdir) / "sdk-token"
            source_path.write_text("{}", encoding="utf-8")
            token_path.write_text(json.dumps(sdk_token), encoding="utf-8")
            os.utime(source_path, (1, 1))
            os.utime(token_path, (2, 2))

            self.assertFalse(
                longbridge._sdk_oauth_cache_needs_write(token_path, source_path, sdk_token)
            )


class LongbridgeCliQueryTest(unittest.IsolatedAsyncioTestCase):
    async def test_run_longbridge_cli_json_allows_read_only_market_data(self):
        with patch(
            "server.stock.longbridge._run_longbridge_query",
            new=AsyncMock(return_value=[{"symbol": "RKLB.US"}]),
        ) as runner:
            payload = await longbridge.run_longbridge_cli_json(
                "kline RKLB.US --period day --count 5"
            )

        self.assertEqual(payload, [{"symbol": "RKLB.US"}])
        runner.assert_awaited_once_with(
            "kline",
            "RKLB.US",
            "--period",
            "day",
            "--count",
            "5",
            "--format",
            "json",
        )

    async def test_run_longbridge_cli_json_accepts_json_args(self):
        with patch(
            "server.stock.longbridge._run_longbridge_query",
            new=AsyncMock(return_value={"ok": True}),
        ) as runner:
            payload = await longbridge.run_longbridge_cli_json(
                '["news", "RKLB.US", "--count", "3"]'
            )

        self.assertEqual(payload, {"ok": True})
        runner.assert_awaited_once_with("news", "RKLB.US", "--count", "3", "--format", "json")

    async def test_run_longbridge_cli_json_rejects_mutating_commands(self):
        for args in (
            "auth login",
            "order buy RKLB.US 1 --price 10",
            "watchlist update 1 --add RKLB.US",
            "sharelist create --name test",
        ):
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, "not allowed"):
                    await longbridge.run_longbridge_cli_json(args)

    async def test_run_longbridge_cli_json_rejects_agent_managed_format(self):
        with self.assertRaisesRegex(ValueError, "format"):
            await longbridge.run_longbridge_cli_json("kline RKLB.US --format table")
