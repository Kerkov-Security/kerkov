"""The tool line: glyph, tool name and a one-line summary."""

from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from kerkov.core.tool_call_display import summarize_call
from kerkov.tui.runtime.store import ToolRow, ToolState
from kerkov.tui.widgets.tools.registry import ToolRenderer, ToolWidget, safe

LINE_SUMMARY_WIDTH = 96


def call_summary(row: ToolRow, width: int = LINE_SUMMARY_WIDTH) -> str:
    """`tool(key=value, …)` without the tool name, clipped to `width`."""
    summary = summarize_call(row.name, row.params, width + len(row.name))
    prefix = f"{safe(row.name)}("
    if summary.startswith(prefix) and summary.endswith(")"):
        return summary[len(prefix) : -1]
    return summary


class ToolLine(ToolWidget):
    DEFAULT_CSS = """
    ToolLine {
        margin: 0 0 0 1;
    }
    ToolLine.state-failed.expanded .tool-error {
        display: block;
    }
    ToolLine.state-failed .tool-error {
        display: none;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(classes="tool-head")
        yield Static(classes="tool-error", markup=False)

    def head_text(self) -> Text:
        row = self.row
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{self.glyph()} ")
        line.append(safe(row.name), style="bold")
        summary = call_summary(row)
        if summary:
            line.append(f"  {summary}")
        line.append_text(self.status_suffix())
        note = self.result_note() if row.state is ToolState.SUCCEEDED else None
        if note:
            line.append(f"  → {safe(note)}", style="dim")
        if row.state is ToolState.FAILED and not self.expanded:
            line.append("  enter for error", style="italic")
        return line

    def render_row(self) -> None:
        if not self.children:
            return
        self.query_one(".tool-head", Static).update(self.head_text())
        self.query_one(".tool-error", Static).update(safe(self.row.error or "failed"))

    def result_note(self) -> Optional[str]:
        """A short outcome after a successful call, such as a hit count."""
        return None


class ToolLineRenderer(ToolRenderer):
    def create(self, row: ToolRow) -> ToolWidget:
        return ToolLine(row)
