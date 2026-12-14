"""Only an operator's current, catalog-backed setup may register a managed lab."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import ANY, AsyncMock, Mock

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core import lab_images, lab_power
from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import DesktopStopped, LabPowerError, Machine, MissingRuntime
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
CHECK = {"type": "vulhub.check", "request_id": "check", "path": CONTAINER.path}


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
@pytest.mark.parametrize(
    "failure, state, action",
    [
        (None, "ready", "without publishing host ports"),
        (DesktopStopped(), "stopped", "Opens Docker Desktop"),
        (MissingRuntime(), "missing", "Installs Docker Desktop with WinGet"),
        (LabPowerError("Check Docker permissions."), "unavailable", "permissions"),
    ],
)
async def test_container_check_only_reads_the_selected_manifest_and_local_version(
    runtime, monkeypatch, failure, state, action
):
    endpoint = "unix:///var/run/docker.sock"
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    image = AsyncMock()
    run = AsyncMock(return_value="private version", side_effect=failure)
    monkeypatch.setattr(lab_images, "docker_image", image)
    monkeypatch.setattr(LabRuntime, "_run", run)
    async with _open(runtime, monkeypatch) as (socket, web, _):
        await socket.send_json_to(CHECK)
        result = await _until(socket, "vulhub.compatibility")
        assert result == {
            "request_id": "check",
            "path": CONTAINER.path,
            "state": state,
            "detail": ANY,
        }
        assert action in result["detail"] and "private version" not in result["detail"]
        image.assert_awaited_once_with(CONTAINER)
        run.assert_awaited_once_with(
            "docker", "--host", endpoint, "version", "--format", "{{.Server.Version}}"
        )
        assert web.inventory.engagement_id is None


@pytest.mark.asyncio
async def test_container_check_rejects_unshown_paths_and_skips_disabled_execution(
    runtime, monkeypatch
):
    image, run = AsyncMock(), AsyncMock()
    monkeypatch.setattr(lab_images, "docker_image", image)
    monkeypatch.setattr(LabRuntime, "_run", run)
    async with _open(runtime, monkeypatch) as (socket, web, _):
        for extra in ({"path": []}, {"path": "unseen/path"}, {"image": "private"}):
            await socket.send_json_to({**CHECK, **extra})
            assert (await _until(socket, "vulhub.error"))["request_id"] == "check"
        web.config = web.config.model_copy(update={"execution_enabled": False})
        await socket.send_json_to(CHECK)
        assert (await _until(socket, "vulhub.compatibility"))["state"] == "disabled"
        image.assert_not_awaited()
        run.assert_not_awaited()


@pytest.mark.asyncio
async def test_container_check_allows_retry_and_setup_revalidates_the_manifest(
    runtime, monkeypatch
):
    fetch = AsyncMock(
        side_effect=[
            TimeoutError("private URL"),
            b"services: {demo: {image: 'vulhub/demo:1'}}",
            b"services: {demo: {build: 'private'}}",
            b"services: {demo: {build: 'private'}}",
        ]
    )
    run = AsyncMock(return_value="ok")
    monkeypatch.setattr(lab_images, "fetch_catalog", fetch)
    monkeypatch.setattr(LabRuntime, "_run", run)
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        await socket.send_json_to(CHECK)
        error = await _until(socket, "vulhub.error")
        assert error["request_id"] == "check" and "private" not in error["detail"]
        run.assert_not_awaited()
        await socket.send_json_to({**CHECK, "request_id": "retry"})
        assert (await _until(socket, "vulhub.compatibility"))["state"] == "ready"
        failed = await _request(socket, "setup", fields, "error")
        await socket.send_json_to({**CHECK, "request_id": "recheck"})
        result = await _until(socket, "vulhub.compatibility")
        assert result["state"] == "unsupported"
        assert (
            result["detail"] == failed["detail"] and "private" not in result["detail"]
        )
        assert fetch.await_count == 4 and run.await_count == 1
        assert not await web.knowledge_base.lab_bindings()


@pytest.mark.asyncio
async def test_container_checks_yield_to_new_selections_and_searches(
    runtime, monkeypatch
):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def wait_for_image(entry):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    monkeypatch.setattr(lab_images, "docker_image", wait_for_image)
    async with _open(runtime, monkeypatch) as (socket, _, _):
        await socket.send_json_to(CHECK)
        await asyncio.wait_for(started.wait(), 2)
        started.clear()
        await socket.send_json_to({**CHECK, "request_id": "new"})
        await asyncio.wait_for(cancelled.wait(), 2)
        await asyncio.wait_for(started.wait(), 2)
        cancelled.clear()
        containers.Catalog.search.return_value = containers.Results([], 1, 0, False)
        await socket.send_json_to({"type": "vulhub.search", "request_id": "next"})
        assert not (await _until(socket, "vulhub.results"))["entries"]
        await asyncio.wait_for(cancelled.wait(), 2)
        await socket.send_json_to(CHECK)
        assert (await _until(socket, "vulhub.error"))["request_id"] == "check"


@pytest.mark.asyncio
async def test_disconnect_reaps_pending_docker_version_probe(runtime, monkeypatch):
    started = asyncio.Event()

    async def communicate(_input=None):
        if not started.is_set():
            started.set()
            await asyncio.Future()
        return b"", b""

    process = Mock(communicate=AsyncMock(side_effect=communicate))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(lab_images, "docker_image", AsyncMock())
    monkeypatch.setattr(lab_power, "_windows_executable", lambda name: name)
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    async with _open(runtime, monkeypatch) as (socket, _, _):
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        await socket.send_json_to(CHECK)
        await asyncio.wait_for(started.wait(), 2)
    assert spawn.await_count == 1 and spawn.await_args.args[3] == "version"
    process.kill.assert_called_once_with()
    assert process.communicate.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("vm,saved", [(False, False), (True, False), (True, True)])
async def test_setup_saves_inventory_link_and_private_ownership_together(
    runtime, monkeypatch, vm, saved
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
        AsyncMock(
            return_value=[
                Machine(ident, "Local lab", "stopped" if saved else "running")
            ]
        ),
    )
    network = LabNetwork("isolated", "unreachable", "Internal network.", saved)
    inspect = AsyncMock(return_value=network)
    monkeypatch.setattr(LabRuntime, "inspect_network", inspect)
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
        inspect.assert_awaited_once_with(link["provider"], ident)
        assert link["state"] == ("saved" if saved else "running")
        assert link["network"] == "isolated" and link["reachability"] == "unreachable"
        assert link["network_detail"] == network.network_detail
        assert link["detail"] == (
            "VirtualBox · Private IP reserved by DHCP" if vm and not saved else ""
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
        for invalid in (False, 1, "true", None):
            await _request(socket, "remove", selected, "error", discard_saved=invalid)
        await _request(socket, "start", selected, "error", discard_saved=True)
        if not vm:
            await _request(socket, "remove", selected, "error", discard_saved=True)
        change.assert_not_awaited()
        await _request(
            socket, "remove", selected, **({"discard_saved": True} if saved else {})
        )
        options = (
            {"vm_removal": None, "save_removal": ANY, "discard_saved": saved}
            if vm
            else {}
        )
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
            "\n".join(
                [
                    f'UUID="{LAB.token}"',
                    'VMState="poweroff"',
                    f'CfgFile="{LAB.directory / (LAB.name + ".vbox")}"',
                    f'SnapFldr="{LAB.directory / "Snapshots"}"',
                    f'"SATA-0-0"="{disk}"',
                ]
            ),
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
    monkeypatch.setattr(
        LabRuntime, "inspect_network", AsyncMock(return_value=LabNetwork())
    )
    async with _open(runtime, monkeypatch) as (socket, _, fields):
        await _request(socket, "setup", fields)
        context = {"context_id": fields["context_id"]}
        [link] = (await _request(socket, "status", context, "status"))["links"]
        assert link["state"] == "stopped"
        assert link["reachability"] == "unreachable"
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
        assert response["canceled"] is True and "canceled" in response["detail"]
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
