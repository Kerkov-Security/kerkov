import asyncio
import functools
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kerkov.core.cancellable_task import InterruptedByUser, run_cancellable
from kerkov.core.process.adapter_interface import (
    AdapterStdin,
    RunExit,
    TerminationReason,
)
from kerkov.core.process.pty_adapter import PtyAdapterStdin
from kerkov.core.process.screen_renderer import TerminalScreen
from kerkov.core.process.session_registry import ProcessSession, SessionRegistry
from kerkov.core.process.supervisor import ProcessSupervisor
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.exec_tool import ExecMode, ExecTool, ExecToolParams
from kerkov.tools.process_tool import (
    DEFAULT_LOG_TAIL_LINES,
    MAX_POLL_WAIT_MS,
    ProcessTool,
    ProcessToolParams,
    _format_duration,
    _resolve_poll_wait_ms,
    _resolve_writable_stdin,
    _truncate,
)


def _create_session(
    session_id: str = "abcd1234",
    command: str = "echo hello",
    backgrounded: bool = True,
    **kwargs,
) -> ProcessSession:
    s = ProcessSession(
        id=session_id,
        command=command,
        started_at=time.time(),
        **kwargs,
    )
    s.backgrounded = backgrounded
    return s


def _create_mock_stdin(spec: Optional[type] = None) -> MagicMock:
    """A stdin that accepts everything and records it in `write`."""
    stdin = MagicMock(spec=spec)
    stdin.write.return_value = True
    stdin.holds_unsent_text = False
    stdin.send = functools.partial(AdapterStdin.send, stdin)
    return stdin


class _StallingPty:
    """A terminal whose next write blocks until `release`; records what it took."""

    def __init__(self) -> None:
        self.typed: list[str] = []
        self.started = threading.Event()
        self.release = threading.Event()

    def write(self, data) -> None:
        self.started.set()
        assert self.release.wait(10)
        self.typed.append(data if isinstance(data, str) else data.decode())

    def sendeof(self) -> None:
        self.typed.append("\x04")


def _create_terminal_session(
    registry: SessionRegistry, *replies: tuple[float, str], session_id: str = "term01"
) -> ProcessSession:
    """A session idle at `$ ` that prints each (delay, chunk) reply after Enter."""
    s = _create_session(session_id=session_id)
    s.screen = TerminalScreen()
    s.stdin = _create_mock_stdin()
    registry.add_session(s)
    registry.append_output(s, "stdout", "$ ")
    registry.drain_display(s)

    def write(data: str) -> bool:
        if data == "\r":
            loop = asyncio.get_running_loop()
            for delay, chunk in replies:
                loop.call_later(delay, registry.append_output, s, "stdout", chunk)
        return True

    s.stdin.write.side_effect = write
    return s


@pytest.mark.parametrize(
    "seconds,expected",
    [(0, "0s"), (59, "59s"), (60, "1m"), (3599, "60m"), (3600, "1.0h")],
)
def test_format_duration(seconds: int, expected: str) -> None:
    assert _format_duration(seconds) == expected


def test_truncate() -> None:
    assert _truncate("hello", 5) == "hello"
    assert _truncate("hello world", 6) == "hello…"


@pytest.mark.parametrize(
    "requested,expected",
    [
        (None, 0),
        (-100, 0),
        (5000, 5000),
        (MAX_POLL_WAIT_MS + 1000, MAX_POLL_WAIT_MS),
    ],
)
def test_resolve_poll_wait_ms_clamps(requested, expected: int) -> None:
    assert _resolve_poll_wait_ms(requested) == expected


class ResolveWritableStdinTest(unittest.TestCase):

    def test_none_session(self):
        result = _resolve_writable_stdin(None, "sid")
        assert result is not None
        assert result.success is False
        assert "No active session" in result.error

    def test_not_backgrounded(self):
        s = _create_session(backgrounded=False)
        result = _resolve_writable_stdin(s, s.id)
        assert result is not None
        assert result.success is False
        assert "not backgrounded" in result.error

    def test_no_stdin(self):
        s = _create_session()
        s.stdin = None
        result = _resolve_writable_stdin(s, s.id)
        assert result is not None
        assert result.success is False
        assert "not writable" in result.error

    def test_valid_session_returns_none(self):
        s = _create_session()
        s.stdin = _create_mock_stdin()
        result = _resolve_writable_stdin(s, s.id)
        assert result is None


class ProcessToolParamsValidationTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()

    def test_valid_list_action(self):
        params = ProcessToolParams(action="list")
        assert self.tool.validate_params(params) is None

    def test_valid_poll_action(self):
        params = ProcessToolParams(action="poll", session_id="abc")
        assert self.tool.validate_params(params) is None

    def test_unknown_action(self):
        params = ProcessToolParams(action="unknown", session_id="abc")
        error = self.tool.validate_params(params)
        assert error is not None
        assert "Unknown action" in error

    def test_missing_session_id_for_non_list(self):
        params = ProcessToolParams(action="poll")
        error = self.tool.validate_params(params)
        assert error is not None
        assert "session_id is required" in error


class ProcessToolListTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_list_empty(self):
        params = ProcessToolParams(action="list")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "No running or recent sessions" in result.output
        assert result.metadata["running_count"] == 0
        assert result.metadata["finished_count"] == 0

    def test_list_running_session(self):
        s = _create_session(session_id="run01", command="sleep 999")
        s.pid = 1234
        self.tool.registry.add_session(s)
        self.tool.registry.mark_backgrounded(s)

        params = ProcessToolParams(action="list")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "run01" in result.output
        assert "running" in result.output
        assert "sleep 999" in result.output
        assert result.metadata["running_count"] == 1

    def test_list_finished_session(self):
        s = _create_session(session_id="fin01", command="echo done")
        self.tool.registry.add_session(s)
        self.tool.registry.mark_exited(
            s, exit_code=0, exit_signal=None, status="completed"
        )

        params = ProcessToolParams(action="list")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "fin01" in result.output
        assert result.metadata["finished_count"] == 1


class ProcessToolPollTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_poll_no_session_found(self):
        params = ProcessToolParams(action="poll", session_id="nonexistent")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No session found" in result.error

    def test_poll_finished_session_with_exit_code(self):
        s = _create_session(session_id="pf01")
        s.aggregated = "output text"
        self.tool.registry.add_session(s)
        self.tool.registry.mark_exited(
            s, exit_code=0, exit_signal=None, status="completed"
        )

        params = ProcessToolParams(action="poll", session_id="pf01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "code 0" in result.output

    def test_poll_finished_session_with_signal(self):
        s = _create_session(session_id="pf02")
        self.tool.registry.add_session(s)
        self.tool.registry.mark_exited(
            s, exit_code=None, exit_signal=9, status="killed"
        )

        params = ProcessToolParams(action="poll", session_id="pf02")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "signal 9" in result.output

    def test_poll_not_backgrounded(self):
        s = _create_session(session_id="pnb01", backgrounded=False)
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="poll", session_id="pnb01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "not backgrounded" in result.error

    def test_poll_running_no_new_output(self):
        s = _create_session(session_id="pr01")
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="poll", session_id="pr01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "no new output" in result.output
        assert "still running" in result.output
        assert result.metadata["status"] == "running"

    def test_poll_running_with_output(self):
        s = _create_session(session_id="pr02")
        self.tool.registry.add_session(s)
        self.tool.registry.append_output(s, "stdout", "hello world\n")

        params = ProcessToolParams(action="poll", session_id="pr02")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "hello world" in result.output
        assert "still running" in result.output

    def test_poll_renders_from_terminal_screen(self):
        """PTY sessions with an emulated screen poll the rendered display."""
        s = _create_session(session_id="ps01")
        s.screen = TerminalScreen()
        self.tool.registry.add_session(s)
        # Per-keystroke prompt repaint that would otherwise become soup.
        for partial in ("p", "pr", "print"):
            self.tool.registry.append_output(s, "stdout", f"\r\x1b[K>>> {partial}")

        params = ProcessToolParams(action="poll", session_id="ps01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert ">>> print" in result.output
        assert ">>> p>>> pr" not in result.output

    def test_poll_classifies_an_exited_session(self):
        for exit_code, status in ((0, "completed"), (3, "failed")):
            with self.subTest(exit_code=exit_code):
                s = _create_session(session_id=f"pe{exit_code}")
                self.tool.registry.add_session(s)
                self.tool.registry.append_output(s, "stdout", "done\n")
                s.exited = True
                s.exit_code = exit_code

                params = ProcessToolParams(action="poll", session_id=s.id)
                result = asyncio.run(self.tool.run(params))

                assert result.success is True
                assert f"Process exited with code {exit_code}." in result.output
                assert result.metadata["status"] == status
                finished = self.tool.registry.get_finished_session(s.id)
                assert finished is not None and finished.status == status

    def test_poll_wait_returns_as_soon_as_the_session_exits(self):
        s = _create_session(session_id="pw01")
        self.tool.registry.add_session(s)

        def finish() -> None:
            s.exit_code = 0
            s.exited = True

        async def scenario():
            asyncio.get_running_loop().call_later(0.05, finish)
            params = ProcessToolParams(
                action="poll", session_id="pw01", timeout=MAX_POLL_WAIT_MS
            )
            return await asyncio.wait_for(self.tool.run(params), timeout=5)

        result = asyncio.run(scenario())

        assert result.metadata["status"] == "completed"


class ProcessToolLogTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_log_no_session(self):
        params = ProcessToolParams(action="log", session_id="nonexistent")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No session found" in result.error

    def test_log_not_backgrounded(self):
        s = _create_session(session_id="lnb01", backgrounded=False)
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="log", session_id="lnb01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "not backgrounded" in result.error

    def test_log_running_session_shows_output(self):
        s = _create_session(session_id="lr01")
        s.aggregated = "line1\nline2\nline3"
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="log", session_id="lr01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "line1" in result.output
        assert "line3" in result.output
        assert result.metadata["total_lines"] == 3

    def test_log_renders_from_terminal_screen(self):
        """log uses the emulated transcript, not the raw byte buffer."""
        s = _create_session(session_id="ls01")
        s.screen = TerminalScreen()
        s.aggregated = "raw soup that should be ignored"
        self.tool.registry.add_session(s)
        self.tool.registry.append_output(s, "stdout", "clean1\r\nclean2\r\n")

        params = ProcessToolParams(action="log", session_id="ls01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "clean1" in result.output
        assert "clean2" in result.output
        assert "raw soup" not in result.output

    def test_log_default_tail(self):
        lines = [f"line{i}" for i in range(DEFAULT_LOG_TAIL_LINES + 50)]
        s = _create_session(session_id="lt01")
        s.aggregated = "\n".join(lines)
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="log", session_id="lt01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "showing last" in result.output
        assert result.metadata["total_lines"] == DEFAULT_LOG_TAIL_LINES + 50

    def test_log_with_offset_and_limit(self):
        lines = [f"line{i}" for i in range(10)]
        s = _create_session(session_id="lo01")
        s.aggregated = "\n".join(lines)
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="log", session_id="lo01", offset=2, limit=3)
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "line2" in result.output
        assert "line4" in result.output
        assert "line5" not in result.output

    def test_log_empty_output(self):
        s = _create_session(session_id="le01")
        s.aggregated = ""
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="log", session_id="le01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "no output yet" in result.output

    def test_log_reports_how_a_finished_session_ended(self):
        s = _create_session(session_id="lf02")
        self.tool.registry.add_session(s)
        self.tool.registry.mark_exited(s, None, None, "failed")

        params = ProcessToolParams(action="log", session_id="lf02")
        result = asyncio.run(self.tool.run(params))
        assert result.metadata["status"] == "failed"

    def test_log_finished_session(self):
        s = _create_session(session_id="lf01")
        s.aggregated = "final output"
        self.tool.registry.add_session(s)
        self.tool.registry.mark_exited(
            s, exit_code=0, exit_signal=None, status="completed"
        )

        params = ProcessToolParams(action="log", session_id="lf01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "final output" in result.output
        assert result.metadata["status"] == "completed"


class ProcessToolWriteTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_write_no_session(self):
        params = ProcessToolParams(action="write", session_id="nonexistent", data="hi")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No active session" in result.error

    def test_write_sends_data(self):
        s = _create_session(session_id="w01")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="write", session_id="w01", data="hello\n")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        s.stdin.write.assert_called_once_with("hello\n")
        assert "6 bytes" in result.output

    def test_write_with_eof(self):
        s = _create_session(session_id="w02")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="write", session_id="w02", data="x", eof=True)
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        s.stdin.write.assert_called_once_with("x")
        s.stdin.close.assert_called_once()
        assert "stdin closed" in result.output

    def test_write_empty_data(self):
        s = _create_session(session_id="w03")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="write", session_id="w03")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        s.stdin.write.assert_called_once_with("")


class ProcessToolSendKeysTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_send_keys_no_session(self):
        params = ProcessToolParams(
            action="send_keys", session_id="nonexistent", keys=["C-c"]
        )
        result = asyncio.run(self.tool.run(params))
        assert result.success is False

    def test_send_keys_ctrl_c(self):
        s = _create_session(session_id="sk01")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="send_keys", session_id="sk01", keys=["C-c"])
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        s.stdin.write.assert_called_once()
        written = s.stdin.write.call_args[0][0]
        assert written == "\x03"  # Ctrl+C

    def test_send_keys_hex_bytes(self):
        s = _create_session(session_id="sk02")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(
            action="send_keys", session_id="sk02", hex_bytes=["0x04"]
        )
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        written = s.stdin.write.call_args[0][0]
        assert written == "\x04"  # Ctrl+D

    def test_send_keys_no_data(self):
        s = _create_session(session_id="sk03")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="send_keys", session_id="sk03")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No key data" in result.error

    def test_send_keys_with_warnings(self):
        s = _create_session(session_id="sk04")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(
            action="send_keys",
            session_id="sk04",
            hex_bytes=["0xZZ"],  # Invalid hex
            keys=["Up"],  # Valid key to produce some data
        )
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "Warnings" in result.output


class ProcessToolPasteTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_paste_no_session(self):
        params = ProcessToolParams(action="paste", session_id="nonexistent", text="hi")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False

    def test_paste_bracketed(self):
        s = _create_session(session_id="p01")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(
            action="paste", session_id="p01", text="import sys", bracketed=True
        )
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        written = s.stdin.write.call_args[0][0]
        assert "\x1b[200~" in written  # Bracketed paste start
        assert "import sys" in written
        assert "\x1b[201~" in written  # Bracketed paste end
        assert "10 chars" in result.output

    def test_paste_unbracketed(self):
        s = _create_session(session_id="p02")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(
            action="paste", session_id="p02", text="hello", bracketed=False
        )
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        written = s.stdin.write.call_args[0][0]
        assert written == "hello"

    def test_paste_empty_text(self):
        s = _create_session(session_id="p03")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="paste", session_id="p03")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No paste text" in result.error

    def test_paste_auto_bracketed_from_pty_stdin(self):
        s = _create_session(session_id="p04")
        mock_pty_stdin = _create_mock_stdin(spec=PtyAdapterStdin)
        mock_pty_stdin.bracketed_paste_enabled = True
        s.stdin = mock_pty_stdin
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="paste", session_id="p04", text="data")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        written = mock_pty_stdin.write.call_args[0][0]
        assert "\x1b[200~" in written
        assert "data" in written
        assert "\x1b[201~" in written

    def test_paste_auto_unbracketed_plain_stdin(self):
        s = _create_session(session_id="p05")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        # bracketed not specified, stdin is not PtyAdapterStdin → unbracketed
        params = ProcessToolParams(action="paste", session_id="p05", text="plain")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        written = s.stdin.write.call_args[0][0]
        assert written == "plain"


