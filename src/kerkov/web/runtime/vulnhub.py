"""Connection-owned, read-only catalog requests outside the conversation."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Any

from kerkov.core.vulnhub import catalog
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN


class VulnHubBrowser:
    def __init__(self, bus: WebEventBus) -> None:
        self.bus = bus
        self._task: asyncio.Task[None] | None = None
        self._machines: dict[str, catalog.Machine] = {}

    def request(self, content: dict[str, Any]) -> None:
        request_id = content.get("request_id")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            self.bus.emit("vulnhub.error", {"detail": "Invalid VulnHub request ID."})
            return
        if self._task and not self._task.done():
            self._error(
                request_id, "A VulnHub request is still running. Wait and retry."
            )
            return
        self._task = asyncio.create_task(self._read(request_id, content))

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _error(self, request_id: str, detail: str) -> None:
        self.bus.emit("vulnhub.error", {"request_id": request_id, "detail": detail})

    async def _read(self, request_id: str, content: dict[str, Any]) -> None:
        fields = set(content) - {"request_id", "type"}
        try:
            if content["type"] == "vulnhub.search" and fields <= {"query", "page"}:
                result = await catalog.search(
                    content.get("query", ""), content.get("page", 1)
                )
                self.bus.emit(
                    "vulnhub.results", {"request_id": request_id, **asdict(result)}
                )
            elif content["type"] == "vulnhub.details" and fields == {"path"}:
                path = content["path"]
                if not isinstance(path, str):
                    self._error(request_id, "Invalid VulnHub entry.")
                    return
                if path not in self._machines:
                    machine = await catalog.details(path)
                    if len(self._machines) >= 32:
                        self._machines.pop(next(iter(self._machines)))
                    self._machines[path] = machine
                self.bus.emit(
                    "vulnhub.machine",
                    {"request_id": request_id, **asdict(self._machines[path])},
                )
            else:
                self._error(request_id, "Invalid VulnHub request.")
        except catalog.CatalogError as exc:
            self._error(request_id, str(exc))
        except Exception:
            # HTTP errors can include the operator's query and remote response data.
            self._error(request_id, "Could not load VulnHub. Try again later.")
