"""Stock data sources: Finnhub primary, yfinance as local fallback."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from loguru import logger

from config.settings import get_settings

# ---------------------------------------------------------------------------
# Finnhub real-time quote with 2-second in-memory cache
# ---------------------------------------------------------------------------

_quote_cache: dict[str, tuple[float, dict]] = {}
_QUOTE_CACHE_TTL = 2.0  # seconds


async def fetch_quote_finnhub(ticker: str) -> dict | None:
    """Fetch real-time quote from Finnhub /quote with a 2-second cache.

    Returns keys: price, change, change_pct, high, low, open, prev_close.
    Returns None if Finnhub is not configured or the ticker is unknown.
    """
    now = time.monotonic()
    cached = _quote_cache.get(ticker)
    if cached and now - cached[0] < _QUOTE_CACHE_TTL:
        return cached[1]

    settings = get_settings()
    if not settings.is_finnhub_configured():
        logger.debug("Finnhub not configured, skipping quote fetch")
        return None

    try:
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{settings.finnhub_base_url}/quote",
                params={"symbol": ticker, "token": settings.finnhub_api_key},
            )
        if resp.status_code != 200:
            logger.error("Finnhub quote fetch failed for {}: HTTP {}", ticker, resp.status_code)
            return None

        raw = resp.json()
        if not raw.get("c"):  # c==0 means ticker not found
            return None

        result: dict = {
            "price": raw["c"],
            "change": raw.get("d", 0.0),
            "change_pct": raw.get("dp", 0.0),
            "high": raw.get("h"),
            "low": raw.get("l"),
            "open": raw.get("o"),
            "prev_close": raw.get("pc"),
        }
        _quote_cache[ticker] = (now, result)
        return result
    except Exception:
        logger.exception("Finnhub quote fetch failed for {}", ticker)
        return None


async def fetch_stock_data(
    ticker: str,
    period: str = "6mo",
    *,
    allow_yfinance_fallback: bool | None = None,
    require_history: bool = False,
) -> dict | None:
    """Fetch quote and historical indicators for a ticker.

    Finnhub is the primary provider when configured. yfinance is only used as a
    local fallback when Finnhub credentials are absent.
    """
    settings = get_settings()
    allow_fallback = (
        settings.market_data_allow_yfinance_fallback
        if allow_yfinance_fallback is None
        else allow_yfinance_fallback
    )
    if settings.is_finnhub_configured():
        data = await _fetch_stock_data_finnhub(ticker, period)
        if data and (not require_history or _has_usable_history(data)):
            return data
        if allow_fallback:
            longbridge_data = await _fetch_stock_data_longbridge(ticker, period)
            if longbridge_data:
                return _merge_stock_data(data, longbridge_data) if data else longbridge_data
            nasdaq_data = await _fetch_stock_data_nasdaq(ticker, period)
            if nasdaq_data:
                return _merge_stock_data(data, nasdaq_data) if data else nasdaq_data
            logger.warning(
                "Finnhub stock data unavailable for {}, falling back to yfinance",
                ticker,
            )
            fallback = await _to_thread_with_timeout(
                _fetch_stock_data_sync,
                ticker,
                period,
                timeout_seconds=settings.market_data_yfinance_timeout_seconds,
                label=f"yfinance stock data {ticker}",
            )
            if fallback:
                return _merge_stock_data(data, fallback) if data else fallback
            return data
        logger.debug("Finnhub stock data unavailable for {}, yfinance fallback disabled", ticker)
        return None
    if not allow_fallback:
        logger.debug("Finnhub not configured for {}, yfinance fallback disabled", ticker)
        return None
    longbridge_data = await _fetch_stock_data_longbridge(ticker, period)
    if longbridge_data:
        return longbridge_data
    nasdaq_data = await _fetch_stock_data_nasdaq(ticker, period)
    if nasdaq_data:
        return nasdaq_data
    return await _to_thread_with_timeout(
        _fetch_stock_data_sync,
        ticker,
        period,
        timeout_seconds=settings.market_data_yfinance_timeout_seconds,
        label=f"yfinance stock data {ticker}",
    )


async def fetch_technical_stock_data(
    ticker: str,
    period: str = "1y",
) -> dict:
    """Fetch OHLCV for technical watch reports with Longbridge as the source of truth."""
    settings = get_settings()
    if not settings.longbridge_enabled or not settings.is_longbridge_kline_configured():
        raise RuntimeError(_longbridge_unavailable_note(settings))
    token_path = str(settings.longbridge_oauth_token_path or "").strip()
    if (
        token_path
        and not settings.is_longbridge_query_configured()
        and not Path(token_path).expanduser().exists()
    ):
        raise RuntimeError(_longbridge_unavailable_note(settings))

    longbridge_data = await _fetch_stock_data_longbridge(ticker, period, raise_on_error=True)
    if longbridge_data and _has_usable_history(longbridge_data):
        return longbridge_data

    if longbridge_data:
        raise RuntimeError("Longbridge K 线数据不足，无法生成完整技术指标。")
    raise RuntimeError("Longbridge K 线未返回可用历史数据；未使用非 Longbridge K 线。")


def _longbridge_unavailable_note(settings: Any) -> str:
    if not settings.longbridge_enabled:
        return "Longbridge K 线未启用：LONGBRIDGE_ENABLED=false。"
    if settings.is_longbridge_query_configured():
        return (
            "Longbridge K 线不可用：longbridge terminal/query 命令失败、未认证、"
            "权限不足或网络超时；未使用非 Longbridge K 线。"
        )
    token_path = str(settings.longbridge_oauth_token_path or "").strip()
    if not token_path:
        return (
            "Longbridge K 线未配置：LONGBRIDGE_QUERY_ENABLED=false 且 "
            "LONGBRIDGE_OAUTH_TOKEN_PATH 为空。"
        )
    if not Path(token_path).expanduser().exists():
        return f"Longbridge K 线 token 文件不存在：{token_path}。"
    return "Longbridge K 线不可用：token、权限、网络或 SDK 超时；未使用非 Longbridge K 线。"


def _exception_summary(exc: Exception, *, max_length: int = 240) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    summary = f"{exc.__class__.__name__}: {message}"
    if len(summary) <= max_length:
        return summary
    return summary[: max_length - 1].rstrip() + "…"


async def _fetch_stock_data_finnhub(ticker: str, period: str = "6mo") -> dict | None:
    settings = get_settings()
    try:
        import httpx

        now = datetime.now(UTC)
        from_ts = int((now - _period_delta(period)).timestamp())
        to_ts = int(now.timestamp())
        async with httpx.AsyncClient(timeout=15) as client:
            candles_response = await client.get(
                f"{settings.finnhub_base_url}/stock/candle",
                params={
                    "symbol": ticker,
                    "resolution": "D",
                    "from": from_ts,
                    "to": to_ts,
                    "token": settings.finnhub_api_key,
                },
            )
            profile_response = await client.get(
                f"{settings.finnhub_base_url}/stock/profile2",
                params={"symbol": ticker, "token": settings.finnhub_api_key},
            )
            metric_response = await client.get(
                f"{settings.finnhub_base_url}/stock/metric",
                params={"symbol": ticker, "metric": "all", "token": settings.finnhub_api_key},
            )

        quote = await fetch_quote_finnhub(ticker)
        candles = candles_response.json() if candles_response.status_code == 200 else {}
        profile = profile_response.json() if profile_response.status_code == 200 else {}
        metrics_payload = metric_response.json() if metric_response.status_code == 200 else {}
        metrics = metrics_payload.get("metric") if isinstance(metrics_payload, dict) else {}
        if not isinstance(metrics, dict):
            metrics = {}

        closes = _float_list(candles.get("c")) if isinstance(candles, dict) else []
        volumes = _float_list(candles.get("v")) if isinstance(candles, dict) else []
        history = _history_from_finnhub_candles(candles) if isinstance(candles, dict) else []
        if not closes and not quote:
            return None

        latest_close = closes[-1] if closes else float(quote["price"]) if quote else 0.0
        prev_close = (
            float(quote["prev_close"])
            if quote and quote.get("prev_close")
            else closes[-2]
            if len(closes) > 1
            else latest_close
        )
        current_price = float(quote["price"]) if quote else latest_close
        change_pct = (
            float(quote.get("change_pct", 0.0))
            if quote
            else (current_price / prev_close - 1) * 100
            if prev_close
            else 0.0
        )
        latest_volume = volumes[-1] if volumes else 0.0
        avg_volume = sum(volumes) / len(volumes) if volumes else 0.0

        return {
            "ticker": ticker,
            "name": profile.get("name") or ticker if isinstance(profile, dict) else ticker,
            "sector": metrics.get("gicsSector") or metrics.get("finnhubIndustry") or "Unknown",
            "industry": profile.get("finnhubIndustry") if isinstance(profile, dict) else "Unknown",
            "market_cap": _market_cap(profile),
            "pe_ratio": _first_metric(
                metrics,
                "peNormalizedAnnual",
                "peBasicExclExtraTTM",
                "peTTM",
            ),
            "peg_ratio": _first_metric(metrics, "pegRatio"),
            "revenue_growth": _normalize_growth(
                _first_metric(
                    metrics,
                    "revenueGrowthTTMYoy",
                    "revenueGrowthQuarterlyYoy",
                    "revenueGrowth3Y",
                )
            ),
            "current_price": current_price,
            "prev_close": prev_close,
            "change_pct": change_pct,
            "volume": latest_volume,
            "avg_volume": avg_volume,
            "volume_ratio": latest_volume / avg_volume if avg_volume > 0 else 1.0,
            "high_52w": _first_metric(metrics, "52WeekHigh"),
            "low_52w": _first_metric(metrics, "52WeekLow"),
            "rsi_14": _calc_rsi_values(closes, 14),
            "sma_20": _calc_sma(closes, 20),
            "sma_50": _calc_sma(closes, 50),
            "sma_200": _calc_sma(closes, 200),
            "beta": _first_metric(metrics, "beta"),
            "history": history,
            "source": "finnhub",
        }
    except Exception:
        logger.exception("Finnhub stock data fetch failed for {}", ticker)
        return None


def _fetch_stock_data_sync(ticker: str, period: str = "6mo") -> dict | None:
    try:
        import yfinance as yf

        stock = yf.Ticker(ticker)
        hist = stock.history(period=period)
        if hist.empty:
            return None

        info = stock.info
        latest = hist.iloc[-1]
        prev = hist.iloc[-2] if len(hist) > 1 else latest
        close_series = cast(Any, hist["Close"])
        volume_series = cast(Any, hist["Volume"])
        avg_volume = volume_series.mean()
        history = _history_from_yfinance_history(hist)

        return {
            "ticker": ticker,
            "name": info.get("shortName", ticker),
            "sector": info.get("sector", "Unknown"),
            "industry": info.get("industry", "Unknown"),
            "market_cap": info.get("marketCap"),
            "pe_ratio": info.get("trailingPE"),
            "peg_ratio": info.get("pegRatio"),
            "revenue_growth": info.get("revenueGrowth"),
            "current_price": latest["Close"],
            "prev_close": prev["Close"],
            "change_pct": (latest["Close"] / prev["Close"] - 1) * 100,
            "volume": latest["Volume"],
            "avg_volume": avg_volume,
            "volume_ratio": latest["Volume"] / avg_volume if avg_volume > 0 else 1.0,
            "high_52w": info.get("fiftyTwoWeekHigh"),
            "low_52w": info.get("fiftyTwoWeekLow"),
            "rsi_14": _calc_rsi(close_series, 14),
            "sma_20": close_series.rolling(20).mean().iloc[-1],
            "sma_50": close_series.rolling(50).mean().iloc[-1],
            "sma_200": close_series.rolling(200).mean().iloc[-1] if len(hist) >= 200 else None,
            "beta": info.get("beta"),
            "history": history,
            "source": "yfinance",
        }
    except Exception:
        logger.exception("yfinance stock data fetch failed for {}", ticker)
        return None


async def _to_thread_with_timeout(
    func,
    *args: Any,
    timeout_seconds: float,
    label: str,
) -> Any:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(func, *args),
            timeout=max(0.01, float(timeout_seconds)),
        )
    except TimeoutError:
        logger.warning("{} timed out after {}s", label, timeout_seconds)
        return None


async def _fetch_stock_data_longbridge(
    ticker: str,
    period: str = "6mo",
    *,
    raise_on_error: bool = False,
) -> dict | None:
    settings = get_settings()
    count = _period_candle_count(period)
    try:
        from server.stock.longbridge import normalize_longbridge_symbol
        from server.stock.market_store import load_recent_candles, save_candles

        normalized_symbol = normalize_longbridge_symbol(
            ticker,
            market=settings.longbridge_movers_market,
        )
    except Exception as exc:
        logger.debug("Longbridge symbol normalization unavailable for {}", ticker, exc_info=True)
        if raise_on_error:
            raise RuntimeError(
                f"Longbridge symbol normalization failed for {ticker}: {_exception_summary(exc)}"
            ) from exc
        return None

    required_rows = _required_history_rows(count)
    cached_history = await load_recent_candles(
        symbol=normalized_symbol,
        period="day",
        limit=count,
        max_age_seconds=settings.market_data_cache_ttl_seconds,
    )
    if cached_history and len(cached_history) >= required_rows:
        return _stock_data_from_history(ticker, cached_history, source="longbridge_db")

    stale_history = await load_recent_candles(
        symbol=normalized_symbol,
        period="day",
        limit=count,
        max_age_seconds=None,
    )
    has_stale_history = bool(stale_history and len(stale_history) >= required_rows)

    if not settings.is_longbridge_kline_configured():
        if has_stale_history and stale_history:
            return _stock_data_from_history(ticker, stale_history, source="longbridge_db_stale")
        if raise_on_error:
            raise RuntimeError(_longbridge_unavailable_note(settings))
        return None

    try:
        from server.stock.longbridge import fetch_candlesticks

        fetch_count = min(count, 10) if has_stale_history else count
        payload = await fetch_candlesticks(
            ticker,
            period="day",
            count=fetch_count,
            market=settings.longbridge_movers_market,
        )
        latest_history = _history_from_longbridge_payload(payload)
        await save_candles(symbol=normalized_symbol, period="day", rows=latest_history)
        if has_stale_history and stale_history:
            history = _merge_history_rows(stale_history, latest_history)[-count:]
            return _stock_data_from_history(ticker, history, source="longbridge_db")
        return _stock_data_from_history(ticker, latest_history, source="longbridge")
    except Exception as exc:
        if raise_on_error:
            logger.warning("Longbridge stock history unavailable for {}: {}", ticker, exc)
        else:
            logger.debug("Longbridge stock history unavailable for {}", ticker, exc_info=True)
        if has_stale_history and stale_history:
            return _stock_data_from_history(ticker, stale_history, source="longbridge_db_stale")
        if raise_on_error:
            raise RuntimeError(f"Longbridge K 线请求失败：{_exception_summary(exc)}") from exc
        return None


async def _fetch_stock_data_nasdaq(ticker: str, period: str = "6mo") -> dict | None:
    try:
        import httpx

        now = datetime.now(UTC)
        from_date = (now - _period_delta(period)).date().isoformat()
        to_date = now.date().isoformat()
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get(
                f"https://api.nasdaq.com/api/quote/{ticker}/historical",
                params={
                    "assetclass": "stocks",
                    "fromdate": from_date,
                    "todate": to_date,
                    "limit": 9999,
                },
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
                    ),
                    "Accept": "application/json",
                },
            )
        if response.status_code != 200:
            logger.debug(
                "Nasdaq history fetch failed for {}: HTTP {}",
                ticker,
                response.status_code,
            )
            return None
        payload = response.json()
        rows = (
            payload.get("data", {}).get("tradesTable", {}).get("rows", [])
            if isinstance(payload, dict)
            else []
        )
        history = _history_from_nasdaq_rows(rows)
        closes = [row["close"] for row in history]
        volumes = [row["volume"] for row in history]
        if len(closes) < 2:
            return None
        latest_close = closes[-1]
        prev_close = closes[-2]
        latest_volume = volumes[-1] if volumes else 0.0
        avg_volume = sum(volumes) / len(volumes) if volumes else 0.0
        return {
            "ticker": ticker,
            "name": ticker,
            "sector": "Unknown",
            "industry": "Unknown",
            "market_cap": None,
            "pe_ratio": None,
            "peg_ratio": None,
            "revenue_growth": None,
            "current_price": latest_close,
            "prev_close": prev_close,
            "change_pct": (latest_close / prev_close - 1) * 100 if prev_close else 0.0,
            "volume": latest_volume,
            "avg_volume": avg_volume,
            "volume_ratio": latest_volume / avg_volume if avg_volume > 0 else 1.0,
            "high_52w": max(row["high"] for row in history if row["high"] > 0),
            "low_52w": min(row["low"] for row in history if row["low"] > 0),
            "rsi_14": _calc_rsi_values(closes, 14),
            "sma_20": _calc_sma(closes, 20),
            "sma_50": _calc_sma(closes, 50),
            "sma_200": _calc_sma(closes, 200),
            "beta": None,
            "history": history,
            "source": "nasdaq",
        }
    except Exception:
        logger.debug("Nasdaq stock history unavailable for {}", ticker, exc_info=True)
        return None


async def fetch_news(ticker: str, limit: int = 20) -> list[dict]:
    """Fetch recent company news for a ticker.

    Longbridge is preferred when available because it uses the same SDK-backed
    market-data path as K-line. Finnhub company news is merged in as an
    additional source when configured.
    """
    longbridge_news = await _fetch_news_longbridge(ticker, limit)
    finnhub_news = await _fetch_news_finnhub(ticker, limit)
    return _merge_news_sources([longbridge_news, finnhub_news], limit=limit)


async def _fetch_news_finnhub(ticker: str, limit: int = 20) -> list[dict]:
    """Fetch recent company news for a ticker using Finnhub."""

    settings = get_settings()
    if not settings.is_finnhub_configured():
        logger.debug("Finnhub not configured, skipping news fetch")
        return []

    try:
        import httpx

        today = datetime.now().date()
        week_ago = today - timedelta(days=7)
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{settings.finnhub_base_url}/company-news",
                params={
                    "symbol": ticker,
                    "from": week_ago.isoformat(),
                    "to": today.isoformat(),
                    "token": settings.finnhub_api_key,
                },
                timeout=15,
            )
            if resp.status_code == 200:
                articles = resp.json()[:limit]
                results = []
                for article in articles:
                    timestamp = article.get("datetime") or 0
                    results.append(
                        {
                            "headline": article.get("headline", ""),
                            "summary": article.get("summary", ""),
                            "source": article.get("source", ""),
                            "url": article.get("url", ""),
                            "datetime": datetime.fromtimestamp(timestamp, UTC).isoformat(),
                        }
                    )
                return results
            logger.error("Finnhub news fetch failed for {}: HTTP {}", ticker, resp.status_code)
            return []
    except Exception:
        logger.exception("Finnhub news fetch failed for {}", ticker)
        return []


def _merge_news_sources(sources: list[list[dict]], limit: int) -> list[dict]:
    seen: set[str] = set()
    merged: list[dict] = []
    for articles in sources:
        for article in articles:
            key = _news_dedupe_key(article)
            if key in seen:
                continue
            seen.add(key)
            merged.append(article)
    return sorted(merged, key=lambda item: str(item.get("datetime") or ""), reverse=True)[:limit]


def _news_dedupe_key(article: dict) -> str:
    url = str(article.get("url") or "").strip().lower()
    if url:
        return f"url:{url}"
    return f"headline:{str(article.get('headline') or '').strip().lower()}"


async def _fetch_news_longbridge(ticker: str, limit: int = 20) -> list[dict]:
    settings = get_settings()
    if not settings.is_longbridge_kline_configured():
        return []
    try:
        from server.stock.longbridge import fetch_news as fetch_longbridge_news

        items = await fetch_longbridge_news(
            ticker,
            limit=limit,
            market=settings.longbridge_movers_market,
        )
    except Exception:
        logger.debug("Longbridge news unavailable for {}", ticker, exc_info=True)
        return []

    results: list[dict[str, Any]] = []
    for item in items[:limit]:
        title = str(item.get("title") or item.get("headline") or "").strip()
        if not title:
            continue
        results.append(
            {
                "headline": title,
                "summary": "",
                "source": "Longbridge",
                "url": item.get("url") or "",
                "datetime": item.get("published_at") or item.get("datetime") or "",
                "comments_count": item.get("comments_count"),
                "likes_count": item.get("likes_count"),
            }
        )
    return results


async def fetch_spy_return(start_date: str) -> float | None:
    """Get SPY return since start_date for benchmarking."""
    settings = get_settings()
    if settings.is_finnhub_configured():
        result = await _fetch_return_finnhub("SPY", start_date)
        if result is not None:
            return result
    if not settings.market_data_allow_yfinance_fallback:
        return None
    return await _to_thread_with_timeout(
        _fetch_spy_return_sync,
        start_date,
        timeout_seconds=settings.market_data_yfinance_timeout_seconds,
        label="yfinance SPY return",
    )


async def _fetch_return_finnhub(ticker: str, start_date: str) -> float | None:
    settings = get_settings()
    try:
        import httpx

        start = datetime.fromisoformat(start_date).replace(tzinfo=UTC)
        now = datetime.now(UTC)
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(
                f"{settings.finnhub_base_url}/stock/candle",
                params={
                    "symbol": ticker,
                    "resolution": "D",
                    "from": int(start.timestamp()),
                    "to": int(now.timestamp()),
                    "token": settings.finnhub_api_key,
                },
            )
        if response.status_code != 200:
            return None
        closes = _float_list(response.json().get("c"))
        if len(closes) < 2:
            return None
        return (closes[-1] / closes[0] - 1) * 100
    except Exception:
        logger.exception("Finnhub return fetch failed for {}", ticker)
        return None


def _fetch_spy_return_sync(start_date: str) -> float | None:
    try:
        import yfinance as yf

        spy = yf.Ticker("SPY")
        hist = spy.history(start=start_date)
        if hist.empty or len(hist) < 2:
            return None
        close_series = cast(Any, hist["Close"])
        return (close_series.iloc[-1] / close_series.iloc[0] - 1) * 100
    except Exception:
        logger.exception("SPY return fetch failed via yfinance")
        return None


async def get_current_price(ticker: str) -> float | None:
    """Get current price for a ticker."""
    quote = await fetch_quote_finnhub(ticker)
    if quote:
        return float(quote["price"])
    if not get_settings().market_data_allow_yfinance_fallback:
        return None
    return await _to_thread_with_timeout(
        _get_current_price_sync,
        ticker,
        timeout_seconds=get_settings().market_data_yfinance_timeout_seconds,
        label=f"yfinance current price {ticker}",
    )


def _get_current_price_sync(ticker: str) -> float | None:
    try:
        import yfinance as yf

        stock = yf.Ticker(ticker)
        info = stock.fast_info
        return info.get("lastPrice") or info.get("regularMarketPreviousClose")
    except Exception:
        logger.exception("Current price fetch failed via yfinance for {}", ticker)
        return None


def _calc_rsi(closes, period: int = 14) -> float | None:
    """Calculate RSI for the given period."""
    if len(closes) < period + 1:
        return None
    delta = closes.diff()
    gain = delta.where(delta > 0, 0.0).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(window=period).mean()
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi.iloc[-1], 2)


def _period_delta(period: str) -> timedelta:
    normalized = period.strip().lower()
    if normalized.endswith("d"):
        return timedelta(days=max(int(normalized[:-1] or "1"), 1))
    if normalized.endswith("mo"):
        return timedelta(days=max(int(normalized[:-2] or "1"), 1) * 31)
    if normalized.endswith("y"):
        return timedelta(days=max(int(normalized[:-1] or "1"), 1) * 366)
    return timedelta(days=186)


def _period_candle_count(period: str) -> int:
    days = max(_period_delta(period).days, 1)
    return max(min(int(days / 7 * 5) + 10, 520), 5)


def _has_usable_history(data: dict[str, Any], minimum_rows: int = 35) -> bool:
    history = data.get("history")
    return isinstance(history, list) and len(history) >= minimum_rows


def _merge_stock_data(
    primary: dict[str, Any] | None,
    history_source: dict[str, Any],
) -> dict[str, Any]:
    if not primary:
        return history_source
    merged = dict(primary)
    price_fields = {"current_price", "prev_close", "change_pct"}
    history_fields = {
        "volume",
        "avg_volume",
        "volume_ratio",
        "high_52w",
        "low_52w",
        "rsi_14",
        "sma_20",
        "sma_50",
        "sma_200",
        "history",
    }
    for key in price_fields:
        if merged.get(key) in {None, "", 0}:
            value = history_source.get(key)
            if value is not None and value != "":
                merged[key] = value
    for key in history_fields:
        value = history_source.get(key)
        if value is not None and value != "":
            merged[key] = value
    primary_source = str(primary.get("source") or "primary")
    fallback_source = str(history_source.get("source") or "history")
    merged["source"] = (
        primary_source
        if primary_source == fallback_source
        else f"{primary_source}+{fallback_source}"
    )
    merged["history_source"] = fallback_source
    return merged


def _stock_data_from_history(
    ticker: str,
    history: list[dict[str, Any]],
    source: str,
) -> dict | None:
    closes = [row["close"] for row in history]
    volumes = [row["volume"] for row in history]
    highs = [row["high"] for row in history if row["high"] > 0]
    lows = [row["low"] for row in history if row["low"] > 0]
    if len(closes) < 2:
        return None

    latest_close = closes[-1]
    prev_close = closes[-2]
    latest_volume = volumes[-1] if volumes else 0.0
    avg_volume = sum(volumes) / len(volumes) if volumes else 0.0
    return {
        "ticker": ticker,
        "name": ticker,
        "sector": "Unknown",
        "industry": "Unknown",
        "market_cap": None,
        "pe_ratio": None,
        "peg_ratio": None,
        "revenue_growth": None,
        "current_price": latest_close,
        "prev_close": prev_close,
        "change_pct": (latest_close / prev_close - 1) * 100 if prev_close else 0.0,
        "volume": latest_volume,
        "avg_volume": avg_volume,
        "volume_ratio": latest_volume / avg_volume if avg_volume > 0 else 1.0,
        "high_52w": max(highs) if highs else None,
        "low_52w": min(lows) if lows else None,
        "rsi_14": _calc_rsi_values(closes, 14),
        "sma_20": _calc_sma(closes, 20),
        "sma_50": _calc_sma(closes, 50),
        "sma_200": _calc_sma(closes, 200),
        "beta": None,
        "history": history,
        "source": source,
    }


def _required_history_rows(count: int) -> int:
    if count >= 200:
        return 200
    return min(count, 35)


def _merge_history_rows(
    older_rows: list[dict[str, Any]],
    newer_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_date: dict[str, dict[str, Any]] = {}
    for row in [*older_rows, *newer_rows]:
        date_key = str(row.get("date") or row.get("time") or row.get("timestamp") or "")
        if not date_key:
            continue
        by_date[date_key[:10]] = row
    return [by_date[key] for key in sorted(by_date)]


def _float_list(value: Any) -> list[float]:
    if not isinstance(value, list):
        return []
    result: list[float] = []
    for item in value:
        try:
            result.append(float(item))
        except (TypeError, ValueError):
            continue
    return result


def _history_from_finnhub_candles(candles: dict[str, Any]) -> list[dict[str, Any]]:
    raw_timestamps = candles.get("t")
    timestamps: list[Any] = raw_timestamps if isinstance(raw_timestamps, list) else []
    opens = _float_list(candles.get("o"))
    highs = _float_list(candles.get("h"))
    lows = _float_list(candles.get("l"))
    closes = _float_list(candles.get("c"))
    volumes = _float_list(candles.get("v"))
    length = min(len(timestamps), len(closes))
    rows: list[dict[str, Any]] = []
    for index in range(length):
        close = closes[index]
        rows.append(
            {
                "date": datetime.fromtimestamp(int(timestamps[index]), UTC).date().isoformat(),
                "open": opens[index] if index < len(opens) else close,
                "high": highs[index] if index < len(highs) else close,
                "low": lows[index] if index < len(lows) else close,
                "close": close,
                "volume": volumes[index] if index < len(volumes) else 0.0,
                "turnover": 0.0,
            }
        )
    return rows


def _history_from_yfinance_history(history: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for index, row in history.iterrows():
        try:
            timestamp = index.to_pydatetime()
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(UTC)
            date_text = timestamp.date().isoformat()
        except Exception:
            date_text = str(index)[:10]
        rows.append(
            {
                "date": date_text,
                "open": _float_or_zero(row.get("Open")),
                "high": _float_or_zero(row.get("High")),
                "low": _float_or_zero(row.get("Low")),
                "close": _float_or_zero(row.get("Close")),
                "volume": _float_or_zero(row.get("Volume")),
                "turnover": 0.0,
            }
        )
    return rows


def _history_from_nasdaq_rows(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    history: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        close = _parse_market_number(row.get("close"))
        if close is None or close <= 0:
            continue
        history.append(
            {
                "date": _nasdaq_date(row.get("date")),
                "open": _parse_market_number(row.get("open")) or close,
                "high": _parse_market_number(row.get("high")) or close,
                "low": _parse_market_number(row.get("low")) or close,
                "close": close,
                "volume": _parse_market_number(row.get("volume")) or 0.0,
                "turnover": 0.0,
            }
        )
    return sorted(history, key=lambda item: str(item["date"]))


def _history_from_longbridge_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = _longbridge_candlestick_items(payload)
    rows: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        close = _first_float(item, "close", "last_done", "price")
        if close is None or close <= 0:
            continue
        rows.append(
            {
                "date": _longbridge_date_text(item),
                "open": _first_float(item, "open") or close,
                "high": _first_float(item, "high") or close,
                "low": _first_float(item, "low") or close,
                "close": close,
                "volume": _first_float(item, "volume", "turnover_volume") or 0.0,
                "turnover": _first_float(item, "turnover") or 0.0,
            }
        )
    return sorted(rows, key=lambda row: str(row["date"]))


def _nasdaq_date(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return text[:10]


def _parse_market_number(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _longbridge_candlestick_items(payload: dict[str, Any]) -> list[Any]:
    for key in ("candlesticks", "list", "items", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            nested = _longbridge_candlestick_items(value)
            if nested:
                return nested
    return []


def _longbridge_date_text(item: dict[str, Any]) -> str:
    for key in ("timestamp", "time", "date"):
        value = item.get(key)
        if value is None or value == "":
            continue
        try:
            return datetime.fromtimestamp(int(value), UTC).date().isoformat()
        except (TypeError, ValueError, OSError):
            return str(value)[:10]
    return ""


def _first_float(item: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = item.get(key)
        if value is None or value == "":
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _float_or_zero(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _calc_sma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def _calc_rsi_values(values: list[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[-period - 1 : -1], values[-period:]):
        delta = current - previous
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def _first_metric(metrics: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = metrics.get(key)
        if value not in {None, ""}:
            return value
    return None


def _market_cap(profile: Any) -> float | None:
    if not isinstance(profile, dict):
        return None
    value = profile.get("marketCapitalization")
    try:
        return float(value) * 1_000_000 if value is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_growth(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number / 100 if abs(number) > 1 else number
