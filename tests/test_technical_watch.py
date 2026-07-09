import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from sqlalchemy import select

from config import settings as settings_module
from server.db import engine as db_engine
from server.db.models import TechnicalWatchReport
from server.stock.technical_watch import (
    add_technical_watch,
    build_technical_analysis_payload,
    format_technical_watch_list,
    format_technical_watch_report,
    get_technical_watch_list_payload,
    get_technical_watch_report_payload,
    remove_technical_watch,
    run_technical_watch_analysis_cycle,
    send_technical_watch_report,
)


class DummyAdapter:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []

    async def send_message(self, chat_id: str, text: str) -> None:
        self.messages.append((chat_id, text))


class DummyFeishuAdapter:
    def __init__(self):
        self.messages: list[tuple[str, str]] = []
        self.cards: list[tuple[str, dict]] = []
        self.uploaded_images: list[tuple[bytes, str, str | None]] = []

    async def send_message(self, chat_id: str, text: str) -> None:
        self.messages.append((chat_id, text))

    async def send_card(self, chat_id: str, card: dict) -> None:
        self.cards.append((chat_id, card))

    async def upload_image_bytes(
        self,
        image_bytes: bytes,
        *,
        filename: str = "image.png",
        alt_text: str | None = None,
    ) -> str | None:
        self.uploaded_images.append((image_bytes, filename, alt_text))
        return "img_test_key"


class TechnicalWatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.original_technical_watch_ticker_timeout = (
            settings_module.global_settings.technical_watch_ticker_timeout_seconds
        )
        db_path = Path(self.tmpdir.name) / "reveal-test.db"
        await db_engine.close_db()
        db_engine.global_settings.database_url = f"sqlite+aiosqlite:///{db_path}"
        db_engine.global_settings.database_echo = False
        await db_engine.init_db()

    async def asyncTearDown(self):
        await db_engine.close_db()
        settings_module.global_settings.technical_watch_ticker_timeout_seconds = (
            self.original_technical_watch_ticker_timeout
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
                "server.stock.technical_watch.fetch_technical_stock_data",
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
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["ticker"], "NVDA")
        self.assertTrue(report["macd"]["available"])
        self.assertEqual(report["volume"]["state"], "放量")
        self.assertTrue(report["levels"]["nearest_support"])
        self.assertTrue(report["levels"]["nearest_resistance"])
        self.assertEqual(report["methodology"]["skill"], "longbridge-technical")
        self.assertIn("technical.md", report["methodology"]["references"][0])
        self.assertIn("smc", report)
        self.assertTrue(report["smc"]["available"])
        self.assertTrue(report["trend"]["available"])
        self.assertIn("技术结论", report["interpretation"]["verdict"])
        self.assertTrue(report["interpretation"]["highlights"])
        self.assertIn("Nvidia ships new GPU platform", report["news"][0]["headline"])
        self.assertTrue(any("未接入逐笔" in note for note in report["data_notes"]))

        text = format_technical_watch_report({"items": [report]})
        self.assertIn("Longbridge Skill longbridge-technical", text)
        self.assertIn("技术结论", text)
        self.assertIn("重点解读", text)
        self.assertIn("趋势:", text)
        self.assertIn("MACD", text)
        self.assertIn("支撑/阻力", text)
        self.assertIn("SMC结构", text)
        self.assertIn("盘中公司新闻", text)
        self.assertIn("关注建议", text)
        self.assertIn("未接入逐笔", text)

    async def test_report_includes_longbridge_order_flow_when_available(self):
        with (
            patch(
                "server.stock.technical_watch.fetch_technical_stock_data",
                new=AsyncMock(return_value=_stock_data("RKLB", source="longbridge")),
            ),
            patch("server.stock.technical_watch.fetch_news", new=AsyncMock(return_value=[])),
            patch(
                "server.stock.technical_watch._fetch_order_flow_snapshot",
                new=AsyncMock(return_value=_order_flow()),
            ),
            patch(
                "server.stock.technical_watch._fetch_intraday_snapshot",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "server.stock.technical_watch._comparison_chart_snapshot",
                new=AsyncMock(return_value=_comparison_chart()),
            ),
        ):
            report = await build_technical_analysis_payload("rklb")

        self.assertTrue(report["order_flow"]["available"])
        self.assertTrue(any("已接入 Longbridge" in note for note in report["data_notes"]))
        self.assertFalse(any("未接入逐笔" in note for note in report["data_notes"]))

        text = format_technical_watch_report({"items": [report]})
        self.assertIn("资金/大单", text)
        self.assertIn("盘口", text)
        self.assertIn("做空成交占比", text)
        self.assertIn("Longbridge 大单资金净流入", text)

    async def test_feishu_report_embeds_chart_in_card(self):
        adapter = DummyFeishuAdapter()
        with (
            patch(
                "server.stock.technical_watch.fetch_technical_stock_data",
                new=AsyncMock(return_value=_stock_data("RKLB", source="longbridge")),
            ),
            patch("server.stock.technical_watch.fetch_news", new=AsyncMock(return_value=[])),
            patch(
                "server.stock.technical_watch._fetch_order_flow_snapshot",
                new=AsyncMock(return_value=_order_flow()),
            ),
            patch(
                "server.stock.technical_watch._fetch_intraday_snapshot",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "server.stock.technical_watch._comparison_chart_snapshot",
                new=AsyncMock(return_value=_comparison_chart()),
            ),
        ):
            report = await build_technical_analysis_payload("rklb")
            await send_technical_watch_report(adapter, "chat-1", {"items": [report]})

        self.assertEqual(adapter.messages, [])
        self.assertEqual(len(adapter.uploaded_images), 1)
        self.assertEqual(adapter.uploaded_images[0][1], "RKLB-technical-chart.png")
        self.assertEqual(len(adapter.cards), 1)
        elements = adapter.cards[0][1]["body"]["elements"]
        self.assertEqual(elements[0]["tag"], "img")
        self.assertEqual(elements[0]["img_key"], "img_test_key")
        self.assertTrue(any("资金/大单" in str(element) for element in elements))

    async def test_report_payload_and_cycle_push_per_chat(self):
        await add_technical_watch("AAPL", "chat-1", platform="telegram")
        await add_technical_watch("MSFT", "chat-1", platform="telegram")

        adapter = DummyAdapter()
        with (
            patch(
                "server.stock.technical_watch.fetch_technical_stock_data",
                new=AsyncMock(side_effect=lambda ticker, **_: _stock_data(ticker)),
            ),
            patch(
                "server.stock.technical_watch.fetch_news",
                new=AsyncMock(return_value=[_company_news("Company updates guidance")]),
            ),
        ):
            payload = await get_technical_watch_report_payload("chat-1", platform="telegram")
            pushed = await run_technical_watch_analysis_cycle({"telegram": adapter})

        self.assertEqual(payload["count"], 2)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0]["chat_id"], "chat-1")
        self.assertEqual(adapter.messages[0][0], "chat-1")
        self.assertIn("AAPL", adapter.messages[0][1])
        self.assertIn("MSFT", adapter.messages[0][1])

        session_factory = db_engine.get_session_factory()
        async with session_factory() as session:
            result = await session.execute(
                select(TechnicalWatchReport).order_by(TechnicalWatchReport.ticker.asc())
            )
            reports = result.scalars().all()
        self.assertEqual([item.ticker for item in reports], ["AAPL", "MSFT"])
        self.assertEqual({item.platform for item in reports}, {"telegram"})
        self.assertTrue(all(item.report_text for item in reports))
        self.assertTrue(all(item.payload for item in reports))
        self.assertTrue(any(item.volume_state == "放量" for item in reports))

    async def test_report_payload_times_out_slow_ticker(self):
        async def _slow_build(_ticker: str):
            import asyncio

            await asyncio.sleep(1)
            return _stock_data("RKLB")

        settings_module.global_settings.technical_watch_ticker_timeout_seconds = 0.01
        await add_technical_watch("RKLB", "chat-1", platform="telegram")

        with patch(
            "server.stock.technical_watch.build_technical_analysis_payload",
            new=AsyncMock(side_effect=_slow_build),
        ):
            payload = await get_technical_watch_report_payload("chat-1", platform="telegram")

        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["items"][0]["status"], "timeout")
        self.assertIn("超时", payload["items"][0]["data_notes"][0])

    async def test_report_errors_when_longbridge_kline_fails(self):
        await add_technical_watch("RKLB", "chat-1", platform="telegram")

        with patch(
            "server.stock.technical_watch.fetch_technical_stock_data",
            new=AsyncMock(side_effect=RuntimeError("Longbridge K 线 token 文件不存在")),
        ):
            payload = await get_technical_watch_report_payload("chat-1", platform="telegram")

        self.assertEqual(payload["items"][0]["status"], "error")
        self.assertIn("Longbridge K 线获取失败", payload["items"][0]["watch_points"][0])
        self.assertIn("Longbridge", payload["items"][0]["data_notes"][0])
        self.assertIn("token 文件不存在", payload["items"][0]["data_notes"][0])
        self.assertIn("token 文件不存在", payload["items"][0]["watch_points"][0])


