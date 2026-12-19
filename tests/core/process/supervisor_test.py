import asyncio
import importlib
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from kerkov.core.process.adapter_interface import (
    KillMode,
    ManagedRun,
    TerminationReason,
    WaitResult,
)
from kerkov.core.process.supervisor import (
    CURSOR_POSITION_REPORT,
    DEVICE_ATTRIBUTES_REPORT,
    ProcessSupervisor,
    TerminalQueryAnswerer,
    answer_terminal_queries,
    get_process_supervisor,
)


def _reset_supervisor_singleton():
    importlib.import_module("kerkov.core.process.supervisor")._supervisor = None


def _create_mock_adapter(pid=1234, wait_result=None):
    """Create a mock adapter implementing the ProcessAdapter interface."""
    adapter = MagicMock()
    adapter.pid = pid
    adapter.stdin = MagicMock()
    adapter.on_stdout = MagicMock()
    adapter.on_stderr = MagicMock()
    adapter.wait = AsyncMock(return_value=wait_result or WaitResult(code=0))
    adapter.drain = AsyncMock(return_value=True)
    adapter.kill = MagicMock()
    adapter.dispose = MagicMock()
    return adapter


class TestAnswerTerminalQueries(unittest.TestCase):

    def test_text_without_queries_is_unchanged(self):
        assert answer_terminal_queries("hello world") == ("hello world", [])
        assert answer_terminal_queries("") == ("", [])

    def test_strips_and_answers_cursor_position_queries(self):
        cleaned, replies = answer_terminal_queries("\x1b[6nhello\x1b[?6nworld")
        assert cleaned == "helloworld"
        assert replies == [CURSOR_POSITION_REPORT, CURSOR_POSITION_REPORT]

    def test_strips_and_answers_device_attribute_queries(self):
        cleaned, replies = answer_terminal_queries("\x1b[c\x1b[?1004h\x1b[0c")
        assert cleaned == "\x1b[?1004h"
        assert replies == [DEVICE_ATTRIBUTES_REPORT, DEVICE_ATTRIBUTES_REPORT]

    def test_replies_follow_query_order(self):
        _, replies = answer_terminal_queries("\x1b[c\x1b[6n")
        assert replies == [DEVICE_ATTRIBUTES_REPORT, CURSOR_POSITION_REPORT]

    def test_secondary_device_attributes_and_colors_are_not_queries(self):
        text = "\x1b[>c\x1b[31mred\x1b[0m"
        assert answer_terminal_queries(text) == (text, [])


class TestTerminalQueryAnswerer(unittest.TestCase):

    def test_query_split_across_reads_is_answered_and_stripped(self):
        answerer = TerminalQueryAnswerer()
        assert answerer.feed("prompt\x1b[") == ("prompt", [])
        assert answerer.feed("6nrest") == ("rest", [CURSOR_POSITION_REPORT])

    def test_every_split_point_of_every_query_is_answered(self):
        for query, reply in (
            ("\x1b[6n", CURSOR_POSITION_REPORT),
            ("\x1b[?6n", CURSOR_POSITION_REPORT),
            ("\x1b[c", DEVICE_ATTRIBUTES_REPORT),
            ("\x1b[0c", DEVICE_ATTRIBUTES_REPORT),
        ):
            for cut in range(1, len(query)):
                answerer = TerminalQueryAnswerer()
                first, first_replies = answerer.feed("a" + query[:cut])
                second, second_replies = answerer.feed(query[cut:] + "b")
                assert first + second == "ab", (query, cut)
                assert first_replies + second_replies == [reply], (query, cut)

    def test_a_held_fragment_that_is_not_a_query_is_released_intact(self):
        answerer = TerminalQueryAnswerer()
        first, _ = answerer.feed("red\x1b[0")
        second, replies = answerer.feed("m done")
        assert first + second == "red\x1b[0m done"
        assert replies == []

    def test_flush_releases_a_fragment_left_at_end_of_stream(self):
        answerer = TerminalQueryAnswerer()
        assert answerer.feed("bye\x1b") == ("bye", [])
        assert answerer.flush() == "\x1b"
        assert answerer.flush() == ""

    def test_a_read_after_flush_is_not_held_back(self):
        answerer = TerminalQueryAnswerer()
        answerer.flush()
        assert answerer.feed("late\x1b[") == ("late\x1b[", [])
        assert answerer.flush() == ""


