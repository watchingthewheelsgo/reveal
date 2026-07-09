"""Longbridge OAuth and SDK market-data client."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
from loguru import logger

from config.settings import get_settings

_REFRESH_GRACE_SECONDS = 300
_READ_ONLY_QUERY_COMMANDS = frozenset(
    {
        "quote",
        "depth",
        "brokers",
        "trades",
        "intraday",
        "kline",
        "static",
        "calc-index",
        "capital",
        "market-temp",
        "constituent",
        "trading",
        "security-list",
        "participants",
        "subscriptions",
        "news",
        "filing",
        "option",
        "warrant",
        "financial-report",
        "financial-statement",
        "institution-rating",
        "dividend",
        "forecast-eps",
        "consensus",
        "valuation",
        "valuation-rank",
        "analyst-estimates",
        "fund-holder",
        "shareholder",
        "compare",
        "corp-action",
        "business-segments",
        "industry-rank",
        "industry-peers",
        "macrodata",
        "rank",
        "top-movers",
        "exchange-rate",
        "finance-calendar",
        "short-positions",
        "short-trades",
        "insider-trades",
        "investors",
        "screener",
        "search",
        "search-hot",
    }
)
_QUERY_META_FLAGS = frozenset({"--format", "--schema", "--help", "-h", "-V", "--version"})


class LongbridgeAuthError(RuntimeError):
    """Raised when Longbridge OAuth credentials are missing or invalid."""


async def fetch_top_movers(
    market: str = "US",
    count: int = 50,
) -> dict[str, Any]:
    """Fetch top movers with correlated news from Longbridge."""
    body: dict[str, Any] = {
        "date": "",
        "limit": count,
        "markets": [market.upper()],
        "next_params": {},
        "sort": 2,
    }
    return await longbridge_post("/v1/quote/market/stock-events", json_body=body)


async def fetch_candlesticks(
    symbol: str,
    period: str = "day",
    count: int = 260,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch historical candlesticks via Longbridge terminal/query or SDK."""
    settings = get_settings()
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    candle_count = max(1, min(int(count), 1000))
    cache_key = _cache_key("kline", normalized_symbol, period, str(candle_count))
    cached = await _read_db_cache(cache_key, settings.market_data_cache_ttl_seconds)
    if isinstance(cached, list):
        return {"candlesticks": cached}
    cached = _read_file_cache(cache_key, settings.market_data_cache_ttl_seconds)
    if isinstance(cached, list):
        return {"candlesticks": cached}

    try:
        if settings.is_longbridge_query_configured():
            rows = await _query_candlesticks(normalized_symbol, period, candle_count)
        else:
            payload = await _quote_call(
                "candlesticks",
                normalized_symbol,
                _sdk_period(period),
                candle_count,
                _sdk_adjust_type(),
                _sdk_trade_sessions(),
            )
            rows = [_sdk_to_plain(item) for item in (payload if isinstance(payload, list) else [])]
    except Exception as exc:
        stale = await _read_db_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge kline DB cache for {}", normalized_symbol)
            return {"candlesticks": stale}
        stale = _read_file_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge kline file cache for {}", normalized_symbol)
            return {"candlesticks": stale}
        raise exc

    await _write_db_cache(
        cache_key=cache_key,
        data_type="kline",
        symbol=normalized_symbol,
        payload=rows,
    )
    _write_file_cache(cache_key, rows)
    return {"candlesticks": rows}