class ProcessToolSubmitTest(unittest.TestCase):

    def setUp(self):
        self.tool = ProcessTool()
        self.tool.registry = SessionRegistry(job_ttl_s=60)

    def test_submit_no_session(self):
        params = ProcessToolParams(action="submit", session_id="nonexistent")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False

    def test_submit_sends_cr(self):
        s = _create_session(session_id="sub01")
        s.stdin = _create_mock_stdin()
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="submit", session_id="sub01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        s.stdin.write.assert_called_once_with("\r")
        assert "Submitted" in result.output


class ProcessToolKillTest(unittest.TestCase):

    def setUp(self):
        self.registry = SessionRegistry(job_ttl_s=60)
        self.supervisor = MagicMock()
        self.supervisor.get_active.return_value = None
        self.tool = ProcessTool(
            registry=self.registry,
            supervisor=self.supervisor,
        )

    def test_kill_no_session(self):
        params = ProcessToolParams(action="kill", session_id="nonexistent")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "No active session" in result.error

    def test_kill_not_backgrounded(self):
        s = _create_session(session_id="k01", backgrounded=False)
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="kill", session_id="k01")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "not backgrounded" in result.error

    def test_kill_via_supervisor_cancel(self):
        mock_run = MagicMock()
        self.supervisor.get_active.return_value = mock_run

        s = _create_session(session_id="k02")
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="kill", session_id="k02")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "Termination requested" in result.output
        self.supervisor.cancel.assert_called_once_with("k02")

    @patch("kerkov.tools.process_tool.kill_process_tree")
    def test_kill_fallback_to_pid(self, mock_kill_tree):
        s = _create_session(session_id="k03")
        s.pid = 9999
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="kill", session_id="k03")
        result = asyncio.run(self.tool.run(params))
        assert result.success is True
        assert "Killed" in result.output
        mock_kill_tree.assert_called_once_with(9999)

    def test_kill_no_active_run_and_no_pid(self):
        s = _create_session(session_id="k04")
        s.pid = None
        self.tool.registry.add_session(s)

        params = ProcessToolParams(action="kill", session_id="k04")
        result = asyncio.run(self.tool.run(params))
        assert result.success is False
        assert "Unable to terminate" in result.error


