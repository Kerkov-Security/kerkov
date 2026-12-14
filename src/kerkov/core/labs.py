"""Run the same operator-requested lab lifecycle from the CLI and web console."""

from __future__ import annotations

import asyncio
from typing import Any

from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    LabInstallation,
)
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.lab_connections import LabConnections, vm_connection
from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_images import Progress, catalog_tag
from kerkov.core.lab_power import LabPowerError, Machine
from kerkov.core.lab_setup import Instance, LabRuntime
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine as Release

STALE = "This lab has changed. Refresh the lab list and try again."


class ManagedLabs:
    """Manage installations in the caller's active engagement."""

    def __init__(self) -> None:
        self.power = LabRuntime()
        self.connections = LabConnections()

    async def setup(
        self,
        kb: EngagementKnowledgeBase,
        ledger: FindingsLedger,
        entry: Lab | Release,
        report: Progress,
    ) -> int:
        tag = catalog_tag(entry)
        if any(
            tag == lab.catalog_tag for lab in (await kb.lab_installations()).values()
        ):
            raise LabPowerError(
                "This lab is already set up. Start it from the lab list."
            )
        async with self.power.provision(entry, report) as (instance, ident):
            try:
                if isinstance(entry, Lab):
                    report("Connecting Kerkov to the private Docker bridge…")
                    await self.connections.automatic(self.power, instance, ident)
                report("Saving the lab in the engagement…")
                save = asyncio.create_task(
                    ledger.save_resource(
                        LedgerSection.TARGETS,
                        {
                            "kind": "ip",
                            "value": instance.address,
                            "name": entry.name,
                            "environment": "Lab",
                            "tags": [tag.partition(":")[0], "ctf:in-progress", tag],
                        },
                        create_only=True,
                        managed_lab=(tag, instance.token, ident),
                    )
                )
                # Settle the SQLite write before deciding whether to unwind setup.
                try:
                    return await asyncio.shield(save)
                except asyncio.CancelledError:
                    return await save
            except BaseException as exc:
                await self.connections.disconnect(ident)
                if isinstance(exc, ValueError) and not isinstance(exc, LabPowerError):
                    raise LabPowerError(
                        "Could not add this lab without changing existing inventory."
                    ) from None
                raise

    async def change(
        self,
        kb: EngagementKnowledgeBase,
        action: str,
        entry_id: int,
        *,
        port: int | None = None,
        discard_saved: bool = False,
        expected_updated_at: str | None = None,
        expected_ident: str | None = None,
    ) -> None:
        lab = (await kb.lab_installations()).get(entry_id)
        if (
            lab is None
            or (
                expected_updated_at is not None
                and expected_updated_at != lab.updated_at
            )
            or (expected_ident is not None and expected_ident != lab.ident)
        ):
            raise LabPowerError(STALE)
        provider, ident, token = lab.provider, lab.ident, lab.token
        if discard_saved and (provider != "virtualbox" or action != "remove"):
            raise LabPowerError("Only a managed VM can discard a saved state.")
        if action in ("connect", "disconnect"):
            if provider != "docker":
                raise LabPowerError("Select a container set up by Kerkov.")
            if action == "connect":
                await self.connections.connect(self.power, Instance(token), ident, port)
            else:
                await self.connections.disconnect(ident)
            return
        if action == "start" and lab.vm_removal is not None:
            raise LabPowerError("Finish removing this VM first.")
        if provider == "docker" and action in ("stop", "remove"):
            await self.connections.disconnect(ident)
        if action == "remove" and provider == "virtualbox":

            async def save_removal(record: str) -> None:
                if not await kb.begin_vm_removal(
                    entry_id, token, lab.updated_at, record, previous=lab.vm_removal
                ):
                    raise LabPowerError(STALE)

            await self.power.managed_change(
                provider,
                ident,
                token,
                action,
                vm_removal=lab.vm_removal,
                save_removal=save_removal,
                discard_saved=discard_saved,
            )
        else:
            await self.power.managed_change(provider, ident, token, action)
        if action == "start" and provider == "docker":
            await self.connections.automatic(self.power, Instance(token), ident)
        if action == "remove" and not await kb.remove_ledger_entry(
            entry_id, installation_token=token
        ):
            raise LabPowerError(STALE)

    async def status(self, kb: EngagementKnowledgeBase) -> list[dict[str, Any]]:
        labs = await kb.lab_installations()
        machines: dict[str, dict[str, Machine]] = {}
        errors: dict[str, str] = {}

        async def discover(provider: str) -> None:
            try:
                machines[provider] = {
                    m.id: m for m in await self.power.discover(provider)
                }
            except LabPowerError as exc:
                errors[provider] = str(exc)

        await asyncio.gather(
            *(discover(p) for p in {lab.provider for lab in labs.values()})
        )
        networks: dict[int, LabNetwork] = {}
        limit = asyncio.Semaphore(4)

        async def inspect(entry_id: int, lab: LabInstallation) -> None:
            async with limit:
                networks[entry_id] = await self.power.inspect_network(
                    lab.provider, lab.ident
                )

        present = {
            key: machines.get(lab.provider, {}).get(lab.ident)
            for key, lab in labs.items()
        }
        try:
            async with asyncio.timeout(6):
                await asyncio.gather(
                    *(
                        inspect(key, labs[key])
                        for key, machine in present.items()
                        if machine and machine.state in ("running", "stopped")
                    )
                )
        except TimeoutError:
            pass
        links = []
        retain = set()
        for key, lab in labs.items():
            machine = present[key]
            network = networks.get(key, LabNetwork())
            state = machine.state if machine else "unavailable"
            detail = errors.get(lab.provider, "")
            if state == "stopped" and network.saved:
                state = "saved"
            retry = (
                lab.vm_removal is not None
                and not detail
                and (machine is None or state == "stopped")
            )
            if retry:
                detail = "Removal interrupted. Retry removal to finish cleanup."
            elif state == "unavailable" and not detail:
                detail = "Managed machine unavailable. Check the local runtime."
            elif (
                state == "stopped"
                and machine
                and machine.exit_code not in (None, 0, 143)
            ):
                detail = f"Container exited with code {machine.exit_code}. Check its logs in Docker."
            bridge = None
            if lab.provider == "docker" and lab.provider in errors:
                # Failed discovery says nothing about existing listeners.
                retain.add(lab.ident)
            elif state == "running":
                if lab.provider == "docker":
                    retain.add(lab.ident)
                    if network.network != "unknown":
                        bridge = await self.connections.describe(
                            Instance(lab.token), lab.ident, network
                        )
                elif lab.ident == lab.token:
                    detail = "VirtualBox · Private IP reserved by DHCP"
                    bridge = vm_connection(lab.token, network)
                    if bridge and bridge["address"] != lab.address:
                        bridge = None
            reachability: str = network.reachability
            if state in ("saved", "stopped"):
                reachability = "unreachable"
            elif bridge and bridge["kind"] != "disconnected":
                reachability = "configured"
            links.append(
                {
                    "entry_id": key,
                    "name": lab.name,
                    "address": lab.address,
                    "managed": True,
                    "provider": lab.provider,
                    "ids": [lab.ident],
                    "state": state,
                    "network": network.network,
                    "reachability": reachability,
                    "bridge": bridge,
                    "network_detail": network.network_detail,
                    "removal_pending": retry,
                    "detail": detail,
                }
            )
        await self.connections.retain(retain)
        return links
