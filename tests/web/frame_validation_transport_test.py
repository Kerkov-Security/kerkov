"""A malformed WebSocket frame is rejected, not fatal to the session."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.web.console.consumers import ConsoleConsumer
from kerkov.web.runtime.events import WebEventBus


def _consumer() -> ConsoleConsumer:
    consumer = ConsoleConsumer()
    consumer.bus = WebEventBus()
    consumer.session = SimpleNamespace()
    return consumer


@pytest.mark.asyncio
async def test_invalid_json_text_frame_emits_error_without_closing():
    consumer = _consumer()
    await consumer.receive(text_data="not json {{{")
    events = consumer.bus.drain_nowait()
    assert [event["type"] for event in events] == ["error"]
    assert "valid JSON" in events[0]["payload"]["detail"]


@pytest.mark.asyncio
async def test_empty_text_frame_emits_error_without_closing():
    consumer = _consumer()
    await consumer.receive(text_data="")
    events = consumer.bus.drain_nowait()
    assert [event["type"] for event in events] == ["error"]
    assert "valid JSON" in events[0]["payload"]["detail"]


@pytest.mark.asyncio
async def test_binary_frame_emits_error_without_closing():
    consumer = _consumer()
    await consumer.receive(bytes_data=b"\x00\x01\x02\x03")
    events = consumer.bus.drain_nowait()
    assert [event["type"] for event in events] == ["error"]
    assert "text JSON" in events[0]["payload"]["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type",
    [
        "bogus.unknown",
        "compliance.summary",
        "compliance.summary.cancel",
        [],
        {},
        None,
        1,
    ],
)
async def test_valid_json_frame_rejects_unsupported_events(event_type: object) -> None:
    consumer = _consumer()
    await consumer.receive(text_data=json.dumps({"type": event_type}))
    events = consumer.bus.drain_nowait()
    assert [event["type"] for event in events] == ["error"]
    assert "Unsupported event type" in events[0]["payload"]["detail"]
