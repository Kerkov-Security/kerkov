"""Transcript rows: user and assistant messages, notices and turn footers."""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Markdown, Static

from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ReportRow,
    TurnFooterRow,
    UserRow,
)
from kerkov.tui.widgets.rows.markdown import drain, markdown_parser, stream_split
from kerkov.tui.workers import deferred

STREAM_MIN_INTERVAL = 0.05
STREAM_BACKOFF = 2.0
# A row removed while its reply streams never sees another refresh.
STREAM_DRAW_TIMEOUT = 1.0


class UserMessageRow(Static):
    """A raised block with a left bar in the mode's accent."""

    DEFAULT_CSS = """
    UserMessageRow {
        background: $surface;
        border-left: thick $mode-accent;
        padding: 0 1;
        margin: 1 0 0 0;
        height: auto;
    }
    """

    def __init__(self, row: UserRow) -> None:
        super().__init__(row.text, markup=False)
        self.row = row


class AssistantMessageRow(Vertical):
    """Plain Markdown, rendered live while it streams.

    Deltas are batched and spread over several Markdown widgets (see
    `stream_split`), so a long reply does not re-render from its start on
    every delta. The completed response text then replaces the preview, since
    it is authoritative.
    """

    DEFAULT_CSS = """
    AssistantMessageRow {
        height: auto;
        margin: 1 0 0 0;
    }
    AssistantMessageRow Markdown {
        margin: 0;
        padding: 0 1;
        background: transparent;
    }
    AssistantMessageRow MarkdownFence:light {
        background: $panel;
    }
    AssistantMessageRow .assistant-note {
        color: $text-muted;
        text-style: italic;
        padding: 0 1;
        display: none;
    }
    AssistantMessageRow.partial .assistant-note {
        display: block;
    }
    """

    def __init__(self, row: AssistantRow) -> None:
        super().__init__()
        self.row = row
        self._queue: Optional["asyncio.Queue[Optional[str]]"] = None
        self._pump: Optional["asyncio.Task[None]"] = None
        self._shown = row.text
        # The text in the last Markdown widget, which the next delta extends.
        self._tail = row.text
        # A stream split without a blank line leaves a block divided in two.
        self._divided = False
        self._pending_final: Optional[str] = None

    def compose(self) -> ComposeResult:
        yield Markdown(self.row.text, parser_factory=markdown_parser)
        yield Static("incomplete", classes="assistant-note")

    def on_mount(self) -> None:
        self.set_class(self.row.partial, "partial")
        if self.row.streaming:
            self._start_stream()

    @property
    def markdown(self) -> Markdown:
        """The first Markdown widget; a streamed reply may have more."""
        return self.query(Markdown).first()

    @property
    def markdown_widgets(self) -> list[Markdown]:
        return list(self.query(Markdown))

    @property
    def streaming(self) -> bool:
        return self._pump is not None and not self._pump.done()

    def _start_stream(self) -> None:
        self._queue = asyncio.Queue()
        self._pump = asyncio.create_task(self._run_stream(self._queue))

    async def _run_stream(self, queue: "asyncio.Queue[Optional[str]]") -> None:
        # Appends are spaced by a multiple of what the last one cost to render,
        # lay out and paint, which bounds their share of the shared event loop.
        finished = False
        while not finished:
            batch, finished = await drain(queue)
            if batch:
                started = time.monotonic()
                await self._append(batch)
                await self._wait_until_drawn()
                cost = time.monotonic() - started
                if not finished:
                    await asyncio.sleep(max(STREAM_MIN_INTERVAL, cost * STREAM_BACKOFF))
        final = self._pending_final
        if final is None and self._divided:
            final = self._shown
        if final is not None:
            await self._show(final)

    async def _wait_until_drawn(self) -> None:
        if not self.is_attached:
            return
        try:
            await asyncio.wait_for(self.wait_for_refresh(), STREAM_DRAW_TIMEOUT)
        except asyncio.TimeoutError:
            pass

    @property
    def _removed(self) -> bool:
        """Whether the row was dropped from the window or cleared mid-reply.

        Textual detaches the children first, so an attached row may be empty.
        """
        return not self.is_attached or not self.markdown_widgets

    async def _append(self, batch: str) -> None:
        if self._removed:
            return
        text = self._tail + batch
        split = stream_split(text, len(self._tail))
        current = self.markdown_widgets[-1]
        if split is None:
            await current.append(batch)
            self._tail = text
        else:
            cut, clean = split
            if cut > len(self._tail):
                await current.append(text[len(self._tail) : cut])
            following = Markdown(parser_factory=markdown_parser)
            await self.mount(following, before=self.query_one(".assistant-note"))
            self._tail = text[cut:]
            await following.append(self._tail)
            self._divided = self._divided or not clean
        self._shown += batch

    def append_delta(self, text: str) -> None:
        if self._queue is not None:
            self._queue.put_nowait(text)

    def end_stream(self) -> None:
        if self._queue is not None:
            self._queue.put_nowait(None)
            self._queue = None

    def update_row(self, row: AssistantRow) -> None:
        self.row = row
        self.set_class(row.partial, "partial")
        if self.streaming:
            self._pending_final = row.text
            return
        if row.text != self._shown:
            self.run_worker(deferred(self._show, row.text), group="markdown")

    async def _show(self, text: str) -> None:
        self._pending_final = None
        self._shown = text
        self._tail = text
        self._divided = False
        if self._removed:
            return
        first, *rest = self.markdown_widgets
        if rest:
            await self.remove_children(rest)
        await first.update(text)

    async def wait_idle(self) -> None:
        """Let a running stream drain (tests and resizes)."""
        if self._pump is not None:
            await asyncio.shield(self._pump)


