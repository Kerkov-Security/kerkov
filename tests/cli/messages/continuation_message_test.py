"""`/continuation` and the welcome text report what this run will really do."""

import asyncio
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.continuation_message import ContinuationMessage
from kerkov.core.session.continuation import Continuation, ContinuationManager


def _create_mock_cli() -> KerkovCLI:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.console = Console(file=StringIO(), width=300, color_system=None)
    cli.continuation_manager = ContinuationManager(Continuation.STEP)
    cli.mode_manager = MagicMock()
    cli.mode_manager.current_mode = SimpleNamespace(
        name="Purple", description="Both", color="magenta"
    )
    for manager in (
        "reasoning_effort_manager",
        "verbosity_manager",
        "approval_mode_manager",
    ):
        setattr(cli, manager, MagicMock(current=SimpleNamespace(value="normal")))
    cli.provder_manager = SimpleNamespace(provider=None)
    cli.tool_approval_helper = MagicMock()
    cli._transient_system_prompts = []
    cli._settle_agents_non_interactive = AsyncMock()
    return cli


def test_invalid_continuation_fails_a_one_shot_run() -> None:
    cli = _create_mock_cli()
    status = asyncio.run(
        cli.run_non_interactive(["/continuation invalid", "/continuation"])
    )
    assert status == 1
    assert cli.continuation_manager.current is Continuation.STEP


# `--message` and piped input both arrive here.
def test_a_one_shot_run_reports_auto_and_keeps_the_preference():
    cli = _create_mock_cli()
    with patch("kerkov.core.session.continuation_command.save_choice") as save:
        status = asyncio.run(
            cli.run_non_interactive(["/continuation"], show_welcome=True)
        )

    shown = cli.console.file.getvalue()
    assert status == 0
    assert "Continuation: Auto" in shown and "Continuation: Step" not in shown
    assert "Continuation: auto for this run" in shown
    assert "Interactive sessions use step" in shown
    save.assert_not_called()
    assert cli.continuation_manager.current is Continuation.STEP


@pytest.mark.parametrize("continuation", list(Continuation))
def test_an_interactive_session_reports_its_preference(continuation):
    cli = _create_mock_cli()
    cli.continuation_manager.set(continuation)
    asyncio.run(ContinuationMessage().execute(cli))
    cli._display_welcome()

    shown = cli.console.file.getvalue()
    assert f"Continuation: {continuation.value}\n" in shown
    assert f"Continuation: {continuation.value.capitalize()}" in shown
    assert "for this run" not in shown
