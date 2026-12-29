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

``render_new`` relies on pyte moving a row object, never copying it, when lines
scroll, so a row is recognized as one the previous poll returned wherever it is
now. ``unread_history + screen`` starts with the returned rows that still read the
same; everything after them is new (correct for both the scroll and
in-place-redraw cases, and when only part of the screen scrolls). The scrollback
counts its own unread lines, because its length stops growing once full and
restarts when a program clears it. Erasing the display replaces its rows, so
output repeated afterwards counts as new.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from itertools import takewhile
from typing import Any, Callable

import pyte  # type: ignore

DEFAULT_COLS = 120
DEFAULT_ROWS = 30
DEFAULT_HISTORY = 5000

logger = logging.getLogger(__name__)


class _Scrollback(deque):
    """Bounded scrollback that counts the lines scrolled in since the last poll.

    `missed` counts those it dropped before any poll returned them.
    """

    def __init__(self, maxlen: int, was_returned: Callable[[Any], bool]):
        super().__init__(maxlen=maxlen)
        self._was_returned = was_returned
        self._mark_read()

    def _mark_read(self) -> None:
        self.unread = 0
        self.missed = 0

    def append(self, line: Any) -> None:
        if self.unread < (self.maxlen or 0):
            self.unread += 1
        # With zero history, the incoming line is itself dropped.
        elif not self._was_returned(self[0] if self.maxlen else line):
            self.missed += 1
        super().append(line)

    def clear(self) -> None:
        super().clear()
        self._mark_read()

    def take_unread(self) -> tuple[list[Any], int]:
        """Return the unread lines and how many more were missed."""
        lines = [self[i] for i in range(len(self) - self.unread, len(self))]
        missed = self.missed
        self._mark_read()
        return lines, missed


class _Screen(pyte.HistoryScreen):
    """Replaces every row once a program has erased the whole display."""

    def erase_in_display(self, how: int = 0, *args: Any, **kwargs: Any) -> None:
        x, y = self.cursor.x, self.cursor.y
        to_end = how == 0 and (x, y) == (0, 0)
        to_start = how == 1 and y == self.lines - 1 and x >= self.columns - 1
        super().erase_in_display(how, *args, **kwargs)
        if how in (2, 3) or to_end or to_start:
            self.buffer.clear()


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
        self._scrollback = _Scrollback(history, self._was_returned)
        self._screen.history = self._screen.history._replace(top=self._scrollback)
        self._stream = pyte.Stream(self._screen)
        self._lock = threading.Lock()

        # The rows on screen at the last poll, by id, with the text they had then.
        # Holding each row keeps its id from being reused.
        self._returned: dict[int, tuple[Any, str]] = {}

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
            unread, missed = self._scrollback.take_unread()
            on_screen = [self._screen.buffer[y] for y in range(self._screen.lines)]
            lines = [_render_row(row, self._cols) for row in unread]
            lines += self._screen_lines()

            overlap = sum(1 for _ in takewhile(self._was_returned, unread + on_screen))
            self._returned = {
                id(row): (row, _render_row(row, self._cols)) for row in on_screen
            }
            emitted = lines[overlap:]
        if missed > 0:
            emitted.insert(0, f"[{missed} earlier lines exceeded the scrollback]")
        return "\n".join(_trim_trailing_blank(emitted))

    def _was_returned(self, row: Any) -> bool:
        """Whether the last poll returned this row as it reads now."""
        returned = self._returned.get(id(row))
        return returned is not None and returned[1] == _render_row(row, self._cols)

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
