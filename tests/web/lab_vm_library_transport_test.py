"""Exercise archive management and non-owning VM reuse on the console socket."""

import asyncio
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import Machine
from kerkov.web.runtime import lab_controls
from tests.web.inventory_transport_test import _until, runtime
from tests.web.lab_power_transport_test import _request
from tests.web.lab_setup_transport_test import LAB, VM, _open

USAGE = {"bytes": 123, "count": 1, "cached_bytes": 0}


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setattr(
        lab_controls.lab_cache, "cache_info", AsyncMock(return_value=USAGE)
    )
    monkeypatch.setattr(lab_controls.lab_cache, "clear_cache", AsyncMock())
    lookup = AsyncMock(return_value=[LAB])
    monkeypatch.setattr(lab_controls, "reusable_vms", lookup)
    monkeypatch.setattr(
        lab_controls.LabRuntime,
        "discover",
        AsyncMock(return_value=[Machine(LAB.token, LAB.name, "running")]),
    )
    return lookup


@pytest.mark.asyncio
async def test_vm_library_lookup_and_share_without_transferring_ownership(
    runtime, monkeypatch, library
):
    async with _open(runtime, monkeypatch, vm=True) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        selected = {**ctx, "path": VM.path}
        share = {**selected, "id": LAB.token}
        power = web.lab_controls.power
        change = AsyncMock()
        monkeypatch.setattr(power, "managed_change", change)
        monkeypatch.setattr(power, "prepare_start", AsyncMock())
        await _request(socket, "reuse", share, "error")
        await _request(socket, "vm_info", ctx, "error", path="unseen")
        library.assert_not_awaited()
        info = await _request(socket, "vm_info", selected, "vm_info")
        assert info["candidates"] == [
            {"address": LAB.address, "id": LAB.token, "state": "running"}
        ]
        library.assert_awaited_once_with(
            power, web.engagement_store.store_dir, "vulnhub:7"
        )
        assert web.engagement_store.engagement_id is None
        await _request(socket, "reuse", share, "error", address="192.0.2.11")
        await _request(socket, "reuse", {**share, "id": "other"}, "error")
        result = await _request(socket, "reuse", share)
        assert result["address"] == LAB.address and library.await_count == 2
        change.assert_not_awaited()
        power.prepare_start.assert_not_awaited()
        kb = web.knowledge_base
        assert not await kb.lab_installations()
        assert await kb.reused_vms() == {result["entry_id"]: LAB.token}
        assert await kb.lab_bindings() == {
            result["entry_id"]: ("virtualbox", [LAB.token])
        }
        [row] = await web.inventory._rows()
        assert LAB.token not in str(row.entry) and row.entry["value"] == LAB.address
        assert (
            "already set up"
            in (await _request(socket, "setup", fields, "error"))["detail"]
        )
        binding = {
            **ctx,
            "entry_id": row.id,
            "expected_updated_at": row.updated_at,
            "ids": [LAB.token],
        }
        await _request(socket, "remove", binding, "error")
        change.assert_not_awaited()
        await _request(socket, "start", binding)
        change.assert_awaited_once_with("virtualbox", LAB.token, LAB.token, "start")
        await _request(socket, "unlink", binding)
        assert not await kb.reused_vms() and not await kb.lab_bindings()


@pytest.mark.asyncio
async def test_saved_vm_reuse_preserves_power_state_and_removal_rights(
    runtime, monkeypatch, library
):
    async with _open(runtime, monkeypatch, vm=True) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        selected = {**ctx, "path": VM.path}
        power = web.lab_controls.power
        power.discover.return_value = [Machine(LAB.token, LAB.name, "stopped")]
        network = LabNetwork("isolated", "unreachable", "Internal network.", True)
        monkeypatch.setattr(power, "inspect_network", AsyncMock(return_value=network))
        monkeypatch.setattr(power, "managed_change", AsyncMock())
        info = await _request(socket, "vm_info", selected, "vm_info")
        assert info["candidates"] == [
            {"address": LAB.address, "id": LAB.token, "state": "saved"}
        ]
        await _request(socket, "reuse", selected, id=LAB.token)
        [link] = (await _request(socket, "status", ctx, "status"))["links"]
        assert link["state"] == "saved" and not link["managed"]
        assert link["network"] == "isolated" and link["reachability"] == "unreachable"
        [row] = await web.inventory._rows()
        await _request(
            socket,
            "remove",
            ctx,
            "error",
            entry_id=row.id,
            expected_updated_at=row.updated_at,
            ids=[LAB.token],
            discard_saved=True,
        )
        power.managed_change.assert_not_awaited()


@pytest.mark.asyncio
async def test_reuse_revalidates_selection_and_check_obeys_execution_setting(
    runtime, monkeypatch, library
):
    async with _open(runtime, monkeypatch, vm=True) as (socket, web, fields):
        selected = {"context_id": fields["context_id"], "path": VM.path}
        await _request(socket, "vm_info", selected, "vm_info")
        library.return_value = []
        await _request(socket, "reuse", selected, "error", id=LAB.token)
        assert library.await_count == 2 and web.engagement_store.engagement_id is None
        web.config = web.config.model_copy(update={"execution_enabled": False})
        result = await _request(socket, "vm_info", selected, "vm_info")
        assert not result["enabled"] and not result["candidates"]
        await _request(socket, "reuse", selected, "error", id=LAB.token)
        assert library.await_count == 2


@pytest.mark.asyncio
async def test_cache_clear_requires_confirmation_context_and_enabled_execution(
    runtime, monkeypatch, library
):
    clear = lab_controls.lab_cache.clear_cache
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        result = await _request(socket, "vm_info", ctx, "vm_info")
        assert result["bytes"] == 123 and result["count"] == 1
        assert result["path"] is None and not result["candidates"]
        library.assert_not_awaited()
        for extra in ({}, {"confirmed": 1}, {"confirmed": True, "path": "../labs"}):
            await _request(socket, "cache_clear", ctx, "error", **extra)
        await _request(
            socket, "cache_clear", {"context_id": "other"}, "error", confirmed=True
        )
        web.config = web.config.model_copy(update={"execution_enabled": False})
        await _request(socket, "cache_clear", ctx, "error", confirmed=True)
        clear.assert_not_awaited()
        web.config = web.config.model_copy(
            update={"execution_enabled": True, "kb_enabled": False}
        )
        await _request(socket, "cache_clear", ctx, confirmed=True)
        clear.assert_awaited_once_with()
        assert web.engagement_store.engagement_id is None


@pytest.mark.asyncio
async def test_vm_lookup_does_not_block_status_and_drains_on_disconnect(
    runtime, monkeypatch, library
):
    started, finished = asyncio.Event(), asyncio.Event()

    async def wait(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()

    library.side_effect = wait
    async with _open(runtime, monkeypatch, vm=True) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        await socket.send_json_to(
            {"type": "lab.vm_info", "request_id": "first", "path": VM.path, **ctx}
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        await socket.send_json_to({"type": "lab.status", "request_id": "status", **ctx})
        assert (await _until(socket, "lab.status"))["links"] == []
    assert finished.is_set()