@patch("kerkov.tools.process_tool.OUTPUT_QUIET_SECONDS", 0.1)
class ProcessToolSettleTest(unittest.TestCase):
    """`run` and a waiting `poll` return at a prompt, not at a bare echo."""

    def setUp(self):
        self.registry = SessionRegistry(job_ttl_s=60)
        self.tool = ProcessTool(registry=self.registry, supervisor=MagicMock())

    def _call(self, action: str, **kwargs):
        params = ProcessToolParams(action=action, session_id="term01", **kwargs)
        return asyncio.wait_for(self.tool.run(params), timeout=10)

    def test_poll_returns_when_a_prompt_appears(self):
        s = _create_terminal_session(self.registry)

        async def scenario():
            asyncio.get_running_loop().call_later(
                0.05, self.registry.append_output, s, "stdout", "id\r\nuid=0\r\n$ "
            )
            return await self._call("poll", timeout=MAX_POLL_WAIT_MS)

        result = asyncio.run(scenario())

        assert "uid=0" in result.output
        assert "Process still running. Its output settled" in result.output
        assert result.metadata["status"] == "running"

    def test_poll_without_new_output_waits_for_its_timeout(self):
        _create_terminal_session(self.registry)
        started = time.monotonic()

        result = asyncio.run(self._call("poll", timeout=300))

        assert time.monotonic() - started >= 0.29
        assert "(no new output)" in result.output
        assert "Stopped waiting after 300 ms" in result.output

    def test_poll_without_a_timeout_does_not_wait(self):
        s = _create_terminal_session(self.registry)
        self.registry.append_output(s, "stdout", "partial")

        result = asyncio.run(self._call("poll"))

        assert result.output.endswith("partial\n\nProcess still running.")

    def test_poll_without_an_emulated_screen_waits_for_its_timeout(self):
        """A daemon has no cursor to judge by, and may print in bursts."""
        s = _create_session(session_id="term01")
        self.registry.add_session(s)
        self.registry.append_output(s, "stdout", "listening: ")
        started = time.monotonic()

        result = asyncio.run(self._call("poll", timeout=400))

        assert time.monotonic() - started >= 0.39
        assert "listening:" in result.output

    def test_run_types_the_text_and_returns_its_output(self):
        s = _create_terminal_session(self.registry, (0, "id\r\nuid=0\r\n$ "))

        result = asyncio.run(self._call("run", text="id", timeout=MAX_POLL_WAIT_MS))

        assert [call.args[0] for call in s.stdin.write.call_args_list] == ["id", "\r"]
        assert result.success is True
        assert result.output.startswith("$ id\nuid=0\n$")
        assert result.metadata == {"status": "running", "session_id": "term01"}

    def test_run_honours_the_bracketed_override(self):
        s = _create_terminal_session(self.registry, (0, "\r\n$ "))

        asyncio.run(self._call("run", text="id", bracketed=True))

        assert s.stdin.write.call_args_list[0].args[0] == "\x1b[200~id\x1b[201~"

    def test_run_does_not_return_only_the_echo_of_a_silent_command(self):
        _create_terminal_session(self.registry, (0, "sleep 4\r\n"), (0.6, "woke\r\n$ "))

        result = asyncio.run(self._call("run", text="sleep 4"))

        assert "woke" in result.output

    def test_run_ignores_output_that_was_waiting_before_it_typed(self):
        s = _create_terminal_session(self.registry, (0.4, "id\r\nuid=0\r\n$ "))
        self.registry.append_output(s, "stdout", "\r\nnotice\r\n$ ")
        time.sleep(0.15)

        result = asyncio.run(self._call("run", text="id"))

        assert "notice" in result.output
        assert "uid=0" in result.output

    def test_a_pause_after_partial_output_loses_nothing(self):
        for first, timeout, reason in (
            ("working... ", 5000, "Its output settled"),
            ("first\r\n", 250, "Stopped waiting after 250 ms"),
        ):
            with self.subTest(first=first):
                self.registry.delete_session("term01")
                _create_terminal_session(
                    self.registry, (0, "go\r\n" + first), (0.6, "second\r\n$ ")
                )

                async def scenario():
                    return (
                        await self._call("run", text="go", timeout=timeout),
                        await self._call("poll", timeout=MAX_POLL_WAIT_MS),
                    )

                run, poll = asyncio.run(scenario())

                assert first.strip() in run.output
                assert "second" not in run.output
                assert f"Process still running. {reason}" in run.output
                assert run.metadata["status"] == "running"
                assert "second" in poll.output

    def test_run_has_a_default_wait(self):
        _create_terminal_session(self.registry, (0, "sleep 60\r\n"))

        with patch("kerkov.tools.process_tool.DEFAULT_RUN_WAIT_MS", 200):
            result = asyncio.run(self._call("run", text="sleep 60"))

        assert "Stopped waiting after 200 ms" in result.output

    def test_run_returns_when_the_process_exits(self):
        s = _create_terminal_session(self.registry, (0, "exit 3\r\n"))

        async def scenario():
            asyncio.get_running_loop().call_later(
                0.1, self.registry.mark_exited, s, 3, None, "failed"
            )
            return await self._call("run", text="exit 3", timeout=MAX_POLL_WAIT_MS)

        result = asyncio.run(scenario())

        assert "Process exited with code 3." in result.output
        assert result.metadata["status"] == "failed"

    def test_an_interrupt_ends_the_wait(self):
        _create_terminal_session(self.registry, (0, "sleep 60\r\n"))

        async def scenario():
            interrupt = asyncio.Event()
            asyncio.get_running_loop().call_later(0.1, interrupt.set)
            await run_cancellable(
                self._call("run", text="sleep 60", timeout=MAX_POLL_WAIT_MS), interrupt
            )

        started = time.monotonic()
        with pytest.raises(InterruptedByUser):
            asyncio.run(scenario())
        assert time.monotonic() - started < 5
        assert self.registry.get_session("term01") is not None

    def test_run_rejects_a_session_it_cannot_type_into(self):
        finished = _create_session(session_id="finished")
        self.registry.add_session(finished)
        self.registry.mark_exited(finished, 0, None, "completed")
        pipe = _create_session(session_id="pipe")
        pipe.stdin = _create_mock_stdin()
        self.registry.add_session(pipe)

        for session_id, error in (
            ("missing", "No active session found"),
            ("finished", "has already ended"),
            ("pipe", "not an interactive terminal session"),
        ):
            with self.subTest(session_id=session_id):
                params = ProcessToolParams(
                    action="run", session_id=session_id, text="id"
                )
                result = asyncio.run(self.tool.run(params))
                assert result.success is False
                assert error in result.error
        pipe.stdin.write.assert_not_called()

    def test_run_without_text_sends_nothing(self):
        s = _create_terminal_session(self.registry)

        result = asyncio.run(self._call("run"))

        assert result.success is False
        s.stdin.write.assert_not_called()


