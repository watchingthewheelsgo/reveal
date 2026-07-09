"""Reusable system capability implementations."""

from dataclasses import asdict
from typing import Any

from loguru import logger
from sqlalchemy.exc import ArgumentError

from config.settings import get_settings
from server.capabilities.registry import (
    BUILTIN_AGENT_TOOLS,
    DISALLOWED_LOCAL_TOOLS,
    is_capability_enabled,
    list_capabilities,
    list_external_services,
)


def get_capability_catalog_payload() -> dict[str, Any]:
    """Return the full capability/service catalog in a machine-readable shape."""
    return {
        "capabilities": [asdict(cap) for cap in list_capabilities()],
        "external_services": [asdict(service) for service in list_external_services()],
        "builtin_agent_tools": BUILTIN_AGENT_TOOLS,
        "disallowed_local_tools": DISALLOWED_LOCAL_TOOLS,
    }


def get_system_status_payload() -> dict[str, Any]:
    """Return runtime configuration status without leaking secrets."""
    from server.db import engine as db_engine
    from server.db.engine import normalize_database_url

    settings = get_settings()
    database_driver = ""
    database_host = ""
    database_name = ""
    try:
        url = normalize_database_url(settings.database_url)
        database_driver = url.drivername
        database_host = url.host or "local"
        database_name = url.database or ""
    except ArgumentError:
        logger.exception("System status database URL parsing failed")
        database_driver = "invalid"

    return {
        "capabilities": {
            "enabled": [cap.id for cap in list_capabilities()],
            "disabled": [
                cap.id
                for cap in list_capabilities(include_disabled=True)
                if not is_capability_enabled(cap.id)
            ],
            "enabled_filter": settings.enabled_capabilities,
            "disabled_filter": settings.disabled_capabilities,
        },
        "bots": {
            "telegram": {
                "configured": bool(settings.telegram_bot_token),
                "admin_chats": len(settings.get_telegram_admin_chat_ids()),
            },
            "feishu": {
                "configured": settings.is_feishu_configured(),
                "websocket_enabled": settings.feishu_enable_ws,
                "admin_chats": len(settings.get_feishu_admin_chat_ids()),
            },
        },
        "llm": {
            "lightweight_configured": settings.is_llm_configured(),
            "lightweight_base_url": settings.get_llm_base_url(),
            "lightweight_model": settings.get_llm_model(),
            "agent_configured": settings.is_agent_configured(),
            "agent_runtime": settings.agent_runtime,
            "agent_base_url": settings.get_agent_base_url(),
            "agent_model": settings.get_agent_model(),
            "agent_max_turns": settings.agent_max_turns,
            "agent_effort": settings.agent_effort,
        },
        "market_data": {
            "finnhub_configured": settings.is_finnhub_configured(),
            "finnhub_base_url": settings.finnhub_base_url,
            "yfinance_available": True,
            "longbridge_enabled": settings.longbridge_enabled,
            "longbridge_configured": settings.is_longbridge_configured(),
            "longbridge_api_base": settings.longbridge_api_base,
        },
        "twitter": {
            "configured_accounts": len(settings.twitter_accounts),
            "graphql_tokens": len(settings.twitter_auth_tokens),
            "monitor_interval_seconds": settings.twitter_monitor_interval,
            "fetch_min_interval_seconds": settings.twitter_fetch_min_interval,
            "digest_enabled": settings.twitter_digest_enabled,
            "digest_time": settings.twitter_digest_time,
            "digest_timezone": settings.twitter_digest_timezone,
        },
        "reddit": {
            "enabled": settings.reddit_enabled,
            "configured": settings.is_reddit_configured(),
            "configured_subreddits": len(settings.reddit_subreddits),
            "monitor_interval_seconds": settings.reddit_monitor_interval,
            "fetch_min_interval_seconds": settings.reddit_fetch_min_interval,
            "post_fetch_limit": settings.reddit_post_fetch_limit,
        },
        "database": {
            "initialized": db_engine.engine is not None,
            "driver": database_driver,
            "host": database_host,
            "database": database_name,
        },
        "scheduler": {
            "timezone": settings.scheduler_timezone,
            "daily_briefing_time": settings.daily_briefing_time,
            "opportunity_brief_enabled": settings.opportunity_brief_enabled,
            "opportunity_brief_interval_seconds": settings.opportunity_brief_interval_seconds,
            "opportunity_brief_lookback_minutes": settings.opportunity_brief_lookback_minutes,
            "opportunity_brief_max_candidates": settings.opportunity_brief_max_candidates,
            "opportunity_brief_low_confidence_limit": (
                settings.opportunity_brief_low_confidence_limit
            ),
            "opportunity_brief_push_empty": settings.opportunity_brief_push_empty,
        },
        "alerts": {
            "enabled": settings.alert_enabled,
            "interval_minutes": settings.alert_interval_minutes,
            "price_pct": settings.alert_price_pct,
            "volume_ratio": settings.alert_volume_ratio,
            "regulatory_enabled": settings.regulatory_alert_enabled,
            "regulatory_interval_minutes": settings.regulatory_alert_interval_minutes,
            "sec_configured": bool(settings.sec_user_agent),
            "fda_enabled": settings.fda_alert_enabled,
            "longbridge_movers_enabled": settings.longbridge_movers_enabled,
            "longbridge_movers_interval_seconds": settings.longbridge_movers_interval_seconds,
        },
    }


