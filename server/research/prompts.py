"""Centralized prompt builders and Agent tool access."""

from __future__ import annotations

from server.capabilities.registry import (
    agent_allowed_tools as registry_agent_allowed_tools,
)
from server.capabilities.registry import (
    format_agent_tool_catalog,
    is_capability_enabled,
)
from server.db.models import ConversationMessage, ResearchSession, SocialPost
from server.events.types import compact_event_context
from server.research.market_skills import market_skill_prompt_context
from server.research.workflow import (
    ResearchRequest,
    agent_research_workflow_contract,
    compile_research_prompt,
    research_output_contract,
)
from server.social.events import event_from_social_post


def agent_allowed_tools() -> list[str]:
    return registry_agent_allowed_tools()


def agent_system_prompt(allowed_tools: list[str]) -> str:
    return (
        "你是 Reveal 美股交易助手的研究代理。\n\n"
        "你可以使用已授权的 Reveal MCP 工具和 built-in web tools。"
        "先基于用户意图制定 plan，再选择真实工具执行；不要用关键词猜测任务类型。\n\n"
        f"{format_agent_tool_catalog(allowed_tools=allowed_tools)}\n\n"
        "工作原则:\n"
        f"{_agent_system_rules()}"
    )


def deep_prompt(post: SocialPost, focus: str) -> str:
    context = post_context(post)
    return compile_research_prompt(
        ResearchRequest(
            mode="social_event",
            user_query="围绕这条 Twitter/X 或 Reddit 更新做深度研究。",
            focus=focus or "背景、可信度、潜在影响、反方观点、后续观察点",
            source_context=context,
            known_tickers=[str(value) for value in (post.mentioned_tickers or [])],
        ),
        f"""请围绕下面这条 Twitter/X 或 Reddit 更新做深度研究。

原始更新:
{context}

研究重点:
{focus or "背景、可信度、潜在影响、反方观点、后续观察点"}""",
    )


def ask_prompt(post: SocialPost, question: str) -> str:
    context = post_context(post)
    return compile_research_prompt(
        ResearchRequest(
            mode="followup",
            user_query=question,
            source_context=context,
            known_tickers=[str(value) for value in (post.mentioned_tickers or [])],
        ),
        f"""请基于下面这条 Twitter/X 或 Reddit 更新回答用户问题。

原始更新:
{context}

用户问题:
{question}""",
    )


def topic_prompt(post: SocialPost, message: str) -> str:
    context = post_context(post)
    return compile_research_prompt(
        ResearchRequest(
            mode="followup",
            user_query=message,
            source_context=context,
            known_tickers=[str(value) for value in (post.mentioned_tickers or [])],
        ),
        f"""当前对话绑定下面这条 Twitter/X 或 Reddit 更新。请回答用户的新问题。
保持多轮研究上下文，不要把回答降级成简单摘要。

原始更新:
{context}

用户消息:
{message}""",
    )


def freeform_prompt(query: str, focus: str) -> str:
    return compile_research_prompt(
        ResearchRequest(
            mode="freeform",
            user_query=query,
            focus=focus or "综合分析",
        ),
        f"""用户有一个问题需要你帮忙研究。

用户问题:
{query}

研究重点:
{focus or "综合分析"}""",
    )


def ticker_prompt(ticker: str, focus: str) -> str:
    normalized = ticker.upper().strip().lstrip("$")
    return compile_research_prompt(
        ResearchRequest(
            mode="ticker",
            user_query=f"深度研究 {normalized}",
            focus=focus or "综合分析: 技术面、基本面、催化剂、风险",
            ticker=normalized,
            known_tickers=[normalized],
        ),
        f"""请对 {normalized} 做深度研究。

研究重点:
{focus or "综合分析: 技术面、基本面、催化剂、风险"}""",
    )


