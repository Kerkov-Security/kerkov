"""`/browser` in the CLI: parsing, connecting, and who receives the tools."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.browser_message import BrowserMessage
from kerkov.core.browser.local_browser import LocalBrowser, LocalBrowserError
from kerkov.core.browser.local_browser_command import (
    BrowserCommand,
    parse_browser_command,
)
from kerkov.core.browser.local_browser_profiles import EDGE, EXTENSION_URL
from kerkov.core.cancellable_task import EventInterrupt
from tests.core.browser.local_browser_test import _browser, _FakeClient


def _create_mock_cli(browser: LocalBrowser, **overrides: Any) -> KerkovCLI:
    builtin = SimpleNamespace(name="browser")
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.console = Console(record=True, width=300)
    cli.config = SimpleNamespace(mcp_enabled=True)
    cli.input_manager = EventInterrupt()
    cli.mcp = None
    cli.local_browser = browser
    cli.tools = [builtin]
    cli._master_tools = [builtin]
    cli._non_interactive = False
    for name, value in overrides.items():
        setattr(cli, name, value)
    return cli


def _names(tools: List[Any]) -> List[str]:
    return [tool.name for tool in tools]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("/browser", BrowserCommand("status")),
        ("/browser status", BrowserCommand("status")),
        ("/browser OFF", BrowserCommand("off")),
        ("/browser local", BrowserCommand("local")),
        ("/browser local Edge", BrowserCommand("local", EDGE)),
        (
            "/browser local chrome Profile 2",
            BrowserCommand("local", "chrome", "Profile 2"),
        ),
        ('/browser local "My CTF"', BrowserCommand("local", None, "My CTF")),
        ("/browser off now", BrowserCommand("invalid")),
        ("/browser open", BrowserCommand("invalid")),
    ],
)
def test_parses_every_form(line: str, expected: BrowserCommand) -> None:
    message = InputParser.parse_for_message_type(line)

    assert isinstance(message, BrowserMessage)
    assert message.command == expected == parse_browser_command(line)


def test_connecting_gives_the_tools_to_the_main_assistant_only(tmp_path: Path) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(_browser(tmp_path, client))

    async def scenario() -> None:
        await BrowserMessage.parse("/browser local").execute(cli)
        assert "local_browser_click" in _names(cli.tools)
        assert _names(cli._master_tools) == ["browser"]

        # An unrelated `/mcp connect` swaps the MCP tools and must keep these.
        cli.register_mcp_tools()
        assert _names(cli.tools).count("local_browser_click") == 1

        await BrowserMessage.parse("/browser off").execute(cli)
        assert _names(cli.tools) == ["browser"] and not client.open

    asyncio.run(scenario())
    output = cli.console.export_text()
    assert "click Allow within 3 minutes" in output and "read cookies" in output
    assert "[Library](https://ctf.example/)" in output
    assert "Your tabs stay open" in output


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"config": SimpleNamespace(mcp_enabled=False)}, "MCP_ENABLED=true"),
        # One-shot runs approve every call, so they must never reach a signed-in tab.
        ({"_non_interactive": True}, "interactive session"),
    ],
)
def test_refuses_to_connect_without_mcp_or_an_operator(overrides, expected) -> None:
    browser = MagicMock(connect=AsyncMock())
    cli = _create_mock_cli(browser, **overrides)

    asyncio.run(BrowserMessage.parse("/browser local").execute(cli))

    browser.connect.assert_not_called()
    assert expected in cli.console.export_text()


def test_a_failed_connection_explains_and_changes_no_tools() -> None:
    error = LocalBrowserError(f"Install it from {EXTENSION_URL}")
    browser = MagicMock(connect=AsyncMock(side_effect=error))
    cli = _create_mock_cli(browser)

    asyncio.run(BrowserMessage.parse("/browser local").execute(cli))

    assert EXTENSION_URL in cli.console.export_text()
    assert _names(cli.tools) == ["browser"]


def test_escape_stops_waiting_for_approval(tmp_path: Path) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(_browser(tmp_path, client))

    async def scenario() -> None:
        client.blocked = asyncio.Event()
        running = asyncio.create_task(
            BrowserMessage.parse("/browser local").execute(cli)
        )
        while not client.calls:
            await asyncio.sleep(0)
        cli.input_manager.interrupt_requested.set()
        await running

    asyncio.run(scenario())
    assert "Cancelled" in cli.console.export_text() and not client.open
    assert not cli.input_manager.interrupt_requested.is_set()


def test_switching_engagements_and_exiting_disconnect(tmp_path: Path) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(
        _browser(tmp_path, client),
        agent_attach=MagicMock(),
        agent_supervisor=MagicMock(
            discard_pending_reports=MagicMock(return_value=0),
        ),
        shutdown_agents=AsyncMock(),
        labs=SimpleNamespace(connections=SimpleNamespace(close=AsyncMock())),
        tools=[],
        _master_tools=[],
    )

    async def scenario() -> None:
        connect = BrowserMessage.parse("/browser local")
        await connect.execute(cli)
        await cli.settle_agents_for_conversation_switch()
        assert not client.open and cli.tools == []

        await connect.execute(cli)
        assert client.open
        await cli.shutdown_mcp()
        assert not client.open

    asyncio.run(scenario())
