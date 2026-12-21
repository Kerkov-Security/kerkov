"""The terminal uses reviewed local text without sending a command to a provider."""

import asyncio
import io
import json
import re
from types import SimpleNamespace

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.training_message import TrainingMessage
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message


@pytest.fixture
def cli(tmp_path):
    store = EngagementStore(tmp_path / "engagements")
    store.start_engagement("Purple", "demo", "standard", "normal")
    history = [
        Message.user_turn("What's three plus two?"),
        Message(role="assistant", content="4"),
    ]
    for message in history:
        store.append_message(message)
    store.record_run_outcome(status="completed", iterations=1, elapsed_seconds=0.1)
    return SimpleNamespace(
        console=Console(file=io.StringIO(), width=300),
        engagement_store=store,
        conversation_history=history,
    )


def _run(cli, text):
    command = InputParser.parse_for_message_type(text)
    assert isinstance(command, TrainingMessage)
    with cli.console.capture() as captured:
        asyncio.run(command.execute(cli))
    return captured.get()


def test_rating_review_approval_export_and_revoke(cli):
    original = list(cli.conversation_history)
    answer = "[bold]Five[/bold]  total.\nThat is 5."
    assert "review" in _run(cli, "/feedback correct " + answer)
    assert "1 pending" in _run(cli, "/training status")
    assert "No approved" in _run(cli, "/training export")
    preview = _run(cli, "/training review")
    assert answer in preview
    code = re.search(r"/training approve ([a-f0-9]{12})", preview).group(1)
    assert "Approved" in _run(cli, f"/training approve {code}")
    assert "1 approved" in _run(cli, "/training")
    assert "Wrote 1" in _run(cli, "/training export")
    root = cli.engagement_store.store_dir / "training" / "exports"
    [export] = root.glob("*.jsonl")
    assert json.loads(export.read_text())["messages"][-1]["content"] == answer
    assert "Removed" in _run(cli, f"/training revoke {code}")
    assert not export.exists()
    assert cli.conversation_history == original


@pytest.mark.parametrize(
    "command",
    [
        "/feedback",
        "/feedback export",
        "/feedback correct",
        "/feedback good extra",
        "/training good",
        "/training approve",
        "/training export file",
        "/training review 0",
    ],
)
def test_invalid_syntax_stays_local_and_does_not_record_data(cli, command):
    assert _run(cli, command)
    assert not (cli.engagement_store.store_dir / "training").exists()
