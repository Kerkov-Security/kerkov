"""The home footer: the keys that open everything else."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from textual.widgets import Static

from kerkov.tui.slots import HOME_FOOTER, SlotRegistry

if TYPE_CHECKING:
    from textual.app import App

    from kerkov.tui.app import KerkovTui


class HomeStatusLine(Static):
    DEFAULT_CSS = """
    HomeStatusLine {
        color: $text-muted;
        height: 1;
    }
    """


def _home_status(app: "App[object]") -> HomeStatusLine:
    tui = cast("KerkovTui", app)
    hints = (
        f"{tui.direct_key('palette.open')} commands · {tui.leader_key} leader · "
        f"{tui.direct_key('help.show')} help · "
        f"{tui.direct_key('prompt.clear_or_quit')} quit"
    )
    return HomeStatusLine(hints, markup=False)


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_status, order=10, key="home.status")
