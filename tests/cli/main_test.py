"""Tests for CLI non-interactive entrypoints."""

import argparse
import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

from rich.console import Console

from kerkov.cli import main
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.core.config_manager import ConfigManager
from kerkov.core.engagement.engagement_restore import EngagementRestoreError
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.modes import ModeType
from kerkov.models.basic_models import LLMResponse
from kerkov.providers.base_provider import FailureReason
from kerkov.providers.codex import CodexAccessError, CodexModelNotAvailableError


def _create_mock_cli() -> MagicMock:
    cli = MagicMock()
    cli.startup_approval_mode = None
    cli._initialize_provider = AsyncMock()
    cli.start_mcp = AsyncMock()
    cli.prompt_missing_mcp_keys = AsyncMock()
    cli.shutdown_mcp = AsyncMock()
    cli.shutdown_processes = AsyncMock()
    cli.run = AsyncMock()
    cli.restore_engagement = AsyncMock()
    return cli


class MainTest(unittest.TestCase):
    """Tests for kerkov.cli.main helpers and dispatch."""

    def test_eof_at_either_interface_prompt_exits_before_startup(self) -> None:
        for answers in ([EOFError()], ["web", EOFError()]):
            console = Console(file=StringIO(), width=160)
            with (
                self.subTest(answers=answers),
                patch.object(main.sys, "argv", ["kerkov"]),
                patch.object(main.sys.stdin, "isatty", return_value=True),
                patch.object(main.sys.stdout, "isatty", return_value=True),
                patch.object(main, "console", console),
                patch.object(console, "input", side_effect=answers),
                patch(
                    "kerkov.core.config_manager.load_user_setting", return_value=None
                ),
                patch("kerkov.cli.interface_selector.save_user_setting") as save,
                patch("kerkov.cli.kerkov_cli.KerkovCLI") as cli,
                patch.object(main, "_launch_web_console") as web,
                patch.object(main, "_launch_tui") as tui,
            ):
                main.main()
                save.assert_not_called()
                cli.assert_not_called()
                web.assert_not_called()
                tui.assert_not_called()

    def test_parse_args_collects_repeated_messages(self):
        args = main.parse_args(
            ["--message", "/provider codex", "--message", "scan target"]
        )

        self.assertEqual(args.message, ["/provider codex", "scan target"])
        self.assertFalse(args.no_welcome)

    def test_resume_and_continue_are_mutually_exclusive(self) -> None:
        for flags in (
            ["--resume", "abc", "--continue"],
            ["--continue", "--resume", "abc"],
        ):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as caught:
                main.parse_args([*flags, "--message", "hello"])
            self.assertEqual(caught.exception.code, 2)

    def test_blank_resume_id_cannot_start_a_fresh_conversation(self) -> None:
        for value in ("", "  \t"):
            with self.subTest(value=value), self.assertRaises(SystemExit) as caught:
                main.parse_args(["--resume", value, "--message", "hello"])
            self.assertEqual(caught.exception.code, 2)

    def test_parse_args_accepts_team_role_modes(self):
        for mode in ("red", "purple", "blue"):
            self.assertEqual(main.parse_args(["--mode", mode]).mode, mode)

    def test_parse_args_rejects_legacy_mode_names(self):
        for mode in ("recon", "audit", "offensive", "ctf"):
            with self.assertRaises(SystemExit) as caught:
                main.parse_args(["--mode", mode])
            self.assertEqual(caught.exception.code, 2)

    def test_parse_args_accepts_ansible_setup(self):
        args = main.parse_args(["setup", "ansible"])
        self.assertEqual(args.component, "ansible")

    def test_parse_args_accepts_explicit_opengrep_setup(self):
        args = main.parse_args(["setup", "opengrep", "--timeout", "45"])

        self.assertEqual(args.command, "setup")
        self.assertEqual(args.component, "opengrep")
        self.assertEqual(args.timeout, 45)

    def test_collect_non_interactive_inputs_prefers_explicit_messages(self):
        args = argparse.Namespace(message=["first", "second"])

        with patch.object(main.sys.stdin, "isatty", return_value=False):
            self.assertEqual(
                main.collect_non_interactive_inputs(args), ["first", "second"]
            )

    def test_collect_non_interactive_inputs_reads_piped_stdin(self):
        args = argparse.Namespace(message=[])

        with patch.object(main.sys.stdin, "isatty", return_value=False):
            with patch.object(
                main.sys.stdin, "read", return_value="/provider codex\n\nscan target\n"
            ):
                self.assertEqual(
                    main.collect_non_interactive_inputs(args),
                    ["/provider codex", "scan target"],
                )

    def test_run_cli_initializes_provider_before_dispatch(self):
        cli = _create_mock_cli()

        asyncio.run(main._run_cli(cli))

        cli._initialize_provider.assert_awaited_once_with()
        cli.start_mcp.assert_awaited_once_with()
        cli.run.assert_awaited_once_with()
        cli.shutdown_processes.assert_awaited_once_with()
        cli.shutdown_mcp.assert_awaited_once_with()
        cli.close_knowledge_base.assert_called_once_with()

    def test_run_cli_warns_about_ignored_dotenv_settings_before_the_provider(self):
        cli = _create_mock_cli()
        calls = []
        cli.warn_ignored_env_settings.side_effect = lambda: calls.append("warn")
        cli._initialize_provider.side_effect = lambda: calls.append("provider")

        asyncio.run(main._run_cli(cli))

        self.assertEqual(calls, ["warn", "provider"])

    def test_ignored_dotenv_settings_warning_names_each_setting(self):
        config = ConfigManager()
        config._untrusted_env_file = "/work/target/.env"
        config._ignored_env_names = frozenset({"APPROVAL_MODE", "OLLAMA_BASE"})
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.config = config
        output = StringIO()
        cli.console = Console(file=output, width=400)

        cli.warn_ignored_env_settings()

        self.assertIn(
            "Ignored APPROVAL_MODE, OLLAMA_BASE from /work/target/.env",
            output.getvalue(),
        )

    def test_no_ignored_dotenv_settings_prints_nothing(self):
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.config = ConfigManager()
        output = StringIO()
        cli.console = Console(file=output)

        cli.warn_ignored_env_settings()

        self.assertEqual(output.getvalue(), "")

    def test_run_cli_closes_mcp_servers_on_quit(self):
        cli = _create_mock_cli()
        cli.run = AsyncMock(side_effect=SystemExit(0))

        with self.assertRaises(SystemExit):
            asyncio.run(main._run_cli(cli))

        cli.shutdown_processes.assert_awaited_once_with()
        cli.shutdown_mcp.assert_awaited_once_with()
        cli.close_knowledge_base.assert_called_once_with()

    def test_run_cli_stops_processes_after_a_one_shot_message(self):
        cli = _create_mock_cli()
        cli.run_non_interactive = AsyncMock(return_value=0)

        with patch("kerkov.core.update_check.start_update_check") as check:
            asyncio.run(main._run_cli(cli, non_interactive_inputs=["scan target"]))

        check.assert_not_called()
        cli.run_non_interactive.assert_awaited_once()
        cli.shutdown_processes.assert_awaited_once_with()

    def test_interactive_session_prints_a_literal_update_notice_and_cancels_on_exit(
        self,
    ):
        cli = _create_mock_cli()
        cli.config.update_check = True
        output = StringIO()
        cli.console = Console(file=output)
        with patch("kerkov.core.update_check.start_update_check") as check:
            cli.run.side_effect = lambda: check.call_args.args[1]("Install kerkov[web]")
            asyncio.run(main._run_cli(cli))
        self.assertEqual(output.getvalue().strip(), "Install kerkov[web]")
        check.return_value.cancel.assert_called_once_with()

    def test_run_cli_still_closes_mcp_when_stopping_processes_fails(self):
        cli = _create_mock_cli()
        cli.shutdown_processes = AsyncMock(side_effect=RuntimeError("boom"))

        with self.assertRaises(RuntimeError):
            asyncio.run(main._run_cli(cli))

        cli.shutdown_mcp.assert_awaited_once_with()
        cli.close_knowledge_base.assert_called_once_with()

    def test_run_cli_closes_the_store_even_when_mcp_shutdown_fails(self) -> None:
        cli = _create_mock_cli()
        cli.shutdown_mcp.side_effect = RuntimeError("shutdown failed")

        with self.assertRaisesRegex(RuntimeError, "shutdown failed"):
            asyncio.run(main._run_cli(cli))

        cli.close_knowledge_base.assert_called_once_with()

    @patch("kerkov.cli.kerkov_cli.KerkovCLI")
    @patch("kerkov.cli.tool_setup.run_tool_setup", new_callable=AsyncMock)
    def test_main_runs_setup_without_initializing_chat(
        self, mock_run_tool_setup, mock_cli_cls
    ):
        mock_run_tool_setup.return_value = 0

        with patch("kerkov.cli.main.parse_args") as mock_parse_args:
            mock_parse_args.return_value = argparse.Namespace(
                sudo=False,
                command="setup",
                component="opengrep",
                timeout=45.0,
            )
            main.main()

        mock_run_tool_setup.assert_awaited_once_with(
            "opengrep",
            main.console,
            timeout_seconds=45.0,
        )
        mock_cli_cls.assert_not_called()

    @patch("kerkov.cli.main.asyncio.run")
    @patch("kerkov.cli.main._run_cli", new_callable=MagicMock)
    @patch("kerkov.cli.kerkov_cli.KerkovCLI")
    def test_main_runs_non_interactive_when_messages_present(
        self, mock_cli_cls, mock_run_cli, mock_asyncio_run
    ):
        cli = MagicMock()
        mock_cli_cls.return_value = cli
        mock_run_cli.return_value = "run-cli-coro"

        with patch("kerkov.cli.main.parse_args") as mock_parse_args:
            mock_parse_args.return_value = argparse.Namespace(
                sudo=False,
                mode="purple",
                continue_engagement=False,
                resume=None,
                message=["/provider codex", "scan target"],
                no_welcome=True,
                yolo=False,
                verbosity=None,
                approval=None,
                interface=None,
            )
            main.main()

        mock_run_cli.assert_called_once_with(
            cli,
            None,
            non_interactive_inputs=["/provider codex", "scan target"],
            show_welcome=False,
        )
        mock_asyncio_run.assert_called_once_with("run-cli-coro")

    @patch("kerkov.cli.main.asyncio.run")
    @patch("kerkov.cli.main._run_cli", new_callable=MagicMock)
    @patch("kerkov.cli.kerkov_cli.KerkovCLI")
    def test_omitted_mode_still_starts_the_cli_in_purple(
        self, mock_cli_cls, _mock_run_cli, _mock_asyncio_run
    ):
        with (
            patch.object(main, "parse_args", return_value=main.parse_args([])),
            patch.object(main.sys.stdin, "isatty", return_value=True),
            patch("kerkov.core.config_manager.load_user_setting", return_value="cli"),
        ):
            main.main()

        mock_cli_cls.assert_called_once_with(mode=ModeType.PURPLE)


