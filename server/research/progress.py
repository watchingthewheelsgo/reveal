"""Research progress reporter — streams Agent tool calls to IM as status updates."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from time import monotonic

from loguru import logger

from server.bot.base import BotAdapter
from server.bot.feishu_markdown import (
    MAX_TABLES_PER_CARD,
    SAFE_TABLES_PER_CARD,
    markdown_to_card_elements,
    split_markdown_for_cards,
)

ProgressCallback = Callable[[str, str], Awaitable[None]]
HEARTBEAT_INTERVAL_SECONDS = 30.0


@dataclass
class ResearchStage:
    key: str
    label: str
    description: str
    status: str = "pending"
    detail: str = ""


@dataclass
class ResearchStageTracker:
    """User-visible research workflow stages inspired by TradingAgents."""

    stages: list[ResearchStage] = field(
        default_factory=lambda: [
            ResearchStage("planner", "Planner", "确定问题、时间窗口和证据需求", "active"),
            ResearchStage("evidence", "Evidence", "收集行情、新闻、社交和持仓证据"),
            ResearchStage("analyst", "Analyst", "分析事件、技术面、情绪和影响路径"),
            ResearchStage("risk", "Risk Reviewer", "寻找反证、缺失数据和过期风险"),
            ResearchStage("synthesizer", "Synthesizer", "压缩成结论、证伪条件和下一步"),
        ]
    )
    current_detail: str = ""

    def record_tool_use(self, detail: str, step_count: int) -> None:
        self.current_detail = detail.strip()
        self._set("planner", "complete", "已进入研究 workflow")
        self._set("evidence", "active", _compact_stage_detail(detail))
        if step_count >= 2:
            self._set("analyst", "active", "正在基于已获取证据分析")
        if _detail_suggests_analysis_lens(detail):
            self._set("analyst", "active", "正在选择分析视角")

    def heartbeat(self, step_count: int) -> None:
        if step_count == 0:
            self._set("planner", "active", "正在准备研究计划")
            return
        self._set("planner", "complete", "已进入研究 workflow")
        self._set("evidence", "active", f"已观察到 {step_count} 个工具步骤")
        if step_count >= 2:
            self._set("analyst", "active", "正在整合证据")

    def complete(self) -> None:
        for stage in self.stages:
            if stage.status != "complete":
                stage.status = "complete"
        self._set("risk", "complete", "已要求最终答案列出反证和缺失数据")
        self._set("synthesizer", "complete", "研究结果已生成")

    def fail(self, reason: str) -> None:
        active = next((stage for stage in self.stages if stage.status == "active"), None)
        if active:
            active.status = "error"
            active.detail = _compact_stage_detail(reason)

    def status_markdown(
        self,
        *,
        elapsed_seconds: float,
        step_count: int,
        done: bool = False,
    ) -> str:
        title = "研究完成" if done else "研究中"
        lines = [
            f"**{title}**",
            f"耗时: {elapsed_seconds:.0f}s · 工具步骤: {step_count}",
            "",
            "**研究流程**",
        ]
        for stage in self.stages:
            lines.append(_stage_line(stage))
        if self.current_detail and not done:
            lines.extend(["", f"当前动作: {self.current_detail}"])
        return "\n".join(lines)

    def result_note(self) -> str:
        completed = sum(1 for stage in self.stages if stage.status == "complete")
        return f"研究流程 {completed}/{len(self.stages)} 阶段完成"

    def result_markdown(self) -> str:
        lines = ["**研究流程**"]
        for stage in self.stages:
            lines.append(_stage_line(stage))
        return "\n".join(lines)

    def _set(self, key: str, status: str, detail: str = "") -> None:
        for stage in self.stages:
            if stage.key == key:
                stage.status = status
                if detail:
                    stage.detail = detail
                return


class CardBatchDeliveryError(RuntimeError):
    def __init__(self, message: str, *, cards: list[dict], failed_index: int, original: Exception):
        super().__init__(message)
        self.cards = cards
        self.failed_index = failed_index
        self.original = original


class ResearchProgressReporter:
    """Manages progress updates for a single research session."""

    def __init__(
        self,
        adapter: BotAdapter,
        chat_id: str,
        reply_to_message_id: str = "",
        quote_message_id: str = "",
    ):
        self.adapter = adapter
        self.chat_id = chat_id
        self.reply_to_message_id = reply_to_message_id
        self.quote_message_id = quote_message_id
        self.status_message_id: str | None = None
        self.step_count = 0
        self._started_at = monotonic()
        self._heartbeat_task: asyncio.Task | None = None
        self._stages = ResearchStageTracker()

    async def start(self, title: str) -> None:
        text = self._status_text(title=title)
        logger.info(
            "Research progress start: chat_id={} reply_to={} quote={} title={}",
            self.chat_id,
            self.reply_to_message_id or "-",
            self.quote_message_id or "-",
            title,
        )
        try:
            card = _status_card(text)
            if self.reply_to_message_id:
                self.status_message_id = await self.adapter.reply_card_in_thread(
                    self.chat_id, self.reply_to_message_id, card
                )
            elif self.quote_message_id:
                self.status_message_id = await self.adapter.reply_card_to_message(
                    self.chat_id, self.quote_message_id, card
                )
            else:
                self.status_message_id = await self.adapter.send_card_returning_id(
                    self.chat_id, card
                )
        except Exception:
            logger.exception("Research progress start failed; falling back to text message")
            if self.quote_message_id:
                await self.adapter.reply_to_message(self.chat_id, self.quote_message_id, text)
            else:
                await self.adapter.send_message(self.chat_id, text)
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def on_progress(self, event_type: str, detail: str) -> None:
        if event_type == "tool_use":
            self.step_count += 1
            self._stages.record_tool_use(detail, self.step_count)
            logger.info(
                "Research tool use: chat_id={} step={} detail={}",
                self.chat_id,
                self.step_count,
                detail,
            )
            status = self._status_text()
            await self._publish_status(status)

    async def finish(self, result_text: str) -> str | None:
        await self._stop_heartbeat()
        elapsed = monotonic() - self._started_at
        self._stages.complete()
        logger.info(
            "Research progress finish: chat_id={} steps={} elapsed={:.1f}s",
            self.chat_id,
            self.step_count,
            elapsed,
        )
        if self.status_message_id and getattr(self.adapter, "supports_message_edit", True):
            await self._publish_status(self._status_text(done=True))
        quote_message_id = self.quote_message_id if not self.reply_to_message_id else ""
        anchor_message_id = self.reply_to_message_id or (
            "" if quote_message_id else self.status_message_id
        )
        if anchor_message_id or quote_message_id:
            try:
                return await self._send_result_cards_with_retry(
                    result_text,
                    elapsed,
                    anchor_message_id or None,
                    quote_message_id or None,
                )
            except Exception as exc:
                logger.exception(
                    "Research result anchored card reply failed; sending regular card: {}",
                    exc,
                )
                result_text = _remaining_text_from_error(exc) or result_text
        try:
            return await self._send_result_cards_with_retry(result_text, elapsed, None)
        except Exception as exc:
            logger.exception("Research result card send failed; falling back to text: {}", exc)
            result_text = _remaining_text_from_error(exc) or result_text
        await _send_plain_text(self.adapter, self.chat_id, result_text)
        return None

    async def error(self, error_text: str) -> None:
        await self._stop_heartbeat()
        elapsed = monotonic() - self._started_at
        self._stages.fail(error_text)
        logger.info(
            "Research progress error: chat_id={} steps={} error={}",
            self.chat_id,
            self.step_count,
            error_text,
        )
        if self.status_message_id:
            await self._publish_status(f"❌ {_error_text(error_text)}")
        error_card = _error_card(error_text, self.step_count, elapsed)
        quote_message_id = self.quote_message_id if not self.reply_to_message_id else ""
        anchor_message_id = self.reply_to_message_id or (
            "" if quote_message_id else self.status_message_id
        )
        try:
            if anchor_message_id:
                await self.adapter.reply_card_in_thread(self.chat_id, anchor_message_id, error_card)
            elif quote_message_id:
                await self.adapter.reply_card_to_message(self.chat_id, quote_message_id, error_card)
            else:
                await self.adapter.send_card_returning_id(self.chat_id, error_card)
        except Exception as exc:
            logger.exception("Research error card send failed; falling back to text: {}", exc)
            await _send_plain_text(
                self.adapter,
                self.chat_id,
                _error_text(error_text, step_count=self.step_count, elapsed_seconds=elapsed),
            )

    async def _send_result_cards_with_retry(
        self,
        result_text: str,
        elapsed_seconds: float,
        anchor_message_id: str | None,
        quote_message_id: str | None = None,
    ) -> str | None:
        cards = _result_cards(
            result_text,
            self.step_count,
            elapsed_seconds,
            stage_note=self._stages.result_note(),
            stage_markdown=self._stages.result_markdown(),
        )
        try:
            return await self._send_result_cards(cards, anchor_message_id, quote_message_id)
        except CardBatchDeliveryError as exc:
            if not _is_table_limit_error(exc.original):
                raise
            remaining_text = _remaining_text_from_error(exc)
            logger.warning(
                "Research result card hit Feishu table limit; retrying with safe split: "
                "failed_index={} remaining_chars={}",
                exc.failed_index,
                len(remaining_text),
            )
            safe_cards = _result_cards(
                remaining_text,
                self.step_count,
                elapsed_seconds,
                stage_note=self._stages.result_note(),
                stage_markdown=self._stages.result_markdown(),
                max_tables_per_card=SAFE_TABLES_PER_CARD,
            )
            return await self._send_result_cards(safe_cards, anchor_message_id, quote_message_id)

    async def _send_result_cards(
        self,
        cards: list[dict],
        anchor_message_id: str | None,
        quote_message_id: str | None = None,
    ) -> str | None:
        result_message_id: str | None = None
        for index, card in enumerate(cards):
            try:
                if quote_message_id:
                    result_message_id = await self.adapter.reply_card_to_message(
                        self.chat_id,
                        quote_message_id,
                        card,
                    )
                elif anchor_message_id:
                    result_message_id = await self.adapter.reply_card_in_thread(
                        self.chat_id,
                        anchor_message_id,
                        card,
                    )
                else:
                    result_message_id = await self.adapter.send_card_returning_id(
                        self.chat_id, card
                    )
            except Exception as exc:
                raise CardBatchDeliveryError(
                    f"Result card delivery failed at index {index}",
                    cards=cards,
                    failed_index=index,
                    original=exc,
                ) from exc
        return result_message_id

    async def _publish_status(self, text: str) -> None:
        if not getattr(self.adapter, "supports_message_edit", True):
            try:
                if self.reply_to_message_id:
                    await self.adapter.reply_in_thread(self.chat_id, self.reply_to_message_id, text)
                elif self.quote_message_id:
                    await self.adapter.reply_to_message(self.chat_id, self.quote_message_id, text)
                elif self.status_message_id:
                    await self.adapter.reply_in_thread(self.chat_id, self.status_message_id, text)
                else:
                    await self.adapter.send_message(self.chat_id, text)
            except Exception:
                logger.exception("Research progress anchored reply failed")
            return
        if not self.status_message_id:
            if self.reply_to_message_id:
                await self.adapter.reply_in_thread(self.chat_id, self.reply_to_message_id, text)
            elif self.quote_message_id:
                await self.adapter.reply_to_message(self.chat_id, self.quote_message_id, text)
            else:
                await self.adapter.send_message(self.chat_id, text)
            return
        try:
            await self.adapter.edit_message(self.chat_id, self.status_message_id, text)
        except Exception:
            logger.exception("Research progress message edit failed")

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
            elapsed = int(monotonic() - self._started_at)
            self._stages.heartbeat(self.step_count)
            logger.info(
                "Research progress heartbeat: chat_id={} steps={} elapsed={}s",
                self.chat_id,
                self.step_count,
                elapsed,
            )
            await self._publish_status(self._status_text(elapsed_seconds=elapsed))

    async def _stop_heartbeat(self) -> None:
        if not self._heartbeat_task:
            return
        self._heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await self._heartbeat_task
        self._heartbeat_task = None

    def _status_text(
        self,
        *,
        title: str = "",
        elapsed_seconds: float | None = None,
        done: bool = False,
    ) -> str:
        elapsed = monotonic() - self._started_at if elapsed_seconds is None else elapsed_seconds
        text = self._stages.status_markdown(
            elapsed_seconds=elapsed,
            step_count=self.step_count,
            done=done,
        )
        if title:
            return f"🔎 {title}\n\n{text}"
        if done:
            return f"✅ {text}"
        return f"🔎 {text}"


def _status_card(text: str) -> dict:
    template = "green" if text.startswith("✅") else "red" if text.startswith("❌") else "blue"
    title = (
        "Reveal · 研究完成"
        if text.startswith("✅")
        else "Reveal · 处理失败"
        if text.startswith("❌")
        else "Reveal · 研究中"
    )
    return {
        "title": title,
        "sections": [text],
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": text},
            }
        ],
    }


def _result_card(result_text: str, step_count: int, elapsed_seconds: float) -> dict:
    return _result_card_part(
        result_text,
        step_count,
        elapsed_seconds,
        part_index=1,
        total_parts=1,
        stage_note="",
        stage_markdown="",
    )


def _result_cards(
    result_text: str,
    step_count: int,
    elapsed_seconds: float,
    *,
    max_tables_per_card: int | None = None,
    stage_note: str = "",
    stage_markdown: str = "",
) -> list[dict]:
    parts = split_markdown_for_cards(
        result_text,
        max_tables_per_card=max_tables_per_card or MAX_TABLES_PER_CARD,
    )
    total_parts = len(parts)
    return [
        _result_card_part(
            part,
            step_count,
            elapsed_seconds,
            part_index=index + 1,
            total_parts=total_parts,
            stage_note=stage_note,
            stage_markdown=stage_markdown if index == 0 else "",
        )
        for index, part in enumerate(parts)
    ]


def _result_card_part(
    result_text: str,
    step_count: int,
    elapsed_seconds: float,
    *,
    part_index: int,
    total_parts: int,
    stage_note: str = "",
    stage_markdown: str = "",
) -> dict:
    part_label = f" · 第 {part_index}/{total_parts} 部分" if total_parts > 1 else ""
    stage_label = f" · {stage_note}" if stage_note else ""
    metadata = (
        f"{step_count} 个工具步骤 · {elapsed_seconds:.1f}s{part_label}{stage_label} "
        "· 继续回复这条结果即可追问"
    )
    title = "Reveal · 研究结果"
    elements: list[dict] = [
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": metadata,
                }
            ],
        },
    ]
    if stage_markdown:
        elements.extend([{"tag": "hr"}, *markdown_to_card_elements(stage_markdown)])
    elements.append({"tag": "hr"})
    body_elements = _result_body_elements(result_text)
    for index, element in enumerate(body_elements):
        if index:
            elements.append({"tag": "hr"})
        elements.append(element)
    return {
        "title": title,
        "sections": [result_text],
        "footer": metadata,
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "green",
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


def _result_body_elements(text: str) -> list[dict]:
    return markdown_to_card_elements(text)


def _error_card(error_text: str, step_count: int, elapsed_seconds: float) -> dict:
    content = _error_text(error_text, step_count=step_count, elapsed_seconds=elapsed_seconds)
    return {
        "title": "Reveal · 处理失败",
        "sections": [content],
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "red",
            "title": {"tag": "plain_text", "content": "Reveal · 处理失败"},
        },
        "elements": markdown_to_card_elements(content),
    }


def _error_text(
    error_text: str,
    *,
    step_count: int | None = None,
    elapsed_seconds: float | None = None,
) -> str:
    reason = str(error_text or "").strip() or "未知错误"
    lines = ["**处理失败**", "", f"失败原因: {reason}"]
    if step_count is not None and elapsed_seconds is not None:
        lines.extend(["", f"工具步骤: {step_count}", f"耗时: {elapsed_seconds:.1f}s"])
    return "\n".join(lines)


def _status_icon(status: str) -> str:
    return {
        "pending": "○",
        "active": "●",
        "complete": "✓",
        "error": "!",
    }.get(status, "○")


def _stage_line(stage: ResearchStage) -> str:
    detail = f" · {stage.detail}" if stage.detail else ""
    return f"- {_status_icon(stage.status)} {stage.label}: {stage.description}{detail}"


def _detail_suggests_analysis_lens(detail: str) -> bool:
    normalized = detail.lower()
    return "market_skill" in normalized or "skill" in normalized or "分析视角" in normalized


def _compact_stage_detail(text: str, limit: int = 80) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "..."


async def _send_plain_text(adapter: BotAdapter, chat_id: str, text: str) -> None:
    if hasattr(adapter, "send_plain_text"):
        await adapter.send_plain_text(chat_id, text)
        return
    await adapter.send_message(chat_id, text)


def _is_table_limit_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "table number over limit" in text or "errorvalue: table" in text


def _remaining_text_from_error(exc: Exception) -> str:
    if not isinstance(exc, CardBatchDeliveryError):
        return ""
    remaining = []
    for card in exc.cards[exc.failed_index :]:
        sections = card.get("sections") if isinstance(card, dict) else None
        if isinstance(sections, list) and sections:
            remaining.append(str(sections[0]))
    return "\n\n".join(part for part in remaining if part).strip()
