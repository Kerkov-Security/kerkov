"""The dialog stack: modal screens that return a value, `esc` pops one."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Generic, Optional, TypeVar

from textual.binding import Binding
from textual.screen import ModalScreen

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
    Dialog .scrollable > VerticalScroll, Dialog .scrollable > OptionList {
        height: auto;
        max-height: 100%;
    }
    """

    def cancel_value(self) -> Optional[T]:
        return None

    def action_cancel(self) -> None:
        self.dismiss(self.cancel_value())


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
