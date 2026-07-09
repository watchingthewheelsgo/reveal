"""Reveal MCP Server — exposes internal data tools for the research Agent."""

import asyncio
import json

from mcp.server import FastMCP

mcp = FastMCP("reveal")
_db_init_lock = asyncio.Lock()


async def _ensure_database() -> None:
    """Initialize DB lazily so MCP stdio can start before external DB connects."""
    from server.db import engine as db_engine

    if db_engine.AsyncSessionLocal is not None:
        return
    async with _db_init_lock:
        if db_engine.AsyncSessionLocal is None:
            await db_engine.init_db()


@mcp.tool()
async def capability_catalog() -> str:
    """查看 Reveal 全部系统能力、MCP 工具、slash command 和三方服务目录。"""
    from server.capabilities.system import get_capability_catalog_payload

    await _ensure_database()
    return json.dumps(get_capability_catalog_payload(), ensure_ascii=False)


@mcp.tool()
async def system_status() -> str:
    """查看 Reveal 当前运行配置状态：bot、LLM、数据库、行情、Twitter、告警。"""
    from server.capabilities.system import get_system_status_payload

    await _ensure_database()
    return json.dumps(get_system_status_payload(), ensure_ascii=False)


@mcp.tool()
async def stock_quote(ticker: str) -> str:
    """获取股票实时报价：现价、涨跌幅、成交量。"""
    from server.capabilities.market import get_stock_quote_payload

    await _ensure_database()
    payload = await get_stock_quote_payload(ticker)
    if not payload:
        return f"{ticker}: 数据不可用"
    return json.dumps(payload, ensure_ascii=False)


@mcp.tool()
async def technical_analysis(ticker: str) -> str:
    """获取股票技术指标：RSI、SMA、量比、52周高低点、Beta。"""
    from server.capabilities.market import get_technical_analysis_payload

    await _ensure_database()
    payload = await get_technical_analysis_payload(ticker)
    if not payload:
        return f"{ticker}: 数据不可用"
    return json.dumps(payload, ensure_ascii=False)


@mcp.tool()
async def verified_market_snapshot(ticker: str) -> str:
    """获取研究用确定性行情证据包：报价、技术面、新闻、历史研究、持仓命中。"""
    from server.capabilities.market import get_verified_market_snapshot_payload

    await _ensure_database()
    return json.dumps(await get_verified_market_snapshot_payload(ticker), ensure_ascii=False)


@mcp.tool()
async def stock_news(ticker: str, limit: int = 10) -> str:
    """获取股票最近新闻（来源: Finnhub）。"""
    from server.capabilities.market import get_stock_news_payload

    await _ensure_database()
    articles = await get_stock_news_payload(ticker, limit=limit)
    if not articles:
        return f"{ticker}: 暂无新闻"
    return json.dumps(articles, ensure_ascii=False)


@mcp.tool()
async def portfolio() -> str:
    """查看用户当前持仓：未平仓头寸、入场价、浮盈。"""
    from server.capabilities.market import get_portfolio_payload

    await _ensure_database()
    positions = await get_portfolio_payload()
    if not positions:
        return "当前无持仓"
    return json.dumps(positions, ensure_ascii=False)


@mcp.tool()
async def portfolio_holding_add(ticker: str, note: str = "") -> str:
    """记录持仓关注标记：只保存 ticker，不保存数量/成本，不代表真实交易。"""
    from server.portfolio.markers import add_portfolio_holding_marker

    await _ensure_database()
    return json.dumps(
        await add_portfolio_holding_marker(ticker, note=note or None),
        ensure_ascii=False,
    )


@mcp.tool()
async def portfolio_holding_remove(ticker: str) -> str:
    """移除持仓关注标记；不会影响真实交易日记中的买入/做空记录。"""
    from server.portfolio.markers import remove_portfolio_holding_marker

    await _ensure_database()
    return json.dumps(await remove_portfolio_holding_marker(ticker), ensure_ascii=False)


@mcp.tool()
async def research_history(ticker: str, limit: int = 5) -> str:
    """查找过去关于某只股票的研究结论。"""
    from server.capabilities.market import get_research_history_payload

    await _ensure_database()
    results = await get_research_history_payload(ticker, limit=limit)
    if not results:
        return f"{ticker}: 暂无历史研究记录"
    for r in results:
        r["answer"] = r["answer"][:300]
    return json.dumps(results, ensure_ascii=False)


