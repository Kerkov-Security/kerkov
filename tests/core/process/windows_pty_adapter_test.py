import sys

import pytest

if sys.platform != "win32":
    pytest.skip(
        "Windows PTY adapter (pywinpty/ConPTY)",
        allow_module_level=True,
    )

import asyncio
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from winpty import PtyProcess, WinptyError

from kerkov.core.process.adapter_interface import KillMode, WaitResult
from kerkov.core.process.windows_pty_adapter import (
    WindowsPtyAdapter,
    WindowsPtyAdapterStdin,
)


def _create_mock_pty(pid=1234, read_return_value="", exitstatus=0) -> MagicMock:
    mock = MagicMock(spec=PtyProcess)
    mock.pid = pid
    mock.read.return_value = read_return_value
    mock.exitstatus = exitstatus
    return mock


def _create_adapter_reading(*steps) -> tuple[WindowsPtyAdapter, list[str]]:
    """An adapter whose reads are `steps`: text, or seconds of silence.

    Like pywinpty after the child exits, the stream then stays open without EOF.
    """
    pending = list(steps)
    silence = threading.Event()

    def read(_size):
        while pending:
            step = pending.pop(0)
            if isinstance(step, str):
                return step
            time.sleep(step)
        silence.wait(10)
        raise EOFError

    pty = _create_mock_pty()
    pty.read.side_effect = read
    adapter = WindowsPtyAdapter(pty_proc=pty, loop=MagicMock())
    received: list[str] = []
    adapter.on_stdout(received.append)
    return adapter, received


class WindowsPtyAdapterDrainTest(unittest.TestCase):

    def _drain(self, adapter, **limits) -> bool:
        names = {name.upper(): value for name, value in limits.items()}
        module = "kerkov.core.process.windows_pty_adapter"
        with patch.multiple(module, **names):
            drained = asyncio.run(adapter.drain())
        adapter.dispose()
        return drained

    def test_reads_until_the_terminal_goes_quiet(self):
        # Together the gaps outlast the quiet period; singly they do not.
        steps = [part for i in range(20) for part in (0.02, f"line-{i} ")]
        adapter, received = _create_adapter_reading(*steps)

        assert self._drain(adapter, output_quiet_s=0.2) is True

        assert "".join(received).split() == [f"line-{i}" for i in range(20)]

    def test_does_not_wait_for_a_late_eof(self):
        adapter, _ = _create_adapter_reading("done")
        started_at = time.monotonic()

        assert self._drain(adapter, output_quiet_s=0.1) is True

        assert time.monotonic() - started_at < 2

    def test_reports_output_that_never_stops(self):
        steps = [part for _ in range(200) for part in (0.01, "noise")]
        adapter, _ = _create_adapter_reading(*steps)

        assert (
            self._drain(adapter, output_quiet_s=0.5, output_drain_limit_s=0.2) is False
        )

    def test_an_empty_read_is_not_the_end_of_the_output(self):
        adapter, received = _create_adapter_reading("first ", "", "second")

        assert self._drain(adapter, output_quiet_s=0.2) is True

        assert received == ["first ", "second"]

    @patch("kerkov.core.process.windows_pty_adapter.kill_process_tree")
    def test_kill_after_exit_stops_the_drain_without_touching_the_pid(self, tree_kill):
        steps = [part for _ in range(500) for part in (0.01, "noise")]
        adapter, _ = _create_adapter_reading(*steps)
        adapter._settle_wait(WaitResult(code=0))
        started_at = time.monotonic()

        async def drain_then_kill():
            draining = asyncio.create_task(adapter.drain())
            await asyncio.sleep(0.05)
            adapter.kill(KillMode.FORCE)
            return await draining

        assert asyncio.run(drain_then_kill()) is True

        assert time.monotonic() - started_at < 2
        tree_kill.assert_not_called()
        adapter._pty.terminate.assert_not_called()


class WindowsPtyAdapterStdinTest(unittest.TestCase):

    def test_write_passes_str_through(self):
        pty = _create_mock_pty()
        stdin = WindowsPtyAdapterStdin(pty)

        pty.write.return_value = 0  # what pywinpty returns for a full write

        assert stdin.write("hello world") is True

        pty.write.assert_called_once_with("hello world")

    def test_write_reports_a_failure(self):
        for error in (OSError("closed"), EOFError("closed"), WinptyError("closed")):
            with self.subTest(error=type(error).__name__):
                pty = _create_mock_pty()
                pty.write.side_effect = error
                stdin = WindowsPtyAdapterStdin(pty)

                assert stdin.write("hello") is False

    def test_send_types_an_eof(self):
        pty = _create_mock_pty()
        stdin = WindowsPtyAdapterStdin(pty)

        assert asyncio.run(stdin.send(eof=True)) is True

        pty.sendeof.assert_called_once()

    def test_a_failed_eof_is_reported(self):
        pty = _create_mock_pty()
        pty.sendeof.side_effect = WinptyError("closed")
        stdin = WindowsPtyAdapterStdin(pty)

        assert asyncio.run(stdin.send(eof=True)) is False

    def test_close_after_an_eof_sends_no_other(self):
        pty = _create_mock_pty()
        stdin = WindowsPtyAdapterStdin(pty)

        asyncio.run(stdin.send(eof=True))
        pty.sendeof.reset_mock()
        stdin.close()

        pty.sendeof.assert_not_called()

    def test_write_after_close_is_noop(self):
        pty = _create_mock_pty()
        stdin = WindowsPtyAdapterStdin(pty)

        asyncio.run(stdin.send(eof=True))
        pty.write.reset_mock()
        assert stdin.write("foo") is False

        pty.write.assert_not_called()