def _stock_data(ticker: str, source: str = "finnhub") -> dict:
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
        "source": source,
        "history_source": source,
    }


def _order_flow() -> dict:
    return {
        "available": True,
        "source": "longbridge",
        "capital": {
            "available": True,
            "direction": "净流入",
            "net_total": 16_232.0,
            "net_large": 420_000.0,
        },
        "capital_flow": {
            "available": True,
            "trend": "上行",
            "latest_inflow": 18_100.0,
        },
        "trades": {
            "available": True,
            "net_active_notional": 320_000.0,
            "total_notional": 900_000.0,
            "largest_trade": {
                "direction": "Up",
                "notional": 260_000.0,
                "price": 130.0,
            },
            "large_trades": [{"notional": 260_000.0}],
        },
        "depth": {
            "available": True,
            "pressure": "买盘厚",
            "bid_volume": 2200.0,
            "ask_volume": 800.0,
            "imbalance_pct": 46.7,
            "spread": 0.04,
        },
        "trade_stats": {
            "available": True,
            "net_buy_amount": 180_000.0,
            "buy_ratio_pct": 58.0,
        },
        "short_trades": {
            "available": True,
            "short_rate_pct": 52.32,
        },
    }


def _comparison_chart() -> dict:
    dates = [f"2026-02-{index + 1:02d}" for index in range(10)]
    return {
        "title": "RKLB vs market benchmarks",
        "unit": "% from first close",
        "series": [
            {
                "label": "RKLB",
                "symbol": "RKLB",
                "color": "#ef4444",
                "dates": dates,
                "values": [0.0, 1.0, 2.5, 1.8, 3.6, 5.2, 4.8, 7.1, 9.2, 11.0],
                "latest": 11.0,
            },
            {
                "label": "Nasdaq 100",
                "symbol": "QQQ.US",
                "color": "#2563eb",
                "dates": dates,
                "values": [0.0, 0.3, 0.8, 0.7, 1.2, 1.9, 1.6, 2.3, 2.8, 3.1],
                "latest": 3.1,
            },
        ],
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
