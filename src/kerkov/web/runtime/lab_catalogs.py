"""Connection-owned, read-only lab catalog requests outside the conversation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from kerkov.core.lab_catalog import CatalogError
from kerkov.core.lab_power import LabPowerError
from kerkov.core.vulhub import catalog as container_catalog
from kerkov.core.vulnhub import catalog as vm_catalog
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN

LAB_CATALOG_REQUESTS = (
    "vulnhub.search",
    "vulnhub.details",
    "vulhub.search",
    "vulhub.check",
)


class LabCatalogs:
    def __init__(
        self,
        bus: WebEventBus,
        check_container: Callable[[container_catalog.Lab], Awaitable[tuple[str, str]]],
    ) -> None:
        self.bus = bus
        self._check_container = check_container
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._checks: set[asyncio.Task[None]] = set()
        self._machines: dict[str, vm_catalog.Machine] = {}
        self._containers = container_catalog.Catalog()
        self._shown: dict[str, container_catalog.Lab] = {}

    def selected(
        self, source: str, path: str
    ) -> vm_catalog.Machine | container_catalog.Lab | None:
        """Accept only entries the operator has seen on this connection."""
        if source == "vulnhub":
            return self._machines.get(path)
        if source == "vulhub":
            return self._shown.get(path)
        return None

    def request(self, content: dict[str, Any]) -> None:
        source, _, operation = content["type"].partition(".")
        request_id = content.get("request_id")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            self.bus.emit(f"{source}.error", {"detail": "Invalid catalog request ID."})
            return
        if content["type"] == "vulhub.check":
            path = content.get("path")
            if (
                set(content) != {"type", "request_id", "path"}
                or not isinstance(path, str)
                or path not in self._shown
            ):
                self.bus.emit(
                    "vulhub.error",
                    {"request_id": request_id, "detail": "Select a listed lab first."},
                )
                return
            self._cancel_checks()
            task = asyncio.create_task(
                self._compatibility(request_id, self._shown[path])
            )
            self._checks.add(task)
            task.add_done_callback(self._checks.discard)
            return
        pending = self._tasks.get(source)
        if pending and not pending.done():
            self.bus.emit(
                f"{source}.error",
                {
                    "request_id": request_id,
                    "detail": "A catalog request is still running. Wait and retry.",
                },
            )
            return
        self._tasks[source] = asyncio.create_task(
            self._read(source, operation, request_id, content)
        )

    def _cancel_checks(self) -> None:
        # Keep superseded checks until their subprocess cleanup has finished.
        for task in self._checks:
            if not task.cancelling():
                task.cancel()

    async def close(self) -> None:
        self._cancel_checks()
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(
            *self._tasks.values(), *self._checks, return_exceptions=True
        )

    async def _compatibility(
        self, request_id: str, entry: container_catalog.Lab
    ) -> None:
        try:
            state, detail = await self._check_container(entry)
        except LabPowerError as exc:
            detail = str(exc)
        except Exception:
            detail = "Could not check this lab. Try again."
        else:
            self.bus.emit(
                "vulhub.compatibility",
                {
                    "request_id": request_id,
                    "path": entry.path,
                    "state": state,
                    "detail": detail,
                },
            )
            return
        self.bus.emit("vulhub.error", {"request_id": request_id, "detail": detail})

    async def _read(
        self, source: str, operation: str, request_id: str, content: dict[str, Any]
    ) -> None:
        fields = set(content) - {"request_id", "type"}
        try:
            if operation == "search" and fields <= {"query", "page"}:
                search = (
                    self._containers.search if source == "vulhub" else vm_catalog.search
                )
                result = await search(content.get("query", ""), content.get("page", 1))
                if isinstance(result, container_catalog.Results):
                    self._cancel_checks()
                    self._shown = {lab.path: lab for lab in result.entries}
                self.bus.emit(
                    f"{source}.results", {"request_id": request_id, **asdict(result)}
                )
                return
            if source == "vulnhub" and operation == "details" and fields == {"path"}:
                path = content["path"]
                if not isinstance(path, str):
                    raise CatalogError("Invalid VulnHub entry.")
                if path not in self._machines:
                    machine = await vm_catalog.details(path)
                    if len(self._machines) >= 32:
                        self._machines.pop(next(iter(self._machines)))
                    self._machines[path] = machine
                self.bus.emit(
                    "vulnhub.machine",
                    {"request_id": request_id, **asdict(self._machines[path])},
                )
                return
            detail = "Invalid catalog request."
        except CatalogError as exc:
            detail = str(exc)
        except Exception:
            # HTTP errors can include the operator's query and remote response data.
            detail = "Could not load the catalog. Try again later."
        self.bus.emit(f"{source}.error", {"request_id": request_id, "detail": detail})
