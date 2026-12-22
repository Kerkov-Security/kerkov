"""The home footer: the keys that open everything else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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

    def on_mount(self) -> None:
        hints = (
            ("palette.open", "commands"),
            (LEADER_COMMAND_ID, "leader"),
            ("help.show", "help"),
            ("prompt.clear_or_quit", "quit"),
        )
        self.update(
            " · ".join(
                f"{key} {label}"
                for command, label in hints
                if (key := key_hint(self.app, command))
            )
        )


def _home_status(app: "App[Any]") -> HomeStatusLine:
    return HomeStatusLine("", markup=False)


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_status, order=10, key="home.status")