async def fetch_news(
    symbol: str,
    limit: int = 20,
    market: str = "US",
) -> list[dict[str, Any]]:
    """Fetch recent company news via Longbridge terminal/query or SDK."""
    settings = get_settings()
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    item_limit = max(1, min(int(limit), 50))
    cache_key = _cache_key("news", normalized_symbol, str(item_limit))
    cached = await _read_db_cache(cache_key, settings.market_data_cache_ttl_seconds)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)][:item_limit]
    cached = _read_file_cache(cache_key, settings.market_data_cache_ttl_seconds)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)][:item_limit]

    try:
        if settings.is_longbridge_query_configured():
            rows = await _query_list("news", normalized_symbol, "--count", str(item_limit))
        else:
            payload = await _content_call("news", normalized_symbol)
            rows = [_sdk_to_plain(item) for item in (payload if isinstance(payload, list) else [])]
    except Exception as exc:
        stale = await _read_db_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge news DB cache for {}", normalized_symbol)
            return [item for item in stale if isinstance(item, dict)][:item_limit]
        stale = _read_file_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge news file cache for {}", normalized_symbol)
            return [item for item in stale if isinstance(item, dict)][:item_limit]
        raise exc

    await _write_db_cache(
        cache_key=cache_key,
        data_type="news",
        symbol=normalized_symbol,
        payload=rows,
    )
    _write_file_cache(cache_key, rows)
    return [item for item in rows if isinstance(item, dict)][:item_limit]


async def fetch_intraday(
    symbol: str,
    market: str = "US",
) -> list[dict[str, Any]]:
    """Fetch latest regular-session intraday points via Longbridge terminal/query or SDK."""
    settings = get_settings()
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    cache_key = _cache_key("intraday", normalized_symbol)
    cached = await _read_db_cache(cache_key, settings.market_data_intraday_cache_ttl_seconds)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)]
    cached = _read_file_cache(cache_key, settings.market_data_intraday_cache_ttl_seconds)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)]

    try:
        if settings.is_longbridge_query_configured():
            rows = await _query_list("intraday", normalized_symbol)
        else:
            payload = await _quote_call("intraday", normalized_symbol)
            rows = [_sdk_to_plain(item) for item in (payload if isinstance(payload, list) else [])]
    except Exception as exc:
        stale = await _read_db_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge intraday DB cache for {}", normalized_symbol)
            return [item for item in stale if isinstance(item, dict)]
        stale = _read_file_cache(cache_key, None)
        if isinstance(stale, list):
            logger.debug("Using stale Longbridge intraday file cache for {}", normalized_symbol)
            return [item for item in stale if isinstance(item, dict)]
        raise exc

    await _write_db_cache(
        cache_key=cache_key,
        data_type="intraday",
        symbol=normalized_symbol,
        payload=rows,
    )
    _write_file_cache(cache_key, rows)
    return [item for item in rows if isinstance(item, dict)]


async def fetch_capital_distribution(
    symbol: str,
    *,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch intraday capital distribution via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="capital",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
            cache_parts=("capital", normalized_symbol),
            query_args=("capital", normalized_symbol),
        )
        return payload if isinstance(payload, dict) else {}
    payload = await _cached_quote_payload(
        data_type="capital",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
        cache_parts=("capital", normalized_symbol),
        method="capital_distribution",
        args=(normalized_symbol,),
    )
    return payload if isinstance(payload, dict) else {}


async def fetch_capital_flow(
    symbol: str,
    *,
    market: str = "US",
) -> list[dict[str, Any]]:
    """Fetch intraday capital-flow timeline via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="capital_flow",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
            cache_parts=("capital_flow", normalized_symbol),
            query_args=("capital", normalized_symbol, "--flow"),
        )
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []
    payload = await _cached_quote_payload(
        data_type="capital_flow",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
        cache_parts=("capital_flow", normalized_symbol),
        method="capital_flow",
        args=(normalized_symbol,),
    )
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


async def fetch_trades(
    symbol: str,
    *,
    count: int = 200,
    market: str = "US",
) -> list[dict[str, Any]]:
    """Fetch recent tick-by-tick trades via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    trade_count = max(1, min(int(count), 1000))
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="trades",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
            cache_parts=("trades", normalized_symbol, str(trade_count)),
            query_args=("trades", normalized_symbol, "--count", str(trade_count)),
        )
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []
    payload = await _cached_quote_payload(
        data_type="trades",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
        cache_parts=("trades", normalized_symbol, str(trade_count)),
        method="trades",
        args=(normalized_symbol, trade_count),
    )
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


