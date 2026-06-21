"""Research workflow compiler.

This module keeps the research interface small: callers provide a typed
ResearchRequest and receive one prompt. The implementation hides the evidence
plan, analyst passes, no-data policy, and output contract.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ResearchMode = Literal[
    "social_event",
    "freeform",
    "ticker",
    "followup",
    "agent_message",
    "summary",
]


class EvidenceNeed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    tools: list[str] = Field(default_factory=list)
    required_when: str
    output: str
    no_data_policy: str = (
        "如果工具返回空、错误或 NO_DATA_AVAILABLE，必须把它列入 missing_data；"
        "不要估算、不要用旧记忆补齐。"
    )


class AnalystPass(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    goal: str
    output: str


class ResearchRequest(BaseModel):
    """A compact state object for one research run."""

    model_config = ConfigDict(extra="forbid")

    mode: ResearchMode
    user_query: str
    focus: str = ""
    ticker: str | None = None
    source_context: str = ""
    session_context: str = ""
    chat_id: str | None = None
    platform: str = "auto"
    known_tickers: list[str] = Field(default_factory=list)
    allow_system_actions: bool = False


class ResearchWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str
    state_summary: str
    evidence_plan: list[EvidenceNeed]
    analyst_passes: list[AnalystPass]
    output_contract: str


def compile_research_prompt(request: ResearchRequest, task_intro: str) -> str:
    """Render the executable Agent prompt for a research request."""

    workflow = build_research_workflow(request)
    parts = [
        task_intro.strip(),
        "",
        "=== Reveal Research Workflow ===",
        "这个 workflow 借鉴 TradingAgents 的 state / evidence-first / analyst review "
        "模式，但目标是交易研究和提醒，不是自动下单。",
        "",
        "ResearchState:",
        request.model_dump_json(indent=2, exclude_none=True),
        "",
        "Objective:",
        workflow.objective,
        "",
        "StateSummary:",
        workflow.state_summary,
        "",
        "EvidencePlan:",
        _render_evidence_plan(workflow.evidence_plan),
        "",
        "AnalystPasses:",
        _render_analyst_passes(workflow.analyst_passes),
        "",
        "ExecutionPolicy:",
        "\n".join(
            [
                "1. 先给自己制定简短 plan，再按 EvidencePlan 调用真实工具。",
                "2. 涉及 ticker 时，优先调用 verified_market_snapshot 作为价格、技术面、新闻、"
                "持仓命中的 source of truth；再按需要补充 stock_quote / technical_analysis / "
                "stock_news / research_history。",
                "3. 社交/Reddit/Twitter 证据只使用 source_context 或工具返回结果；不要声称看过"
                "未实际获取的数据。",
                "4. WebSearch/WebFetch 用于补充最新网页证据；引用最终实际使用过的 URL。",
                "5. 缺数据时输出 missing_data 和影响，不要编造。",
                "6. 最后必须经过 Risk Reviewer：列出反证、可能过期的信息、最容易错的假设。",
            ]
        ),
        "",
        "OutputContract:",
        workflow.output_contract,
    ]
    return "\n".join(parts).strip() + "\n"


def build_research_workflow(request: ResearchRequest) -> ResearchWorkflow:
    """Build a deterministic research workflow description for the Agent."""

    known_tickers = _known_tickers(request)
    evidence_plan = _evidence_plan(request, known_tickers)
    analyst_passes = _analyst_passes(request, known_tickers)
    objective = _objective(request, known_tickers)
    return ResearchWorkflow(
        objective=objective,
        state_summary=_state_summary(request, known_tickers),
        evidence_plan=evidence_plan,
        analyst_passes=analyst_passes,
        output_contract=research_output_contract(),
    )


def research_output_contract() -> str:
    """Shared concise output contract for trading-oriented research."""

    return """默认输出结构:
