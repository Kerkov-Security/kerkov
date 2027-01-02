"""Exercise terminal ownership with real POSIX terminal settings."""

import asyncio
import contextlib
import os
import unittest
from unittest.mock import MagicMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.output import DummyOutput

from kerkov.cli.input_manager import InputManager
from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.core.cancellable_task import InterruptedByUser, run_interruptible
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.tools.ansible_tool import AnsibleTool


@unittest.skipUnless(os.name == "posix", "requires a POSIX pseudo-terminal")
class RawModePTYTest(unittest.TestCase):
    def setUp(self):
        import termios

        from prompt_toolkit.input.vt100 import Vt100Input

        self.termios = termios
        self.master, self.slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, self.slave)
        self.original = termios.tcgetattr(self.slave)
        self.addCleanup(termios.tcsetattr, self.slave, termios.TCSANOW, self.original)
        stdin = os.fdopen(os.dup(self.slave), "r")
        self.addCleanup(stdin.close)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("sys.stdin", stdin))
        # TERM=dumb uses a different prompt_toolkit application internally.
        stack.enter_context(patch.dict(os.environ, {"TERM": "xterm-256color"}))
        stack.enter_context(
            create_app_session(input=Vt100Input(stdin), output=DummyOutput())
        )
        self.manager = InputManager(MagicMock())

    async def _wait_for_prompt(self):
        async def _ready():
            while not self.manager._transient_session.app.is_running:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(_ready(), timeout=2.0)

    def _assert_prompt_mode(self):
        flags = self.termios.tcgetattr(self.slave)[3]
        self.assertFalse(flags & self.termios.ICANON)
        self.assertFalse(flags & self.termios.ECHO)
        self.assertFalse(flags & self.termios.ISIG)

    def _assert_terminal_settings(self, expected):
        actual = self.termios.tcgetattr(self.slave)
        expected = list(expected)
        # macOS sets PENDIN when tcsetattr restores canonical input, even if
        # the saved settings lack it. This kernel-maintained retype flag is
        # not a mode owned by InputManager. Compare all other settings exactly.
        pendin = getattr(self.termios, "PENDIN", 0)
        actual[3] &= ~pendin
        expected[3] &= ~pendin
        self.assertEqual(actual, expected)

    async def _exercise_prompt(self, *, finish_turn=True, cancel=False, picker=False):
        manager = self.manager
        manager.hold_raw_mode()
        held_settings = self.termios.tcgetattr(self.slave)

        async def _prompt():
            ownership = manager.picker_ownership if picker else manager.takeover
            async with ownership():
                return await manager.get_line("Choice: ", transient=True)

        prompt = asyncio.create_task(_prompt())
        try:
            await self._wait_for_prompt()
            self._assert_prompt_mode()
            if finish_turn:
                # Same cleanup as get_response, while an agent still owns stdin.
                manager.stop_watching_for_interrupt()
                manager.release_raw_mode()

            self._assert_prompt_mode()
            if cancel:
                prompt.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await prompt
            else:
                typed = asyncio.Event()
                buffer = manager._transient_session.default_buffer
                buffer.on_text_changed += lambda _: typed.set()
                os.write(self.master, b"1")
                await asyncio.wait_for(typed.wait(), timeout=2.0)
                self.assertEqual(buffer.text, "1")
                os.write(self.master, b"\r")
                self.assertEqual(await asyncio.wait_for(prompt, timeout=2.0), "1")

            await asyncio.wait_for(manager.wait_for_terminal(), timeout=2.0)
            self._assert_terminal_settings(
                self.original if finish_turn else held_settings
            )
            if not finish_turn:
                manager.release_raw_mode()
                self._assert_terminal_settings(self.original)
        finally:
            prompt.cancel()
            await asyncio.gather(prompt, return_exceptions=True)
            manager.stop_watching_for_interrupt()
            manager.release_raw_mode()

    async def _hold_under_open_prompt(self, *, finish_turn_first):
        manager = self.manager

        async def _approval():
            async with manager.takeover():
                return await manager.get_line("Approve? ", transient=True)

        prompt = asyncio.create_task(_approval())
        try:
            await self._wait_for_prompt()
            # A turn starting while the approval already owns stdin.
            manager.hold_raw_mode()
            self._assert_prompt_mode()
            if finish_turn_first:
                manager.stop_watching_for_interrupt()
                manager.release_raw_mode()

            os.write(self.master, b"y\r")
            self.assertEqual(await asyncio.wait_for(prompt, timeout=2.0), "y")
            await asyncio.wait_for(manager.wait_for_terminal(), timeout=2.0)

            if not finish_turn_first:
                flags = self.termios.tcgetattr(self.slave)[3]
                self.assertFalse(flags & self.termios.ICANON)
                self.assertFalse(flags & self.termios.ECHO)
                self.assertTrue(flags & self.termios.ISIG)
                manager.stop_watching_for_interrupt()
                manager.release_raw_mode()
            self._assert_terminal_settings(self.original)
        finally:
            prompt.cancel()
            await asyncio.gather(prompt, return_exceptions=True)
            manager.stop_watching_for_interrupt()
            manager.release_raw_mode()

    def test_turn_end_preserves_an_open_approval_until_answered(self):
        asyncio.run(self._exercise_prompt())

    def test_cancelled_approval_restores_the_terminal_after_turn_end(self):
        asyncio.run(self._exercise_prompt(cancel=True))

    def test_approval_during_a_turn_keeps_cbreak_held(self):
        asyncio.run(self._exercise_prompt(finish_turn=False))

    def test_turn_end_preserves_a_picker_until_it_releases_stdin(self):
        asyncio.run(self._exercise_prompt(picker=True))

    def test_turn_started_under_an_approval_holds_cbreak_once_answered(self):
        asyncio.run(self._hold_under_open_prompt(finish_turn_first=False))

    def test_turn_started_and_ended_under_an_approval_leaves_the_tty_alone(self):
        asyncio.run(self._hold_under_open_prompt(finish_turn_first=True))

    async def _workflow_approval(self, answer: bytes, *, reason: bytes = b""):
        manager = self.manager
        helper = ToolApprovalCliHelper(manager)

        async def approve():
            result = await helper.get_tool_usage_approval(
                AnsibleTool(), {"playbook": "approved.yml"}, ApprovalMode.STRICT
            )
            self.assertTrue(manager.is_watching_for_interrupt)
            return result

        manager.hold_raw_mode()
        prompt = asyncio.create_task(run_interruptible(approve(), manager))
        try:
            await self._wait_for_prompt()
            self.assertFalse(manager.is_watching_for_interrupt)
            self._assert_prompt_mode()
            app = manager._transient_session.app
            choice = app.future
            os.write(self.master, answer)
            if reason:
                async with asyncio.timeout(5):
                    while not app.is_running or app.future is choice:
                        await asyncio.sleep(0.01)
                self.assertFalse(manager.is_watching_for_interrupt)
                os.write(self.master, reason)
            return await asyncio.wait_for(prompt, timeout=5.0)
        finally:
            prompt.cancel()
            await asyncio.gather(prompt, return_exceptions=True)
            manager.stop_watching_for_interrupt()
            manager.release_raw_mode()
            self._assert_terminal_settings(self.original)

    def test_workflow_approval_reads_the_first_answer_without_a_competing_watcher(self):
        # A terminal may reply to prompt_toolkit's cursor report request first.
        result = asyncio.run(self._workflow_approval(b"\x1b[39;1R1\r"))
        self.assertTrue(result.approved)

    def test_workflow_approval_still_handles_escape(self):
        with self.assertRaises(InterruptedByUser):
            asyncio.run(self._workflow_approval(b"\x1b"))
        self.assertTrue(self.manager.interrupt_requested.is_set())

    def test_workflow_approval_still_handles_ctrl_c(self):
        with self.assertRaises(InterruptedByUser):
            asyncio.run(self._workflow_approval(b"\x03"))
        self.assertTrue(self.manager.interrupt_requested.is_set())

    def test_escape_skips_the_reason_without_reversing_the_denial(self):
        result = asyncio.run(self._workflow_approval(b"2\r", reason=b"draft\x1b"))
        self.assertFalse(result.approved)
        self.assertIsNone(result.user_message)
        self.assertFalse(self.manager.interrupt_requested.is_set())

    def test_ctrl_c_still_interrupts_the_optional_reason(self):
        with self.assertRaises(InterruptedByUser):
            asyncio.run(self._workflow_approval(b"2\r", reason=b"\x03"))
        self.assertTrue(self.manager.interrupt_requested.is_set())
