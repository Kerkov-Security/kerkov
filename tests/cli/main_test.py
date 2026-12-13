"""Tests for CLI non-interactive entrypoints."""

import argparse
import asyncio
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
from kerkov.core.session.modes import ModeType


def _create_mock_cli() -> MagicMock:
    cli = MagicMock()
    cli._initialize_provider = AsyncMock()
    cli.start_mcp = AsyncMock()
    cli.shutdown_mcp = AsyncMock()
    cli.shutdown_processes = AsyncMock()
    cli.run = AsyncMock()
    cli.restore_engagement = AsyncMock()
    return cli


class MainTest(unittest.TestCase):
    """Tests for kerkov.cli.main helpers and dispatch."""

    def test_parse_args_collects_repeated_messages(self):
        args = main.parse_args(
            ["--message", "/provider codex", "--message", "scan target"]
        )

        self.assertEqual(args.message, ["/provider codex", "scan target"])
        self.assertFalse(args.no_welcome)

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

    def test_run_cli_stops_processes_after_a_one_shot_message(self):
        cli = _create_mock_cli()
        cli.run_non_interactive = AsyncMock()

        asyncio.run(main._run_cli(cli, non_interactive_inputs=["scan target"]))

        cli.run_non_interactive.assert_awaited_once()
        cli.shutdown_processes.assert_awaited_once_with()

    def test_run_cli_still_closes_mcp_when_stopping_processes_fails(self):
        cli = _create_mock_cli()
        cli.shutdown_processes = AsyncMock(side_effect=RuntimeError("boom"))

        with self.assertRaises(RuntimeError):
            asyncio.run(main._run_cli(cli))

        cli.shutdown_mcp.assert_awaited_once_with()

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
            patch.object(
                main, "parse_args", return_value=main.parse_args(["--interface", "cli"])
            ),
            patch.object(main.sys.stdin, "isatty", return_value=True),
            patch("kerkov.core.config_manager.load_user_setting", return_value=None),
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
                "--preserve-env=LLM_PROVIDER,DEFAULT_OLLAMA_MODEL,OLLAMA_BASE",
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
        tty: bool = True,
    ) -> tuple[Optional[int], MagicMock, MagicMock]:
        config = MagicMock()
        exit_code: Optional[int] = None
        with (
            patch.object(main, "parse_args", return_value=main.parse_args(argv)),
            patch.object(main.sys.stdin, "isatty", return_value=tty),
            patch.object(main.sys.stdout, "isatty", return_value=tty),
            patch.object(main, "console") as self.console,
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
            {"APPROVAL_MODE": "strict", "VERBOSITY": "silent"},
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

    def test_non_tty_ignores_a_saved_web_preference(self):
        with patch.object(main.sys.stdin, "read", return_value=""):
            code, launch, cli_cls = self._run_main([], saved_interface="web", tty=False)

        self.assertIsNone(code)
        launch.assert_not_called()
        cli_cls.assert_called_once()

    def test_non_tty_still_honours_an_explicit_web_interface(self):
        with patch.object(main.sys.stdin, "read", return_value=""):
            code, launch, cli_cls = self._run_main(["--interface", "web"], tty=False)

        self.assertEqual(code, 0)
        launch.assert_called_once()
        cli_cls.assert_not_called()

    def test_explicit_web_with_mode_is_refused_before_launch(self):
        code, launch, cli_cls = self._run_main(
            ["--interface", "web", "--approval", "strict", "--mode", "red"]
        )

        self.assertEqual(code, 1)
        launch.assert_not_called()
        cli_cls.assert_not_called()
        self.assertIn("--interface tui", self.console.print.call_args.args[0])

    def test_yolo_is_forwarded_by_default(self):
        code, launch, _ = self._run_main(["--interface", "web", "--yolo"])

        self.assertEqual(code, 0)
        self.assertEqual(
            launch.call_args.kwargs["environment"], {"APPROVAL_MODE": "yolo"}
        )


class TuiInterfaceStartupTest(unittest.TestCase):
    """The terminal UI is the default interactive interface; the CLI is legacy."""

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
            patch.object(main, "console") as self.console,
            patch(
                "kerkov.core.config_manager.load_user_setting",
                return_value=saved_interface,
            ),
            patch("kerkov.tui.launch.run_tui", return_value=0) as run_tui,
            patch("kerkov.cli.interface_selector.save_user_setting") as self.save,
            patch(
                "kerkov.cli.interface_selector.prompt_for_interface",
                return_value="tui",
            ) as self.prompt,
            patch("kerkov.cli.kerkov_cli.KerkovCLI") as cli_cls,
            patch("kerkov.cli.main.asyncio.run"),
            patch("kerkov.cli.main._run_cli", new_callable=MagicMock) as self.run_cli,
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

    def test_explicit_tui_explains_one_shot_fallback(self):
        for argv, stdin_lines in (
            (["--interface", "tui", "--message", "hi"], ""),
            (["--interface", "tui"], "hi\n"),
        ):
            with self.subTest(argv=argv):
                code, run_tui, _ = self._run_main(
                    argv, tty=not stdin_lines, stdin_lines=stdin_lines
                )
                self.assertIsNone(code)
                run_tui.assert_not_called()
                self.console.print.assert_called_once()
                self.assertIn("One-shot input", self.console.print.call_args.args[0])
                self.assertEqual(
                    self.run_cli.call_args.kwargs["non_interactive_inputs"], ["hi"]
                )

    def test_scripts_ignore_saved_preferences_without_notices_or_migration(self):
        for saved, stdin_lines in (
            ("cli", ""),
            ("cli", "hi\n"),
            ("tui", ""),
            ("web", ""),
        ):
            with self.subTest(saved=saved, stdin_lines=stdin_lines):
                code, run_tui, cli_cls = self._run_main(
                    [] if stdin_lines else ["--message", "hi"],
                    saved_interface=saved,
                    tty=not stdin_lines,
                    stdin_lines=stdin_lines,
                )
                self.assertIsNone(code)
                run_tui.assert_not_called()
                cli_cls.assert_called_once()
                self.console.print.assert_not_called()
                self.save.assert_not_called()

    def test_session_flags_start_the_tui_over_a_saved_web_preference(self):
        for argv in (["--mode", "red"], ["--continue"], ["--resume", "abc"]):
            with self.subTest(argv=argv):
                code, run_tui, cli_cls = self._run_main(argv, saved_interface="web")
                self.assertEqual(code, 0)
                run_tui.assert_called_once()
                cli_cls.assert_not_called()

    def test_explicit_cli_is_the_legacy_opt_in(self):
        code, run_tui, cli_cls = self._run_main(["--interface", "cli"], "tui")

        self.assertIsNone(code)
        run_tui.assert_not_called()
        cli_cls.assert_called_once()

    def test_a_saved_cli_starts_the_tui_and_is_migrated_once(self):
        code, run_tui, cli_cls = self._run_main([], saved_interface="cli")

        self.assertEqual(code, 0)
        run_tui.assert_called_once()
        cli_cls.assert_not_called()
        self.save.assert_called_once_with("INTERFACE", "tui")

    def test_no_preference_prompts_with_the_tui_offered(self):
        code, run_tui, _ = self._run_main([])

        self.assertEqual(code, 0)
        self.prompt.assert_called_once()
        run_tui.assert_called_once()

    def test_non_tty_without_a_preference_uses_the_legacy_cli(self):
        code, run_tui, cli_cls = self._run_main([], tty=False)

        self.assertIsNone(code)
        self.prompt.assert_not_called()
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

    def test_a_conversation_is_still_restored(self):
        cli = self._create_cli()

        asyncio.run(main._run_cli(cli, self.conversation))

        cli.restore_engagement.assert_called_once_with(self.conversation)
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


if __name__ == "__main__":
    unittest.main()
