"""Exercise the fixture with a recording counter so CI needs no vocabulary download."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from kerkov.core.conversation_engine import CONFIRMED_CONNECTION_INSTRUCTIONS
from kerkov.core.session.continuation import CONTINUATION_PROMPTS, Continuation
from kerkov.core.turn_completion import END_TURN_TOOL_NAME
from kerkov.tools.tool_groups import TOOL_GROUPS
from kerkov.tools.tool_suite import EXECUTION_TOOLS, WRITE_TOOLS
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from scripts.benchmark_prompt import benchmark, fixed_fixture
from tests.web.web_runtime_test import _config, _FakeProvider

# About 6,000 tokens. Raise it only after reading the per-tool counts: every request
# pays for it.
PURPLE_CHARACTER_LIMIT = 26_700
SPECIALIST_TOOLS = {name for group in TOOL_GROUPS for name in group.tools}


def test_measures_assembled_instructions_and_codex_tools_once() -> None:
    inputs: list[str] = []

    def record(text: str) -> int:
        inputs.append(text)
        return len(inputs) - 1

    report = benchmark(record)
    assert (report["skills"], report["profiles"]) == (8, 7)
    fixtures = report["fixtures"]
    full = fixtures["purple"]
    assert len(full["tools"]) == 16 and "load_tools" in full["tools"]
    assert set(full["deferred"]) == SPECIALIST_TOOLS
    assert not full["unavailable"]
    assert full["fixed_tokens"] == full["system_tokens"] + full["tools_tokens"]
    system = inputs[full["system_tokens"]]
    guidance = CONFIRMED_CONNECTION_INSTRUCTIONS.strip()
    assert system.count(guidance) == 1
    assert inputs[full["sections"]["connections"]] == guidance
    completion = CONTINUATION_PROMPTS[Continuation.AUTO]
    assert system.count(completion) == 1
    assert inputs[full["sections"]["completion"]] == completion
    assert all(inputs[i] and inputs[i] in system for i in full["sections"].values())
    raw = inputs[full["tools_tokens"]]
    rows = json.loads(raw)
    assert raw == json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
    assert rows == [json.loads(inputs[i]) for i in full["tools"].values()]
    assert all(row["description"] and row["strict"] is False for row in rows)
    stripped = json.loads(inputs[full["without_descriptions_tokens"]])
    assert [row["name"] for row in stripped] == list(full["tools"])
    assert all("description" not in row for row in stripped)

    for mode in ("red", "blue"):
        assert inputs[fixtures[mode]["tools_tokens"]] == raw
        assert fixtures[mode]["deferred"] == full["deferred"]
        assert f"MODE: {mode.upper()}" in inputs[fixtures[mode]["system_tokens"]]
    gated = fixtures["no_execution_or_write"]
    assert set(gated["unavailable"]) == EXECUTION_TOOLS | WRITE_TOOLS
    assert "local exec " not in inputs[gated["sections"]["connections"]]
    assert fixtures["no_search"]["unavailable"] == ["web_search"]
    assert fixtures["no_kb"]["unavailable"] == ["ledger", "recall"]
    assert set(fixtures["analysis"]["tools"]) == {"read", "recall", "report"}
    for case in ("analysis", "no_kb"):
        assert inputs[fixtures[case]["sections"]["connections"]] == ""
        assert guidance not in inputs[fixtures[case]["system_tokens"]]
    assert not EXECUTION_TOOLS & set(gated["deferred"])
    assert fixtures["analysis"]["deferred"] == []
    assert END_TURN_TOOL_NAME in fixtures["analysis"]["unavailable"]
    assert "completion" not in fixtures["analysis"]["sections"]


def test_the_fixed_prompt_stays_within_its_budget() -> None:
    fixed = benchmark(len)["fixtures"]["purple"]["fixed_tokens"]
    assert fixed < PURPLE_CHARACTER_LIMIT


def test_the_fixture_registers_what_a_console_session_registers(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path, execution_enabled=True).model_copy(
        update={
            "write_tool_enabled": True,
            "search_provider": "searxng",
            "search_base_url": "http://search.invalid",
        }
    )
    session = WebKerkovSession(WebEventBus(), config=config, provider=_FakeProvider([]))
    try:
        registered = {tool.name for tool in session.tools}
    finally:
        session.close()

    full = benchmark(len)["fixtures"]["purple"]
    # The kernel adds `end_turn` to each turn; the session never registers it.
    assert {*full["tools"], *full["deferred"]} == registered | {END_TURN_TOOL_NAME}


def test_fixture_ignores_local_settings_and_host(tmp_path: Path) -> None:
    settings = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "KERKOV_LOGGING_DIR": str(tmp_path / "logs"),
        "EXECUTION_ENABLED": "false",
        "KB_ENABLED": "false",
        "WINDOWS_DEFAULT_SHELL": "pwsh",
        "SEARCH_API_KEY": "unrelated-value",
    }
    with (
        patch.dict(os.environ, settings),
        patch("socket.socket.connect", side_effect=AssertionError("network")),
        patch("shutil.which", side_effect=AssertionError("host probe")),
        patch("kerkov.core.config_manager._config", None),
        patch("kerkov.core.config_manager.dotenv_values") as load_env,
    ):
        tools, instructions = fixed_fixture("purple")
        load_env.assert_not_called()
        assert os.environ["WINDOWS_DEFAULT_SHELL"] == "pwsh"
        assert not list(tmp_path.iterdir())

    second_tools, second_instructions = fixed_fixture("purple")
    assert instructions == second_instructions
    assert [tool.get_generic_schema() for tool in tools] == [
        tool.get_generic_schema() for tool in second_tools
    ]
    assert "unrelated-value" not in instructions
    assert "cmd /c" in next(tool.description for tool in tools if tool.name == "exec")