class SudoStartupTest(unittest.TestCase):
    """Exercise startup without invoking sudo or requesting a password."""

    def setUp(self):
        self.os = self.enterContext(patch.object(main, "os"))
        self.os.name = "posix"
        self.os.geteuid.return_value = 1000
        self.os.execv.side_effect = SystemExit(0)
        self.which = self.enterContext(
            patch.object(main.shutil, "which", return_value="/usr/bin/sudo")
        )
        self.stdin = self.enterContext(patch.object(main.sys, "stdin"))
        self.stdin.isatty.return_value = True
        self.enterContext(patch.object(main.sys.stdout, "isatty", return_value=True))

    def test_sudo_reexecs_current_interpreter_before_reading_input(self):
        flags = ["--sudo", "--resume", "id with spaces", "--approval", "strict"]
        with (
            patch.object(main.sys, "argv", ["kerkov", *flags]),
            self.assertRaises(SystemExit),
        ):
            main.main()

        self.stdin.read.assert_not_called()
        self.os.chdir.assert_not_called()
        self.which.assert_called_once_with("sudo", path=self.os.defpath)
        self.os.execv.assert_called_once_with(
            "/usr/bin/sudo",
            [
                "/usr/bin/sudo",
                "-H",
                "-u",
                "root",
                "--preserve-env=LLM_PROVIDER,DEFAULT_OLLAMA_MODEL,OLLAMA_BASE,"
                "OLLAMA_NUM_CTX,UPDATE_CHECK",
                "--",
                main.sys.executable,
                "-I",
                "-B",
                "-m",
                "kerkov.cli.main",
                *flags,
            ],
        )

    def test_root_continues_without_another_sudo_even_with_web_saved(self):
        self.os.geteuid.return_value = 0
        with (
            patch.object(main.sys, "argv", ["kerkov", "--sudo"]),
            patch("kerkov.core.config_manager.load_user_setting", return_value="web"),
            patch(
                "kerkov.cli.kerkov_cli.KerkovCLI", return_value=_create_mock_cli()
            ) as cli,
            patch.object(main, "console"),
        ):
            main.main()
        self.os.execv.assert_not_called()
        self.os.chdir.assert_called_once_with(Path.home())
        cli.return_value.run.assert_awaited_once()

    def test_requires_an_explicit_interactive_terminal_invocation(self):
        self.assertFalse(main.parse_args([]).sudo)
        self.assertEqual(
            main.parse_args(["--sudo", "--interface", "tui"]).interface, "tui"
        )
        for flags in (
            ["--su"],
            ["--sudo", "--interface", "web"],
            ["--sudo", "--message", "hello"],
            ["--sudo", "setup", "opengrep"],
        ):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                main.parse_args(flags)
        self.stdin.isatty.return_value = False
        with (
            patch.object(main.sys, "argv", ["kerkov", "--sudo"]),
            self.assertRaisesRegex(SystemExit, "interactive terminal"),
        ):
            main.main()
        self.stdin.read.assert_not_called()
        self.os.execv.assert_not_called()

    def test_unavailable_sudo_fails_before_agent_startup(self):
        self.os.name = "nt"
        with self.assertRaisesRegex(SystemExit, "Unix"):
            main._ensure_root()
        self.os.name = "posix"
        self.which.return_value = None
        with self.assertRaisesRegex(SystemExit, "system path"):
            main._ensure_root()
        self.os.execv.assert_not_called()
        self.which.return_value = "/usr/bin/sudo"
        self.os.execv.side_effect = PermissionError("permission denied")
        with self.assertRaisesRegex(SystemExit, "could not start sudo"):
            main._ensure_root()


