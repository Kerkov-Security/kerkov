"""The home footer: the keys that open everything else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rich.cells import cell_len
from textual import events
from textual.widgets import Static

from kerkov.tui.keymap import LEADER_COMMAND_ID, key_hint
from kerkov.tui.slots import HOME_FOOTER, SlotRegistry

if TYPE_CHECKING:
    from textual.app import App


class HomeStatusLine(Static):
    DEFAULT_CSS = """
    HomeStatusLine {
        color: $text-muted;
        height: 1;
    }
    """

    def on_resize(self, event: events.Resize) -> None:
        hints = (
            ("palette.open", "commands"),
            (LEADER_COMMAND_ID, "leader"),
            ("help.show", "help"),
            ("prompt.clear_or_quit", "quit"),
        )
        visible = {
            label: f"{key} {label}"
            for command, label in hints
            if (key := key_hint(self.app, command))
            and cell_len(f"{key} {label}") <= event.size.width
        }
        # Preserve the way to find every shortcut on the smallest screens.
        for label in ("quit", "leader", "commands"):
            if cell_len(" · ".join(visible.values())) <= event.size.width:
                break
            visible.pop(label, None)
        self.update(" · ".join(visible.values()))


def _home_status(app: "App[Any]") -> HomeStatusLine:
    return HomeStatusLine("", markup=False)


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_status, order=10, key="home.status")
