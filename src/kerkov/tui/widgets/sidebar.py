"""The session sidebar: a column of slot-provided sections."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import VerticalScroll

from kerkov.tui.slots import SIDEBAR_FOOTER, SIDEBAR_SECTIONS, Slot

SIDEBAR_WIDTH = 40
SIDEBAR_PADDING_X = 2
SIDEBAR_CONTENT_WIDTH = SIDEBAR_WIDTH - 2 * SIDEBAR_PADDING_X
# The sidebar shows automatically when the terminal leaves a comfortable
# reading width beside it.
SIDEBAR_AUTO_MIN_WIDTH = 110


class Sidebar(VerticalScroll):
    DEFAULT_CSS = f"""
    Sidebar {{
        width: {SIDEBAR_WIDTH};
        height: 1fr;
        padding: 1 {SIDEBAR_PADDING_X};
        background: $panel;
    }}
    Sidebar > Slot > * {{
        margin-bottom: 1;
    }}
    """

    def compose(self) -> ComposeResult:
        yield Slot(SIDEBAR_SECTIONS)
        yield Slot(SIDEBAR_FOOTER)


def sidebar_visible(preference: str, width: int) -> bool:
    """`show`/`hide` are explicit; `auto` follows the terminal width."""
    if preference == "show":
        return True
    if preference == "hide":
        return False
    return width >= SIDEBAR_AUTO_MIN_WIDTH
