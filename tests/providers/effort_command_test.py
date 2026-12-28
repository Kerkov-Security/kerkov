"""`/effort` reports what the model is sent and saves the operator's choice."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.effort_message import EffortMessage
from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR
from kerkov.core.session.reasoning_effort_manager import ReasoningEffortManager
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.providers.deepseek_provider import DeepSeekProvider
from kerkov.providers.effort_command import run_effort_command


class _Provider(BaseLLMProvider):
    def __init__(self, supported, caches=False):
        super().__init__("key", "m-1")
        self._supported = supported
        self._caches = caches

    @property
    def caches_prompt_prefix(self):
        return self._caches

    async def _supported_reasoning_efforts(self):
        if isinstance(self._supported, Exception):
            raise self._supported
        return self._supported

    async def complete(self, *args, **kwargs):
        raise AssertionError("the command must not call the model")

    def get_model_info(self):
        return {"provider": "test", "model": self.model}

    def list_models(self):
        return [self.model]

    def validate_connection(self):
        return True

    async def get_max_context_tokens(self):
        return None

    async def get_max_output_tokens(self):
        return None


@pytest.fixture(autouse=True)
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    return path


def _run(provider, argument, efforts=None, routing=False):
    efforts = efforts or ReasoningEffortManager()
    return asyncio.run(
        run_effort_command(
            SimpleNamespace(provider=provider, agent_routing_enabled=routing),
            efforts,
            argument,
        )
    )


def test_no_argument_reports_without_saving(settings_path):
    reply = _run(_Provider(tuple(ReasoningEffort)), None)
    assert reply.title == "Reasoning effort: medium"
    assert "m-1 is sent medium." in reply.detail
    assert not reply.changed
    assert not settings_path.exists()


@pytest.mark.parametrize("argument", [None, "high"])
def test_deepseek_preview_explains_when_history_disables_thinking(argument):
    provider = DeepSeekProvider("key", "https://api.deepseek.com", "deepseek-flash")
    detail = _run(provider, argument).detail
    assert (
        "sent high unless tools are enabled and a prior reply lacks reasoning" in detail
    )
    assert "disables thinking and omits effort" in detail


@pytest.mark.parametrize(
    ("supported", "expected"),
    [
        ((ReasoningEffort.LOW, ReasoningEffort.HIGH), "does not offer max, so it is"),
        ((), "Kerkov sends no effort to m-1"),
        (RuntimeError("offline"), "Could not check which levels m-1 accepts"),
    ],
)
def test_change_reports_what_the_model_is_really_sent(
    supported, expected, settings_path
):
    efforts = ReasoningEffortManager()
    reply = _run(_Provider(supported), "MAX", efforts)
    assert expected in reply.detail
    assert reply.changed
    assert efforts.current is ReasoningEffort.MAX
    assert json.loads(settings_path.read_text()) == {"REASONING_EFFORT": "max"}


def test_cache_rewrite_is_mentioned_only_when_it_happens():
    levels = tuple(ReasoningEffort)
    assert "prompt cache" in _run(_Provider(levels, caches=True), "high").detail
    assert "prompt cache" not in _run(_Provider(levels, caches=True), "medium").detail
    assert "prompt cache" not in _run(_Provider(levels), "high").detail


def test_reports_the_level_agents_use():
    levels = _Provider(tuple(ReasoningEffort))
    assert "New agents use the same level." in _run(levels, None).detail
    assert "New agents" not in _run(levels, "high").detail
    efforts = ReasoningEffortManager(agent_override=ReasoningEffort.LOW)
    for argument in (None, "high"):
        detail = _run(levels, argument, efforts).detail
        assert "New agents use low (AGENT_REASONING_EFFORT)." in detail
    assert "low for small tasks" in _run(levels, None, routing=True).detail


def test_works_before_a_provider_is_selected():
    assert "Select a provider" in _run(None, "low").detail


def test_unknown_level_changes_nothing(settings_path):
    efforts = ReasoningEffortManager()
    with pytest.raises(ValueError, match="low, medium, high, xhigh, max"):
        _run(_Provider(()), "extreme", efforts)
    assert efforts.current is ReasoningEffort.MEDIUM
    assert not settings_path.exists()


def test_environment_override_is_reported(monkeypatch):
    monkeypatch.setenv("REASONING_EFFORT", "low")
    assert "REASONING_EFFORT=low" in _run(_Provider(()), "high").detail
    assert "REASONING_EFFORT=low" in _run(_Provider(()), None).detail


@pytest.mark.parametrize(
    ("typed", "argument"), [("/effort", None), ("/effort high", "high")]
)
def test_cli_parses_the_command(typed, argument):
    message = InputParser.parse_for_message_type(typed)
    assert isinstance(message, EffortMessage)
    assert message.argument == argument


@pytest.mark.parametrize(
    ("argument", "expected"),
    [("high", "Reasoning effort: high"), ("[bold]", "Unknown reasoning effort")],
)
def test_cli_prints_the_reply(argument, expected):
    cli = _create_mock_cli()
    asyncio.run(EffortMessage(argument).execute(cli))
    assert expected in cli.console.file.getvalue()
    cli.input_manager.choose.assert_not_awaited()


def _create_mock_cli(chosen=None, non_interactive=False):
    cli = MagicMock(_non_interactive=non_interactive)
    cli.console = Console(file=io.StringIO(), width=200)
    cli.provder_manager.provider = _Provider(tuple(ReasoningEffort))
    cli.reasoning_effort_manager = ReasoningEffortManager()
    cli.input_manager.choose = AsyncMock(return_value=chosen)
    return cli


def test_no_argument_picks_from_every_level(settings_path):
    cli = _create_mock_cli(chosen="xhigh")
    asyncio.run(EffortMessage().execute(cli))
    call = cli.input_manager.choose.await_args
    assert [value for value, _ in call.args[1]] == [e.value for e in ReasoningEffort]
    assert call.kwargs["default"] == "medium"
    assert cli.reasoning_effort_manager.current is ReasoningEffort.XHIGH
    assert json.loads(settings_path.read_text()) == {"REASONING_EFFORT": "xhigh"}
    assert "✓ Reasoning effort: xhigh" in cli.console.file.getvalue()


def test_cancelling_the_picker_reports_the_level_without_saving(settings_path):
    cli = _create_mock_cli(chosen=None)
    asyncio.run(EffortMessage().execute(cli))
    cli.input_manager.choose.assert_awaited_once()
    output = cli.console.file.getvalue()
    assert "Reasoning effort: medium" in output
    assert "✓" not in output
    assert not settings_path.exists()


def test_a_one_shot_run_reports_instead_of_asking():
    cli = _create_mock_cli(chosen="max", non_interactive=True)
    asyncio.run(EffortMessage().execute(cli))
    cli.input_manager.choose.assert_not_awaited()
    assert "Reasoning effort: medium" in cli.console.file.getvalue()