class WebInterfaceStartupTest(unittest.TestCase):
    """Startup flags are carried into the web console or refused, never dropped."""

    def _run_main(
        self,
        argv: list[str],
        saved_interface: Optional[str] = None,
    ) -> tuple[Optional[int], MagicMock, MagicMock]:
        config = MagicMock()
        exit_code: Optional[int] = None
        with (
            patch.object(main, "parse_args", return_value=main.parse_args(argv)),
            patch.object(main.sys.stdin, "isatty", return_value=True),
            patch.object(main, "console"),
            patch(
                "kerkov.core.config_manager.load_user_setting",
                return_value=saved_interface,
            ),
            patch("kerkov.core.config_manager.get_config", return_value=config),
            patch(
                "kerkov.cli.interface_selector.launch_web_console", return_value=0
            ) as launch,
            patch("kerkov.cli.kerkov_cli.KerkovCLI") as cli_cls,
            patch("kerkov.cli.main.asyncio.run"),
            patch("kerkov.cli.main._run_cli", new_callable=MagicMock),
        ):
            try:
                main.main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return exit_code, launch, cli_cls

    def test_explicit_web_forwards_approval_and_verbosity(self):
        code, launch, cli_cls = self._run_main(
            ["--interface", "web", "--approval", "strict", "--verbosity", "silent"]
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            launch.call_args.kwargs["environment"],
            {"APPROVAL_MODE": "strict", "VERBOSITY": "quiet"},
        )
        cli_cls.assert_not_called()

    def test_saved_web_preference_forwards_approval(self):
        code, launch, _ = self._run_main(
            ["--approval", "strict"], saved_interface="web"
        )

        self.assertEqual(code, 0)
        self.assertEqual(
            launch.call_args.kwargs["environment"], {"APPROVAL_MODE": "strict"}
        )

    def test_web_launcher_disables_update_checks_for_one_shot_input(self):
        args = main.parse_args(["--interface", "web", "--message", "hi"])
        with patch("kerkov.cli.interface_selector.launch_web_console") as launch:
            main._launch_web_console(args)
        self.assertEqual(
            launch.call_args.kwargs["environment"], {"UPDATE_CHECK": "false"}
        )

    def test_explicit_web_with_mode_is_refused_before_launch(self):
        code, launch, cli_cls = self._run_main(
            ["--interface", "web", "--approval", "strict", "--mode", "red"]
        )

        self.assertEqual(code, 1)
        launch.assert_not_called()
        cli_cls.assert_not_called()

    def test_web_refuses_session_flags_before_launch(self) -> None:
        for flags in (["--message", "hello"], ["--resume", "abc"], ["--continue"]):
            with self.subTest(flags=flags):
                code, launch, cli_cls = self._run_main(["--interface", "web", *flags])
                self.assertEqual(code, 1)
                launch.assert_not_called()
                cli_cls.assert_not_called()

    def test_web_refuses_piped_prompts_before_launch(self) -> None:
        with patch.object(
            main, "collect_non_interactive_inputs", return_value=["hello"]
        ):
            code, launch, cli_cls = self._run_main(["--interface", "web"])
        self.assertEqual(code, 1)
        launch.assert_not_called()
        cli_cls.assert_not_called()

    def test_mode_selects_the_cli_over_a_saved_web_preference(self):
        code, launch, cli_cls = self._run_main(
            ["--mode", "red", "--approval", "strict"], saved_interface="web"
        )

        self.assertIsNone(code)
        launch.assert_not_called()
        cli_cls.assert_called_once_with(mode=ModeType.RED)

    def test_yolo_is_forwarded_by_default(self):
        code, launch, _ = self._run_main(["--interface", "web", "--yolo"])

        self.assertEqual(code, 0)
        self.assertEqual(
            launch.call_args.kwargs["environment"], {"APPROVAL_MODE": "yolo"}
        )


