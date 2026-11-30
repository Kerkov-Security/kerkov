"""Session: the transcript on the left, the sidebar on the right."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll

from kerkov.tui.slots import PROMPT_ABOVE, PROMPT_STATUS, Slot
from kerkov.tui.widgets.prompt import PromptBox
from kerkov.tui.widgets.sidebar import Sidebar


class SessionView(Horizontal):
    DEFAULT_CSS = """
    SessionView {
        height: 1fr;
    }
    SessionView #session-main {
        width: 1fr;
        height: 1fr;
        padding: 0 1;
    }
    SessionView #transcript {
        height: 1fr;
    }
    SessionView.narrow #session-main {
        padding: 0;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="session-main"):
            yield VerticalScroll(id="transcript")
            yield Slot(PROMPT_ABOVE)
            yield PromptBox(id="session-prompt")
            yield Slot(PROMPT_STATUS)
        yield Sidebar()

    @property
    def prompt(self) -> PromptBox:
        return self.query_one(PromptBox)

    @property
    def transcript(self) -> VerticalScroll:
        return self.query_one("#transcript", VerticalScroll)

    @property
    def sidebar(self) -> Sidebar:
        return self.query_one(Sidebar)

    def show_sidebar(self, visible: bool) -> None:
        self.sidebar.display = visible
        self.set_class(not visible, "narrow")