def format_system_status(payload: dict[str, Any]) -> str:
    """Format system status for IM clients."""
    bots = payload["bots"]
    capabilities = payload["capabilities"]
    llm = payload["llm"]
    market = payload["market_data"]
    database = payload["database"]
    twitter = payload["twitter"]
    reddit = payload["reddit"]
    scheduler = payload["scheduler"]
    alerts = payload["alerts"]
    return "\n".join(
        [
            "*Reveal 系统状态*",
            "",
            f"Capabilities: {len(capabilities['enabled'])} enabled, "
            f"{len(capabilities['disabled'])} disabled",
            f"Telegram Bot: {_flag(bots['telegram']['configured'])}",
            f"飞书 Bot: {_flag(bots['feishu']['configured'])} "
            f"(WS {_flag(bots['feishu']['websocket_enabled'])})",
            f"轻量 LLM: {_flag(llm['lightweight_configured'])} "
            f"{llm['lightweight_model']} @ {llm['lightweight_base_url']}",
            f"研究 Agent: {_flag(llm['agent_configured'])} "
            f"{llm['agent_model']} @ {llm['agent_base_url']}",
            f"Finnhub: {_flag(market['finnhub_configured'])}",
            f"Longbridge: {_flag(market['longbridge_configured'])} @ "
            f"{market['longbridge_api_base']}",
            f"数据库: {_flag(database['initialized'])} "
            f"{database['driver']}://{database['host']}/{database['database']}",
            f"Twitter: {twitter['configured_accounts']} env accounts, "
            f"{twitter['graphql_tokens']} GraphQL tokens, "
            f"interval {twitter['monitor_interval_seconds']}s, "
            f"fetch cooldown {twitter['fetch_min_interval_seconds']}s",
            f"Reddit: {_flag(reddit['configured'])} "
            f"{reddit['configured_subreddits']} env subreddits, "
            f"interval {reddit['monitor_interval_seconds']}s",
            f"时区: {scheduler['timezone']}",
            f"每日简报: {scheduler['daily_briefing_time']} {scheduler['timezone']}",
            f"机会简报: {_flag(scheduler['opportunity_brief_enabled'])} "
            f"every {scheduler['opportunity_brief_interval_seconds']}s, "
            f"lookback {scheduler['opportunity_brief_lookback_minutes']}m, "
            f"max {_limit_text(scheduler['opportunity_brief_max_candidates'])}, "
            f"low {scheduler['opportunity_brief_low_confidence_limit']}, "
            f"empty {_flag(scheduler['opportunity_brief_push_empty'])}",
            f"日报: {_flag(twitter['digest_enabled'])} "
            f"{twitter['digest_time']} {twitter['digest_timezone']}",
            f"告警: {_flag(alerts['enabled'])} every {alerts['interval_minutes']}m",
            f"监管告警: {_flag(alerts['regulatory_enabled'])} "
            f"every {alerts['regulatory_interval_minutes']}m "
            f"(SEC {_flag(alerts['sec_configured'])}, FDA {_flag(alerts['fda_enabled'])})",
            f"Longbridge 异动: {_flag(alerts['longbridge_movers_enabled'])} "
            f"every {alerts['longbridge_movers_interval_seconds']}s",
        ]
    )


def _flag(value: bool) -> str:
    return "✅" if value else "❌"


def _limit_text(value: int) -> str:
    return "unlimited" if value <= 0 else str(value)