class TuiInterfaceStartupTest(unittest.TestCase):
    """The experimental TUI starts only for interactive, fresh sessions."""

    def _run_main(
        self,
        argv: list[str],
        saved_interface: Optional[str] = None,
        tty: bool = True,
        stdin_lines: str = "",
    ) -> tuple[Optional[int], MagicMock, MagicMock]:
        exit_code: Optional[int] = None
        with (
            patch.object(main, "parse_args", return_value=main.parse_args(argv)),
            patch.object(main.sys.stdin, "isatty", return_value=tty),
            patch.object(main.sys.stdin, "read", return_value=stdin_lines),
            patch.object(main.sys.stdout, "isatty", return_value=tty),
            patch.object(main, "console"),
            patch(
                "kerkov.core.config_manager.load_user_setting",
                return_value=saved_interface,
            ),
            patch("kerkov.tui.launch.run_tui", return_value=0) as run_tui,
            patch("kerkov.cli.kerkov_cli.KerkovCLI") as cli_cls,
            patch("kerkov.cli.main.asyncio.run"),
            patch("kerkov.cli.main._run_cli", new_callable=MagicMock),
        ):
            try:
                main.main()
            except SystemExit as exc:
                exit_code = exc.code if isinstance(exc.code, int) else 1
        return exit_code, run_tui, cli_cls

    def test_explicit_tui_carries_mode_and_approval(self):
        code, run_tui, cli_cls = self._run_main(
            ["--interface", "tui", "--mode", "red", "--yolo"]
        )

        self.assertEqual(code, 0)
        options = run_tui.call_args.args[0]
        self.assertEqual(options.mode, ModeType.RED)
        self.assertEqual(options.approval_mode, "yolo")
        cli_cls.assert_not_called()

    def test_saved_tui_preference_starts_the_tui(self):
        code, run_tui, _ = self._run_main([], saved_interface="tui")

        self.assertEqual(code, 0)
        run_tui.assert_called_once()

    def test_one_shot_falls_back_to_the_cli(self):
        code, run_tui, cli_cls = self._run_main(
            ["--interface", "tui", "--message", "hi"]
        )

        self.assertIsNone(code)
        run_tui.assert_not_called()
        cli_cls.assert_called_once()

    def test_non_tty_falls_back_to_the_cli(self):
        code, run_tui, cli_cls = self._run_main(
            ["--interface", "tui"], tty=False, stdin_lines=""
        )

        self.assertIsNone(code)
        run_tui.assert_not_called()
        cli_cls.assert_called_once()

    def test_resume_and_continue_reach_the_tui(self):
        code, run_tui, cli_cls = self._run_main(
            ["--interface", "tui", "--resume", "abc"]
        )

        self.assertEqual(code, 0)
        self.assertEqual(run_tui.call_args.args[0].resume, "abc")
        cli_cls.assert_not_called()
        _, run_tui, _ = self._run_main(["--interface", "tui", "--continue"])
        self.assertTrue(run_tui.call_args.args[0].continue_latest)


