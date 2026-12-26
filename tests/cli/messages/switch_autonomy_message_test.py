"""`/autonomy` is retired but still applies the settings a level stood for."""

import asyncio
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.console import Console

from kerkov.cli.messages.autonomy_info_message import AutonomyInfoMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.core.session.approval_mode_manager import ApprovalMode, ApprovalModeManager
from kerkov.core.session.continuation import ContinuationManager
from kerkov.core.session.verbosity_manager import Verbosity, VerbosityManager
from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER, VERBOSITY_PROMPTS
from kerkov.models.basic_models import Message


def _create_mock_cli(history: bool = True) -> SimpleNamespace:
    prompt = "Base." + VERBOSITY_MARKER + VERBOSITY_PROMPTS[Verbosity.NORMAL]
    return SimpleNamespace(
        console=Console(file=StringIO(), width=300, color_system=None),
        verbosity_manager=VerbosityManager(),
        approval_mode_manager=ApprovalModeManager(),
        continuation_manager=ContinuationManager(),
        _non_interactive=False,
        engagement_store=MagicMock(),
        conversation_history=(
            [Message(role="system", content=prompt)] if history else []
        ),
    )


@pytest.mark.parametrize(
    ("level", "verbosity", "approval"),
    [
        ("3", Verbosity.QUIET, ApprovalMode.PERMISSIVE),
        ("guided", Verbosity.DETAILED, ApprovalMode.STRICT),
        ("autonomous", Verbosity.QUIET, ApprovalMode.YOLO),
    ],
)
def test_a_level_sets_both_and_names_the_replacements(level, verbosity, approval):
    cli = _create_mock_cli()
    asyncio.run(SwitchAutonomyMessage(level).execute(cli))
    assert cli.verbosity_manager.current is verbosity
    assert cli.approval_mode_manager.current is approval
    content = cli.conversation_history[0].content
    assert VERBOSITY_PROMPTS[verbosity] in content
    assert VERBOSITY_PROMPTS[Verbosity.NORMAL] not in content
    cli.engagement_store.update_approval_mode.assert_called_once_with(approval.value)
    assert "/continuation" in cli.console.file.getvalue()


def test_an_invalid_level_changes_nothing():
    cli = _create_mock_cli(history=False)
    asyncio.run(SwitchAutonomyMessage("invalid").execute(cli))
    assert "Invalid autonomy level" in cli.console.file.getvalue()
    assert cli.approval_mode_manager.current is ApprovalMode.NORMAL


def test_bare_autonomy_points_to_the_replacements():
    cli = _create_mock_cli()
    asyncio.run(AutonomyInfoMessage().execute(cli))
    shown = cli.console.file.getvalue()
    for command in ("/approval", "/continuation", "/verbosity"):
        assert command in shown
