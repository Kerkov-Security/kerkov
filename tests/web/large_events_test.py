"""Large compliance histories must leave the socket ready for inventory."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.web.console.consumers import ConsoleConsumer
from kerkov.web.runtime.events import build_event

DAPHNE_LIMIT = 1024 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "unit"),
    [
        (DAPHNE_LIMIT, "A"),
        (DAPHNE_LIMIT + 1, "A"),
        (1_079_244, '"\\'),
        (2_237_218, '👋\n"\\'),
    ],
)
async def test_large_snapshot_followed_by_inventory(size: int, unit: str) -> None:
    consumer = ConsoleConsumer()
    snapshot = build_event("compliance.snapshot", {"runs": [{"detail": ""}]})
    space = size - len(json.dumps(snapshot))
    copies, padding = divmod(space, len(json.dumps(unit)) - 2)
    snapshot["payload"]["runs"][0]["detail"] = unit * copies + "a" * padding
    encoded = json.dumps(snapshot)
    assert len(encoded.encode()) == size
    inventory = build_event("inventory.snapshot", {"request_id": "r1", "entries": []})
    consumer.bus = SimpleNamespace(
        next_event=AsyncMock(
            side_effect=[snapshot, inventory, asyncio.CancelledError()]
        )
    )
    frames = []

    async def send(message: dict) -> None:
        # Enforce the outgoing limit after Channels encodes each envelope.
        assert message["type"] == "websocket.send"
        text = message["text"]
        frame_size = len(text.encode())
        assert frame_size <= DAPHNE_LIMIT
        frames.append(text)

    consumer.base_send = send
    with pytest.raises(asyncio.CancelledError):
        await consumer._drain_events()

    assert frames.pop() == json.dumps(inventory)
    if size <= DAPHNE_LIMIT:
        assert frames == [encoded]
        return

    chunks = [json.loads(frame) for frame in frames]
    assert len(chunks) > 1
    assert all(chunk["type"] == "transport.chunk" for chunk in chunks)
    parts = [chunk["payload"] for chunk in chunks]
    assert len({part["id"] for part in parts}) == 1
    assert [part["index"] for part in parts] == list(range(len(parts)))
    assert all(part["count"] == len(parts) for part in parts)
    assert "".join(part["data"] for part in parts) == encoded
