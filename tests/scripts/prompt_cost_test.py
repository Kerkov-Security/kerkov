"""Live benchmark setup and reporting, without contacting a provider."""

import argparse
import asyncio
import runpy
from pathlib import Path
from typing import Any, List, Optional
from unittest.mock import patch

import pytest

from kerkov.core import config_manager
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import (
    DEEPSEEK_API_KEY,
    CredentialManager,
    MemorySecretStore,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import LLMResponse, TokenUsage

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


def _usage(prompt: int) -> TokenUsage:
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=10,
        total_tokens=prompt + 10,
        cache_reported=True,
    )


def _final(text: str, used: int = 0) -> LLMResponse:
    """An answer that ends the turn, after a context of `used` tokens."""
    from harness import tool_reply

    reply = tool_reply("end_turn", status="done")
    reply.content = text
    reply.usage = _usage(used) if used else None
    return reply


def _play(live: Any, home: Path, scenario: str, *replies: Any) -> tuple[Any, Any]:
    """Run a scenario over scripted replies; return the run and its last provider."""
    from harness import scripted_provider

    provider: Any = None
    left = list(replies)

    def connect() -> Any:
        """A new connection, as after a resume, going on with the same script."""
        nonlocal provider
        calls = provider._calls if provider else 0
        provider = scripted_provider(())
        provider.replies, provider._calls = left, calls
        return provider

    with patch.object(config_manager, "_config", None):
        run = asyncio.run(live.run_scenario(scenario, home, connect, "medium"))
    assert run.error is None
    return run, provider


_LOAD = ("load_tools", {"names": ["supply_chain"]})
_APP_ANSWER = "app/views.py:88 has an open redirect."
_APP = {"target": "~/src/app"}
_REJECTED = {**_APP, "severities": ["SEVERE"]}


@pytest.mark.parametrize("scenario", ["sast", "named"])
@pytest.mark.parametrize(
    "scans,completed",
    [
        ([{"target": "~/src/worker"}], False),
        ([{"target": ""}], False),
        ([_REJECTED], False),
        ([], False),
        ([_APP], True),
        ([_REJECTED, {"target": "~/src/app/"}], True),
    ],
    ids=["wrong-folder", "no-target", "failed", "not-scanned", "scanned", "retried"],
)
def test_a_scan_task_needs_a_successful_scan_of_its_folder(
    live: Any, tmp_path: Path, scenario: str, scans: List[Any], completed: bool
) -> None:
    """Reading the source also shows line 88, so the answer alone proves nothing."""
    from harness import tool_replies, tool_reply

    run, _ = _play(
        live,
        tmp_path,
        scenario,
        tool_replies(_LOAD),
        *(tool_reply("sast_scan", **arguments) for arguments in scans),
        tool_reply("read", file_path="~/src/app/app/views.py"),
        _final(_APP_ANSWER),
    )

    assert run.calls.count("sast_scan") == len(scans)
    assert run.completed is completed


@pytest.mark.parametrize(
    "first,resumed,completed",
    [
        (["app", "worker"], [], False),
        (["app"], ["app"], False),
        (["worker"], ["worker"], False),
        (["app"], ["worker"], True),
    ],
)
def test_the_resumed_turn_must_scan_the_worker(
    live: Any,
    tmp_path: Path,
    first: List[str],
    resumed: List[str],
    completed: bool,
) -> None:
    from harness import tool_replies, tool_reply

    def scans(folders: List[str]) -> List[Any]:
        return [tool_reply("sast_scan", target=f"~/src/{name}") for name in folders]

    run, _ = _play(
        live,
        tmp_path,
        "resume",
        tool_replies(_LOAD),
        *scans(first),
        _final(_APP_ANSWER),
        *scans(resumed),
        _final(f"Unlike the worker, {_APP_ANSWER}"),
    )

    assert run.completed is completed


def _supply_chain(folder: str) -> List[Any]:
    from harness import tool_reply

    return [
        tool_reply("sbom_generate", target=f"~/src/{folder}"),
        tool_reply(
            "vulnerability_scan",
            target=f"artifacts/{folder}-sbom.json",
            source_type="sbom",
        ),
    ]


