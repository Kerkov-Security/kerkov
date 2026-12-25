"""Tests for InputManager."""

import asyncio
import io
import os
import signal
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.history import DummyHistory
from prompt_toolkit.input import DummyInput
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from kerkov.cli.choice_styles import (
    ACTIVE_CHOICE_STYLE,
    SELECTED_CHOICE_STYLE,
)
from kerkov.cli.input_manager import (
    _POSIX_TTY_AVAILABLE,
    CTRL_C_EXIT_SENTINEL,
    CTRL_C_EXIT_WINDOW_SECONDS,
    TAKEOVER_SENTINEL,
    WAKE_SENTINEL,
    InputManager,
    classify_watch_byte,
)


def _create_mock_console():
    return MagicMock()


class NoConsoleTest(unittest.TestCase):
    """Captured output on Windows, where a prompt has nobody to answer it."""

    def test_every_prompt_reports_end_of_input(self) -> None:
        with patch(
            "kerkov.cli.input_manager._lacks_windows_console", return_value=True
        ):
            manager = InputManager(_create_mock_console())

        for prompt in (manager.get_line, manager.get_secret, manager.get_text):
            with self.subTest(prompt=prompt.__name__):
                with self.assertRaises(EOFError):
                    asyncio.run(prompt("Key: "))

    def test_no_prompt_opens_the_windows_console(self) -> None:
        with patch(
            "kerkov.cli.input_manager._lacks_windows_console", return_value=True
        ):
            manager = InputManager(_create_mock_console())

        for session in manager._sessions:
            self.assertIsInstance(session.input, DummyInput)


