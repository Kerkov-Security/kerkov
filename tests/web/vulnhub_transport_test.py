"""Authenticated VulnHub metadata reads stay independent of the engagement."""

import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core.vulnhub import catalog
from tests.web.engagement_runtime_test import request, session
from tests.web.inventory_transport_test import _communicator, _until, runtime

PATH = "/entry/test,1/"


@pytest.mark.asyncio
async def test_search_and_cached_details_do_not_create_an_engagement(
    runtime, monkeypatch
):
    search = AsyncMock(
        return_value=catalog.Results([catalog.Listing(PATH, "Lab", "", "")], True)
    )
    details = AsyncMock(
        return_value=catalog.Machine(PATH, "Lab", "Linux", "OVA", "", [])
    )
    monkeypatch.setattr(catalog, "search", search)
    monkeypatch.setattr(catalog, "details", details)
    socket = _communicator()
    assert (await socket.connect())[0]
    try:
        await _until(socket, "session.ready")
        await socket.send_json_to(
            {"type": "vulnhub.search", "request_id": "s", "query": "lab", "page": 2}
        )
        result = await _until(socket, "vulnhub.results")
        assert result["request_id"] == "s" and result["has_next"]
        assert result["entries"][0]["path"] == PATH
        search.assert_awaited_once_with("lab", 2)
        for request_id in ("d1", "d2"):
            await socket.send_json_to(
                {"type": "vulnhub.details", "request_id": request_id, "path": PATH}
            )
            machine = await _until(socket, "vulnhub.machine")
            assert machine["request_id"] == request_id and machine["format"] == "OVA"
        details.assert_awaited_once_with(PATH)
        assert runtime[0].inventory.engagement_id is None
    finally:
        await socket.disconnect()


@pytest.mark.asyncio
async def test_invalid_and_failed_requests_do_not_echo_input(runtime, monkeypatch):
    fetch = AsyncMock(side_effect=RuntimeError("private search"))
    monkeypatch.setattr(catalog, "_fetch", fetch)
    socket = _communicator()
    assert (await socket.connect())[0]
    try:
        await _until(socket, "session.ready")
        for extra in [{"request_id": []}, {"url": PATH}, {"page": False}, {}]:
            await socket.send_json_to(
                {
                    "type": "vulnhub.search",
                    "request_id": "r",
                    "query": "private search",
                    **extra,
                }
            )
            error = await _until(socket, "vulnhub.error")
            assert "private search" not in str(error)
        fetch.assert_awaited_once()
    finally:
        await socket.disconnect()


@pytest.mark.asyncio
async def test_busy_catalog_leaves_socket_responsive_and_cancels_on_disconnect(
    runtime, monkeypatch
):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def block(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(catalog, "search", block)
    socket = _communicator()
    assert (await socket.connect())[0]
    try:
        await _until(socket, "session.ready")
        await socket.send_json_to({"type": "vulnhub.search", "request_id": "a"})
        await asyncio.wait_for(started.wait(), 2)
        await socket.send_json_to(
            {"type": "vulnhub.details", "request_id": "b", "path": PATH}
        )
        assert (await _until(socket, "vulnhub.error"))["request_id"] == "b"
        await socket.send_json_to({"type": "inventory.list", "request_id": "c"})
        assert (await _until(socket, "inventory.snapshot"))["request_id"] == "c"
    finally:
        await socket.disconnect()
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_registered_vm_survives_switch_and_resume(session):
    await session.initialize()
    resource = {
        "kind": "ip",
        "value": "192.0.2.1",
        "name": "Test Lab",
        "environment": "Lab",
        "tags": ["vulnhub", "vulnhub:123", "ctf:in-progress"],
        "notes": "Snapshot taken",
    }
    await session.inventory.handle(
        {
            "type": "inventory.save",
            "request_id": "lab",
            "context_id": session.inventory.context_id,
            "section": "targets",
            "resource": resource,
        }
    )
    ident = session.inventory.engagement_id
    assert ident
    await request(session, "new")
    assert session.inventory.engagement_id is None
    await request(session, "resume", engagement_id=ident)
    await session.inventory.handle({"type": "inventory.list", "request_id": "list"})
    snapshot = session.bus.drain_nowait()[-1]["payload"]
    assert snapshot["engagement_id"] == ident
    assert snapshot["entries"][0]["entry"] == resource
