"""Only an operator's current, catalog-backed setup may register a managed lab."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import ANY, AsyncMock

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core.lab_power import LabPowerError, Machine
from kerkov.core.lab_setup import Instance, LabRuntime
from kerkov.core.vulhub import catalog as containers
from kerkov.core.vulnhub import catalog as vms
from tests.web import inventory_transport_test
from tests.web.inventory_transport_test import _communicator, _until
from tests.web.lab_power_transport_test import _request, _save

runtime = inventory_transport_test.runtime
LAB = Instance("12cf889a-fc22-4bc8-93a8-60b8533f1ff6")
VM = vms.Machine("/entry/demo,7/", "VM", "Linux", "OVA", "Enabled", [])
CONTAINER = containers.Lab("example/demo", "Container", "Demo", [], [])


@asynccontextmanager
async def _open(runtime, monkeypatch, vm=False):
    monkeypatch.setattr(vms, "details", AsyncMock(return_value=VM))
    monkeypatch.setattr(
        containers.Catalog,
        "search",
        AsyncMock(return_value=containers.Results([CONTAINER], 1, 1, False)),
    )
    socket = _communicator()
    assert (await socket.connect())[0]
    try:
        await _until(socket, "session.ready")
        web = runtime[0]
        web.config = web.config.model_copy(update={"execution_enabled": True})
        ctx = {"context_id": web.inventory.context_id}
        if vm:
            await socket.send_json_to(
                {"type": "vulnhub.details", "request_id": "select", "path": VM.path}
            )
            await _until(socket, "vulnhub.machine")
        else:
            await socket.send_json_to({"type": "vulhub.search", "request_id": "select"})
            await _until(socket, "vulhub.results")
        yield socket, web, {
            **ctx,
            "source": "vulnhub" if vm else "vulhub",
            "path": VM.path if vm else CONTAINER.path,
        }
    finally:
        await socket.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("vm", [False, True])
async def test_setup_saves_inventory_link_and_private_ownership_together(
    runtime, monkeypatch, vm
):
    ident = LAB.token if vm else "a" * 64
    calls = []

    @asynccontextmanager
    async def provision(self, entry, report):
        calls.append(entry)
        report("Starting…")
        yield LAB, ident

    monkeypatch.setattr(LabRuntime, "provision", provision)
    monkeypatch.setattr(
        LabRuntime,
        "discover",
        AsyncMock(return_value=[Machine(ident, "Local lab", "running")]),
    )
    change = AsyncMock()
    monkeypatch.setattr(LabRuntime, "managed_change", change)
    async with _open(runtime, monkeypatch, vm) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        result = await _request(socket, "setup", fields)
        assert result["address"] == LAB.address
        await socket.send_json_to({"type": "inventory.list", "request_id": "list"})
        snapshot = await _until(socket, "inventory.snapshot")
        [item] = snapshot["entries"]
        assert any(
            node["value"] == LAB.address
            and node["records"][0]["entry_id"] == item["id"]
            for node in snapshot["graph"]["nodes"]
        )
        assert item["id"] == result["entry_id"]
        assert item["entry"] == {
            "name": "VM" if vm else "Container",
            "environment": "Lab",
            "kind": "ip",
            "value": LAB.address,
            "tags": [
                fields["source"],
                "ctf:in-progress",
                "vulnhub:7" if vm else "vulhub:example/demo",
            ],
        }
        assert LAB.token not in await web.findings_ledger.serialize()
        [link] = (await _request(socket, "status", ctx, "status"))["links"]
        assert link["managed"] and link["ids"] == [ident]
        assert link["detail"] == (
            "VirtualBox · Private IP reserved by DHCP" if vm else ""
        )
        await _request(socket, "setup", fields, "error")
        assert calls == [VM if vm else CONTAINER]
        selected = {
            **ctx,
            "entry_id": item["id"],
            "expected_updated_at": item["updated_at"],
            "ids": [ident],
        }
        await _request(socket, "unlink", selected, "error")
        await _request(socket, "remove", selected, "error", expected_updated_at="stale")
        await _request(socket, "remove", selected, "error", ids=["b" * 64])
        change.assert_not_awaited()
        await _request(socket, "remove", selected)
        options = {"vm_removal": None, "save_removal": ANY} if vm else {}
        change.assert_awaited_once_with(
            link["provider"], ident, LAB.token, "remove", **options
        )
        assert not await web.knowledge_base.lab_installations()
        assert not await web.knowledge_base.lab_bindings()
        assert not await web.findings_ledger.list()


@pytest.mark.asyncio
async def test_vm_removal_can_resume_only_after_verified_unregistration(
    runtime, monkeypatch, tmp_path
):
    @asynccontextmanager
    async def provision(self, entry, report):
        yield LAB, LAB.token

    monkeypatch.setattr(LabRuntime, "provision", provision)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    LAB.directory.mkdir(parents=True)
    disk = LAB.directory / "lab.vdi"
    disk.write_bytes(b"disk")
    run = AsyncMock()
    monkeypatch.setattr(LabRuntime, "_run", run)
    async with _open(runtime, monkeypatch, vm=True) as (socket, web, fields):
        await _request(socket, "setup", fields)
        [row] = await web.findings_ledger.list()
        ctx = {"context_id": fields["context_id"]}
        selected = {
            **ctx,
            "entry_id": row.id,
            "expected_updated_at": row.updated_at,
            "ids": [LAB.token],
        }
        await _request(socket, "remove", selected, "error", vm_removal="forged")
        run.assert_not_awaited()
        run.side_effect = ["", "", ""]
        await _request(socket, "remove", selected, "error")
        [missing] = (await _request(socket, "status", ctx, "status"))["links"]
        assert not missing["removal_pending"] and disk.exists()
        run.side_effect = [
            f'"{LAB.name}" {{{LAB.token}}}',
            "Value: " + LAB.token,
            "",
            "",
            LabPowerError("interrupted"),
        ]
        failure = await _request(socket, "remove", selected, "error")
        assert "private network" in failure["detail"] and disk.exists()
        web.knowledge_base.close()
        run.side_effect = [LabPowerError("offline")]
        [offline] = (await _request(socket, "status", ctx, "status"))["links"]
        assert not offline["removal_pending"]
        run.side_effect = ["", ""]
        [link] = (await _request(socket, "status", ctx, "status"))["links"]
        assert link["removal_pending"] and "Retry removal" in link["detail"]
        assert (
            "lab.vdi" not in str(link)
            and "lab.vdi" not in await web.findings_ledger.serialize()
        )
        run.reset_mock()
        await _request(socket, "start", selected, "error")
        run.assert_not_awaited()
        run.side_effect = ["", "", ""]
        await _request(socket, "remove", selected)
        assert not disk.exists() and not await web.knowledge_base.lab_installations()
        assert not await web.findings_ledger.list()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [0, 1, 137, 143])
async def test_managed_container_reports_failed_exits_without_showing_logs(
    runtime, monkeypatch, code
):
    ident = "b" * 64

    @asynccontextmanager
    async def provision(self, entry, report):
        yield LAB, ident

    monkeypatch.setattr(LabRuntime, "provision", provision)
    monkeypatch.setattr(
        LabRuntime,
        "discover",
        AsyncMock(return_value=[Machine(ident, LAB.name, "stopped", code)]),
    )
    async with _open(runtime, monkeypatch) as (socket, _, fields):
        await _request(socket, "setup", fields)
        context = {"context_id": fields["context_id"]}
        [link] = (await _request(socket, "status", context, "status"))["links"]
        assert link["state"] == "stopped"
        if code in (0, 143):
            assert link["detail"] == ""
        else:
            assert (
                link["detail"]
                == f"Container exited with code {code}. Check its logs in Docker."
            )


@pytest.mark.asyncio
async def test_refuse_manual_removal_and_untrusted_setup_parameters(
    runtime, monkeypatch
):
    start = AsyncMock()
    change = AsyncMock()
    monkeypatch.setattr(LabRuntime, "provision", start)
    monkeypatch.setattr(LabRuntime, "managed_change", change)
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        for extra in (
            {"source": "unknown"},
            {"path": "elsewhere/test"},
            {"url": "https://example.invalid/"},
            {"path": []},
            {"context_id": "old"},
            {"ids": ["x"]},
            {"image": "custom"},
        ):
            await _request(socket, "setup", {**fields, **extra}, "error")
        assert web.inventory.engagement_id is None
        web.config = web.config.model_copy(update={"execution_enabled": False})
        await _request(socket, "setup", fields, "error")
        web.config = web.config.model_copy(
            update={"execution_enabled": True, "kb_enabled": False}
        )
        await _request(socket, "setup", fields, "error")
        start.assert_not_called()
        web.config = web.config.model_copy(update={"kb_enabled": True})
        item = await _save(socket, fields["context_id"], "vulhub", "192.0.2.1")
        await web.knowledge_base.set_lab_binding(
            item["entry_id"], item["expected_updated_at"], "docker", ["a" * 64]
        )
        await _request(socket, "remove", item, "error", ids=["a" * 64])
        change.assert_not_awaited()
        assert await web.knowledge_base.lab_bindings()


@pytest.mark.asyncio
async def test_setup_cancel_is_correlated_and_does_not_hold_the_session(
    runtime, monkeypatch
):
    started, cleaned = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def provision(self, entry, report):
        try:
            started.set()
            await asyncio.Event().wait()
            yield LAB, "a" * 64
        finally:
            cleaned.set()

    monkeypatch.setattr(LabRuntime, "provision", provision)
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        ctx = {"context_id": fields["context_id"]}
        await socket.send_json_to(
            {"type": "lab.setup", "request_id": "running", **fields}
        )
        await asyncio.wait_for(started.wait(), 2)
        await socket.send_json_to(
            {"type": "lab.cancel", "request_id": "different", **ctx}
        )
        await _request(socket, "setup", fields, "error")
        assert not cleaned.is_set()
        await socket.send_json_to(
            {"type": "lab.cancel", "request_id": "running", **ctx}
        )
        assert "cancel" in (await _until(socket, "lab.error"))["detail"]
        assert cleaned.is_set() and not web._lock.locked()
        assert not await web.findings_ledger.list()


@pytest.mark.asyncio
async def test_immediate_cancel_during_inventory_check_prevents_provisioning(
    runtime, monkeypatch
):
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        web._apply_system_prompt_if_needed()
        pending = asyncio.Event()
        monkeypatch.setattr(web.knowledge_base, "lab_installations", pending.wait)
        provision = AsyncMock()
        monkeypatch.setattr(LabRuntime, "provision", provision)
        request = {"type": "lab.setup", "request_id": "immediate", **fields}
        cancel = {
            "type": "lab.cancel",
            "request_id": "immediate",
            "context_id": fields["context_id"],
        }
        web.lab_controls.request(request, busy=False)
        web.lab_controls.request(cancel, busy=False)
        response = await _until(socket, "lab.error")
        assert response["request_id"] == "immediate"
        assert "canceled" in response["detail"]
        provision.assert_not_called()
        assert not web._lock.locked()


@pytest.mark.asyncio
async def test_disconnect_timeout_cannot_interrupt_setup_rollback(runtime, monkeypatch):
    started, rolling_back = asyncio.Event(), asyncio.Event()
    release, finished = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def provision(self, entry, report):
        try:
            started.set()
            await asyncio.Event().wait()
            yield LAB, "a" * 64
        finally:
            rolling_back.set()
            await release.wait()
            finished.set()

    monkeypatch.setattr(LabRuntime, "provision", provision)
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        await socket.send_json_to(
            {"type": "lab.setup", "request_id": "closing", **fields}
        )
        await asyncio.wait_for(started.wait(), 2)
        closing = asyncio.create_task(web.lab_controls.close())
        await asyncio.wait_for(rolling_back.wait(), 2)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        release.set()
        await web.lab_controls.close()
        assert finished.is_set() and not web._lock.locked()
        assert not await web.knowledge_base.lab_bindings()


@pytest.mark.asyncio
async def test_address_conflict_rolls_back_without_overwriting_inventory(
    runtime, monkeypatch
):
    rolled_back = []

    @asynccontextmanager
    async def provision(self, entry, report):
        try:
            yield LAB, "d" * 64
        except ValueError:
            rolled_back.append(True)
            raise

    monkeypatch.setattr(LabRuntime, "provision", provision)
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        saved = await _save(socket, fields["context_id"], "manual", LAB.address)
        await _request(socket, "setup", fields, "error")
        assert rolled_back and not await web.knowledge_base.lab_bindings()
        [row] = await web.findings_ledger.list()
        assert row.id == saved["entry_id"] and row.entry["tags"] == ["manual"]
