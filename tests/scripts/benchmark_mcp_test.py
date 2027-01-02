"""Exercise the MCP replay without requiring a token vocabulary."""

import asyncio
import socket
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from kerkov.providers.anthrophic_provider import AnthropicProvider
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.gemini_provider import GeminiProvider
from kerkov.providers.ollama_provider import OllamaProvider
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from scripts.benchmark_mcp import benchmark
from scripts.mcp_replay import (
    ARCHIVE,
    PAPER,
    PEN,
    WORKLOADS,
    Catalog,
    agent_catalog,
    catalog,
    measure,
    replay,
    request,
    resolve,
)


@contextmanager
def _no_network() -> Iterator[None]:
    """Refuse connections, except the local pair a Windows event loop opens."""
    connect, socketpair = socket.socket.connect, socket.socketpair

    def local_pair(*args: Any, **kwargs: Any) -> tuple[socket.socket, socket.socket]:
        with patch("socket.socket.connect", connect):
            return socketpair(*args, **kwargs)

    with (
        patch("socket.socket.connect", side_effect=AssertionError("network")),
        patch("socket.socketpair", local_pair),
    ):
        yield


@pytest.fixture
def tools() -> Catalog:
    with _no_network():
        return asyncio.run(catalog({"shop_archive": 1, "shop": 2}))


def test_discovery_stays_within_the_caller_pool(tools: Catalog) -> None:
    assert [t.name for t in tools] == [PEN, PAPER, ARCHIVE]
    assert tools[-1].prompts_every_call
    assert not resolve(tools, "stock")
    assert not resolve(tools, "fountain pens")
    assert not resolve(tools, "mcp__shop__stock")
    assert not resolve(tools, "x" * 81)
    eligible = agent_catalog(tools, ["mcp__shop__*", ARCHIVE])
    assert eligible == tools[:2]
    assert resolve(eligible, "fountain pens") is tools[0]
    assert not resolve(eligible, ARCHIVE)
    assert agent_catalog(eligible, [PEN]) == (tools[0],)
    for strategy in ("server", "tool"):
        first, expanded, used, failed = replay(
            [], "Test", eligible, strategy, (PEN, ARCHIVE)
        )
        assert first.tools[0].name == "discover"
        assert "shop_archive" not in first.tools[0].get_generic_schema().description
        assert expanded.tools == used.tools == failed.tools
        assert expanded.tools[1:] == list(
            eligible if strategy == "server" else eligible[:1]
        )
        assert failed.failed and failed.results == 1 and failed.discoveries == 2


def test_cancel_clear_and_resume_never_replay_calls(tools: Catalog) -> None:
    run = replay([], "Test", tools, "tool", (PEN,))
    first = next(run)
    run.close()
    second, activated, completed = replay([], "Test", tools, "tool", (PEN,))
    assert (
        [t.name for t in second.tools] == [t.name for t in first.tools] == ["discover"]
    )
    assert tools[0] in activated.tools and tools[0] in completed.tools
    cleared = next(replay([], "Test", tools, "tool", ()))
    assert len(cleared.tools) == 1 and len(cleared.history) == 2

    resumed = replace(completed, tools=[])
    codex = CodexProvider("fixture", "https://example.invalid", None)
    payload, _ = request(codex, resumed)
    assert payload["tools"] == []
    assert [i["name"] for i in payload["input"] if i["type"] == "function_call"] == [
        "discover",
        PEN,
    ]
    with patch("anthropic.AsyncAnthropic"):
        anthropic = AnthropicProvider("fixture", "fixture")
    switched, _ = request(anthropic, resumed)
    assert switched["tools"] == []
    assert switched["messages"][-2]["content"][0]["name"] == PEN


def test_repeated_use_retains_the_expanded_prefix(tools: Catalog) -> None:
    frames = list(replay([], "Test", tools, "tool", WORKLOADS["repeat"]))
    codex = CodexProvider("fixture", "https://example.invalid", None)
    with patch("anthropic.AsyncAnthropic"):
        anthropic = AnthropicProvider("fixture", "fixture")
    for provider in (codex, anthropic):
        stats = measure(provider, frames, len)
        assert stats == measure(provider, frames, len)
        assert stats["completions"] == 10 and stats["discoveries"] == 1
        assert stats["first_result_after_completion"] == 2
        assert stats["stable_extensions"] == 8
        (change,) = stats["prelude_changes"]
        assert change["request"] == 2 and change["added"] == [PEN]
        assert change["byte_offset"] > 0
        assert stats["total_input_tokens"] == sum(stats["request_tokens"])
        assert request(provider, frames[1]) == request(provider, frames[1])
    data, _ = request(anthropic, frames[2])
    assert data["system"][0]["cache_control"]["type"] == "ephemeral"
    result, tail = data["messages"][-1]["content"]
    assert result["cache_control"]["type"] == "ephemeral"
    assert tail == {"type": "text", "text": "Group by shelf.\n\nStock checks: 1"}
    data, _ = request(codex, frames[-1])
    assert data["instructions"] == "Test"
    assert data["input"][-1]["role"] == "developer"


def test_index_and_selected_schemas_convert_to_other_providers(tools: Catalog) -> None:
    with patch("kerkov.providers.gemini_provider.genai.Client"):
        gemini = GeminiProvider("fixture", "fixture")
    ollama = OllamaProvider("https://example.invalid", "fixture")
    compat = OpenAICompatibleProvider("fixture", "https://example.invalid", "fixture")
    _, frame, _ = replay([], "Test", tools, "tool", (PEN,))
    for tool in frame.tools:
        schema = tool.get_generic_schema().parameters
        assert compat._convert_tool_schema(tool)["function"]["parameters"] == schema
        assert (
            ollama._convert_to_ollama_tool_schema(tool)["function"]["parameters"]
            == schema
        )
        assert (
            gemini._convert_to_gemini_tool_schema(tool).parameters_json_schema == schema
        )


def test_benchmark_keeps_an_offline_control_and_counts_extra_calls() -> None:
    with (
        _no_network(),
        patch(
            "kerkov.tools.base_tool.BaseTool.execute",
            side_effect=AssertionError("execution"),
        ),
        patch("kerkov.core.logging.logger_factory._PrivateSessionLogHandler.emit"),
    ):
        rows = benchmark(len)
    for provider in ("codex", "anthropic"):
        control = [row[provider] for row in rows if row["catalog"] == "none"]
        assert len(control) == 3 and control[0] == control[1] == control[2]
        assert control[0]["initial"]["tools"] == 16
        switch = {
            row["strategy"]: row[provider]
            for row in rows
            if row["caller"] == "web" and row["case"] == "switch"
        }
        assert switch["eager"]["completions"] == 4
        for strategy in ("server", "tool"):
            selected = switch[strategy]
            assert selected["completions"] == 6
            assert selected["discoveries"] == 2 and selected["tool_results"] == 3
            assert selected["prelude_changes"][-1]["added"][0] == ARCHIVE
