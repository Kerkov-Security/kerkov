"""The line under the prompt: turn state on the left, live counts on the right."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from rich.cells import cell_len
from rich.segment import Segment
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal
from textual.widgets import Static

from kerkov.tui.keymap import key_hint
from kerkov.tui.slots import PROMPT_STATUS, SlotRegistry
from kerkov.tui.status import StatusState
from kerkov.tui.widgets.tools.registry import SPINNER_FRAMES

if TYPE_CHECKING:
    from textual.app import App

STATUS_GAP = 2
MIN_PATH_CELLS = 16


def short_path(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        relative = Path(path).relative_to(Path.home())
    except (RuntimeError, ValueError):
        return path
    return str(Path("~") / relative)


def status_left(
    status: StatusState,
    frame: int = 0,
    *,
    interrupt_key: str = "esc",
    width: Optional[int] = None,
) -> str:
    if status.busy:
        spinner = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
        if not interrupt_key:
            return f"{spinner} working"
        action = "again to interrupt" if status.interrupt_armed else "interrupt"
        hint = f"{spinner} {interrupt_key} {action}"
        if width is not None and cell_len(hint) > width:
            return f"{interrupt_key} again" if status.interrupt_armed else interrupt_key
        return hint
    if status.workspace:
        return short_path(status.workspace)
    if status.engagement_id:
        return f"engagement {status.engagement_id}"
    return "new conversation"


def fit_start(text: str, width: int) -> str:
    """`text` cut from its start to fit `width`, keeping the distinctive end."""
    length = cell_len(text)
    if width <= 0 or length <= width:
        return text
    tail = Segment(text).split_cells(length - width + 1)[1].text
    # Rich pads a split wide character. Preserve real spaces in the path.
    if not text.endswith(tail):
        tail = tail.removeprefix(" ")
    return "…" + tail


def status_right(
    status: StatusState, *, palette_key: str = "ctrl+p", width: Optional[int] = None
) -> str:
    parts: list[str] = []
    if status.agents_running:
        n = status.agents_running
        parts.append(f"{n} agent{'' if n == 1 else 's'}")
    if status.processes_running:
        n = status.processes_running
        parts.append(f"{n} process{'' if n == 1 else 'es'}")
    pct = status.context_pct
    if pct is not None and status.context_tokens:
        parts.append(f"{pct}% context")
    cost = status.summary.cost
    if cost is not None:
        parts.append(cost.removesuffix(" spent"))
    if palette_key:
        parts.append(f"{palette_key} commands")
    if width is not None:
        while parts and cell_len(" · ".join(parts)) > width:
            parts.pop()
    return " · ".join(parts)


class StatusCounts(Static):
    """The right-hand counts; a click opens the activity drawer (`ctrl+x a`)."""

    async def on_click(self) -> None:
        await self.app.run_action("toggle_activity")


class PromptStatusLine(Horizontal):
    DEFAULT_CSS = """
    PromptStatusLine {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    PromptStatusLine .status-left {
        width: 1fr;
        height: 1;
    }
    PromptStatusLine .status-right {
        width: auto;
    }
    PromptStatusLine.armed .status-left {
        color: $warning;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._frame = 0
        self._counts: Optional[str] = None

    def compose(self) -> ComposeResult:
        yield Static("", classes="status-left", markup=False)
        counts = StatusCounts("", classes="status-right", markup=False)
        counts.styles.margin = (0, 0, 0, STATUS_GAP)
        yield counts

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show, init=True)
        self.set_interval(0.1, self._tick)

    def _tick(self) -> None:
        status: StatusState = self.app.status  # type: ignore[attr-defined]
        if status.busy:
            self._frame += 1
            self._show(status)

    def on_resize(self) -> None:
        self._show(self.app.status)  # type: ignore[attr-defined]

    def _show(self, status: StatusState) -> None:
        self.set_class(status.interrupt_armed, "armed")
        # The hidden session has no width until its first layout.
        width = self.size.width or None
        left = status_left(
            status,
            self._frame,
            interrupt_key=key_hint(self.app, "turn.interrupt"),
            width=width,
        )
        # Reserve the interrupt hint or the distinctive end of a workspace path.
        reserve = cell_len(left) if status.busy else min(cell_len(left), MIN_PATH_CELLS)
        right = status_right(
            status,
            palette_key=key_hint(self.app, "palette.open"),
            width=width - reserve - STATUS_GAP if width is not None else None,
        )
        if right != self._counts:
            self._counts = right
            counts = self.query_one(".status-right", Static)
            counts.display = bool(right)
            counts.update(right)
        if not status.busy and width is not None:
            available = width - (cell_len(right) + STATUS_GAP if right else 0)
            left = fit_start(left, available)
        # Every spinner frame lands here, and a layout measures the whole mounted
        # transcript. The stylesheet fixes this line's size, so repaint only.
        self.query_one(".status-left", Static).update(
            Text(left, no_wrap=True, overflow="ellipsis"), layout=False
        )


def _prompt_status(app: "App[Any]") -> PromptStatusLine:
    return PromptStatusLine()


def register(slots: SlotRegistry) -> None:
    slots.register(PROMPT_STATUS, _prompt_status, order=10, key="prompt.status")
