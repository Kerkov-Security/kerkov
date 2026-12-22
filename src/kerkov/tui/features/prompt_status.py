"""The line under the prompt: turn state on the left, live counts on the right."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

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


def short_path(path: Optional[str]) -> str:
    if not path:
        return ""
    try:
        home = str(Path.home())
    except RuntimeError:
        return path
    return "~" + path[len(home) :] if path.startswith(home) else path


def status_left(
    status: StatusState, frame: int = 0, *, interrupt_key: str = "esc"
) -> str:
    if status.busy:
        spinner = SPINNER_FRAMES[frame % len(SPINNER_FRAMES)]
        if not interrupt_key:
            return f"{spinner} working"
        if status.interrupt_armed:
            return f"{spinner} {interrupt_key} again to interrupt"
        return f"{spinner} {interrupt_key} interrupt"
    if status.workspace:
        return short_path(status.workspace)
    if status.engagement_id:
        return f"engagement {status.engagement_id}"
    return "new conversation"


def fit_start(text: str, width: int) -> str:
    """`text` cut from its start to fit `width`, keeping the distinctive end."""
    if width <= 0 or len(text) <= width:
        return text
    return "…" + text[len(text) - width + 1 :]


def status_right(status: StatusState, *, palette_key: str = "ctrl+p") -> str:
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
    }
    PromptStatusLine .status-right {
        width: auto;
        margin-left: 2;
    }
    PromptStatusLine.armed .status-left {
        color: $warning;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._frame = 0

    def compose(self) -> ComposeResult:
        yield Static("", classes="status-left", markup=False)
        yield StatusCounts("", classes="status-right", markup=False)

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show, init=True)
        self.set_interval(0.1, self._tick)

    def _tick(self) -> None:
        status: StatusState = self.app.status  # type: ignore[attr-defined]
        if status.busy:
            self._frame += 1
            self._show(status)

    def on_resize(self) -> None:
        self.call_after_refresh(self._show, self.app.status)  # type: ignore[attr-defined]

    def _show(self, status: StatusState) -> None:
        self.set_class(status.interrupt_armed, "armed")
        left_widget = self.query_one(".status-left", Static)
        # A workspace path differs only at its end, where the engagement is.
        left = status_left(
            status, self._frame, interrupt_key=key_hint(self.app, "turn.interrupt")
        )
        left = fit_start(left, left_widget.size.width)
        left_widget.update(Text(left, no_wrap=True, overflow="ellipsis"))
        right = status_right(status, palette_key=key_hint(self.app, "palette.open"))
        self.query_one(".status-right", Static).update(right)


def _prompt_status(app: "App[Any]") -> PromptStatusLine:
    return PromptStatusLine()


def register(slots: SlotRegistry) -> None:
    slots.register(PROMPT_STATUS, _prompt_status, order=10, key="prompt.status")