@mcp.tool()
async def market_skill_catalog() -> str:
    """查看 Reveal 内置 MarketSkill 分析视角和显式 bias。"""
    from server.capabilities.market_skills import get_market_skill_catalog_payload

    return json.dumps(get_market_skill_catalog_payload(), ensure_ascii=False)


@mcp.tool()
async def stock_score(ticker: str) -> str:
    """对股票进行多因子评分：技术面、基本面、新闻情绪、板块强度。"""
    from server.capabilities.market import get_stock_score_payload

    await _ensure_database()
    result = await get_stock_score_payload(ticker)
    if not result:
        return f"{ticker}: 数据不可用，无法评分"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def tracking_report(ticker: str | None = None) -> str:
    """查看每日选股/追踪标的表现，可选指定 ticker。"""
    from server.stock.tracker import get_tracking_report

    await _ensure_database()
    return await get_tracking_report(ticker)


@mcp.tool()
async def stock_watch_list(chat_id: str = "") -> str:
    """查看股票观察列表。chat_id 为空时返回全部会话的观察列表。"""
    from server.stock.watchlist import get_stock_watch_list_payload

    await _ensure_database()
    return json.dumps(await get_stock_watch_list_payload(chat_id or None), ensure_ascii=False)


@mcp.tool()
async def stock_watch_add(
    ticker: str,
    chat_id: str,
    platform: str = "auto",
    threshold_pct: float = 5.0,
) -> str:
    """把股票加入观察列表；每 5 分钟检查一次，较上次检查变动超过 threshold_pct% 时推送。"""
    from server.stock.watchlist import add_stock_watch

    await _ensure_database()
    return json.dumps(
        await add_stock_watch(
            ticker,
            chat_id=chat_id,
            platform=platform,
            threshold_pct=threshold_pct,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
async def stock_watch_remove(ticker: str, chat_id: str, platform: str = "") -> str:
    """把股票移出观察列表。platform 为空时移除该 chat_id 下所有平台的同一 ticker。"""
    from server.stock.watchlist import remove_stock_watch

    await _ensure_database()
    return json.dumps(
        await remove_stock_watch(ticker, chat_id=chat_id, platform=platform or None),
        ensure_ascii=False,
    )


@mcp.tool()
async def technical_watch_list(chat_id: str = "") -> str:
    """查看盘后技术分析关注列表。chat_id 为空时返回全部会话关注列表。"""
    from server.stock.technical_watch import get_technical_watch_list_payload

    await _ensure_database()
    return json.dumps(await get_technical_watch_list_payload(chat_id or None), ensure_ascii=False)


@mcp.tool()
async def technical_watch_add(
    ticker: str,
    chat_id: str,
    platform: str = "auto",
) -> str:
    """把股票加入当前会话的盘后技术分析关注列表。"""
    from server.stock.technical_watch import add_technical_watch

    await _ensure_database()
    return json.dumps(
        await add_technical_watch(ticker, chat_id=chat_id, platform=platform),
        ensure_ascii=False,
    )


@mcp.tool()
async def technical_watch_remove(ticker: str, chat_id: str, platform: str = "") -> str:
    """把股票移出盘后技术分析关注列表。platform 为空时移除该 chat_id 下所有平台的同一 ticker。"""
    from server.stock.technical_watch import remove_technical_watch

    await _ensure_database()
    return json.dumps(
        await remove_technical_watch(ticker, chat_id=chat_id, platform=platform or None),
        ensure_ascii=False,
    )


@mcp.tool()
async def technical_watch_report(chat_id: str = "") -> str:
    """为当前技术分析关注列表生成即时报告；日常会在盘后自动推送。"""
    from server.stock.technical_watch import (
        format_technical_watch_report,
        get_technical_watch_report_payload,
    )

    await _ensure_database()
    return format_technical_watch_report(await get_technical_watch_report_payload(chat_id or None))


@mcp.tool()
async def longbridge_query(args: str) -> str:
    """调用 Longbridge Terminal 只读 JSON 数据命令；例如: kline RKLB.US --period day。"""
    from server.stock.longbridge import run_longbridge_cli_json

    return json.dumps(await run_longbridge_cli_json(args), ensure_ascii=False, default=str)


@mcp.tool()
async def market_movers_status() -> str:
    """查看 Longbridge 异动监控配置和启用状态。"""
    from server.alerts.market_movers import get_market_mover_status_payload

    await _ensure_database()
    return json.dumps(await get_market_mover_status_payload(), ensure_ascii=False)


@mcp.tool()
async def market_movers_check(count: int = 50) -> str:
    """主动检查 Longbridge 市场异动并入库去重，返回本次新发现的异动。"""
    from server.alerts.market_movers import check_market_movers, persist_new_market_mover_events

    await _ensure_database()
    events = await check_market_movers(count=count)
    new_events = await persist_new_market_mover_events(events)
    return json.dumps(new_events, ensure_ascii=False, default=str)


@mcp.tool()
async def market_movers_recent(limit: int = 10) -> str:
    """查看最近已记录的 Longbridge 市场异动。"""
    from server.alerts.market_movers import get_recent_market_movers

    await _ensure_database()
    return json.dumps(await get_recent_market_movers(limit=limit), ensure_ascii=False)


@mcp.tool()
async def twitter_watch_list() -> str:
    """查看当前 Twitter/X watch list 和每个账号的缓存 cursor/check 状态。"""
    from server.capabilities.twitter import get_twitter_watch_list_payload

    await _ensure_database()
    return json.dumps(await get_twitter_watch_list_payload(), ensure_ascii=False)


@mcp.tool()
async def twitter_watch_add(username: str, backfill_limit: int = 10) -> str:
    """把一个 Twitter/X 用户加入 watch list，并返回最近最多 backfill_limit 条推文。"""
    from server.capabilities.twitter import set_twitter_watch_account_payload

    await _ensure_database()
    return json.dumps(
        await set_twitter_watch_account_payload(
            username,
            is_active=True,
            backfill_limit=backfill_limit,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
async def twitter_watch_remove(username: str) -> str:
    """把一个 Twitter/X 用户移出 watch list。"""
    from server.capabilities.twitter import set_twitter_watch_account_payload

    await _ensure_database()
    return json.dumps(
        await set_twitter_watch_account_payload(username, is_active=False),
        ensure_ascii=False,
    )


@mcp.tool()
async def twitter_latest(username: str, limit: int = 5) -> str:
    """获取并缓存某个 Twitter/X 用户最新推文，返回正文、摘要、媒体、链接和引用。"""
    from server.capabilities.twitter import get_twitter_latest_payload

    await _ensure_database()
    return json.dumps(await get_twitter_latest_payload(username, limit=limit), ensure_ascii=False)


@mcp.tool()
async def twitter_search(query: str, limit: int = 8, username: str | None = None) -> str:
    """搜索 Reveal 数据库中已缓存的 Twitter/X 推文，可按用户名过滤。"""
    from server.capabilities.twitter import search_cached_twitter_posts_payload

    await _ensure_database()
    return json.dumps(
        await search_cached_twitter_posts_payload(query, limit=limit, username=username),
        ensure_ascii=False,
    )


@mcp.tool()
async def reddit_watch_list() -> str:
    """查看当前 Reddit subreddit watch list 和每个 subreddit 的缓存/check 状态。"""
    from server.capabilities.reddit import get_reddit_watch_list_payload

    await _ensure_database()
    return json.dumps(await get_reddit_watch_list_payload(), ensure_ascii=False)


@mcp.tool()
async def reddit_watch_add(subreddit: str, backfill_limit: int = 10) -> str:
    """把一个 subreddit 加入 watch list，并返回最近最多 backfill_limit 条帖子。"""
    from server.capabilities.reddit import set_reddit_watch_subreddit_payload

    await _ensure_database()
    return json.dumps(
        await set_reddit_watch_subreddit_payload(
            subreddit,
            is_active=True,
            backfill_limit=backfill_limit,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
async def reddit_watch_remove(subreddit: str) -> str:
    """把一个 subreddit 移出 watch list。"""
    from server.capabilities.reddit import set_reddit_watch_subreddit_payload

    await _ensure_database()
    return json.dumps(
        await set_reddit_watch_subreddit_payload(subreddit, is_active=False),
        ensure_ascii=False,
    )


@mcp.tool()
async def reddit_latest(subreddit: str, limit: int = 5) -> str:
    """获取并缓存某个 subreddit 最新帖子，返回标题、正文、score、链接和分析字段。"""
    from server.capabilities.reddit import get_reddit_latest_payload

    await _ensure_database()
    return json.dumps(await get_reddit_latest_payload(subreddit, limit=limit), ensure_ascii=False)


@mcp.tool()
async def reddit_search(query: str, limit: int = 8, subreddit: str | None = None) -> str:
    """搜索 Reveal 数据库中已缓存的 Reddit 帖子，可按 subreddit 过滤。"""
    from server.capabilities.reddit import search_cached_reddit_posts_payload

    await _ensure_database()
    return json.dumps(
        await search_cached_reddit_posts_payload(query, limit=limit, subreddit=subreddit),
        ensure_ascii=False,
    )


@mcp.tool()
async def trading_journal(period: str = "today") -> str:
    """查看交易日记。period: today/week/month/year/all。"""
    from server.capabilities.journal import get_trading_journal_payload

    await _ensure_database()
    return json.dumps(await get_trading_journal_payload(period), ensure_ascii=False)


@mcp.tool()
async def pnl_summary(period: str = "month") -> str:
    """查看交易盈亏汇总。period: today/week/month/year/all。"""
    from server.capabilities.journal import get_pnl_summary_payload

    await _ensure_database()
    return json.dumps(await get_pnl_summary_payload(period), ensure_ascii=False)


@mcp.tool()
async def alert_status() -> str:
    """查看告警配置和当前告警监控 ticker。"""
    from server.capabilities.alerts import get_alert_status_payload

    await _ensure_database()
    return json.dumps(await get_alert_status_payload(), ensure_ascii=False)


@mcp.tool()
async def daily_briefing() -> str:
    """生成每日市场简报。"""
    from server.briefing import generate_daily_briefing

    await _ensure_database()
    return await generate_daily_briefing()


@mcp.tool()
async def opportunity_brief(lookback_minutes: int = 60, max_candidates: int = 0) -> str:
    """生成机会简报：聚合社交消息、市场异动和技术面上下文。max_candidates=0 表示不限。"""
    from server.opportunities import generate_hourly_opportunity_brief

    await _ensure_database()
    return await generate_hourly_opportunity_brief(
        lookback_minutes=lookback_minutes,
        max_candidates=max_candidates,
    )


@mcp.tool()
async def scheduled_task_create(
    chat_id: str,
    run_at_text: str,
    prompt: str,
    platform: str = "auto",
    timezone: str = "",
) -> str:
    """创建一次性定时任务；到时间后运行 Agent 并把结果推回 chat_id。"""
    from server.tasks.scheduled import create_scheduled_task

    await _ensure_database()
    return json.dumps(
        await create_scheduled_task(
            chat_id=chat_id,
            platform=platform,
            run_at_text=run_at_text,
            prompt=prompt,
            timezone=timezone or None,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
async def scheduled_task_list(
    chat_id: str = "",
    include_done: bool = False,
    limit: int = 20,
) -> str:
    """查看未来定时任务；chat_id 为空时查看全部会话。"""
    from server.tasks.scheduled import list_scheduled_tasks

    await _ensure_database()
    return json.dumps(
        await list_scheduled_tasks(
            chat_id=chat_id or None,
            include_done=include_done,
            limit=limit,
        ),
        ensure_ascii=False,
    )


@mcp.tool()
async def scheduled_task_cancel(task_id: int, chat_id: str = "") -> str:
    """取消一个尚未完成的一次性定时任务。"""
    from server.tasks.scheduled import cancel_scheduled_task

    await _ensure_database()
    return json.dumps(
        await cancel_scheduled_task(task_id, chat_id=chat_id or None),
        ensure_ascii=False,
    )


async def _run() -> None:
    """Run the MCP stdio server; DB connects lazily on first tool use."""
    from server.db.engine import close_db

    try:
        await mcp.run_stdio_async()
    finally:
        await close_db()


def main():
    asyncio.run(_run())


if __name__ == "__main__":
    main()