class InputManagerTest(unittest.TestCase):
    """Tests for InputManager."""

    def setUp(self):
        # InputManager builds a prompt_toolkit PromptSession in __init__. Run
        # the tests inside an app session with a dummy output / pipe input so
        # construction never probes a real terminal — prompt_toolkit's Windows
        # backend otherwise raises NoConsoleScreenBufferError under a
        # redirected/headless stdout (and CI runners have no console).
        self._pipe_input = create_pipe_input()
        self._pipe_input.__enter__()
        self._app_session = create_app_session(
            input=self._pipe_input, output=DummyOutput()
        )
        self._app_session.__enter__()

    def tearDown(self):
        self._app_session.__exit__(None, None, None)
        self._pipe_input.__exit__(None, None, None)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_reset_interrupt_clears_event(self):
        im = InputManager(_create_mock_console())
        im.interrupt_requested.set()
        self.assertTrue(im.interrupt_requested.is_set())
        im.reset_interrupt()
        self.assertFalse(im.interrupt_requested.is_set())

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_get_line_calls_prompt_async(self, mock_patch_stdout):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im._session.prompt_async = AsyncMock(return_value="hello")

        result = self._run(im.get_line("<b>Prompt:</b> "))
        self.assertEqual(result, "hello")
        im._session.prompt_async.assert_called_once()

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_get_line_raises_keyboard_interrupt_for_ctrl_c_sentinel(
        self, mock_patch_stdout
    ):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im._session.prompt_async = AsyncMock(return_value=CTRL_C_EXIT_SENTINEL)

        with self.assertRaises(KeyboardInterrupt):
            self._run(im.get_line("<b>Prompt:</b> "))

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_get_secret_uses_password_input(self, mock_patch_stdout):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im._session.prompt_async = AsyncMock()
        im._secret_session.prompt_async = AsyncMock(return_value="secret-value")

        result = self._run(im.get_secret("<b>API key:</b> "))

        self.assertEqual(result, "secret-value")
        im._session.prompt_async.assert_not_awaited()
        im._secret_session.prompt_async.assert_awaited_once()
        self.assertTrue(
            im._secret_session.prompt_async.await_args.kwargs["is_password"]
        )
        self.assertIsInstance(im._secret_session.history, DummyHistory)

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_get_text_uses_no_history_setup_session(
        self,
        mock_patch_stdout,
    ):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()
        im = InputManager(_create_mock_console())
        im._setup_session.prompt_async = AsyncMock(
            return_value="http://ollama.example:11434"
        )

        result = self._run(
            im.get_text(
                "<b>Ollama server URL:</b> ",
                default="http://localhost:11434",
            )
        )

        self.assertEqual(result, "http://ollama.example:11434")
        prompt_kwargs = im._setup_session.prompt_async.await_args.kwargs
        self.assertEqual(prompt_kwargs["default"], "http://localhost:11434")
        self.assertIsInstance(im._setup_session.history, DummyHistory)

    @patch("kerkov.cli.input_manager.ChoiceInput")
    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_choose_uses_interactive_arrow_key_selector(
        self,
        mock_patch_stdout,
        mock_choice_input,
    ):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()
        selector = mock_choice_input.return_value
        selector.prompt_async = AsyncMock(return_value="ollama")
        im = InputManager(_create_mock_console())

        result = self._run(
            im.choose(
                "Select provider",
                [("gemini", "Gemini"), ("ollama", "Ollama")],
                default="gemini",
            )
        )

        self.assertEqual(result, "ollama")
        selector.prompt_async.assert_awaited_once()
        choice_kwargs = mock_choice_input.call_args.kwargs
        self.assertTrue(choice_kwargs["mouse_support"])
        self.assertEqual(choice_kwargs["default"], "gemini")
        self.assertIn("↑/↓", choice_kwargs["bottom_toolbar"])
        self.assertIn(
            ("selected-option", SELECTED_CHOICE_STYLE),
            choice_kwargs["style"].style_rules,
        )
        self.assertIn(
            ("active-choice", ACTIVE_CHOICE_STYLE),
            choice_kwargs["style"].style_rules,
        )
        self.assertIn(
            ("selected-option active-choice", ACTIVE_CHOICE_STYLE),
            choice_kwargs["style"].style_rules,
        )

    @patch("kerkov.cli.input_manager.ChoiceInput")
    def test_choose_returns_none_when_cancelled(self, mock_choice_input):
        selector = mock_choice_input.return_value
        selector.prompt_async = AsyncMock(side_effect=KeyboardInterrupt)
        im = InputManager(_create_mock_console())

        result = self._run(im.choose("Select provider", [("gemini", "Gemini")]))

        self.assertIsNone(result)

    @patch("kerkov.cli.input_manager.ChoiceInput")
    def test_choose_claims_the_terminal(self, mock_choice_input):
        im = InputManager(_create_mock_console())

        async def _choose():
            self.assertTrue(im.is_switcher_active)
            self.assertFalse(im._terminal_free.is_set())
            return "gemini"

        mock_choice_input.return_value.prompt_async = AsyncMock(side_effect=_choose)

        result = self._run(im.choose("Provider", [("gemini", "Gemini")]))

        self.assertEqual(result, "gemini")
        self.assertFalse(im.is_switcher_active)
        self.assertTrue(im._terminal_free.is_set())

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_start_watching_installs_sigint_handler_for_ctrl_c_interrupt(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        im = InputManager(_create_mock_console())

        im.start_watching_for_interrupt()

        mock_getsignal.assert_called_once_with(signal.SIGINT)
        mock_signal.assert_called_once_with(signal.SIGINT, im._handle_sigint)

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_stop_watching_restores_previous_sigint_handler(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        im = InputManager(_create_mock_console())

        im.start_watching_for_interrupt()
        im.stop_watching_for_interrupt()

        self.assertEqual(
            mock_signal.call_args_list[-1].args,
            (signal.SIGINT, signal.SIG_DFL),
        )
        self.assertFalse(im._sigint_handler_installed)

    def test_sigint_handler_requests_interrupt_like_escape(self):
        console = _create_mock_console()
        im = InputManager(console)
        im._watching = True

        im._handle_sigint(signal.SIGINT, None)

        self.assertTrue(im.interrupt_requested.is_set())
        self.assertFalse(im._watching)
        console.print.assert_called_once_with("\n[dim][interrupted][/dim]")

    def test_first_ctrl_c_clears_typed_input_without_exiting(self):
        console = _create_mock_console()
        im = InputManager(console)
        buffer = Buffer()
        buffer.text = "typed input"

        should_exit = im.handle_prompt_ctrl_c(buffer)

        self.assertFalse(should_exit)
        self.assertEqual(buffer.text, "")
        self.assertTrue(im._ctrl_c_pending_exit)
        self.assertEqual(
            buffer.validation_error.message,
            "Input cleared. Press Ctrl-C again to exit.",
        )
        console.print.assert_called_once()

    def test_second_ctrl_c_with_empty_input_exits(self):
        im = InputManager(_create_mock_console())
        buffer = Buffer()
        buffer.text = "typed input"

        self.assertFalse(im.handle_prompt_ctrl_c(buffer))
        self.assertTrue(im.handle_prompt_ctrl_c(buffer))
        self.assertFalse(im._ctrl_c_pending_exit)

    def test_typing_after_ctrl_c_resets_exit_state(self):
        im = InputManager(_create_mock_console())
        buffer = Buffer()
        buffer.text = "typed input"

        im.handle_prompt_ctrl_c(buffer)
        buffer.text = "new input"
        im._handle_prompt_text_changed(buffer)

        self.assertFalse(im._ctrl_c_pending_exit)
        self.assertIsNone(buffer.validation_error)

    def test_ctrl_c_exit_state_expires(self):
        im = InputManager(_create_mock_console())
        buffer = Buffer()
        im._ctrl_c_pending_exit = True
        im._ctrl_c_pending_at = time.monotonic() - CTRL_C_EXIT_WINDOW_SECONDS - 0.1

        self.assertFalse(im.handle_prompt_ctrl_c(buffer))
        self.assertTrue(im._ctrl_c_pending_exit)


class ClassifyWatchByteTest(unittest.TestCase):
    """The decision `_watch_stdin` makes, without needing a real TTY to make it."""

    def test_standalone_escape_is_an_interrupt(self):
        self.assertEqual(classify_watch_byte(b"\x1b", False), "interrupt")

    def test_escape_sequence_is_ignored(self):
        # An arrow key arrives as \x1b[A — the follow-up bytes are what tell
        # it apart from the user actually pressing Escape.
        self.assertIsNone(classify_watch_byte(b"\x1b", True))

    def test_ctrl_o_opens_the_switcher(self):
        self.assertEqual(classify_watch_byte(b"\x0f", False), "switcher")

    def test_ctrl_o_is_not_an_escape_sequence_prefix(self):
        self.assertEqual(classify_watch_byte(b"\x0f", True), "switcher")

    def test_ordinary_bytes_mean_nothing(self):
        self.assertIsNone(classify_watch_byte(b"a", False))
        self.assertIsNone(classify_watch_byte(b"\x03", False))
        self.assertIsNone(classify_watch_byte(b"", False))


class MidTurnSwitcherTest(unittest.TestCase):
    """Ctrl-O during a turn: signalled without cancelling it, and stdin-safe."""

    def setUp(self):
        self._pipe_input = create_pipe_input()
        self._pipe_input.__enter__()
        self._app_session = create_app_session(
            input=self._pipe_input, output=DummyOutput()
        )
        self._app_session.__enter__()

    def tearDown(self):
        self._app_session.__exit__(None, None, None)
        self._pipe_input.__exit__(None, None, None)

    def test_ctrl_o_sets_the_switcher_event_and_not_the_interrupt(self):
        im = InputManager(_create_mock_console())
        im._watching = True

        im._request_switcher()

        self.assertTrue(im.switcher_requested.is_set())
        self.assertFalse(im.interrupt_requested.is_set())
        # The thread that saw the key stops; the request outlives it.
        self.assertFalse(im._watching)

    def test_request_switcher_hops_to_the_event_loop_when_there_is_one(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._loop = asyncio.get_running_loop()

            im._request_switcher()

            self.assertFalse(im.switcher_requested.is_set())
            await asyncio.wait_for(im.switcher_requested.wait(), timeout=1.0)

        asyncio.run(_scenario())

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_start_watching_is_inert_while_the_switcher_owns_stdin(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        im = InputManager(_create_mock_console())
        im.begin_switcher()

        im.start_watching_for_interrupt()

        # Not even the SIGINT handler: a second cbreak reader on the same fd
        # wedges the terminal instead of raising, so nothing may slip through.
        self.assertFalse(im._sigint_handler_installed)
        self.assertFalse(im._watching)

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_end_switcher_restores_the_watcher_when_it_was_running(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        im = InputManager(_create_mock_console())
        im.begin_switcher()

        im.end_switcher(resume_watching=True)

        self.assertFalse(im.is_switcher_active)
        self.assertTrue(im._sigint_handler_installed)

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_end_switcher_leaves_the_watcher_off_when_it_was_not_running(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        im = InputManager(_create_mock_console())
        im.begin_switcher()

        im.end_switcher(resume_watching=False)

        self.assertFalse(im._sigint_handler_installed)

    def test_a_keypress_during_the_picker_does_not_reopen_it(self):
        im = InputManager(_create_mock_console())
        im.begin_switcher()
        im.switcher_requested.set()

        im.end_switcher(resume_watching=False)

        self.assertFalse(im.switcher_requested.is_set())

    def test_stop_watching_is_safe_to_call_twice(self):
        im = InputManager(_create_mock_console())

        im.stop_watching_for_interrupt()
        im.stop_watching_for_interrupt()

        self.assertFalse(im._watching)


if __name__ == "__main__":
    unittest.main()


class PromptTakeoverTest(unittest.TestCase):
    """An attached agent's approval box borrowing stdin from the chat prompt."""

    def setUp(self):
        self._pipe_input = create_pipe_input()
        self._pipe_input.__enter__()
        self._app_session = create_app_session(
            input=self._pipe_input, output=DummyOutput()
        )
        self._app_session.__enter__()

    def tearDown(self):
        self._app_session.__exit__(None, None, None)
        self._pipe_input.__exit__(None, None, None)

    def test_terminal_is_free_until_something_claims_it(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            self.assertFalse(im.is_takeover_active)
            await asyncio.wait_for(im.wait_for_terminal(), timeout=1.0)

            async with im.takeover():
                self.assertTrue(im.is_takeover_active)
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(im.wait_for_terminal(), timeout=0.05)

            self.assertFalse(im.is_takeover_active)
            await asyncio.wait_for(im.wait_for_terminal(), timeout=1.0)

        asyncio.run(_scenario())

    def test_a_live_chat_prompt_is_asked_to_step_aside(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            app = im._session.app
            # `is_running` is a read-only property over this flag.
            app._is_running = True
            app.exit = MagicMock(
                side_effect=lambda **kwargs: setattr(app, "_is_running", False)
            )
            app.current_buffer.text = "half-written message"

            async with im.takeover():
                pass

            app.exit.assert_called_once_with(result=TAKEOVER_SENTINEL)
            # The text goes back into the next prompt rather than being eaten.
            self.assertEqual(im._pending_prompt_text, "half-written message")

        asyncio.run(_scenario())

    def test_waking_an_idle_prompt_ends_it_and_keeps_the_typed_text(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._wakeable_prompt_active = True
            app = im._session.app
            app._is_running = True
            app.exit = MagicMock(
                side_effect=lambda **kwargs: setattr(app, "_is_running", False)
            )
            app.current_buffer.text = "half-written message"

            self.assertTrue(im.wake_chat_prompt())
            app.exit.assert_called_once_with(result=WAKE_SENTINEL)
            self.assertEqual(im._pending_prompt_text, "half-written message")

        asyncio.run(_scenario())

    def test_waking_is_ignored_when_the_prompt_is_not_the_main_chat(self):
        """`/resume` reuses this session's prompt; a wake must not hijack it."""

        async def _scenario():
            im = InputManager(_create_mock_console())
            im._wakeable_prompt_active = False
            app = im._session.app
            app._is_running = True
            app.exit = MagicMock()
            app.current_buffer.text = "1"

            self.assertFalse(im.wake_chat_prompt())
            app.exit.assert_not_called()
            self.assertEqual(im._pending_prompt_text, "")

        asyncio.run(_scenario())

    def test_a_second_wake_in_one_teardown_keeps_the_first_stashed_draft(self):
        """`is_running` stays true until teardown; a second wake must be inert."""

        async def _scenario():
            im = InputManager(_create_mock_console())
            im._wakeable_prompt_active = True
            app = im._session.app
            app._is_running = True
            # A real app.exit() raises when called twice, and leaves is_running
            # true until the prompt actually unwinds.
            app.exit = MagicMock(side_effect=[None, Exception("already exiting")])
            app.current_buffer.text = "half-written message"

            self.assertTrue(im.wake_chat_prompt())
            # The buffer is cleared as teardown begins.
            app.current_buffer.text = ""
            self.assertTrue(im.wake_chat_prompt())

            app.exit.assert_called_once_with(result=WAKE_SENTINEL)
            self.assertEqual(im._pending_prompt_text, "half-written message")

        asyncio.run(_scenario())

    def test_waking_does_nothing_when_no_prompt_is_up(self):
        """Mid-turn there is no prompt; the report lands at the turn boundary."""
        im = InputManager(_create_mock_console())
        im._session.app._is_running = False
        im._session.app.exit = MagicMock()

        self.assertFalse(im.wake_chat_prompt())
        im._session.app.exit.assert_not_called()

    def test_waking_never_steals_stdin_from_a_picker_or_an_approval_box(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._wakeable_prompt_active = True
            app = im._session.app
            app._is_running = True
            # Unwind like a real prompt, or takeover() waits out its yield timeout.
            app.exit = MagicMock(
                side_effect=lambda **kwargs: setattr(app, "_is_running", False)
            )

            im.begin_switcher()
            self.assertFalse(im.wake_chat_prompt())
            im.end_switcher(resume_watching=False)

            async with im.takeover():
                self.assertFalse(im.wake_chat_prompt())

            # The takeover ends the prompt on its own terms; a wake never did.
            for call in app.exit.call_args_list:
                self.assertNotEqual(call.kwargs.get("result"), WAKE_SENTINEL)

        asyncio.run(_scenario())

    def test_nothing_to_yield_when_no_prompt_is_up(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._session.app._is_running = False
            im._session.app.exit = MagicMock()

            async with im.takeover():
                pass

            im._session.app.exit.assert_not_called()

        asyncio.run(_scenario())

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_start_watching_is_inert_while_a_takeover_owns_stdin(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        async def _scenario():
            im = InputManager(_create_mock_console())
            async with im.takeover():
                im.start_watching_for_interrupt()
                self.assertFalse(im._sigint_handler_installed)

        asyncio.run(_scenario())

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    @patch("kerkov.cli.input_manager.signal.signal")
    @patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL)
    def test_turn_cleanup_during_takeover_does_not_restart_watcher(
        self, mock_getsignal, mock_signal, mock_isatty
    ):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im.start_watching_for_interrupt()
            self.assertTrue(im._watch_requested)

            async with im.takeover():
                im.stop_watching_for_interrupt()

            self.assertFalse(im._watch_requested)
            self.assertFalse(im._sigint_handler_installed)

        asyncio.run(_scenario())

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_get_line_re_prompts_after_a_takeover(self, mock_patch_stdout):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        async def _scenario():
            im = InputManager(_create_mock_console())
            im._pending_prompt_text = "half-written"
            im._session.prompt_async = AsyncMock(
                side_effect=[TAKEOVER_SENTINEL, "answer"]
            )

            result = await im.get_line("<b>You:</b> ")

            self.assertEqual(result, "answer")
            self.assertEqual(im._session.prompt_async.await_count, 2)

        asyncio.run(_scenario())

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_a_takeover_in_flight_holds_the_re_prompt(self, mock_patch_stdout):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        async def _scenario():
            im = InputManager(_create_mock_console())
            im._session.app._is_running = False
            im._session.prompt_async = AsyncMock(
                side_effect=[TAKEOVER_SENTINEL, "answer"]
            )
            released = asyncio.Event()

            async def _claim():
                async with im.takeover():
                    await released.wait()

            claim = asyncio.create_task(_claim())
            await asyncio.sleep(0)
            line = asyncio.create_task(im.get_line("<b>You:</b> "))
            await asyncio.sleep(0.02)

            self.assertFalse(line.done())
            released.set()
            await claim
            self.assertEqual(await asyncio.wait_for(line, timeout=1.0), "answer")

        asyncio.run(_scenario())

    def test_a_takeover_waits_out_an_open_picker(self):
        """Both are prompt_toolkit applications; only one may hold stdin."""

        async def _scenario():
            im = InputManager(_create_mock_console())
            im._session.app._is_running = False
            claimed = asyncio.Event()
            release_picker = asyncio.Event()

            async def _pick():
                async with im.picker_ownership():
                    await release_picker.wait()

            async def _claim():
                async with im.takeover():
                    claimed.set()

            picker = asyncio.create_task(_pick())
            await asyncio.sleep(0)
            claim = asyncio.create_task(_claim())
            await asyncio.sleep(0.02)
            self.assertFalse(claimed.is_set())

            release_picker.set()
            await asyncio.wait_for(picker, timeout=1.0)
            await asyncio.wait_for(claim, timeout=1.0)
            self.assertTrue(claimed.is_set())

        asyncio.run(_scenario())

    def test_simultaneous_picker_and_takeover_never_share_the_terminal(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._session.app._is_running = False
            release_picker = asyncio.Event()
            picker_claimed = asyncio.Event()
            takeover_claimed = asyncio.Event()

            async def _pick():
                async with im.picker_ownership():
                    picker_claimed.set()
                    await release_picker.wait()

            async def _take_over():
                async with im.takeover():
                    takeover_claimed.set()

            # Schedule both without yielding between the two arrivals. The
            # picker wins by task order, and the approval must remain queued.
            picker = asyncio.create_task(_pick())
            takeover = asyncio.create_task(_take_over())
            await asyncio.wait_for(picker_claimed.wait(), timeout=1.0)
            await asyncio.sleep(0)

            self.assertTrue(im.is_switcher_active)
            self.assertFalse(im.is_takeover_active)
            self.assertFalse(takeover_claimed.is_set())

            release_picker.set()
            await asyncio.wait_for(picker, timeout=1.0)
            await asyncio.wait_for(takeover, timeout=1.0)
            self.assertTrue(takeover_claimed.is_set())

        asyncio.run(_scenario())

    def test_a_closing_picker_does_not_free_a_terminal_a_takeover_holds(self):
        async def _scenario():
            im = InputManager(_create_mock_console())
            im._session.app._is_running = False

            async with im.takeover():
                im.begin_switcher()
                im.end_switcher(resume_watching=False)
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(im.wait_for_terminal(), timeout=0.05)

            await asyncio.wait_for(im.wait_for_terminal(), timeout=1.0)

        asyncio.run(_scenario())


class PromptTakeoverIntegrationTest(unittest.TestCase):
    """Two real prompt_toolkit applications trading one stdin, headlessly."""

    # TERM=dumb makes prompt_toolkit run a separate fallback application.
    @patch.dict(os.environ, {"TERM": "xterm-256color"})
    def test_the_chat_prompt_steps_aside_and_comes_back_with_its_text(self) -> None:
        async def _scenario() -> None:
            output = io.StringIO()
            with create_pipe_input() as pipe:
                with create_app_session(input=pipe, output=PlainTextOutput(output)):
                    im = InputManager(_create_mock_console())
                    draft_ready = asyncio.Event()

                    def on_change(buffer: Buffer) -> None:
                        if buffer.text == "half-written":
                            draft_ready.set()

                    im._session.default_buffer.on_text_changed += on_change
                    chat = asyncio.create_task(im.get_line("<b>You:</b> "))
                    pipe.send_text("half-written")
                    await draft_ready.wait()

                    async with im.takeover():
                        pipe.send_text("1\n")
                        answer = await im.get_line("<b>Choice:</b> ", transient=True)

                    # The restored line is submitted with a bare Enter.
                    pipe.send_text("\n")
                    line = await chat

            self.assertEqual(answer, "1")
            self.assertEqual(line, "half-written")

        asyncio.run(asyncio.wait_for(_scenario(), timeout=5.0))


class StatusStripTest(unittest.TestCase):
    """The strip under the chat prompt, supplied by the CLI."""

    def setUp(self):
        self._pipe_input = create_pipe_input()
        self._pipe_input.__enter__()
        self._app_session = create_app_session(
            input=self._pipe_input, output=DummyOutput()
        )
        self._app_session.__enter__()

    def tearDown(self):
        self._app_session.__exit__(None, None, None)
        self._pipe_input.__exit__(None, None, None)

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_the_strip_is_shown_when_the_provider_has_something(
        self, mock_patch_stdout
    ):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im.set_status_provider(lambda: [("", "main · a1")])
        im._session.prompt_async = AsyncMock(return_value="hi")

        asyncio.run(im.get_line("<b>You:</b> "))

        self.assertTrue(callable(im._session.bottom_toolbar))
        self.assertEqual(im._session.bottom_toolbar(), [("", "main · a1")])
        self.assertGreater(im._session.refresh_interval, 0)

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_the_strip_provider_is_re_evaluated_while_prompt_is_live(
        self, mock_patch_stdout
    ):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()
        current = [[("", "first")]]
        im = InputManager(_create_mock_console())
        im.set_status_provider(lambda: current[0])
        im._session.prompt_async = AsyncMock(return_value="hi")

        asyncio.run(im.get_line("<b>You:</b> "))
        toolbar = im._session.bottom_toolbar
        current[0] = [("", "second")]

        self.assertEqual(toolbar(), [("", "second")])

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_an_empty_strip_leaves_no_bar_behind(self, mock_patch_stdout):
        """A toolbar passed to `prompt_async` could never be taken away again."""
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im._session.prompt_async = AsyncMock(return_value="hi")
        im.set_status_provider(lambda: [("", "main · a1")])
        asyncio.run(im.get_line("<b>You:</b> "))

        im.set_status_provider(lambda: None)
        asyncio.run(im.get_line("<b>You:</b> "))

        self.assertIsNone(im._session.bottom_toolbar)
        self.assertEqual(im._session.refresh_interval, 0)

    @patch("kerkov.cli.input_manager.patch_stdout")
    def test_a_transient_prompt_carries_no_strip(self, mock_patch_stdout):
        mock_patch_stdout.return_value.__enter__ = MagicMock()
        mock_patch_stdout.return_value.__exit__ = MagicMock()

        im = InputManager(_create_mock_console())
        im.set_status_provider(lambda: [("", "main · a1")])
        im._transient_session.prompt_async = AsyncMock(return_value="1")

        asyncio.run(im.get_line("<b>Choice:</b> ", transient=True))

        self.assertIsNone(im._transient_session.bottom_toolbar)


class RawModeHoldTest(unittest.TestCase):
    """cbreak held across a turn so the tty never flips back mid-turn."""

    def setUp(self):
        self._pipe_input = create_pipe_input()
        self._pipe_input.__enter__()
        self._app_session = create_app_session(
            input=self._pipe_input, output=DummyOutput()
        )
        self._app_session.__enter__()

    def tearDown(self):
        self._app_session.__exit__(None, None, None)
        self._pipe_input.__exit__(None, None, None)

    @unittest.skipUnless(_POSIX_TTY_AVAILABLE, "requires termios")
    @patch("kerkov.cli.input_manager.tty.setcbreak")
    @patch("kerkov.cli.input_manager.termios.tcgetattr", return_value="orig")
    @patch("kerkov.cli.input_manager.termios.tcsetattr")
    @patch("kerkov.cli.input_manager.sys.stdin")
    def test_hold_sets_cbreak_and_release_restores_it(
        self, mock_stdin, mock_tcsetattr, mock_tcgetattr, mock_setcbreak
    ):
        mock_stdin.isatty.return_value = True
        mock_stdin.fileno.return_value = 7
        im = InputManager(_create_mock_console())

        im.hold_raw_mode()
        self.assertTrue(im._raw_mode_held)
        mock_setcbreak.assert_called_once_with(7)

        im.release_raw_mode()
        self.assertFalse(im._raw_mode_held)
        mock_tcsetattr.assert_called_once()
        self.assertEqual(mock_tcsetattr.call_args.args[0], 7)
        self.assertEqual(mock_tcsetattr.call_args.args[2], "orig")

    @patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False)
    def test_hold_is_inert_without_a_tty(self, mock_isatty):
        im = InputManager(_create_mock_console())
        im.hold_raw_mode()
        self.assertFalse(im._raw_mode_held)

    def test_release_without_hold_is_a_noop(self):
        im = InputManager(_create_mock_console())
        im.release_raw_mode()
        self.assertFalse(im._raw_mode_held)

    @unittest.skipUnless(_POSIX_TTY_AVAILABLE, "requires termios")
    @patch("kerkov.cli.input_manager.tty.setcbreak")
    @patch("kerkov.cli.input_manager.termios.tcgetattr", return_value="orig")
    @patch("kerkov.cli.input_manager.termios.tcsetattr")
    @patch("kerkov.cli.input_manager.sys.stdin")
    def test_watcher_leaves_the_terminal_mode_alone_while_held(
        self, mock_stdin, mock_tcsetattr, mock_tcgetattr, mock_setcbreak
    ):
        mock_stdin.isatty.return_value = True
        mock_stdin.fileno.return_value = 7
        im = InputManager(_create_mock_console())
        im.hold_raw_mode()
        mock_setcbreak.reset_mock()
        mock_tcgetattr.reset_mock()
        mock_tcsetattr.reset_mock()

        # Drive one watcher pass; it exits immediately since watching is off.
        im._watching = False
        im._drain_stdin = MagicMock()
        im._watch_stdin()

        mock_setcbreak.assert_not_called()
        mock_tcgetattr.assert_not_called()
        mock_tcsetattr.assert_not_called()
