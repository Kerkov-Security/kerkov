"""MCP requests for input in the web runtime: answering, stopping and secrecy."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.mcp.elicitation import (
    ElicitationRequest,
    elicitation_callback,
    parse_form_schema,
)
from kerkov.core.mcp.manager import McpManager
from kerkov.models.basic_models import LLMResponse, ToolCall
from kerkov.web.runtime.elicitation import WebElicitor
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from tests.web.web_runtime_test import _FakeProvider

try:
    # Module level: annotations are postponed, and the SDK resolves a tool's
    # `ctx: Context` against the module's globals.
    from mcp.server.mcpserver import Context
except ImportError:  # pragma: no cover - the MCP extra is absent
    Context = None

_SECRET = "hunter2-answer"
_FORM = {
    "type": "object",
    "properties": {
        "host": {"type": "string", "minLength": 3},
        "port": {"type": "integer", "maximum": 65535, "default": 443},
        "api_key": {"type": "string"},
        "checks": {
            "type": "array",
            "items": {"enum": ["tls", "a,b"]},
            "maxItems": 1,
        },
    },
    "required": ["host"],
}


def _request(
    mode: str = "form", url: str = "", schema: dict[str, Any] = _FORM
) -> ElicitationRequest:
    if mode == "url":
        return ElicitationRequest(server="demo", mode="url", message="Go", url=url)
    return ElicitationRequest(
        server="demo",
        mode="form",
        message="Which host?",
        fields=tuple(parse_form_schema(schema) or ()),
        schema=schema,
    )


async def _answer(
    properties: dict[str, Any], answers: dict[str, Any], required: tuple[str, ...] = ()
) -> tuple[Any, dict[str, str]]:
    """Submit one form: the content the server gets, or the problem per field."""
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    schema = {"type": "object", "properties": properties, "required": list(required)}
    task, payload = await _open(elicitor, bus, _request(schema=schema))
    elicitor.resolve(payload["elicitation_id"], "accept", answers)
    (event,) = bus.drain_nowait()
    if event["type"] == "elicitation.invalid":
        elicitor.close()
        await task
        return None, event["payload"]["errors"]
    return (await task).content, {}


async def _open(elicitor: WebElicitor, bus: WebEventBus, request: ElicitationRequest):
    task = asyncio.create_task(elicitor.elicit(request))
    await asyncio.sleep(0)
    (event,) = bus.drain_nowait()
    assert event["type"] == "elicitation.request"
    return task, event["payload"]


@pytest.mark.asyncio
async def test_a_bad_answer_is_refused_without_ending_the_request() -> None:
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    task, payload = await _open(elicitor, bus, _request())
    fields = {field["name"]: field for field in payload["fields"]}
    assert fields["api_key"]["secret"] and not fields["host"]["secret"]

    elicitor.resolve(
        payload["elicitation_id"],
        "accept",
        {"host": "ab", "port": "70000", "checks": ["tls", "a,b"]},
    )

    (invalid,) = bus.drain_nowait()
    assert invalid["type"] == "elicitation.invalid"
    assert set(invalid["payload"]["errors"]) == {"host", "port", "checks"}
    assert "70000" not in json.dumps(invalid)
    assert not task.done()

    elicitor.resolve(
        payload["elicitation_id"],
        "accept",
        {"host": "10.0.0.5", "api_key": _SECRET, "checks": ["a,b"]},
    )

    response = await task
    assert response.content == {
        "host": "10.0.0.5",
        "port": 443,
        "api_key": _SECRET,
        "checks": ["a,b"],
    }
    assert _SECRET not in json.dumps(bus.drain_nowait())


@pytest.mark.asyncio
@pytest.mark.parametrize("picked", ["1", "2"])
async def test_a_dropdown_sends_the_value_picked_not_its_position(picked: str) -> None:
    properties = {"slot": {"type": "string", "enum": ["2", "1"]}}

    assert await _answer(properties, {"slot": picked}) == ({"slot": picked}, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("unlisted", ["1", "Production"])
async def test_a_dropdown_refuses_positions_and_labels(unlisted: str) -> None:
    properties = {
        "env": {"type": "string", "oneOf": [{"const": "prod", "title": "Production"}]}
    }

    _, errors = await _answer(properties, {"env": unlisted})

    assert set(errors) == {"env"}


_CHECKS = {"type": "array", "items": {"enum": ["tls", "dns"]}}


@pytest.mark.asyncio
async def test_cleared_checkboxes_do_not_get_their_default_back() -> None:
    preset = {"checks": {**_CHECKS, "default": ["tls"]}}

    assert await _answer(preset, {"checks": []}) == ({"checks": []}, {})
    assert await _answer(preset, {}) == ({"checks": ["tls"]}, {})


@pytest.mark.asyncio
async def test_cleared_checkboxes_still_meet_min_items() -> None:
    at_least_one = {**_CHECKS, "minItems": 1}

    for field, required in (
        ({**at_least_one, "default": ["tls"]}, ()),
        (at_least_one, ("checks",)),
    ):
        _, errors = await _answer({"checks": field}, {"checks": []}, required)
        assert "minItems" in errors["checks"]

    # Optional with nothing preselected: the operator skipped it.
    assert await _answer({"checks": at_least_one}, {"checks": []}) == ({}, {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        {"type": "string", "default": "admin"},
        {"type": "integer", "default": 443},
        {"type": "boolean", "default": True},
        {"type": "string", "enum": ["a", "b"], "default": "a"},
    ],
)
async def test_other_cleared_answers_do_not_get_their_default_back(
    field: dict[str, Any],
) -> None:
    assert await _answer({"value": field}, {"value": ""}) == ({}, {})
    _, errors = await _answer({"value": field}, {"value": ""}, ("value",))
    assert set(errors) == {"value"}


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_declining_and_cancelling_send_no_content(action: str) -> None:
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    task, payload = await _open(elicitor, bus, _request())

    elicitor.resolve(payload["elicitation_id"], action, {"host": "10.0.0.5"})

    response = await task
    assert (response.action, response.content) == (action, None)


@pytest.mark.asyncio
async def test_only_web_pages_can_be_accepted() -> None:
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    task, payload = await _open(
        elicitor, bus, _request("url", "javascript:alert(document.cookie)")
    )
    assert payload["openable"] is False

    elicitor.resolve(payload["elicitation_id"], "accept")

    assert bus.drain_nowait()[0]["type"] == "elicitation.rejected"
    assert not task.done()
    elicitor.resolve(payload["elicitation_id"], "decline")
    assert (await task).action == "decline"


@pytest.mark.asyncio
async def test_closing_cancels_open_and_later_requests() -> None:
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    task, _ = await _open(elicitor, bus, _request())

    elicitor.close()

    assert (await task).action == "cancel"
    assert (await elicitor.elicit(_request())).action == "cancel"


@pytest.mark.asyncio
async def test_a_cancelled_call_withdraws_its_request() -> None:
    bus = WebEventBus()
    elicitor = WebElicitor(bus)
    task, payload = await _open(elicitor, bus, _request())

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    (event,) = bus.drain_nowait()
    assert event["type"] == "elicitation.cancelled"
    elicitor.resolve(payload["elicitation_id"], "accept", {"host": "10.0.0.5"})
    assert bus.drain_nowait()[0]["type"] == "elicitation.rejected"


def _server() -> Any:
    from mcp.server.mcpserver import MCPServer
    from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult

    server = MCPServer("demo")

    @server.tool()
    async def scan(ctx: Context) -> Any:
        """Asks which host to scan."""
        if ctx.input_responses:
            return ctx.input_responses["scope"].action
        form = ElicitRequestFormParams(message="Which host?", requestedSchema=_FORM)
        return InputRequiredResult(inputRequests={"scope": ElicitRequest(params=form)})

    return server


async def _session(tmp_path: Path) -> WebKerkovSession:
    from mcp import Client

    from tests.web.mcp_runtime_test import _config

    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"demo": {"command": "unused"}}}))
    server = _server()
    call = ToolCall(tool_name="mcp__demo__scan", parameters={}, call_id="1")
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path),
        provider=_FakeProvider(
            [
                LLMResponse(content="", model="fake-model", tool_calls=[call]),
                LLMResponse(content="done", model="fake-model"),
            ]
        ),
    )
    session.mcp = McpManager(
        path,
        credentials=CredentialManager(
            environment={}, persistent_store=MemorySecretStore()
        ),
        client_factory_provider=lambda resolved: lambda: Client(
            server, elicitation_callback=elicitation_callback(resolved.config.key)
        ),
        environment={},
    )
    await session.initialize()
    session.set_approval_mode("yolo")
    return session


async def _until_asked(session: WebKerkovSession, events: list) -> str:
    async with asyncio.timeout(10):
        while True:
            event = await session.bus.next_event()
            events.append(event)
            if event["type"] == "elicitation.request":
                return event["payload"]["elicitation_id"]


@pytest.mark.asyncio
async def test_an_answer_reaches_the_server_and_nothing_else(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    session = await _session(tmp_path)
    events: list = []
    try:
        turn = asyncio.create_task(session.handle_user_message("scan"))
        elicitation_id = await _until_asked(session, events)
        session.elicitations.resolve(
            elicitation_id, "accept", {"host": "10.0.0.5", "api_key": _SECRET}
        )
        async with asyncio.timeout(10):
            await turn
        events += session.bus.drain_nowait()

        history = [
            message.model_dump_json() for message in session.conversation_history
        ]
        assert any("accept" in line for line in history)
        transcripts = [
            path.read_text(encoding="utf-8")
            for path in (tmp_path / "engagements").rglob("*.jsonl")
        ]
        assert transcripts
        for text in (*history, *transcripts, json.dumps(events, default=str)):
            assert _SECRET not in text
        assert _SECRET not in caplog.text
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stop", "disconnect"])
async def test_stop_and_disconnect_leave_no_call_waiting(
    tmp_path: Path, ending: str
) -> None:
    session = await _session(tmp_path)
    interrupt = EventInterrupt()
    events: list = []
    try:
        turn = asyncio.create_task(
            session.handle_user_message("scan", interrupt=interrupt)
        )
        await _until_asked(session, events)
        if ending == "stop":
            # What the consumer's Stop does.
            interrupt.interrupt_requested.set()
            session.elicitations.cancel_all(reason="stopped")
        else:
            session.close()
        async with asyncio.timeout(10):
            await asyncio.gather(turn, return_exceptions=True)
        events += session.bus.drain_nowait()
        assert any(event["type"] == "elicitation.cancelled" for event in events)
    finally:
        await session.aclose()
