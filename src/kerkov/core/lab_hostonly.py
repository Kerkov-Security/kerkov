"""Dedicated VirtualBox host-only adapters for local Proving Ground VMs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import IPv4Network
from typing import TYPE_CHECKING
from uuid import UUID

from kerkov.core.lab_power import _VM_ID, LabPower, LabPowerError

if TYPE_CHECKING:
    from kerkov.core.lab_setup import Instance

VBOX = "VBoxManage"
_CHANGED = "The lab's host-only network has changed. Review it in VirtualBox."
# VirtualBox's default host-only IPv4 range on Linux. Leave host policy intact.
_NETWORKS = tuple(IPv4Network("192.168.56.0/21").subnets(new_prefix=27))


def host_subnet(token: str) -> IPv4Network:
    return _NETWORKS[UUID(token).int % len(_NETWORKS)]


def _blocks(output: str, key: str) -> dict[str, str]:
    prefix, *records = re.split(rf"^{key}:[ \t]*", output, flags=re.M)
    if prefix.strip():
        raise LabPowerError(_CHANGED)
    result = {}
    for record in records:
        name, _, details = record.partition("\n")
        name = name.strip()
        if not name or name in result:
            raise LabPowerError(_CHANGED)
        result[name] = details
    return result


def _field(block: str, name: str) -> str:
    values: list[str] = re.findall(rf"^[ \t]*{name}:[ \t]*(.+)$", block, re.M)
    if len(values) != 1:
        raise LabPowerError(_CHANGED)
    return values[0].strip()


async def interfaces(power: LabPower) -> dict[str, str]:
    return _blocks(await power._run(VBOX, "list", "hostonlyifs"), "Name")


async def servers(power: LabPower) -> dict[str, str]:
    return _blocks(await power._run(VBOX, "list", "dhcpservers"), "NetworkName")


def _networks(interfaces: dict[str, str]) -> set[IPv4Network]:
    used = set()
    for block in interfaces.values():
        address = _field(block, "IPAddress")
        if address != "0.0.0.0":
            try:
                used.add(
                    IPv4Network((address, _field(block, "NetworkMask")), strict=False)
                )
            except ValueError:
                raise LabPowerError(_CHANGED) from None
    return used


async def occupied_networks(
    power: LabPower, existing: dict[str, str]
) -> set[IPv4Network]:
    physical = _blocks(await power._run(VBOX, "list", "bridgedifs"), "Name")
    return _networks(existing) | _networks(physical)


@dataclass(frozen=True)
class HostAdapter:
    name: str
    guid: str
    network: str

    def __post_init__(self) -> None:
        if (
            not all(
                isinstance(s, str) and s.isprintable()
                for s in (self.name, self.guid, self.network)
            )
            or not self.name
            or self.name.startswith("-")
            or not _VM_ID.fullmatch(self.guid)
            or not self.network.startswith("HostInterfaceNetworking-")
        ):
            raise LabPowerError(_CHANGED)

    @classmethod
    def from_record(cls, record: object) -> HostAdapter:
        if not isinstance(record, dict) or set(record) != {"name", "guid", "network"}:
            raise LabPowerError(_CHANGED)
        return cls(**record)

    @classmethod
    async def create(cls, power: LabPower, lab: Instance) -> HostAdapter:
        # The download and disk clone may have taken several minutes.
        prior = await interfaces(power)
        used = await occupied_networks(power, prior)
        if any(host_subnet(lab.token).overlaps(net) for net in used):
            raise LabPowerError(
                "The selected host-only subnet is now in use. Retry setup."
            )
        existing_dhcp = await servers(power)
        output = await power._run(VBOX, "hostonlyif", "create", timeout=60)
        match = re.fullmatch(
            r"Interface '([^'\r\n]+)' was successfully created", output.strip()
        )
        current = await interfaces(power)
        if not match or match[1] in prior or match[1] not in current:
            raise LabPowerError(
                "Could not identify the new host-only adapter. Check VirtualBox."
            )
        block = current[match[1]]
        adapter = cls(match[1], _field(block, "GUID"), _field(block, "VBoxNetworkName"))
        if any(_field(old, "GUID") == adapter.guid for old in prior.values()):
            raise LabPowerError(_CHANGED)
        if adapter.network in existing_dhcp:
            # Never take over a pre-existing DHCP server on a recycled name.
            await adapter._exclusive(power, lab)
            await power._run(VBOX, "hostonlyif", "remove", adapter.name, timeout=30)
            raise LabPowerError(
                "The adapter name already has a DHCP configuration. Review it in VirtualBox."
            )
        return adapter

    async def _exclusive(self, power: LabPower, lab: Instance) -> None:
        for ident in await power._vms("vms"):
            if ident == lab.token:
                continue
            config = await power._run(VBOX, "showvminfo", ident, "--machinereadable")
            if not re.search(rf'^UUID="{ident}"\r?$', config, re.I | re.M):
                raise LabPowerError(_CHANGED)
            attached = re.findall(
                r'^(?:hostonlyadapter|bridgeadapter|intnet)\d+="([^"]+)"', config, re.M
            )
            if self.name in attached or self.network in attached:
                raise LabPowerError(
                    "Another VM uses the lab's host-only network. Disconnect it in VirtualBox first."
                )

    async def configure(self, power: LabPower, lab: Instance) -> None:
        await self._exclusive(power, lab)
        subnet = host_subnet(lab.token)
        await power._run(
            VBOX,
            "hostonlyif",
            "ipconfig",
            self.name,
            f"--ip={subnet[1]}",
            f"--netmask={subnet.netmask}",
            timeout=30,
        )
        # Some VirtualBox hosts create the DHCP server along with the interface.
        operation = "modify" if self.network in await servers(power) else "add"
        await power._run(
            VBOX,
            "dhcpserver",
            operation,
            "--interface=" + self.name,
            f"--server-ip={subnet[2]}",
            f"--netmask={subnet.netmask}",
            f"--lower-ip={subnet[10]}",
            f"--upper-ip={subnet[20]}",
            "--enable",
            "--mac-address=" + lab.mac,
            "--fixed-address=" + lab.address,
        )
        await power._run(
            VBOX,
            "modifyvm",
            lab.token,
            "--nic1",
            "hostonly",
            "--host-only-adapter1",
            self.name,
            "--mac-address1",
            lab.mac,
            "--cable-connected1",
            "on",
        )

    async def verify(self, power: LabPower, lab: Instance, config: str) -> None:
        fields = re.findall(
            r'^(UUID|nic\d+|hostonlyadapter1|macaddress1|cableconnected1)="([^"]+)"',
            config,
            re.M,
        )
        settings = dict(fields)
        if (
            len(settings) != len(fields)
            or settings.pop("UUID", "").lower() != lab.token.lower()
            or settings.pop("nic1", "") != "hostonly"
            or settings.pop("hostonlyadapter1", "") != self.name
            or settings.pop("macaddress1", "").upper() != lab.mac
            or settings.pop("cableconnected1", "") != "on"
            or any(mode != "none" for mode in settings.values())
        ):
            raise LabPowerError(_CHANGED)
        await self._check_network(power, lab)
        await self._exclusive(power, lab)

    async def _check_network(
        self,
        power: LabPower,
        lab: Instance,
        *,
        removing: bool = False,
        rollback: bool = False,
    ) -> tuple[bool, bool]:
        current = await interfaces(power)
        server = (await servers(power)).get(self.network)
        block = current.pop(self.name, None)
        if block is None:
            if (
                removing
                and server is None
                and not any(
                    _field(item, "GUID") == self.guid for item in current.values()
                )
            ):
                return False, False
            raise LabPowerError(_CHANGED)
        if (
            _field(block, "GUID") != self.guid
            or _field(block, "VBoxNetworkName") != self.network
        ):
            raise LabPowerError(_CHANGED)
        if rollback:
            return True, server is not None
        subnet = host_subnet(lab.token)
        if (
            _field(block, "IPAddress") != str(subnet[1])
            or _field(block, "NetworkMask") != str(subnet.netmask)
            or (
                not removing
                and any(subnet.overlaps(other) for other in _networks(current))
            )
        ):
            raise LabPowerError(_CHANGED)
        if server is None and removing:
            return True, False
        if (
            server is None
            or _field(server, "Dhcpd IP") != str(subnet[2])
            or _field(server, "NetworkMask") != str(subnet.netmask)
            or _field(server, "Individual Config").replace(":", "").upper()
            != "MAC " + lab.mac
            or _field(server, "Fixed Address") != str(subnet[3])
            or (not removing and _field(server, "Enabled") != "Yes")
        ):
            raise LabPowerError(_CHANGED)
        return True, True

    async def remove(self, power: LabPower, lab: Instance, *, rollback: bool) -> None:
        present, dhcp = await self._check_network(
            power, lab, removing=True, rollback=rollback
        )
        if present:
            await self._exclusive(power, lab)
            if dhcp:
                await power._run(
                    VBOX, "dhcpserver", "remove", "--interface=" + self.name
                )
            await power._run(VBOX, "hostonlyif", "remove", self.name, timeout=30)