1. TL;DR: 一句话说明方向、置信度、时间窗口、是否值得继续跟踪。
2. 关键证据: 只列最重要的 3-5 条事实，区分事实和推断；每条说明来自哪个工具或 URL。
3. 技术面/价格反应: 如果涉及 ticker，必须基于 verified_market_snapshot 或明确说明缺失。
4. 情绪/观点: 只有拿到 Twitter/Reddit/新闻证据时才写；不要泛泛猜测市场情绪。
5. 持仓/关注影响: 如果命中用户持仓或关注标的，单独说明影响。
6. Risk Reviewer: 写清楚反证、缺失数据、可能过期信息和最容易错的假设。
7. 证伪条件: 写清楚什么情况说明这个机会不成立。
8. 下一步: 给出可执行的观察动作；除非证据极强，不要给强买卖建议。

篇幅要求:
- 默认控制在 600-1000 中文字。
- 不要输出大段背景科普、长表格或重复来源摘要。
- 用户明确要求“深度/完整/展开”时，才把详细背景放到后半部分。

元数据:
- 最终答案末尾追加一行机器可读元数据，格式必须是:
  REVEAL_METADATA: {"mentioned_tickers":["NVDA"],"confidence":"high","missing_data":[]}
- mentioned_tickers 只放工具结果或证据中确认相关的 ticker；如果没有则为空数组。"""


def agent_research_workflow_contract() -> str:
    """Compact workflow contract embedded in general IM Agent prompts."""

    return """研究类任务执行 Reveal Research Workflow:
