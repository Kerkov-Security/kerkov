"""Operator-only power controls for labs in the current engagement."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from kerkov.core.knowledge_base.engagement_kb import lab_provider
from kerkov.core.lab_power import LabPower, LabPowerError, Machine
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession

LAB_REQUESTS = (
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
        self.power = LabPower()
        self._task: asyncio.Task[None] | None = None

    def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()

    async def close(self) -> None:
        if self._task is not None:
            self.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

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
            async with asyncio.timeout(60):
                if action in ("status", "options"):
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

    async def _perform(self, action: str, content: dict[str, Any]) -> dict[str, Any]:
        fields = set(content) - {"type", "request_id", "context_id"}
        expected = set() if action == "status" else {"entry_id", "expected_updated_at"}
        if action not in ("status", "options"):
            expected.add("ids")
        if fields != expected:
            raise LabPowerError("Invalid lab request.")
        session = self.session
        kb, ledger = session.knowledge_base, session.findings_ledger
        enabled = session.config.execution_enabled
        if action == "status":
            bindings = await kb.lab_bindings() if kb is not None else {}
            links = await self._status(bindings) if enabled else []
            return {"enabled": enabled, "links": links}
        if not enabled and action != "unlink":
            raise LabPowerError(
                "Enable EXECUTION_ENABLED on the Kerkov server to control local labs."
            )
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
        if action in ("link", "unlink"):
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
        self, bindings: dict[int, tuple[str, list[str]]]
    ) -> list[dict[str, Any]]:
        async def read(provider: str) -> tuple[dict[str, Machine], str]:
            try:
                return {m.id: m for m in await self.power.discover(provider)}, ""
            except LabPowerError as exc:
                return {}, str(exc)

        providers = sorted({p for p, _ in bindings.values()})
        results = await asyncio.gather(*(read(p) for p in providers))
        machines = dict(zip(providers, results))
        links = []
        for entry_id, (provider, ids) in bindings.items():
            choices, detail = machines[provider]
            present = [choices[i] for i in ids if i in choices]
            states = {m.state for m in present}
            if len(present) != len(ids) or "unavailable" in states:
                state = "unavailable"
                detail = detail or "Machine unavailable. Check its status or unlink it."
            elif "busy" in states:
                state = "busy"
            else:
                state = states.pop() if len(states) == 1 else "mixed"
            links.append(
                {
                    "entry_id": entry_id,
                    "provider": provider,
                    "ids": ids,
                    "names": [m.name for m in present],
                    "state": state,
                    "detail": detail,
                }
            )
        return links
