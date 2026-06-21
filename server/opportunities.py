"""Opportunity-oriented hourly brief from social, mover, and technical context."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_, select

from config.settings import get_settings
from server.db.engine import get_session_factory
from server.db.models import MarketMoverEvent, SocialPost
from server.db.time import assume_utc, utc_now_naive
from server.social.relevance import group_similar_social_posts, is_relevant_social_post

OpportunityAction = Literal[
    "review_now",
    "track",
    "research",
    "watch",
    "suppress",
]
OpportunityDirection = Literal[
    "long_candidate",
    "short_candidate",
    "exit_risk",
    "watch",
]
OpportunityHorizon = Literal["intraday", "days", "weeks"]
Confidence = Literal["high", "medium", "low"]


class TechnicalContext(BaseModel):
    ticker: str
    trend: str = "unknown"
    summary: str = "技术面数据暂不可用"
    volume: str = ""
    price: float | None = None
    change_pct: float | None = None


class OpportunityCandidate(BaseModel):
    title: str
    action: OpportunityAction = "watch"
    direction: OpportunityDirection = "watch"
    confidence: Confidence = "low"
    horizon: OpportunityHorizon = "days"
    tickers: list[str] = Field(default_factory=list)
    topics: list[str] = Field(default_factory=list)
    fact: str = ""
    why_it_matters: str = ""
    next_action: str = ""
    confirmation: list[str] = Field(default_factory=list)
    invalidation: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)
    technical: list[TechnicalContext] = Field(default_factory=list)
    realtime_alerted: bool = False
    score: float = 0.0


class OpportunityBrief(BaseModel):
    generated_at: str
    lookback_minutes: int
    input_counts: dict[str, int]
    candidates: list[OpportunityCandidate]


async def generate_hourly_opportunity_brief(
    lookback_minutes: int | None = None,
    max_candidates: int | None = None,
) -> str:
    """Generate an opportunity board for human review, not a direct trade instruction."""

    brief = await build_hourly_opportunity_brief(
        lookback_minutes=lookback_minutes,
        max_candidates=max_candidates,
    )
    return format_opportunity_brief(brief)


async def build_hourly_opportunity_brief(
    lookback_minutes: int | None = None,
    max_candidates: int | None = None,
) -> OpportunityBrief:
    settings = get_settings()
    lookback = (
        settings.opportunity_brief_lookback_minutes
        if lookback_minutes is None
        else lookback_minutes
    )
    limit = settings.opportunity_brief_max_candidates if max_candidates is None else max_candidates
    since = utc_now_naive() - timedelta(minutes=lookback)
    social_posts = await _recent_social_posts(since)
    market_movers = await _recent_market_movers(since)
    candidates = [
        *_social_opportunity_candidates(group_similar_social_posts(social_posts)),
        *_market_mover_opportunity_candidates(market_movers),
    ]
    candidates = sorted(candidates, key=lambda item: item.score, reverse=True)
    if limit > 0:
        candidates = candidates[:limit]
    technical = await _technical_context_by_ticker(_candidate_tickers(candidates))
    for candidate in candidates:
        candidate.technical = [
            technical[ticker] for ticker in candidate.tickers if ticker in technical
        ][:2]
        _adjust_candidate_with_technical(candidate)

    return OpportunityBrief(
        generated_at=_format_local_time(utc_now_naive()),
        lookback_minutes=lookback,
        input_counts={"social": len(social_posts), "market_movers": len(market_movers)},
        candidates=sorted(candidates, key=lambda item: item.score, reverse=True),
    )


def format_opportunity_brief(brief: OpportunityBrief) -> str:
    lines = [
        f"*Reveal · 每小时事件简报 — {brief.generated_at}*",
        f"回看 {brief.lookback_minutes} 分钟 · "
        f"社交 {brief.input_counts.get('social', 0)} 条 · "
        f"异动 {brief.input_counts.get('market_movers', 0)} 条",
        "",
    ]
    if not brief.candidates:
        lines.extend(
            [
                "*事件*",
                "- 本小时没有 market/trading relevant 聚合事件。继续观察，不硬凑机会。",
            ]
        )
        return "\n".join(lines).strip()

    indexed = list(enumerate(brief.candidates, start=1))
    realtime = [(index, item) for index, item in indexed if item.realtime_alerted]
    expanded = [
        (index, item)
        for index, item in indexed
        if not item.realtime_alerted and _should_expand_candidate(item)
    ]
    low_confidence = [
        (index, item)
        for index, item in indexed
        if not item.realtime_alerted and not _should_expand_candidate(item)
    ]

    if realtime:
        lines.append("*已实时提醒*")
        for index, candidate in realtime:
            lines.append(_candidate_title_line(index, candidate, compact=True))
        lines.append("")

    if expanded:
        lines.append("*重点事件*")
        for index, candidate in expanded:
            _append_expanded_candidate(lines, index, candidate)
        lines.append("")

    if low_confidence:
        limit = get_settings().opportunity_brief_low_confidence_limit
        visible = low_confidence[:limit]
        lines.append("*低置信 / 待观察*")
        for index, candidate in visible:
            lines.append(_candidate_title_line(index, candidate, compact=True))
        hidden = len(low_confidence) - len(visible)
        if hidden > 0:
            lines.append(f"- 还有 {hidden} 条低置信事件已入库，本小时不展开。")
    lines.extend(
        [
            "",
            "*使用方式*",
            "- 这不是买卖指令；它是人工审核用的事件简报。",
            "- 可回复“深挖 2 / 展开 6 / 有用 2 / 太吵 3 / 误判 4”继续处理。",
        ]
    )
    return "\n".join(lines).strip()


def _should_expand_candidate(candidate: OpportunityCandidate) -> bool:
    return candidate.confidence in {"high", "medium"}


def _candidate_title_line(
    index: int,
    candidate: OpportunityCandidate,
    *,
    compact: bool = False,
) -> str:
    tickers = f" [{', '.join(candidate.tickers[:4])}]" if candidate.tickers else ""
    topics = f" · {' · '.join(candidate.topics[:3])}" if candidate.topics else ""
    prefix = f"{index}. {_confidence_label(candidate.confidence)}{tickers}: "
    suffix = " · 已实时提醒" if candidate.realtime_alerted else topics
    limit = 92 if compact else 72
    return f"{prefix}{_compact(candidate.title, limit)}{suffix}"


def _append_expanded_candidate(
    lines: list[str],
    index: int,
    candidate: OpportunityCandidate,
) -> None:
    lines.append(_candidate_title_line(index, candidate))
    if candidate.fact:
        lines.append(f"   事实: {_compact(candidate.fact, 180)}")
    if candidate.technical:
        tech = "；".join(_compact(item.summary, 80) for item in candidate.technical[:2])
        lines.append(f"   技术面: {tech}")
    if candidate.why_it_matters:
        lines.append(f"   影响: {_compact(candidate.why_it_matters, 160)}")
    lines.append(
        f"   判断: {candidate.direction} / {candidate.action} · "
        f"窗口 {candidate.horizon} · {_compact(candidate.next_action, 120)}"
    )
    if candidate.confirmation:
        lines.append("   确认: " + "；".join(candidate.confirmation[:3]))
    if candidate.invalidation:
        lines.append("   证伪: " + "；".join(candidate.invalidation[:2]))
    if candidate.sources:
        lines.append("   来源: " + " · ".join(candidate.sources[:6]))


def _confidence_label(confidence: Confidence) -> str:
    return {
        "high": "高置信",
        "medium": "观察",
        "low": "低置信",
    }[confidence]


async def _recent_social_posts(since) -> list[SocialPost]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        result = await session.execute(
            select(SocialPost)
            .where(
                SocialPost.posted_at >= since,
            )
            .order_by(desc(SocialPost.posted_at))
            .limit(200)
        )
        posts = list(result.scalars().all())
    return [post for post in posts if is_relevant_social_post(post)]


async def _recent_market_movers(since) -> list[MarketMoverEvent]:
    session_factory = get_session_factory()
    async with session_factory() as session:
        result = await session.execute(
            select(MarketMoverEvent)
            .where(
                or_(
                    MarketMoverEvent.event_time >= since,
                    MarketMoverEvent.first_seen_at >= since,
                )
            )
            .order_by(desc(MarketMoverEvent.event_time), desc(MarketMoverEvent.first_seen_at))
            .limit(50)
        )
        return list(result.scalars().all())


def _social_opportunity_candidates(groups: list[list[SocialPost]]) -> list[OpportunityCandidate]:
    candidates: list[OpportunityCandidate] = []
    for group in groups:
        ordered = sorted(group, key=lambda item: item.posted_at, reverse=True)
        tickers = _common_values((post.mentioned_tickers for post in ordered), limit=6)
        topics = _common_values((post.topics for post in ordered), limit=5)
        title = _social_candidate_title(ordered, topics)
        fact = _social_candidate_fact(ordered)
        confidence = _social_confidence(ordered)
        direction = _social_direction(ordered)
        action = _candidate_action(confidence, bool(tickers))
        why = _social_why_it_matters(ordered, tickers, topics)
        candidates.append(
            OpportunityCandidate(
                title=title,
                action=action,
                direction=direction,
                confidence=confidence,
                horizon="intraday" if any(post.urgency == "high" for post in ordered) else "days",
                tickers=tickers,
                topics=topics,
                fact=fact,
                why_it_matters=why,
                next_action=_next_action(action, tickers),
                confirmation=_confirmation_steps(tickers),
                invalidation=_invalidation_steps(tickers),
                sources=_social_sources(ordered),
                source_urls=[post.tweet_url for post in ordered if post.tweet_url][:4],
                realtime_alerted=any(post.is_pushed for post in ordered),
                score=_social_score(ordered, tickers),
            )
        )
    return candidates


def _market_mover_opportunity_candidates(
    rows: list[MarketMoverEvent],
) -> list[OpportunityCandidate]:
    candidates: list[OpportunityCandidate] = []
    for row in rows:
        ticker = row.ticker.upper().strip()
        title = row.detail or f"{ticker} {row.event_type}"
        direction: OpportunityDirection = (
            "long_candidate"
            if row.direction == "bullish"
            else "short_candidate"
            if row.direction == "bearish"
            else "watch"
        )
        candidates.append(
            OpportunityCandidate(
                title=title,
                action="track",
                direction=direction,
                confidence="medium" if row.detail else "low",
                horizon="intraday",
                tickers=[ticker] if ticker else [],
                topics=["Longbridge异动", row.event_type],
                fact=f"{ticker} {row.change_text or ''}，原因: {row.event_type}".strip(),
                why_it_matters="价格/成交量异动可能是新闻催化或资金流变化的前置信号。",
                next_action="进入观察，等待新闻确认、放量延续或关键价位突破。",
                confirmation=_confirmation_steps([ticker]),
                invalidation=_invalidation_steps([ticker]),
                sources=["Longbridge top movers"],
                source_urls=_market_mover_urls(row),
                realtime_alerted=bool(row.pushed_at),
                score=2.5 if row.detail else 1.5,
            )
        )
    return candidates


async def _technical_context_by_ticker(tickers: list[str]) -> dict[str, TechnicalContext]:
    contexts: dict[str, TechnicalContext] = {}
    for ticker in tickers[:8]:
        try:
            from server.capabilities.market import get_technical_analysis_payload

            payload = await get_technical_analysis_payload(ticker)
        except Exception:
            logger.exception("Opportunity brief technical context failed for {}", ticker)
            payload = None
        contexts[ticker] = _technical_context_from_payload(ticker, payload)
    return contexts


def _technical_context_from_payload(
    ticker: str,
    payload: dict[str, Any] | None,
) -> TechnicalContext:
    if not payload:
        return TechnicalContext(ticker=ticker)
    price = _as_float(payload.get("price"))
    change_pct = _as_float(payload.get("change_pct"))
    sma20 = _as_float(payload.get("sma_20"))
    sma50 = _as_float(payload.get("sma_50"))
    sma200 = _as_float(payload.get("sma_200"))
    rsi = _as_float(payload.get("rsi_14"))
    volume_ratio = _as_float(payload.get("volume_ratio"))
    high_52w = _as_float(payload.get("high_52w"))

    trend = "neutral"
    reasons: list[str] = []
    if price and sma20 and sma50 and price > sma20 > sma50:
        trend = "bullish"
        reasons.append("价格站上SMA20/SMA50")
    elif price and sma20 and price < sma20:
        trend = "weak"
        reasons.append("价格低于SMA20")
    if rsi:
        if 50 <= rsi <= 70:
            reasons.append(f"RSI {rsi:.0f} 偏强")
        elif rsi > 75:
            reasons.append(f"RSI {rsi:.0f} 偏热")
        elif rsi < 40:
            reasons.append(f"RSI {rsi:.0f} 偏弱")
    if volume_ratio and volume_ratio >= 1.5:
        reasons.append(f"量比 {volume_ratio:.1f}x")
    if price and sma200 and price > sma200:
        reasons.append("站上SMA200")
    if price and high_52w and high_52w > 0 and price >= high_52w * 0.95:
        reasons.append("接近52周高位")
    summary = f"{ticker}: " + ("，".join(reasons) if reasons else "技术面中性/数据有限")
    return TechnicalContext(
        ticker=ticker,
        trend=trend,
        summary=summary,
        volume=f"{volume_ratio:.1f}x" if volume_ratio else "",
        price=price,
        change_pct=change_pct,
    )


def _adjust_candidate_with_technical(candidate: OpportunityCandidate) -> None:
    if not candidate.technical:
        return
    bullish = any(item.trend == "bullish" for item in candidate.technical)
    weak = any(item.trend == "weak" for item in candidate.technical)
    volume = any(
        (item.volume or "").endswith("x") and _volume_value(item.volume) >= 1.5
        for item in candidate.technical
    )
    if bullish and candidate.direction == "watch":
        candidate.direction = "long_candidate"
    if weak and candidate.direction == "long_candidate" and candidate.confidence == "high":
        candidate.confidence = "medium"
    if volume:
        candidate.confirmation.insert(0, "技术面放量延续")
        candidate.score += 0.4
    if bullish:
        candidate.score += 0.3


def _candidate_tickers(candidates: list[OpportunityCandidate]) -> list[str]:
    tickers: list[str] = []
    for candidate in candidates:
        for ticker in candidate.tickers:
            normalized = ticker.upper().strip()
            if normalized and normalized not in tickers:
                tickers.append(normalized)
    return tickers


def _social_candidate_title(posts: list[SocialPost], topics: list[str]) -> str:
    raw_json = posts[0].raw_json
    raw = raw_json if isinstance(raw_json, dict) else {}
    analysis = _nested_dict(raw, "reveal_analysis")
    canonical = _nested_dict(analysis, "canonical_event")
    if title := str(canonical.get("title") or "").strip():
        return title
    if topics:
        return " · ".join(topics[:3])
    return _compact(posts[0].summary or posts[0].attention_reason or posts[0].content, 72)


def _social_candidate_fact(posts: list[SocialPost]) -> str:
    facts = _unique_texts([post.summary or post.content for post in posts], limit=3)
    return "；".join(_compact(fact, 120) for fact in facts)


def _social_why_it_matters(posts: list[SocialPost], tickers: list[str], topics: list[str]) -> str:
    for post in posts:
        if post.attention_reason:
            return post.attention_reason
    targets = ", ".join(tickers[:4]) or " · ".join(topics[:3]) or "相关资产"
    return f"可能影响 {targets} 的预期、风险偏好或后续资金流。"


def _social_confidence(posts: list[SocialPost]) -> Confidence:
    if any(post.is_noteworthy or post.urgency == "high" for post in posts):
        return "high"
    if any(post.urgency == "medium" for post in posts) or len(posts) > 1:
        return "medium"
    return "low"


def _social_direction(posts: list[SocialPost]) -> OpportunityDirection:
    sentiments = {str(post.sentiment or "").lower() for post in posts}
    if "bearish" in sentiments:
        return "exit_risk" if any(post.is_noteworthy for post in posts) else "short_candidate"
    if "bullish" in sentiments:
        return "long_candidate"
    return "watch"


def _candidate_action(confidence: Confidence, has_tickers: bool) -> OpportunityAction:
    if confidence == "high" and has_tickers:
        return "review_now"
    if confidence in {"high", "medium"}:
        return "track"
    return "research"


def _next_action(action: OpportunityAction, tickers: list[str]) -> str:
    if action == "review_now":
        return "人工优先检查，必要时启动 Research Agent 做确认/反证。"
    if action == "track":
        return "加入候选观察，等待价格/成交量或官方来源确认。"
    if tickers:
        return "先做轻量研究，确认是否存在明确催化和技术配合。"
    return "先确认是否能映射到具体标的或行业链条。"


def _confirmation_steps(tickers: list[str]) -> list[str]:
    if tickers:
        return ["官方/高可信来源确认", "价格突破或盘中强于大盘", "成交量放大"]
    return ["出现可交易标的映射", "高可信来源确认"]


def _invalidation_steps(tickers: list[str]) -> list[str]:
    if tickers:
        return ["相关标的回落至催化前价格下方", "官方否认或竞品获得合同/订单"]
    return ["无法确认事实来源", "无法映射到具体资产"]


def _social_sources(posts: list[SocialPost]) -> list[str]:
    return list(dict.fromkeys(_source_label(post.username) for post in posts if post.username))[:6]


def _source_label(username: str) -> str:
    return username if username.startswith("r/") else f"@{username}"


def _social_score(posts: list[SocialPost], tickers: list[str]) -> float:
    score = 1.0
    if tickers:
        score += 0.8
    if len(posts) > 1:
        score += min(1.0, len(posts) * 0.25)
    if any(post.is_noteworthy for post in posts):
        score += 1.0
    if any(post.urgency == "high" for post in posts):
        score += 0.8
    elif any(post.urgency == "medium" for post in posts):
        score += 0.4
    return score


def _market_mover_urls(row: MarketMoverEvent) -> list[str]:
    raw_json = row.raw_json
    raw = raw_json if isinstance(raw_json, dict) else {}
    post = _nested_dict(raw, "post")
    urls = [str(post.get(key) or "") for key in ("web_url", "source_url", "detail_url")]
    return [url for url in urls if url][:2]


def _nested_dict(value: dict[str, Any], key: str) -> dict[str, Any]:
    nested = value.get(key)
    return nested if isinstance(nested, dict) else {}


def _common_values(values: Any, limit: int) -> list[str]:
    seen: list[str] = []
    for collection in values:
        for item in collection or []:
            text = str(item).strip()
            normalized = text.upper() if len(text) <= 6 else text
            if normalized and normalized not in seen:
                seen.append(normalized)
            if len(seen) >= limit:
                return seen
    return seen


def _unique_texts(values: list[str | None], limit: int) -> list[str]:
    seen: list[str] = []
    for value in values:
        clean = " ".join((value or "").split())
        if clean and clean not in seen:
            seen.append(clean)
        if len(seen) >= limit:
            break
    return seen


def _format_local_time(value) -> str:
    tz = ZoneInfo(get_settings().twitter_digest_timezone)
    return assume_utc(value).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _compact(text: str | None, limit: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "..."


def _as_float(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _volume_value(value: str) -> float:
    try:
        return float(value.rstrip("x"))
    except ValueError:
        return 0.0
