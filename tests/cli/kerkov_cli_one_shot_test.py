"""Tests for how a one-shot (`--message`) run hands agent reports to stdout."""

import asyncio
import io
import unittest
from typing import Optional
from unittest.mock import MagicMock

from rich.console import Console

from kerkov.agents.agent_registry import AgentRegistry
from kerkov.agents.agent_session import AgentSession
from kerkov.agents.agent_supervisor import AgentSpawnSpec, AgentSupervisor
from kerkov.agents.models import AgentRunReport
from kerkov.cli.kerkov_cli import KerkovCLI

FINDINGS_URL = "https://example.test/findings"
CELL_END_MARKER = "CELL-END-MARKER"
LONG_CELL = "long-detail " * 20 + CELL_END_MARKER
EMOJI_CODE_TEXT = "status :x: unchanged"
FINDINGS = (
    f"RESULT-123 [reference]({FINDINGS_URL}) {EMOJI_CODE_TEXT}\n\n"
    "| host | detail |\n"
    "| --- | --- |\n"
    f"| sample | {LONG_CELL} |"
)


class _FakeRunner:
    """Finishes with fixed findings once its gate (if any) is released."""

    def __init__(self, session: AgentSession, gate: Optional[asyncio.Event]):
        self._session = session
        self._gate = gate

    def effective_max_iterations(self) -> int:
        return 30

    async def run(self) -> AgentRunReport:
        if self._gate is not None:
            await self._gate.wait()
        return AgentRunReport(
            status="completed",
            findings=FINDINGS,
            agent_type=self._session.profile,
            agent_run_id=self._session.agent_run_id,
        )


def _create_mock_cli() -> tuple:
    cli = KerkovCLI.__new__(KerkovCLI)
    buffer = io.StringIO()
    cli.console = Console(file=buffer, width=120, force_terminal=False)
    cli.output_sink = MagicMock()
    cli.engagement_store = MagicMock()
    cli.conversation_history = []
    cli.tool_approval_helper = MagicMock()
    cli._transient_system_prompts = []
    cli.agent_supervisor = AgentSupervisor(
        AgentRegistry(max_depth=2, max_total=5), cancel_grace_seconds=0.01
    )
    return cli, buffer


def _spawn(cli: KerkovCLI, gate: Optional[asyncio.Event] = None) -> AgentSession:
    (session,) = cli.agent_supervisor.spawn(
        [
            AgentSpawnSpec(
                profile="recon",
                task="check sample",
                name="sample-check",
                build_runner=lambda session, workspace: _FakeRunner(session, gate),
            )
        ],
        parent_depth=0,
    )
    return session


def _report_messages(cli: KerkovCLI) -> list:
    return [m for m in cli.conversation_history if "RESULT-123" in m.content]


class OneShotReportOutputTest(unittest.TestCase):
    def _run_one_shot(self, turn) -> tuple:
        cli, buffer = _create_mock_cli()

        async def execute(user_message):
            await turn(cli)

        cli._execute_user_message_safely = execute
        asyncio.run(cli.run_non_interactive(["check sample"]))
        return cli, buffer.getvalue()

    def test_a_report_finished_before_shutdown_prints_its_findings(self):
        async def turn(cli):
            session = _spawn(cli)
            await session.task_handle

        cli, stdout = self._run_one_shot(turn)

        self.assertIn("RESULT-123", stdout)
        self.assertIn(FINDINGS_URL, stdout)
        self.assertIn(CELL_END_MARKER, stdout)
        self.assertIn(EMOJI_CODE_TEXT, stdout)
        self.assertEqual(len(_report_messages(cli)), 1)

    def test_a_report_finished_during_shutdown_prints_its_findings(self):
        async def turn(cli):
            gate = asyncio.Event()
            _spawn(cli, gate)
            asyncio.get_running_loop().call_soon(gate.set)

        cli, stdout = self._run_one_shot(turn)

        self.assertIn("RESULT-123", stdout)
        self.assertIn(FINDINGS_URL, stdout)
        self.assertIn(CELL_END_MARKER, stdout)
        self.assertIn(EMOJI_CODE_TEXT, stdout)
        self.assertEqual(len(_report_messages(cli)), 1)

    def test_a_report_collected_by_agent_wait_is_not_printed_again(self):
        async def turn(cli):
            session = _spawn(cli)
            await cli.agent_supervisor.wait([session.id])

        cli, stdout = self._run_one_shot(turn)

        self.assertNotIn("RESULT-123", stdout)
        self.assertEqual(_report_messages(cli), [])


class InteractiveReportNoticeTest(unittest.TestCase):
    def test_interactive_delivery_announces_without_printing_findings(self):
        cli, buffer = _create_mock_cli()

        async def scenario():
            session = _spawn(cli)
            await session.task_handle
            cli._deliver_agent_reports()

        asyncio.run(scenario())

        self.assertNotIn("RESULT-123", buffer.getvalue())
        notice = cli.output_sink.info.call_args.args[0]
        self.assertIn("report added to the conversation", notice)
        self.assertEqual(len(_report_messages(cli)), 1)


if __name__ == "__main__":
    unittest.main()
