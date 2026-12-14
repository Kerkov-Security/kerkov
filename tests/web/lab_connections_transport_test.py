"""Check that only the current console can configure its managed lab forwards."""

from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core import lab_bridge, lab_connections
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import LabPowerError, Machine
from kerkov.core.lab_setup import Instance
from kerkov.web.runtime.session import WebKerkovSession
from tests.web import inventory_transport_test
from tests.web.inventory_transport_test import _until
from tests.web.lab_setup_transport_test import LAB, _open, _request, _save

runtime = inventory_transport_test.runtime
CID = "a" * 64
PRIVATE = LabNetwork(
    "isolated",
    "unknown",
    docker_host="unix:///var/run/docker.sock",
    container_ip=LAB.address,
    ports=(80, 443),
)


@asynccontextmanager
async def _managed(runtime, monkeypatch, *, network=PRIVATE, direct=False, vm=False):
    lab = Instance(LAB.token, host_only=vm)
    ident = lab.token if vm else CID

    @asynccontextmanager
    async def provision(entry, report):
        yield lab, ident

    monkeypatch.setattr(lab_bridge, "_windows_executable", lambda _: "docker")
    monkeypatch.setattr(lab_connections, "host_route", lambda *_: direct)
    async with _open(runtime, monkeypatch, vm=vm) as (socket, web, fields):
        power = web.lab_controls.power
        power.provision = provision
        power.discover = AsyncMock(return_value=[Machine(ident, lab.name, "running")])
        power.inspect_network = AsyncMock(return_value=network)
        power.container_network = AsyncMock(return_value=network)
        power.prepare_bridge = AsyncMock()
        power.managed_change = AsyncMock()
        result = await _request(socket, "setup", fields)
        [row] = await web.inventory._rows()
        assert result["address"] == lab.address == row.entry["value"]
        yield socket, web, {
            "context_id": fields["context_id"],
            "entry_id": row.id,
            "expected_updated_at": row.updated_at,
            "ids": [ident],
        }


async def _status(socket, selected):
    ctx = {"context_id": selected["context_id"]}
    [link] = (await _request(socket, "status", ctx, "status"))["links"]
    return link


@pytest.mark.asyncio
@pytest.mark.parametrize("vm", [False, True])
async def test_native_route_uses_the_inventory_address_without_a_helper(
    runtime, monkeypatch, vm
):
    network = LabNetwork("connected", host_only=True) if vm else PRIVATE
    async with _managed(runtime, monkeypatch, network=network, direct=True, vm=vm) as (
        socket,
        web,
        selected,
    ):
        link = await _status(socket, selected)
        bridge = link["bridge"]
        assert bridge["kind"] == "direct" and link["reachability"] == "configured"
        assert bridge["address"] == Instance(LAB.token, host_only=vm).address
        assert [p["port"] for p in bridge["ports"]] == list(network.ports)
        web.lab_controls.power.prepare_bridge.assert_not_awaited()
        if vm:
            assert not web.lab_controls.connections.prompts()
            await _request(socket, "connect", selected, "error")
            web.lab_controls.power.container_network.assert_not_awaited()
        else:
            [overlay] = web.lab_controls.connections.prompts()
            assert "concurrent connections" not in overlay
            assert (
                f"{LAB.address}:80 directly" in overlay and "127.0.0.1" not in overlay
            )


@pytest.mark.asyncio
async def test_docker_forwards_reach_the_current_turn_only(runtime, monkeypatch):
    async with _managed(runtime, monkeypatch) as (socket, web, selected):
        controls = web.lab_controls
        controls.power.prepare_bridge.assert_awaited_once()
        link = await _status(socket, selected)
        bridge = link["bridge"]
        assert bridge["kind"] == "loopback" and bridge["address"] == "127.0.0.1"
        assert link["reachability"] == "configured"
        assert [p["target"] for p in bridge["ports"]] == [80, 443]
        address = "127.0.0.1:" + str(bridge["ports"][0]["port"])
        web.provider_manager.set_provider(Mock())
        web._ensure_compactor = AsyncMock()
        web.engine.run_loop = AsyncMock()
        await web._run_engine_turn("Hello", EventInterrupt())
        [turn] = web.engine.run_loop.await_args.args
        [overlay] = turn.transient_prompts
        assert f"{LAB.address}:80 via {address}" in overlay
        assert f"{lab_bridge.MAX_CLIENTS} concurrent connections per lab" in overlay
        assert CID not in overlay and PRIVATE.docker_host not in overlay
        assert address not in str(turn.history)
        assert address not in await web.findings_ledger.serialize()
        await _request(socket, "connect", selected, port=9000)
        ports = (await _status(socket, selected))["bridge"]["ports"]
        assert ports[:2] == bridge["ports"] and ports[2]["target"] == 9000
        await _request(socket, "disconnect", selected)
        assert not controls.connections.prompts()
        assert (await _status(socket, selected))["bridge"]["kind"] == "disconnected"
        await _request(socket, "connect", selected)
        assert controls.connections.prompts()
        await _request(socket, "stop", selected)
        assert not controls.connections.prompts()
        await _request(socket, "start", selected)
        assert controls.connections.prompts()
    assert not controls.connections.prompts()