class TestSupervisorSpawnBasics(unittest.TestCase):

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_spawn_pty_mode_returns_managed_run(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        run = asyncio.run(
            supervisor.spawn(command="echo hi", mode="pty", run_id="test01")
        )

        assert isinstance(run, ManagedRun)
        assert run.run_id == "test01"
        assert run.pid == 1234
        assert run.stdio_mode == "pty"
        assert run.stdin is adapter.stdin
        mock_pty_cls.create.assert_awaited_once()

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_spawn_child_mode_skips_pty(self, mock_child_cls):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        run = asyncio.run(
            supervisor.spawn(command="echo hi", mode="child", run_id="test02")
        )

        assert run.run_id == "test02"
        assert run.stdio_mode == "pipe"
        mock_child_cls.create.assert_awaited_once_with(
            "echo hi", cwd=None, env=None, stdin_mode="pipe-open"
        )

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_failure_falls_back_to_child(self, mock_pty_cls, mock_child_cls):
        mock_pty_cls.create = AsyncMock(side_effect=OSError("no pty"))
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        run = asyncio.run(
            supervisor.spawn(command="echo hi", mode="pty", run_id="test03")
        )

        mock_pty_cls.create.assert_awaited_once()
        mock_child_cls.create.assert_awaited_once()
        assert run.pid == 1234
        assert run.stdio_mode == "pipe"

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_spawn_generates_run_id_when_empty(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        run = asyncio.run(supervisor.spawn(command="echo hi", mode="pty"))

        assert len(run.run_id) == 8

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_spawn_registers_in_active(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        run = asyncio.run(
            supervisor.spawn(command="echo hi", mode="pty", run_id="active01")
        )

        assert supervisor.get_active("active01") is run

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_cancel_during_spawn_cleans_up_late_adapter(self, mock_child_cls):
        adapter = _create_mock_adapter()

        async def run_test():
            started = asyncio.Event()
            release = asyncio.Event()

            async def delayed_create(*args, **kwargs):
                started.set()
                await release.wait()
                return adapter

            mock_child_cls.create = AsyncMock(side_effect=delayed_create)
            supervisor = ProcessSupervisor()
            spawn_task = asyncio.create_task(
                supervisor.spawn(
                    command="sleep 999",
                    mode="child",
                    run_id="cancelled-spawn",
                )
            )
            await started.wait()
            spawn_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await spawn_task

            release.set()
            for _ in range(10):
                if adapter.dispose.called:
                    break
                await asyncio.sleep(0)

            assert supervisor.get_active("cancelled-spawn") is None

        asyncio.run(run_test())

        adapter.kill.assert_called_once_with(KillMode.FORCE)
        adapter.dispose.assert_called_once()


class TestSupervisorOutputCallbacks(unittest.TestCase):

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_stdout_callback_invoked_in_child_mode(self, mock_child_cls):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()
        asyncio.run(
            supervisor.spawn(
                command="echo hi",
                mode="child",
                run_id="cb01",
                on_stdout=lambda chunk: received.append(chunk),
            )
        )

        # Get the registered stdout callback and invoke it
        stdout_cb = adapter.on_stdout.call_args[0][0]
        stdout_cb("hello")

        assert received == ["hello"]

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_stderr_callback_invoked(self, mock_child_cls):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()
        asyncio.run(
            supervisor.spawn(
                command="echo hi",
                mode="child",
                run_id="cb02",
                on_stderr=lambda chunk: received.append(chunk),
            )
        )

        stderr_cb = adapter.on_stderr.call_args[0][0]
        stderr_cb("error msg")

        assert received == ["error msg"]

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_stdout_strips_dsr_and_responds(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()
        asyncio.run(
            supervisor.spawn(
                command="echo hi",
                mode="pty",
                run_id="dsr01",
                on_stdout=lambda chunk: received.append(chunk),
            )
        )

        stdout_cb = adapter.on_stdout.call_args[0][0]
        # Chunk with a DSR request embedded
        stdout_cb("output\x1b[6nmore")

        # DSR stripped from user callback
        assert received == ["outputmore"]
        # Auto-responded with CPR
        adapter.stdin.write.assert_called_once_with("\x1b[1;1R")

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_answers_a_query_split_across_reads(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="cmd",
                mode="pty",
                run_id="dsr-split",
                on_stdout=received.append,
            )
            stdout_cb = adapter.on_stdout.call_args[0][0]
            stdout_cb("start\x1b[")
            stdout_cb("cready\x1b")
            return await run.wait()

        result = asyncio.run(run_test())

        adapter.stdin.write.assert_called_once_with(DEVICE_ATTRIBUTES_REPORT)
        # The trailing fragment never completed; it is released at exit.
        assert "".join(received) == "startready\x1b"
        assert result.stdout == "startready\x1b"

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_read_that_lands_after_exit_keeps_its_trailing_fragment(
        self, mock_pty_cls
    ):
        # ConPTY's reader thread is not joined before wait() returns.
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="cmd", mode="pty", run_id="late-read", on_stdout=received.append
            )
            stdout_cb = adapter.on_stdout.call_args[0][0]
            await run.wait()
            stdout_cb("tail\x1b[")

        asyncio.run(run_test())

        assert "".join(received) == "tail\x1b["

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_answers_queries_emitted_before_spawn_returns(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        # ConPTY sends its DA1 query as soon as the reader starts.
        adapter.on_stdout.side_effect = lambda callback: callback("\x1b[c")
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        received = []
        asyncio.run(
            ProcessSupervisor().spawn(
                command="cmd",
                mode="pty",
                run_id="da01",
                on_stdout=received.append,
            )
        )

        adapter.stdin.write.assert_called_once_with(DEVICE_ATTRIBUTES_REPORT)
        assert received == []

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_pty_stdout_no_callback_when_only_dsr(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        received = []
        supervisor = ProcessSupervisor()
        asyncio.run(
            supervisor.spawn(
                command="echo hi",
                mode="pty",
                run_id="dsr02",
                on_stdout=lambda chunk: received.append(chunk),
            )
        )

        stdout_cb = adapter.on_stdout.call_args[0][0]
        stdout_cb("\x1b[6n")

        # Empty string after stripping — callback not invoked
        assert received == []


class TestSupervisorWaitLifecycle(unittest.TestCase):

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_wait_returns_run_exit_on_normal_exit(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="echo hi", mode="pty", run_id="w01")
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.reason == TerminationReason.EXIT
        assert result.exit_code == 0
        assert result.timed_out is False
        adapter.dispose.assert_called_once()

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_wait_detects_signal_exit(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=None, signal=9))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="sleep 999", mode="pty", run_id="w02")
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.reason == TerminationReason.SIGNAL
        assert result.exit_signal == 9

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_wait_removes_from_active(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="echo hi", mode="pty", run_id="w03")
            assert supervisor.get_active("w03") is run
            await run.wait()
            return supervisor.get_active("w03")

        result = asyncio.run(run_test())
        assert result is None

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_wait_collects_stdout_and_stderr(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="echo hi",
                mode="pty",
                run_id="w04",
            )
            # Simulate output before wait
            stdout_cb = adapter.on_stdout.call_args[0][0]
            stderr_cb = adapter.on_stderr.call_args[0][0]
            stdout_cb("line1\n")
            stdout_cb("line2\n")
            stderr_cb("warn\n")
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.stdout == "line1\nline2\n"
        assert result.stderr == "warn\n"
        assert result.output_truncated is False

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_wait_keeps_only_the_newest_output_of_a_long_stream(self, mock_child_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_child_cls.create = AsyncMock(return_value=adapter)
        streamed = []

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="tcpdump",
                mode="child",
                run_id="w05",
                on_stdout=streamed.append,
                max_output_chars=10,
            )
            stdout_cb = adapter.on_stdout.call_args[0][0]
            stderr_cb = adapter.on_stderr.call_args[0][0]
            for index in range(1000):
                stdout_cb(f"packet {index}\n")
            stderr_cb("ok\n")
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.stdout == "packet 999\n"[-10:]
        assert result.stderr == "ok\n"
        assert result.output_truncated is True
        # The live callback still sees everything.
        assert len(streamed) == 1000

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_wait_exception_disposes_and_removes(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        adapter.wait = AsyncMock(side_effect=RuntimeError("boom"))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="bad", mode="pty", run_id="w05")
            with self.assertRaises(RuntimeError):
                await run.wait()

        asyncio.run(run_test())

        adapter.dispose.assert_called_once()
        assert supervisor.get_active("w05") is None

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_cancelled_wait_kills_disposes_and_removes_run(self, mock_pty_cls):
        adapter = _create_mock_adapter()

        async def wait_forever():
            await asyncio.Event().wait()

        adapter.wait = AsyncMock(side_effect=wait_forever)
        mock_pty_cls.create = AsyncMock(return_value=adapter)
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="sleep 999", mode="pty", run_id="cancelled-wait"
            )
            task = asyncio.create_task(run.wait())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(run_test())

        adapter.kill.assert_called_once_with(KillMode.FORCE)
        adapter.dispose.assert_called_once()
        assert supervisor.get_active("cancelled-wait") is None


class TestSupervisorOutputDrain(unittest.TestCase):

    def _run_with_late_output(self, *, drained=True, during_drain=None, **options):
        """Deliver output only after `wait()` has reported the exit."""
        adapter = _create_mock_adapter()

        async def drain():
            on_stdout = adapter.on_stdout.call_args.args[0]
            on_stdout("late ")
            if during_drain is not None:
                await during_drain(supervisor)
            on_stdout("tail")
            return drained

        adapter.drain = AsyncMock(side_effect=drain)
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="scan", mode="pty", run_id="drain", **options
            )
            return await run.wait()

        with patch("kerkov.core.process.supervisor.PtyAdapter") as mock_pty_cls:
            mock_pty_cls.create = AsyncMock(return_value=adapter)
            return asyncio.run(run_test()), adapter

    def test_output_that_follows_the_exit_is_collected(self):
        result, adapter = self._run_with_late_output()

        assert result.stdout == "late tail"
        assert result.reason == TerminationReason.EXIT
        assert result.output_incomplete is False
        adapter.dispose.assert_called_once_with()

    def test_output_cut_off_by_the_drain_limit_is_reported(self):
        result, _ = self._run_with_late_output(drained=False)

        assert result.output_incomplete is True

    def test_timeouts_stop_at_exit_even_if_the_output_takes_longer(self):
        async def outlast_the_timeouts(_):
            await asyncio.sleep(0.15)

        result, adapter = self._run_with_late_output(
            during_drain=outlast_the_timeouts,
            timeout_ms=50,
            no_output_timeout_ms=50,
        )

        assert result.reason == TerminationReason.EXIT
        assert result.timed_out is False
        assert result.duration_ms < 150
        adapter.kill.assert_not_called()

    def test_the_exit_is_signalled_before_the_output_has_drained(self):
        seen = []

        async def note_the_exit(supervisor):
            seen.append(supervisor.get_active("drain").exited.is_set())

        self._run_with_late_output(during_drain=note_the_exit)

        assert seen == [True]

    def test_cancel_reaches_the_adapter_during_the_drain(self):
        async def cancel(supervisor):
            supervisor.cancel("drain")

        result, adapter = self._run_with_late_output(during_drain=cancel)

        assert result.reason == TerminationReason.MANUAL_CANCEL
        adapter.kill.assert_called_once_with(KillMode.FORCE)


class TestSupervisorShutdown(unittest.TestCase):

    def setUp(self):
        self.tree_alive = self._patch("process_tree_alive", return_value=False)
        self.force_kill = self._patch("force_kill_process_tree")

    def _patch(self, name, **kwargs):
        patcher = patch(f"kerkov.core.process.supervisor.{name}", **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_shutdown_kills_live_runs_and_waits_for_them_to_settle(
        self, mock_child_cls
    ):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)
        supervisor = ProcessSupervisor()

        async def run_test():
            exited = asyncio.Event()
            adapter.kill.side_effect = lambda mode: exited.set()

            async def wait_until_killed():
                await exited.wait()
                return WaitResult(code=None, signal=9)

            adapter.wait = wait_until_killed
            run = await supervisor.spawn(command="openvpn", mode="child", run_id="d1")
            # What `exec` does for a daemon: something awaits the exit.
            watcher = asyncio.create_task(run.wait())
            await asyncio.sleep(0)
            stopped = await supervisor.shutdown(timeout_s=2)
            return stopped, watcher.done(), await watcher

        stopped, settled, run_exit = asyncio.run(run_test())

        assert stopped == ["d1"]
        assert settled is True
        assert run_exit.reason == TerminationReason.MANUAL_CANCEL
        adapter.kill.assert_called_once_with(KillMode.FORCE)
        assert supervisor.get_active("d1") is None

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_shutdown_gives_up_after_the_grace_window(self, mock_child_cls):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)
        supervisor = ProcessSupervisor()

        async def run_test():
            await supervisor.spawn(command="stubborn", mode="child", run_id="d2")
            return await supervisor.shutdown(timeout_s=0.01)

        assert asyncio.run(run_test()) == ["d2"]
        adapter.kill.assert_called_once_with(KillMode.FORCE)

    def test_shutdown_without_runs_is_a_no_op(self):
        assert asyncio.run(ProcessSupervisor().shutdown()) == []

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_shutdown_force_kills_a_tree_that_outlives_its_reaped_parent(
        self, mock_child_cls
    ):
        mock_child_cls.create = AsyncMock(return_value=_create_mock_adapter(pid=4242))
        killed = []
        self.tree_alive.side_effect = lambda pid: pid not in killed
        self.force_kill.side_effect = killed.append
        supervisor = ProcessSupervisor()

        async def run_test():
            await supervisor.spawn(command="vpn", mode="child", run_id="d3")
            return await supervisor.shutdown(timeout_s=0.05)

        assert asyncio.run(run_test()) == ["d3"]
        self.force_kill.assert_called_once_with(4242)

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_shutdown_leaves_a_tree_that_exits_in_the_grace_window(
        self, mock_child_cls
    ):
        mock_child_cls.create = AsyncMock(return_value=_create_mock_adapter(pid=4243))
        polls = []
        self.tree_alive.side_effect = lambda pid: polls.append(pid) or len(polls) < 3
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="vpn", mode="child", run_id="d4")
            watcher = asyncio.create_task(run.wait())
            stopped = await supervisor.shutdown(timeout_s=1)
            await watcher
            return stopped

        assert asyncio.run(run_test()) == ["d4"]
        self.force_kill.assert_not_called()

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_shutdown_leaves_the_pid_of_a_run_still_draining_its_output(
        self, mock_pty_cls
    ):
        adapter = _create_mock_adapter(pid=4244)
        stop_reading = asyncio.Event()
        adapter.kill.side_effect = lambda mode: stop_reading.set()

        async def drain():
            await stop_reading.wait()
            return True

        adapter.drain = AsyncMock(side_effect=drain)
        mock_pty_cls.create = AsyncMock(return_value=adapter)
        # Without psutil, Windows judges a tree by whether its pid is alive.
        self.tree_alive.return_value = True
        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="ping", mode="pty", run_id="d5")
            watcher = asyncio.create_task(run.wait())
            await run.exited.wait()
            stopped = await supervisor.shutdown(timeout_s=1)
            return stopped, await watcher

        stopped, run_exit = asyncio.run(run_test())

        assert stopped == ["d5"]
        assert run_exit.exit_code == 0
        adapter.kill.assert_called_once_with(KillMode.FORCE)
        self.force_kill.assert_not_called()