NOTICE_LEVEL_CLASSES = {
    "info": "notice-info",
    "warning": "notice-warning",
    "error": "notice-error",
}


class NoticeRowWidget(Static):
    """Command output, warnings and errors."""

    DEFAULT_CSS = """
    NoticeRowWidget {
        height: auto;
        padding: 0 1;
    }
    NoticeRowWidget.notice-output {
        margin: 1 0 0 0;
    }
    """

    def __init__(self, row: NoticeRow) -> None:
        body = row.body
        if isinstance(body, str):
            body = markup_text(body)
        super().__init__(
            body, classes=NOTICE_LEVEL_CLASSES.get(row.level, "notice-output")
        )
        self.row = row


def footer_text(row: TurnFooterRow) -> str:
    parts = [part for part in (row.provider, row.model) if part]
    parts.append(f"{row.seconds:.1f}s")
    if row.output_tokens is not None:
        parts.append(f"{compact_count(row.output_tokens)} out")
    return " · ".join(parts)


def compact_count(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


class TurnFooterWidget(Static):
    DEFAULT_CSS = """
    TurnFooterWidget {
        color: $text-muted;
        height: 1;
        padding: 0 1;
        margin: 1 0 0 0;
    }
    """

    def __init__(self, row: TurnFooterRow) -> None:
        super().__init__(footer_text(row), markup=False)
        self.row = row


class AgentReportRow(Vertical):
    """A card for a delegated agent's delivered report, as the model saw it."""

    DEFAULT_CSS = """
    AgentReportRow {
        height: auto;
        background: $surface;
        border-left: tall $secondary;
        padding: 0 1;
        margin: 1 0 0 1;
    }
    AgentReportRow .report-title {
        text-style: bold;
    }
    AgentReportRow Markdown {
        margin: 0;
        padding: 0;
        background: transparent;
    }
    AgentReportRow MarkdownFence:light {
        background: $panel;
    }
    """

    def __init__(self, row: ReportRow) -> None:
        super().__init__()
        self.row = row

    def compose(self) -> ComposeResult:
        yield Static(
            f"◆ {self.row.agent} reported [{self.row.status}]",
            classes="report-title",
            markup=False,
        )
        _, _, body = self.row.text.partition("\n")
        yield Markdown(body, parser_factory=markdown_parser)
