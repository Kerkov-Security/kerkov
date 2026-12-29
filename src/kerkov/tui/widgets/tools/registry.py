"""Tool renderers: which widget shows a tool call, by tool name.

A *tool line* is one muted line for calls whose summary says it all; a *tool
card* is a raised block with a header, a body and an error line. Unknown
tools, MCP tools included, get the generic card.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterable, Optional

from rich.text import Text
from textual.binding import Binding
from textual.widget import Widget
from textual.widgets import Static

from kerkov.core.session.approval_rules import escape_display_controls
from kerkov.tui.runtime.store import ToolRow, ToolState

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

STATE_GLYPHS = {
    ToolState.AWAITING_APPROVAL: "⚠",
    ToolState.SUCCEEDED: "✓",
    ToolState.FAILED: "✗",
    ToolState.DENIED: "⊘",
    ToolState.INTERRUPTED: "■",
    ToolState.UNKNOWN: "?",
}

STATE_LABELS = {
    ToolState.AWAITING_APPROVAL: "awaiting approval",
    ToolState.DENIED: "denied",
    ToolState.INTERRUPTED: "interrupted",
    ToolState.UNKNOWN: "result unknown",
}


def safe(text: str) -> str:
    return escape_display_controls(text)


class ToolWidget(Widget):
    """Base for tool rows: tracks its row, animates while running, expands.

    State is exposed as `state-<name>` classes so colours come from the theme.
    """

    can_focus = True

    DEFAULT_CSS = """
    ToolWidget {
        height: auto;
        color: $text-muted;
    }
    ToolWidget:focus {
        background: $boost;
    }
    ToolWidget.state-awaiting_approval {
        color: $warning;
    }
    ToolWidget.state-failed .tool-head {
        color: $error;
    }
    ToolWidget.state-denied .tool-head {
        text-style: strike;
    }
    ToolWidget .tool-error {
        color: $error;
        display: none;
    }
    ToolWidget.state-failed .tool-error {
        display: block;
    }
    """

    BINDINGS = [
        Binding("enter", "toggle_expanded", "Expand", show=False),
        Binding("o", "app.open_output", "Full output", show=False),
        Binding("c", "app.copy_tool_output", "Copy output", show=False),
    ]

    def __init__(self, row: ToolRow) -> None:
        super().__init__(classes="tool-row")
        self.row = row
        self.frame = 0
        self.expanded = False

    def glyph(self) -> str:
        if self.row.state.finished or self.row.state is ToolState.AWAITING_APPROVAL:
            return STATE_GLYPHS.get(self.row.state, "·")
        return SPINNER_FRAMES[self.frame % len(SPINNER_FRAMES)]

    def tick(self) -> None:
        """Advance the spinner: repaint the header without a layout."""
        if self.row.state is ToolState.AWAITING_APPROVAL or not self.children:
            return
        self.frame += 1
        self.query_one(".tool-head", Static).update(self.head_text(), layout=False)

    def update_row(self, row: ToolRow) -> None:
        self.row = row
        self.refresh_row()

    def refresh_row(self) -> None:
        for state in ToolState:
            self.set_class(self.row.state is state, f"state-{state.value}")
        self.set_class(self.expanded, "expanded")
        self.render_row()

    def on_mount(self) -> None:
        self.refresh_row()

    def action_toggle_expanded(self) -> None:
        self.expanded = not self.expanded
        self.refresh_row()

    def on_click(self) -> None:
        self.action_toggle_expanded()

    def head_text(self) -> Text:
        """The one-line header, spinner included."""
        raise NotImplementedError

    def render_row(self) -> None:
        """Redraw from `self.row`."""
        raise NotImplementedError

    def status_suffix(self) -> Text:
        label = STATE_LABELS.get(self.row.state)
        if self.row.state is ToolState.DENIED and self.row.error:
            label = self.row.error
        if label is None:
            return Text()
        return Text(f"  {label}", style="italic")


class ToolRenderer(ABC):
    @abstractmethod
    def create(self, row: ToolRow) -> ToolWidget:
        """A widget for `row`; it is then kept current with `update_row`."""


class ToolRendererRegistry:
    def __init__(self, fallback: ToolRenderer) -> None:
        self._renderers: dict[str, ToolRenderer] = {}
        self._fallback = fallback

    def register(self, names: Iterable[str], renderer: ToolRenderer) -> None:
        for name in names:
            self._renderers[name] = renderer

    def renderer_for(self, tool_name: str) -> ToolRenderer:
        return self._renderers.get(tool_name, self._fallback)

    def create(self, row: ToolRow) -> ToolWidget:
        return self.renderer_for(row.name).create(row)


_default: Optional[ToolRendererRegistry] = None


def default_tool_renderers() -> ToolRendererRegistry:
    """The built-in registry; features may register more renderers on it."""
    global _default
    if _default is None:
        from kerkov.tui.widgets.tools.exec import ExecRenderer
        from kerkov.tui.widgets.tools.generic import GenericCardRenderer
        from kerkov.tui.widgets.tools.kerkov import register_kerkov_renderers
        from kerkov.tui.widgets.tools.line import ToolLineRenderer

        registry = ToolRendererRegistry(GenericCardRenderer())
        registry.register(
            (
                "recall",
                "read",
                "search_files",
                "ledger",
                "skill",
                "load_tools",
                "delegate",
                "agent_wait",
                "report",
                "web_search",
                "read_url",
                "cve_lookup",
            ),
            ToolLineRenderer(),
        )
        registry.register(("exec", "process"), ExecRenderer())
        register_kerkov_renderers(registry)
        _default = registry
    return _default