@unittest.skipIf(sys.platform == "win32", "POSIX process groups")
class TestSupervisorShutdownProcessTree(unittest.TestCase):

    def test_shutdown_kills_a_descendant_that_ignores_sigterm(self):
        supervisor = ProcessSupervisor()
        # The subshell ignores SIGTERM and passes that on to sleep; the parent
        # shell exits on SIGTERM, so only the force kill can stop sleep.
        command = "(trap '' TERM; echo started; exec sleep 30) & wait"

        async def run_test():
            started = asyncio.Event()
            loop = asyncio.get_running_loop()
            run = await supervisor.spawn(
                command=command,
                mode="child",
                run_id="tree",
                on_stdout=lambda text: loop.call_soon_threadsafe(started.set),
            )
            await asyncio.wait_for(started.wait(), timeout=10)
            await supervisor.shutdown(timeout_s=0.5)
            return run.pid

        pgid = asyncio.run(run_test())
        with self.assertRaises(ProcessLookupError):
            os.killpg(pgid, 0)


class TestSupervisorCancel(unittest.TestCase):

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_cancel_sends_sigkill(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()
        asyncio.run(supervisor.spawn(command="sleep 999", mode="pty", run_id="c01"))

        supervisor.cancel("c01")

        adapter.kill.assert_called_once_with(KillMode.FORCE)

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_cancel_with_custom_reason(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=None, signal=9))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="sleep 999", mode="pty", run_id="c02")
            supervisor.cancel("c02", TerminationReason.OVERALL_TIMEOUT)
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.reason == TerminationReason.OVERALL_TIMEOUT
        assert result.timed_out is True

    def test_cancel_all_cancels_each_owned_run(self):
        supervisor = ProcessSupervisor()
        first = MagicMock()
        second = MagicMock()
        supervisor._active = {"one": first, "two": second}

        supervisor.cancel_all()

        first.cancel.assert_called_once_with(TerminationReason.MANUAL_CANCEL)
        second.cancel.assert_called_once_with(TerminationReason.MANUAL_CANCEL)

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_cancel_after_settled_is_noop(self, mock_pty_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=0))
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(command="echo hi", mode="pty", run_id="c03")
            await run.wait()  # Settles the run
            # Cancel after settlement — kill should not be called again
            adapter.kill.reset_mock()
            run.cancel(TerminationReason.MANUAL_CANCEL)

        asyncio.run(run_test())

        adapter.kill.assert_not_called()


