"""Home: the logo and the prompt, centred, with a one-line status footer."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Center, Vertical
from textual.widgets import Static

from kerkov.tui.slots import HOME_FOOTER, Slot
from kerkov.tui.widgets.prompt import PromptBox

LOGO = r"""
 _  __         _
| |/ /___ _ __| | _______   __
| ' // _ \ '__| |/ / _ \ \ / /
| . \  __/ |  |   < (_) \ V /
|_|\_\___|_|  |_|\_\___/ \_/
""".strip("\n")

EXPERIMENTAL_NOTE = (
    "experimental terminal interface · --interface cli for the classic CLI"
)


class HomeView(Vertical):
    DEFAULT_CSS = """
    HomeView {
        align: center middle;
        height: 1fr;
    }
    HomeView .home-logo {
        color: $mode-accent;
        width: auto;
        text-style: bold;
    }
    HomeView .home-note {
        color: $text-muted;
        width: auto;
        margin: 1 0 2 0;
    }
    HomeView #home-column {
        width: 76;
        max-width: 100%;
        height: auto;
    }
    HomeView Slot {
        margin-top: 1;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="home-column"):
            with Center():
                yield Static(LOGO, classes="home-logo", markup=False)
            with Center():
                yield Static(EXPERIMENTAL_NOTE, classes="home-note", markup=False)
            yield PromptBox(id="home-prompt")
            yield Slot(HOME_FOOTER)

    @property
    def prompt(self) -> PromptBox:
        return self.query_one(PromptBox)
