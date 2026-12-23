"""The leader chord: one key after it picks a command."""

from __future__ import annotations

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Static

from kerkov.tui.dialogs.help import key_label
from kerkov.tui.dialogs.stack import Dialog
from kerkov.tui.keymap import LeaderMap

LEADER_WIDTH_SHARE = 0.9
LEADER_COLUMN_GAP = 3


def leader_hint(
    leader: str, entries: list[tuple[str, str]], width: int, height: int | None = None
) -> Text:
    """Show every chord, including the leader heading when it fits."""
    if not entries:
        return Text(leader, style="dim")
    cell = max(cell_len(key) + 1 + cell_len(title) for key, title in entries)
    columns = max(1, (width + LEADER_COLUMN_GAP) // (cell + LEADER_COLUMN_GAP))
    rows = (len(entries) + columns - 1) // columns
    text = Text()
    if height is None or rows < height:
        text.append(leader, style="dim")
    for index, (key, title) in enumerate(entries):
        if index % columns == 0:
            if text:
                text.append("\n")
        else:
            text.append(" " * LEADER_COLUMN_GAP)
        text.append(key, style="bold")
        text.append(set_cell_size(f" {title}", cell - cell_len(key)))
    text.rstrip()
    return text


class LeaderDialog(Dialog[str]):
    """Captures the next key and dismisses with the command id it maps to.

    Capturing in a screen, rather than in the focused prompt, keeps the second
    key from being typed into the input.
    """

    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (32, "-wide")]

    DEFAULT_CSS = """
    /* Centred: toasts stack at the bottom right and would cover it there. */
    LeaderDialog {
        align: center middle;
        background: $background 0%;
    }
    LeaderDialog > .dialog-frame {
        width: auto;
        max-width: 90%;
        max-height: 100%;
        padding: 0 2 0 1;
        scrollbar-size-vertical: 1;
    }
    LeaderDialog.-narrow > .dialog-frame {
        padding: 0 1;
    }
    LeaderDialog .dialog-frame > Static {
        width: auto;
        max-width: 100%;
    }
    """

    def __init__(self, leader_map: LeaderMap, leader_key: str) -> None:
        super().__init__()
        self._leader_map = leader_map
        self._leader_key = leader_key

    def _hint(self, columns: int) -> Text:
        entries = [
            (key_label(key), command.title.lower())
            for key, command in self._leader_map.entries()
        ]
        # One left border, three cells of padding and a possible scrollbar.
        width = int(columns * LEADER_WIDTH_SHARE) - 5
        return leader_hint(
            key_label(self._leader_key), entries, width, self.app.size.height
        )

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog-frame", can_focus=False):
            yield Static(self._hint(self.app.size.width))

    def on_resize(self, event: events.Resize) -> None:
        hint = self.query_one_optional(".dialog-frame > Static", Static)
        if hint is not None:
            hint.update(self._hint(event.size.width))

    def on_key(self, event: events.Key) -> None:
        event.stop()
        event.prevent_default()
        if event.key == "escape":
            self.dismiss(None)
            return
        command = self._leader_map.resolve(event.key)
        if command is None and event.key in ("pageup", "pagedown"):
            frame = self.query_one(VerticalScroll)
            if frame.max_scroll_y:
                if event.key == "pageup":
                    frame.scroll_page_up(animate=False)
                else:
                    frame.scroll_page_down(animate=False)
                return
        if command is None:
            self.app.bell()
        self.dismiss(command.id if command else None)
