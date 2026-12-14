"""Validate console requests for the shared managed lab lifecycle."""

from __future__ import annotations

import asyncio
import logging
import traceback
from typing import TYPE_CHECKING, Any

from kerkov.core.lab_power import LabPowerError
from kerkov.core.labs import STALE, ManagedLabs
from kerkov.web.runtime.lab_catalogs import LabCatalogs
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession

logger = logging.getLogger(__name__)

LAB_REQUESTS = (
    "lab.setup",
    "lab.cancel",
    "lab.status",
    "lab.start",
    "lab.stop",
    "lab.remove",
    "lab.connect",
    "lab.disconnect",
)


class LabControls(ManagedLabs):
    def __init__(self, session: WebKerkovSession) -> None:
        super().__init__()
        self.session = session
        self.catalogs = LabCatalogs(session.bus)
        self._task: asyncio.Task[None] | None = None
        self._setup_request: str | None = None

    def cancel(self) -> None:
        self.connections.cancel()
        if self._task and not self._task.cancelling():
            self._task.cancel()

    async def close(self) -> None:
        self.cancel()
        if self._task:
            # A second cancellation from the server must not interrupt rollback.
            await asyncio.shield(asyncio.gather(self._task, return_exceptions=True))
            self._task = None
        await self.connections.close()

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
        elif content["type"] == "lab.cancel":
            if set(content) == {"type", "context_id", "request_id"}:
                # Let an immediately preceding setup enter its cancellation handler.
                asyncio.get_running_loop().call_soon(
                    self._cancel_setup, self._task, request_id
                )
            return
        elif busy or (self._task and not self._task.done()):
            detail = "Wait for the current operation to finish and try again."
        else:
            self._task = asyncio.create_task(self._handle(content))
            return
        self.session.bus.emit(
            "lab.error",
            {
                "request_id": request_id,
                "context_id": context,
                "detail": detail,
            },
        )

    def _cancel_setup(self, task: asyncio.Task[None] | None, request_id: str) -> None:
        if (
            task
            and task is self._task
            and self._setup_request == request_id
            and not task.cancelling()
        ):
            task.cancel()

    async def _handle(self, content: dict[str, Any]) -> None:
        session = self.session
        context = content["context_id"]
        action = content["type"].removeprefix("lab.")
        if session._closed or context != session.inventory.context_id:
            return
        stamp = {"request_id": content["request_id"], "context_id": context}
        try:
            async with asyncio.timeout(1800 if action == "setup" else 60):
                if action == "status":
                    if set(content) != {"type", *stamp}:
                        raise LabPowerError("Invalid lab request.")
                    enabled = session.config.execution_enabled
                    if not enabled:
                        await self.connections.close()
                    kb = session.knowledge_base
                    links = await self.status(kb) if enabled and kb else []
                    event, payload = "lab.status", {"enabled": enabled, "links": links}
                else:
                    if session._lock.locked() or session.agent_supervisor.active():
                        raise LabPowerError(
                            "Wait for current work to finish and try again."
                        )
                    async with session._lock:
                        event = "lab.done"
                        payload = await self._perform(action, content, stamp)
        except asyncio.CancelledError:
            if action != "setup":
                raise
            event, payload = "lab.error", {
                "detail": "Setup canceled.",
                "canceled": True,
            }
        except TimeoutError:
            event, payload = "lab.error", {
                "detail": "Lab operation timed out. Check My Labs before retrying."
            }
        except LabPowerError as exc:
            event, payload = "lab.error", {"detail": str(exc)}
        except Exception as exc:
            # Exception messages can contain private request or subprocess data.
            logger.error(
                "Unexpected lab operation failure (%s)\n%s",
                type(exc).__name__,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
            event, payload = "lab.error", {
                "detail": "Could not confirm lab state. Refresh My Labs."
            }
        finally:
            self._setup_request = None
        if not session._closed and context == session.inventory.context_id:
            session.bus.emit(event, {**stamp, **payload})

    async def _perform(
        self, action: str, content: dict[str, Any], stamp: dict[str, str]
    ) -> dict[str, Any]:
        session = self.session
        fields = set(content) - {"type", *stamp}
        if not session.config.execution_enabled:
            await self.connections.close()
            raise LabPowerError(
                "Enable EXECUTION_ENABLED on the Kerkov server to control local labs."
            )
        available, detail = session.inventory._availability()
        if not available:
            raise LabPowerError(detail)
        if action == "setup":
            if fields != {"source", "path"} or not all(
                isinstance(content[key], str) for key in fields
            ):
                raise LabPowerError("Select a catalog entry first.")
            entry = self.catalogs.selected(content["source"], content["path"])
            if entry is None:
                raise LabPowerError(
                    "Reopen the selection in the catalog and try again."
                )
            session._apply_system_prompt_if_needed()
            kb, ledger = session.knowledge_base, session.findings_ledger
            if kb is None or ledger is None:
                raise LabPowerError("The engagement inventory is unavailable.")

            def report(message: str) -> None:
                if (
                    session._closed
                    or stamp["context_id"] != session.inventory.context_id
                    or not session.config.execution_enabled
                ):
                    raise LabPowerError(STALE)
                session.bus.emit("lab.progress", {**stamp, "detail": message})

            self._setup_request = stamp["request_id"]
            entry_id = await self.setup(kb, ledger, entry, report)
            self._setup_request = None
            lab = (await kb.lab_installations())[entry_id]
            return {"action": action, "entry_id": entry_id, "address": lab.address}

        discard_saved = action == "remove" and content.get("discard_saved") is True
        if discard_saved:
            fields.remove("discard_saved")
        if action == "connect" and "port" in fields:
            if type(content["port"]) is not int or not 1 <= content["port"] <= 65535:
                raise LabPowerError("Enter a TCP port from 1 to 65535.")
            fields.remove("port")
        if (
            fields != {"entry_id", "expected_updated_at", "ids"}
            or type(content["entry_id"]) is not int
            or not isinstance(content["expected_updated_at"], str)
            or not isinstance(content["ids"], list)
            or len(content["ids"]) != 1
            or not isinstance(content["ids"][0], str)
            or session.knowledge_base is None
        ):
            raise LabPowerError(STALE)
        await self.change(
            session.knowledge_base,
            action,
            content["entry_id"],
            expected_ident=content["ids"][0],
            expected_updated_at=content["expected_updated_at"],
            port=content.get("port"),
            discard_saved=discard_saved,
        )
        return {"entry_id": content["entry_id"], "action": action}