- Planner: 判断问题、时间窗口、需要哪些证据。
- Evidence Collector: 先调用工具拿事实；涉及 ticker 时优先 verified_market_snapshot。
- Analysts: 按需做 news / sentiment / technical / portfolio impact。
- Risk Reviewer: 主动找反证、缺失数据和过期风险。
- Synthesizer: 输出简洁中文结论、证伪条件、下一步和 REVEAL_METADATA。
- 不要把该 workflow 用在简单添加/删除/列表/状态类操作上。"""


def _evidence_plan(request: ResearchRequest, known_tickers: list[str]) -> list[EvidenceNeed]:
    needs = [
        EvidenceNeed(
            category="portfolio_context",
            tools=["portfolio"],
            required_when="所有研究类问题默认需要个性化持仓/关注影响。",
            output="用户真实未平仓持仓和持仓关注标记。",
        ),
    ]
    if request.source_context:
        needs.append(
            EvidenceNeed(
                category="source_event",
                tools=[],
                required_when="问题绑定 Twitter/Reddit/社交事件时。",
                output="原始来源、作者、时间、正文、链接、引用和 canonical_event。",
            )
        )
    if request.mode == "ticker" or known_tickers:
        needs.append(
            EvidenceNeed(
                category="verified_market_snapshot",
                tools=["verified_market_snapshot"],
                required_when="任何涉及 ticker 的研究。",
                output="确定性行情、技术面、近期新闻、历史研究和持仓命中。",
            )
        )
    elif request.mode in {"freeform", "followup", "agent_message", "social_event"}:
        needs.append(
            EvidenceNeed(
                category="ticker_market_snapshot",
                tools=["verified_market_snapshot"],
                required_when="Planner 在用户问题或证据中识别到具体 ticker 时。",
                output="该 ticker 的确定性行情、技术面、近期新闻、历史研究和持仓命中。",
            )
        )
    if request.mode in {"freeform", "followup", "agent_message", "social_event", "summary"}:
        needs.append(
            EvidenceNeed(
                category="web_evidence",
                tools=["WebSearch", "WebFetch"],
                required_when="需要最新外部事实、公告、媒体报道或用户问题超出本地缓存时。",
                output="真实来源 URL、发布日期和与问题直接相关的事实。",
            )
        )
    if request.mode in {"social_event", "followup", "agent_message"}:
        needs.append(
            EvidenceNeed(
                category="social_memory",
                tools=["twitter_search", "reddit_search"],
                required_when="需要查 Reveal 已缓存社交/Reddit 证据或同一主题历史讨论时。",
                output="相关历史 post、观点来源和链接。",
            )
        )
    needs.append(
        EvidenceNeed(
            category="market_skill_lenses",
            tools=["market_skill_catalog"],
            required_when="需要显式 bull/bear/macro/geopolitical/regulatory/momentum 视角时。",
            output="可选择的分析视角；bias 只能用于解释，不能污染事实层。",
        )
    )
    return needs


def _analyst_passes(request: ResearchRequest, known_tickers: list[str]) -> list[AnalystPass]:
    passes = [
        AnalystPass(
            name="Planner",
            goal="把用户问题拆成证据需求、时间窗口和输出目标。",
            output="不超过 5 条内部计划；不要在最终答案暴露冗长计划。",
        ),
        AnalystPass(
            name="Evidence Collector",
            goal="按 EvidencePlan 获取事实，记录来源和缺失项。",
            output="facts, source_refs, missing_data。",
        ),
        AnalystPass(
            name="News/Event Analyst",
            goal="判断事件本身是什么、是否可信、是否新、影响路径是什么。",
            output="key_facts, catalyst_path, freshness。",
        ),
    ]
    if request.source_context or request.mode in {"social_event", "agent_message"}:
        passes.append(
            AnalystPass(
                name="Sentiment / Community Analyst",
                goal="只基于已获取的 Twitter/Reddit/社区证据总结观点分歧和共识。",
                output="观点、分歧、共识、source_refs。",
            )
        )
    if known_tickers or request.mode == "ticker":
        passes.extend(
            [
                AnalystPass(
                    name="Technical Analyst",
                    goal="用 verified_market_snapshot 判断价格反应、趋势、量能和关键位。",
                    output="price_action, trend, volume, invalidation_levels。",
                ),
                AnalystPass(
                    name="Portfolio Impact Analyst",
                    goal="判断是否命中用户持仓/关注标的，以及对持仓关注有什么影响。",
                    output="portfolio_hit, impact, actionability。",
                ),
            ]
        )
    passes.extend(
        [
            AnalystPass(
                name="Risk Reviewer",
                goal="主动寻找反证、缺失数据、过期信息、叙事拥挤和结论脆弱点。",
                output="bear_case, missing_data, easiest_wrong_assumption。",
            ),
            AnalystPass(
                name="Synthesizer",
                goal="把所有分析压缩成可读、可操作、非交易指令的中文结论。",
                output="TL;DR, 关键证据, 技术面, 风险, 证伪条件, 下一步, REVEAL_METADATA。",
            ),
        ]
    )
    return passes


def _objective(request: ResearchRequest, known_tickers: list[str]) -> str:
    ticker_text = ", ".join(known_tickers) if known_tickers else "未预设 ticker"
    focus = request.focus or "综合分析"
    return f"回答用户问题，重点={focus}，相关 ticker={ticker_text}。"


def _state_summary(request: ResearchRequest, known_tickers: list[str]) -> str:
    return (
        f"mode={request.mode}; ticker={request.ticker or '-'}; "
        f"known_tickers={','.join(known_tickers) or '-'}; "
        f"focus={request.focus or '-'}"
    )


def _known_tickers(request: ResearchRequest) -> list[str]:
    seen: set[str] = set()
    tickers: list[str] = []
    values = [request.ticker, *request.known_tickers]
    for value in values:
        if not value:
            continue
        ticker = value.upper().strip().lstrip("$")
        if ticker and ticker not in seen:
            tickers.append(ticker)
            seen.add(ticker)
    return tickers


def _render_evidence_plan(plan: list[EvidenceNeed]) -> str:
    lines: list[str] = []
    for index, item in enumerate(plan, start=1):
        tools = ", ".join(item.tools) if item.tools else "source_context"
        lines.append(f"{index}. {item.category}")
        lines.append(f"   tools: {tools}")
        lines.append(f"   required_when: {item.required_when}")
        lines.append(f"   output: {item.output}")
        lines.append(f"   no_data_policy: {item.no_data_policy}")
    return "\n".join(lines)


def _render_analyst_passes(passes: list[AnalystPass]) -> str:
    lines: list[str] = []
    for index, item in enumerate(passes, start=1):
        lines.append(f"{index}. {item.name}")
        lines.append(f"   goal: {item.goal}")
        lines.append(f"   output: {item.output}")
    return "\n".join(lines)
