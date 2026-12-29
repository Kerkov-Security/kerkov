"""
Terminal screen emulation for PTY session output.

Interactive programs (REPLs, ssh, vim) redraw the screen in place using
cursor-movement escape sequences. Captured as a flat byte stream and merely
ANSI-stripped, those redraws collapse into unreadable soup — e.g. Python's
PyREPL emits a full ``>>> <line-so-far>`` prompt repaint after every keystroke,
which a regex stripper turns into ``>>> i>>> im>>> imp...``.

This module feeds the raw stream through a real terminal emulator (pyte) so the
cursor moves are applied to a virtual screen and only the resulting *display*
text is surfaced. ``TerminalScreen`` is fed every output chunk and exposes:

  * ``render_full()`` — the whole transcript (scrollback + current screen), for
    ``log`` and finished-session snapshots.
  * ``render_new()`` — the content produced since the previous call, for ``poll``.

``render_new`` relies on the invariant that the live screen sits immediately
after the scrollback history: ``unread_history + screen`` therefore starts at the
same absolute line as the screen shown by the previous poll, so dropping their
longest common prefix yields exactly the new content (correct for both the
scroll and in-place-redraw cases). The scrollback counts its own unread lines,
because its length stops growing once full and restarts when a program clears it.
Erasing the display breaks the invariant for the lines still on it, so those no
longer count as part of the previous screen.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Any, Callable

import pyte  # type: ignore

DEFAULT_COLS = 120
DEFAULT_ROWS = 30
DEFAULT_HISTORY = 5000

logger = logging.getLogger(__name__)


class _Scrollback(deque):
    """Bounded scrollback that counts the lines scrolled in since the last poll.

    It keeps the first `rows` of those it drops: they were on the screen at that
    poll, so only their contents tell whether the poll returned them.
    """

    def __init__(self, maxlen: int, rows: int):
        super().__init__(maxlen=maxlen)
        self._rows = rows
        self._mark_read()

    def _mark_read(self) -> None:
        self.unread = 0
        self.unread_dropped = 0
        self.first_dropped: list[Any] = []

    def append(self, line: Any) -> None:
        if self.unread == self.maxlen:
            if len(self.first_dropped) < self._rows:
                self.first_dropped.append(self[0])
            self.unread_dropped += 1
        else:
            self.unread += 1
        super().append(line)

    def clear(self) -> None:
        super().clear()
        self._mark_read()

    def take_unread(self) -> tuple[list[Any], int, list[Any]]:
        """Return the unread lines, the dropped count and the first lines dropped."""
        lines = [self[i] for i in range(len(self) - self.unread, len(self))]
        taken = lines, self.unread_dropped, self.first_dropped
        self._mark_read()
        return taken


class _Screen(pyte.HistoryScreen):
    """Calls `on_clear` once a program has erased the whole display."""

    on_clear: Callable[[], None] = staticmethod(lambda: None)

    def erase_in_display(self, how: int = 0, *args: Any, **kwargs: Any) -> None:
        from_home = (self.cursor.y, self.cursor.x) == (0, 0)
        super().erase_in_display(how, *args, **kwargs)
        if how in (2, 3) or (how == 0 and from_home):
            self.on_clear()

    def reset(self) -> None:
        super().reset()
        self.on_clear()


class TerminalScreen:
    """A thread-safe pyte-backed terminal emulator for one PTY session."""

    def __init__(
        self,
        cols: int = DEFAULT_COLS,
        rows: int = DEFAULT_ROWS,
        history: int = DEFAULT_HISTORY,
    ):
        self._cols = cols
        self._screen = _Screen(cols, rows, history=history, ratio=0.5)
        self._scrollback = _Scrollback(history, rows)
        self._screen.history = self._screen.history._replace(top=self._scrollback)
        self._screen.on_clear = self._forget_erased_lines
        self._stream = pyte.Stream(self._screen)
        self._lock = threading.Lock()

        self._last_screen: list[str] = []

    def feed(self, data: str) -> None:
        """Apply a raw output chunk to the virtual screen."""
        if not data:
            return
        with self._lock:
            try:
                self._stream.feed(data)
            except Exception:
                logger.exception(
                    "Failed to feed terminal stream chunk (len=%d)", len(data)
                )

    def render_full(self) -> str:
        """Render the full transcript: scrollback history + current screen."""
        with self._lock:
            lines = self._history_lines() + self._screen_lines()
        return "\n".join(_trim_trailing_blank(lines))

    def render_new(self) -> str:
        """
        Render content produced since the previous render_new() call.

        Returns "" when nothing has changed since the last call. Starts with a
        note when more lines scrolled past than the scrollback holds.
        """
        with self._lock:
            unread, dropped, first_dropped = self._scrollback.take_unread()
            screen = self._screen_lines()

            candidate = [_render_row(row, self._cols) for row in unread] + screen
            overlap = _common_prefix_len(self._last_screen[dropped:], candidate)
            # A dropped line was returned only if it still read as the last poll
            # showed it; a program may have overwritten it since.
            returned = sum(
                shown == _render_row(row, self._cols)
                for shown, row in zip(self._last_screen, first_dropped)
            )
            missed = dropped - returned
            self._last_screen = screen

            emitted = candidate[overlap:]
        if missed > 0:
            emitted.insert(0, f"[{missed} earlier lines exceeded the scrollback]")
        return "\n".join(_trim_trailing_blank(emitted))

    def _forget_erased_lines(self) -> None:
        """Keep only the returned lines that scrolled off before the display cleared."""
        scrolled = self._scrollback.unread + self._scrollback.unread_dropped
        self._last_screen = self._last_screen[:scrolled]

    def cursor_follows_text(self) -> bool:
        """Whether the cursor sits after text on its line, as it does at a prompt."""
        with self._lock:
            cursor = self._screen.cursor
            return bool(_render_row(self._screen.buffer[cursor.y], cursor.x).strip())

    def _history_lines(self) -> list[str]:
        return [_render_row(row, self._cols) for row in self._scrollback]

    def _screen_lines(self) -> list[str]:
        return [line.rstrip() for line in self._screen.display]


def _render_row(row: Any, cols: int) -> str:
    """Render one pyte buffer row (a column->Char mapping) to a string."""
    return "".join(row[x].data for x in range(cols)).rstrip()


def _trim_trailing_blank(lines: list[str]) -> list[str]:
    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1
    return lines[:end]


def _common_prefix_len(a: list[str], b: list[str]) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i