class ProcessToolInputTest(unittest.TestCase):
    """Input is confirmed, in order, and typed without holding up the event loop."""

    def setUp(self):
        self.registry = SessionRegistry(job_ttl_s=60)
        self.tool = ProcessTool(registry=self.registry, supervisor=MagicMock())

    def _call(self, action: str, **kwargs):
        params = ProcessToolParams(action=action, session_id="term01", **kwargs)
        return asyncio.wait_for(self.tool.run(params), timeout=10)

    def _terminal_on(self, pty) -> ProcessSession:
        session = _create_terminal_session(self.registry)
        session.stdin = PtyAdapterStdin(pty)
        return session

    def test_run_sends_no_enter_after_the_text_failed(self):
        pty = MagicMock()
        pty.write.side_effect = [OSError("write failed"), None]
        self._terminal_on(pty)

        result = asyncio.run(self._call("run", text="id"))

        assert result.success is False
        assert "stopped accepting input" in result.error
        assert pty.write.call_count == 1

        # Part of the text may have arrived, so a later Enter is refused too.
        assert asyncio.run(self._call("submit")).success is False
        assert pty.write.call_count == 1

    def test_run_on_a_closed_terminal_types_nothing(self):
        pty = MagicMock()
        session = self._terminal_on(pty)
        # Unlike close(), this waits until the EOF has been typed.
        asyncio.run(session.stdin.send(eof=True))
        pty.reset_mock()

        result = asyncio.run(self._call("run", text="id"))

        assert result.success is False
        assert "stopped accepting input" in result.error
        pty.write.assert_not_called()

    def test_run_reports_an_enter_that_failed(self):
        pty = MagicMock()
        pty.write.side_effect = [None, OSError("write failed")]
        self._terminal_on(pty)

        result = asyncio.run(self._call("run", text="id"))

        assert result.success is False
        assert "stopped accepting input" in result.error

    def test_every_input_action_reports_a_failed_write(self):
        for action, arguments in (
            ("paste", {"text": "id"}),
            ("submit", {}),
            ("send_keys", {"keys": ["C-c"]}),
            ("write", {"data": "id", "eof": True}),
        ):
            with self.subTest(action=action):
                self.registry.delete_session("term01")
                session = _create_terminal_session(self.registry)
                session.stdin.write.side_effect = None
                session.stdin.write.return_value = False

                result = asyncio.run(self._call(action, **arguments))

                assert result.success is False
                assert "stopped accepting input" in result.error
                session.stdin.close.assert_not_called()

    def test_stop_during_a_stalled_write_sends_no_enter(self):
        pty = _StallingPty()
        self._terminal_on(pty)

        async def scenario() -> ToolResult:
            beats = 0
            interrupt = asyncio.Event()
            run = asyncio.create_task(
                run_cancellable(self._call("run", text="id"), interrupt)
            )
            while not pty.started.is_set() or beats < 5:
                await asyncio.sleep(0.01)
                beats += 1
            assert not run.done()
            interrupt.set()
            with pytest.raises(InterruptedByUser):
                await asyncio.wait_for(run, timeout=5)
            assert pty.typed == []
            pty.release.set()
            # Queued behind the abandoned text, so it shows what came before it.
            return await self._call("send_keys", keys=["C-c"])

        result = asyncio.run(scenario())

        assert result.success is True
        assert pty.typed == ["id", "\x03"]

    def test_text_left_by_a_stopped_run_is_never_submitted_with_another(self):
        for clear, key in (("send_keys", "\x03"), ("submit", "\r")):
            with self.subTest(cleared_by=clear):
                self.registry.delete_session("term01")
                pty = _StallingPty()
                self._terminal_on(pty)

                async def scenario() -> None:
                    stopped = asyncio.create_task(self._call("run", text="first"))
                    while not pty.started.is_set():
                        await asyncio.sleep(0.01)
                    # Already queued when the first one is stopped.
                    queued = asyncio.create_task(self._call("run", text="second"))
                    await asyncio.sleep(0.05)
                    stopped.cancel()
                    await asyncio.gather(stopped, return_exceptions=True)
                    pty.release.set()

                    for refused in (
                        await queued,
                        await self._call("run", text="third"),
                        await self._call("paste", text="third"),
                        # None of these discards what is already at the prompt.
                        await self._call("send_keys", keys=["Space"]),
                        await self._call("send_keys", literal="third\r"),
                        await self._call("send_keys", keys=["C-c"], literal="third"),
                        await self._call("run", text="third"),
                    ):
                        assert refused.success is False
                        assert "left unsent text" in refused.error
                    assert pty.typed == ["first"]

                    keys = {"keys": ["C-c"]} if clear == "send_keys" else {}
                    assert (await self._call(clear, **keys)).success is True
                    retried = await self._call("run", text="third", timeout=100)
                    assert retried.success is True

                asyncio.run(scenario())

                assert pty.typed == ["first", key, "third", "\r"]

    def test_an_enter_queued_before_stop_does_not_submit_the_stopped_text(self):
        for action, arguments in (("submit", {}), ("send_keys", {"keys": ["Enter"]})):
            with self.subTest(action=action):
                self.registry.delete_session("term01")
                pty = _StallingPty()
                self._terminal_on(pty)

                async def scenario() -> None:
                    interrupt = asyncio.Event()
                    run = asyncio.create_task(
                        run_cancellable(self._call("run", text="one"), interrupt)
                    )
                    while not pty.started.is_set():
                        await asyncio.sleep(0.01)
                    queued = asyncio.create_task(self._call(action, **arguments))
                    await asyncio.sleep(0.05)
                    interrupt.set()
                    with pytest.raises(InterruptedByUser):
                        await run
                    pty.release.set()

                    refused = await queued
                    assert refused.success is False
                    assert "left unsent text" in refused.error
                    assert pty.typed == ["one"]
                    assert (await self._call(action, **arguments)).success is True

                asyncio.run(scenario())

                assert pty.typed == ["one", "\r"]

    def test_queued_input_cannot_overtake_an_eof(self):
        pty = _StallingPty()
        self._terminal_on(pty)

        async def scenario() -> list[ToolResult]:
            write = asyncio.create_task(self._call("write", data="one", eof=True))
            while not pty.started.is_set():
                await asyncio.sleep(0.01)
            run = asyncio.create_task(self._call("run", text="two"))
            await asyncio.sleep(0.05)
            pty.release.set()
            return [await write, await run]

        write, run = asyncio.run(scenario())

        assert write.success is True
        assert run.success is False
        assert "stopped accepting input" in run.error
        assert pty.typed == ["one", "\x04"]

    def test_concurrent_input_does_not_split_a_run(self):
        pty = _StallingPty()
        self._terminal_on(pty)

        async def scenario() -> None:
            run = asyncio.create_task(self._call("run", text="id", timeout=100))
            while not pty.started.is_set():
                await asyncio.sleep(0.01)
            paste = asyncio.create_task(self._call("paste", text="whoami"))
            await asyncio.sleep(0.05)
            pty.release.set()
            await asyncio.gather(run, paste)

        asyncio.run(scenario())

        assert pty.typed == ["id", "\r", "whoami"]

    def test_an_unknown_exit_is_never_reported_as_a_success(self):
        # A PTY watcher that loses the exit code returns neither code nor signal.
        unknown = RunExit(TerminationReason.EXIT, None, None, 1.0, "", "", False)
        for name, wait in (
            ("raised", AsyncMock(side_effect=RuntimeError("lost"))),
            ("returned", AsyncMock(return_value=unknown)),
        ):
            with self.subTest(name):
                self.registry.delete_session("term01")
                session = _create_terminal_session(self.registry, (0, "id\r\n"))
                exec_tool = ExecTool(
                    execution_enabled=True,
                    registry=self.registry,
                    supervisor=MagicMock(),
                )

                async def scenario():
                    run = asyncio.create_task(
                        self._call("run", text="id", timeout=MAX_POLL_WAIT_MS)
                    )
                    await asyncio.sleep(0.1)
                    await exec_tool._finalize_background_run(
                        self.registry, session, MagicMock(wait=wait)
                    )
                    return await run, await self._call("poll")

                run, poll = asyncio.run(scenario())

                finished = self.registry.get_finished_session("term01")
                assert (finished.status, finished.exit_code) == ("failed", None)
                for result in (run, poll):
                    assert "Process exited with an unknown status." in result.output
                    assert "code 0" not in result.output
                    assert result.metadata["status"] == "failed"
                    assert result.metadata["exit_code"] is None

    def test_run_and_poll_report_the_recorded_ending(self):
        for code, signal, status, ending in (
            (3, None, "failed", "Process exited with code 3."),
            (1, None, "killed", "Process exited with code 1."),
            (None, 9, "killed", "Process exited with signal 9."),
            (None, None, "killed", "Process was killed."),
        ):
            with self.subTest(code=code, signal=signal, status=status):
                self.registry.delete_session("term01")
                session = _create_terminal_session(self.registry, (0, "id\r\n"))

                async def scenario():
                    asyncio.get_running_loop().call_later(
                        0.1, self.registry.mark_exited, session, code, signal, status
                    )
                    return await self._call("run", text="id"), await self._call("poll")

                for result in asyncio.run(scenario()):
                    assert ending in result.output
                    assert result.metadata["status"] == status
                    assert result.metadata["exit_code"] == code


