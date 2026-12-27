"""`/browser` in the CLI: parsing, connecting, and who receives the tools."""

import asyncio
import signal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from kerkov.cli.input_manager import InputManager
from kerkov.cli.input_parser import InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.browser_message import BrowserMessage
from kerkov.core.browser.local_browser import (
    LocalBrowser,
    LocalBrowserError,
    LocalBrowserStatus,
)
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
    assert "read cookies" in output
    assert output.index("Nothing to approve yet") < output.index(
        "click Allow within 3 minutes"
    )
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


@pytest.mark.parametrize(
    ("mcp_enabled", "command"),
    [
        (True, "/browser local"),
        (False, "/browser local"),
        (True, "/browser status extra"),
    ],
)
def test_a_one_shot_refusal_exits_nonzero(mcp_enabled: bool, command: str) -> None:
    browser = MagicMock(connect=AsyncMock())
    cli = _create_mock_cli(
        browser,
        config=SimpleNamespace(mcp_enabled=mcp_enabled),
        mode_manager=MagicMock(current_mode=SimpleNamespace(color="magenta")),
        tool_approval_helper=MagicMock(),
        _transient_system_prompts=[],
        _settle_agents_non_interactive=AsyncMock(),
    )

    status = asyncio.run(cli.run_non_interactive([command, "/help"]))

    assert status == 1
    assert "Slash Commands" in cli.console.export_text()
    browser.connect.assert_not_called()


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


def test_an_interrupt_just_before_approval_undoes_the_connection(
    tmp_path: Path,
) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(_browser(tmp_path, client))

    async def scenario() -> None:
        client.blocked = asyncio.Event()
        running = asyncio.create_task(
            BrowserMessage.parse("/browser local").execute(cli)
        )
        while not client.calls:
            await asyncio.sleep(0)
        # Both land inside one poll of the interrupt watcher.
        cli.input_manager.interrupt_requested.set()
        client.blocked.set()
        await running

    asyncio.run(scenario())
    output = cli.console.export_text()
    assert "Cancelled" in output and "Local browser connected" not in output
    assert not client.open and not cli.local_browser.connected
    assert _names(cli.tools) == ["browser"]
    assert not cli.input_manager.interrupt_requested.is_set()


@pytest.mark.parametrize("interrupted", [False, True])
def test_an_unsuccessful_reconnect_withdraws_a_failed_servers_tools(
    tmp_path: Path, interrupted: bool
) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(_browser(tmp_path, client))
    connect = BrowserMessage.parse("/browser local")

    async def scenario() -> None:
        await connect.execute(cli)
        assert "local_browser_click" in _names(cli.tools)
        client.lost.set()
        while cli.local_browser.connected:
            await asyncio.sleep(0)

        client.lost = asyncio.Event()
        client.is_error = not interrupted
        client.blocked = asyncio.Event() if interrupted else None
        client.calls.clear()
        running = asyncio.create_task(connect.execute(cli))
        while not client.calls:
            await asyncio.sleep(0)
        if interrupted:
            cli.input_manager.interrupt_requested.set()
        await running

        assert _names(cli.tools) == ["browser"] and not client.open
        await BrowserMessage.parse("/browser off").execute(cli)
        assert _names(cli.tools) == ["browser"]

    asyncio.run(scenario())
    output = cli.console.export_text()
    assert ("Cancelled" in output) == interrupted
    assert ("The browser did not connect" in output) != interrupted


def test_the_next_turn_withdraws_a_lost_servers_tools(tmp_path: Path) -> None:
    client = _FakeClient()
    kernel = MagicMock()
    kernel.build_loop_session.side_effect = RuntimeError("tools recorded")
    cli = _create_mock_cli(
        _browser(tmp_path, client),
        kernel=kernel,
        _ensure_compactor=AsyncMock(),
        conversation_history=[],
        _knowledge_base=None,
        _findings_ledger=None,
        compactor=None,
        _transient_system_prompts=[],
        labs=MagicMock(),
        _compaction_warning_shown=False,
    )
    cli.labs.connections.prompts.return_value = []

    async def offered() -> List[str]:
        with pytest.raises(RuntimeError, match="tools recorded"):
            await cli._run_turn(approval=MagicMock(), output=MagicMock())
        return _names(kernel.build_loop_session.call_args.kwargs["tools"])

    async def scenario() -> None:
        await BrowserMessage.parse("/browser local").execute(cli)
        assert "local_browser_click" in await offered()

        client.lost.set()
        while cli.local_browser.connected:
            await asyncio.sleep(0)
        assert await offered() == ["browser"]
        assert await offered() == ["browser"]

    asyncio.run(scenario())
    # Said once, not on every later turn.
    assert cli.console.export_text().count("tools were withdrawn") == 1


def test_connecting_again_keeps_the_existing_connection(tmp_path: Path) -> None:
    client = _FakeClient()
    cli = _create_mock_cli(_browser(tmp_path, client))
    connect = BrowserMessage.parse("/browser local")

    async def scenario() -> None:
        await connect.execute(cli)
        before = _names(cli.tools)
        await connect.execute(cli)
        assert client.open and _names(cli.tools) == before
        assert "local_browser_click" in before
        await cli.local_browser.disconnect()

    asyncio.run(scenario())
    assert "already connected" in cli.console.export_text()


def test_ctrl_c_stops_waiting_where_escape_is_not_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kerkov.cli.input_manager._POSIX_TTY_AVAILABLE", False)
    client = _FakeClient()
    with create_app_session(input=DummyInput(), output=DummyOutput()):
        manager = InputManager(MagicMock())
    cli = _create_mock_cli(_browser(tmp_path, client), input_manager=manager)

    async def scenario() -> None:
        client.blocked = asyncio.Event()
        running = asyncio.create_task(
            BrowserMessage.parse("/browser local").execute(cli)
        )
        while not client.calls:
            await asyncio.sleep(0)
        assert manager._watch_thread is None
        assert signal.getsignal(signal.SIGINT) == manager._handle_sigint
        signal.raise_signal(signal.SIGINT)
        await running

    asyncio.run(scenario())
    assert "Cancelled" in cli.console.export_text() and not client.open


@pytest.mark.parametrize("detail", ["off", "failed: server [exited]"])
def test_status_explains_a_failed_server(detail: str) -> None:
    status = LocalBrowserStatus(connected=False, detail=detail)
    cli = _create_mock_cli(MagicMock(status=MagicMock(return_value=status)))

    asyncio.run(BrowserMessage.parse("/browser status").execute(cli))

    output = cli.console.export_text()
    assert "The local browser is not connected" in output
    assert ("Server:" in output) == (detail != "off")
    assert detail == "off" or detail in output


def test_a_failed_disconnect_still_withdraws_the_tools(tmp_path: Path) -> None:
    cli = _create_mock_cli(_browser(tmp_path, _FakeClient()))

    async def scenario() -> None:
        await BrowserMessage.parse("/browser local").execute(cli)
        assert "local_browser_click" in _names(cli.tools)
        connection = cli.local_browser._connection
        assert connection is not None
        close = connection.close
        connection.close = AsyncMock(side_effect=OSError("close failed"))
        off = BrowserMessage.parse("/browser off")

        await cli._execute_user_message_safely(off)
        assert "Command failed (OSError)" in cli.console.export_text()
        assert _names(cli.tools) == ["browser"]

        await cli._execute_user_message_safely(off)
        assert "The local browser is not connected" in cli.console.export_text()
        assert _names(cli.tools) == ["browser"]
        await close()

    asyncio.run(scenario())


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