@pytest.mark.asyncio
async def test_no_ports_can_be_recovered_and_untrusted_requests_are_refused(
    runtime, monkeypatch
):
    no_ports = replace(PRIVATE, ports=())
    async with _managed(runtime, monkeypatch, network=no_ports) as (
        socket,
        web,
        selected,
    ):
        controls = web.lab_controls
        bridge = (await _status(socket, selected))["bridge"]
        assert bridge["kind"] == "disconnected" and "No TCP ports" in bridge["detail"]
        controls.power.container_network.reset_mock()
        for invalid in (None, True, -1, 0, 65536, "80", [], 5.5):
            await _request(socket, "connect", selected, "error", port=invalid)
        for extra in (
            {"address": "192.0.2.1"},
            {"context_id": "old"},
            {"expected_updated_at": "old"},
            {"ids": ["b" * 64]},
        ):
            await _request(socket, "connect", {**selected, **extra}, "error", port=80)
        other = await _save(socket, selected["context_id"], "vulhub", "192.0.2.1")
        await _request(socket, "connect", other, "error", ids=[CID], port=80)
        controls.power.container_network.assert_not_awaited()
        await _request(socket, "connect", selected, port=80)
        assert controls.connections.prompts()
        web.config = web.config.model_copy(update={"execution_enabled": False})
        await _request(socket, "connect", selected, "error", port=80)
        assert not controls.connections.prompts()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["discovery", "inspection", "timeout"])
async def test_inconclusive_status_preserves_the_same_local_ports(
    runtime: list[WebKerkovSession], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    async with _managed(runtime, monkeypatch) as (socket, web, selected):
        controls = web.lab_controls
        initial = (await _status(socket, selected))["bridge"]
        prompts = controls.connections.prompts()
        assert prompts and initial["kind"] == "loopback"
        if reason == "discovery":
            controls.power.discover.side_effect = LabPowerError("Discovery timed out")
        elif reason == "inspection":
            controls.power.inspect_network.return_value = LabNetwork()
        else:
            controls.power.inspect_network.side_effect = TimeoutError
        link = await _status(socket, selected)
        assert link["reachability"] == "unknown" and link["bridge"] is None
        assert controls.connections.prompts() == prompts
        controls.power.discover.side_effect = None
        controls.power.inspect_network.side_effect = None
        controls.power.inspect_network.return_value = PRIVATE
        assert (await _status(socket, selected))["bridge"] == initial
        controls.power.prepare_bridge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["context", "stop", "missing", "daemon", "address", "network"]
)
async def test_retire_local_ports_on_external_change_or_switch(
    runtime, monkeypatch, reason
):
    async with _managed(runtime, monkeypatch) as (socket, web, selected):
        controls = web.lab_controls
        assert controls.connections.prompts()
        if reason == "context":
            await socket.send_json_to(
                {
                    "type": "engagement.new",
                    "request_id": "new",
                    "context_id": web.engagements.context_id,
                }
            )
            await _until(socket, "engagement.started")
        else:
            if reason == "stop":
                controls.power.discover.return_value = [
                    Machine(CID, LAB.name, "stopped")
                ]
            elif reason == "missing":
                controls.power.discover.return_value = []
            elif reason == "network":
                controls.power.inspect_network.return_value = LabNetwork(
                    "disconnected", "unreachable"
                )
            else:
                controls.power.inspect_network.return_value = (
                    replace(PRIVATE, docker_host="unix:///other")
                    if reason == "daemon"
                    else replace(PRIVATE, container_ip="192.0.2.1")
                )
            link = await _status(socket, selected)
            assert link["reachability"] != "configured"
        assert not controls.connections.prompts()


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [False, True])
async def test_recheck_after_helper_pull_and_close_on_failed_registration(
    runtime, monkeypatch, conflict
):
    async with _open(runtime, monkeypatch) as (socket, web, fields):
        controls = web.lab_controls

        @asynccontextmanager
        async def provision(entry, report):
            yield LAB, CID

        controls.power.provision = provision
        controls.power.container_network = AsyncMock(
            side_effect=[
                PRIVATE,
                PRIVATE if conflict else replace(PRIVATE, docker_host="unix:///other"),
            ]
        )
        controls.power.prepare_bridge = AsyncMock()
        controls.power.discover = AsyncMock(
            return_value=[Machine(CID, LAB.name, "running")]
        )
        controls.power.inspect_network = AsyncMock(return_value=PRIVATE)
        monkeypatch.setattr(lab_connections, "host_route", lambda *_: False)
        monkeypatch.setattr(lab_bridge, "_windows_executable", lambda _: "docker")
        if conflict:
            await _save(socket, fields["context_id"], "manual", LAB.address)
            await _request(socket, "setup", fields, "error")
        else:
            result = await _request(socket, "setup", fields)
            link = await _status(socket, result)
            assert "changed" in link["bridge"]["detail"]
        controls.power.prepare_bridge.assert_awaited_once()
        assert not controls.connections.prompts()