def freeform_followup_prompt(topic: ResearchSession, message: str) -> str:
    label = "Agent 会话" if topic.source_type == "agent" else "自由研究线程"
    session_context = f"研究主题: {topic.topic or topic.source_query or ''}"
    return compile_research_prompt(
        ResearchRequest(
            mode="followup",
            user_query=message,
            session_context=session_context,
            known_tickers=[str(value) for value in (topic.mentioned_tickers or [])],
        ),
        f"""当前对话是一个{label}。

{session_context}

保持多轮研究上下文，不要把回答降级成简单摘要。

用户消息:
{message}""",
    )


def agent_message_prompt(topic: ResearchSession, message: str, platform: str = "auto") -> str:
    operation_guidance = _agent_message_operation_guidance()
    chat_guidance = _agent_message_chat_guidance()
    return f"""用户正在 Reveal 的 IM Agent 会话里发送自然语言请求。

当前启用的 Reveal 能力以 MCP tools 暴露给你。
请根据用户意图选择真实工具执行，而不是输出工具调用文本。
未出现在当前工具目录或当前提示里的功能视为不存在；不要向用户建议、描述或伪造这些功能。

原则:
{operation_guidance}
2. 如果用户要研究、解释、比较、验证事实或需要最新外部证据，
结合 Reveal MCP 工具和 WebSearch/WebFetch。
3. 如果意图不明确，向用户追问一个具体澄清问题。
4. 最终只返回用户可读的中文结果，不要输出伪 function_calls/XML/JSON 工具调用文本。
5. 研究/解释/比较类输出遵循下面的简洁研究结构；简单工具操作只返回操作结果。

研究类 workflow:
{agent_research_workflow_contract()}

输出要求:
{research_output_contract()}

会话主题: {topic.topic or topic.source_query or ""}

当前会话上下文:
chat_id: {topic.chat_id}
platform: {platform}
{chat_guidance}

用户消息:
{message}
"""


def _agent_system_rules() -> str:
    rules = [
        "简单状态/列表/添加/取消类任务，直接调用对应 Reveal MCP 工具，不要做泛化研究。",
        "研究类任务先 plan，再用内部工具获取精确数据，并用 WebSearch/WebFetch 补充最新信息。",
        "结合已启用的用户持仓和关注标的工具给出个性化影响判断。",
        "区分事实、推断和不确定性；不要把观点当事实。",
        "输出中文，末尾列出真实使用过的来源 URL；没有来源则说明未使用外部来源。",
        "不要读取本地文件、运行命令或修改文件。",
    ]
    if is_capability_enabled("portfolio.holding_marker"):
        rules.append(
            "用户明确说持有某 ticker 但不想记录数量/成本、只为后续消息提醒时，"
            "才可调用持仓关注标记工具；它不代表真实交易。"
        )
    rules.extend(
        [
            "必须通过真实工具调用获取数据；不要在正文中输出 JSON 形式的 tool/arguments 伪调用。",
            "你正在处理当前请求；除非用户询问命令用法，不要建议用户改用 /research、/topic "
            "或其他命令来完成同一个问题。",
            "研究/解释类输出默认先给结论、证据、技术面、证伪条件和下一步；"
            "不要写冗长背景报告，除非用户明确要求深度展开。",
        ]
    )
    if is_capability_enabled("stock.verified_snapshot"):
        rules.append(
            "涉及 ticker 的研究优先调用 verified_market_snapshot，作为行情、技术面、"
            "近期新闻、历史研究和持仓命中的确定性证据包。"
        )
    else:
        rules.append(
            "涉及 ticker 的研究只能使用当前启用的行情、新闻、历史研究或网页证据工具；"
            "不要声称使用未启用的证据包。"
        )
    rules.append(
        "最终答案末尾追加一行机器可读元数据，格式必须是 "
        'REVEAL_METADATA: {"mentioned_tickers":["NVDA"],"confidence":"high"}。'
        "mentioned_tickers 只放你在工具结果或证据中确认相关的 ticker；如果没有则为空数组。"
    )
    return "\n".join(f"{index}. {rule}" for index, rule in enumerate(rules, start=1))


