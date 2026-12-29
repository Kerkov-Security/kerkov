"""Live benchmark setup and reporting, without contacting a provider."""

import argparse
import asyncio
import runpy
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kerkov.core import config_manager
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import (
    DEEPSEEK_API_KEY,
    CredentialManager,
    MemorySecretStore,
)
from kerkov.models.basic_models import LLMResponse

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "prompt_cost"


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(SCRIPT))
    import live

    return live


def test_saved_key_is_resolved_before_the_home_changes(
    live: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    store = MemorySecretStore()
    store.set(DEEPSEEK_API_KEY.key, "saved-test-key")
    manager = CredentialManager(environment={}, persistent_store=store)
    config = ConfigManager(LLM_PROVIDER="deepseek", DEEPSEEK_API_KEY=None)
    args = argparse.Namespace(
        scenario=["command"],
        repeat=1,
        effort="medium",
        mcp_limit=0,
        save=tmp_path / "report.json",
    )

    async def scenario(name: str, home: Path, factory: Any, *_: Any) -> Any:
        assert Path.home() == home.parent != tmp_path
        assert factory().api_key == "saved-test-key"
        return live.LiveRun(scenario=name, completed=True)

    benchmark = runpy.run_path(str(SCRIPT / "__main__.py"))
    with (
        patch("kerkov.core.config_manager.load_config", return_value=config),
        patch("kerkov.core.credentials.get_credential_manager", return_value=manager),
        patch.object(live, "run_scenario", scenario),
        patch("httpx.AsyncClient.send", side_effect=AssertionError("network")),
    ):
        assert benchmark["_run_live"](args) == 0
    assert "saved-test-key" not in args.save.read_text("utf-8")


def test_unreported_usage_does_not_lower_the_average(live: Any) -> None:
    reported = live.LiveRun(
        scenario="command",
        completions=1,
        first_input=10,
        input=10,
        output=3,
        calls_reporting_cache=1,
        cached=0,
    ).as_dict()
    missing = live.LiveRun(
        scenario="command",
        completions=2,
        unknown_usage=1,
        input=10,
        output=3,
    ).as_dict()
    assert reported["cached"] == 0
    assert missing["input"] is missing["output"] is missing["cached"] is None
    table = live.render_live({"command": [reported, missing]})
    assert "| unknown | unknown | unknown | unknown |" in table


def test_a_live_turn_ends_the_way_a_front_end_ends_it(
    live: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import scripted_provider, tool_reply

    # The workbench replaces the process-wide configuration.
    monkeypatch.setattr(config_manager, "_config", None)
    provider = scripted_provider(
        [
            tool_reply("exec", command="uname -r", mode="one_shot"),
            LLMResponse(content="It runs 6.8.0-41-generic.", model="fixture"),
            tool_reply("end_turn", status="done"),
        ]
    )
    run = asyncio.run(
        live.run_scenario("command", tmp_path, lambda: provider, "medium")
    )

    assert "end_turn" in {tool["name"] for tool in provider.captured[0].tools}
    assert "TURN COMPLETION:" in provider.captured[0].instructions
    assert run.completed and run.calls == ["exec"]
    assert (run.completions, run.checks) == (3, 1)
