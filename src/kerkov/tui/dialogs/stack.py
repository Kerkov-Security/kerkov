"""The dialog stack: modal screens that return a value, `esc` pops one."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Generic, Optional, TypeVar

from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Static

if TYPE_CHECKING:
    from textual.app import App

T = TypeVar("T")


class Dialog(ModalScreen[Optional[T]], Generic[T]):
    """Base for every dialog; `esc` dismisses it with its cancel value."""

    BINDINGS = [Binding("escape", "cancel", "Close", show=False)]

    DEFAULT_CSS = """
    Dialog {
        align: center middle;
        background: $background 60%;
    }
    Dialog > .dialog-frame {
        width: 72;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        background: $surface;
        border-left: thick $primary;
    }
    Dialog .dialog-title {
        text-style: bold;
        margin-bottom: 1;
    }
    Dialog .dialog-hint {
        color: $text-muted;
        margin-top: 1;
    }
    Dialog .scrollable > .dialog-title, Dialog .scrollable > .dialog-header {
        dock: top;
    }
    Dialog .scrollable > .dialog-hint {
        dock: bottom;
    }
    Dialog .scrollable > VerticalScroll {
        height: auto;
        max-height: 100%;
    }
    """

    _finished = False

    def cancel_value(self) -> Optional[T]:
        return None

    def action_cancel(self) -> None:
        self.dismiss(self.cancel_value())

    def finish(self) -> None:
        """Cancel from outside: now if on top, else once whatever covers it closes."""
        self._finished = True
        # Not `is_current`: that also holds while a modal above leaves it visible.
        if self.app.screen is self:
            self.action_cancel()

    def on_screen_resume(self) -> None:
        if self._finished:
            self.action_cancel()


class FormDialog(Dialog[T]):
    """Keep the controls focused while the operator pages through a long prompt."""

    VERTICAL_BREAKPOINTS = [(0, "-short"), (18, "-regular")]
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (46, "-wide")]
    BINDINGS = [
        Binding("pageup", "page_prompt(-1)", show=False),
        Binding("pagedown", "page_prompt(1)", show=False),
    ]

    DEFAULT_CSS = """
    FormDialog .dialog-controls {
        dock: bottom;
    }
    FormDialog.-short > .dialog-frame, FormDialog.-narrow > .dialog-frame {
        max-height: 100%;
        padding: 0 1;
    }
    FormDialog.-short .dialog-title, FormDialog.-short .dialog-hint {
        margin: 0;
    }
    """

    def description(self, title: str, message: str) -> VerticalScroll:
        lines = [Static(title, classes="dialog-title", markup=False)]
        if message:
            lines.append(Static(message, markup=False))
        body = VerticalScroll(*lines)
        body.can_focus = False
        return body

    def action_page_prompt(self, direction: int) -> None:
        body = self.query_one(VerticalScroll)
        if direction < 0:
            body.scroll_page_up(animate=False)
        else:
            body.scroll_page_down(animate=False)


class DialogStack:
    """Opens dialogs on an app and awaits their results."""

    def __init__(self, app: "App[Any]") -> None:
        self._app = app

    @property
    def depth(self) -> int:
        return sum(1 for screen in self._app.screen_stack if isinstance(screen, Dialog))

    @property
    def top(self) -> Optional[Dialog[object]]:
        screen = self._app.screen
        return screen if isinstance(screen, Dialog) else None

    async def open(self, dialog: Dialog[T]) -> Optional[T]:
        """Push `dialog` and wait until it is dismissed."""
        future: asyncio.Future[Optional[T]] = asyncio.get_running_loop().create_future()

        def _resolve(result: Optional[T]) -> None:
            if not future.done():
                future.set_result(result)

        await self._app.push_screen(dialog, _resolve)
        return await future

    async def replace(self, dialog: Dialog[T]) -> Optional[T]:
        """Close the top dialog, if any, and open `dialog` in its place."""
        top = self.top
        if top is not None:
            await top.dismiss(top.cancel_value())
        return await self.open(dialog)

    async def clear(self) -> None:
        """Close every open dialog, top first, each with its cancel value."""
        while (top := self.top) is not None:
            await top.dismiss(top.cancel_value())
