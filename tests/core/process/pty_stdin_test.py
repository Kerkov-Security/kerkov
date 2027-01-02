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
        self.eof_fails = False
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

    def _write_eof(self) -> bool:
        assert self.release.wait(10)
        if self.eof_fails:
            return False
        self.typed.append("EOF")
        return True


def _typist_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "kerkov-pty-input"]


def _wait_for_typists() -> None:
    for thread in _typist_threads():
        thread.join(10)
        assert not thread.is_alive()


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


def test_an_enter_queued_before_the_stop_does_not_submit_the_text_it_left() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        stopped = asyncio.create_task(terminal.send("left", "\r"))
        await asyncio.sleep(0.05)
        before = asyncio.create_task(terminal.send("\r", clears_line=True))
        await asyncio.sleep(0.05)
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)
        # The terminal is still stalled, so this waits behind both.
        after = asyncio.create_task(terminal.send("\r", clears_line=True))
        await asyncio.sleep(0.05)
        terminal.release.set()

        assert await before is False
        assert await after is True

    asyncio.run(scenario())

    assert terminal.typed == ["left", "\r"]


def test_cancelled_input_does_not_wait_behind_a_blocked_write() -> None:
    _wait_for_typists()
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        first = asyncio.create_task(terminal.send("first", "\r"))
        await asyncio.sleep(0.05)
        for _ in range(8):
            queued = asyncio.create_task(terminal.send("never", "\r"))
            await asyncio.sleep(0.01)
            queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
        assert len(_typist_threads()) == 1
        assert not terminal._waiting
        terminal.release.set()
        assert await first is True
        assert await terminal.send("last") is True

    asyncio.run(scenario())
    _wait_for_typists()

    assert terminal.typed == ["first", "\r", "last"]


def test_queued_input_cannot_land_between_a_write_and_its_eof() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        write = asyncio.create_task(terminal.send("one", eof=True))
        await asyncio.sleep(0.05)
        queued = asyncio.create_task(terminal.send("two", "\r"))
        await asyncio.sleep(0.05)
        terminal.release.set()
        assert await asyncio.gather(write, queued) == [True, False]

    asyncio.run(scenario())

    assert terminal.typed == ["one", "EOF"]


def test_a_write_stopped_before_its_eof_sends_none() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        write = asyncio.create_task(terminal.send("one", eof=True))
        await asyncio.sleep(0.05)
        write.cancel()
        await asyncio.gather(write, return_exceptions=True)
        terminal.release.set()
        assert await terminal.send("\x03", clears_line=True) is True

    asyncio.run(scenario())

    assert terminal.typed == ["one", "\x03"]


def test_a_failed_eof_is_reported() -> None:
    terminal = _FakeTerminal()
    terminal.eof_fails = True

    assert asyncio.run(terminal.send("one", eof=True)) is False
    assert asyncio.run(terminal.send("two")) is False

    assert terminal.typed == ["one"]


def test_a_stopped_terminal_that_then_fails_does_not_ask_to_be_cleared() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    async def scenario() -> None:
        stopped = asyncio.create_task(terminal.send("left", "\r"))
        await asyncio.sleep(0.05)
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)
        terminal.release.set()
        assert await terminal.send("broken", clears_line=True) is False

    asyncio.run(scenario())

    assert not terminal.holds_unsent_text


def test_closing_a_stalled_terminal_does_not_block() -> None:
    terminal = _FakeTerminal()
    terminal.release.clear()

    started = time.monotonic()
    terminal.close()
    assert time.monotonic() - started < 1
    assert terminal.write("more") is False

    terminal.release.set()
    _wait_for_typists()
    assert terminal.typed == ["EOF"]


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
    _wait_for_typists()
    assert terminal.typed == ["text", "EOF"]
