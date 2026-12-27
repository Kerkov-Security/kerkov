"""A verbosity change must match what reopening the conversation will restore."""

import asyncio
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from rich.console import Console

from kerkov.cli.messages.switch_verbosity_message import SwitchVerbosityMessage
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.verbosity_manager import Verbosity, VerbosityManager
from kerkov.models.basic_models import Message


def _create_mock_cli(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        console=Console(file=StringIO(), width=120),
        engagement_store=EngagementStore(tmp_path),
        verbosity_manager=VerbosityManager(),
        conversation_history=[Message(role="system", content="Original")],
        _record_one_shot_failure=Mock(),
    )


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_failed_save_keeps_verbosity_and_allows_retry(
    tmp_path: Path, error: type[OSError]
) -> None:
    cli = _create_mock_cli(tmp_path)
    store = cli.engagement_store
    eid = store.start_engagement("Purple", "model", "normal", "normal")
    command = SwitchVerbosityMessage("quiet")

    with patch.object(store, "_append_record", side_effect=error):
        asyncio.run(command.execute(cli))

    shown = cli.console.file.getvalue()
    assert "Could not save verbosity" in shown
    assert "Verbosity switched" not in shown
    cli._record_one_shot_failure.assert_called_once_with()
    assert cli.verbosity_manager.current is Verbosity.NORMAL
    assert cli.conversation_history[0].content == "Original"
    assert store.read_snapshot(eid).engagement.metadata.verbosity == "normal"

    asyncio.run(command.execute(cli))
    assert "Verbosity switched" in cli.console.file.getvalue()
    assert cli.verbosity_manager.current is Verbosity.QUIET
    assert cli.conversation_history[0].content != "Original"
    assert store.read_snapshot(eid).engagement.metadata.verbosity == "quiet"


def test_verbosity_before_a_conversation_only_changes_the_live_setting(
    tmp_path: Path,
) -> None:
    cli = _create_mock_cli(tmp_path)
    asyncio.run(SwitchVerbosityMessage("quiet").execute(cli))
    assert cli.verbosity_manager.current is Verbosity.QUIET
    cli._record_one_shot_failure.assert_not_called()
    assert cli.engagement_store.engagement_id is None
