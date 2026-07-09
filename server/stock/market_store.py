"""Persistent market data and technical report storage."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, datetime, time
from typing import Any

from loguru import logger
from sqlalchemy import select

from server.db.engine import get_session_factory
from server.db.models import MarketCandle, MarketDataCache, TechnicalWatchReport


async def load_market_data_cache(cache_key: str, ttl_seconds: int | None) -> Any | None:
    """Return cached provider payload when the DB is initialized and the row is fresh enough."""
    session_factory = _session_factory_or_none()
    if session_factory is None:
        return None
    try:
        async with session_factory() as session:
            result = await session.execute(
                select(MarketDataCache).where(MarketDataCache.cache_key == cache_key)
            )
            item = result.scalar_one_or_none()
            if item is None:
                return None
            saved_at = _as_utc(item.saved_at)
            if ttl_seconds is not None and (_utcnow() - saved_at).total_seconds() > ttl_seconds:
                return None
            return item.payload
    except Exception:
        logger.debug("Market data DB cache read failed: {}", cache_key, exc_info=True)
        return None


async def save_market_data_cache(
    *,
    cache_key: str,
    provider: str,
    data_type: str,
    symbol: str,
    payload: Any,
) -> None:
    """Upsert raw provider payload in DB; failures are non-fatal to data fetching."""
    session_factory = _session_factory_or_none()
    if session_factory is None:
        return
    now = _utcnow()
    try:
        async with session_factory() as session:
            result = await session.execute(
                select(MarketDataCache).where(MarketDataCache.cache_key == cache_key)
            )
            item = result.scalar_one_or_none()
            if item is None:
                item = MarketDataCache(
                    cache_key=cache_key,
                    provider=provider,
                    data_type=data_type,
                    symbol=symbol,
                    payload=payload,
                    saved_at=now,
                    updated_at=now,
                )
                session.add(item)
            else:
                item.provider = provider
                item.data_type = data_type
                item.symbol = symbol
                item.payload = payload
                item.saved_at = now
                item.updated_at = now
            await session.commit()
    except Exception:
        logger.debug("Market data DB cache write failed: {}", cache_key, exc_info=True)


async def load_recent_candles(
    *,
    symbol: str,
    period: str,
    limit: int,
    provider: str = "longbridge",
    max_age_seconds: int | None = None,
) -> list[dict[str, Any]] | None:
    """Load the latest persisted candles in chronological order."""
    session_factory = _session_factory_or_none()
    if session_factory is None:
        return None
    try:
        async with session_factory() as session:
            result = await session.execute(
                select(MarketCandle)
                .where(
                    MarketCandle.provider == provider,
                    MarketCandle.symbol == symbol,
                    MarketCandle.period == period,
                )
                .order_by(MarketCandle.candle_at.desc())
                .limit(max(int(limit), 1))
            )
            candles = list(result.scalars().all())
            if not candles:
                return None
            latest_updated_at = max(_as_utc(item.updated_at) for item in candles)
            if (
                max_age_seconds is not None
                and (_utcnow() - latest_updated_at).total_seconds() > max_age_seconds
            ):
                return None
            return [_candle_payload(item) for item in reversed(candles)]
    except Exception:
        logger.debug("Market candle DB read failed: {} {}", symbol, period, exc_info=True)
        return None


async def save_candles(
    *,
    symbol: str,
    period: str,
    rows: Iterable[dict[str, Any]],
    provider: str = "longbridge",
) -> None:
    """Upsert normalized OHLCV candles.

    Daily bars are mostly append-only, but the upsert deliberately refreshes existing
    rows so vendor corrections, split adjustments, or late volume revisions are retained.
    """
    normalized_rows = [_normalized_candle_row(row) for row in rows]
    normalized_rows = [row for row in normalized_rows if row is not None]
    if not normalized_rows:
        return

    session_factory = _session_factory_or_none()
    if session_factory is None:
        return
    now = _utcnow()
    try:
        async with session_factory() as session:
            candle_times = [row["candle_at"] for row in normalized_rows]
            result = await session.execute(
                select(MarketCandle).where(
                    MarketCandle.provider == provider,
                    MarketCandle.symbol == symbol,
                    MarketCandle.period == period,
                    MarketCandle.candle_at.in_(candle_times),
                )
            )
            existing = {item.candle_at: item for item in result.scalars().all()}
            for row in normalized_rows:
                item = existing.get(row["candle_at"])
                if item is None:
                    item = MarketCandle(
                        provider=provider,
                        symbol=symbol,
                        period=period,
                        candle_at=row["candle_at"],
                        first_seen_at=now,
                    )
                    session.add(item)
                item.open = row["open"]
                item.high = row["high"]
                item.low = row["low"]
                item.close = row["close"]
                item.volume = row["volume"]
                item.turnover = row["turnover"]
                item.raw_json = row["raw_json"]
                item.updated_at = now
            await session.commit()
    except Exception:
        logger.debug("Market candle DB write failed: {} {}", symbol, period, exc_info=True)


async def save_technical_watch_reports(
    *,
    chat_id: str,
    platform: str,
    reports: Iterable[dict[str, Any]],
) -> None:
    """Persist one generated technical-watch snapshot per chat/platform/ticker/day."""
    rows = [_technical_report_row(chat_id, platform, item) for item in reports]
    rows = [row for row in rows if row is not None]
    if not rows:
        return

    session_factory = _session_factory_or_none()
    if session_factory is None:
        return
    now = _utcnow()
    try:
        async with session_factory() as session:
            for row in rows:
                result = await session.execute(
                    select(TechnicalWatchReport).where(
                        TechnicalWatchReport.report_date == row["report_date"],
                        TechnicalWatchReport.ticker == row["ticker"],
                        TechnicalWatchReport.chat_id == row["chat_id"],
                        TechnicalWatchReport.platform == row["platform"],
                    )
                )
                item = result.scalar_one_or_none()
                if item is None:
                    item = TechnicalWatchReport(
                        report_date=row["report_date"],
                        ticker=row["ticker"],
                        chat_id=row["chat_id"],
                        platform=row["platform"],
                        created_at=now,
                    )
                    session.add(item)
                item.status = row["status"]
                item.source = row["source"]
                item.current_price = row["current_price"]
                item.change_pct = row["change_pct"]
                item.support_price = row["support_price"]
                item.resistance_price = row["resistance_price"]
                item.indicator_signal = row["indicator_signal"]
                item.indicator_score = row["indicator_score"]
                item.volume_state = row["volume_state"]
                item.volume_ratio = row["volume_ratio"]
                item.report_text = row["report_text"]
                item.payload = row["payload"]
                item.updated_at = now
            await session.commit()
    except Exception:
        logger.debug("Technical watch report DB write failed: {}", chat_id, exc_info=True)


def _technical_report_row(
    chat_id: str,
    platform: str,
    item: dict[str, Any],
) -> dict[str, Any] | None:
    ticker = str(item.get("ticker") or "").strip().upper()
    if not ticker:
        return None
    levels = _dict_or_empty(item.get("levels"))
    indicator_votes = _dict_or_empty(item.get("indicator_votes"))
    volume = _dict_or_empty(item.get("volume"))
    return {
        "report_date": _report_date(item),
        "ticker": ticker,
        "chat_id": chat_id,
        "platform": platform,
        "status": str(item.get("status") or "ok"),
        "source": _optional_text(item.get("source")),
        "current_price": _number(item.get("current_price")),
        "change_pct": _number(item.get("change_pct")),
        "support_price": _level_price(levels.get("nearest_support")),
        "resistance_price": _level_price(levels.get("nearest_resistance")),
        "indicator_signal": _optional_text(indicator_votes.get("signal")),
        "indicator_score": _number(indicator_votes.get("total")),
        "volume_state": _optional_text(volume.get("state")),
        "volume_ratio": _number(volume.get("ratio_20d")),
        "report_text": _optional_text(item.get("report_text")),
        "payload": item,
    }


def _report_date(item: dict[str, Any]) -> date:
    daily = _dict_or_empty(item.get("daily"))
    date_text = daily.get("date") or item.get("date")
    parsed = _parse_date(date_text)
    return parsed or _utcnow().date()


def _candle_payload(item: MarketCandle) -> dict[str, Any]:
    return {
        "date": item.candle_at.date().isoformat(),
        "open": item.open or 0.0,
        "high": item.high or 0.0,
        "low": item.low or 0.0,
        "close": item.close or 0.0,
        "volume": item.volume or 0.0,
        "turnover": item.turnover or 0.0,
    }


def _normalized_candle_row(row: dict[str, Any]) -> dict[str, Any] | None:
    candle_at = _candle_datetime(row)
    close = _number(row.get("close"))
    if candle_at is None or close is None or close <= 0:
        return None
    return {
        "candle_at": candle_at,
        "open": _number(row.get("open")) or close,
        "high": _number(row.get("high")) or close,
        "low": _number(row.get("low")) or close,
        "close": close,
        "volume": _number(row.get("volume")) or 0.0,
        "turnover": _number(row.get("turnover")) or 0.0,
        "raw_json": row,
    }


def _candle_datetime(row: dict[str, Any]) -> datetime | None:
    parsed_date = _parse_date(row.get("date") or row.get("time") or row.get("timestamp"))
    if parsed_date is not None:
        return datetime.combine(parsed_date, time.min)
    value = row.get("timestamp") or row.get("time")
    if value is None or value == "":
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC).replace(tzinfo=None)
    except (TypeError, ValueError, OSError):
        return None


def _parse_date(value: Any) -> date | None:
    if value in {None, ""}:
        return None
    text = str(value).strip()
    for candidate in (text[:10], text):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            continue
    try:
        return datetime.fromtimestamp(int(text), UTC).date()
    except (TypeError, ValueError, OSError):
        return None


def _level_price(value: Any) -> float | None:
    if not isinstance(value, dict):
        return None
    return _number(value.get("price"))


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dict_or_empty(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _optional_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _session_factory_or_none():
    try:
        return get_session_factory()
    except RuntimeError:
        return None
