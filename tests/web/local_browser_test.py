"""`/browser` in the web console: who gets the tools, Stop, and disconnecting."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")

from kerkov.agents.agent_tool import SpawnAgentTool
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.web.runtime.session import WebKerkovSession
from tests.core.browser.local_browser_test import _browser, _FakeClient
from tests.web.engagement_runtime_test import saved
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


class _ToolRecordingProvider(_RecordingProvider):
    """Also records which local browser tools each request offered."""

    def __init__(self) -> None:
        super().__init__()
        self.offered: list[list[str]] = []

    async def complete(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        self.offered.append(_local(kwargs.get("tools") or []))
        return await super().complete(messages, *args, **kwargs)


async def _lose_server(client: _FakeClient) -> None:
    client.lost.set()
    async with asyncio.timeout(5):
        while client.open:
            await asyncio.sleep(0)
    client.lost.clear()


def _fail_shutdown(session: WebKerkovSession) -> None:
    """The server stops, but closing its connection still reports an error."""
    connection = session.local_browser._connection
    assert connection is not None
    close = connection.close

    async def failing() -> None:
        await close()
        raise OSError("stuck")

    connection.close = failing  # type: ignore[method-assign]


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
async def test_clear_finishes_when_the_browser_fails_to_shut_down(
    tmp_path: Path,
) -> None:
    session, _ = _connectable(tmp_path, _RecordingProvider())
    session.browser.close = AsyncMock()
    try:
        await session.handle_user_message("hello")
        await session.handle_user_message("/browser local")
        session.approval_strategy.clear_session_rules = Mock()
        session.token_tracker.total_tokens = 7
        assert session.conversation_history
        _fail_shutdown(session)
        session.bus.drain_nowait()

        await session.handle_user_message("/clear")

        events = session.bus.drain_nowait()
        types = [event["type"] for event in events]
        assert "error" not in types
        # The page empties the transcript on `session.cleared`.
        assert types.index("log.warning") > types.index("session.cleared")
        assert session.conversation_history == []
        assert session.token_tracker.total_tokens == 0
        assert session.engagement_store.engagement_id is None
        session.approval_strategy.clear_session_rules.assert_called_once()
        session.browser.close.assert_awaited()
        assert _local(session.tools) == []
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_resume_finishes_when_the_browser_fails_to_shut_down(
    tmp_path: Path,
) -> None:
    session, _ = _connectable(tmp_path, _RecordingProvider())
    try:
        await session.handle_user_message("hello")
        _, ident = saved(session)
        await session.handle_user_message("/browser local")
        _fail_shutdown(session)
        session.bus.drain_nowait()

        await session.handle_engagement_message(
            {
                "type": "engagement.resume",
                "request_id": "r1",
                "context_id": session.engagements.context_id,
                "engagement_id": ident,
            }
        )

        types = [event["type"] for event in session.bus.drain_nowait()]
        assert types.index("log.warning") > types.index("engagement.resumed")
        assert session.engagement_store.engagement_id == ident
        contents = [str(m.content) for m in session.conversation_history]
        assert "Inspect localhost" in contents and "hello" not in contents
        assert _local(session.tools) == []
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
async def test_stop_wins_over_an_approval_that_lands_with_it(tmp_path: Path) -> None:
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
            # The approval finishes before the next poll notices the stop.
            interrupt.interrupt_requested.set()
            client.blocked.set()
            await running
        replies = _replies(session)
        assert [reply["title"] for reply in replies] == [
            "Connecting your browser",
            "Local browser not connected",
        ]
        assert not session.local_browser.status().connected
        assert not client.open and _local(session.tools) == []
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_a_repeated_request_does_not_deny_the_connection(tmp_path: Path) -> None:
    session, client = _connectable(tmp_path)
    try:
        await session.handle_user_message("/browser local")
        session.bus.drain_nowait()

        await session.handle_user_message("/browser local")

        reply = _replies(session)[-1]
        assert reply["failed"] and reply["title"] == "Connection request failed"
        assert "already connected" in reply["detail"]
        assert session.local_browser.status().connected and client.open
        assert len(_local(session.tools)) == 8
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["rejected", "stopped"])
async def test_a_failed_reconnect_withdraws_the_lost_tools(
    tmp_path: Path, outcome: str
) -> None:
    provider = _ToolRecordingProvider()
    session, client = _connectable(tmp_path, provider)
    interrupt = EventInterrupt()
    try:
        await session.handle_user_message("/browser local")
        await session.handle_user_message("hello")
        assert len(provider.offered[-1]) == 8
        await _lose_server(client)
        client.calls.clear()
        if outcome == "rejected":
            client.answer, client.is_error = "User closed the connect page", True
        else:
            client.blocked = asyncio.Event()

        async with asyncio.timeout(5):
            retry = asyncio.create_task(
                session.handle_user_message("/browser local", interrupt=interrupt)
            )
            while not client.calls:
                await asyncio.sleep(0)
            if outcome == "stopped":
                interrupt.interrupt_requested.set()
            await retry

        assert _replies(session)[-1]["failed"]
        await session.handle_user_message("hello")
        assert provider.offered[-1] == [] and _local(session.tools) == []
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
