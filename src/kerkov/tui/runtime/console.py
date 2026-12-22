"""A Rich console whose output becomes transcript notice rows.

Slash-command handlers and the shared CLI code print through `cli.console`.
The TUI host hands them this console, so their existing output appears in the
transcript, rendered natively, without each handler being rewritten.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
from threading import Thread, current_thread
from typing import Any, Iterator, Optional

from rich.console import Console, Group, RenderableType
from rich.errors import MissingStyle, StyleSyntaxError
from rich.style import Style
from rich.text import Text

from kerkov.tui.runtime.store import TranscriptStore

CAPTURE_WIDTH = 100

_STYLE_RESOLVER = Console(file=io.StringIO())


def resolvable_text(text: Text) -> Text:
    """Drop style names Rich cannot resolve.

    Rich renders an unknown style (such as ``[strict|normal]`` printed as
    literal usage text) as unstyled, but Textual's conversion rejects it.
    """

    def known(style: object) -> bool:
        if not isinstance(style, str):
            return True
        try:
            _STYLE_RESOLVER.get_style(style)
        except (MissingStyle, StyleSyntaxError):
            return False
        return True

    if not known(text.style):
        text.style = ""
    text.spans = [span for span in text.spans if known(span.style)]
    return text


def markup_text(message: str, style: str = "") -> Text:
    """Render Rich markup the way the CLI console would, safely for Textual."""
    try:
        text = Text.from_markup(message, style=style)
    except Exception:
        text = Text(message, style=style)
    return resolvable_text(text)


def _writer() -> asyncio.Task[Any] | Thread:
    """Identify the caller even for synchronous prints outside the event loop."""
    try:
        return asyncio.current_task() or current_thread()
    except RuntimeError:
        return current_thread()


class TuiConsole(Console):
    def __init__(self, store: TranscriptStore, width: int = CAPTURE_WIDTH) -> None:
        super().__init__(
            file=io.StringIO(),
            width=width,
            force_terminal=True,
            color_system="truecolor",
            legacy_windows=False,
        )
        self._store = store
        self._dialogs: dict[asyncio.Task[Any] | Thread, list[RenderableType]] = {}

    @contextlib.contextmanager
    def capture_dialog(self) -> Iterator[list[RenderableType]]:
        """Keep dialog output local to the caller across awaits and nested captures."""
        writer = _writer()
        previous = self._dialogs.get(writer)
        captured: list[RenderableType] = []
        self._dialogs[writer] = captured
        try:
            yield captured
        finally:
            if previous is None:
                del self._dialogs[writer]
            else:
                self._dialogs[writer] = previous

    def print(
        self,
        *objects: Any,
        sep: str = " ",
        end: str = "\n",
        style: Optional[str | Style] = None,
        markup: Optional[bool] = None,
        highlight: Optional[bool] = None,
        **_: Any,
    ) -> None:
        renderables = self._collect(objects, sep, style, markup, highlight)
        if not renderables:
            return
        body = renderables[0] if len(renderables) == 1 else Group(*renderables)
        if self._dialogs and (captured := self._dialogs.get(_writer())) is not None:
            captured.append(body)
        else:
            self._store.add_notice(body)

    def _collect(
        self,
        objects: tuple[Any, ...],
        sep: str,
        style: Optional[str | Style],
        markup: Optional[bool],
        highlight: Optional[bool],
    ) -> list[RenderableType]:
        texts: list[str] = []
        renderables: list[RenderableType] = []

        def flush() -> None:
            if texts:
                joined = sep.join(texts)
                if joined.strip():
                    renderables.append(
                        resolvable_text(
                            self.render_str(
                                joined,
                                style=style or "",
                                markup=markup,
                                highlight=bool(highlight),
                            )
                        )
                    )
                texts.clear()

        for obj in objects:
            if isinstance(obj, str):
                texts.append(obj)
            else:
                flush()
                renderables.append(
                    resolvable_text(obj) if isinstance(obj, Text) else obj
                )
        flush()
        return renderables
