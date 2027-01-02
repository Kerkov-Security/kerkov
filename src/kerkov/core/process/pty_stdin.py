"""Terminal input shared by the PTY adapters."""

from __future__ import annotations

import asyncio
import threading
from abc import abstractmethod
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Optional

from kerkov.core.process.adapter_interface import AdapterStdin


@dataclass(eq=False)
class _Input:
    """One `send` or `close`, typed without anything else in between."""

    parts: tuple[str, ...] = ()
    clears_line: bool = False
    eof: bool = False
    accepted: Future[bool] = field(default_factory=Future)
    # Cancelled after typing it began.
    abandoned: bool = False
    # Requested before the input ahead of it was abandoned.
    predates_stop: bool = False


class PtyStdin(AdapterStdin):
    """Types into a terminal, which blocks its writer while nothing reads it.

    Input waits in a queue that one thread types from, so a blocked terminal
    holds up neither the event loop nor more than that thread. A failed write
    closes the input for good: part of the text may have arrived or still be
    buffered, and later input would be added to it.
    """

    def __init__(self) -> None:
        self._closed = False
        self._bracketed_paste_enabled = False
        self._text_left = False
        self._lock = threading.Lock()
        self._waiting: deque[_Input] = deque()
        self._typing: Optional[_Input] = None
        self._typist_running = False

    @property
    def bracketed_paste_enabled(self) -> bool:
        return self._bracketed_paste_enabled

    @property
    def holds_unsent_text(self) -> bool:
        return self._text_left and not self._closed

    @abstractmethod
    def _write_terminal(self, data: str) -> bool:
        """Write to the terminal; False if it failed."""
        raise NotImplementedError()

    @abstractmethod
    def _write_eof(self) -> bool:
        """Send the terminal's end-of-file; False if it failed."""
        raise NotImplementedError()

    def write(self, data: str) -> bool:
        if self._closed:
            return False
        if not self._write_terminal(data):
            self._closed = True
            return False
        return True

    async def send(
        self, *parts: str, clears_line: bool = False, eof: bool = False
    ) -> bool:
        """Type the parts from another thread; cancelling stops before the next part."""
        entry = _Input(parts, clears_line, eof)
        # A running future ignores cancel(), so the typist can always settle it.
        entry.accepted.set_running_or_notify_cancel()
        self._enqueue(entry)
        try:
            return await asyncio.wrap_future(entry.accepted)
        except asyncio.CancelledError:
            self._withdraw(entry)
            raise

    def close(self) -> None:
        """Send EOF to the terminal, behind any write still in progress."""
        if self._closed:
            return
        self._closed = True
        self._enqueue(_Input(eof=True))

    def _enqueue(self, entry: _Input) -> None:
        with self._lock:
            if not self._typist_running:
                # A daemon thread, so a blocked terminal cannot delay exit.
                threading.Thread(
                    target=self._type_waiting, name="kerkov-pty-input", daemon=True
                ).start()
                self._typist_running = True
            self._waiting.append(entry)

    def _withdraw(self, entry: _Input) -> None:
        """Drop cancelled input, or stop it before its next part if typing began."""
        with self._lock:
            if entry in self._waiting:
                self._waiting.remove(entry)
            elif entry is self._typing:
                entry.abandoned = True
                for later in self._waiting:
                    later.predates_stop = True

    def _type_waiting(self) -> None:
        while True:
            with self._lock:
                if not self._waiting:
                    self._typist_running = False
                    return
                entry = self._typing = self._waiting.popleft()
            try:
                accepted = self._type(entry)
            except Exception as exc:
                entry.accepted.set_exception(exc)
            else:
                entry.accepted.set_result(accepted)

    def _type(self, entry: _Input) -> bool:
        typed = 0
        try:
            # An Enter from before the stop would submit the text it left.
            if self.holds_unsent_text and (
                entry.predates_stop or not entry.clears_line
            ):
                return False
            for part in entry.parts:
                if entry.abandoned or not self.write(part):
                    return False
                typed += 1
            if entry.eof and not entry.abandoned:
                self._closed = True
                return self._write_eof()
            return True
        finally:
            with self._lock:
                self._typing = None
                if typed and (entry.clears_line or entry.abandoned):
                    self._text_left = not entry.clears_line
