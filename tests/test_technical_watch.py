import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from config import settings as settings_module
from server.db import engine as db_engine
from server.stock.technical_watch import (
    add_technical_watch,
    build_technical_analysis_payload,
    format_technical_watch_list,
    format_technical_watch_report,
    get_technical_watch_list_payload,
    get_technical_watch_report_payload,
    remove_technical_watch,
    run_technical_watch_analysis_cycle,
)


class DummyAdapter:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    async def send_message(self, chat_id: str, text: str) -> None:
        self.messages.append((chat_id, text))


class TechnicalWatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.original_technical_watch_allow_yfinance = (
            settings_module.global_settings.technical_watch_allow_yfinance_fallback
        )
        settings_module.global_settings.technical_watch_allow_yfinance_fallback = True
        db_path = Path(self.tmpdir.name) / "reveal-test.db"
        await db_engine.close_db()
        db_engine.global_settings.database_url = f"sqlite+aiosqlite:///{db_path}"
        db_engine.global_settings.database_echo = False
        await db_engine.init_db()

    async def asyncTearDown(self):
        await db_engine.close_db()
        settings_module.global_settings.technical_watch_allow_yfinance_fallback = (
            self.original_technical_watch_allow_yfinance
        )
        self.tmpdir.cleanup()

    async def test_add_list_and_remove_technical_watch(self):
        added = await add_technical_watch("nvda", "chat-1", platform="telegram")

        self.assertEqual(added["ticker"], "NVDA")
        self.assertTrue(added["created"])

        payload = await get_technical_watch_list_payload("chat-1")
        self.assertEqual(payload["count"], 1)
        self.assertIn("NVDA", format_technical_watch_list(payload))

        removed = await remove_technical_watch("NVDA", "chat-1")
        self.assertEqual(removed["removed"], 1)
        self.assertEqual((await get_technical_watch_list_payload("chat-1"))["count"], 0)

    async def test_report_contains_technical_levels_news_and_data_note(self):
        with (
            patch(
                "server.stock.technical_watch.fetch_stock_data",
                new=AsyncMock(return_value=_stock_data("NVDA")),
            ) as stock_fetch,
            patch(
                "server.stock.technical_watch.fetch_news",
                new=AsyncMock(return_value=[_company_news("Nvidia ships new GPU platform")]),
            ),
        ):
            report = await build_technical_analysis_payload("nvda")

        stock_fetch.assert_awaited_once_with(
            "NVDA",
            period="1y",
            allow_yfinance_fallback=True,
            require_history=True,
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["ticker"], "NVDA")
        self.assertTrue(report["macd"]["available"])
        self.assertEqual(report["volume"]["state"], "放量")
        self.assertTrue(report["levels"]["nearest_support"])
        self.assertTrue(report["levels"]["nearest_resistance"])
        self.assertIn("Nvidia ships new GPU platform", report["news"][0]["headline"])
        self.assertTrue(any("未接入逐笔" in note for note in report["data_notes"]))

        text = format_technical_watch_report({"items": [report]})
        self.assertIn("MACD", text)
        self.assertIn("支撑/阻力", text)
        self.assertIn("盘中公司新闻", text)
        self.assertIn("关注建议", text)
        self.assertIn("未接入逐笔", text)

    async def test_report_payload_and_cycle_push_per_chat(self):
        await add_technical_watch("AAPL", "chat-1", platform="telegram")
        await add_technical_watch("MSFT", "chat-1", platform="telegram")

        adapter = DummyAdapter()
        with (
            patch(
                "server.stock.technical_watch.fetch_stock_data",
                new=AsyncMock(side_effect=lambda ticker, **_: _stock_data(ticker)),
            ),
            patch(
                "server.stock.technical_watch.fetch_news",
                new=AsyncMock(return_value=[_company_news("Company updates guidance")]),
            ),
        ):
            payload = await get_technical_watch_report_payload("chat-1")
            pushed = await run_technical_watch_analysis_cycle({"telegram": adapter})

        self.assertEqual(payload["count"], 2)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0]["chat_id"], "chat-1")
        self.assertEqual(adapter.messages[0][0], "chat-1")
        self.assertIn("AAPL", adapter.messages[0][1])
        self.assertIn("MSFT", adapter.messages[0][1])


def _stock_data(ticker: str) -> dict:
    history = []
    for index in range(80):
        close = 100.0 + index * 0.3
        if index == 79:
            close = 130.0
        history.append(
            {
                "date": f"2026-01-{(index % 28) + 1:02d}",
                "open": close - 0.5,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": 3000.0 if index == 79 else 1000.0,
            }
        )
    return {
        "ticker": ticker,
        "name": f"{ticker} Inc.",
        "current_price": history[-1]["close"],
        "prev_close": history[-2]["close"],
        "change_pct": (history[-1]["close"] / history[-2]["close"] - 1) * 100,
        "rsi_14": 66.0,
        "history": history,
        "source": "finnhub",
    }


def _company_news(headline: str) -> dict:
    market_today = datetime.now(ZoneInfo("America/New_York")).replace(
        hour=13,
        minute=0,
        second=0,
        microsecond=0,
    )
    return {
        "headline": headline,
        "summary": "",
        "source": "Finnhub",
        "url": "https://example.com/news",
        "datetime": market_today.astimezone(UTC).isoformat(),
    }


if __name__ == "__main__":
    unittest.main()
