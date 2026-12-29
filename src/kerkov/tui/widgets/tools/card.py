"""The tool card: a raised block with a header, a body and an error line."""

from __future__ import annotations

from typing import Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from kerkov.core.tool_call_display import call_label, result_note
from kerkov.core.tool_output import format_bytes
from kerkov.tui.runtime.store import ToolState
from kerkov.tui.widgets.tools.registry import ToolWidget, safe

COLLAPSED_BODY_LINES = 6
EXPANDED_BODY_LINES = 60


def tail_lines(text: str, limit: int) -> tuple[list[str], int]:
    """The last `limit` lines of `text` and how many were left out."""
    lines = text.rstrip("\n").splitlines()
    hidden = max(0, len(lines) - limit)
    return [safe(line.expandtabs(4)) for line in lines[hidden:]], hidden


class ToolCard(ToolWidget):
    """The call's label in the header, its output below. Subclasses may differ."""

    DEFAULT_CSS = """
    ToolCard {
        background: $surface;
        border-left: tall $panel-lighten-2;
        padding: 0 1;
        margin: 1 0 0 1;
    }
    ToolCard.state-running {
        border-left: tall $accent;
    }
    ToolCard.state-awaiting_approval {
        border-left: tall $warning;
    }
    ToolCard.state-failed {
        border-left: tall $error;
    }
    ToolCard .tool-body {
        color: $text;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static(classes="tool-head")
        yield Static(classes="tool-body")
        yield Static(classes="tool-error", markup=False)

    def main_argument(self) -> str:
        return call_label(self.row.name, self.row.params)

    def body_text(self) -> str:
        return self.row.output

    def footer_note(self) -> Optional[str]:
        """A short note after the body, such as an exit code."""
        return result_note(self.row.name, self.row.metadata)

    def head_text(self) -> Text:
        row = self.row
        head = Text(no_wrap=True, overflow="ellipsis")
        head.append(f"{self.glyph()} ")
        head.append(safe(row.name), style="bold")
        argument = self.main_argument()
        if argument:
            head.append(f"  {safe(argument)}")
        head.append_text(self.status_suffix())
        if row.elapsed is not None and row.state is ToolState.SUCCEEDED:
            size = len(row.output.encode("utf-8"))
            head.append(f"  {row.elapsed:.1f}s", style="dim")
            if size:
                head.append(f" · {format_bytes(size)}", style="dim")
        return head

    def render_row(self) -> None:
        if not self.children:
            return
        row = self.row
        self.query_one(".tool-head", Static).update(self.head_text())

        body = self.query_one(".tool-body", Static)
        text = self.body_text()
        limit = EXPANDED_BODY_LINES if self.expanded else COLLAPSED_BODY_LINES
        lines, hidden = tail_lines(text, limit) if text.strip() else ([], 0)
        rendered = Text()
        if hidden:
            rendered.append(
                f"… {hidden} earlier line{'s' if hidden != 1 else ''} "
                "(enter to expand)\n",
                style="dim italic",
            )
        rendered.append("\n".join(lines))
        note = self.footer_note()
        if note:
            rendered.append(f"\n{note}", style="dim")
        body.update(rendered)
        body.display = bool(lines or note)
        self.query_one(".tool-error", Static).update(safe(row.error or "failed"))
