"""The home footer: the keys that open everything else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from textual.widgets import Static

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
        self.update(home_hint_text(getattr(self.app, "leader_key", "ctrl+x")))


def home_hint_text(leader_key: str) -> str:
    return f"ctrl+p commands · {leader_key} leader · f1 help · ctrl+c quit"


def _home_status(app: "App[Any]") -> HomeStatusLine:
    return HomeStatusLine("", markup=False)


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_status, order=10, key="home.status")