class WindowsPtyAdapterTest(unittest.TestCase):

    @patch("kerkov.core.process.windows_pty_adapter.PtyProcess")
    @patch("kerkov.core.process.windows_pty_adapter.PTY")
    def test_create_uses_verbatim_cmd_cmdline(self, mock_pty_cls, mock_ptyprocess_cls):
        mock_pty = MagicMock()
        mock_pty_cls.return_value = mock_pty
        mock_ptyprocess_cls.return_value = _create_mock_pty()

        adapter = asyncio.run(WindowsPtyAdapter.create("echo hello"))
        try:
            cmdline = mock_pty.spawn.call_args.kwargs["cmdline"]
            assert '/d /s /c "echo hello"' in cmdline
        finally:
            adapter.dispose()

    @patch("kerkov.core.process.windows_pty_adapter.PtyProcess")
    @patch("kerkov.core.process.windows_pty_adapter.PTY")
    def test_create_preserves_explicitly_empty_env(
        self,
        mock_pty_cls,
        mock_ptyprocess_cls,
    ):
        mock_pty = MagicMock()
        mock_pty_cls.return_value = mock_pty
        mock_ptyprocess_cls.return_value = _create_mock_pty()

        adapter = asyncio.run(WindowsPtyAdapter.create("echo hello", env={}))
        try:
            self.assertEqual(mock_pty.spawn.call_args.kwargs["env"], "\0")
        finally:
            adapter.dispose()

    @patch("kerkov.core.process.windows_pty_adapter.PtyProcess")
    @patch("kerkov.core.process.windows_pty_adapter.PTY")
    def test_create_passes_dimensions(self, mock_pty_cls, mock_ptyprocess_cls):
        mock_pty_cls.return_value = MagicMock()
        mock_ptyprocess_cls.return_value = _create_mock_pty()

        adapter = asyncio.run(WindowsPtyAdapter.create("echo hi", cols=200, rows=50))
        try:
            mock_pty_cls.assert_called_once_with(200, 50)
        finally:
            adapter.dispose()

    def test_on_stdout_delivers_str_output(self):
        pty = _create_mock_pty()
        pty.read.side_effect = ["hello world", EOFError]
        adapter = WindowsPtyAdapter(pty_proc=pty, loop=MagicMock())

        received = []
        adapter.on_stdout(received.append)
        adapter._reader_thread.join(timeout=1)

        assert received == ["hello world"]

    def test_wait_returns_exit_code_without_signal(self):
        pty = _create_mock_pty(exitstatus=42)
        loop = asyncio.new_event_loop()
        adapter = WindowsPtyAdapter(pty_proc=pty, loop=loop)

        adapter._start_exit_watcher()
        result = loop.run_until_complete(adapter.wait())

        assert result.code == 42
        assert result.signal is None
        adapter.dispose()
        loop.close()

    @patch("kerkov.core.process.windows_pty_adapter.kill_process_tree")
    def test_kill_force_uses_tree_kill_and_terminate(self, mock_tree_kill):
        pty = _create_mock_pty(pid=99)
        adapter = WindowsPtyAdapter(pty_proc=pty, loop=MagicMock())

        adapter.kill(KillMode.FORCE)

        mock_tree_kill.assert_called_once_with(99)
        pty.terminate.assert_called_with(force=True)

    def test_kill_graceful_calls_terminate(self):
        pty = _create_mock_pty(pid=99)
        adapter = WindowsPtyAdapter(pty_proc=pty, loop=MagicMock())

        adapter.kill(KillMode.GRACEFUL)

        pty.terminate.assert_called_once_with(force=False)

    def test_dispose_settles_pending_wait(self):
        pty = _create_mock_pty()
        loop = asyncio.new_event_loop()
        adapter = WindowsPtyAdapter(pty_proc=pty, loop=loop)

        adapter.dispose()
        result = loop.run_until_complete(adapter.wait())

        assert result.code is None
        assert result.signal is None
        loop.close()


if __name__ == "__main__":
    unittest.main()
