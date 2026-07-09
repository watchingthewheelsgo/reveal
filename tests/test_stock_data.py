import unittest
from unittest.mock import patch

from config import settings as settings_module
from server.stock import data as stock_data


class StockDataProviderTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_finnhub_api_key = settings_module.global_settings.finnhub_api_key
        self.original_allow_yfinance = (
            settings_module.global_settings.market_data_allow_yfinance_fallback
        )
        self.original_longbridge_enabled = settings_module.global_settings.longbridge_enabled
        self.original_longbridge_oauth_token_path = (
            settings_module.global_settings.longbridge_oauth_token_path
        )
        self.original_longbridge_sdk_timeout = (
            settings_module.global_settings.longbridge_sdk_timeout_seconds
        )
        settings_module.global_settings.finnhub_api_key = "finnhub-key"
        settings_module.global_settings.market_data_allow_yfinance_fallback = False

    async def asyncTearDown(self):
        settings_module.global_settings.finnhub_api_key = self.original_finnhub_api_key
        settings_module.global_settings.market_data_allow_yfinance_fallback = (
            self.original_allow_yfinance
        )
        settings_module.global_settings.longbridge_enabled = self.original_longbridge_enabled
        settings_module.global_settings.longbridge_oauth_token_path = (
            self.original_longbridge_oauth_token_path
        )
        settings_module.global_settings.longbridge_sdk_timeout_seconds = (
            self.original_longbridge_sdk_timeout
        )

    async def test_fetch_stock_data_uses_finnhub_when_configured(self):
        closes = [float(i) for i in range(1, 31)]
        volumes = [1000.0 for _ in closes]
        timestamps = [1_700_000_000 + index * 86_400 for index in range(len(closes))]

        class FakeResponse:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def get(self, url, params):
                if url.endswith("/stock/candle"):
                    return FakeResponse(
                        {
                            "s": "ok",
                            "t": timestamps,
                            "o": closes,
                            "h": [value + 1 for value in closes],
                            "l": [value - 1 for value in closes],
                            "c": closes,
                            "v": volumes,
                        }
                    )
                if url.endswith("/stock/profile2"):
                    return FakeResponse(
                        {
                            "name": "SiveCo",
                            "finnhubIndustry": "Technology",
                            "marketCapitalization": 10,
                        }
                    )
                if url.endswith("/stock/metric"):
                    return FakeResponse(
                        {
                            "metric": {
                                "52WeekHigh": 40,
                                "52WeekLow": 5,
                                "beta": 1.2,
                                "revenueGrowthTTMYoy": 20,
                            }
                        }
                    )
                raise AssertionError(url)

        with (
            patch("httpx.AsyncClient", return_value=FakeClient()),
            patch(
                "server.stock.data.fetch_quote_finnhub",
                return_value={"price": 30, "change_pct": 1.5, "prev_close": 29},
            ),
            patch("server.stock.data._fetch_stock_data_sync") as yfinance_fetch,
        ):
            result = await stock_data.fetch_stock_data("SIVE")

        yfinance_fetch.assert_not_called()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["source"], "finnhub")
        self.assertEqual(result["current_price"], 30)
        self.assertEqual(result["revenue_growth"], 0.2)
        self.assertIsNotNone(result["sma_20"])
        self.assertEqual(len(result["history"]), len(closes))

    async def test_fetch_stock_data_does_not_use_yfinance_when_fallback_disabled(self):
        settings_module.global_settings.finnhub_api_key = ""

        with patch("server.stock.data._fetch_stock_data_sync") as yfinance_fetch:
            result = await stock_data.fetch_stock_data("SIVE")

        self.assertIsNone(result)
        yfinance_fetch.assert_not_called()

    async def test_fetch_stock_data_falls_back_when_history_is_required(self):
        finnhub_quote_only = {
            "ticker": "SIVE",
            "name": "SiveCo",
            "current_price": 30.0,
            "prev_close": 29.0,
            "change_pct": 3.44,
            "history": [],
            "source": "finnhub",
        }
        fallback = {
            "ticker": "SIVE",
            "name": "SiveCo fallback",
            "current_price": 31.0,
            "prev_close": 30.0,
            "change_pct": 3.33,
            "volume": 1000.0,
            "avg_volume": 900.0,
            "volume_ratio": 1.11,
            "rsi_14": 55.0,
            "sma_20": 25.0,
            "sma_50": 22.0,
            "sma_200": None,
            "history": [
                {"close": float(index), "high": float(index), "low": float(index)}
                for index in range(40)
            ],
            "source": "yfinance",
        }

        with (
            patch(
                "server.stock.data._fetch_stock_data_finnhub",
                return_value=finnhub_quote_only,
            ),
            patch("server.stock.data._fetch_stock_data_longbridge", return_value=None),
            patch("server.stock.data._fetch_stock_data_nasdaq", return_value=None),
            patch("server.stock.data._fetch_stock_data_sync", return_value=fallback),
        ):
            result = await stock_data.fetch_stock_data(
                "SIVE",
                allow_yfinance_fallback=True,
                require_history=True,
            )

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["source"], "finnhub+yfinance")
        self.assertEqual(result["history_source"], "yfinance")
        self.assertEqual(len(result["history"]), 40)
        self.assertEqual(result["current_price"], 30.0)
        self.assertEqual(result["sma_20"], 25.0)

    async def test_fetch_stock_data_uses_longbridge_sdk_kline_with_oauth_file(self):
        settings_module.global_settings.finnhub_api_key = ""
        settings_module.global_settings.longbridge_enabled = True
        settings_module.global_settings.longbridge_oauth_token_path = "/tmp/reveal-oauth.json"
        rows = [
            {
                "time": f"2026-06-{day:02d}T04:00:00Z",
                "open": str(day),
                "high": str(day + 1),
                "low": str(day - 1),
                "close": str(day),
                "volume": str(day * 1000),
            }
            for day in range(1, 31)
        ]

        with (
            patch(
                "server.stock.longbridge.fetch_candlesticks",
                return_value={"candlesticks": rows},
            ),
            patch("server.stock.data._fetch_stock_data_nasdaq") as nasdaq_fetch,
            patch("server.stock.data._fetch_stock_data_sync") as yfinance_fetch,
        ):
            result = await stock_data.fetch_stock_data(
                "SIVE",
                allow_yfinance_fallback=True,
                require_history=True,
            )

        nasdaq_fetch.assert_not_called()
        yfinance_fetch.assert_not_called()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["source"], "longbridge")
        self.assertEqual(len(result["history"]), len(rows))
        self.assertIsNotNone(result["sma_20"])

    async def test_fetch_technical_stock_data_uses_only_longbridge_kline(self):
        settings_module.global_settings.longbridge_enabled = True
        settings_module.global_settings.longbridge_oauth_token_path = "/tmp/reveal-oauth.json"

        with (
            patch("server.stock.data._fetch_stock_data_longbridge", return_value=None),
            patch("server.stock.data._fetch_stock_data_nasdaq") as nasdaq_fetch,
            patch("server.stock.data._fetch_stock_data_sync") as yfinance_fetch,
        ):
            with self.assertRaisesRegex(RuntimeError, "Longbridge K"):
                await stock_data.fetch_technical_stock_data("SIVE")

        nasdaq_fetch.assert_not_called()
        yfinance_fetch.assert_not_called()

    async def test_fetch_technical_stock_data_reports_longbridge_failure_detail(self):
        settings_module.global_settings.longbridge_enabled = True
        settings_module.global_settings.longbridge_oauth_token_path = __file__

        with patch(
            "server.stock.data._fetch_stock_data_longbridge",
            side_effect=RuntimeError("Longbridge quote.candlesticks timed out after 15s"),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "Longbridge quote\\.candlesticks timed out after 15s",
            ):
                await stock_data.fetch_technical_stock_data("SIVE")
