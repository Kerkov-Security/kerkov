"""Exercise operator-only lab controls through an authenticated console socket."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, call, patch

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import DesktopStopped, LabPower, LabPowerError, Machine
from kerkov.core.lab_setup import LabRuntime
from tests.web.inventory_transport_test import _communicator, _until, runtime

CONTAINERS = ["a" * 64, "b" * 64]
VM = ["1d5f6eab-131e-403f-b178-a45afb126b7d"]


async def _save(socket, context_id: str, tag: str, address: str) -> dict:
    await socket.send_json_to(
        {
            "type": "inventory.save",
            "request_id": "save",
            "section": "targets",
            "context_id": context_id,
            "resource": {"kind": "ip", "value": address, "tags": [tag]},
        }
    )
    saved = await _until(socket, "inventory.saved")
    rows = (await _until(socket, "inventory.snapshot"))["entries"]
    row = next(row for row in rows if row["id"] == saved["entry_id"])
    return {
        "context_id": context_id,
        "entry_id": row["id"],
        "expected_updated_at": row["updated_at"],
    }


@asynccontextmanager
async def _lab(runtime, tag: str = "vulhub", *, enabled: bool = True):
    ids = VM if tag == "vulnhub" else CONTAINERS
    discover = AsyncMock(
        return_value=[
            Machine(ident, f"Lab {n}", "stopped") for n, ident in enumerate(ids)
        ]
    )
    change = AsyncMock(return_value=None)
    with (
        patch.object(LabPower, "discover", discover),
        patch.object(LabPower, "inspect_network", AsyncMock(return_value=LabNetwork())),
        patch.object(LabPower, "change", change),
        patch.object(LabRuntime, "prepare_start", AsyncMock()),
    ):
        socket = _communicator()
        assert (await socket.connect())[0]
        try:
            await _until(socket, "session.ready")
            web = runtime[0]
            web.config = web.config.model_copy(update={"execution_enabled": enabled})
            entry = await _save(socket, web.inventory.context_id, tag, "192.0.2.1")
            yield socket, entry, discover, change
        finally:
            await socket.disconnect()


async def _request(socket, operation, fields, expected="done", **extra) -> dict:
    await socket.send_json_to(
        {"type": f"lab.{operation}", "request_id": operation, **fields, **extra}
    )
    result = await _until(socket, f"lab.{expected}")
    assert result["request_id"] == operation
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tag,provider,ids",
    [("vulhub", "docker", CONTAINERS), ("vulnhub", "virtualbox", VM)],
)
async def test_link_control_and_unlink_local_lab(runtime, tag, provider, ids):
    async with _lab(runtime, tag) as (socket, entry, discover, change):
        context = {"context_id": entry["context_id"]}
        options = await _request(socket, "options", entry, "options")
        assert options["provider"] == provider
        assert [machine["id"] for machine in options["machines"]] == ids
        discover.assert_awaited_with(provider)
        await _request(socket, "link", entry, ids=ids)
        status = await _request(socket, "status", context, "status")
        assert status["enabled"] and status["context_id"] == entry["context_id"]
        [link] = status["links"]
        assert link["entry_id"] == entry["entry_id"]
        assert link["ids"] == ids and link["state"] == "stopped"
        assert link["provider"] == provider
        assert link["network"] == "unknown"
        assert link["reachability"] == "unreachable"
        inspection = runtime[0].lab_controls.power.inspect_network
        if len(ids) > 1:
            inspection.assert_not_awaited()
        else:
            inspection.assert_awaited_once_with(provider, ids[0])
        assert ids[0] not in await runtime[0].findings_ledger.serialize()
        change.assert_not_awaited()
        await _request(socket, "start", entry, ids=ids)
        await _request(socket, "stop", entry, ids=ids)
        await _request(socket, "unlink", entry, ids=ids)
        assert not (await _request(socket, "status", context, "status"))["links"]
        await _request(socket, "start", entry, "error", ids=ids)
        assert change.await_args_list == [
            call(provider, ids, "start"),
            call(provider, ids, "stop"),
        ]


@pytest.mark.asyncio
async def test_only_an_explicit_valid_start_recovers_a_stopped_runtime(runtime):
    async with _lab(runtime) as (socket, entry, discover, change):
        context = {"context_id": entry["context_id"]}
        await _request(socket, "link", entry, ids=CONTAINERS)
        discover.side_effect = DesktopStopped("Docker Desktop is stopped.")
        [link] = (await _request(socket, "status", context, "status"))["links"]
        assert link["state"] == "unavailable" and link["recoverable"]
        await _request(socket, "start", entry, "error", ids=["c" * 64])
        await _request(socket, "stop", entry, ids=CONTAINERS)
        LabRuntime.prepare_start.assert_not_awaited()
        await _request(socket, "start", entry, ids=CONTAINERS)
        LabRuntime.prepare_start.assert_awaited_once()
        assert LabRuntime.prepare_start.await_args.args[0] == "docker"
        change.assert_awaited_with("docker", CONTAINERS, "start")


@pytest.mark.asyncio
async def test_cancel_during_start_or_unlink_during_install_never_starts_a_machine(
    runtime,
):
    async with _lab(runtime) as (socket, entry, _, change):
        await _request(socket, "link", entry, ids=CONTAINERS)

        async def wait_for_windows(provider, report):
            report("Opening Docker Desktop…")
            await asyncio.Event().wait()

        LabRuntime.prepare_start.side_effect = wait_for_windows
        await socket.send_json_to(
            {"type": "lab.start", "request_id": "pending", "ids": CONTAINERS, **entry}
        )
        assert (await _until(socket, "lab.progress"))["request_id"] == "pending"
        await socket.send_json_to(
            {
                "type": "lab.cancel",
                "request_id": "pending",
                "context_id": entry["context_id"],
            }
        )
        assert "canceled" in (await _until(socket, "lab.error"))["detail"]
        assert not runtime[0]._lock.locked()

        async def unlink(provider, report):
            await runtime[0].knowledge_base.set_lab_binding(
                entry["entry_id"], entry["expected_updated_at"], provider, []
            )

        LabRuntime.prepare_start.side_effect = unlink
        error = await _request(socket, "start", entry, "error", ids=CONTAINERS)
        assert "changed" in error["detail"]
        change.assert_not_awaited()


@pytest.mark.asyncio
async def test_unlisted_machines_stale_entries_and_partial_links_are_rejected(runtime):
    async with _lab(runtime) as (socket, entry, _, change):
        await _request(socket, "options", entry, "options")
        await _request(socket, "link", entry, "error", ids=["c" * 64])
        await _request(socket, "link", entry, ids=CONTAINERS)
        for fields in (
            {"ids": CONTAINERS[:1]},
            {"ids": ["c" * 64]},
            {"entry_id": True},
            {"expected_updated_at": "stale"},
            {"provider": "virtualbox"},
        ):
            await _request(
                socket, "start", {**entry, "ids": CONTAINERS}, "error", **fields
            )
        change.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_link_survives_resume_but_old_controls_expire(runtime):
    async with _lab(runtime) as (socket, entry, _, change):
        await _request(socket, "options", entry, "options")
        await _request(socket, "link", entry, ids=CONTAINERS)
        web = runtime[0]
        ident = web.inventory.engagement_id
        for action, reply, extra in [
            ("new", "started", {}),
            ("resume", "resumed", {"engagement_id": ident}),
        ]:
            await socket.send_json_to(
                {
                    "type": f"engagement.{action}",
                    "request_id": action,
                    "context_id": web.engagements.context_id,
                    **extra,
                }
            )
            await _until(socket, f"engagement.{reply}")
        await _request(socket, "stop", entry, "error", ids=CONTAINERS)
        change.assert_not_awaited()
        context = {"context_id": web.inventory.context_id}
        [link] = (await _request(socket, "status", context, "status"))["links"]
        assert link["ids"] == CONTAINERS


@pytest.mark.asyncio
async def test_execution_disabled_never_probes_or_runs_local_programs(runtime):
    async with _lab(runtime, enabled=False) as (socket, entry, discover, change):
        context = {"context_id": entry["context_id"]}
        assert not (await _request(socket, "status", context, "status"))["enabled"]
        await _request(socket, "options", entry, "error")
        await _request(socket, "start", entry, "error", ids=CONTAINERS)
        discover.assert_not_awaited()
        runtime[0].lab_controls.power.inspect_network.assert_not_awaited()
        change.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_dependency_is_actionable_and_private_errors_are_hidden(runtime):
    async with _lab(runtime) as (socket, entry, discover, _):
        discover.side_effect = LabPowerError("Install Docker Desktop.")
        error = await _request(socket, "options", entry, "error")
        assert "Docker Desktop" in error["detail"]
        discover.side_effect = RuntimeError("private diagnostic")
        error = await _request(socket, "options", entry, "error")
        assert "private diagnostic" not in str(error)


@pytest.mark.asyncio
async def test_missing_virtualbox_leaves_docker_status_available(runtime):
    async with _lab(runtime) as (socket, entry, discover, change):
        context = {"context_id": entry["context_id"]}
        await _request(socket, "link", entry, ids=CONTAINERS)
        vm = await _save(socket, entry["context_id"], "vulnhub", "192.0.2.2")
        discover.return_value = [Machine(VM[0], "Guest", "running")]
        await _request(socket, "link", vm, ids=VM)

        async def read(provider):
            if provider == "virtualbox":
                raise LabPowerError("Check VBoxManage.")
            return [
                Machine(CONTAINERS[0], "Web", "running"),
                Machine(CONTAINERS[1], "Cache", "stopped"),
            ]

        discover.side_effect = read
        status = await _request(socket, "status", context, "status")
        links = {link["provider"]: link for link in status["links"]}
        assert links["virtualbox"]["state"] == "unavailable"
        assert "VBoxManage" in links["virtualbox"]["detail"]
        assert links["docker"]["state"] == "mixed"
        assert links["docker"]["names"] == ["Web", "Cache"]
        assert links["docker"]["reachability"] == "unknown"
        runtime[0].lab_controls.power.inspect_network.assert_not_awaited()
        change.assert_not_awaited()


@pytest.mark.asyncio
async def test_status_refresh_drops_old_network_evidence_and_deduplicates(runtime):
    async with _lab(runtime) as (socket, entry, discover, change):
        context = {"context_id": entry["context_id"]}
        ident = CONTAINERS[0]
        discover.return_value = [Machine(ident, "Guest", "running")]
        await _request(socket, "link", entry, ids=[ident])
        other = await _save(socket, entry["context_id"], "vulhub", "192.0.2.2")
        await _request(socket, "link", other, ids=[ident])
        inspection = runtime[0].lab_controls.power.inspect_network
        inspection.side_effect = [
            LabNetwork("isolated", "unreachable", "No published ports."),
            LabNetwork(),
        ]
        first = await _request(socket, "status", context, "status")
        inspection.assert_awaited_once_with("docker", ident)
        assert len(first["links"]) == 2
        for link in first["links"]:
            assert link["state"] == "running"
            assert link["network"] == "isolated"
            assert link["reachability"] == "unreachable"
            assert link["network_detail"] == "No published ports."
        second = await _request(socket, "status", context, "status")
        for link in second["links"]:
            assert link["state"] == "running"
            assert link["network"] == link["reachability"] == "unknown"
            assert "published" not in link["network_detail"]
        change.assert_not_awaited()


@pytest.mark.asyncio
async def test_disconnect_cancels_discovery_without_blocking_the_socket(runtime):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def wait(provider):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async with _lab(runtime) as (socket, entry, discover, _):
        discover.side_effect = wait
        await socket.send_json_to({"type": "lab.options", "request_id": "a", **entry})
        await asyncio.wait_for(started.wait(), 2)
        await _request(socket, "options", entry, "error")
        discover.assert_awaited_once()
        await socket.send_json_to({"type": "inventory.list", "request_id": "inventory"})
        assert (await _until(socket, "inventory.snapshot"))["request_id"] == "inventory"
    assert cancelled.is_set()
