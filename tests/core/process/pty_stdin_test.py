"""Typing order, cancellation and failure for the terminal input the PTYs share."""

import asyncio
import threading
import time

import pytest

from kerkov.core.process.pty_stdin import PtyStdin


class _FakeTerminal(PtyStdin):
    """Records what was typed; writes wait for `release` and fail on `broken`."""

    def __init__(self) -> None:
        super().__init__()
        self.typed: list[str] = []
        self.release = threading.Event()
        self.release.set()

    def _write_terminal(self, data: str) -> bool:
        assert self.release.wait(10)
        if data == "invalid":
            raise UnicodeError("cannot encode")
        if data == "broken":
            return False
        self.typed.append(data)
        return True

    def _send_eof(self) -> None:
        assert self.release.wait(10)
        self.typed.append("EOF")


def test_send_types_the_parts_in_order() -> None:
    terminal = _FakeTerminal()

    assert asyncio.run(terminal.send("id", "\r")) is True
    assert terminal.typed == ["id", "\r"]


def test_a_failed_part_stops_the_rest_and_closes_the_input() -> None:
    terminal = _FakeTerminal()

    assert asyncio.run(terminal.send("broken", "\r")) is False
    assert terminal.write("more") is False
    terminal.close()

    assert terminal.typed == []


def test_an_unexpected_error_reaches_the_caller_and_sends_nothing_more() -> None:
    terminal = _FakeTerminal()

    with pytest.raises(UnicodeError):
        asyncio.run(terminal.send("invalid", "\r"))

    assert terminal.typed == []
    assert asyncio.run(terminal.send("next")) is True


def test_sends_keep_their_order_when_a_waiting_one_is_cancelled() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        first = asyncio.create_task(terminal.send("first", "\r"))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(terminal.send("never", "\r"))
        last = asyncio.create_task(terminal.send("last", "\r"))
        await asyncio.sleep(0.05)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        terminal.release.set()
        assert await asyncio.gather(first, last) == [True, True]

    asyncio.run(scenario())

    assert terminal.typed == ["first", "\r", "last", "\r"]


def test_text_left_by_a_cancelled_send_is_not_joined_to_the_next() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        cancelled = asyncio.create_task(terminal.send("left", "\r"))
        await asyncio.sleep(0.05)
        queued = asyncio.create_task(terminal.send("queued", "\r"))
        await asyncio.sleep(0.05)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        terminal.release.set()

        assert await queued is False
        assert terminal.holds_unsent_text
        assert await terminal.send("\x03", clears_line=True) is True
        assert not terminal.holds_unsent_text
        assert await terminal.send("next", "\r") is True

    asyncio.run(scenario())

    assert terminal.typed == ["left", "\x03", "next", "\r"]


def test_closing_behind_a_stalled_write_does_not_block() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> bool:
        stalled = asyncio.create_task(terminal.send("text", "\r"))
        await asyncio.sleep(0.05)
        started = time.monotonic()
        terminal.close()
        assert time.monotonic() - started < 1
        terminal.release.set()
        return await stalled

    assert asyncio.run(scenario()) is False
    deadline = time.monotonic() + 5
    while "EOF" not in terminal.typed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert terminal.typed == ["text", "EOF"]
