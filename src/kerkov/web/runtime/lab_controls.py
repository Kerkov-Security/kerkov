"""Operator-only power controls for labs in the current engagement."""

from __future__ import annotations

import asyncio
import os
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from kerkov.core import lab_cache, lab_images
from kerkov.core.knowledge_base.engagement_kb import (
    LabInstallation,
    lab_provider,
    vm_release_tag,
)
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import DesktopStopped, LabPowerError, Machine, MissingRuntime
from kerkov.core.lab_reuse import reusable_vms
from kerkov.core.lab_setup import Instance, LabRuntime
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine as Release
from kerkov.web.runtime.lab_catalogs import LabCatalogs
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession

LAB_REQUESTS = (
    "lab.setup",
    "lab.vm_info",
    "lab.reuse",
    "lab.cache_clear",
    "lab.cancel",
    "lab.remove",
    "lab.status",
    "lab.options",
    "lab.link",
    "lab.unlink",
    "lab.start",
    "lab.stop",
)
STALE = "This lab has changed. Refresh My Labs and try again."


class LabControls:
    def __init__(self, session: WebKerkovSession) -> None:
        self.session = session
        self.power = LabRuntime()
        self.catalogs = LabCatalogs(session.bus, self._check_container)
        self._task: asyncio.Task[None] | None = None
        self._setup_request: str | None = None
        self._lookups: set[asyncio.Task[None]] = set()
        self._offered: set[tuple[str, str, str]] = set()

    async def _check_container(self, entry: Lab) -> tuple[str, str]:
        if not self.session.config.execution_enabled:
            return (
                "disabled",
                "Automatic setup requires EXECUTION_ENABLED on the Kerkov server.",
            )
        try:
            await lab_images.docker_image(entry)
        except lab_images.UnsupportedLab as exc:
            return "unsupported", str(exc)
        try:
            prefix = await self.power.local_docker()
            await self.power.check_docker(prefix)
        except DesktopStopped:
            return (
                "stopped",
                "Opens Docker Desktop, then downloads and starts the lab. "
                "Review any Windows prompts.",
            )
        except MissingRuntime:
            return (
                "missing",
                "Installs Docker Desktop with WinGet, then downloads and starts the lab. "
                "Review any Windows prompts.",
            )
        except LabPowerError as exc:
            return "unavailable", str(exc)
        return (
            "ready",
            "Downloads the lab image and starts it without publishing host ports.",
        )

    def _cancel_lookups(self) -> None:
        for task in self._lookups:
            if not task.cancelling():
                task.cancel()

    def cancel(self) -> None:
        self._cancel_lookups()
        self._offered.clear()
        if self._task is not None and not self._task.cancelling():
            self._task.cancel()

    async def close(self) -> None:
        self.cancel()
        if self._task is not None or self._lookups:
            # Daphne may cancel disconnect while VBoxSVC is still cloning.
            # Never forward that second cancellation into the rollback.
            tasks = [*self._lookups]
            if self._task is not None:
                tasks.append(self._task)
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
            self._task = None

    def _cancel_setup(self, task: asyncio.Task[None], request_id: str) -> None:
        if task is self._task and self._setup_request == request_id:
            if not task.cancelling():
                task.cancel()

    def request(self, content: dict[str, Any], *, busy: bool) -> None:
        request_id = content.get("request_id")
        context = self.session.inventory.context_id
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            request_id = ""
            detail = "Invalid lab request ID."
        elif content.get("context_id") != context:
            detail = STALE
        elif content["type"] == "lab.vm_info":
            # Inspection must not block status polling or borrow a setup's
            # cancellation slot. A new selection supersedes the last one.
            self._cancel_lookups()
            self._offered.clear()
            task = asyncio.create_task(self._handle(content))
            self._lookups.add(task)
            task.add_done_callback(self._lookups.discard)
            return
        elif content["type"] == "lab.cancel":
            # A late cancel must never cancel the next operation or finish an
            # in-progress inventory commit as though it had failed.
            if self._task is not None and set(content) == {
                "request_id",
                "context_id",
                "type",
            }:
                # A back-to-back cancel can arrive before the setup task has
                # entered its cancellation handler.
                asyncio.get_running_loop().call_soon(
                    self._cancel_setup, self._task, request_id
                )
            return
        elif busy or (self._task is not None and not self._task.done()):
            detail = "Wait for the current operation to finish and try again."
        else:
            self._task = asyncio.create_task(self._handle(content))
            return
        self.session.bus.emit(
            "lab.error",
            {"request_id": request_id, "context_id": context, "detail": detail},
        )

    async def _handle(self, content: dict[str, Any]) -> None:
        session = self.session
        context = content["context_id"]
        action = content["type"].removeprefix("lab.")
        if session._closed or context != session.inventory.context_id:
            return
        try:
            async with asyncio.timeout(1800 if action in ("setup", "start") else 60):
                if action in ("status", "options", "vm_info"):
                    event = content["type"]
                    payload = await self._perform(action, content)
                else:
                    if session._lock.locked() or session.agent_supervisor.active():
                        raise LabPowerError(
                            "Wait for current work to finish and try again."
                        )
                    async with session._lock:
                        event = "lab.done"
                        payload = await self._perform(action, content)
        except asyncio.CancelledError:
            if action not in ("setup", "start"):
                raise
            detail = "Setup canceled."
            if os.name == "nt":
                detail += " Check any open Windows installer separately."
            event, payload = "lab.error", {"detail": detail, "canceled": True}
        except TimeoutError:
            event, payload = "lab.error", {
                "detail": "Lab operation timed out. Check My Labs before retrying."
            }
        except LabPowerError as exc:
            event, payload = "lab.error", {"detail": str(exc)}
        except Exception:
            # Never echo subprocess output, request fields or storage errors.
            event, payload = "lab.error", {
                "detail": "Could not confirm lab state. Refresh My Labs."
            }
        if not session._closed and context == session.inventory.context_id:
            session.bus.emit(
                event,
                {"request_id": content["request_id"], "context_id": context, **payload},
            )

    def _progress(self, content: dict[str, Any]) -> lab_images.Progress:
        session = self.session
        request_id, context = content["request_id"], content["context_id"]

        def report(detail: str) -> None:
            if not session._closed and session.inventory.context_id == context:
                session.bus.emit(
                    "lab.progress",
                    {
                        "request_id": request_id,
                        "context_id": context,
                        "detail": detail,
                    },
                )

        return report

    def _release(self, path: Any) -> Release:
        if isinstance(path, str):
            entry = self.catalogs.selected("vulnhub", path)
            if isinstance(entry, Release):
                return entry
        raise LabPowerError("Reopen the VM in the catalog and try again.")

    async def _require_unbound(self, tag: str) -> None:
        kb = self.session.knowledge_base
        if kb is None:
            return
        message = "This lab is already set up. Open it in My Labs."
        if any(
            tag == lab.catalog_tag for lab in (await kb.lab_installations()).values()
        ):
            raise LabPowerError(message)
        if tag.startswith("vulnhub:"):
            bindings = await kb.lab_bindings()
            if bindings and any(
                row.id in bindings and vm_release_tag(row.entry) == tag
                for row in await self.session.inventory._rows()
            ):
                raise LabPowerError(message)

    async def _networks(
        self, machines: set[tuple[str, str]]
    ) -> dict[tuple[str, str], LabNetwork]:
        """Keep slow runtime inspections from holding up the entire status refresh."""
        results: dict[tuple[str, str], LabNetwork] = {}
        limit = asyncio.Semaphore(4)

        async def inspect(key: tuple[str, str]) -> None:
            async with limit:
                results[key] = await self.power.inspect_network(*key)

        try:
            async with asyncio.timeout(6):
                await asyncio.gather(*(inspect(key) for key in machines))
        except TimeoutError:
            pass
        return results

    async def _vm_info(self, content: dict[str, Any]) -> dict[str, Any]:
        session = self.session
        context = content["context_id"]
        entry = self._release(content["path"]) if "path" in content else None
        info: dict[str, Any] = {
            **await lab_cache.cache_info(entry),
            "path": entry.path if entry else None,
            "enabled": session.config.execution_enabled,
            "detail": "",
            "candidates": [],
        }
        if not entry or not info["enabled"] or not session.config.kb_enabled:
            return info
        try:
            async with asyncio.timeout(10):
                instances = await reusable_vms(
                    self.power,
                    session.engagement_store.store_dir,
                    lab_images.catalog_tag(entry),
                )
                if not instances:
                    return info
                states = {
                    vm.id: vm.state
                    for vm in await self.power.discover("virtualbox")
                    if vm.state in ("running", "stopped")
                }
        except (LabPowerError, TimeoutError, OSError):
            info["detail"] = "Could not check existing VMs. Retry the lookup."
            return info
        networks = await self._networks(
            {
                ("virtualbox", vm.token)
                for vm in instances
                if states.get(vm.token) == "stopped"
            }
        )
        for (_, token), network in networks.items():
            if network.saved:
                states[token] = "saved"
        if session._closed or session.inventory.context_id != context:
            raise LabPowerError(STALE)
        for vm in instances:
            if vm.token in states:
                self._offered.add((context, entry.path, vm.token))
                info["candidates"].append(
                    {"id": vm.token, "address": vm.address, "state": states[vm.token]}
                )
        return info

    async def _reuse(self, content: dict[str, Any]) -> dict[str, Any]:
        session = self.session
        entry = self._release(content["path"])
        ident = content["id"]
        context = content["context_id"]
        if (
            not isinstance(ident, str)
            or (context, entry.path, ident) not in self._offered
        ):
            raise LabPowerError(STALE)
        available, detail = session.inventory._availability()
        if not available:
            raise LabPowerError(detail)
        tag = lab_images.catalog_tag(entry)
        await self._require_unbound(tag)
        instances = await reusable_vms(
            self.power, session.engagement_store.store_dir, tag
        )
        vm = next((item for item in instances if item.token == ident), None)
        if (
            not vm
            or session._closed
            or not session.config.execution_enabled
            or session.inventory.context_id != context
            or self.catalogs.selected("vulnhub", entry.path) != entry
        ):
            raise LabPowerError(STALE)
        session._apply_system_prompt_if_needed()
        entry_id = await self._save_lab("vulnhub", entry, vm, managed_id=None)
        self._offered.clear()
        return {"action": "reuse", "entry_id": entry_id, "address": vm.address}

    async def _save_lab(
        self,
        source: str,
        entry: Lab | Release,
        instance: Instance,
        managed_id: str | None,
    ) -> int:
        ledger = self.session.findings_ledger
        if ledger is None:
            raise LabPowerError("The engagement inventory is unavailable.")
        tag = lab_images.catalog_tag(entry)
        # Settle the SQLite write before deciding whether to roll back a VM.
        save = asyncio.create_task(
            ledger.save_resource(
                LedgerSection.TARGETS,
                {
                    "kind": "ip",
                    "value": instance.address,
                    "name": entry.name,
                    "environment": "Lab",
                    "tags": [source, "ctf:in-progress", tag],
                },
                create_only=True,
                managed_lab=(
                    (tag, instance.token, managed_id)
                    if managed_id is not None
                    else None
                ),
                linked_vm=instance.token if managed_id is None else None,
            )
        )
        try:
            try:
                return await asyncio.shield(save)
            except asyncio.CancelledError:
                return await save
        except ValueError:
            raise LabPowerError(
                "Could not add this lab without changing existing inventory. Check My Labs and retry."
            ) from None

    async def _setup(self, content: dict[str, Any]) -> dict[str, Any]:
        session = self.session
        source, path = content.get("source"), content.get("path")
        if not isinstance(source, str) or not isinstance(path, str):
            raise LabPowerError("Select a catalog entry first.")
        entry = self.catalogs.selected(source, path)
        if entry is None:
            raise LabPowerError(
                "This selection expired. Reopen the catalog and try again."
            )
        tag = lab_images.catalog_tag(entry)
        available, detail = session.inventory._availability()
        if not available:
            raise LabPowerError(detail)
        session._apply_system_prompt_if_needed()
        ledger, kb = session.findings_ledger, session.knowledge_base
        if not ledger or not kb:
            raise LabPowerError("The engagement inventory is unavailable.")
        self._setup_request = content["request_id"]
        try:
            await self._require_unbound(tag)
            report = self._progress(content)
            report("Checking local requirements…")
            async with self.power.provision(entry, report) as (instance, ident):
                self._setup_request = None
                if (
                    session._closed
                    or session.inventory.context_id != content["context_id"]
                ):
                    raise LabPowerError(STALE)
                report("Adding the lab to My Labs and Network map…")
                entry_id = await self._save_lab(source, entry, instance, ident)
        finally:
            self._setup_request = None
        return {"action": "setup", "entry_id": entry_id, "address": instance.address}

    async def _perform(self, action: str, content: dict[str, Any]) -> dict[str, Any]:
        fields = set(content) - {"type", "request_id", "context_id"}
        if action == "vm_info":
            if fields - {"path"}:
                raise LabPowerError("Invalid VM lookup.")
            return await self._vm_info(content)
        expected = {
            "setup": {"source", "path"},
            "reuse": {"path", "id"},
            "cache_clear": {"confirmed"},
            "status": set(),
            "options": {"entry_id", "expected_updated_at"},
        }.get(action, {"entry_id", "expected_updated_at", "ids"})
        discard_saved = action == "remove" and content.get("discard_saved") is True
        if discard_saved:
            expected.add("discard_saved")
        if fields != expected:
            raise LabPowerError("Invalid lab request.")
        session = self.session
        kb, ledger = session.knowledge_base, session.findings_ledger
        enabled = session.config.execution_enabled
        if action == "status":
            bindings = await kb.lab_bindings() if kb is not None else {}
            managed = await kb.lab_installations() if kb is not None else {}
            links = await self._status(bindings, managed) if enabled else []
            return {"enabled": enabled, "links": links}
        if not enabled and action != "unlink":
            raise LabPowerError(
                "Enable EXECUTION_ENABLED on the Kerkov server to control local labs."
            )
        if action == "setup":
            return await self._setup(content)
        if action == "reuse":
            return await self._reuse(content)
        if action == "cache_clear":
            if content["confirmed"] is not True:
                raise LabPowerError("Confirm clearing the VM download cache.")
            await lab_cache.clear_cache()
            return {"action": action}
        entry_id = content["entry_id"]
        if type(entry_id) is not int or kb is None or ledger is None:
            raise LabPowerError(STALE)
        rows = await session.inventory._rows()
        row = next((r for r in rows if r.id == entry_id), None)
        if row is None or row.updated_at != content["expected_updated_at"]:
            raise LabPowerError(STALE)
        provider = lab_provider(row.entry)
        if provider is None:
            raise LabPowerError("Select a saved lab with exactly one catalog tag.")
        if action == "options":
            machines = await self.power.discover(provider)
            return {"provider": provider, "machines": [asdict(m) for m in machines]}
        ids = content["ids"]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= (16 if provider == "docker" else 1)
            or not all(isinstance(i, str) and 0 < len(i) <= 64 for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise LabPowerError("Choose the local machines for this lab.")
        current = (await kb.lab_bindings()).get(entry_id)
        installation = (await kb.lab_installations()).get(entry_id)
        shared = (await kb.reused_vms()).get(entry_id)
        if discard_saved and (not installation or provider != "virtualbox"):
            raise LabPowerError("Only a managed VM can discard a saved state.")
        if action == "link":
            if current:
                raise LabPowerError("Unlink the current machine before changing it.")
            choices = await self.power.discover(provider)
            if not set(ids) <= {
                m.id for m in choices if m.state in ("running", "stopped")
            }:
                raise LabPowerError(
                    "The selection is unavailable. Check the local machines and retry."
                )
        elif current != (provider, ids):
            raise LabPowerError(STALE)
        if installation and (
            action not in ("start", "stop", "remove") or len(ids) != 1
        ):
            raise LabPowerError("Use Remove for a lab set up by Kerkov.")
        if action == "start":
            if installation and installation.vm_removal is not None:
                raise LabPowerError("Finish removing this VM in My Labs first.")
            self._setup_request = content["request_id"]
            try:
                await self.power.prepare_start(provider, self._progress(content))
            finally:
                self._setup_request = None
            # A Windows installer can stay open for minutes. Do not start a
            # machine whose binding or ownership changed in another session.
            if (
                session._closed
                or session.inventory.context_id != content["context_id"]
                or not session.config.execution_enabled
                or (await kb.lab_bindings()).get(entry_id) != current
                or (await kb.lab_installations()).get(entry_id) != installation
                or (await kb.reused_vms()).get(entry_id) != shared
            ):
                raise LabPowerError(STALE)
        if installation:
            token = installation.token
            if action == "remove" and provider == "virtualbox":

                async def save_removal(record: str) -> None:
                    if not await kb.begin_vm_removal(
                        entry_id, token, row.updated_at, record
                    ):
                        raise LabPowerError(STALE)

                await self.power.managed_change(
                    provider,
                    ids[0],
                    token,
                    action,
                    vm_removal=installation.vm_removal,
                    save_removal=save_removal,
                    discard_saved=discard_saved,
                )
            else:
                await self.power.managed_change(provider, ids[0], token, action)
            if action == "remove" and not await kb.remove_ledger_entry(
                entry_id, installation_token=token
            ):
                raise LabPowerError(STALE)
        elif action == "remove":
            raise LabPowerError("Only labs set up by Kerkov can be removed.")
        elif shared and action in ("start", "stop"):
            if provider != "virtualbox" or ids != [shared]:
                raise LabPowerError(STALE)
            await self.power.managed_change(provider, shared, shared, action)
        elif action in ("link", "unlink"):
            try:
                await kb.set_lab_binding(
                    entry_id, row.updated_at, provider, ids if action == "link" else []
                )
            except ValueError:
                raise LabPowerError(STALE) from None
        else:
            await self.power.change(provider, ids, action)
        return {"entry_id": entry_id, "action": action}

    async def _status(
        self,
        bindings: dict[int, tuple[str, list[str]]],
        managed: dict[int, LabInstallation],
    ) -> list[dict[str, Any]]:
        async def read(provider: str) -> tuple[dict[str, Machine], str, bool]:
            try:
                return {m.id: m for m in await self.power.discover(provider)}, "", False
            except LabPowerError as exc:
                return {}, str(exc), isinstance(exc, (MissingRuntime, DesktopStopped))

        providers = sorted({p for p, _ in bindings.values()})
        results = await asyncio.gather(*(read(p) for p in providers))
        machines = dict(zip(providers, results))
        networks = await self._networks(
            {
                (provider, ids[0])
                for provider, ids in bindings.values()
                if len(ids) == 1
                and (machine := machines[provider][0].get(ids[0])) is not None
                and machine.state in ("running", "stopped")
            }
        )
        links = []
        for entry_id, (provider, ids) in bindings.items():
            choices, detail, recoverable = machines[provider]
            present = [choices[i] for i in ids if i in choices]
            pending = entry_id in managed and managed[entry_id].vm_removal is not None
            missing = not detail and not present
            states = {m.state for m in present}
            if len(present) != len(ids) or "unavailable" in states:
                state = "unavailable"
                if entry_id in managed:
                    detail = (
                        detail
                        or "Managed machine unavailable. Check the local runtime."
                    )
                else:
                    detail = (
                        detail or "Machine unavailable. Check its status or unlink it."
                    )
            elif "busy" in states:
                state = "busy"
            else:
                state = states.pop() if len(states) == 1 else "mixed"
            network = (
                networks.get((provider, ids[0]), LabNetwork())
                if len(ids) == 1
                else LabNetwork(
                    network_detail="Network settings can differ across containers in this group."
                )
            )
            if provider == "virtualbox" and state == "stopped" and network.saved:
                state = "saved"
            offline = state in ("stopped", "saved")
            retry = pending and (missing or state == "stopped")
            if retry:
                detail = "Removal interrupted. Retry removal to finish cleanup."
            if entry_id in managed and provider == "virtualbox" and state == "running":
                # Fixed assignments need not appear in VirtualBox's lease database.
                detail = "VirtualBox · Private IP reserved by DHCP"
            if entry_id in managed and provider == "docker" and state == "stopped":
                code = present[0].exit_code
                if code not in (None, 0, 143):  # SIGTERM is a normal Docker stop.
                    detail = (
                        f"Container exited with code {code}. Check its logs in Docker."
                    )
            links.append(
                {
                    "entry_id": entry_id,
                    "managed": entry_id in managed,
                    "provider": provider,
                    "ids": ids,
                    "names": [m.name for m in present],
                    "state": state,
                    "network": network.network,
                    "reachability": "unreachable" if offline else network.reachability,
                    "network_detail": network.network_detail,
                    "recoverable": recoverable and not pending,
                    "removal_pending": retry,
                    "detail": detail,
                }
            )
        return links
