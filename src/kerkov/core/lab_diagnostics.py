"""Classify local network settings without testing a lab's services."""

from __future__ import annotations

import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import IPv4Address
from typing import Literal

MAX_PORTS = 16


def host_route(address: str, gateway: str) -> bool:
    """Check the OS source address for the lab route without sending any packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((address, 9))
            return str(route.getsockname()[0]) == gateway
    except OSError:
        return False


@dataclass(frozen=True)
class LabNetwork:
    network: Literal["isolated", "connected", "disconnected", "unknown"] = "unknown"
    reachability: Literal["unreachable", "unknown"] = "unknown"
    network_detail: str = "Local network settings could not be confirmed."
    saved: bool = False
    host_only: bool = False
    docker_host: str = ""
    container_ip: str = ""
    ports: tuple[int, ...] = ()


def virtualbox_network(ident: str, output: str) -> LabNetwork:
    """Use only adapter modes, cable state and the saved-state flag for this VM."""
    fields = {}
    for line in output.splitlines():
        key, _, value = line.partition("=")
        if not re.fullmatch(r"UUID|VMState|(?:nic|cableconnected)[0-9]+", key):
            continue
        if key in fields or not re.fullmatch(r'"[a-zA-Z0-9_-]+"', value):
            return LabNetwork()
        fields[key] = value[1:-1]
    if fields.get("UUID", "").lower() != ident.lower():
        return LabNetwork()
    saved = fields.get("VMState") == "saved"
    adapters = {key[3:]: mode for key, mode in fields.items() if key.startswith("nic")}
    if "1" not in adapters or "VMState" not in fields:
        return LabNetwork(saved=saved)
    attached = set()
    for number, mode in adapters.items():
        if mode in ("none", "null"):
            continue
        cable = fields.get("cableconnected" + number)
        if cable not in ("on", "off"):
            return LabNetwork(saved=saved)
        if cable == "on":
            attached.add(mode)
    if not attached:
        return LabNetwork(
            "disconnected", "unreachable", "No VirtualBox adapter is connected.", saved
        )
    if attached == {"intnet"}:
        return LabNetwork(
            "isolated",
            "unreachable",
            "Only VirtualBox internal networking is connected. The host has no direct access.",
            saved,
        )
    if attached == {"hostonly"}:
        return LabNetwork(
            "connected",
            "unknown",
            "VirtualBox uses host-only networking. Guest services may still be starting.",
            saved,
            host_only=True,
        )
    if attached & {"bridged", "hostonlynet", "nat", "natnetwork"}:
        return LabNetwork(
            "connected",
            "unknown",
            "A VirtualBox adapter is connected. This alone cannot confirm host access.",
            saved,
        )
    return LabNetwork(saved=saved)


# An image's EXPOSE declaration can leave a null entry in NetworkSettings.Ports.
# Only an actual binding or a request to publish ports prevents a private verdict.
_CONTAINER_FORMAT = (
    "{{.Id}} {{.HostConfig.NetworkMode}} {{len .NetworkSettings.Networks}} "
    "{{range .NetworkSettings.Networks}}{{.NetworkID}} {{end}}"
    "{{if or .HostConfig.PublishAllPorts .HostConfig.PortBindings}}bound{{else}}none{{end}}"
    "{{range .NetworkSettings.Ports}}{{if .}} bound{{end}}{{end}}"
    "{{if .State.Running}}|{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}"
    "{{range $port, $_ := .Config.ExposedPorts}}{{$port}} {{end}}{{end}}"
)


def _services(data: str) -> tuple[str, tuple[int, ...]]:
    fields = data.split()
    if not fields:
        return "", ()
    try:
        address = str(IPv4Address(fields[0]))
    except ValueError:
        return "", ()
    ports = {
        int(port[:-4])
        for port in fields[1:]
        if re.fullmatch(r"[1-9][0-9]{0,4}/tcp", port) and int(port[:-4]) <= 65535
    }
    return address, tuple(sorted(ports)[:MAX_PORTS])


async def docker_network(
    ident: str,
    prefix: list[str],
    run: Callable[..., Awaitable[str]],
    *,
    expected_network: str | None = None,
) -> LabNetwork:
    """Inspect the exact container and its bridge on one pinned local engine."""
    data = await run(
        *prefix, "container", "inspect", "--format", _CONTAINER_FORMAT, ident
    )
    settings, _, services = data.partition("|")
    fields = settings.split()
    if len(fields) < 4 or fields[0] != ident:
        return LabNetwork()
    _, mode, count, *rest = fields
    if count == "0" and mode == "none" and rest == ["none"]:
        return LabNetwork(
            "disconnected", "unreachable", "Docker networking is disabled."
        )
    if count != "1" or len(rest) < 2 or not re.fullmatch(r"[0-9a-f]{64}", rest[0]):
        return LabNetwork()
    network_id, binding, *published = rest
    if expected_network is not None and network_id != expected_network:
        return LabNetwork()
    if binding not in ("none", "bound") or set(published) - {"bound"}:
        return LabNetwork()
    if mode == "none" and binding == "none" and not published:
        return LabNetwork(
            "disconnected", "unreachable", "Docker networking is disabled."
        )
    if mode == "host":
        return LabNetwork("connected", "unknown", "Docker uses host networking.")
    network = await run(
        *prefix,
        "network",
        "inspect",
        "--format",
        "{{.Id}} {{.Driver}} {{.Internal}}",
        network_id,
    )
    if network.split() == [network_id, "bridge", "false"]:
        return LabNetwork("connected", "unknown", "Docker uses a bridge network.")
    if network.split() != [network_id, "bridge", "true"]:
        return LabNetwork()
    if binding == "bound" or published:
        return LabNetwork(
            "isolated",
            "unknown",
            "Docker uses an internal bridge with port publishing configured.",
        )
    endpoint = prefix[-1]
    desktop = endpoint == "npipe:////./pipe/dockerDesktopLinuxEngine"
    if endpoint == "npipe:////./pipe/docker_engine":
        platform = await run(
            *prefix, "info", "--format", '{{eq .OperatingSystem "Docker Desktop"}}'
        )
        desktop = platform.strip() == "true"
    address, ports = _services(services)
    return LabNetwork(
        "isolated",
        "unreachable" if desktop else "unknown",
        (
            "Docker Desktop keeps this internal bridge inside its VM. No ports are published."
            if desktop
            else "Docker uses an internal bridge with no published ports."
        ),
        docker_host=endpoint,
        container_ip=address,
        ports=ports,
    )