def _agent_message_operation_guidance() -> str:
    operations = [
        "1. 如果用户要执行系统操作，只能调用当前启用的 Reveal MCP 工具；未启用的功能视为不存在。"
    ]
    if is_capability_enabled("system.status"):
        operations.append("- 系统状态: system_status。")
    if is_capability_enabled("stock.quote"):
        operations.append("- 股票实时报价: stock_quote。")
    if is_capability_enabled("stock.technical"):
        operations.append("- 股票技术指标: technical_analysis。")
    if is_capability_enabled("stock.news"):
        operations.append("- 股票新闻: stock_news。")
    if is_capability_enabled("stock.score"):
        operations.append("- 股票多因子评分: stock_score。")
    if is_capability_enabled("stock.watch"):
        operations.append("- 股票观察列表: stock_watch_list、stock_watch_add、stock_watch_remove。")
    if is_capability_enabled("stock.technical_watch"):
        operations.append(
            "- 盘后技术分析关注列表: technical_watch_list、technical_watch_add、"
            "technical_watch_remove、technical_watch_report；需要原始行情证据时用 "
            "longbridge_query。"
        )
    if is_capability_enabled("portfolio.view"):
        operations.append("- 当前持仓: portfolio。")
    if is_capability_enabled("portfolio.holding_marker"):
        operations.append("- 持仓关注标记: portfolio_holding_add、portfolio_holding_remove。")
    if is_capability_enabled("market.movers"):
        operations.append(
            "- Longbridge 市场异动: market_movers_status、market_movers_check、"
            "market_movers_recent。"
        )
    if is_capability_enabled("twitter.watch"):
        operations.append(
            "- Twitter 关注列表: twitter_watch_list、twitter_watch_add、twitter_watch_remove。"
        )
    if is_capability_enabled("twitter.digest"):
        operations.append("- Twitter 最新内容/本地搜索: twitter_latest、twitter_search。")
    if is_capability_enabled("reddit.watch"):
        operations.append(
            "- Reddit subreddit 监控、最新帖子和本地搜索: reddit_watch_list、reddit_watch_add、"
            "reddit_watch_remove、reddit_latest、reddit_search。"
        )
    if is_capability_enabled("journal.view"):
        operations.append("- 交易日记和盈亏汇总: trading_journal、pnl_summary。")
    if is_capability_enabled("alert.manage"):
        operations.append("- 告警状态: alert_status。")
    if is_capability_enabled("task.schedule"):
        operations.append(
            "- 未来定时任务: scheduled_task_create、scheduled_task_list、scheduled_task_cancel。"
        )
        operations.append(
            "  如果用户说“2小时后”、“今晚7点”、“明天早上”等未来时间后再推送/提醒/查询，"
            "调用 scheduled_task_create，而不是现在直接完成任务。"
        )
    if is_capability_enabled("briefing.daily"):
        operations.append("- 每日市场简报: daily_briefing。")
    if is_capability_enabled("briefing.opportunity"):
        operations.append("- 机会简报: opportunity_brief。")
    return "\n".join(operations)