async def fetch_depth(
    symbol: str,
    *,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch Level 2 bid/ask depth via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="depth",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
            cache_parts=("depth", normalized_symbol),
            query_args=("depth", normalized_symbol),
        )
        return payload if isinstance(payload, dict) else {}
    payload = await _cached_quote_payload(
        data_type="depth",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
        cache_parts=("depth", normalized_symbol),
        method="depth",
        args=(normalized_symbol,),
    )
    return payload if isinstance(payload, dict) else {}


async def fetch_trade_stats(
    symbol: str,
    *,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch price-level trade distribution via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="trade_stats",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
            cache_parts=("trade_stats", normalized_symbol),
            query_args=("trade-stats", normalized_symbol),
        )
        return payload if isinstance(payload, dict) else {}
    payload = await _cached_quote_payload(
        data_type="trade_stats",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_intraday_cache_ttl_seconds,
        cache_parts=("trade_stats", normalized_symbol),
        method="trade_stats",
        args=(normalized_symbol,),
        context="market",
    )
    return payload if isinstance(payload, dict) else {}


async def fetch_short_trades(
    symbol: str,
    *,
    count: int = 20,
    market: str = "US",
) -> dict[str, Any]:
    """Fetch daily short-sale volume records via Longbridge terminal/query or SDK."""
    normalized_symbol = normalize_longbridge_symbol(symbol, market=market)
    settings = get_settings()
    record_count = max(1, min(int(count), 100))
    if settings.is_longbridge_query_configured():
        payload = await _cached_query_payload(
            data_type="short_trades",
            symbol=normalized_symbol,
            ttl_seconds=settings.market_data_cache_ttl_seconds,
            cache_parts=("short_trades", normalized_symbol, str(record_count)),
            query_args=("short-trades", normalized_symbol, "--count", str(record_count)),
        )
        if isinstance(payload, dict):
            return payload
        return {"items": payload} if isinstance(payload, list) else {}
    payload = await _cached_quote_payload(
        data_type="short_trades",
        symbol=normalized_symbol,
        ttl_seconds=settings.market_data_cache_ttl_seconds,
        cache_parts=("short_trades", normalized_symbol, str(record_count)),
        method="short_trades",
        args=(normalized_symbol, record_count),
    )
    if isinstance(payload, dict):
        return payload
    return {"items": payload} if isinstance(payload, list) else {}


async def longbridge_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _longbridge_request("GET", path, params=params)