class TestSupervisorTimeouts(unittest.TestCase):

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_overall_timeout_schedules_call_later(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        loop = asyncio.new_event_loop()
        scheduled = []
        original_call_later = loop.call_later

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled.append(delay)
            return original_call_later(delay, callback, *args, **kwargs)

        loop.call_later = tracking_call_later

        try:
            loop.run_until_complete(
                supervisor.spawn(
                    command="sleep 999",
                    mode="pty",
                    run_id="t01",
                    timeout_ms=5000,
                )
            )
            # 5000ms = 5.0 seconds should be in scheduled delays
            assert 5.0 in scheduled
        finally:
            loop.close()

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_no_timers_when_no_timeouts(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        loop = asyncio.new_event_loop()
        scheduled = []
        original_call_later = loop.call_later

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled.append(delay)
            return original_call_later(delay, callback, *args, **kwargs)

        loop.call_later = tracking_call_later

        try:
            loop.run_until_complete(
                supervisor.spawn(
                    command="echo hi",
                    mode="pty",
                    run_id="t03",
                    timeout_ms=None,
                )
            )
            assert scheduled == []
        finally:
            loop.close()

    @patch("kerkov.core.process.supervisor.PtyAdapter")
    def test_zero_timeout_does_not_schedule(self, mock_pty_cls):
        adapter = _create_mock_adapter()
        mock_pty_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        loop = asyncio.new_event_loop()
        scheduled = []
        original_call_later = loop.call_later

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled.append(delay)
            return original_call_later(delay, callback, *args, **kwargs)

        loop.call_later = tracking_call_later

        try:
            loop.run_until_complete(
                supervisor.spawn(
                    command="echo hi",
                    mode="pty",
                    run_id="t04",
                    timeout_ms=0,
                )
            )
            assert scheduled == []
        finally:
            loop.close()

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_no_output_timeout_schedules_idle_timer(self, mock_child_cls):
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        loop = asyncio.new_event_loop()
        scheduled = []
        original_call_later = loop.call_later

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled.append(delay)
            return original_call_later(delay, callback, *args, **kwargs)

        loop.call_later = tracking_call_later

        try:
            loop.run_until_complete(
                supervisor.spawn(
                    command="sleep 999",
                    mode="child",
                    run_id="idle01",
                    timeout_ms=None,
                    no_output_timeout_ms=15000,
                )
            )
            assert 15.0 in scheduled
        finally:
            loop.close()

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_no_output_timeout_cancellation_marks_run_exit(self, mock_child_cls):
        adapter = _create_mock_adapter(wait_result=WaitResult(code=None, signal=9))
        mock_child_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        async def run_test():
            run = await supervisor.spawn(
                command="curl https://10.255.255.1",
                mode="child",
                run_id="idle03",
                no_output_timeout_ms=10000,
            )
            # Simulate the idle timer firing
            supervisor.cancel("idle03", TerminationReason.NO_OUTPUT_TIMEOUT)
            return await run.wait()

        result = asyncio.run(run_test())

        assert result.reason == TerminationReason.NO_OUTPUT_TIMEOUT
        assert result.timed_out is True
        assert result.no_output_timed_out is True

    @patch("kerkov.core.process.supervisor.ChildAdapter")
    def test_output_resets_idle_timer(self, mock_child_cls):
        """Producing output should cancel and reschedule the no-output timer."""
        adapter = _create_mock_adapter()
        mock_child_cls.create = AsyncMock(return_value=adapter)

        supervisor = ProcessSupervisor()

        loop = asyncio.new_event_loop()
        scheduled = []
        original_call_later = loop.call_later

        def tracking_call_later(delay, callback, *args, **kwargs):
            scheduled.append(delay)
            return original_call_later(delay, callback, *args, **kwargs)

        loop.call_later = tracking_call_later

        try:
            loop.run_until_complete(
                supervisor.spawn(
                    command="long_thing",
                    mode="child",
                    run_id="idle04",
                    timeout_ms=None,
                    no_output_timeout_ms=20000,
                )
            )
            # Initial scheduling
            initial = list(scheduled)
            stdout_cb = adapter.on_stdout.call_args[0][0]

            # Drive an output chunk and let the loop process the
            # threadsafe callback that reschedules the idle timer.
            async def deliver():
                stdout_cb("progress\n")
                await asyncio.sleep(0)

            loop.run_until_complete(deliver())

            # A second 20s delay scheduled after the output chunk.
            assert scheduled.count(20.0) >= 2, (
                f"expected the idle timer to be rescheduled; "
                f"scheduled delays: {scheduled} (initial: {initial})"
            )
        finally:
            loop.close()


class TestGetProcessSupervisor(unittest.TestCase):

    def tearDown(self):
        _reset_supervisor_singleton()

    def test_returns_same_instance(self):
        s1 = get_process_supervisor()
        s2 = get_process_supervisor()
        assert s1 is s2