def _agent_message_chat_guidance() -> str:
    lines: list[str] = []
    if is_capability_enabled("stock.watch"):
        lines.append(
            "如果调用 stock_watch_add、stock_watch_remove 或 stock_watch_list，必须使用上面的 "
            "chat_id；添加/移除时也要传 platform。这样后续价格异动 alert 才能发回当前会话。"
        )
    if is_capability_enabled("stock.technical_watch"):
        lines.append(
            "如果用户要添加、移除或查看“关注股票/技术分析关注列表”，调用 "
            "technical_watch_add、technical_watch_remove 或 technical_watch_list。"
            "添加/移除必须使用上面的 chat_id，并传 platform；这样盘后技术分析报告才会发回当前会话。"
        )
        lines.append(
            "如果用户要现在看关注股票的技术面，调用 technical_watch_report；"
            "报告使用 OHLCV 生成均线、MACD、RSI、KDJ、布林带、ADX、OBV、K线形态、"
            "海龟突破、支撑/阻力、Longbridge 资金/逐笔/盘口/做空线索和盘中公司新闻；"
            "技术分析 K 线必须来自 Longbridge；Longbridge K 线不可用时直接报错，不用 "
            "Nasdaq/yfinance 代替。新闻可来自 Longbridge 和 Finnhub。"
        )
        lines.append(
            "如果需要补充原始 Longbridge 数据，调用 longbridge_query；参数是 Longbridge "
            "Terminal 的只读命令片段，例如 `kline RKLB.US --period day --count 100`、"
            "`intraday RKLB.US --session all`、`capital RKLB.US --flow` 或 "
            "`news RKLB.US --count 20`。不要调用 Nasdaq/yfinance 获取技术分析 K 线。"
        )
    if is_capability_enabled("portfolio.holding_marker"):
        lines.append(
            "如果用户说“我持有/有仓位/后续关注某股票”但没有给价格数量，调用 "
            "portfolio_holding_add；这个工具只用于后续消息个性化提醒，不表示真实买入/卖出。"
        )
        lines.append("如果用户说不再持有或取消这个持仓关注标记，调用 portfolio_holding_remove。")
    if is_capability_enabled("reddit.watch"):
        lines.append(
            "如果用户说“监控 r/stocks / 添加 subreddit / Reddit 关注列表”，调用 "
            "reddit_watch_add、reddit_watch_remove 或 reddit_watch_list。"
            "Reddit 后台只推送 market/stock 强相关内容。"
        )
    if is_capability_enabled("task.schedule"):
        lines.append(
            "如果调用 scheduled_task_create、scheduled_task_list 或 scheduled_task_cancel，"
            "也必须使用上面的 chat_id；创建任务时传 platform，并把用户原始时间短语放入 "
            "run_at_text。"
        )
    return "\n".join(lines) or "当前没有额外的会话参数约束。"


def resume_rebuild_prompt(
    post: SocialPost,
    history: list[ConversationMessage],
    prompt: str,
) -> str:
    history_text = conversation_history_text(history)
    return f"""上一个 Agent 会话无法恢复。
请基于 Reveal 保存的上下文继续研究，并开启新的 Agent 会话。

原始更新:
{post_context(post)}

已保存的历史对话:
{history_text}

当前任务:
{prompt}

输出要求:
{research_output_contract()}
"""


def resume_rebuild_freeform_prompt(
    research_session: ResearchSession,
    history: list[ConversationMessage],
    prompt: str,
) -> str:
    history_text = conversation_history_text(history)
    return f"""上一个 Agent 会话无法恢复。
请基于 Reveal 保存的上下文继续研究，并开启新的 Agent 会话。

研究主题: {research_session.topic or research_session.source_query or ""}

已保存的历史对话:
{history_text}

当前任务:
{prompt}

输出要求:
{research_output_contract()}
"""


def conversation_history_text(history: list[ConversationMessage]) -> str:
    history_text = "\n".join(f"{message.role}: {message.content}" for message in history)
    return history_text or "（无历史对话）"


def post_context(post: SocialPost) -> str:
    event = event_from_social_post(post)
    lines = [
        f"post_id: {post.id}",
        f"source: {event.source}",
        f"author: @{post.username}",
        f"event_id: {post.tweet_id}",
    ]
    if post.tweet_url:
        lines.append(f"url: {post.tweet_url}")
    labels = []
    if post.is_quote:
        labels.append("quote")
    if post.is_repost:
        labels.append("repost")
    if post.is_reply:
        labels.append("reply")
    if labels:
        lines.append("type: " + ", ".join(labels))
    lines.extend(["content:", post.content or "（无正文）"])
    if post.links:
        lines.append("links: " + ", ".join(str(link) for link in post.links[:8]))
    if post.media:
        lines.append("media: " + ", ".join(str(item.get("url")) for item in post.media[:4]))
    if post.referenced_tweets:
        lines.append("referenced:")
        for ref in post.referenced_tweets[:3]:
            lines.append(f"- {ref.get('type')}: {ref.get('url')} {ref.get('text', '')}")
    lines.extend(["", "canonical_event:", compact_event_context(event)])
    if skill_context := market_skill_prompt_context(event):
        lines.extend(["", skill_context])
    return "\n".join(lines)
