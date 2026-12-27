"""`/autonomy` is retired but still applies the settings a level stood for."""

import asyncio
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from kerkov.cli.messages.autonomy_info_message import AutonomyInfoMessage
from kerkov.cli.messages.switch_approval_message import SwitchApprovalMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.core.engagement.engagement_store import EngagementStore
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
        _record_one_shot_failure=MagicMock(),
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
    cli.engagement_store.update_approval_mode.assert_called_once_with(
        approval.value, verbosity=verbosity.value
    )
    assert "/continuation" in cli.console.file.getvalue()


@pytest.mark.parametrize("preset", [False, True])
@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError])
def test_failed_preference_save_keeps_live_settings_and_allows_retry(
    tmp_path: Path, preset: bool, error: type[OSError]
) -> None:
    cli = _create_mock_cli()
    cli.engagement_store = store = EngagementStore(tmp_path)
    eid = store.start_engagement("Purple", "model", "normal", "normal")
    prompt = cli.conversation_history[0].content
    command = SwitchAutonomyMessage("1") if preset else SwitchApprovalMessage("strict")
    with patch.object(store, "_append_record", side_effect=error):
        asyncio.run(command.execute(cli))

    assert cli.verbosity_manager.current is Verbosity.NORMAL
    assert cli.approval_mode_manager.current is ApprovalMode.NORMAL
    assert cli.conversation_history[0].content == prompt
    assert "Could not save" in cli.console.file.getvalue()
    cli._record_one_shot_failure.assert_called_once_with()

    asyncio.run(command.execute(cli))
    assert len((tmp_path / f"{eid}.jsonl").read_bytes().splitlines()) == 2
    saved = store.read_snapshot(eid).engagement.metadata
    assert saved.approval_mode == cli.approval_mode_manager.current.value == "strict"
    assert saved.verbosity == cli.verbosity_manager.current.value
    assert saved.verbosity == ("detailed" if preset else "normal")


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
