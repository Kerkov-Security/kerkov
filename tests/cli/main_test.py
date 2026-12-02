"""Tests for CLI non-interactive entrypoints."""

import argparse
import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

from kerkov.cli import main
from kerkov.core.engagement.engagement_restore import EngagementRestoreError
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.modes import ModeType


def _create_mock_cli() -> MagicMock:
    cli = MagicMock()
    cli._initialize_provider = AsyncMock()
    cli.start_mcp = AsyncMock()
    cli.shutdown_mcp = AsyncMock()
    cli.run = AsyncMock()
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
        cli.shutdown_mcp.assert_awaited_once_with()

    def test_run_cli_closes_mcp_servers_on_quit(self):
        cli = _create_mock_cli()
        cli.run = AsyncMock(side_effect=SystemExit(0))

        with self.assertRaises(SystemExit):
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
            patch.object(main, "console"),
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

    def test_one_shot_runs_in_the_legacy_cli_whatever_is_saved(self):
        for argv, saved in (
            (["--interface", "tui", "--message", "hi"], None),
            (["--message", "hi"], "tui"),
        ):
            with self.subTest(argv=argv, saved=saved):
                code, run_tui, cli_cls = self._run_main(argv, saved_interface=saved)
                self.assertIsNone(code)
                run_tui.assert_not_called()
                cli_cls.assert_called_once()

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