async def longbridge_post(path: str, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
    return await _longbridge_request("POST", path, json_body=json_body)


async def _longbridge_request(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    token = await get_access_token()
    url = f"{settings.longbridge_api_base.rstrip('/')}/{path.lstrip('/')}"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.request(
            method,
            url,
            params=params,
            json=json_body,
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code == 401:
        token = await refresh_access_token(force=True)
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
            )
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and payload.get("code") not in {None, 0}:
        code = payload.get("code")
        message = payload.get("message")
        raise RuntimeError(f"Longbridge API error: code={code} {message}")
    data = payload.get("data") if isinstance(payload, dict) else payload
    return data if isinstance(data, dict) else {"items": data}


async def get_access_token() -> str:
    token_data = _read_token_file()
    if _should_refresh(token_data):
        token_data = await refresh_access_token()
    access_token = str(token_data.get("access_token") or "")
    if not access_token:
        raise LongbridgeAuthError("Longbridge access_token is missing")
    return access_token


async def refresh_access_token(force: bool = False) -> dict[str, Any]:
    settings = get_settings()
    token_data = _read_token_file()
    if not force and not _should_refresh(token_data):
        return token_data

    client_id = str(token_data.get("client_id") or "")
    refresh_token = str(token_data.get("refresh_token") or "")
    if not client_id or not refresh_token:
        raise LongbridgeAuthError("Longbridge client_id or refresh_token is missing")

    token_url = f"{settings.longbridge_api_base.rstrip('/')}/oauth2/token"
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            token_url,
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    response.raise_for_status()
    refreshed = response.json()
    if not isinstance(refreshed, dict) or not refreshed.get("access_token"):
        raise LongbridgeAuthError("Longbridge refresh response did not include access_token")

    merged = {**token_data, **refreshed, "client_id": client_id, "saved_at": int(time.time())}
    _write_token_file(merged)
    _sync_sdk_oauth_token(merged, client_id)
    logger.info("Longbridge OAuth token refreshed")
    return merged


def normalize_longbridge_symbol(symbol: str, market: str = "US") -> str:
    normalized = symbol.strip().upper().lstrip("$")
    if "/" in normalized:
        parts = normalized.split("/")
        normalized = parts[-1]
    if "." in normalized:
        return normalized
    return f"{normalized}.{market.upper()}"


def longbridge_ticker_from_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if "/" in normalized:
        normalized = normalized.split("/")[-1]
    return normalized.split(".", 1)[0]


async def run_longbridge_cli_json(args: str | list[str] | tuple[str, ...]) -> Any:
    """Run a read-only Longbridge terminal command and return parsed JSON output."""
    query_args = _parse_query_args(args)
    _validate_read_only_query_args(query_args)
    return await _run_longbridge_query(*query_args, "--format", "json")


def _parse_query_args(args: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(args, str):
        text = args.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "Longbridge query args must be shell text or a JSON string array"
                ) from exc
            if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
                raise ValueError("Longbridge query args JSON must be an array of strings")
            return [item.strip() for item in parsed if item.strip()]
        return shlex.split(text)
    return [str(item).strip() for item in args if str(item).strip()]


def _validate_read_only_query_args(args: list[str]) -> None:
    if not args:
        raise ValueError("Longbridge query args are required")
    if args[0] in {"longbridge", "longbridge-terminal"}:
        args.pop(0)
    if not args:
        raise ValueError("Longbridge query command is required")
    command = args[0]
    if command not in _READ_ONLY_QUERY_COMMANDS:
        raise ValueError(
            f"Longbridge command '{command}' is not allowed. "
            "Only read-only market/news/fundamental data commands may be used."
        )
    for index, arg in enumerate(args):
        if "\x00" in arg:
            raise ValueError("Longbridge query args must not contain NUL bytes")
        if arg in _QUERY_META_FLAGS:
            raise ValueError(
                f"Longbridge query arg '{arg}' is managed by Reveal and cannot be passed"
            )
        if index > 0 and arg.startswith("--format="):
            raise ValueError("Longbridge query output format is managed by Reveal")


async def _query_candlesticks(symbol: str, period: str, count: int) -> list[dict[str, Any]]:
    return await _query_list(
        "kline",
        symbol,
        "--period",
        _query_period(period),
        "--count",
        str(count),
        "--adjust",
        "none",
    )


async def _query_list(*args: str) -> list[dict[str, Any]]:
    payload = await _run_longbridge_query(*args, "--format", "json")
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "data", "list", "rows", "news"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


async def _query_object(*args: str) -> dict[str, Any]:
    payload = await _run_longbridge_query(*args, "--format", "json")
    if isinstance(payload, dict):
        return payload
    return {"items": payload} if isinstance(payload, list) else {}


async def _run_longbridge_query(*args: str) -> Any:
    settings = get_settings()
    command = [*shlex.split(settings.longbridge_query_command), *args]
    if not command:
        raise LongbridgeAuthError("LONGBRIDGE_QUERY_COMMAND is empty")
    env = os.environ.copy()
    if settings.longbridge_query_home:
        env["HOME"] = str(Path(settings.longbridge_query_home).expanduser())

    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except FileNotFoundError as exc:
        raise LongbridgeAuthError(
            f"Longbridge query command not found: {command[0]}. "
            "Install longbridge-terminal in the Docker image or set LONGBRIDGE_QUERY_COMMAND."
        ) from exc

    timeout_seconds = max(0.01, float(settings.longbridge_sdk_timeout_seconds))
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise TimeoutError(
            f"Longbridge query timed out after {timeout_seconds:g}s: {_safe_command(command)}"
        ) from exc

    stdout_text = stdout.decode("utf-8", errors="replace").strip()
    stderr_text = stderr.decode("utf-8", errors="replace").strip()
    if process.returncode != 0:
        detail = _clip_error(stderr_text or stdout_text or f"exit={process.returncode}")
        raise RuntimeError(f"Longbridge query failed: {_safe_command(command)}: {detail}")
    if not stdout_text:
        return None
    try:
        return json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Longbridge query returned non-JSON output: {_safe_command(command)}"
        ) from exc


def _query_period(period: str) -> str:
    normalized = period.strip().lower()
    mapping = {
        "d": "day",
        "1d": "day",
        "daily": "day",
        "day": "day",
        "w": "week",
        "1w": "week",
        "weekly": "week",
        "week": "week",
        "m": "month",
        "1mo": "month",
        "monthly": "month",
        "month": "month",
        "y": "year",
        "1y": "year",
        "yearly": "year",
        "year": "year",
    }
    return mapping.get(normalized, "day")


def _safe_command(command: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in command)


def _clip_error(text: str, max_length: int = 500) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= max_length:
        return normalized
    return normalized[: max_length - 1].rstrip() + "…"


async def _cached_query_payload(
    *,
    data_type: str,
    symbol: str,
    ttl_seconds: int | None,
    cache_parts: tuple[str, ...],
    query_args: tuple[str, ...],
) -> Any:
    cache_key = _cache_key(*cache_parts)
    cached = await _read_db_cache(cache_key, ttl_seconds)
    if cached is not None:
        return cached
    cached = _read_file_cache(cache_key, ttl_seconds)
    if cached is not None:
        return cached

    try:
        payload = await _run_longbridge_query(*query_args, "--format", "json")
    except Exception as exc:
        stale = await _read_db_cache(cache_key, None)
        if stale is not None:
            logger.debug("Using stale Longbridge {} DB cache for {}", data_type, symbol)
            return stale
        stale = _read_file_cache(cache_key, None)
        if stale is not None:
            logger.debug("Using stale Longbridge {} file cache for {}", data_type, symbol)
            return stale
        raise exc

    plain = _sdk_to_plain(payload)
    await _write_db_cache(
        cache_key=cache_key,
        data_type=data_type,
        symbol=symbol,
        payload=plain,
    )
    _write_file_cache(cache_key, plain)
    return plain


async def _cached_quote_payload(
    *,
    data_type: str,
    symbol: str,
    ttl_seconds: int | None,
    cache_parts: tuple[str, ...],
    method: str,
    args: tuple[Any, ...],
    context: str = "quote",
) -> Any:
    cache_key = _cache_key(*cache_parts)
    cached = await _read_db_cache(cache_key, ttl_seconds)
    if cached is not None:
        return cached
    cached = _read_file_cache(cache_key, ttl_seconds)
    if cached is not None:
        return cached

    try:
        if context == "market":
            payload = await _market_call(method, *args)
        else:
            payload = await _quote_call(method, *args)
    except Exception as exc:
        stale = await _read_db_cache(cache_key, None)
        if stale is not None:
            logger.debug("Using stale Longbridge {} DB cache for {}", data_type, symbol)
            return stale
        stale = _read_file_cache(cache_key, None)
        if stale is not None:
            logger.debug("Using stale Longbridge {} file cache for {}", data_type, symbol)
            return stale
        raise exc

    plain = _sdk_to_plain(payload)
    await _write_db_cache(
        cache_key=cache_key,
        data_type=data_type,
        symbol=symbol,
        payload=plain,
    )
    _write_file_cache(cache_key, plain)
    return plain


async def _quote_call(method: str, *args: Any) -> Any:
    try:
        async_quote_context = _openapi_module().AsyncQuoteContext
    except ImportError as exc:
        raise LongbridgeAuthError(
            "Python package 'longbridge' or compatible 'longport' is not installed"
        ) from exc

    config = await _await_sdk_with_timeout(_sdk_config(), f"Longbridge SDK config for {method}")
    context = async_quote_context.create(config)
    func = getattr(context, method)
    return await _await_sdk_with_timeout(func(*args), f"Longbridge quote.{method}")


async def _content_call(method: str, *args: Any) -> Any:
    try:
        async_content_context = _openapi_module().AsyncContentContext
    except ImportError as exc:
        raise LongbridgeAuthError(
            "Python package 'longbridge' or compatible 'longport' is not installed"
        ) from exc

    config = await _await_sdk_with_timeout(_sdk_config(), f"Longbridge SDK config for {method}")
    context = async_content_context.create(config)
    func = getattr(context, method)
    return await _await_sdk_with_timeout(func(*args), f"Longbridge content.{method}")


async def _market_call(method: str, *args: Any) -> Any:
    try:
        market_context = _openapi_module().MarketContext
    except ImportError as exc:
        raise LongbridgeAuthError(
            "Python package 'longbridge' or compatible 'longport' is not installed"
        ) from exc

    config = await _await_sdk_with_timeout(_sdk_config(), f"Longbridge SDK config for {method}")

    def _call() -> Any:
        context = market_context(config)
        func = getattr(context, method)
        return func(*args)

    return await _await_sdk_with_timeout(
        asyncio.to_thread(_call),
        f"Longbridge market.{method}",
    )


async def _await_sdk_with_timeout(awaitable: Any, label: str) -> Any:
    timeout_seconds = max(0.01, float(get_settings().longbridge_sdk_timeout_seconds))
    try:
        return await asyncio.wait_for(awaitable, timeout=timeout_seconds)
    except TimeoutError as exc:
        raise TimeoutError(f"{label} timed out after {timeout_seconds:g}s") from exc


async def _sdk_config() -> Any:
    try:
        openapi = _openapi_module()
        config_cls = openapi.Config
        oauth_builder_cls = openapi.OAuthBuilder
    except ImportError as exc:
        raise LongbridgeAuthError(
            "Python package 'longbridge' or compatible 'longport' is not installed"
        ) from exc

    settings = get_settings()
    if not settings.longbridge_enabled:
        raise LongbridgeAuthError("LONGBRIDGE_ENABLED is false")

    http_url = settings.longbridge_api_base.rstrip("/") or None
    app_key = os.getenv("LONGBRIDGE_APP_KEY", "").strip()
    app_secret = os.getenv("LONGBRIDGE_APP_SECRET", "").strip()
    access_token = os.getenv("LONGBRIDGE_ACCESS_TOKEN", "").strip()
    if app_key and app_secret and access_token:
        return config_cls.from_apikey(
            app_key,
            app_secret,
            access_token,
            http_url=http_url,
        )

    token_data = _read_token_file()
    if _should_refresh(token_data):
        token_data = await refresh_access_token()
    client_id = str(token_data.get("client_id") or "").strip()
    if not client_id:
        raise LongbridgeAuthError(
            "Longbridge OAuth client_id is missing inside LONGBRIDGE_OAUTH_TOKEN_PATH"
        )
    _sync_sdk_oauth_token(token_data, client_id)

    def _authorization_url_not_supported(url: str) -> None:
        raise LongbridgeAuthError(
            "Longbridge SDK OAuth cache is missing or expired. Refresh "
            f"LONGBRIDGE_OAUTH_TOKEN_PATH first, then retry. Authorization URL: {url}"
        )

    oauth = await oauth_builder_cls(client_id).build_async(_authorization_url_not_supported)
    return config_cls.from_oauth(oauth, http_url=http_url)


def _sync_sdk_oauth_token(token_data: dict[str, Any], client_id: str) -> None:
    if not token_data.get("access_token") or not token_data.get("refresh_token"):
        return
    sdk_token = _sdk_oauth_token_data(token_data)
    source_path = Path(get_settings().longbridge_oauth_token_path).expanduser()
    for token_path in _sdk_oauth_token_paths(client_id):
        try:
            token_path.parent.mkdir(parents=True, exist_ok=True)
            if not _sdk_oauth_cache_needs_write(token_path, source_path, sdk_token):
                continue
            token_path.write_text(json.dumps(sdk_token, ensure_ascii=False), encoding="utf-8")
            os.chmod(token_path, 0o600)
        except Exception:
            logger.debug("Failed to sync Longbridge OAuth token into SDK cache", exc_info=True)


def _sdk_oauth_token_data(token_data: dict[str, Any]) -> dict[str, Any]:
    """Return the compact token schema expected by Longbridge SDK OAuthBuilder."""
    saved_at = _to_int(token_data.get("saved_at")) or int(time.time())
    expires_in = _to_int(token_data.get("expires_in")) or 0
    expires_at = _to_int(token_data.get("expires_at")) or (
        saved_at + expires_in if expires_in else saved_at
    )
    return {
        "client_id": str(token_data.get("client_id") or ""),
        "access_token": str(token_data.get("access_token") or ""),
        "refresh_token": str(token_data.get("refresh_token") or ""),
        "expires_at": expires_at,
    }


def _sdk_oauth_cache_needs_write(
    token_path: Path,
    source_path: Path,
    sdk_token: dict[str, Any],
) -> bool:
    if not token_path.exists():
        return True

    if source_path.exists():
        try:
            if source_path.stat().st_mtime >= token_path.stat().st_mtime:
                return True
        except OSError:
            pass

    try:
        cached = json.loads(token_path.read_text(encoding="utf-8"))
    except Exception:
        return True
    if not isinstance(cached, dict):
        return True

    legacy_keys = {"expires_in", "saved_at", "scope", "token_type"}
    if legacy_keys.intersection(cached) or "expires_at" not in cached:
        return True

    for key in ("client_id", "access_token", "refresh_token"):
        if str(cached.get(key) or "") != str(sdk_token.get(key) or ""):
            return True

    cached_expires_at = _to_int(cached.get("expires_at"))
    sdk_expires_at = _to_int(sdk_token.get("expires_at"))
    return cached_expires_at != sdk_expires_at


def _sdk_oauth_token_paths(client_id: str) -> list[Path]:
    return [
        Path.home() / ".longbridge" / "openapi" / "tokens" / client_id,
        Path.home() / ".longport" / "openapi" / "tokens" / client_id,
    ]


def _sdk_period(period: str) -> Any:
    period_cls = _openapi_module().Period

    normalized = period.strip().lower()
    mapping = {
        "d": "Day",
        "1d": "Day",
        "daily": "Day",
        "day": "Day",
        "w": "Week",
        "1w": "Week",
        "weekly": "Week",
        "week": "Week",
        "m": "Month",
        "1mo": "Month",
        "monthly": "Month",
        "month": "Month",
        "y": "Year",
        "1y": "Year",
        "yearly": "Year",
        "year": "Year",
    }
    attr = mapping.get(normalized, "Day")
    return getattr(period_cls, attr)


def _sdk_adjust_type() -> Any:
    adjust_type_cls = _openapi_module().AdjustType

    return getattr(adjust_type_cls, "NoAdjust")


def _sdk_trade_sessions() -> Any:
    try:
        trade_sessions_cls = _openapi_module().TradeSessions
    except (AttributeError, ImportError):
        return None
    return getattr(trade_sessions_cls, "All")


def _openapi_module() -> ModuleType:
    try:
        import longbridge.openapi as openapi

        return openapi
    except ImportError:
        import longport.openapi as openapi

        return openapi


def _cache_key(*parts: str) -> str:
    raw = "|".join(str(part).strip().lower() for part in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"longbridge_{digest}.json"


def _cache_path(key: str) -> Path:
    settings = get_settings()
    return Path(settings.market_data_cache_dir).expanduser() / key


def _read_file_cache(key: str, ttl_seconds: int | None) -> Any:
    path = _cache_path(key)
    try:
        if not path.exists():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        saved_at = float(payload.get("saved_at") or 0)
        if ttl_seconds is not None and time.time() - saved_at > ttl_seconds:
            return None
        return payload.get("data")
    except Exception:
        logger.debug("Longbridge file cache read failed: {}", path, exc_info=True)
        return None


def _write_file_cache(key: str, data: Any) -> None:
    path = _cache_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"saved_at": time.time(), "data": data}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        logger.debug("Longbridge file cache write failed: {}", path, exc_info=True)


async def _read_db_cache(key: str, ttl_seconds: int | None) -> Any:
    from server.stock.market_store import load_market_data_cache

    return await load_market_data_cache(key, ttl_seconds)


async def _write_db_cache(
    *,
    cache_key: str,
    data_type: str,
    symbol: str,
    payload: Any,
) -> None:
    from server.stock.market_store import save_market_data_cache

    await save_market_data_cache(
        cache_key=cache_key,
        provider="longbridge",
        data_type=data_type,
        symbol=symbol,
        payload=payload,
    )


def _read_token_file() -> dict[str, Any]:
    settings = get_settings()
    path = settings.longbridge_oauth_token_path
    if not settings.longbridge_enabled:
        raise LongbridgeAuthError("LONGBRIDGE_ENABLED is false")
    if not path:
        raise LongbridgeAuthError("LONGBRIDGE_OAUTH_TOKEN_PATH is not configured")
    token_path = Path(path).expanduser()
    if not token_path.exists():
        raise LongbridgeAuthError(f"Longbridge token file not found: {token_path}")
    try:
        with token_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except Exception as exc:
        raise LongbridgeAuthError(f"Failed to read Longbridge token file: {token_path}") from exc
    if not isinstance(data, dict):
        raise LongbridgeAuthError("Longbridge token file must contain a JSON object")
    return data


def _write_token_file(data: dict[str, Any]) -> None:
    path = Path(get_settings().longbridge_oauth_token_path).expanduser()
    tmp_path = path.with_suffix(f"{path.suffix}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)


def _should_refresh(token_data: dict[str, Any]) -> bool:
    expires_in = _to_int(token_data.get("expires_in"))
    saved_at = _to_int(token_data.get("saved_at"))
    if not expires_in or not saved_at:
        return False
    return int(time.time()) >= saved_at + expires_in - _REFRESH_GRACE_SECONDS


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sdk_to_plain(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list | tuple | set):
        return [_sdk_to_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _sdk_to_plain(item) for key, item in value.items()}
    if hasattr(value, "to_dict"):
        try:
            return _sdk_to_plain(value.to_dict())
        except Exception:
            pass
    if hasattr(value, "model_dump"):
        try:
            return _sdk_to_plain(value.model_dump())
        except Exception:
            pass
    raw = getattr(value, "__dict__", None)
    if isinstance(raw, dict):
        return {
            key.lstrip("_"): _sdk_to_plain(item)
            for key, item in raw.items()
            if not key.startswith("__")
        }
    attrs: dict[str, Any] = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
        except Exception:
            continue
        if callable(item):
            continue
        if _is_internal_sdk_attr(item):
            continue
        attrs[name] = _sdk_to_plain(item)
    if attrs:
        return attrs
    return str(value)


def _is_internal_sdk_attr(value: Any) -> bool:
    module = getattr(value, "__module__", "")
    return module in {"builtins", "typing"} and isinstance(value, type)
