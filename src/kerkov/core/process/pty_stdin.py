"""Terminal input shared by the PTY adapters."""

from __future__ import annotations

import asyncio
import threading
from abc import abstractmethod
from concurrent.futures import Future, wait
from typing import Callable, Optional

from kerkov.core.process.adapter_interface import AdapterStdin


class PtyStdin(AdapterStdin):
    """Types into a terminal, which blocks its writer while nothing reads it.

    A failed write closes the input for good: part of the text may have arrived
    or still be buffered, and later input would be added to it.
    """

    def __init__(self) -> None:
        self._closed = False
        self._bracketed_paste_enabled = False
        self._last_job: Optional[Future[bool]] = None

    @property
    def bracketed_paste_enabled(self) -> bool:
        return self._bracketed_paste_enabled

    @abstractmethod
    def _write_terminal(self, data: str) -> bool:
        """Write to the terminal; False if it failed."""
        raise NotImplementedError()

    @abstractmethod
    def _send_eof(self) -> None:
        """Send the terminal's end-of-file, ignoring failures."""
        raise NotImplementedError()

    def write(self, data: str) -> bool:
        if self._closed:
            return False
        if not self._write_terminal(data):
            self._closed = True
            return False
        return True

    async def send(self, *parts: str, clears_line: bool = False) -> bool:
        """Type the parts from another thread; cancelling stops before the next part."""
        abandoned = threading.Event()

        def type_parts() -> bool:
            # Checked here, as an earlier send can be cancelled while this one waits.
            if self.holds_unsent_text and not clears_line:
                return False
            typed = 0
            for part in parts:
                if abandoned.is_set() or not self.write(part):
                    break
                typed += 1
            if clears_line and typed:
                self.holds_unsent_text = False
            elif abandoned.is_set() and typed:
                self.holds_unsent_text = True
            return typed == len(parts)

        job = self._run_in_order(type_parts)
        try:
            return await asyncio.wrap_future(job)
        finally:
            abandoned.set()

    def close(self) -> None:
        """Send EOF to the terminal, behind any write still in progress."""
        if self._closed:
            return
        self._closed = True
        if self._last_job is None or self._last_job.done():
            self._send_eof()
            return

        def send_eof() -> bool:
            self._send_eof()
            return True

        self._run_in_order(send_eof)

    def _run_in_order(self, job: Callable[[], bool]) -> Future[bool]:
        """Run `job` after the earlier ones, on a thread that cannot delay exit."""
        previous = self._last_job
        current: Future[bool] = Future()
        # A running future ignores cancel(), so later jobs still wait for this one.
        current.set_running_or_notify_cancel()
        self._last_job = current

        def work() -> None:
            if previous is not None:
                wait([previous])
            try:
                current.set_result(job())
            except Exception as exc:
                current.set_exception(exc)

        threading.Thread(target=work, name="kerkov-pty-input", daemon=True).start()
        return current
