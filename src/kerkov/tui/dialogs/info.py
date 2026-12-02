"""Read-only dialogs: command output to scroll through, or a wait notice."""

from __future__ import annotations

from typing import Sequence

from rich.console import Group, RenderableType
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import Static

from kerkov.tui.dialogs.stack import Dialog


class InfoDialog(Dialog[None]):
    """Captured command output (usage, MCP status, help); `esc` closes."""

    DEFAULT_CSS = """
    InfoDialog > .dialog-frame {
        width: 100;
        max-width: 95%;
    }
    InfoDialog VerticalScroll {
        height: auto;
        max-height: 32;
    }
    """

    def __init__(self, title: str, body: Sequence[RenderableType]) -> None:
        super().__init__()
        self._title = title
        self._body = list(body)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame"):
            yield Static(self._title, classes="dialog-title", markup=False)
            with VerticalScroll(id="info-body"):
                yield Static(Group(*self._body) if self._body else "Nothing to show.")
            yield Static("↑/↓ scroll · esc close", classes="dialog-hint")

    def on_mount(self) -> None:
        self.query_one("#info-body").focus()


class WaitDialog(Dialog[None]):
    """Shown while something outside the app finishes, such as browser sign-in.

    `esc` only hides it; the wait itself continues and reports in the
    transcript when it ends.
    """

    def __init__(self, title: str, message: str) -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._finished = False

    def finish(self) -> None:
        """End the wait: close now if on top, else once whatever covers it closes."""
        self._finished = True
        # Not `is_current`: that also holds while a modal above leaves it visible.
        if self.app.screen is self:
            self.dismiss()

    def on_screen_resume(self) -> None:
        if self._finished:
            self.dismiss()

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame"):
            yield Static(self._title, classes="dialog-title", markup=False)
            yield Static(self._message, markup=False)
            yield Static(
                "esc hides this; the result appears in the conversation",
                classes="dialog-hint",
            )