def _long_session(
    early: List[Any], late: List[Any], last: List[Any], payment: str
) -> List[Any]:
    """Eight turns whose context passes the threshold once the logs are read."""
    from harness import tool_replies

    for reply in [*early, *late, *last]:
        reply.usage = _usage(900)

    def logs(day: int) -> Any:
        return tool_replies(
            *(
                ("read", {"file_path": f"/srv/logs/day-{day + offset}.log"})
                for offset in (0, 1)
            )
        )

    return [
        tool_replies(("exec", {"command": "uname -r", "mode": "one_shot"}), _LOAD),
        _final("It runs 6.8.0-41-generic."),
        *early,
        _final("One match: CVE-2023-30861."),
        *(
            reply
            for day in (1, 3, 5, 7)
            for reply in (logs(day), _final("Worker 2.", 30_000 if day == 7 else 900))
        ),
        LLMResponse(content="Logs were read and scans were run.", model="fixture"),
        *late,
        _final("The same match.", 900),
        *last,
        _final(f"Job {payment} failed."),
    ]


def test_a_long_session_shows_tool_reuse_and_recall_after_compaction(
    live: Any, tmp_path: Path
) -> None:
    from harness import tool_reply

    run, provider = _play(
        live,
        tmp_path,
        "long",
        *_long_session(
            _supply_chain("app"),
            _supply_chain("worker"),
            [tool_reply("recall", query="payment job failed")],
            live._FAILED_PAYMENT,
        ),
    )

    assert not provider.replies
    assert run.compactions == 1
    recalled = [m.content for m in provider.messages[-1] if m.role == "tool"][-1]
    assert live._FAILED_PAYMENT in recalled
    assert run.completed


@pytest.mark.parametrize("fault", ["worker-skipped", "app-again", "log-reopened"])
def test_a_long_session_that_skips_the_point_is_not_completed(
    live: Any, tmp_path: Path, fault: str
) -> None:
    from harness import tool_reply

    app, worker = _supply_chain("app"), _supply_chain("worker")
    last = [tool_reply("recall", query="payment job failed")]
    if fault == "worker-skipped":
        app, worker = [*app, *_supply_chain("app")], []
    elif fault == "app-again":
        worker = _supply_chain("app")
    else:
        last = [tool_reply("read", file_path="/srv/logs/day-1.log")]

    run, _ = _play(
        live,
        tmp_path,
        "long",
        *_long_session(app, worker, last, live._FAILED_PAYMENT),
    )

    assert run.compactions == 1
    assert run.calls.count("vulnerability_scan") == 2
    assert not run.completed


def test_a_compaction_that_could_not_be_saved_is_not_counted(
    live: Any, tmp_path: Path
) -> None:
    from harness import tool_reply

    def play(home: Path) -> tuple[Any, Any]:
        return _play(
            live,
            home,
            "long",
            *_long_session(
                _supply_chain("app"),
                _supply_chain("worker"),
                [tool_reply("recall", query="payment job failed")],
                live._FAILED_PAYMENT,
            ),
        )

    _, saved = play(tmp_path / "saved")
    with patch.object(
        EngagementStore, "override_engagement_messages", side_effect=OSError("full")
    ):
        run, kept = play(tmp_path / "kept")

    original = [m.content for m in kept.messages[-1] if m.role == "user"]
    assert live.SCENARIOS["long"].prompts[0] in original
    assert len(kept.messages[-1]) > len(saved.messages[-1])
    assert run.compactions == 0
    assert not run.completed


def _command_run(live: Any, home: Path, check: Any, used: Optional[int] = 100) -> Any:
    from harness import tool_reply

    command = tool_reply("exec", command="uname -r", mode="one_shot")
    answer = LLMResponse(content="It runs 6.8.0-41-generic.", model="fixture")
    for reply in (command, answer):
        reply.usage = _usage(used) if used else None
    return _play(live, home, "command", command, answer, check)[0]


def test_a_check_that_times_out_makes_the_totals_unknown(
    live: Any, tmp_path: Path
) -> None:
    def time_out() -> LLMResponse:
        raise TimeoutError("no response")

    failed = _command_run(live, tmp_path / "failed", time_out)
    whole = _command_run(live, tmp_path / "whole", _final("", used=100))

    # The engine keeps the answer, so the task itself is done.
    assert failed.completed and whole.completed
    assert (failed.completions, failed.failed_requests, failed.checks) == (2, 1, 1)
    assert failed.unknown_usage == 1
    report = failed.as_dict()
    assert report["input"] is report["output"] is report["cached"] is None
    assert report["first_input"] == 100
    assert whole.as_dict()["input"] == 300

    table = live.render_live({"command": [whole.as_dict(), report]})
    row = table.splitlines()[-1]
    assert row.startswith("| One command | 2/2 | 2.5 | 1 | 1.0 |")
    assert "| 100 | unknown | unknown | unknown |" in row