_PROMPT_PROGRAM = """
import sys, time
while True:
    line = input("ready> ")
    if line == "fast":
        print("fast-" + "done")
    elif line == "silent":
        time.sleep(1.2)
        print("silent-" + "done")
    elif line == "paused":
        print("first-" + "half", flush=True)
        time.sleep(1.2)
        print("second-" + "half")
    elif line == "ask":
        print("hello", input("Name: "))
    elif line == "quit":
        sys.exit(3)
"""


@pytest.mark.parametrize(
    "steps",
    [
        [("fast", "fast-done"), ("silent", "silent-done")],
        [("paused", "second-half"), ("quit", "Process exited with code 3.")],
        [("ask", "Name:"), ("kerkov", "hello kerkov")],
    ],
    ids=["silent", "paused-then-exit", "asks-for-input"],
)
def test_run_drives_a_real_terminal(steps, tmp_path: Path) -> None:
    program = tmp_path / "prompt.py"
    program.write_text(_PROMPT_PROGRAM, encoding="utf-8")
    registry, supervisor = SessionRegistry(job_ttl_s=60), ProcessSupervisor()
    exec_tool = ExecTool(
        execution_enabled=True, registry=registry, supervisor=supervisor
    )
    tool = ProcessTool(registry=registry, supervisor=supervisor)

    async def scenario() -> None:
        started = await exec_tool.run(
            ExecToolParams(
                command=f'"{sys.executable}" "{program}"', mode=ExecMode.SESSION
            )
        )
        session_id = started.metadata["session_id"]
        assert "action=run" in started.output
        try:
            for text, expected in steps:
                begun = time.monotonic()
                result = await tool.run(
                    ProcessToolParams(
                        action="run", session_id=session_id, text=text, timeout=30_000
                    )
                )
                assert expected in result.output
                assert time.monotonic() - begun < 15
        finally:
            await supervisor.shutdown()

    asyncio.run(scenario())


