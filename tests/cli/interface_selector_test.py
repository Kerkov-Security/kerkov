"""Tests for startup interface selection and web-console launch."""

import unittest
from io import StringIO
from unittest.mock import MagicMock, patch

from rich.console import Console

from kerkov.cli import interface_selector
from kerkov.cli.interface_selector import (
    launch_web_console,
    prompt_for_interface,
    resolve_interface,
    tui_unavailable_reason,
    web_startup_environment,
)


class ResolveInterfaceTest(unittest.TestCase):
    """The deterministic half of interface selection."""

    def test_explicit_flag_wins_over_everything(self):
        self.assertEqual(
            resolve_interface("web", saved="cli", wants_cli_session=True),
            "web",
        )

    def test_cli_session_overrides_saved_web_default(self):
        self.assertEqual(
            resolve_interface(None, saved="web", wants_cli_session=True),
            "cli",
        )

    def test_saved_preference_applies_when_nothing_else_decides(self):
        self.assertEqual(
            resolve_interface(None, saved="web", wants_cli_session=False),
            "web",
        )

    def test_returns_none_when_no_signal(self):
        self.assertIsNone(resolve_interface(None, saved=None, wants_cli_session=False))

    def test_garbage_saved_value_is_ignored(self):
        self.assertIsNone(
            resolve_interface(None, saved="nonsense", wants_cli_session=False)
        )


class TuiUnavailableReasonTest(unittest.TestCase):
    """The experimental TUI only takes interactive, fresh sessions."""

    def _reason(self, **overrides):
        kwargs = dict(one_shot=False, interactive_terminal=True)
        kwargs.update(overrides)
        return tui_unavailable_reason(**kwargs)

    def test_interactive_fresh_session_may_use_the_tui(self):
        self.assertIsNone(self._reason())

    def test_one_shot_and_non_tty_fall_back(self):
        for overrides in (
            {"one_shot": True},
            {"interactive_terminal": False},
        ):
            with self.subTest(**overrides):
                self.assertIsNotNone(self._reason(**overrides))

    def test_explicit_tui_wins_like_any_explicit_flag(self):
        self.assertEqual(
            resolve_interface("tui", saved="web", wants_cli_session=True), "tui"
        )

    def test_saved_tui_gives_way_to_a_cli_session(self):
        self.assertEqual(
            resolve_interface(None, saved="tui", wants_cli_session=True), "cli"
        )
        self.assertEqual(
            resolve_interface(None, saved="tui", wants_cli_session=False), "tui"
        )


class WebStartupEnvironmentTest(unittest.TestCase):
    def test_no_overrides_leave_the_environment_alone(self):
        self.assertEqual(web_startup_environment(None, None, yolo=False), {})

    def test_approval_and_verbosity_map_to_runtime_settings(self):
        self.assertEqual(
            web_startup_environment("strict", "silent", yolo=False),
            {"APPROVAL_MODE": "strict", "VERBOSITY": "silent"},
        )

    def test_yolo_wins_over_an_explicit_approval_like_the_cli(self):
        self.assertEqual(
            web_startup_environment("strict", None, yolo=True),
            {"APPROVAL_MODE": "yolo"},
        )


class PromptForInterfaceTest(unittest.TestCase):
    def test_saves_choice_when_confirmed(self):
        console = MagicMock()
        with (
            patch.object(interface_selector.Prompt, "ask", return_value="web"),
            patch.object(interface_selector.Confirm, "ask", return_value=True),
            patch.object(interface_selector, "save_user_setting") as save,
        ):
            choice = prompt_for_interface(console)

        self.assertEqual(choice, "web")
        save.assert_called_once_with("INTERFACE", "web")

    def test_does_not_save_when_declined(self):
        console = MagicMock()
        with (
            patch.object(interface_selector.Prompt, "ask", return_value="cli"),
            patch.object(interface_selector.Confirm, "ask", return_value=False),
            patch.object(interface_selector, "save_user_setting") as save,
        ):
            choice = prompt_for_interface(console)

        self.assertEqual(choice, "cli")
        save.assert_not_called()

    def test_save_failure_keeps_the_choice_and_shows_the_literal_path(self) -> None:
        output = StringIO()
        console = Console(file=output, width=160, color_system=None)
        path = "/tmp/[local]/settings.json"
        with (
            patch.object(interface_selector.Prompt, "ask", return_value="web"),
            patch.object(interface_selector.Confirm, "ask", return_value=True),
            patch.object(
                interface_selector,
                "save_user_setting",
                side_effect=OSError(f"Read-only file {path}"),
            ),
        ):
            choice = prompt_for_interface(console)

        self.assertEqual(choice, "web")
        self.assertIn(
            f"Could not save preference: Read-only file {path}", output.getvalue()
        )
        self.assertNotIn("Saved.", output.getvalue())


def _create_mock_server(exit_code: int = 0) -> MagicMock:
    process = MagicMock(returncode=None)
    process.poll.side_effect = lambda: process.returncode

    def wait() -> int:
        process.returncode = exit_code
        return exit_code

    process.wait.side_effect = wait
    return process


