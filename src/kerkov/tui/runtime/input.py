"""The TUI's stand-in for the CLI `InputManager`.

Shared code asks `cli.input_manager` for lines, secrets and choices, and uses
it as the turn's interrupt handle. Here questions become dialogs and the
interrupt is an event the app sets on a double `esc`.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Optional

from prompt_toolkit.formatted_text import (
    HTML,
    AnyFormattedText,
    fragment_list_to_text,
    to_formatted_text,
)

from kerkov.core.cancellable_task import InterruptHandle
from kerkov.tui.dialogs import SelectDialog, SelectOption, TextPromptDialog

if TYPE_CHECKING:
    from kerkov.tui.app import KerkovTui


def plain_text(value: AnyFormattedText) -> str:
    """Flatten prompt_toolkit formatted text (including HTML markup)."""
    try:
        formatted = HTML(value) if isinstance(value, str) else value
        return fragment_list_to_text(to_formatted_text(formatted))
    except Exception:
        return str(value)


def _title_from_prompt(prompt: AnyFormattedText, fallback: str) -> str:
    return plain_text(prompt).strip().rstrip(":").strip() or fallback


class TuiInputManager(InterruptHandle):
    def __init__(self) -> None:
        self.interrupt_requested = asyncio.Event()
        self.switcher_requested = asyncio.Event()
        self._app: Optional["KerkovTui"] = None
        self._wake: Optional[Callable[[], None]] = None
        self.status_provider: Optional[Callable[[], Any]] = None

    def attach(
        self, app: "KerkovTui", wake: Optional[Callable[[], None]] = None
    ) -> None:
        self._app = app
        self._wake = wake

    def _require_app(self) -> "KerkovTui":
        if self._app is None:
            raise EOFError("The terminal interface is not running.")
        return self._app

    # Interrupt handle -----------------------------------------------------

    @property
    def is_watching_for_interrupt(self) -> bool:
        return False

    def start_watching_for_interrupt(self) -> None:
        return None

    def stop_watching_for_interrupt(self) -> None:
        return None

    def reset_interrupt(self) -> None:
        self.interrupt_requested.clear()

    def request_interrupt(self) -> None:
        self.interrupt_requested.set()

    def hold_raw_mode(self) -> None:
        return None

    def release_raw_mode(self) -> None:
        return None

    # Prompt-loop hooks the CLI uses ----------------------------------------

    def set_status_provider(self, provider: Optional[Callable[[], Any]]) -> None:
        self.status_provider = provider

    def wake_chat_prompt(self) -> bool:
        if self._wake is None:
            return False
        self._wake()
        return True

    @contextlib.asynccontextmanager
    async def picker_ownership(self) -> AsyncIterator[None]:
        yield

    @contextlib.asynccontextmanager
    async def takeover(self, *, interruptible: bool = False) -> AsyncIterator[None]:
        yield

    # Questions ------------------------------------------------------------

    async def get_line(
        self, prompt: str = "", *, transient: bool = False, wakeable: bool = False
    ) -> str:
        return await self.get_text(prompt)

    async def get_text(self, prompt: str = "", *, default: str = "") -> str:
        result = await self._require_app().dialogs.open(
            TextPromptDialog(_title_from_prompt(prompt, "Input"), default=default)
        )
        if result is None:
            raise KeyboardInterrupt
        return result

    async def get_secret(self, prompt: str = "") -> str:
        result = await self._require_app().dialogs.open(
            TextPromptDialog(
                _title_from_prompt(prompt, "Secret"),
                "Input is masked and is not added to chat history or logs.",
                password=True,
            )
        )
        if result is None:
            raise KeyboardInterrupt
        return result

    async def choose(
        self,
        message: str,
        options: list[tuple[str, AnyFormattedText]],
        *,
        default: Optional[str] = None,
        filter_hint: Optional[str] = None,
        initial_count: Optional[int] = None,
    ) -> Optional[str]:
        return await self._require_app().dialogs.open(
            SelectDialog(
                plain_text(message),
                [SelectOption(value, plain_text(label)) for value, label in options],
                default=default,
                placeholder=filter_hint or "Type to filter",
                match_words=bool(filter_hint),
                initial_count=initial_count,
            )
        )