# What Python needs to start; everything else could carry the developer's setup.
CHILD_ENVIRONMENT_NAMES = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
RUN_CLI = "from kerkov.cli.main import main; main()"
# A venv's python.exe starts the real interpreter as its own child, which gets a
# new console under DETACHED_PROCESS, so the child has to drop its console itself.
RUN_CLI_WITHOUT_CONSOLE = (
    f"import ctypes; ctypes.windll.kernel32.FreeConsole(); {RUN_CLI}"
)


def _create_child_environment(home: str) -> dict[str, str]:
    """An environment that keeps a real CLI process off the developer's setup."""
    inherited = {
        name: os.environ[name] for name in CHILD_ENVIRONMENT_NAMES if name in os.environ
    }
    return {
        **inherited,
        "HOME": home,
        "USERPROFILE": home,
        "MCP_ENABLED": "false",
        "PYTHON_DOTENV_DISABLED": "true",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }


class CapturedOutputTest(unittest.TestCase):
    """A real process with no terminal, as scripts and agents run it."""

    def _run(
        self, *args: str, stdin: str = "", code: str = RUN_CLI
    ) -> "subprocess.CompletedProcess[bytes]":
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return subprocess.run(
            [sys.executable, "-c", code, "--no-welcome", *args],
            input=stdin.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=directory.name,
            env=_create_child_environment(directory.name),
            timeout=120,
        )

    def test_child_environment_omits_the_parents_provider_setup(self) -> None:
        parent = {
            "LLM_PROVIDER": "ollama",
            "OLLAMA_BASE_URL": "http://ollama.invalid",
            "ANTHROPIC_API_KEY": "dummy-key",
            "KERKOV_SETTINGS_FILE": "parent-settings.json",
        }
        with patch.dict(os.environ, parent):
            environment = _create_child_environment("child-home")

        self.assertTrue(parent.keys().isdisjoint(environment))
        self.assertEqual(environment["HOME"], "child-home")
        self.assertEqual(environment["USERPROFILE"], "child-home")

    def test_a_message_runs_and_prints_symbols(self) -> None:
        result = self._run("--message", "/mode")

        output = result.stdout.decode("utf-8")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("→", output)

    @unittest.skipUnless(sys.platform == "win32", "POSIX ends input by itself")
    def test_no_prompt_and_captured_output_exits_cleanly(self) -> None:
        result = self._run("--interface", "cli")

        output = result.stdout.decode("utf-8")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("end of file", output)

    @unittest.skipUnless(sys.platform == "win32", "Only Windows has CONIN$ to open")
    def test_runs_in_a_process_with_no_console(self) -> None:
        for args, stdin in (
            (("--message", "/mode"), ""),
            ((), "/mode\n"),
            (("--interface", "cli"), ""),
        ):
            with self.subTest(args=args, stdin=stdin):
                result = self._run(*args, stdin=stdin, code=RUN_CLI_WITHOUT_CONSOLE)

                output = result.stdout.decode("utf-8")
                self.assertEqual(result.returncode, 0, output)

    def test_a_piped_prompt_runs(self) -> None:
        result = self._run(stdin="/mode\n")

        output = result.stdout.decode("utf-8")
        self.assertEqual(result.returncode, 0, output)


class OneShotStatusTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        config = ConfigManager(
            MCP_ENABLED=False,
            KB_ENABLED=False,
            WORKSPACE_DIR=str(root / "workspaces"),
            USER_APPROVALS_PATH=str(root / "approvals.yaml"),
            HTTP_PROFILES_PATH=str(root / "profiles.yaml"),
        )
        with (
            patch("kerkov.cli.kerkov_cli.get_config", return_value=config),
            patch("kerkov.cli.kerkov_cli.get_credential_manager"),
            patch("kerkov.core.engagement.engagement_store.DEFAULT_STORE_DIR", root),
        ):
            self.cli = KerkovCLI()
        self.cli._initialize_provider = AsyncMock()
        self.cli.shutdown_processes = AsyncMock()
        self.cli.shutdown_mcp = AsyncMock()
        self.provider = MagicMock(model="test")
        self.provider.get_model_info.return_value = {"provider": "custom"}
        self.provider.get_max_context_tokens = AsyncMock(return_value=100_000)
        self.provider.get_max_output_tokens = AsyncMock(return_value=2048)
        self.answer = LLMResponse(model="test", content="hello")
        self.provider.complete = AsyncMock(return_value=self.answer)
        self.cli.provder_manager.set_provider(self.provider)

    def _run(self, *args: str, stdin: str = "") -> None:
        with (
            patch("kerkov.cli.kerkov_cli.KerkovCLI", return_value=self.cli),
            patch.object(main.sys, "argv", ["kerkov", "--no-welcome", *args]),
            patch.object(main.sys, "stdin", StringIO(stdin)),
            patch("kerkov.core.config_manager.load_user_setting", return_value=None),
        ):
            main.main()

    def test_resume_honors_explicit_approval_without_rewriting_the_transcript(
        self,
    ) -> None:
        store = self.cli.engagement_store
        saved = store.start_engagement("purple", "test", "normal", "yolo")
        store.detach()
        output = StringIO()
        with (
            patch.object(self.cli, "console", Console(file=output, width=160)),
            patch.object(self.cli, "run", new_callable=AsyncMock) as run,
            patch("kerkov.core.update_check.start_update_check", return_value=None),
        ):
            self._run("--resume", saved, "--approval", "normal")
        run.assert_awaited_once()
        self.assertIn("The saved approval mode is yolo", output.getvalue())
        self.assertIn("/approval normal", output.getvalue())
        self.assertEqual(self.cli.approval_mode_manager.current, ApprovalMode.NORMAL)
        self.assertEqual(
            store.read_snapshot(saved).engagement.metadata.approval_mode, "yolo"
        )
        asyncio.run(self.cli.restore_engagement(saved, clear_session_rules=True))
        self.assertEqual(self.cli.approval_mode_manager.current, ApprovalMode.YOLO)

    def test_continue_with_no_flag_uses_the_saved_approval(self) -> None:
        store = self.cli.engagement_store
        store.start_engagement("purple", "test", "normal", "strict")
        store.detach()
        self._run("--continue", "--message", "/mode")
        self.assertEqual(self.cli.approval_mode_manager.current, ApprovalMode.STRICT)

    def test_resume_warns_when_saved_yolo_is_restored(self) -> None:
        store = self.cli.engagement_store
        saved = store.start_engagement("purple", "test", "normal", "yolo")
        store.detach()
        output = StringIO()
        with (
            patch.object(self.cli, "console", Console(file=output, width=160)),
            patch.object(self.cli, "run", new_callable=AsyncMock),
            patch("kerkov.core.update_check.start_update_check", return_value=None),
        ):
            self._run("--resume", saved)
        self.assertIn("Tool approvals are disabled", output.getvalue())
        self.assertEqual(self.cli.approval_mode_manager.current, ApprovalMode.YOLO)

    def test_continue_honors_yolo_shorthand_for_this_launch_only(self) -> None:
        store = self.cli.engagement_store
        saved = store.start_engagement("purple", "test", "normal", "strict")
        store.detach()
        self._run("--continue", "--yolo", "--message", "/mode")
        self.assertEqual(self.cli.approval_mode_manager.current, ApprovalMode.YOLO)
        self.assertEqual(
            store.read_snapshot(saved).engagement.metadata.approval_mode, "strict"
        )

    def test_startup_override_cannot_hide_invalid_saved_approval(self) -> None:
        store = self.cli.engagement_store
        saved = store.start_engagement("purple", "test", "normal", "invalid")
        store.detach()
        with self.assertRaises(SystemExit) as caught:
            self._run("--resume", saved, "--approval", "normal", "--message", "hello")
        self.assertEqual(caught.exception.code, 1)
        self.assertIsNone(store.engagement_id)
        self.provider.complete.assert_not_awaited()

    def test_missing_provider_fails_a_prompt_but_allows_local_commands(self) -> None:
        self.cli.provder_manager.clear_provider()
        with self.assertRaises(SystemExit) as caught:
            self._run("--message", "hello")
        self.assertEqual(caught.exception.code, 1)
        self._run("--message", "/help")

    def test_failure_survives_a_later_success_and_runs_cleanup(self) -> None:
        self.provider.complete.side_effect = [RuntimeError("offline"), self.answer]
        with self.assertRaises(SystemExit) as caught:
            self._run("--message", "first", "--message", "second")
        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(self.provider.complete.await_count, 2)
        self.assertFalse(self.cli.tool_approval_helper.non_interactive_auto_approve)
        self.assertFalse(self.cli._non_interactive)
        self.assertEqual(self.cli._transient_system_prompts, [])
        self.cli.shutdown_processes.assert_awaited_once()
        self.cli.shutdown_mcp.assert_awaited_once()

    def _exit_status(self, failures: list[Exception]) -> object:
        self.provider.complete.side_effect = [*failures, self.answer]
        messages = [arg for _ in range(len(failures) + 1) for arg in ("--message", "x")]
        with self.assertRaises(SystemExit) as caught:
            self._run(*messages)
        return caught.exception.code

    def test_policy_refusals_have_their_own_exit_status(self) -> None:
        refusal = CodexAccessError("blocked", reason=FailureReason.POLICY_REFUSAL)
        access = CodexAccessError("Daybreak is not enabled")
        for failures, expected in (
            ([refusal], 3),
            ([refusal, refusal], 3),
            ([access], 1),
            ([CodexModelNotAvailableError("test", [])], 1),
            ([refusal, access], 1),
            ([access, refusal], 1),
            ([refusal, RuntimeError("offline")], 1),
        ):
            with self.subTest(failures=failures):
                self.assertEqual(self._exit_status(failures), expected)

    def test_quit_keeps_the_policy_refusal_status(self) -> None:
        self.provider.complete.side_effect = CodexAccessError(
            "blocked", reason=FailureReason.POLICY_REFUSAL
        )
        with self.assertRaises(SystemExit) as caught:
            self._run(stdin="hello\n/q\n")
        self.assertEqual(caught.exception.code, 3)

    def test_empty_answer_fails_piped_input(self) -> None:
        self.provider.complete.return_value = LLMResponse(model="test", content="")
        with self.assertRaises(SystemExit) as caught:
            self._run(stdin="hello\n")
        self.assertEqual(caught.exception.code, 1)

    def test_failure_before_the_request_returns_nonzero(self) -> None:
        self.cli.apply_mcp_tool_changes = AsyncMock(side_effect=RuntimeError("offline"))
        with self.assertRaises(SystemExit) as caught:
            self._run("--message", "hello")
        self.assertEqual(caught.exception.code, 1)
        self.provider.complete.assert_not_awaited()

    def test_successful_prompt_returns_normally_after_interactive_failure(self) -> None:
        self.provider.complete.side_effect = [RuntimeError("offline"), self.answer]
        asyncio.run(self.cli.get_response("first"))
        self._run("--message", "second")
        self.assertEqual(self.provider.complete.await_count, 2)

    def test_quit_cannot_clear_an_earlier_failure(self) -> None:
        self.provider.complete.side_effect = RuntimeError("offline")
        with self.assertRaises(SystemExit) as caught:
            self._run(stdin="hello\n/q\n")
        self.assertEqual(caught.exception.code, 1)