class LaunchWebConsoleTest(unittest.TestCase):
    def test_os_errors_fail_cleanly_and_stop_only_a_started_server(self) -> None:
        for stage in ("launch", "readiness"):
            output = StringIO()
            process = MagicMock()
            process.poll.return_value = None
            error = OSError("No file handles [local]")
            with (
                self.subTest(stage=stage),
                patch.object(
                    interface_selector, "_web_dependencies_available", return_value=True
                ),
                patch.object(
                    interface_selector.subprocess, "Popen", return_value=process
                ) as launch,
                patch.object(interface_selector, "_wait_for_port", side_effect=error),
                patch.object(interface_selector.webbrowser, "open") as browser,
            ):
                if stage == "launch":
                    launch.side_effect = error
                code = launch_web_console(Console(file=output, width=160))
                self.assertEqual(code, 1)
                self.assertIn(str(error), output.getvalue())
                browser.assert_not_called()
                if stage == "readiness":
                    process.terminate.assert_called_once()
                    process.wait.assert_called_once_with(timeout=10)
                else:
                    process.terminate.assert_not_called()

    def test_missing_dependencies_returns_error_without_launching(self) -> None:
        output = StringIO()
        console = Console(file=output, width=160, color_system=None)
        with (
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=False
            ),
            patch.object(interface_selector.subprocess, "Popen") as popen,
        ):
            code = launch_web_console(console)

        self.assertEqual(code, 1)
        popen.assert_not_called()
        self.assertIn('pip install "kerkov[web]"', output.getvalue())
        self.assertIn("uv sync --extra web", output.getvalue())

    def test_launches_server_and_opens_browser(self):
        console = MagicMock()
        process = _create_mock_server()
        with (
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=True
            ),
            patch.object(
                interface_selector.subprocess, "Popen", return_value=process
            ) as popen,
            patch.object(interface_selector, "_wait_for_port", return_value=True),
            patch.object(interface_selector.webbrowser, "open") as browser_open,
        ):
            code = launch_web_console(console, addrport="127.0.0.1:8764")

        self.assertEqual(code, 0)
        popen.assert_called_once()
        browser_open.assert_called_once_with("http://127.0.0.1:8764")
        process.terminate.assert_not_called()

    def test_stops_waiting_as_soon_as_the_server_exits(self) -> None:
        process = _create_mock_server(7)
        output = StringIO()

        def exit_during_retry(_: float) -> None:
            self.assertIsNone(process.returncode, "retried after exit")
            process.returncode = 7

        with (
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=True
            ),
            patch.object(interface_selector.subprocess, "Popen", return_value=process),
            patch.object(interface_selector.socket, "socket") as socket,
            patch.object(
                interface_selector.time, "sleep", side_effect=exit_during_retry
            ),
            patch.object(interface_selector.webbrowser, "open") as browser,
        ):
            socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            code = launch_web_console(Console(file=output, width=160))

        self.assertEqual(code, 7)
        self.assertIn("exited", output.getvalue())
        self.assertNotIn("still be starting", output.getvalue())
        self.assertNotIn("Ctrl-C", output.getvalue())
        browser.assert_not_called()
        process.terminate.assert_not_called()

    def _launch(
        self,
        process: MagicMock,
        *,
        ready: bool,
        browser_result: bool | Exception = True,
    ) -> tuple[int, str, MagicMock]:
        output = StringIO()
        with (
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=True
            ),
            patch.object(interface_selector.subprocess, "Popen", return_value=process),
            patch.object(interface_selector, "_wait_for_port", return_value=ready),
            patch.object(
                interface_selector.webbrowser, "open", side_effect=[browser_result]
            ) as browser,
        ):
            code = launch_web_console(Console(file=output, width=160))
        return code, output.getvalue(), browser

    def test_ready_result_does_not_open_browser_for_an_exited_server(self) -> None:
        process = _create_mock_server()
        process.returncode = 3
        code, _, browser = self._launch(process, ready=True)
        self.assertEqual(code, 3)
        browser.assert_not_called()

    def test_live_server_still_waits_after_a_readiness_timeout(self) -> None:
        process = _create_mock_server()
        code, output, browser = self._launch(process, ready=False)
        self.assertEqual(code, 0)
        self.assertIn("still be starting", output)
        self.assertIn("Ctrl-C", output)
        process.wait.assert_called_once_with()
        browser.assert_not_called()

    def test_browser_failures_show_the_manual_address_and_keep_serving(self) -> None:
        for failure in (False, OSError("no browser")):
            with self.subTest(failure=failure):
                process = _create_mock_server()
                code, output, _ = self._launch(
                    process, ready=True, browser_result=failure
                )
                self.assertEqual(code, 0)
                self.assertIn("Could not open a browser", output)
                self.assertIn("http://127.0.0.1:8764", output)
                process.wait.assert_called_once_with()
                process.terminate.assert_not_called()

    def test_environment_overlays_the_inherited_server_environment(self):
        console = MagicMock()
        process = _create_mock_server()
        with (
            patch.dict(
                interface_selector.os.environ,
                {"APPROVAL_MODE": "permissive", "KERKOV_TEST_INHERITED": "1"},
            ),
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=True
            ),
            patch.object(
                interface_selector.subprocess, "Popen", return_value=process
            ) as popen,
            patch.object(interface_selector, "_wait_for_port", return_value=True),
            patch.object(interface_selector.webbrowser, "open"),
        ):
            launch_web_console(console, environment={"APPROVAL_MODE": "strict"})

        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["APPROVAL_MODE"], "strict")
        self.assertEqual(env["KERKOV_TEST_INHERITED"], "1")

    def test_keyboard_interrupt_stops_server_cleanly(self):
        console = MagicMock()
        process = _create_mock_server()
        process.wait.side_effect = KeyboardInterrupt()
        with (
            patch.object(
                interface_selector, "_web_dependencies_available", return_value=True
            ),
            patch.object(interface_selector.subprocess, "Popen", return_value=process),
            patch.object(interface_selector, "_wait_for_port", return_value=True),
            patch.object(interface_selector.webbrowser, "open"),
            patch.object(interface_selector, "_terminate") as terminate,
        ):
            code = launch_web_console(console)

        self.assertEqual(code, 0)
        terminate.assert_called_with(process)


if __name__ == "__main__":
    unittest.main()
