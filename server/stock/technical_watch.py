"""Daily after-close technical analysis for chat-specific stock watchlists."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import select

from config.settings import get_settings
from server.db.engine import get_session_factory
from server.db.models import TechnicalWatch
from server.stock.data import fetch_news, fetch_stock_data
from server.stock.watchlist import normalize_platform, normalize_ticker, platform_for_adapter

MARKET_TIMEZONE = ZoneInfo("America/New_York")


async def add_technical_watch(
    ticker: str,
    chat_id: str,
    platform: str = "auto",
) -> dict[str, Any]:
    """Add or reactivate a ticker in the after-close technical watchlist."""
    normalized_ticker = normalize_ticker(ticker)
    normalized_platform = normalize_platform(platform)
    if not chat_id.strip():
        raise ValueError("chat_id is required")

    now = _utcnow()
    session_factory = get_session_factory()
    async with session_factory() as session:
        result = await session.execute(
            select(TechnicalWatch).where(
                TechnicalWatch.ticker == normalized_ticker,
                TechnicalWatch.chat_id == chat_id,
                TechnicalWatch.platform == normalized_platform,
            )
        )
        watch = result.scalar_one_or_none()
        created = watch is None
        if watch is None:
            watch = TechnicalWatch(
                ticker=normalized_ticker,
                chat_id=chat_id,
                platform=normalized_platform,
            )
            session.add(watch)

        watch.is_active = True
        watch.updated_at = now
        await session.commit()

    return technical_watch_payload(watch, created=created)


async def remove_technical_watch(
    ticker: str,
    chat_id: str,
    platform: str | None = None,
) -> dict[str, Any]:
    """Deactivate a ticker for a chat. If platform is omitted, remove across platforms."""
    normalized_ticker = normalize_ticker(ticker)
    normalized_platform = normalize_platform(platform) if platform else None

    session_factory = get_session_factory()
    removed = 0
    async with session_factory() as session:
        clauses = [
            TechnicalWatch.ticker == normalized_ticker,
            TechnicalWatch.chat_id == chat_id,
            TechnicalWatch.is_active.is_(True),
        ]
        if normalized_platform:
            clauses.append(TechnicalWatch.platform == normalized_platform)
        result = await session.execute(select(TechnicalWatch).where(*clauses))
        for watch in result.scalars().all():
            watch.is_active = False
            watch.updated_at = _utcnow()
            removed += 1
        await session.commit()

    return {
        "ticker": normalized_ticker,
        "chat_id": chat_id,
        "platform": normalized_platform,
        "removed": removed,
        "message": (
            f"{normalized_ticker} 已移出技术分析关注列表"
            if removed
            else f"{normalized_ticker} 不在技术分析关注列表中"
        ),
    }


async def get_technical_watch_list_payload(chat_id: str | None = None) -> dict[str, Any]:
    """Return active after-close technical watchlist entries."""
    session_factory = get_session_factory()
    async with session_factory() as session:
        query = select(TechnicalWatch).where(TechnicalWatch.is_active.is_(True))
        if chat_id:
            query = query.where(TechnicalWatch.chat_id == chat_id)
        query = query.order_by(
            TechnicalWatch.chat_id.asc(),
            TechnicalWatch.platform.asc(),
            TechnicalWatch.ticker.asc(),
        )
        result = await session.execute(query)
        items = result.scalars().all()
    return {
        "count": len(items),
        "items": [technical_watch_payload(item) for item in items],
    }


async def get_technical_watch_report_payload(
    chat_id: str | None = None,
    tickers: list[str] | None = None,
) -> dict[str, Any]:
    """Build a technical-analysis report payload for a chat or explicit ticker list."""
    if tickers is None:
        watchlist = await get_technical_watch_list_payload(chat_id)
        tickers = [str(item["ticker"]) for item in watchlist["items"]]

    unique_tickers = sorted({normalize_ticker(ticker) for ticker in tickers})
    reports: list[dict[str, Any]] = []
    for ticker in unique_tickers:
        try:
            reports.append(await build_technical_analysis_payload(ticker))
        except Exception:
            logger.exception("Technical watch report failed for {}", ticker)
            reports.append(
                {
                    "ticker": ticker,
                    "status": "error",
                    "watch_points": ["技术分析生成失败，请稍后重试。"],
                    "news": [],
                }
            )

    return {
        "generated_at": _utcnow().isoformat(),
        "chat_id": chat_id,
        "count": len(reports),
        "items": reports,
    }


async def build_technical_analysis_payload(ticker: str) -> dict[str, Any]:
    """Build one ticker's after-close technical analysis with company-day news."""
    normalized = normalize_ticker(ticker)
    data = await fetch_stock_data(
        normalized,
        period="1y",
        allow_yfinance_fallback=get_settings().technical_watch_allow_yfinance_fallback,
        require_history=True,
    )
    news = _market_day_news(await fetch_news(normalized, limit=10))

    if not data:
        return {
            "ticker": normalized,
            "status": "no_data",
            "news": news,
            "watch_points": ["行情数据不可用，无法生成技术分析。"],
            "data_notes": [_order_flow_note()],
        }

    history = _normalize_history(data.get("history"))
    closes = [row["close"] for row in history if row["close"] > 0]
    current_price = _number(data.get("current_price")) or (closes[-1] if closes else None)
    prev_close = _number(data.get("prev_close")) or (closes[-2] if len(closes) > 1 else None)
    change_pct = _number(data.get("change_pct"))
    if change_pct is None and current_price and prev_close:
        change_pct = (current_price / prev_close - 1) * 100

    smas = {window: _sma(closes, window) for window in (5, 10, 20, 50, 200)}
    levels = _support_resistance(history, smas, current_price)
    macd = _macd_snapshot(closes)
    volume = _volume_snapshot(history, change_pct)
    pullback = _pullback_snapshot(history, current_price)
    ma_crosses = _moving_average_crosses(closes)
    rsi_14 = _number(data.get("rsi_14"))

    watch_points = _watch_points(
        current_price=current_price,
        smas=smas,
        levels=levels,
        macd=macd,
        volume=volume,
        pullback=pullback,
        rsi_14=rsi_14,
        news=news,
    )

    return {
        "ticker": normalized,
        "name": data.get("name") or normalized,
        "status": "ok",
        "source": data.get("source") or "unknown",
        "current_price": current_price,
        "prev_close": prev_close,
        "change_pct": change_pct,
        "rsi_14": rsi_14,
        "sma": {f"sma_{window}": value for window, value in smas.items()},
        "moving_average_crosses": ma_crosses,
        "levels": levels,
        "macd": macd,
        "volume": volume,
        "pullback": pullback,
        "news": news,
        "watch_points": watch_points,
        "data_notes": _data_notes(data),
    }


