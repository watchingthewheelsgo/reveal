"""Daily after-close technical analysis for chat-specific stock watchlists."""

from __future__ import annotations

import asyncio
import struct
import zlib
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from loguru import logger
from sqlalchemy import select

from config.settings import get_settings
from server.db.engine import get_session_factory
from server.db.models import TechnicalWatch
from server.stock.data import fetch_news, fetch_technical_stock_data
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
    platform: str | None = None,
) -> dict[str, Any]:
    """Build a technical-analysis report payload for a chat or explicit ticker list."""
    if tickers is None:
        watchlist = await get_technical_watch_list_payload(chat_id)
        tickers = [str(item["ticker"]) for item in watchlist["items"]]

    unique_tickers = sorted({normalize_ticker(ticker) for ticker in tickers})
    reports: list[dict[str, Any]] = []
    timeout_seconds = max(0.01, float(get_settings().technical_watch_ticker_timeout_seconds))
    for ticker in unique_tickers:
        try:
            reports.append(
                await asyncio.wait_for(
                    build_technical_analysis_payload(ticker),
                    timeout=timeout_seconds,
                )
            )
        except TimeoutError:
            logger.warning(
                "Technical watch report timed out for {} after {}s",
                ticker,
                timeout_seconds,
            )
            reports.append(
                {
                    "ticker": ticker,
                    "status": "timeout",
                    "watch_points": [
                        f"Longbridge K 线获取超过 {timeout_seconds:g} 秒，技术分析未生成。"
                    ],
                    "news": [],
                    "data_notes": ["技术分析 K 线必须来自 Longbridge；本次 Longbridge 响应超时。"],
                }
            )
        except Exception as exc:
            error_detail = _technical_error_detail(exc)
            logger.exception("Longbridge technical watch report failed for {}: {}", ticker, exc)
            reports.append(
                {
                    "ticker": ticker,
                    "status": "error",
                    "watch_points": [
                        f"Longbridge K 线获取失败，技术分析未生成。原因: {error_detail}"
                    ],
                    "news": [],
                    "data_notes": [f"技术分析 K 线必须来自 Longbridge；失败原因: {error_detail}"],
                }
            )

    if chat_id:
        await _persist_technical_watch_reports(
            chat_id=chat_id,
            platform=normalize_platform(platform),
            reports=reports,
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
    data = await fetch_technical_stock_data(normalized, period="1y")
    news = _market_day_news(await fetch_news(normalized, limit=10))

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
    daily = _daily_snapshot(history, prev_close)
    intraday = await _fetch_intraday_snapshot(normalized, data)
    comparison_chart = await _comparison_chart_snapshot(normalized, history, data)
    order_flow = await _fetch_order_flow_snapshot(normalized, data)
    ma_crosses = _moving_average_crosses(closes)
    rsi_14 = _number(data.get("rsi_14")) or _rsi_value(closes, 14)
    indicator_votes = _indicator_vote_snapshot(history, closes, macd, rsi_14)
    candlestick = _candlestick_snapshot(history)
    turtle = _turtle_snapshot(history)
    smc = _smc_snapshot(history)
    methodology = _longbridge_technical_methodology()
    trend = _trend_channel_snapshot(history, current_price, smas)
    interpretation = _technical_interpretation(
        current_price=current_price,
        smas=smas,
        levels=levels,
        macd=macd,
        volume=volume,
        pullback=pullback,
        rsi_14=rsi_14,
        indicator_votes=indicator_votes,
        candlestick=candlestick,
        turtle=turtle,
        smc=smc,
        trend=trend,
        order_flow=order_flow,
    )

    watch_points = _watch_points(
        current_price=current_price,
        smas=smas,
        levels=levels,
        macd=macd,
        volume=volume,
        pullback=pullback,
        rsi_14=rsi_14,
        indicator_votes=indicator_votes,
        candlestick=candlestick,
        turtle=turtle,
        smc=smc,
        order_flow=order_flow,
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
        "daily": daily,
        "intraday": intraday,
        "comparison_chart": comparison_chart,
        "order_flow": order_flow,
        "macd": macd,
        "indicator_votes": indicator_votes,
        "candlestick": candlestick,
        "turtle": turtle,
        "smc": smc,
        "methodology": methodology,
        "trend": trend,
        "interpretation": interpretation,
        "volume": volume,
        "pullback": pullback,
        "news": news,
        "watch_points": watch_points,
        "data_notes": _data_notes(data, order_flow),
    }


def _technical_error_detail(exc: Exception, *, max_length: int = 260) -> str:
    message = str(exc).strip() or exc.__class__.__name__
    detail = f"{exc.__class__.__name__}: {message}"
    if len(detail) <= max_length:
        return detail
    return detail[: max_length - 1].rstrip() + "…"


async def run_technical_watch_analysis_cycle(adapters: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate and push after-close technical reports to each watchlist chat."""
    groups = await _active_watch_groups()
    pushed: list[dict[str, Any]] = []
    for (platform, chat_id), tickers in groups.items():
        payload = await get_technical_watch_report_payload(
            chat_id=chat_id,
            tickers=tickers,
            platform=platform,
        )
        await _send_report_payload(platform, chat_id, payload, adapters)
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
        "每天盘后会生成量价、均线、七指标投票、K线形态、海龟突破和公司当日新闻报告。"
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


async def _persist_technical_watch_reports(
    *,
    chat_id: str,
    platform: str,
    reports: list[dict[str, Any]],
) -> None:
    from server.stock.market_store import save_technical_watch_reports

    rows: list[dict[str, Any]] = []
    for item in reports:
        report_item = dict(item)
        report_item["report_text"] = "\n".join(_format_single_report(item))
        rows.append(report_item)
    await save_technical_watch_reports(chat_id=chat_id, platform=platform, reports=rows)


async def send_technical_watch_charts(adapter: Any, chat_id: str, payload: dict[str, Any]) -> None:
    """Send chart attachments for adapters that support image bytes."""
    raw_send_image = getattr(adapter, "send_image_bytes", None)
    if not callable(raw_send_image):
        return
    send_image = cast(Callable[..., Awaitable[Any]], raw_send_image)
    for item in payload.get("items") or []:
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        image_bytes = render_technical_watch_chart_png(item)
        if not image_bytes:
            continue
        try:
            await send_image(
                chat_id,
                image_bytes,
                filename=f"{item.get('ticker') or 'chart'}-technical-chart.png",
                caption=_chart_caption(item),
            )
        except Exception:
            logger.exception("Technical watch chart send failed for {}", item.get("ticker"))


async def send_technical_watch_report(adapter: Any, chat_id: str, payload: dict[str, Any]) -> None:
    """Send a report, embedding charts into Feishu cards when the adapter can do it."""
    if await _send_embedded_chart_report_card(adapter, chat_id, payload):
        return
    await adapter.send_message(chat_id, format_technical_watch_report(payload))
    await send_technical_watch_charts(adapter, chat_id, payload)


async def _send_embedded_chart_report_card(
    adapter: Any,
    chat_id: str,
    payload: dict[str, Any],
) -> bool:
    if not _adapter_supports_embedded_chart_cards(adapter):
        return False

    items = [item for item in payload.get("items") or [] if isinstance(item, dict)]
    if not items:
        return False

    raw_upload_image_bytes = getattr(adapter, "upload_image_bytes", None)
    raw_send_card = getattr(adapter, "send_card", None)
    if not callable(raw_upload_image_bytes) or not callable(raw_send_card):
        return False
    upload_image_bytes = cast(Callable[..., Awaitable[Any]], raw_upload_image_bytes)
    send_card = cast(Callable[..., Awaitable[Any]], raw_send_card)

    for item in items:
        ticker = str(item.get("ticker") or "TECH")
        elements: list[dict[str, Any]] = []
        image_bytes = render_technical_watch_chart_png(item)
        if image_bytes:
            try:
                image_key = await upload_image_bytes(
                    image_bytes,
                    filename=f"{ticker}-technical-chart.png",
                    alt_text=f"{ticker} 技术走势图",
                )
            except Exception:
                logger.exception("Feishu chart image upload failed for {}", ticker)
                image_key = None
            if image_key:
                elements.append(
                    {
                        "tag": "img",
                        "img_key": image_key,
                        "size": "stretch",
                        "scale_type": "fit_horizontal",
                        "alt": {
                            "tag": "plain_text",
                            "content": f"{ticker} 技术走势图",
                        },
                        "title": {
                            "tag": "plain_text",
                            "content": _chart_caption(item),
                        },
                    }
                )

        elements.extend(_markdown_card_elements("\n".join(_format_single_report(item))))
        card = {
            "schema": "2.0",
            "header": {
                "template": "blue",
                "title": {"tag": "plain_text", "content": f"盘后技术分析 — {ticker}"},
            },
            "body": {"elements": elements},
            "config": {"update_multi": True},
        }
        await send_card(chat_id, card)
    return True


def _adapter_supports_embedded_chart_cards(adapter: Any) -> bool:
    if bool(getattr(adapter, "supports_embedded_chart_cards", False)):
        return True
    return "feishu" in adapter.__class__.__name__.lower()


def _markdown_card_elements(text: str) -> list[dict[str, Any]]:
    try:
        from server.bot.feishu_markdown import markdown_to_card_elements

        return markdown_to_card_elements(text)
    except Exception:
        logger.debug("Feishu markdown element conversion failed", exc_info=True)
        return [{"tag": "markdown", "content": text[:2800] or "（无内容）"}]


def render_technical_watch_chart_png(item: dict[str, Any]) -> bytes | None:
    chart = item.get("comparison_chart")
    if not isinstance(chart, dict):
        return None
    series = [entry for entry in chart.get("series") or [] if isinstance(entry, dict)]
    series = [entry for entry in series if len(entry.get("values") or []) >= 2]
    if not series:
        return None

    width = 920
    height = 460
    margin_left = 52
    margin_right = 24
    margin_top = 28
    margin_bottom = 54
    plot_left = margin_left
    plot_right = width - margin_right
    plot_top = margin_top
    plot_bottom = height - margin_bottom

    pixels = bytearray([255] * width * height * 3)
    all_values = [
        float(value)
        for entry in series
        for value in entry.get("values", [])
        if _number(value) is not None
    ]
    if not all_values:
        return None
    low = min(all_values)
    high = max(all_values)
    if high == low:
        high += 1
        low -= 1
    padding = max((high - low) * 0.08, 1)
    low -= padding
    high += padding

    def x_for(index: int, count: int) -> int:
        if count <= 1:
            return plot_left
        return round(plot_left + index / (count - 1) * (plot_right - plot_left))

    def y_for(value: float) -> int:
        return round(plot_bottom - (value - low) / (high - low) * (plot_bottom - plot_top))

    for step in range(6):
        y = round(plot_top + step / 5 * (plot_bottom - plot_top))
        _draw_line(pixels, width, height, plot_left, y, plot_right, y, (226, 232, 240), 1)
    for step in range(5):
        x = round(plot_left + step / 4 * (plot_right - plot_left))
        _draw_line(pixels, width, height, x, plot_top, x, plot_bottom, (241, 245, 249), 1)
    if low < 0 < high:
        zero_y = y_for(0)
        _draw_line(pixels, width, height, plot_left, zero_y, plot_right, zero_y, (148, 163, 184), 2)

    _draw_line(
        pixels, width, height, plot_left, plot_top, plot_left, plot_bottom, (148, 163, 184), 1
    )
    _draw_line(
        pixels, width, height, plot_left, plot_bottom, plot_right, plot_bottom, (148, 163, 184), 1
    )

    for entry in series:
        values = [float(value) for value in entry.get("values") or [] if _number(value) is not None]
        color = _hex_color(str(entry.get("color") or "#64748b"))
        points = [(x_for(index, len(values)), y_for(value)) for index, value in enumerate(values)]
        for start, end in zip(points, points[1:], strict=False):
            _draw_line(pixels, width, height, start[0], start[1], end[0], end[1], color, 3)
        if points:
            _draw_circle(pixels, width, height, points[-1][0], points[-1][1], 4, color)

    return _encode_png_rgb(width, height, pixels)


def _chart_caption(item: dict[str, Any]) -> str:
    chart = item.get("comparison_chart") if isinstance(item, dict) else None
    series = chart.get("series") if isinstance(chart, dict) else []
    parts: list[str] = []
    for entry in series if isinstance(series, list) else []:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label") or entry.get("symbol") or "series"
        color_name = _color_name(str(entry.get("color") or ""))
        parts.append(f"{color_name}={label} {_fmt_pct(entry.get('latest'), signed=True)}")
    return "归一化趋势图（起点=0%）: " + " | ".join(parts[:6])


def _format_single_report(item: dict[str, Any]) -> list[str]:
    ticker = item["ticker"]
    if item.get("status") != "ok":
        points = item.get("watch_points") or ["暂无分析。"]
        return [f"*{ticker}*", *[f"- {point}" for point in points]]

    change_text = _fmt_pct(item.get("change_pct"), signed=True)
    lines = [
        f"*{ticker} — {item.get('name') or ticker}*",
        _format_methodology(item.get("methodology")),
        _format_interpretation_verdict(item.get("interpretation")),
        *_format_interpretation_highlights(item.get("interpretation")),
        f"价格: {_fmt_money(item.get('current_price'))} | 昨日涨跌: {change_text}",
        _format_daily_snapshot(item.get("daily")),
        _format_intraday_chart(item.get("intraday")),
        _format_high_low_snapshot(item.get("daily")),
        _format_trend_snapshot(item.get("trend")),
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
        _format_indicator_votes(item.get("indicator_votes")),
        _format_candlestick(item.get("candlestick")),
        _format_turtle(item.get("turtle")),
        _format_smc(item.get("smc")),
        _format_volume_snapshot(item.get("volume")),
        _format_order_flow_snapshot(item.get("order_flow")),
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
    history: list[dict[str, Any]],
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
        "previous_histogram": histogram[-2] if len(histogram) >= 2 else None,
        "crossover": crossover,
        "state": state,
    }


def _volume_snapshot(history: list[dict[str, Any]], change_pct: float | None) -> dict[str, Any]:
    volumes = [row["volume"] for row in history if row["volume"] >= 0]
    if len(volumes) < 20:
        return {"state": "成交量历史不足", "ratio_20d": None, "price_volume": "无明显量价信号"}
    latest = volumes[-1]
    avg_20 = sum(volumes[-20:]) / 20
    turnovers = [_number(row.get("turnover")) or 0.0 for row in history]
    latest_turnover = turnovers[-1] if turnovers else 0.0
    avg_turnover_20 = sum(turnovers[-20:]) / 20 if len(turnovers) >= 20 else None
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
        "latest_turnover": latest_turnover,
        "avg_turnover_20d": avg_turnover_20,
        "ratio_20d": ratio,
        "state": state,
        "price_volume": price_volume,
    }


def _pullback_snapshot(
    history: list[dict[str, Any]], current_price: float | None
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


def _daily_snapshot(
    history: list[dict[str, Any]],
    prev_close: float | None,
) -> dict[str, Any]:
    if not history:
        return {}
    latest = history[-1]
    high = _number(latest.get("high"))
    low = _number(latest.get("low"))
    close = _number(latest.get("close"))
    open_price = _number(latest.get("open"))
    amplitude_pct = None
    close_position_pct = None
    if high is not None and low is not None:
        base = prev_close or open_price
        if base:
            amplitude_pct = (high - low) / base * 100
        if close is not None and high > low:
            close_position_pct = (close - low) / (high - low) * 100

    highs = [row["high"] for row in history if row["high"] > 0]
    lows = [row["low"] for row in history if row["low"] > 0]
    return {
        "date": latest.get("date") or "",
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
        "volume": _number(latest.get("volume")),
        "turnover": _number(latest.get("turnover")),
        "amplitude_pct": amplitude_pct,
        "close_position_pct": close_position_pct,
        "high_20d": max(highs[-20:]) if len(highs) >= 20 else None,
        "low_20d": min(lows[-20:]) if len(lows) >= 20 else None,
        "high_60d": max(highs[-60:]) if len(highs) >= 60 else None,
        "low_60d": min(lows[-60:]) if len(lows) >= 60 else None,
        "high_260d": max(highs[-260:]) if len(highs) >= 260 else None,
        "low_260d": min(lows[-260:]) if len(lows) >= 260 else None,
    }


async def _fetch_intraday_snapshot(ticker: str, data: dict[str, Any]) -> dict[str, Any]:
    source_text = " ".join(str(data.get(key) or "").lower() for key in ("source", "history_source"))
    if "longbridge" not in source_text:
        return {}
    settings = get_settings()
    if not settings.is_longbridge_kline_configured():
        return {}
    try:
        from server.stock.longbridge import fetch_intraday

        rows = await fetch_intraday(ticker, market=settings.longbridge_movers_market)
    except Exception:
        logger.debug("Longbridge intraday unavailable for {}", ticker, exc_info=True)
        return {}
    return _intraday_snapshot(rows)


def _intraday_snapshot(rows: list[dict[str, Any]]) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    for row in rows:
        price = _number(row.get("price") or row.get("close"))
        if price is None:
            continue
        normalized.append(
            {
                "time": str(row.get("time") or ""),
                "price": price,
                "avg_price": _number(row.get("avg_price")),
                "volume": _number(row.get("volume")) or 0.0,
                "turnover": _number(row.get("turnover")) or 0.0,
            }
        )
    if not normalized:
        return {}
    latest_date = str(normalized[-1].get("time") or "")[:10]
    session_rows = [row for row in normalized if str(row.get("time") or "").startswith(latest_date)]
    if not session_rows:
        session_rows = normalized
    prices = [float(row["price"]) for row in session_rows]
    open_price = prices[0]
    close = prices[-1]
    high = max(prices)
    low = min(prices)
    volume = sum(float(row.get("volume") or 0.0) for row in session_rows)
    turnover = sum(float(row.get("turnover") or 0.0) for row in session_rows)
    return {
        "date": latest_date,
        "open": open_price,
        "high": high,
        "low": low,
        "close": close,
        "change_pct": (close / open_price - 1) * 100 if open_price else None,
        "volume": volume,
        "turnover": turnover,
        "sparkline": _sparkline(prices),
        "start_time": str(session_rows[0].get("time") or "")[11:16],
        "end_time": str(session_rows[-1].get("time") or "")[11:16],
    }


async def _fetch_order_flow_snapshot(ticker: str, data: dict[str, Any]) -> dict[str, Any]:
    source_text = " ".join(str(data.get(key) or "").lower() for key in ("source", "history_source"))
    if "longbridge" not in source_text:
        return {}
    settings = get_settings()
    if not settings.is_longbridge_kline_configured():
        return {}

    try:
        from server.stock.longbridge import (
            fetch_capital_distribution,
            fetch_capital_flow,
            fetch_depth,
            fetch_short_trades,
            fetch_trade_stats,
            fetch_trades,
        )

        tasks = [
            fetch_capital_distribution(ticker, market=settings.longbridge_movers_market),
            fetch_capital_flow(ticker, market=settings.longbridge_movers_market),
            fetch_trades(ticker, count=200, market=settings.longbridge_movers_market),
            fetch_depth(ticker, market=settings.longbridge_movers_market),
            fetch_trade_stats(ticker, market=settings.longbridge_movers_market),
            fetch_short_trades(ticker, count=20, market=settings.longbridge_movers_market),
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        logger.debug("Longbridge order-flow snapshot unavailable for {}", ticker, exc_info=True)
        return {}

    names = ("capital", "capital_flow", "trades", "depth", "trade_stats", "short_trades")
    values: dict[str, Any] = {}
    for name, result in zip(names, results, strict=False):
        if isinstance(result, Exception):
            logger.debug(
                "Longbridge {} unavailable for {}: {}",
                name,
                ticker,
                result,
            )
            values[name] = [] if name in {"capital_flow", "trades"} else {}
        else:
            values[name] = result

    return _order_flow_snapshot(
        capital=_dict_or_empty(values.get("capital")),
        capital_flow=_dict_list_or_empty(values.get("capital_flow")),
        trades=_dict_list_or_empty(values.get("trades")),
        depth=_dict_or_empty(values.get("depth")),
        trade_stats=_dict_or_empty(values.get("trade_stats")),
        short_trades=_dict_or_empty(values.get("short_trades")),
    )


def _order_flow_snapshot(
    *,
    capital: dict[str, Any],
    capital_flow: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    depth: dict[str, Any],
    trade_stats: dict[str, Any],
    short_trades: dict[str, Any],
) -> dict[str, Any]:
    snapshot = {
        "source": "longbridge",
        "capital": _capital_snapshot(capital),
        "capital_flow": _capital_flow_snapshot(capital_flow),
        "trades": _trades_snapshot(trades),
        "depth": _depth_snapshot(depth),
        "trade_stats": _trade_stats_snapshot(trade_stats),
        "short_trades": _short_trades_snapshot(short_trades),
    }
    snapshot["available"] = any(
        isinstance(snapshot.get(key), dict) and snapshot[key].get("available")
        for key in ("capital", "capital_flow", "trades", "depth", "trade_stats", "short_trades")
    )
    return snapshot if snapshot["available"] else {}


def _capital_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    capital_in = _dict_or_empty(value.get("capital_in"))
    capital_out = _dict_or_empty(value.get("capital_out"))
    if not capital_in and not capital_out:
        return {"available": False}

    in_large = _number(capital_in.get("large")) or 0.0
    in_medium = _number(capital_in.get("medium")) or 0.0
    in_small = _number(capital_in.get("small")) or 0.0
    out_large = _number(capital_out.get("large")) or 0.0
    out_medium = _number(capital_out.get("medium")) or 0.0
    out_small = _number(capital_out.get("small")) or 0.0
    total_in = in_large + in_medium + in_small
    total_out = out_large + out_medium + out_small
    net_total = total_in - total_out
    net_large = in_large - out_large
    return {
        "available": True,
        "timestamp": value.get("timestamp"),
        "total_in": total_in,
        "total_out": total_out,
        "net_total": net_total,
        "net_large": net_large,
        "net_medium": in_medium - out_medium,
        "net_small": in_small - out_small,
        "direction": "净流入" if net_total > 0 else "净流出" if net_total < 0 else "均衡",
    }


def _capital_flow_snapshot(rows: list[dict[str, Any]]) -> dict[str, Any]:
    points: list[tuple[str, float]] = []
    for row in rows:
        value = _number(row.get("inflow"))
        if value is None:
            continue
        points.append((str(row.get("time") or ""), value))
    if not points:
        return {"available": False}

    values = [value for _, value in points]
    first = values[0]
    latest = values[-1]
    return {
        "available": True,
        "start_time": points[0][0],
        "latest_time": points[-1][0],
        "latest_inflow": latest,
        "change_from_start": latest - first,
        "min_inflow": min(values),
        "max_inflow": max(values),
        "trend": "上行" if latest > first else "下行" if latest < first else "持平",
    }


def _trades_snapshot(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"available": False}

    buy_notional = 0.0
    sell_notional = 0.0
    neutral_notional = 0.0
    buy_volume = 0.0
    sell_volume = 0.0
    neutral_volume = 0.0
    enriched: list[dict[str, Any]] = []
    for row in rows:
        price = _number(row.get("price"))
        volume = _number(row.get("volume"))
        if price is None or volume is None:
            continue
        notional = price * volume
        direction = str(row.get("direction") or "").lower()
        if direction == "up":
            buy_notional += notional
            buy_volume += volume
        elif direction == "down":
            sell_notional += notional
            sell_volume += volume
        else:
            neutral_notional += notional
            neutral_volume += volume
        enriched.append(
            {
                "time": row.get("time"),
                "direction": row.get("direction") or "Neutral",
                "price": price,
                "volume": volume,
                "notional": notional,
            }
        )
    if not enriched:
        return {"available": False}

    total_notional = buy_notional + sell_notional + neutral_notional
    largest = max(enriched, key=lambda item: float(item.get("notional") or 0.0))
    large_trades = [
        item
        for item in sorted(
            enriched,
            key=lambda item: float(item.get("notional") or 0.0),
            reverse=True,
        )
        if _number(item.get("notional")) and float(item["notional"]) >= 250_000
    ][:5]
    return {
        "available": True,
        "sample_count": len(enriched),
        "buy_notional": buy_notional,
        "sell_notional": sell_notional,
        "neutral_notional": neutral_notional,
        "net_active_notional": buy_notional - sell_notional,
        "total_notional": total_notional,
        "buy_volume": buy_volume,
        "sell_volume": sell_volume,
        "neutral_volume": neutral_volume,
        "buy_notional_ratio": buy_notional / total_notional * 100 if total_notional else None,
        "largest_trade": largest,
        "large_trades": large_trades,
    }


def _depth_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    bids = [row for row in value.get("bids") or [] if isinstance(row, dict)]
    asks = [row for row in value.get("asks") or [] if isinstance(row, dict)]
    if not bids and not asks:
        return {"available": False}

    best_bid = bids[0] if bids else {}
    best_ask = asks[0] if asks else {}
    bid_volume = sum(_number(row.get("volume")) or 0.0 for row in bids)
    ask_volume = sum(_number(row.get("volume")) or 0.0 for row in asks)
    total_volume = bid_volume + ask_volume
    imbalance_pct = (bid_volume - ask_volume) / total_volume * 100 if total_volume else None
    spread = None
    best_bid_price = _number(best_bid.get("price"))
    best_ask_price = _number(best_ask.get("price"))
    if best_bid_price is not None and best_ask_price is not None:
        spread = best_ask_price - best_bid_price

    pressure = "均衡"
    if imbalance_pct is not None and imbalance_pct >= 20:
        pressure = "买盘厚"
    elif imbalance_pct is not None and imbalance_pct <= -20:
        pressure = "卖盘厚"
    return {
        "available": True,
        "best_bid": best_bid_price,
        "best_ask": best_ask_price,
        "spread": spread,
        "bid_volume": bid_volume,
        "ask_volume": ask_volume,
        "imbalance_pct": imbalance_pct,
        "pressure": pressure,
    }


def _trade_stats_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    statistics = value.get("statistics") if isinstance(value.get("statistics"), dict) else {}
    if not statistics:
        return {"available": False}
    buy_amount = _number(statistics.get("buy")) or 0.0
    sell_amount = _number(statistics.get("sell")) or 0.0
    neutral_amount = _number(statistics.get("neutral")) or 0.0
    total_amount = _number(statistics.get("total_amount")) or (
        buy_amount + sell_amount + neutral_amount
    )
    price_rows = [row for row in value.get("trades") or [] if isinstance(row, dict)]
    top_price_bucket = None
    if price_rows:
        top_price_bucket = max(
            price_rows,
            key=lambda row: (
                (_number(row.get("buy_amount")) or 0.0)
                + (_number(row.get("sell_amount")) or 0.0)
                + (_number(row.get("neutral_amount")) or 0.0)
            ),
        )
    return {
        "available": True,
        "avg_price": _number(statistics.get("avgprice")),
        "buy_amount": buy_amount,
        "sell_amount": sell_amount,
        "neutral_amount": neutral_amount,
        "net_buy_amount": buy_amount - sell_amount,
        "total_amount": total_amount,
        "buy_ratio_pct": buy_amount / total_amount * 100 if total_amount else None,
        "trades_count": _number(statistics.get("trades_count")),
        "trade_date": statistics.get("trade_date"),
        "top_price_bucket": top_price_bucket,
    }


def _short_trades_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    rows = [row for row in value.get("data") or [] if isinstance(row, dict)]
    if not rows:
        return {"available": False}
    latest = rows[0]
    latest_rate = _short_rate_pct(latest.get("rate"))
    rates = [_short_rate_pct(row.get("rate")) for row in rows]
    rates = [rate for rate in rates if rate is not None]
    return {
        "available": True,
        "date": _short_trade_date(latest.get("timestamp")),
        "close": _number(latest.get("close")),
        "short_rate_pct": latest_rate,
        "avg_short_rate_pct": sum(rates) / len(rates) if rates else None,
        "total_amount": _number(latest.get("total_amount")),
        "nus_amount": _number(latest.get("nus_amount")),
        "ny_amount": _number(latest.get("ny_amount")),
    }


def _short_rate_pct(value: Any) -> float | None:
    rate = _number(value)
    if rate is None:
        return None
    return rate * 100 if abs(rate) <= 1.5 else rate


def _short_trade_date(value: Any) -> str:
    timestamp = _number(value)
    if timestamp is not None and timestamp > 0:
        try:
            return (
                datetime.fromtimestamp(timestamp, UTC)
                .astimezone(MARKET_TIMEZONE)
                .date()
                .isoformat()
            )
        except (OverflowError, OSError, ValueError):
            return str(value or "")
    return str(value or "")


async def _comparison_chart_snapshot(
    ticker: str,
    history: list[dict[str, Any]],
    data: dict[str, Any],
) -> dict[str, Any]:
    source_text = " ".join(str(data.get(key) or "").lower() for key in ("source", "history_source"))
    if "longbridge" not in source_text:
        return {}
    stock_series = _chart_series_from_history(
        label=ticker,
        symbol=ticker,
        history=history[-60:],
        color="#ef4444",
    )
    if not stock_series:
        return {}

    settings = get_settings()
    specs = [
        _parse_chart_benchmark_spec(item) for item in settings.technical_watch_chart_benchmarks
    ]
    specs = [item for item in specs if item is not None]
    benchmark_tasks = [
        _fetch_chart_benchmark_series(symbol, label, color) for symbol, label, color in specs
    ]
    benchmark_series = await asyncio.gather(*benchmark_tasks, return_exceptions=True)
    series = [stock_series]
    for item in benchmark_series:
        if isinstance(item, dict) and item:
            series.append(item)
    return {
        "title": f"{ticker} vs market benchmarks",
        "unit": "% from first close",
        "series": series,
    }


def _parse_chart_benchmark_spec(value: str) -> tuple[str, str, str] | None:
    text = value.strip()
    if not text:
        return None
    color = ""
    if "#" in text:
        text, color = text.rsplit("#", 1)
        color = f"#{color.strip()}"
    symbol = text
    label = text
    if ":" in text:
        symbol, label = text.split(":", 1)
    palette = {
        "QQQ.US": "#2563eb",
        "SPY.US": "#16a34a",
        "SMH.US": "#f97316",
        "VXX.US": "#7c3aed",
    }
    normalized_symbol = symbol.strip().upper()
    return (
        normalized_symbol,
        label.strip() or normalized_symbol,
        color or palette.get(normalized_symbol, "#64748b"),
    )


async def _fetch_chart_benchmark_series(symbol: str, label: str, color: str) -> dict[str, Any]:
    settings = get_settings()
    if not settings.is_longbridge_kline_configured():
        return {}
    try:
        from server.stock.longbridge import fetch_candlesticks

        payload = await fetch_candlesticks(
            symbol,
            period="day",
            count=90,
            market=settings.longbridge_movers_market,
        )
    except Exception:
        logger.debug("Chart benchmark fetch failed for {}", symbol, exc_info=True)
        return {}
    return _chart_series_from_history(
        label=label,
        symbol=symbol,
        history=_history_from_candlestick_payload(payload)[-60:],
        color=color,
    )


def _history_from_candlestick_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = []
    for key in ("candlesticks", "list", "items", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            raw_items = value
            break
        if isinstance(value, dict):
            nested = _history_from_candlestick_payload(value)
            if nested:
                return nested
    rows: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        close = _number(item.get("close") or item.get("last_done") or item.get("price"))
        if close is None or close <= 0:
            continue
        rows.append(
            {
                "date": str(item.get("date") or item.get("time") or item.get("timestamp") or ""),
                "close": close,
            }
        )
    return sorted(rows, key=lambda row: str(row.get("date") or ""))


def _chart_series_from_history(
    *,
    label: str,
    symbol: str,
    history: list[dict[str, Any]],
    color: str,
) -> dict[str, Any]:
    closes = [_number(row.get("close")) for row in history]
    dates = [str(row.get("date") or "")[:10] for row in history]
    pairs = [(date, close) for date, close in zip(dates, closes, strict=False) if close]
    if len(pairs) < 2:
        return {}
    base = float(pairs[0][1])
    if base <= 0:
        return {}
    values = [((float(close) / base) - 1) * 100 for _, close in pairs]
    return {
        "label": label,
        "symbol": symbol,
        "color": color,
        "dates": [date for date, _ in pairs],
        "values": values,
        "latest": values[-1],
    }


def _sparkline(values: list[float], width: int = 40) -> str:
    if not values:
        return ""
    if len(values) > width:
        step = len(values) / width
        sampled = [values[min(int(index * step), len(values) - 1)] for index in range(width)]
    else:
        sampled = values
    low = min(sampled)
    high = max(sampled)
    bars = "▁▂▃▄▅▆▇█"
    if high <= low:
        return bars[0] * len(sampled)
    return "".join(
        bars[min(int((value - low) / (high - low) * (len(bars) - 1)), len(bars) - 1)]
        for value in sampled
    )


def _moving_average_crosses(closes: list[float]) -> dict[str, str]:
    return {
        "ma5_ma20": _sma_cross(closes, short_window=5, long_window=20),
        "ma20_ma50": _sma_cross(closes, short_window=20, long_window=50),
    }


def _indicator_vote_snapshot(
    history: list[dict[str, Any]],
    closes: list[float],
    macd: dict[str, Any],
    rsi_14: float | None,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []

    hist = _number(macd.get("histogram"))
    prev_hist = _number(macd.get("previous_histogram"))
    macd_vote: int | None = None
    if hist is not None and prev_hist is not None:
        if hist > 0 and hist > prev_hist:
            macd_vote = 1
        elif hist < 0 and hist < prev_hist:
            macd_vote = -1
        else:
            macd_vote = 0
    items.append(
        _indicator_item(
            "MACD",
            _fmt_num(hist),
            _vote_signal(macd_vote, bullish="动能转强", bearish="动能转弱"),
            macd_vote,
        )
    )

    rsi_vote: int | None = None
    if rsi_14 is not None:
        rsi_vote = -1 if rsi_14 > 70 else 1 if rsi_14 < 30 else 0
    items.append(
        _indicator_item(
            "RSI(14)",
            _fmt_num(rsi_14),
            _vote_signal(rsi_vote, bullish="超卖修复", bearish="超买回落"),
            rsi_vote,
        )
    )

    kdj = _kdj_snapshot(history)
    items.append(
        _indicator_item(
            "KDJ",
            f"J={_fmt_num(kdj.get('j'))}",
            str(kdj.get("signal") or "数据不足"),
            kdj.get("vote"),
        )
    )

    bollinger = _bollinger_snapshot(closes)
    items.append(
        _indicator_item(
            "Bollinger",
            str(bollinger.get("position") or "数据不足"),
            str(bollinger.get("signal") or "数据不足"),
            bollinger.get("vote"),
        )
    )

    ema_cross = _ema_cross_snapshot(closes)
    items.append(
        _indicator_item(
            "EMA50/200",
            str(ema_cross.get("position") or "数据不足"),
            str(ema_cross.get("signal") or "数据不足"),
            ema_cross.get("vote"),
        )
    )

    adx = _adx_snapshot(history)
    items.append(
        _indicator_item(
            "ADX",
            f"ADX={_fmt_num(adx.get('adx'))}",
            str(adx.get("signal") or "数据不足"),
            adx.get("vote"),
        )
    )

    obv = _obv_snapshot(history)
    items.append(
        _indicator_item(
            "OBV",
            str(obv.get("trend") or "数据不足"),
            str(obv.get("signal") or "数据不足"),
            obv.get("vote"),
        )
    )

    available_votes = [int(item["vote"]) for item in items if item.get("vote") is not None]
    total = sum(available_votes)
    if not available_votes:
        composite = "数据不足"
    elif total >= 3:
        composite = "技术面偏多"
    elif total <= -3:
        composite = "技术面偏空"
    else:
        composite = "技术面中性"

    return {
        "total": total,
        "available": len(available_votes),
        "signal": composite,
        "items": items,
    }


def _indicator_item(label: str, value: str, signal: str, vote: Any) -> dict[str, Any]:
    numeric_vote = _int_vote(vote)
    return {
        "label": label,
        "value": value,
        "signal": signal,
        "vote": numeric_vote,
    }


def _kdj_snapshot(history: list[dict[str, Any]], period: int = 9) -> dict[str, Any]:
    if len(history) < period:
        return {"available": False, "vote": None}
    k = 50.0
    d = 50.0
    j = 50.0
    for index in range(period - 1, len(history)):
        window = history[index - period + 1 : index + 1]
        low = min(_number(row.get("low")) or 0.0 for row in window)
        high = max(_number(row.get("high")) or 0.0 for row in window)
        close = _number(history[index].get("close")) or 0.0
        rsv = (close - low) / (high - low) * 100 if high > low else 50.0
        k = (2 * k + rsv) / 3
        d = (2 * d + k) / 3
        j = 3 * k - 2 * d
    vote = 1 if j < 20 else -1 if j > 80 else 0
    return {
        "available": True,
        "k": k,
        "d": d,
        "j": j,
        "vote": vote,
        "signal": _vote_signal(vote, bullish="超卖修复", bearish="超买回落"),
    }


def _bollinger_snapshot(closes: list[float], window: int = 20) -> dict[str, Any]:
    if len(closes) < window:
        return {"available": False, "vote": None}
    sample = closes[-window:]
    mid = sum(sample) / window
    variance = sum((value - mid) ** 2 for value in sample) / max(window - 1, 1)
    std = variance**0.5
    upper = mid + 2 * std
    lower = mid - 2 * std
    latest = closes[-1]
    if latest < lower:
        vote = 1
        signal = "下轨下方，偏超卖"
        position = "低于下轨"
    elif latest > upper:
        vote = -1
        signal = "上轨上方，偏超买"
        position = "高于上轨"
    else:
        vote = 0
        signal = "通道内"
        position = f"{_fmt_money(lower)}~{_fmt_money(upper)}"
    return {
        "available": True,
        "mid": mid,
        "upper": upper,
        "lower": lower,
        "vote": vote,
        "signal": signal,
        "position": position,
    }


def _ema_cross_snapshot(closes: list[float]) -> dict[str, Any]:
    if len(closes) < 200:
        return {"available": False, "vote": None}
    ema_50 = _ema_series(closes, 50)[-1]
    ema_200 = _ema_series(closes, 200)[-1]
    vote = 1 if ema_50 > ema_200 else -1
    return {
        "available": True,
        "ema_50": ema_50,
        "ema_200": ema_200,
        "vote": vote,
        "signal": "长期多头排列" if vote > 0 else "长期空头排列",
        "position": "EMA50>EMA200" if vote > 0 else "EMA50<EMA200",
    }


def _adx_snapshot(history: list[dict[str, Any]], period: int = 14) -> dict[str, Any]:
    if len(history) < period + 2:
        return {"available": False, "vote": None}
    trs: list[float] = []
    dm_plus_values: list[float] = []
    dm_minus_values: list[float] = []
    for index in range(1, len(history)):
        current = history[index]
        previous = history[index - 1]
        high = _number(current.get("high")) or 0.0
        low = _number(current.get("low")) or 0.0
        prev_high = _number(previous.get("high")) or high
        prev_low = _number(previous.get("low")) or low
        prev_close = _number(previous.get("close")) or high
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        up_move = high - prev_high
        down_move = prev_low - low
        dm_plus_values.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        dm_minus_values.append(down_move if down_move > up_move and down_move > 0 else 0.0)

    atr = _rma_series(trs, period)
    dm_plus = _rma_series(dm_plus_values, period)
    dm_minus = _rma_series(dm_minus_values, period)
    if not atr or atr[-1] <= 0:
        return {"available": False, "vote": None}
    di_plus_series = [
        100 * plus / tr if tr > 0 else 0.0 for plus, tr in zip(dm_plus, atr, strict=False)
    ]
    di_minus_series = [
        100 * minus / tr if tr > 0 else 0.0 for minus, tr in zip(dm_minus, atr, strict=False)
    ]
    dx_values = [
        abs(plus - minus) / (plus + minus) * 100 if plus + minus > 0 else 0.0
        for plus, minus in zip(di_plus_series, di_minus_series, strict=False)
    ]
    adx_series = _rma_series(dx_values, period)
    adx = adx_series[-1] if adx_series else None
    di_plus = di_plus_series[-1] if di_plus_series else None
    di_minus = di_minus_series[-1] if di_minus_series else None
    vote = 0
    signal = "趋势不强"
    if adx is not None and di_plus is not None and di_minus is not None and adx > 25:
        if di_plus > di_minus:
            vote = 1
            signal = "上行趋势确认"
        elif di_minus > di_plus:
            vote = -1
            signal = "下行趋势确认"
    return {
        "available": True,
        "adx": adx,
        "di_plus": di_plus,
        "di_minus": di_minus,
        "vote": vote,
        "signal": signal,
    }


def _obv_snapshot(history: list[dict[str, Any]]) -> dict[str, Any]:
    if len(history) < 6:
        return {"available": False, "vote": None}
    obv_values = [0.0]
    for index in range(1, len(history)):
        close = _number(history[index].get("close")) or 0.0
        prev_close = _number(history[index - 1].get("close")) or close
        volume = _number(history[index].get("volume")) or 0.0
        direction = 1 if close > prev_close else -1 if close < prev_close else 0
        obv_values.append(obv_values[-1] + volume * direction)
    if obv_values[-1] > obv_values[-5]:
        vote = 1
        trend = "5日上行"
        signal = "量能流入"
    elif obv_values[-1] < obv_values[-5]:
        vote = -1
        trend = "5日下行"
        signal = "量能流出"
    else:
        vote = 0
        trend = "5日持平"
        signal = "中性"
    return {
        "available": True,
        "latest": obv_values[-1],
        "vote": vote,
        "trend": trend,
        "signal": signal,
    }


def _candlestick_snapshot(history: list[dict[str, Any]]) -> dict[str, Any]:
    if len(history) < 3:
        return {"score": 0, "signal": "数据不足", "patterns": []}
    signals: list[dict[str, Any]] = []
    start = max(0, len(history) - 5)
    for index in range(start, len(history)):
        row = history[index]
        open_price = _number(row.get("open")) or 0.0
        high = _number(row.get("high")) or 0.0
        low = _number(row.get("low")) or 0.0
        close = _number(row.get("close")) or 0.0
        body = abs(close - open_price)
        range_size = max(high - low, 0.0)
        if range_size <= 0:
            continue
        upper = high - max(close, open_price)
        lower = min(close, open_price) - low
        bullish = close > open_price
        if body < 0.05 * range_size:
            signals.append(_pattern(row, "十字星/Doji", 0))
        elif lower > 2 * body and upper < 0.2 * max(body, 0.01):
            signals.append(_pattern(row, "锤子线/Hammer", 1))
        elif upper > 2 * body and lower < 0.2 * max(body, 0.01):
            signals.append(_pattern(row, "射击之星/Shooting Star", -1))
        elif body > 0.9 * range_size and bullish:
            signals.append(_pattern(row, "光头光脚阳线/Bullish Marubozu", 1))
        elif body > 0.9 * range_size and not bullish:
            signals.append(_pattern(row, "光头光脚阴线/Bearish Marubozu", -1))

    for index in range(max(1, len(history) - 5), len(history)):
        previous = history[index - 1]
        current = history[index]
        prev_open = _number(previous.get("open")) or 0.0
        prev_close = _number(previous.get("close")) or 0.0
        open_price = _number(current.get("open")) or 0.0
        close = _number(current.get("close")) or 0.0
        bullish_engulfing = (
            prev_close < prev_open
            and close > open_price
            and open_price < prev_close
            and close > prev_open
        )
        bearish_engulfing = (
            prev_close > prev_open
            and close < open_price
            and open_price > prev_close
            and close < prev_open
        )
        if bullish_engulfing:
            signals.append(_pattern(current, "看涨吞没/Bullish Engulfing", 2))
        elif bearish_engulfing:
            signals.append(_pattern(current, "看跌吞没/Bearish Engulfing", -2))

    for index in range(max(2, len(history) - 5), len(history)):
        first = history[index - 2]
        middle = history[index - 1]
        last = history[index]
        first_open = _number(first.get("open")) or 0.0
        first_close = _number(first.get("close")) or 0.0
        middle_close = _number(middle.get("close")) or 0.0
        middle_open = _number(middle.get("open")) or 0.0
        middle_body = abs(middle_close - middle_open)
        first_body = abs(first_close - first_open)
        last_open = _number(last.get("open")) or 0.0
        last_close = _number(last.get("close")) or 0.0
        if (
            first_close < first_open
            and middle_body < 0.3 * max(first_body, 0.01)
            and last_close > last_open
            and last_close > (first_open + first_close) / 2
        ):
            signals.append(_pattern(last, "早晨之星/Morning Star", 2))
        elif (
            first_close > first_open
            and middle_body < 0.3 * max(first_body, 0.01)
            and last_close < last_open
            and last_close < (first_open + first_close) / 2
        ):
            signals.append(_pattern(last, "黄昏之星/Evening Star", -2))

    score = sum(int(item["score"]) for item in signals)
    signal = "看多" if score >= 2 else "看空" if score <= -2 else "中性"
    return {
        "score": score,
        "signal": signal,
        "patterns": signals[-5:],
    }


def _turtle_snapshot(history: list[dict[str, Any]]) -> dict[str, Any]:
    if len(history) < 21:
        return {"available": False, "signals": [], "n": None}
    latest = _number(history[-1].get("close"))
    if latest is None:
        return {"available": False, "signals": [], "n": None}
    highs = [_number(row.get("high")) or 0.0 for row in history]
    lows = [_number(row.get("low")) or 0.0 for row in history]
    signals: list[str] = []
    prior_20_high = max(highs[-21:-1]) if len(highs) >= 21 else None
    prior_20_low = min(lows[-21:-1]) if len(lows) >= 21 else None
    prior_55_high = max(highs[-56:-1]) if len(highs) >= 56 else None
    prior_55_low = min(lows[-56:-1]) if len(lows) >= 56 else None
    prior_10_low = min(lows[-11:-1]) if len(lows) >= 11 else None
    prior_20_exit_low = min(lows[-21:-1]) if len(lows) >= 21 else None

    if prior_20_high and latest > prior_20_high:
        signals.append(f"S1 突破20日高点 {_fmt_money(prior_20_high)}")
    if prior_20_low and latest < prior_20_low:
        signals.append(f"S1 跌破20日低点 {_fmt_money(prior_20_low)}")
    if prior_55_high and latest > prior_55_high:
        signals.append(f"S2 突破55日高点 {_fmt_money(prior_55_high)}")
    if prior_55_low and latest < prior_55_low:
        signals.append(f"S2 跌破55日低点 {_fmt_money(prior_55_low)}")
    if prior_10_low and latest < prior_10_low:
        signals.append(f"S1 多头出场参考：跌破10日低点 {_fmt_money(prior_10_low)}")
    if prior_20_exit_low and latest < prior_20_exit_low:
        signals.append(f"S2 多头出场参考：跌破20日低点 {_fmt_money(prior_20_exit_low)}")

    return {
        "available": True,
        "n": _atr_wilder(history, 20),
        "signals": signals,
        "status": "有突破/跌破信号" if signals else "无海龟突破信号",
        "prior_20_high": prior_20_high,
        "prior_20_low": prior_20_low,
        "prior_55_high": prior_55_high,
        "prior_55_low": prior_55_low,
    }


def _smc_snapshot(history: list[dict[str, Any]]) -> dict[str, Any]:
    """Basic Smart Money Concepts snapshot from Longbridge OHLCV bars."""
    if len(history) < 20:
        return {"available": False, "signal": "数据不足"}

    latest_close = _number(history[-1].get("close"))
    if latest_close is None:
        return {"available": False, "signal": "数据不足"}

    swings = _swing_points(history, lookback=2)
    swing_highs = [
        item for item in swings if item["type"] == "high" and item["index"] < len(history) - 1
    ]
    swing_lows = [
        item for item in swings if item["type"] == "low" and item["index"] < len(history) - 1
    ]
    last_high = swing_highs[-1] if swing_highs else None
    last_low = swing_lows[-1] if swing_lows else None

    bos: dict[str, Any] | None = None
    if last_high and latest_close > float(last_high["price"]):
        bos = {
            "direction": "bullish",
            "label": "看涨 BOS",
            "level": last_high["price"],
            "date": last_high["date"],
        }
    elif last_low and latest_close < float(last_low["price"]):
        bos = {
            "direction": "bearish",
            "label": "看跌 BOS",
            "level": last_low["price"],
            "date": last_low["date"],
        }

    trend = _recent_structure_trend(history)
    choch: dict[str, Any] | None = None
    if bos and bos["direction"] == "bullish" and trend == "down":
        choch = {**bos, "label": "多头 ChoCH"}
    elif bos and bos["direction"] == "bearish" and trend == "up":
        choch = {**bos, "label": "空头 ChoCH"}

    recent_fvg = _recent_fvg(history)
    order_block = _order_block_snapshot(history, bos or choch)
    liquidity = _liquidity_zones(history)

    if bos and bos["direction"] == "bullish":
        signal = "多头结构"
        bias = "关注回踩结构突破位/FVG 是否承接"
    elif bos and bos["direction"] == "bearish":
        signal = "空头结构"
        bias = "关注反弹至订单块/前支撑转阻力后的抛压"
    else:
        signal = "结构中性"
        bias = "等待 BOS/ChoCH 或流动性区域被有效突破"

    return {
        "available": True,
        "signal": signal,
        "trend": trend,
        "bos": bos,
        "choch": choch,
        "fvg": recent_fvg,
        "order_block": order_block,
        "liquidity": liquidity,
        "bias": bias,
    }


def _swing_points(history: list[dict[str, Any]], lookback: int = 2) -> list[dict[str, Any]]:
    swings: list[dict[str, Any]] = []
    for index in range(lookback, len(history) - lookback):
        window = history[index - lookback : index + lookback + 1]
        current = history[index]
        high = _number(current.get("high"))
        low = _number(current.get("low"))
        if high is None or low is None:
            continue
        other_highs = [
            _number(row.get("high")) for offset, row in enumerate(window) if offset != lookback
        ]
        other_lows = [
            _number(row.get("low")) for offset, row in enumerate(window) if offset != lookback
        ]
        clean_highs = [value for value in other_highs if value is not None]
        clean_lows = [value for value in other_lows if value is not None]
        if clean_highs and high > max(clean_highs):
            swings.append(
                {
                    "type": "high",
                    "index": index,
                    "date": str(current.get("date") or current.get("time") or ""),
                    "price": high,
                }
            )
        if clean_lows and low < min(clean_lows):
            swings.append(
                {
                    "type": "low",
                    "index": index,
                    "date": str(current.get("date") or current.get("time") or ""),
                    "price": low,
                }
            )
    return sorted(swings, key=lambda item: int(item["index"]))


def _recent_structure_trend(history: list[dict[str, Any]]) -> str:
    closes = [_number(row.get("close")) for row in history[-21:]]
    closes = [value for value in closes if value is not None]
    if len(closes) < 2:
        return "unknown"
    if closes[-1] > closes[0]:
        return "up"
    if closes[-1] < closes[0]:
        return "down"
    return "flat"


def _recent_fvg(history: list[dict[str, Any]]) -> dict[str, Any] | None:
    gaps: list[dict[str, Any]] = []
    for index in range(max(0, len(history) - 15), len(history) - 2):
        first = history[index]
        third = history[index + 2]
        first_high = _number(first.get("high"))
        first_low = _number(first.get("low"))
        third_high = _number(third.get("high"))
        third_low = _number(third.get("low"))
        if None in {first_high, first_low, third_high, third_low}:
            continue
        assert first_high is not None
        assert first_low is not None
        assert third_high is not None
        assert third_low is not None
        later = history[index + 3 :]
        if first_high < third_low:
            filled = any((_number(row.get("low")) or float("inf")) <= first_high for row in later)
            gaps.append(
                {
                    "direction": "bullish",
                    "label": "看涨 FVG",
                    "low": first_high,
                    "high": third_low,
                    "date": str(third.get("date") or third.get("time") or ""),
                    "filled": filled,
                }
            )
        if first_low > third_high:
            filled = any((_number(row.get("high")) or 0.0) >= first_low for row in later)
            gaps.append(
                {
                    "direction": "bearish",
                    "label": "看跌 FVG",
                    "low": third_high,
                    "high": first_low,
                    "date": str(third.get("date") or third.get("time") or ""),
                    "filled": filled,
                }
            )
    return gaps[-1] if gaps else None


def _order_block_snapshot(
    history: list[dict[str, Any]], structure_signal: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not structure_signal:
        return None
    direction = str(structure_signal.get("direction") or "")
    candidates = history[-12:-1]
    if direction == "bullish":
        rows = [
            row
            for row in candidates
            if (_number(row.get("close")) or 0.0) < (_number(row.get("open")) or 0.0)
        ]
        ob_direction = "bullish"
        label = "看涨订单块"
    elif direction == "bearish":
        rows = [
            row
            for row in candidates
            if (_number(row.get("close")) or 0.0) > (_number(row.get("open")) or 0.0)
        ]
        ob_direction = "bearish"
        label = "看跌订单块"
    else:
        return None
    if not rows:
        return None
    row = rows[-1]
    return {
        "direction": ob_direction,
        "label": label,
        "low": _number(row.get("low")),
        "high": _number(row.get("high")),
        "date": str(row.get("date") or row.get("time") or ""),
    }


def _liquidity_zones(history: list[dict[str, Any]]) -> dict[str, Any]:
    recent = history[-20:] if len(history) >= 20 else history
    highs = [_number(row.get("high")) for row in recent]
    lows = [_number(row.get("low")) for row in recent]
    clean_highs = [value for value in highs if value is not None]
    clean_lows = [value for value in lows if value is not None]
    return {
        "buy_side": max(clean_highs) if clean_highs else None,
        "sell_side": min(clean_lows) if clean_lows else None,
    }


def _longbridge_technical_methodology() -> dict[str, Any]:
    return {
        "skill": "longbridge-technical",
        "source": "Longbridge Skill",
        "references": [
            "technical.md: MACD/RSI/KDJ/Bollinger/EMA/ADX/OBV 七指标投票",
            "candlestick.md: 近5日K线形态识别",
            "turtle-signal.md: 20/55日突破、20日ATR(N值)",
            "smc.md: BOS/ChoCH/FVG/Order Block 结构线索",
        ],
        "data_policy": "OHLCV K线必须来自 Longbridge；不可用时直接报错。",
    }


def _pattern(row: dict[str, Any], name: str, score: int) -> dict[str, Any]:
    return {
        "date": str(row.get("date") or ""),
        "name": name,
        "score": score,
    }


def _atr_wilder(history: list[dict[str, Any]], period: int = 20) -> float | None:
    if len(history) < period + 1:
        return None
    trs: list[float] = []
    for index in range(1, len(history)):
        current = history[index]
        previous = history[index - 1]
        high = _number(current.get("high")) or 0.0
        low = _number(current.get("low")) or 0.0
        prev_close = _number(previous.get("close")) or high
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for value in trs[period:]:
        atr = (atr * (period - 1) + value) / period
    return atr


def _rma_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 1 / period
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def _rsi_value(closes: list[float], period: int = 14) -> float | None:
    if len(closes) < period + 1:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(closes, closes[1:], strict=False):
        change = current - previous
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = _rma_series(gains, period)[-1]
    avg_loss = _rma_series(losses, period)[-1]
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)


def _vote_signal(
    vote: int | None,
    *,
    bullish: str = "偏多",
    bearish: str = "偏空",
) -> str:
    if vote is None:
        return "数据不足"
    if vote > 0:
        return bullish
    if vote < 0:
        return bearish
    return "中性"


def _int_vote(value: Any) -> int | None:
    try:
        if value is None:
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _trend_channel_snapshot(
    history: list[dict[str, Any]],
    current_price: float | None,
    smas: dict[int, float | None],
) -> dict[str, Any]:
    if len(history) < 20 or current_price is None:
        return {"available": False, "state": "趋势数据不足"}

    recent = history[-20:]
    previous = history[-40:-20] if len(history) >= 40 else []
    closes = [_number(row.get("close")) for row in recent]
    closes = [value for value in closes if value is not None]
    highs = [_number(row.get("high")) for row in recent]
    lows = [_number(row.get("low")) for row in recent]
    clean_highs = [value for value in highs if value is not None]
    clean_lows = [value for value in lows if value is not None]
    if len(closes) < 2 or not clean_highs or not clean_lows:
        return {"available": False, "state": "趋势数据不足"}

    slope_20d_pct = (closes[-1] / closes[0] - 1) * 100 if closes[0] else None
    ma20 = smas.get(20)
    ma50 = smas.get(50)
    ma200 = smas.get(200)
    distance_ma20 = _pct_from_level(current_price, ma20)
    distance_ma50 = _pct_from_level(current_price, ma50)
    distance_ma200 = _pct_from_level(current_price, ma200)

    previous_highs = [_number(row.get("high")) for row in previous]
    previous_lows = [_number(row.get("low")) for row in previous]
    previous_highs = [value for value in previous_highs if value is not None]
    previous_lows = [value for value in previous_lows if value is not None]
    recent_high = max(clean_highs)
    recent_low = min(clean_lows)
    prior_high = max(previous_highs) if previous_highs else None
    prior_low = min(previous_lows) if previous_lows else None

    higher_high = bool(prior_high is not None and recent_high > prior_high)
    higher_low = bool(prior_low is not None and recent_low > prior_low)
    lower_high = bool(prior_high is not None and recent_high < prior_high)
    lower_low = bool(prior_low is not None and recent_low < prior_low)

    state = "震荡整理"
    if ma20 and ma50 and current_price > ma20 > ma50 and (slope_20d_pct or 0) > 3:
        state = "上升趋势"
    elif ma20 and ma50 and current_price < ma20 < ma50 and (slope_20d_pct or 0) < -3:
        state = "下降趋势"
    elif higher_high and higher_low:
        state = "上升通道"
    elif lower_high and lower_low:
        state = "下降通道"
    elif ma20 and current_price < ma20:
        state = "弱势修复"
    elif ma20 and current_price > ma20:
        state = "偏强整理"

    return {
        "available": True,
        "state": state,
        "slope_20d_pct": slope_20d_pct,
        "distance_ma20_pct": distance_ma20,
        "distance_ma50_pct": distance_ma50,
        "distance_ma200_pct": distance_ma200,
        "recent_high": recent_high,
        "recent_low": recent_low,
        "prior_high": prior_high,
        "prior_low": prior_low,
        "higher_high": higher_high,
        "higher_low": higher_low,
        "lower_high": lower_high,
        "lower_low": lower_low,
    }


def _technical_interpretation(
    *,
    current_price: float | None,
    smas: dict[int, float | None],
    levels: dict[str, Any],
    macd: dict[str, Any],
    volume: dict[str, Any],
    pullback: dict[str, float | None],
    rsi_14: float | None,
    indicator_votes: dict[str, Any],
    candlestick: dict[str, Any],
    turtle: dict[str, Any],
    smc: dict[str, Any],
    trend: dict[str, Any],
    order_flow: dict[str, Any],
) -> dict[str, Any]:
    verdict = _technical_verdict(current_price, smas, levels, trend, indicator_votes)
    highlights = [
        _support_resistance_highlight(current_price, levels),
        _trend_highlight(current_price, smas, trend),
        _momentum_highlight(macd, indicator_votes, rsi_14, candlestick, turtle, smc),
        _volume_highlight(volume, pullback),
        _capital_highlight(order_flow),
    ]
    return {
        "verdict": verdict,
        "highlights": [item for item in highlights if item],
    }


def _technical_verdict(
    current_price: float | None,
    smas: dict[int, float | None],
    levels: dict[str, Any],
    trend: dict[str, Any],
    indicator_votes: dict[str, Any],
) -> str:
    if current_price is None:
        return "技术结论: 价格数据不足，无法形成判断。"
    support = _level_price(levels.get("nearest_support"))
    resistance = _level_price(levels.get("nearest_resistance"))
    vote_total = _number(indicator_votes.get("total"))
    trend_state = str(trend.get("state") or "趋势未知")

    if levels.get("breakdown_20d"):
        return "技术结论: 已跌破近20日支撑，短线结构转弱，优先观察下一个支撑是否承接。"
    if levels.get("breakout_20d"):
        return "技术结论: 已突破近20日阻力，关键在于放量延续和突破位回踩是否守住。"

    support_gap = _distance_pct(current_price, support)
    resistance_gap = _distance_pct(current_price, resistance)
    ma20 = smas.get(20)
    ma50 = smas.get(50)
    if ma20 and ma50 and current_price < ma20 < ma50:
        if support_gap is not None and support_gap <= 6:
            return (
                f"技术结论: {trend_state}，尚未破位，但距离最近支撑约 {support_gap:.1f}%；"
                "反弹前先看支撑防守。"
            )
        return f"技术结论: {trend_state}，价格仍在 MA20/MA50 下方，趋势修复尚未完成。"
    if vote_total is not None and vote_total >= 3:
        return "技术结论: 多数技术指标偏多，但仍要用阻力突破和量能确认来验证。"
    if vote_total is not None and vote_total <= -3:
        return "技术结论: 多数技术指标偏空，反弹优先看上方阻力能否被有效收复。"
    if resistance_gap is not None and resistance_gap <= 4:
        return f"技术结论: 接近阻力位，距离上方压力约 {resistance_gap:.1f}%，需要突破确认。"
    return f"技术结论: {trend_state}，暂未出现明确破位或有效突破，继续看关键价位。"


def _support_resistance_highlight(current_price: float | None, levels: dict[str, Any]) -> str:
    if current_price is None:
        return ""
    support = (
        levels.get("nearest_support") if isinstance(levels.get("nearest_support"), dict) else {}
    )
    resistance = (
        levels.get("nearest_resistance")
        if isinstance(levels.get("nearest_resistance"), dict)
        else {}
    )
    support_price = _level_price(support)
    resistance_price = _level_price(resistance)
    support_gap = _distance_pct(current_price, support_price)
    resistance_gap = _distance_pct(current_price, resistance_price)
    support_label = support.get("label") if isinstance(support, dict) else "支撑"
    resistance_label = resistance.get("label") if isinstance(resistance, dict) else "阻力"
    if levels.get("breakdown_20d"):
        return f"破位: 收盘跌破 {_fmt_money(levels.get('prior_20d_low'))} 的20日支撑。"
    if levels.get("breakout_20d"):
        return f"突破: 收盘突破 {_fmt_money(levels.get('prior_20d_high'))} 的20日阻力。"
    parts: list[str] = []
    if support_price is not None and support_gap is not None:
        parts.append(
            f"支撑 {_fmt_money(support_price)}({support_label})，下方空间约 {support_gap:.1f}%"
        )
    if resistance_price is not None and resistance_gap is not None:
        parts.append(
            f"阻力 {_fmt_money(resistance_price)}({resistance_label})，"
            f"上方空间约 {resistance_gap:.1f}%"
        )
    if not parts:
        return ""
    return "关键价位: " + "；".join(parts)


def _trend_highlight(
    current_price: float | None,
    smas: dict[int, float | None],
    trend: dict[str, Any],
) -> str:
    if current_price is None or not isinstance(trend, dict) or not trend.get("available"):
        return ""
    state = str(trend.get("state") or "趋势未知")
    ma20_gap = _number(trend.get("distance_ma20_pct"))
    ma50_gap = _number(trend.get("distance_ma50_pct"))
    slope = _number(trend.get("slope_20d_pct"))
    details: list[str] = [state]
    if ma20_gap is not None:
        details.append(f"距 MA20 {_fmt_pct(ma20_gap, signed=True)}")
    if ma50_gap is not None:
        details.append(f"距 MA50 {_fmt_pct(ma50_gap, signed=True)}")
    if slope is not None:
        details.append(f"20日收盘斜率 {_fmt_pct(slope, signed=True)}")
    if trend.get("higher_high") and trend.get("higher_low"):
        details.append("高低点同步抬升")
    elif trend.get("lower_high") and trend.get("lower_low"):
        details.append("高低点同步下移")
    ma20 = smas.get(20)
    ma50 = smas.get(50)
    if ma20 and ma50 and current_price < ma20 < ma50:
        details.append("反弹需先收复 MA20，再看 MA50")
    elif ma20 and ma50 and current_price > ma20 > ma50:
        details.append("上升趋势仍需守住 MA20")
    return "趋势: " + "；".join(details)


def _momentum_highlight(
    macd: dict[str, Any],
    indicator_votes: dict[str, Any],
    rsi_14: float | None,
    candlestick: dict[str, Any],
    turtle: dict[str, Any],
    smc: dict[str, Any],
) -> str:
    parts: list[str] = []
    vote_total = _number(indicator_votes.get("total"))
    if vote_total is not None:
        parts.append(f"七指标 {vote_total:+.0f} ({indicator_votes.get('signal') or 'N/A'})")
    parts.append(str(macd.get("state") or "MACD N/A"))
    if rsi_14 is not None:
        if rsi_14 <= 35:
            parts.append(f"RSI {rsi_14:.1f} 接近超卖")
        elif rsi_14 >= 65:
            parts.append(f"RSI {rsi_14:.1f} 偏热")
        else:
            parts.append(f"RSI {rsi_14:.1f} 中性")
    turtle_signals = turtle.get("signals") if isinstance(turtle, dict) else []
    if isinstance(turtle_signals, list) and turtle_signals:
        parts.append("海龟有突破/跌破信号")
    candle_score = _number(candlestick.get("score")) if isinstance(candlestick, dict) else None
    if candle_score is not None and abs(candle_score) >= 2:
        parts.append(f"K线形态{candlestick.get('signal')}")
    if isinstance(smc, dict) and smc.get("available"):
        if smc.get("bos"):
            parts.append(f"SMC {smc['bos'].get('label')}")
        elif smc.get("fvg"):
            parts.append(f"SMC {smc['fvg'].get('label')}未回补")
    return "动能/结构: " + "；".join(parts)


def _volume_highlight(volume: dict[str, Any], pullback: dict[str, float | None]) -> str:
    if not isinstance(volume, dict):
        return ""
    ratio = _number(volume.get("ratio_20d"))
    state = str(volume.get("state") or "量能未知")
    price_volume = str(volume.get("price_volume") or "")
    pullback_20 = _number(pullback.get("from_20d_high_pct")) if isinstance(pullback, dict) else None
    parts = [state]
    if ratio is not None:
        parts.append(f"量比 {ratio:.2f}")
    if price_volume and price_volume != "无明显量价信号":
        parts.append(price_volume)
    if pullback_20 is not None and pullback_20 <= -8:
        parts.append(f"距20日高点回撤 {abs(pullback_20):.1f}%")
    if ratio is not None and ratio < 0.7:
        parts.append("反弹确认度不足")
    elif ratio is not None and ratio >= 1.5:
        parts.append("需要区分吸筹、派发或消息驱动")
    return "量价: " + "；".join(parts)


def _capital_highlight(order_flow: dict[str, Any]) -> str:
    if not isinstance(order_flow, dict) or not order_flow.get("available"):
        return ""
    capital = _dict_or_empty(order_flow.get("capital"))
    trades = _dict_or_empty(order_flow.get("trades"))
    depth = _dict_or_empty(order_flow.get("depth"))
    trade_stats = _dict_or_empty(order_flow.get("trade_stats"))
    parts: list[str] = []
    if capital.get("available"):
        net_large = _number(capital.get("net_large"))
        net_medium = _number(capital.get("net_medium"))
        net_small = _number(capital.get("net_small"))
        parts.append(
            "大/中/小单 "
            f"{_fmt_flow_amount(net_large)} / {_fmt_flow_amount(net_medium)} / "
            f"{_fmt_flow_amount(net_small)}"
        )
        if (net_large or 0) > 0 and (net_small or 0) < 0:
            parts.append("大单承接、小单流出")
        elif (net_large or 0) < 0 and (net_small or 0) > 0:
            parts.append("大单流出、小单接盘风险")
    if trades.get("available"):
        total = _number(trades.get("total_notional")) or 0.0
        net_active = _number(trades.get("net_active_notional")) or 0.0
        if total:
            parts.append(f"逐笔主动净额占比 {net_active / total * 100:+.1f}%")
    if depth.get("available"):
        pressure = depth.get("pressure") or "均衡"
        imbalance = _fmt_pct(depth.get("imbalance_pct"), signed=True)
        parts.append(f"盘口{pressure}({imbalance})")
    if trade_stats.get("available"):
        parts.append(f"价格档主动买占比 {_fmt_pct(trade_stats.get('buy_ratio_pct'))}")
    if not parts:
        return ""
    return "资金: " + "；".join(parts[:5])


def _level_price(value: Any) -> float | None:
    if isinstance(value, dict):
        return _number(value.get("price"))
    return _number(value)


def _distance_pct(price: float, level: float | None) -> float | None:
    if level is None or level <= 0:
        return None
    return abs(price / level - 1) * 100


def _watch_points(
    *,
    current_price: float | None,
    smas: dict[int, float | None],
    levels: dict[str, Any],
    macd: dict[str, Any],
    volume: dict[str, Any],
    pullback: dict[str, float | None],
    rsi_14: float | None,
    indicator_votes: dict[str, Any],
    candlestick: dict[str, Any],
    turtle: dict[str, Any],
    smc: dict[str, Any],
    order_flow: dict[str, Any],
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

    vote_total = _number(indicator_votes.get("total"))
    vote_signal = str(indicator_votes.get("signal") or "")
    if vote_total is not None:
        if vote_total >= 3:
            points.append(
                f"七指标投票 {vote_total:+.0f}，{vote_signal}，关注突破位是否获得量能配合。"
            )
        elif vote_total <= -3:
            points.append(f"七指标投票 {vote_total:+.0f}，{vote_signal}，反弹时优先观察上方阻力。")

    turtle_signals = turtle.get("signals") if isinstance(turtle, dict) else []
    if isinstance(turtle_signals, list) and turtle_signals:
        points.append(f"海龟系统出现信号：{'; '.join(str(item) for item in turtle_signals[:2])}。")

    if isinstance(smc, dict) and smc.get("available"):
        if smc.get("bos"):
            bos = smc["bos"]
            points.append(
                f"SMC 结构出现 {bos.get('label')}，关键位 {_fmt_money(bos.get('level'))}，"
                f"{smc.get('bias') or '关注结构延续'}。"
            )
        elif smc.get("fvg"):
            fvg = smc["fvg"]
            filled = "已回补" if fvg.get("filled") else "未回补"
            points.append(
                f"SMC 近期有 {fvg.get('label')} {_fmt_money(fvg.get('low'))}"
                f"~{_fmt_money(fvg.get('high'))}，{filled}，关注价格是否回到该区域。"
            )

    candle_signal = str(candlestick.get("signal") or "") if isinstance(candlestick, dict) else ""
    candle_score = _number(candlestick.get("score")) if isinstance(candlestick, dict) else None
    if candle_score is not None and abs(candle_score) >= 2:
        points.append(f"近5日 K 线形态综合{candle_signal}，需要结合成交量和关键价位确认。")

    _append_order_flow_watch_points(points, order_flow)

    if news:
        points.append("当日有公司新闻，需要区分技术突破是量价行为还是新闻驱动。")
    if not points:
        points.append("未出现明确突破/跌破信号，继续关注支撑、阻力和量能变化。")
    return points


def _append_order_flow_watch_points(points: list[str], value: dict[str, Any]) -> None:
    if not isinstance(value, dict) or not value.get("available"):
        return

    capital = _dict_or_empty(value.get("capital"))
    if capital.get("available"):
        net_large = _number(capital.get("net_large"))
        if net_large is not None and net_large > 0:
            points.append("Longbridge 大单资金净流入，若同步突破阻力，关注资金流是否连续。")
        elif net_large is not None and net_large < 0:
            points.append("Longbridge 大单资金净流出，反弹时要警惕上方抛压和冲高回落。")

    trades = _dict_or_empty(value.get("trades"))
    if trades.get("available"):
        total = _number(trades.get("total_notional")) or 0.0
        net_active = _number(trades.get("net_active_notional")) or 0.0
        if total > 0 and net_active / total >= 0.2:
            points.append("逐笔成交样本偏主动买入，关注价格能否跟随资金流继续抬升。")
        elif total > 0 and net_active / total <= -0.2:
            points.append("逐笔成交样本偏主动卖出，关注关键支撑位是否承接足够。")
        large_trades = trades.get("large_trades")
        if isinstance(large_trades, list) and large_trades:
            points.append("出现大额逐笔成交，需结合成交方向和后续价格反应判断是否为吸筹或派发。")

    depth = _dict_or_empty(value.get("depth"))
    imbalance = _number(depth.get("imbalance_pct")) if depth.get("available") else None
    if imbalance is not None and imbalance >= 30:
        points.append("当前盘口买盘明显厚于卖盘，但要观察是否真实成交而非挂单撤单。")
    elif imbalance is not None and imbalance <= -30:
        points.append("当前盘口卖盘明显厚于买盘，短线突破前需要先消化上方挂单。")

    short_trades = _dict_or_empty(value.get("short_trades"))
    short_rate = (
        _number(short_trades.get("short_rate_pct")) if short_trades.get("available") else None
    )
    if short_rate is not None and short_rate >= 50:
        points.append("做空成交占比较高，若价格继续上行，关注空头回补推动的加速段。")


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


async def _send_report_payload(
    platform: str,
    chat_id: str,
    payload: dict[str, Any],
    adapters: dict[str, Any],
) -> None:
    if platform == "auto":
        targets = [adapter for adapter in adapters.values() if adapter is not None]
    else:
        adapter = adapters.get(platform)
        targets = [adapter] if adapter is not None else []

    for adapter in targets:
        try:
            await send_technical_watch_report(adapter, chat_id, payload)
        except Exception:
            logger.exception(
                "Technical watch report push failed: platform={} chat_id={}",
                platform,
                chat_id,
            )


def _normalize_history(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        close = _number(item.get("close"))
        if close is None or close <= 0:
            continue
        rows.append(
            {
                "date": str(item.get("date") or item.get("time") or item.get("timestamp") or ""),
                "open": _number(item.get("open")) or close,
                "high": _number(item.get("high")) or close,
                "low": _number(item.get("low")) or close,
                "close": close,
                "volume": _number(item.get("volume")) or 0.0,
                "turnover": _number(item.get("turnover")) or 0.0,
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


def _dict_or_empty(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dict_list_or_empty(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _format_daily_snapshot(value: Any) -> str:
    if not isinstance(value, dict):
        return "最新交易日: N/A"
    close_position = _number(value.get("close_position_pct"))
    close_position_text = (
        f"收盘位于日内区间 {close_position:.0f}%" if close_position is not None else "收盘位置 N/A"
    )
    date = value.get("date") or "latest"
    return (
        f"最新交易日 {date}: "
        f"开 {_fmt_money(value.get('open'))} / "
        f"高 {_fmt_money(value.get('high'))} / "
        f"低 {_fmt_money(value.get('low'))} / "
        f"收 {_fmt_money(value.get('close'))} | "
        f"振幅 {_fmt_pct(value.get('amplitude_pct'))} | {close_position_text}"
    )


def _format_intraday_chart(value: Any) -> str:
    if not isinstance(value, dict) or not value.get("sparkline"):
        return "最近交易日走势: N/A"
    time_range = ""
    if value.get("start_time") and value.get("end_time"):
        time_range = f" {value['start_time']}-{value['end_time']} UTC"
    return (
        f"最近交易日走势{time_range}: "
        f"{_fmt_money(value.get('open'))} -> {_fmt_money(value.get('close'))} "
        f"({_fmt_pct(value.get('change_pct'), signed=True)}) | "
        f"高 {_fmt_money(value.get('high'))} / 低 {_fmt_money(value.get('low'))} | "
        "多线趋势图见附图"
    )


def _format_high_low_snapshot(value: Any) -> str:
    if not isinstance(value, dict):
        return "高低点: N/A"
    return (
        "高低点: "
        f"20日高 {_fmt_money(value.get('high_20d'))} / 低 {_fmt_money(value.get('low_20d'))} | "
        f"60日高 {_fmt_money(value.get('high_60d'))} / 低 {_fmt_money(value.get('low_60d'))} | "
        f"260日高 {_fmt_money(value.get('high_260d'))} / 低 {_fmt_money(value.get('low_260d'))}"
    )


def _format_volume_snapshot(value: Any) -> str:
    if not isinstance(value, dict):
        return "量能: N/A"
    turnover_text = _fmt_big_money(value.get("latest_turnover"))
    if turnover_text == "N/A":
        turnover_text = _fmt_big_money(value.get("avg_turnover_20d"))
    return (
        "量能: "
        f"{value.get('state', '未知')} | "
        f"成交量 {_fmt_big_number(value.get('latest'))} / "
        f"20日均量 {_fmt_big_number(value.get('avg_20d'))} / "
        f"量比 {_fmt_num(value.get('ratio_20d'))} | "
        f"成交额 {turnover_text} | "
        f"{value.get('price_volume', '无明显量价信号')}"
    )


def _format_order_flow_snapshot(value: Any) -> str:
    if not isinstance(value, dict) or not value.get("available"):
        return "资金/大单: N/A"

    parts: list[str] = []
    capital = _dict_or_empty(value.get("capital"))
    if capital.get("available"):
        parts.append(
            f"资金{capital.get('direction') or ''} {_fmt_flow_amount(capital.get('net_total'))}"
            f"，大单 {_fmt_flow_amount(capital.get('net_large'))}"
        )

    capital_flow = _dict_or_empty(value.get("capital_flow"))
    if capital_flow.get("available"):
        parts.append(
            f"资金流曲线{capital_flow.get('trend') or ''}，"
            f"最新 {_fmt_flow_amount(capital_flow.get('latest_inflow'))}"
        )

    trades = _dict_or_empty(value.get("trades"))
    if trades.get("available"):
        largest = _dict_or_empty(trades.get("largest_trade"))
        largest_text = (
            f"，最大{largest.get('direction') or 'Neutral'} "
            f"{_fmt_big_money(largest.get('notional'))}@{_fmt_money(largest.get('price'))}"
            if largest
            else ""
        )
        parts.append(
            f"逐笔主动净额 {_fmt_big_money(trades.get('net_active_notional'))}{largest_text}"
        )

    depth = _dict_or_empty(value.get("depth"))
    if depth.get("available"):
        parts.append(
            f"盘口{depth.get('pressure') or '均衡'} "
            f"bid/ask {_fmt_big_number(depth.get('bid_volume'))}/"
            f"{_fmt_big_number(depth.get('ask_volume'))}，"
            f"spread {_fmt_money(depth.get('spread'))}"
        )

    trade_stats = _dict_or_empty(value.get("trade_stats"))
    if trade_stats.get("available"):
        parts.append(
            f"价格档净买 {_fmt_big_money(trade_stats.get('net_buy_amount'))}，"
            f"主动买占比 {_fmt_pct(trade_stats.get('buy_ratio_pct'))}"
        )

    short_trades = _dict_or_empty(value.get("short_trades"))
    if short_trades.get("available"):
        parts.append(f"做空成交占比 {_fmt_pct(short_trades.get('short_rate_pct'))}")

    return "资金/大单: " + " | ".join(parts[:6]) if parts else "资金/大单: N/A"


def _format_indicator_votes(value: Any) -> str:
    if not isinstance(value, dict):
        return "指标投票: N/A"
    items = value.get("items")
    parts: list[str] = []
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            label = item.get("label") or "指标"
            vote = _int_vote(item.get("vote"))
            vote_text = "N/A" if vote is None else f"{vote:+d}"
            parts.append(f"{label} {vote_text}")
    votes_text = " / ".join(parts) if parts else "N/A"
    total = _number(value.get("total"))
    total_text = "N/A" if total is None else f"{total:+.0f}"
    return f"指标投票: {value.get('signal') or 'N/A'} | 总分 {total_text} | {votes_text}"


def _format_candlestick(value: Any) -> str:
    if not isinstance(value, dict):
        return "K线形态: N/A"
    patterns = value.get("patterns")
    if not isinstance(patterns, list) or not patterns:
        return f"K线形态: {value.get('signal') or '中性'} | 近5日无强形态"
    parts: list[str] = []
    for pattern in patterns[:3]:
        if not isinstance(pattern, dict):
            continue
        score = _int_vote(pattern.get("score"))
        score_text = "" if score is None else f"({score:+d})"
        date = pattern.get("date") or ""
        parts.append(f"{date} {pattern.get('name') or '形态'}{score_text}".strip())
    return f"K线形态: {value.get('signal') or 'N/A'} | {'; '.join(parts)}"


def _format_turtle(value: Any) -> str:
    if not isinstance(value, dict):
        return "海龟突破: N/A"
    n_text = _fmt_money(value.get("n"))
    signals = value.get("signals")
    if isinstance(signals, list) and signals:
        signal_text = "; ".join(str(item) for item in signals[:3])
    else:
        signal_text = str(value.get("status") or "无海龟突破信号")
    return f"海龟突破: N值 {n_text} | {signal_text}"


def _format_smc(value: Any) -> str:
    if not isinstance(value, dict) or not value.get("available"):
        return "SMC结构: N/A"
    parts = [str(value.get("signal") or "结构中性")]
    bos = value.get("bos") if isinstance(value.get("bos"), dict) else None
    choch = value.get("choch") if isinstance(value.get("choch"), dict) else None
    fvg = value.get("fvg") if isinstance(value.get("fvg"), dict) else None
    order_block = value.get("order_block") if isinstance(value.get("order_block"), dict) else None
    liquidity = value.get("liquidity") if isinstance(value.get("liquidity"), dict) else {}
    if choch:
        parts.append(f"{choch.get('label')} @ {_fmt_money(choch.get('level'))}")
    elif bos:
        parts.append(f"{bos.get('label')} @ {_fmt_money(bos.get('level'))}")
    if fvg:
        filled = "已回补" if fvg.get("filled") else "未回补"
        parts.append(
            f"{fvg.get('label')} {_fmt_money(fvg.get('low'))}~{_fmt_money(fvg.get('high'))}"
            f" {filled}"
        )
    if order_block:
        parts.append(
            f"{order_block.get('label')} {_fmt_money(order_block.get('low'))}"
            f"~{_fmt_money(order_block.get('high'))}"
        )
    if isinstance(liquidity, dict):
        parts.append(
            f"流动性 高点 {_fmt_money(liquidity.get('buy_side'))} / "
            f"低点 {_fmt_money(liquidity.get('sell_side'))}"
        )
    return "SMC结构: " + " | ".join(parts[:5])


def _format_methodology(value: Any) -> str:
    if not isinstance(value, dict):
        return "方法参考: Longbridge Skill longbridge-technical"
    return (
        "方法参考: "
        f"{value.get('source') or 'Longbridge Skill'} "
        f"{value.get('skill') or 'longbridge-technical'} "
        "(七指标投票/K线形态/海龟ATR突破/SMC结构)"
    )


def _fmt_money(value: Any) -> str:
    number = _number(value)
    return f"${number:.2f}" if number is not None else "N/A"


def _fmt_big_money(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "N/A"
    sign = "-" if number < 0 else ""
    return f"{sign}${_fmt_big_number(abs(number))}"


def _fmt_flow_amount(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "N/A"
    sign = "+" if number > 0 else ""
    return f"{sign}{_fmt_big_number(number)}"


def _fmt_big_number(value: Any) -> str:
    number = _number(value)
    if number is None:
        return "N/A"
    absolute = abs(number)
    if absolute >= 1_000_000_000:
        return f"{number / 1_000_000_000:.2f}B"
    if absolute >= 1_000_000:
        return f"{number / 1_000_000:.2f}M"
    if absolute >= 1_000:
        return f"{number / 1_000:.2f}K"
    return f"{number:.0f}"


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


def _format_interpretation_verdict(value: Any) -> str:
    if not isinstance(value, dict):
        return "技术结论: N/A"
    verdict = str(value.get("verdict") or "").strip()
    return verdict or "技术结论: N/A"


def _format_interpretation_highlights(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    highlights = value.get("highlights")
    if not isinstance(highlights, list) or not highlights:
        return []
    lines = ["重点解读:"]
    for item in highlights[:5]:
        text = str(item or "").strip()
        if text:
            lines.append(f"- {text}")
    return lines if len(lines) > 1 else []


def _format_trend_snapshot(value: Any) -> str:
    if not isinstance(value, dict) or not value.get("available"):
        return "趋势: N/A"

    parts = [str(value.get("state") or "趋势未知")]
    slope = _number(value.get("slope_20d_pct"))
    ma20_gap = _number(value.get("distance_ma20_pct"))
    ma50_gap = _number(value.get("distance_ma50_pct"))
    ma200_gap = _number(value.get("distance_ma200_pct"))
    if slope is not None:
        parts.append(f"20日斜率 {_fmt_pct(slope, signed=True)}")
    if ma20_gap is not None:
        parts.append(f"距MA20 {_fmt_pct(ma20_gap, signed=True)}")
    if ma50_gap is not None:
        parts.append(f"距MA50 {_fmt_pct(ma50_gap, signed=True)}")
    if ma200_gap is not None:
        parts.append(f"距MA200 {_fmt_pct(ma200_gap, signed=True)}")
    if value.get("higher_high") and value.get("higher_low"):
        parts.append("高低点同步抬升")
    elif value.get("lower_high") and value.get("lower_low"):
        parts.append("高低点同步下移")

    return "趋势: " + " | ".join(parts[:6])


def _order_flow_note() -> str:
    return "未接入逐笔成交、Level 2 或大单资金流数据；大单/机构动向仅能从量价行为推断。"


def _data_notes(
    data: dict[str, Any],
    order_flow: dict[str, Any] | None = None,
) -> list[str]:
    notes: list[str] = []
    if isinstance(order_flow, dict) and order_flow.get("available"):
        notes.append(
            "已接入 Longbridge 资金流、逐笔成交、盘口和做空成交；机构身份仍需持仓披露或公告验证。"
        )
    else:
        notes.append(_order_flow_note())
    return notes


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _dt(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _draw_line(
    pixels: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int],
    thickness: int,
) -> None:
    steps = max(abs(x1 - x0), abs(y1 - y0), 1)
    radius = max(thickness // 2, 0)
    for step in range(steps + 1):
        x = round(x0 + (x1 - x0) * step / steps)
        y = round(y0 + (y1 - y0) * step / steps)
        _draw_circle(pixels, width, height, x, y, radius, color)


def _draw_circle(
    pixels: bytearray,
    width: int,
    height: int,
    cx: int,
    cy: int,
    radius: int,
    color: tuple[int, int, int],
) -> None:
    radius = max(radius, 0)
    for y in range(cy - radius, cy + radius + 1):
        for x in range(cx - radius, cx + radius + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= radius**2:
                _set_pixel(pixels, width, height, x, y, color)


def _set_pixel(
    pixels: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    color: tuple[int, int, int],
) -> None:
    if x < 0 or y < 0 or x >= width or y >= height:
        return
    offset = (y * width + x) * 3
    pixels[offset : offset + 3] = bytes(color)


def _hex_color(value: str) -> tuple[int, int, int]:
    text = value.strip().lstrip("#")
    if len(text) != 6:
        return (100, 116, 139)
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        return (100, 116, 139)


def _color_name(value: str) -> str:
    return {
        "#ef4444": "红",
        "#2563eb": "蓝",
        "#16a34a": "绿",
        "#f97316": "橙",
        "#7c3aed": "紫",
        "#64748b": "灰",
    }.get(value.lower(), value or "线")


def _encode_png_rgb(width: int, height: int, pixels: bytearray) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    stride = width * 3
    raw = b"".join(
        b"\x00" + bytes(pixels[row * stride : (row + 1) * stride]) for row in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, level=6))
        + chunk(b"IEND", b"")
    )


__all__ = [
    "add_technical_watch",
    "build_technical_analysis_payload",
    "format_technical_watch_add_result",
    "format_technical_watch_list",
    "format_technical_watch_report",
    "get_technical_watch_list_payload",
    "get_technical_watch_report_payload",
    "platform_for_adapter",
    "render_technical_watch_chart_png",
    "remove_technical_watch",
    "run_technical_watch_analysis_cycle",
    "send_technical_watch_charts",
    "send_technical_watch_report",
]
