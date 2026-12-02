"""The home footer: provider, model and mode on one line."""

from __future__ import annotations

from typing import TYPE_CHECKING

from textual.widgets import Static

from kerkov.tui.slots import HOME_FOOTER, SlotRegistry
from kerkov.tui.status import StatusState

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
        self.watch(self.app, "status", self._show, init=True)

    def _show(self, status: StatusState) -> None:
        self.update(home_status_text(status))


def home_status_text(status: StatusState) -> str:
    return f"{status.model_label} · {status.mode_label} · ctrl+p commands"


def _home_status(app: "App[object]") -> HomeStatusLine:
    return HomeStatusLine("", markup=False)


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_status, order=10, key="home.status")
