"""Expose only the current session's managed lab endpoints to the runner."""

from __future__ import annotations

from typing import Any

from kerkov.core.lab_bridge import MAX_CLIENTS, DockerBridge
from kerkov.core.lab_diagnostics import LabNetwork, host_route
from kerkov.core.lab_hostonly import host_subnet
from kerkov.core.lab_power import LabPowerError
from kerkov.core.lab_setup import Instance, LabRuntime


def _direct(address: str, ports: tuple[int, ...], network: str) -> dict[str, Any]:
    return {
        "kind": "direct",
        "address": address,
        "ports": [{"target": port, "port": port} for port in ports],
        "detail": f"Use the private IP over the {network}. Guest services may still be starting.",
    }


def vm_connection(token: str, network: LabNetwork) -> dict[str, Any] | None:
    if not network.host_only:
        return None
    subnet = host_subnet(token)
    if host_route(str(subnet[3]), str(subnet[1])):
        return _direct(str(subnet[3]), (), "VirtualBox host-only adapter")
    return None


def _direct_docker(lab: Instance, network: LabNetwork) -> bool:
    return network.reachability != "unreachable" and host_route(
        lab.address, lab.subnet + ".1"
    )


class LabConnections:
    """Own Docker listeners for one engagement on one CLI or web session."""

    def __init__(self) -> None:
        self._bridges: dict[str, DockerBridge] = {}
        self._direct_ports: dict[str, tuple[str, tuple[int, ...]]] = {}
        self._errors: dict[str, str] = {}

    def cancel(self) -> None:
        for bridge in self._bridges.values():
            bridge.cancel()

    async def close(self) -> None:
        self._errors.clear()
        await self.retain(set())

    async def retain(self, identifiers: set[str]) -> None:
        known = self._bridges.keys() | self._errors.keys() | self._direct_ports.keys()
        for ident in known - identifiers:
            await self.disconnect(ident)

    async def disconnect(self, ident: str) -> None:
        self._errors.pop(ident, None)
        self._direct_ports.pop(ident, None)
        if bridge := self._bridges.pop(ident, None):
            await bridge.close()

    async def automatic(self, power: LabRuntime, lab: Instance, ident: str) -> None:
        # A missing helper or an image without declared ports must not destroy
        # an otherwise working lab. The operator can retry from My Labs.
        try:
            await self.connect(power, lab, ident)
        except LabPowerError as exc:
            self._errors[ident] = str(exc)

    async def connect(
        self, power: LabRuntime, lab: Instance, ident: str, port: int | None = None
    ) -> None:
        network = await power.container_network(lab, ident)
        if _direct_docker(lab, network):
            await self.disconnect(ident)
            self._direct_ports[ident] = (lab.address, network.ports)
            return
        self._direct_ports.pop(ident, None)
        ports = (port,) if port is not None else network.ports
        if not ports:
            raise LabPowerError(
                "No TCP ports declared. Enter the service's TCP port to connect."
            )
        prefix = ["docker", "--host", network.docker_host]
        bridge = self._bridges.get(ident)
        if bridge and (bridge.prefix != prefix or bridge.address != lab.address):
            await self.disconnect(ident)
            bridge = None
        if not bridge:
            await power.prepare_bridge(prefix)
            # The daemon, network or running container can change during a pull.
            if await power.container_network(lab, ident) != network:
                raise LabPowerError("The container changed. Refresh My Labs and retry.")
            bridge = DockerBridge(prefix, ident, lab.address)
        try:
            await bridge.open(ports)
        except OSError:
            raise LabPowerError("Could not open a local port. Retry Connect.") from None
        self._bridges[ident] = bridge
        self._errors.pop(ident, None)

    async def describe(
        self, lab: Instance, ident: str, network: LabNetwork
    ) -> dict[str, Any]:
        bridge = self._bridges.get(ident)
        if bridge and (
            bridge.address != network.container_ip
            or bridge.prefix[-1] != network.docker_host
            or bridge.address != lab.address
        ):
            await self.disconnect(ident)
            bridge = None
        if bridge:
            return {
                "kind": "loopback",
                "address": "127.0.0.1",
                "ports": [
                    {"target": target, "port": local}
                    for target, local in bridge.ports.items()
                ],
                "detail": "Local TCP forwards are open for this session. Guest services may still be starting.",
            }
        if network.container_ip == lab.address and _direct_docker(lab, network):
            self._direct_ports[ident] = (lab.address, network.ports)
            return _direct(lab.address, network.ports, "internal Docker bridge")
        self._direct_ports.pop(ident, None)
        return {
            "kind": "disconnected",
            "address": "",
            "ports": [],
            "detail": self._errors.get(
                ident, "Choose Connect to open local TCP forwards for this session."
            ),
        }

    def prompts(self) -> list[str]:
        endpoints = [
            f"{address}:{port} directly"
            for address, ports in self._direct_ports.values()
            for port in ports
        ]
        endpoints.extend(
            f"{bridge.address}:{target} via 127.0.0.1:{local}"
            for bridge in self._bridges.values()
            for target, local in bridge.ports.items()
        )
        if not endpoints:
            return []
        forwarding = (
            f"Use the listed loopback forwards with at most {MAX_CLIENTS} concurrent "
            "connections per lab across all forwarded ports. Excess connections are closed. "
            if self._bridges
            else ""
        )
        return [
            "Proving Ground TCP endpoints on the Kerkov server for this session. "
            f"{forwarding}Service readiness is unverified. " + ", ".join(endpoints)
        ]
