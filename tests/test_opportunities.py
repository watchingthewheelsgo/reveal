import unittest

from server.opportunities import (
    OpportunityBrief,
    OpportunityCandidate,
    TechnicalContext,
    _technical_context_from_payload,
    format_opportunity_brief,
)


class OpportunityBriefTest(unittest.TestCase):
    def test_format_opportunity_brief_is_concise_candidate_board(self):
        brief = OpportunityBrief(
            generated_at="2026-06-21 09:30",
            lookback_minutes=60,
            input_counts={"social": 4, "market_movers": 1},
            candidates=[
                OpportunityCandidate(
                    title="AI 基建合同传闻推动半导体链条",
                    action="review_now",
                    direction="long_candidate",
                    confidence="high",
                    horizon="days",
                    tickers=["NVDA", "AVGO"],
                    topics=["AI基建", "合同催化"],
                    fact="多位来源提到云厂商可能新增 AI 基建合同。",
                    why_it_matters="如果合同确认，可能提高半导体订单预期。",
                    next_action="启动 Research Agent 核验合同来源和受益链条。",
                    confirmation=["官方/高可信来源确认", "价格突破或盘中强于大盘"],
                    invalidation=["官方否认", "相关标的回落至催化前价格下方"],
                    sources=["@source_a", "@source_b"],
                    technical=[
                        TechnicalContext(
                            ticker="NVDA",
                            trend="bullish",
                            summary="NVDA: 价格站上SMA20/SMA50，量比 1.8x",
                            volume="1.8x",
                        )
                    ],
                    score=4.2,
                ),
                OpportunityCandidate(
                    title="小盘 AI 概念股社区讨论升温，但缺少确认来源",
                    action="research",
                    direction="watch",
                    confidence="low",
                    horizon="days",
                    topics=["AI概念股"],
                    fact="Reddit 出现零散讨论，但没有官方消息。",
                    next_action="先确认是否有可交易标的映射。",
                    sources=["r/stocks"],
                    score=1.0,
                ),
            ],
        )

        text = format_opportunity_brief(brief)

        self.assertIn("Reveal · 每小时事件简报", text)
        self.assertIn("重点事件", text)
        self.assertIn("低置信 / 待观察", text)
        self.assertIn("NVDA", text)
        self.assertIn("技术面", text)
        self.assertIn("证伪", text)
        self.assertIn("不是买卖指令", text)
        self.assertIn("小盘 AI 概念股社区讨论升温", text)
        self.assertLess(len(text), 1200)

    def test_technical_context_summarizes_price_trend_and_volume(self):
        context = _technical_context_from_payload(
            "NVDA",
            {
                "price": 120,
                "sma_20": 110,
                "sma_50": 100,
                "rsi_14": 64,
                "volume_ratio": 1.8,
                "high_52w": 124,
            },
        )

        self.assertEqual(context.ticker, "NVDA")
        self.assertEqual(context.trend, "bullish")
        self.assertIn("SMA20/SMA50", context.summary)
        self.assertIn("量比 1.8x", context.summary)


if __name__ == "__main__":
    unittest.main()
