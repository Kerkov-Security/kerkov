"""Named places in the layout that features fill with widgets.

A slot is a container; each registered factory adds zero or one widget to it,
in `order`. A factory that raises is contained to its own entry: the slot shows
a one-line error in its place and the rest of the layout is unaffected.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional

from textual.containers import Vertical
from textual.widget import Widget
from textual.widgets import Static

from kerkov.core.logging.logger_factory import get_logger

if TYPE_CHECKING:
    from textual.app import App

logger = get_logger("TuiSlots")

HOME_FOOTER = "home.footer"
PROMPT_STATUS = "prompt.status"
PROMPT_ABOVE = "prompt.above"
SIDEBAR_SECTIONS = "sidebar.sections"
SIDEBAR_FOOTER = "sidebar.footer"
OVERLAY = "overlay"

SLOT_NAMES = (
    HOME_FOOTER,
    PROMPT_STATUS,
    PROMPT_ABOVE,
    SIDEBAR_SECTIONS,
    SIDEBAR_FOOTER,
    OVERLAY,
)

SlotFactory = Callable[["App[Any]"], Optional[Widget]]


@dataclass(frozen=True)
class SlotEntry:
    name: str
    factory: SlotFactory
    order: int = 100
    key: str = ""


class SlotRegistry:
    """Factories per slot, kept sorted by `order` then registration."""

    def __init__(self) -> None:
        self._entries: dict[str, list[SlotEntry]] = {name: [] for name in SLOT_NAMES}

    def register(
        self, slot: str, factory: SlotFactory, *, order: int = 100, key: str = ""
    ) -> None:
        if slot not in self._entries:
            raise ValueError(f"Unknown TUI slot: {slot}")
        entries = self._entries[slot]
        entries.append(SlotEntry(slot, factory, order, key or factory.__name__))
        entries.sort(key=lambda entry: entry.order)

    def entries(self, slot: str) -> list[SlotEntry]:
        return list(self._entries.get(slot, ()))


class SlotError(Static):
    """Shown in place of a widget whose factory failed."""

    DEFAULT_CSS = """
    SlotError {
        color: $error;
        height: auto;
    }
    """


class Slot(Vertical):
    """A container filled from the app's slot registry."""

    DEFAULT_CSS = """
    Slot {
        height: auto;
    }
    """

    def __init__(self, slot_name: str, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.slot_name = slot_name
        self.add_class(f"slot-{slot_name.replace('.', '-')}")

    def on_mount(self) -> None:
        self.rebuild()

    def rebuild(self) -> None:
        """Re-run every factory for this slot."""
        self.remove_children()
        registry: Optional[SlotRegistry] = getattr(self.app, "slots", None)
        if registry is None:
            return
        widgets = [
            widget
            for entry in registry.entries(self.slot_name)
            if (widget := self._build(entry)) is not None
        ]
        if widgets:
            self.mount_all(widgets)

    def _build(self, entry: SlotEntry) -> Optional[Widget]:
        try:
            return entry.factory(self.app)
        except Exception as exc:
            logger.warning(
                f"TUI slot {self.slot_name} entry {entry.key} failed: "
                f"{type(exc).__name__}: {exc}"
            )
            return SlotError(f"⚠ {entry.key} unavailable", markup=False)
