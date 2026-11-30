"""The leader chord: one key after it picks a command."""

from __future__ import annotations

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

from kerkov.tui.dialogs.help import key_label
from kerkov.tui.dialogs.stack import Dialog
from kerkov.tui.keymap import LeaderMap


class LeaderDialog(Dialog[str]):
    """Captures the next key and dismisses with the command id it maps to.

    Capturing in a screen, rather than in the focused prompt, keeps the second
    key from being typed into the input.
    """

    DEFAULT_CSS = """
    LeaderDialog {
        align: center bottom;
        background: $background 0%;
    }
    LeaderDialog > .dialog-frame {
        width: auto;
        max-width: 90%;
        margin-bottom: 4;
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
        entries = "  ".join(
            f"[b]{key}[/b] {command.title.lower()}"
            for key, command in self._leader_map.entries()
        )
        with Vertical(classes="dialog-frame"):
            yield Static(f"[dim]{key_label(self._leader_key)}[/dim]  {entries}")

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
