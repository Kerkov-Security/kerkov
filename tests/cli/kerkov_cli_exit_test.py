"""Tests for CLI exit messaging and agent teardown."""

import asyncio
import shlex
import sys
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

from rich.console import Console

from kerkov.agents.agent_registry import AgentRegistry
from kerkov.agents.agent_session import AgentSession, AgentState
from kerkov.agents.agent_supervisor import AgentSpawnSpec, AgentSupervisor
from kerkov.agents.models import AgentRunReport
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.core.engagement.engagement_store import EngagementStore


class KerkovCliExitTest(unittest.TestCase):
    """Tests for resume command output on exit."""

    def _create_cli_with_engagement(self, engagement_id):
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.engagement_store = MagicMock()
        cli.engagement_store.engagement_id = engagement_id
        return cli

    def test_resume_command_includes_active_engagement_id(self):
        cli = self._create_cli_with_engagement("abc123")

        self.assertEqual(
            cli.get_resume_command_message(),
            "Resume this session with: uv run kerkov --resume abc123",
        )

    def test_resume_command_falls_back_without_engagement_id(self):
        cli = self._create_cli_with_engagement(None)

        self.assertEqual(
            cli.get_resume_command_message(),
            "No active engagement has been saved yet, so there is no resume command.",
        )

    def test_resume_hint_keeps_a_path_as_one_literal_argument(self) -> None:
        with TemporaryDirectory() as folder:
            store = EngagementStore(Path(folder) / "Local Notes [archive]")
            saved_id = store.start_engagement("purple", "demo", "normal", "normal")
            path = str(store.store_dir / saved_id)
            self.assertIsNotNone(store.load_engagement(path))
            cli = KerkovCLI.__new__(KerkovCLI)
            cli.engagement_store = store
            output = StringIO()
            cli.console = Console(file=output, width=45)
            cli.print_resume_command()
            hint = output.getvalue().rstrip()
            self.assertIn("--resume ", hint)
            argument = hint.split("--resume ", 1)[1]
            if sys.platform == "win32":
                self.assertEqual(argument, f'"{path}"')
            else:
                self.assertEqual(shlex.split(argument), [path])

    def test_windows_resume_quotes_paths_even_without_spaces(self) -> None:
        for path in (r"C:\Local Notes [archive]\abc", r"C:\R&D\abc"):
            with self.subTest(path=path), patch.object(sys, "platform", "win32"):
                cli = self._create_cli_with_engagement(path)
                self.assertTrue(
                    cli.get_resume_command_message().endswith(f'--resume "{path}"')
                )

    def test_windows_resume_keeps_dollar_signs_and_smart_quotes_literal(self) -> None:
        for path, literal in (
            (r"C:\Sam's $Budget\abc", r"C:\Sam''s $Budget\abc"),
            (r"C:\Sam’s $Budget\abc", r"C:\Sam’’s $Budget\abc"),
            (r"C:\“Meeting notes”\abc", r"C:\“Meeting notes”\abc"),
        ):
            with self.subTest(path=path), patch.object(sys, "platform", "win32"):
                cli = self._create_cli_with_engagement(path)
                hint = cli.get_resume_command_message()
                self.assertIn("PowerShell", hint)
                self.assertTrue(hint.endswith(f"--resume '{literal}'"))

    def test_print_resume_command_is_idempotent(self):
        cli = self._create_cli_with_engagement("abc123")
        output = StringIO()
        cli.console = Console(file=output)

        cli.print_resume_command()
        cli.print_resume_command()

        self.assertEqual(output.getvalue(), cli.get_resume_command_message() + "\n")


class _HangingRunner:
    """An agent that never finishes on its own — quit has to cancel it."""

    def __init__(self, session: AgentSession):
        self._session = session

    def effective_max_iterations(self) -> int:
        return 30

    async def run(self) -> AgentRunReport:
        self._session.engagement_id = f"eng-{self._session.id}"
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class ShutdownAgentsTest(unittest.TestCase):
    """Quit paths must leave no agent task pending."""

    def _create_cli(self) -> KerkovCLI:
        cli = KerkovCLI.__new__(KerkovCLI)
        cli.engagement_store = MagicMock()
        # The hanging runner ignores the interrupt; skip the 2s grace window.
        cli.agent_supervisor = AgentSupervisor(
            AgentRegistry(max_depth=2, max_total=5), cancel_grace_seconds=0.01
        )
        return cli

    def test_shutdown_cancels_outstanding_agents_and_prints_resume_hints(self):
        printed: list = []

        async def scenario():
            cli = self._create_cli()
            sessions = cli.agent_supervisor.spawn(
                [
                    AgentSpawnSpec(
                        profile="recon",
                        task="hang",
                        build_runner=lambda session, workspace: _HangingRunner(session),
                    )
                ],
                parent_depth=0,
            )
            await asyncio.sleep(0)
            with patch.object(cli, "console", create=True) as mock_console:
                await cli.shutdown_agents()
                printed.extend(
                    str(call.args[0]) for call in mock_console.print.call_args_list
                )
            return sessions

        sessions = asyncio.run(scenario())
        self.assertTrue(all(s.task_handle.done() for s in sessions))
        self.assertEqual(sessions[0].state, AgentState.CANCELLED)
        self.assertTrue(any("Cancelled 1 running agent" in p for p in printed))
        self.assertTrue(any("--resume eng-a1" in p for p in printed))

    def test_shutdown_is_silent_when_no_agents_are_running(self):
        async def scenario():
            cli = self._create_cli()
            with patch.object(cli, "console", create=True) as mock_console:
                await cli.shutdown_agents()
                return mock_console.print.call_count

        self.assertEqual(asyncio.run(scenario()), 0)


class ShutdownProcessesTest(unittest.TestCase):
    """Quit paths must stop sessions and daemons the operator started."""

    def test_shutdown_stops_the_shared_process_supervisor(self):
        cli = KerkovCLI.__new__(KerkovCLI)
        supervisor = MagicMock()
        supervisor.shutdown = AsyncMock(return_value=["a1b2", "c3d4"])

        with (
            patch(
                "kerkov.cli.kerkov_cli.get_process_supervisor",
                return_value=supervisor,
            ),
            patch.object(cli, "console", create=True) as mock_console,
        ):
            asyncio.run(cli.shutdown_processes())

        supervisor.shutdown.assert_awaited_once_with()
        mock_console.print.assert_called_once_with(
            "[dim]Stopped 2 running process(es).[/dim]"
        )


if __name__ == "__main__":
    unittest.main()