class ResumeEntryPointTest(unittest.TestCase):
    """`--resume`/`--continue` share the guards the `/resume` handler has."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EngagementStore(store_dir=Path(self._tmp.name))
        self.conversation = self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )
        self.agent_id = self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id=self.conversation,
            agent_type="recon",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _create_cli(self):
        cli = _create_mock_cli()
        cli.engagement_store = self.store
        return cli

    def test_an_agent_id_prints_its_transcript_instead_of_restoring(self):
        cli = self._create_cli()

        with patch("kerkov.cli.agent_transcript.render_agent_transcript") as render:
            asyncio.run(main._run_cli(cli, self.agent_id))

        render.assert_called_once()
        cli.restore_engagement.assert_not_called()
        cli.run.assert_not_awaited()

    def test_a_read_only_agent_run_cannot_process_a_prompt(self) -> None:
        cli = self._create_cli()
        with self.assertRaises(SystemExit) as caught:
            asyncio.run(main._run_cli(cli, self.agent_id, ["hello"]))
        self.assertEqual(caught.exception.code, 1)
        cli.run_non_interactive.assert_not_called()
        cli.shutdown_mcp.assert_awaited_once()

    def test_a_conversation_is_still_restored(self):
        cli = self._create_cli()

        asyncio.run(main._run_cli(cli, self.conversation))

        cli.restore_engagement.assert_called_once_with(
            self.conversation, one_shot=False, approval_override=None
        )
        cli.run.assert_awaited_once_with()

    def test_an_unrestorable_engagement_exits_with_a_message(self):
        cli = self._create_cli()
        cli.restore_engagement.side_effect = EngagementRestoreError("bad verbosity")

        with patch("kerkov.cli.main.console") as console:
            with self.assertRaises(SystemExit) as exit_info:
                asyncio.run(main._run_cli(cli, self.conversation))

        self.assertEqual(exit_info.exception.code, 1)
        printed = " ".join(str(c.args[0]) for c in console.print.call_args_list)
        self.assertIn("bad verbosity", printed)

    def test_missing_resume_id_prints_literally_and_exits(self) -> None:
        cli = self._create_cli()
        cli.restore_engagement.return_value = None
        output = StringIO()
        with patch.object(main, "console", Console(file=output)):
            with self.assertRaises(SystemExit) as caught:
                asyncio.run(main._run_cli(cli, "[/old]"))
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("Engagement '[/old]' not found.", output.getvalue())
        cli.run.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