async def run_technical_watch_analysis_cycle(adapters: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate and push after-close technical reports to each watchlist chat."""
    groups = await _active_watch_groups()
    pushed: list[dict[str, Any]] = []
    for (platform, chat_id), tickers in groups.items():
        payload = await get_technical_watch_report_payload(chat_id=chat_id, tickers=tickers)
        text = format_technical_watch_report(payload)
        await _send_report(platform, chat_id, text, adapters)
        pushed.append(
            {
                "platform": platform,
                "chat_id": chat_id,
                "tickers": sorted(set(tickers)),
                "count": payload["count"],
            }
        )
    if pushed:
        logger.info("Technical watch analysis pushed {} reports", len(pushed))
    return pushed


def technical_watch_payload(watch: TechnicalWatch, created: bool | None = None) -> dict[str, Any]:
    payload = {
        "ticker": watch.ticker,
        "chat_id": watch.chat_id,
        "platform": watch.platform,
        "active": watch.is_active,
        "created_at": _dt(watch.created_at),
        "updated_at": _dt(watch.updated_at),
    }
    if created is not None:
        payload["created"] = created
    return payload


def format_technical_watch_list(payload: dict[str, Any]) -> str:
    items = payload["items"]
    if not items:
        return "当前会话没有技术分析关注列表。"

    lines = ["*技术分析关注列表*", ""]
    for item in items:
        lines.append(f"`{item['ticker']}` | {item['platform']}")
    return "\n".join(lines)


def format_technical_watch_add_result(payload: dict[str, Any]) -> str:
    action = "加入" if payload.get("created") else "更新"
    return (
        f"✅ 已{action}技术分析关注: {payload['ticker']}\n"
        "每天盘后会生成量价、均线、MACD、支撑/阻力、回撤和公司当日新闻报告。"
    )


def format_technical_watch_report(payload: dict[str, Any]) -> str:
    items = payload.get("items") or []
    if not items:
        return "当前会话没有技术分析关注列表。"

    lines = ["*盘后技术分析报告*", ""]
    for item in items:
        lines.extend(_format_single_report(item))
        lines.append("")
    return "\n".join(lines).rstrip()


def _format_single_report(item: dict[str, Any]) -> list[str]:
    ticker = item["ticker"]
    if item.get("status") != "ok":
        points = item.get("watch_points") or ["暂无分析。"]
        return [f"*{ticker}*", *[f"- {point}" for point in points]]

    change_text = _fmt_pct(item.get("change_pct"), signed=True)
    lines = [
        f"*{ticker} — {item.get('name') or ticker}*",
        f"价格: {_fmt_money(item.get('current_price'))} | 昨日涨跌: {change_text}",
        (
            "均线: "
            f"MA5 {_fmt_money(item['sma'].get('sma_5'))} / "
            f"MA20 {_fmt_money(item['sma'].get('sma_20'))} / "
            f"MA50 {_fmt_money(item['sma'].get('sma_50'))} / "
            f"MA200 {_fmt_money(item['sma'].get('sma_200'))}"
        ),
        (
            "支撑/阻力: "
            f"支撑 {_format_level(item['levels'].get('nearest_support'))} | "
            f"阻力 {_format_level(item['levels'].get('nearest_resistance'))}"
        ),
        (
            "MACD: "
            f"DIF {_fmt_num(item['macd'].get('macd'))} / "
            f"DEA {_fmt_num(item['macd'].get('signal'))} / "
            f"柱 {_fmt_num(item['macd'].get('histogram'))} | "
            f"{item['macd'].get('state', '数据不足')}"
        ),
        (
            "量能: "
            f"{item['volume'].get('state', '未知')} | "
            f"量比 {_fmt_num(item['volume'].get('ratio_20d'))} | "
            f"{item['volume'].get('price_volume', '无明显量价信号')}"
        ),
        (
            "回撤: "
            f"距20日高点 {_fmt_pct(item['pullback'].get('from_20d_high_pct'))} / "
            f"距60日高点 {_fmt_pct(item['pullback'].get('from_60d_high_pct'))}"
        ),
        f"RSI14: {_fmt_num(item.get('rsi_14'))}",
        "关注建议:",
    ]
    lines.extend(f"- {point}" for point in item.get("watch_points", []))

    lines.append("盘中公司新闻:")
    news = item.get("news") or []
    if news:
        for article in news[:5]:
            source = article.get("source") or "unknown"
            headline = article.get("headline") or "Untitled"
            url = article.get("url") or ""
            suffix = f" {url}" if url else ""
            lines.append(f"- {headline} ({source}){suffix}")
    else:
        lines.append("- 今日暂未获取到该公司的盘中新闻。")

    data_notes = item.get("data_notes") or []
    if data_notes:
        lines.append("数据说明:")
        lines.extend(f"- {note}" for note in data_notes)
    return lines


def _support_resistance(
    history: list[dict[str, float]],
    smas: dict[int, float | None],
    current_price: float | None,
) -> dict[str, Any]:
    highs = [row["high"] for row in history if row["high"] > 0]
    lows = [row["low"] for row in history if row["low"] > 0]
    if current_price is None:
        return {}

    prior_20_high = max(highs[-21:-1]) if len(highs) >= 21 else None
    prior_20_low = min(lows[-21:-1]) if len(lows) >= 21 else None
    high_20 = max(highs[-20:]) if len(highs) >= 20 else None
    low_20 = min(lows[-20:]) if len(lows) >= 20 else None
    high_60 = max(highs[-60:]) if len(highs) >= 60 else None
    low_60 = min(lows[-60:]) if len(lows) >= 60 else None

    candidates = [
        ("20日低点", low_20),
        ("60日低点", low_60),
        ("MA20", smas.get(20)),
        ("MA50", smas.get(50)),
        ("MA200", smas.get(200)),
        ("20日高点", high_20),
        ("60日高点", high_60),
    ]
    supports = [
        _level(label, value) for label, value in candidates if value and value <= current_price
    ]
    resistances = [
        _level(label, value) for label, value in candidates if value and value >= current_price
    ]
    supports = [item for item in supports if item is not None]
    resistances = [item for item in resistances if item is not None]
    return {
        "nearest_support": max(supports, key=lambda item: item["price"]) if supports else None,
        "nearest_resistance": (
            min(resistances, key=lambda item: item["price"]) if resistances else None
        ),
        "prior_20d_high": prior_20_high,
        "prior_20d_low": prior_20_low,
        "breakout_20d": bool(prior_20_high and current_price > prior_20_high),
        "breakdown_20d": bool(prior_20_low and current_price < prior_20_low),
    }


def _macd_snapshot(closes: list[float]) -> dict[str, Any]:
    if len(closes) < 35:
        return {"available": False, "state": "历史数据不足，无法计算 MACD"}
    ema_12 = _ema_series(closes, 12)
    ema_26 = _ema_series(closes, 26)
    macd_line = [fast - slow for fast, slow in zip(ema_12, ema_26)]
    signal_line = _ema_series(macd_line, 9)
    histogram = [macd - signal for macd, signal in zip(macd_line, signal_line)]

    crossover = "none"
    if len(macd_line) >= 2 and len(signal_line) >= 2:
        if macd_line[-2] <= signal_line[-2] and macd_line[-1] > signal_line[-1]:
            crossover = "golden_cross"
        elif macd_line[-2] >= signal_line[-2] and macd_line[-1] < signal_line[-1]:
            crossover = "death_cross"

    if crossover == "golden_cross":
        state = "MACD 金叉"
    elif crossover == "death_cross":
        state = "MACD 死叉"
    elif macd_line[-1] > signal_line[-1] and histogram[-1] > 0:
        state = "MACD 多头区间"
    elif macd_line[-1] < signal_line[-1] and histogram[-1] < 0:
        state = "MACD 空头区间"
    else:
        state = "MACD 中性"

    return {
        "available": True,
        "macd": macd_line[-1],
        "signal": signal_line[-1],
        "histogram": histogram[-1],
        "crossover": crossover,
        "state": state,
    }


def _volume_snapshot(history: list[dict[str, float]], change_pct: float | None) -> dict[str, Any]:
    volumes = [row["volume"] for row in history if row["volume"] >= 0]
    if len(volumes) < 20:
        return {"state": "成交量历史不足", "ratio_20d": None, "price_volume": "无明显量价信号"}
    latest = volumes[-1]
    avg_20 = sum(volumes[-20:]) / 20
    ratio = latest / avg_20 if avg_20 > 0 else None
    if ratio is None:
        state = "成交量均值不可用"
    elif ratio >= 1.5:
        state = "放量"
    elif ratio <= 0.7:
        state = "缩量"
    else:
        state = "量能正常"

    price_volume = "无明显量价信号"
    if change_pct is not None and ratio is not None:
        if change_pct >= 1 and ratio >= 1.5:
            price_volume = "放量拉升"
        elif change_pct <= -1 and ratio >= 1.5:
            price_volume = "放量下跌"
        elif abs(change_pct) >= 1 and ratio <= 0.7:
            price_volume = "缩量异动"

    return {
        "latest": latest,
        "avg_20d": avg_20,
        "ratio_20d": ratio,
        "state": state,
        "price_volume": price_volume,
    }


def _pullback_snapshot(
    history: list[dict[str, float]], current_price: float | None
) -> dict[str, float | None]:
    highs = [row["high"] for row in history if row["high"] > 0]
    if current_price is None:
        return {"from_20d_high_pct": None, "from_60d_high_pct": None}
    high_20 = max(highs[-20:]) if len(highs) >= 20 else None
    high_60 = max(highs[-60:]) if len(highs) >= 60 else None
    return {
        "from_20d_high_pct": _pct_from_level(current_price, high_20),
        "from_60d_high_pct": _pct_from_level(current_price, high_60),
    }


def _moving_average_crosses(closes: list[float]) -> dict[str, str]:
    return {
        "ma5_ma20": _sma_cross(closes, short_window=5, long_window=20),
        "ma20_ma50": _sma_cross(closes, short_window=20, long_window=50),
    }


def _watch_points(
    *,
    current_price: float | None,
    smas: dict[int, float | None],
    levels: dict[str, Any],
    macd: dict[str, Any],
    volume: dict[str, Any],
    pullback: dict[str, float | None],
    rsi_14: float | None,
    news: list[dict[str, Any]],
) -> list[str]:
    points: list[str] = []
    volume_state = str(volume.get("state") or "")
    if levels.get("breakout_20d"):
        if volume_state == "放量":
            points.append("价格突破近20日阻力且放量，关注次日能否站稳突破位。")
        else:
            points.append("价格突破近20日阻力，但量能未明显放大，关注假突破风险。")
    if levels.get("breakdown_20d"):
        points.append("价格跌破近20日支撑，关注是否进一步回踩 MA50 或前低。")

    crossover = macd.get("crossover")
    if crossover == "golden_cross":
        points.append("MACD 金叉，短线动能转强，仍需成交量确认。")
    elif crossover == "death_cross":
        points.append("MACD 死叉，短线动能转弱，关注反弹是否受阻。")

    if current_price is not None:
        ma20 = smas.get(20)
        ma50 = smas.get(50)
        ma200 = smas.get(200)
        if ma20 and current_price > ma20 and ma50 and ma20 > ma50:
            points.append("价格在 MA20 上方且 MA20 高于 MA50，短中期趋势偏强。")
        elif ma20 and current_price < ma20:
            points.append("价格低于 MA20，短期趋势转弱，需要关注能否重新收复。")
        if ma200 and current_price < ma200:
            points.append("价格低于 MA200，长期趋势仍偏弱。")

    if volume.get("price_volume") == "放量拉升":
        points.append("放量拉升可能代表资金集中进场，也可能是消息驱动冲高，重点看收盘延续。")
    elif volume.get("price_volume") == "放量下跌":
        points.append("放量下跌通常表示抛压增加，关注支撑位是否被有效跌破。")
    elif volume_state == "缩量":
        points.append("缩量说明参与度下降，突破或反弹的确认度不足。")

    pullback_20 = pullback.get("from_20d_high_pct")
    if pullback_20 is not None and pullback_20 <= -8:
        points.append("短期高位回撤超过 8%，关注是否在支撑位止跌或形成二次下探。")

    if rsi_14 is not None:
        if rsi_14 >= 70:
            points.append("RSI14 进入偏热区，追高需要等待回踩或量价继续确认。")
        elif rsi_14 <= 30:
            points.append("RSI14 进入偏冷区，关注是否出现止跌放量或背离。")

    if news:
        points.append("当日有公司新闻，需要区分技术突破是量价行为还是新闻驱动。")
    if not points:
        points.append("未出现明确突破/跌破信号，继续关注支撑、阻力和量能变化。")
    return points


async def _active_watch_groups() -> dict[tuple[str, str], list[str]]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        result = await session.execute(
            select(TechnicalWatch)
            .where(TechnicalWatch.is_active.is_(True))
            .order_by(TechnicalWatch.platform.asc(), TechnicalWatch.chat_id.asc())
        )
        watches = [technical_watch_payload(watch) for watch in result.scalars().all()]

    groups: dict[tuple[str, str], list[str]] = defaultdict(list)
    for watch in watches:
        groups[(str(watch["platform"]), str(watch["chat_id"]))].append(str(watch["ticker"]))
    return groups


async def _send_report(
    platform: str,
    chat_id: str,
    text: str,
    adapters: dict[str, Any],
) -> None:
    if platform == "auto":
        targets = [adapter for adapter in adapters.values() if adapter is not None]
    else:
        adapter = adapters.get(platform)
        targets = [adapter] if adapter is not None else []

    for adapter in targets:
        try:
            await adapter.send_message(chat_id, text)
        except Exception:
            logger.exception(
                "Technical watch report push failed: platform={} chat_id={}",
                platform,
                chat_id,
            )


def _normalize_history(value: Any) -> list[dict[str, float]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, float]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        close = _number(item.get("close"))
        if close is None or close <= 0:
            continue
        rows.append(
            {
                "open": _number(item.get("open")) or close,
                "high": _number(item.get("high")) or close,
                "low": _number(item.get("low")) or close,
                "close": close,
                "volume": _number(item.get("volume")) or 0.0,
            }
        )
    return rows


def _market_day_news(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    market_date = datetime.now(MARKET_TIMEZONE).date()
    result = []
    for article in articles:
        published_at = _article_datetime(article.get("datetime"))
        if published_at and published_at.astimezone(MARKET_TIMEZONE).date() == market_date:
            result.append(article)
    return result


def _article_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    multiplier = 2 / (period + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append((value - result[-1]) * multiplier + result[-1])
    return result


def _sma(values: list[float], window: int) -> float | None:
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def _sma_cross(closes: list[float], short_window: int, long_window: int) -> str:
    if len(closes) < long_window + 1:
        return "unavailable"
    prev_short = sum(closes[-short_window - 1 : -1]) / short_window
    prev_long = sum(closes[-long_window - 1 : -1]) / long_window
    latest_short = sum(closes[-short_window:]) / short_window
    latest_long = sum(closes[-long_window:]) / long_window
    if prev_short <= prev_long and latest_short > latest_long:
        return "golden_cross"
    if prev_short >= prev_long and latest_short < latest_long:
        return "death_cross"
    if latest_short > latest_long:
        return "bullish"
    if latest_short < latest_long:
        return "bearish"
    return "flat"


def _pct_from_level(price: float, level: float | None) -> float | None:
    if not level:
        return None
    return (price / level - 1) * 100


def _level(label: str, value: float | None) -> dict[str, Any] | None:
    if value is None or value <= 0:
        return None
    return {"label": label, "price": value}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _fmt_money(value: Any) -> str:
    number = _number(value)
    return f"${number:.2f}" if number is not None else "N/A"


def _fmt_num(value: Any) -> str:
    number = _number(value)
    return f"{number:.2f}" if number is not None else "N/A"


def _fmt_pct(value: Any, *, signed: bool = False) -> str:
    number = _number(value)
    if number is None:
        return "N/A"
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.2f}%"


def _format_level(value: Any) -> str:
    if not isinstance(value, dict):
        return "N/A"
    return f"{_fmt_money(value.get('price'))} ({value.get('label') or 'level'})"


def _order_flow_note() -> str:
    return "未接入逐笔成交、Level 2 或大单资金流数据；大单/机构动向仅能从量价行为推断。"


def _data_notes(data: dict[str, Any]) -> list[str]:
    notes = [_order_flow_note()]
    history_source = str(data.get("history_source") or "")
    if history_source == "yfinance":
        notes.append("Finnhub K 线不可用或权限不足；本报告用 yfinance 历史 K 线补全技术指标。")
    elif history_source == "longbridge":
        notes.append("Finnhub K 线不可用或权限不足；本报告用 Longbridge 历史 K 线补全技术指标。")
    elif history_source == "nasdaq":
        notes.append("Finnhub K 线不可用或权限不足；本报告用 Nasdaq 历史 K 线补全技术指标。")
    return notes


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


__all__ = [
    "add_technical_watch",
    "build_technical_analysis_payload",
    "format_technical_watch_add_result",
    "format_technical_watch_list",
    "format_technical_watch_report",
    "get_technical_watch_list_payload",
    "get_technical_watch_report_payload",
    "platform_for_adapter",
    "remove_technical_watch",
    "run_technical_watch_analysis_cycle",
]