_CLOSED_STDIN_PROGRAM = """
import os, time
os.close(0)
print("closed", flush=True)
time.sleep(60)
"""


def test_write_reports_a_pipe_that_a_real_child_closed(tmp_path: Path) -> None:
    program = tmp_path / "closed.py"
    program.write_text(_CLOSED_STDIN_PROGRAM, encoding="utf-8")
    registry, supervisor = SessionRegistry(job_ttl_s=60), ProcessSupervisor()
    tool = ProcessTool(registry=registry, supervisor=supervisor)

    async def scenario() -> None:
        closed = asyncio.Event()

        def on_stdout(chunk: str) -> None:
            if "closed" in chunk:
                closed.set()

        # The shell would hold the pipe's read end open as well.
        with patch(
            "kerkov.core.process.child_adapter._create_subprocess",
            lambda argv, command, shell, kwargs: asyncio.create_subprocess_exec(
                sys.executable, str(program), **kwargs
            ),
        ):
            managed = await supervisor.spawn(
                command="ignored", mode="child", run_id="pipe01", on_stdout=on_stdout
            )
        session = _create_session(session_id="pipe01")
        session.stdin = managed.stdin
        registry.add_session(session)
        wait = asyncio.create_task(managed.wait())
        try:
            await asyncio.wait_for(closed.wait(), 30)
            for _ in range(3):
                result = await tool.run(
                    ProcessToolParams(action="write", session_id="pipe01", data="one")
                )
                assert result.success is False
                assert "stopped accepting input" in result.error
        finally:
            await supervisor.shutdown()
            await wait

    asyncio.run(scenario())
