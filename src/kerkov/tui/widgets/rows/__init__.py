"""Transcript rows: user and assistant messages, notices and turn footers."""

from __future__ import annotations

import asyncio
from typing import Optional

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Markdown, Static
from textual.widgets.markdown import MarkdownStream

from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ReportRow,
    TurnFooterRow,
    UserRow,
)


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

    Deltas go through `MarkdownStream`, which batches fragments that arrive
    faster than the widget redraws. The completed response text then replaces
    the preview, since it is authoritative.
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
        self._pending_final: Optional[str] = None

    def compose(self) -> ComposeResult:
        yield Markdown(self.row.text)
        yield Static("interrupted", classes="assistant-note")

    def on_mount(self) -> None:
        self.set_class(self.row.partial, "partial")
        if self.row.streaming:
            self._start_stream()

    @property
    def markdown(self) -> Markdown:
        return self.query_one(Markdown)

    @property
    def streaming(self) -> bool:
        return self._pump is not None and not self._pump.done()

    def _start_stream(self) -> None:
        self._queue = asyncio.Queue()
        stream = Markdown.get_stream(self.markdown)
        self._pump = asyncio.create_task(self._run_stream(stream, self._queue))

    async def _run_stream(
        self, stream: MarkdownStream, queue: "asyncio.Queue[Optional[str]]"
    ) -> None:
        try:
            while (fragment := await queue.get()) is not None:
                await stream.write(fragment)
                self._shown += fragment
        finally:
            await stream.stop()
        if self._pending_final is not None:
            await self._show(self._pending_final)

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
            self.run_worker(self._show(row.text), group="markdown")

    async def _show(self, text: str) -> None:
        self._pending_final = None
        self._shown = text
        await self.markdown.update(text)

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
        yield Markdown(body)
