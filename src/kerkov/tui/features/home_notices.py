"""Startup notices on the home view, so a provider warning is not missed."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Optional

from rich.console import Group
from textual.widgets import Static

from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import NoticeRow, StoreEvent, TranscriptStore
from kerkov.tui.slots import HOME_FOOTER, SlotRegistry

if TYPE_CHECKING:
    from textual.app import App

MAX_HOME_NOTICES = 4


class HomeNotices(Static):
    DEFAULT_CSS = """
    HomeNotices {
        height: auto;
        margin-top: 1;
        color: $text-muted;
    }
    """

    def __init__(self, store: TranscriptStore) -> None:
        super().__init__("")
        self._store = store
        self._unsubscribe: Optional[Callable[[], None]] = None

    def on_mount(self) -> None:
        self._unsubscribe = self._store.subscribe(self._on_event)
        self._show()

    def on_unmount(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()

    def _on_event(self, event: StoreEvent) -> None:
        if event.name in ("row.added", "transcript.cleared"):
            self._show()

    def _show(self) -> None:
        notices = [row for row in self._store.rows if isinstance(row, NoticeRow)]
        recent = notices[-MAX_HOME_NOTICES:]
        self.display = bool(recent)
        bodies = [
            markup_text(row.body) if isinstance(row.body, str) else row.body
            for row in recent
        ]
        self.update(Group(*bodies))


def _home_notices(app: "App[Any]") -> Optional[HomeNotices]:
    store = getattr(app, "store", None)
    return HomeNotices(store) if store is not None else None


def register(slots: SlotRegistry) -> None:
    slots.register(HOME_FOOTER, _home_notices, order=20, key="home.notices")
