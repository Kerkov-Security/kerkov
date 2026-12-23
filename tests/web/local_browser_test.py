"""`/browser` in the web console: who gets the tools, Stop, and disconnecting."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")

from kerkov.agents.agent_tool import SpawnAgentTool
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.web.runtime.session import WebKerkovSession
from tests.core.browser.local_browser_test import _browser, _FakeClient
from tests.web.stop_transport_test import _consumer
from tests.web.workflow_commands_test import _RecordingProvider, _session


def _connectable(
    tmp_path: Path, provider: _RecordingProvider | None = None
) -> tuple[WebKerkovSession, _FakeClient]:
    session = _session(tmp_path, provider)
    client = _FakeClient()
    session.local_browser = _browser(tmp_path, client)
    return session, client


def _local(tools: list[Any]) -> list[str]:
    return [tool.name for tool in tools if tool.name.startswith("local_browser_")]


def _replies(session: WebKerkovSession) -> list[dict[str, Any]]:
    return [
        event["payload"]
        for event in session.bus.drain_nowait()
        if event["type"] == "local_browser.result"
    ]


@pytest.mark.asyncio
async def test_only_the_main_assistant_gets_the_tools(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    try:
        await session.handle_user_message("/browser local", message_id="m1")

        replies = _replies(session)
        assert [reply["title"] for reply in replies] == [
            "Connecting your browser",
            "Local browser connected",
        ]
        assert {reply["reply_to"] for reply in replies} == {"m1"}
        assert "read cookies" in replies[0]["detail"]
        assert len(_local(session.tools)) == 8
        assert _local(session._master_tools_snapshot) == []
        delegate = next(t for t in session.tools if isinstance(t, SpawnAgentTool))
        assert session.tools.index(delegate) > session.tools.index(
            next(t for t in session.tools if t.name == "local_browser_click")
        )

        await session.handle_user_message("/browser off", message_id="m2")
        assert _replies(session)[0]["title"] == "Local browser disconnected"
        assert _local(session.tools) == [] and not client.open
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_guidance_reaches_the_model_only_while_connected(tmp_path: Path) -> None:
    provider = _RecordingProvider()
    session, _ = _connectable(tmp_path, provider)
    guidance = session.local_browser.prompts

    def requested() -> str:
        return "\n".join(str(m.content) for m in provider.requests[-1])

    try:
        await session.handle_user_message("hello")
        assert "local_browser" not in requested()

        await session.handle_user_message("/browser local")
        await session.handle_user_message("hello")
        assert guidance({tool.name for tool in session.tools})[0] in requested()

        await session.handle_user_message("/browser off")
        await session.handle_user_message("hello")
        assert "local_browser" not in requested()
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_clearing_the_conversation_disconnects(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    try:
        await session.handle_user_message("/browser local")
        assert client.open
        await session.handle_user_message("/clear")
        assert not client.open and _local(session.tools) == []
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_closing_the_connection_stops_the_server(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    await session.handle_user_message("/browser local")

    await session.aclose()

    assert not client.open


@pytest.mark.asyncio
async def test_a_failed_disconnect_still_closes_everything_else(tmp_path: Path) -> None:
    session, _ = _connectable(tmp_path)
    session.local_browser = SimpleNamespace(
        cancel_inflight=lambda: 0,
        disconnect=AsyncMock(side_effect=OSError("stuck")),
    )
    session.browser.close = AsyncMock()

    with pytest.raises(OSError):
        await session.aclose()

    session.browser.close.assert_awaited()


@pytest.mark.asyncio
async def test_mcp_disabled_explains_itself(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    session.config = session.config.model_copy(update={"mcp_enabled": False})
    try:
        await session.handle_user_message("/browser local")
        (reply,) = _replies(session)
        assert reply["failed"] and "MCP_ENABLED=true" in reply["detail"]
        assert not client.open
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_stop_ends_the_wait_for_approval(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    client.blocked = asyncio.Event()
    interrupt = EventInterrupt()
    try:
        running = asyncio.create_task(
            session.handle_user_message("/browser local", interrupt=interrupt)
        )
        async with asyncio.timeout(5):
            while not client.calls:
                await asyncio.sleep(0)
            interrupt.interrupt_requested.set()
            await running
        assert _replies(session)[-1]["failed"]
        assert not client.open and _local(session.tools) == []
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "stoppable", "typed_command"),
    [
        ("/browser local edge", True, True),
        ("/browser status", False, True),
        ("/browser off", False, True),
        ("hello", True, False),
    ],
)
async def test_only_connecting_can_be_stopped(
    message: str, stoppable: bool, typed_command: bool
) -> None:
    consumer = _consumer(AsyncMock())
    await consumer.receive_json(
        {"type": "user.message", "message_id": "m1", "message": message}
    )
    await consumer._message_task

    accepted = consumer.bus.drain_nowait()[0]
    assert accepted["type"] == "user.message.accepted"
    assert accepted["payload"] == {
        "message_id": "m1",
        "stoppable": stoppable,
        "typed_command": typed_command,
    }
