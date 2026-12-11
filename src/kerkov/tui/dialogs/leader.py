"""The leader chord: one key after it picks a command."""

from __future__ import annotations

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from kerkov.tui.dialogs.help import key_label
from kerkov.tui.dialogs.stack import Dialog
from kerkov.tui.keymap import LeaderMap

LEADER_WIDTH_SHARE = 0.9
LEADER_COLUMN_GAP = 3


def leader_hint(leader: str, entries: list[tuple[str, str]], width: int) -> Text:
    """The leader key, then every chord in as many columns as `width` holds."""
    text = Text(leader, style="dim")
    if not entries:
        return text
    cell = max(len(key) + 1 + len(title) for key, title in entries)
    columns = max(1, (width + LEADER_COLUMN_GAP) // (cell + LEADER_COLUMN_GAP))
    for index, (key, title) in enumerate(entries):
        if index % columns == 0:
            text.append("\n")
        else:
            text.append(" " * LEADER_COLUMN_GAP)
        text.append(key, style="bold")
        text.append(f" {title}".ljust(cell - len(key)))
    text.rstrip()
    return text


class LeaderDialog(Dialog[str]):
    """Captures the next key and dismisses with the command id it maps to.

    Capturing in a screen, rather than in the focused prompt, keeps the second
    key from being typed into the input.
    """

    DEFAULT_CSS = """
    /* Centred: toasts stack at the bottom right and would cover it there. */
    LeaderDialog {
        align: center middle;
        background: $background 0%;
    }
    LeaderDialog > .dialog-frame {
        width: auto;
        max-width: 90%;
        padding: 0 2;
    }
    LeaderDialog .dialog-frame > Static {
        width: auto;
    }
    """

    def __init__(self, leader_map: LeaderMap, leader_key: str) -> None:
        super().__init__()
        self._leader_map = leader_map
        self._leader_key = leader_key

    def compose(self) -> ComposeResult:
        entries = [
            (key, command.title.lower()) for key, command in self._leader_map.entries()
        ]
        # The frame's share of the screen, less its horizontal padding.
        width = int(self.app.size.width * LEADER_WIDTH_SHARE) - 4
        with Vertical(classes="dialog-frame"):
            yield Static(leader_hint(key_label(self._leader_key), entries, width))

    def on_key(self, event: events.Key) -> None:
        event.stop()
        event.prevent_default()
        if event.key == "escape":
            self.dismiss(None)
            return
        command = self._leader_map.resolve(event.key)
        if command is None:
            self.app.bell()
        self.dismiss(command.id if command else None)
