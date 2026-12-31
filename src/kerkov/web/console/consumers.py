"""Channels consumers for the Kerkov web console."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import uuid
from collections.abc import Iterator
from typing import Any, Optional

from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings

from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.review import ReviewEvidence
from kerkov.core.process.subprocess_support import ensure_subprocess_support
from kerkov.web.runtime.agents import AGENT_REQUESTS
from kerkov.web.runtime.compliance import (
    DockerRecheck,
    list_runs,
    read_compliance_details,
    read_evidence,
)
from kerkov.web.runtime.engagements import ENGAGEMENT_REQUESTS
from kerkov.web.runtime.events import WebEventBus, build_event
from kerkov.web.runtime.htb import handle_htb_message
from kerkov.web.runtime.lab_catalogs import LAB_CATALOG_REQUESTS, LabCatalogs
from kerkov.web.runtime.lab_controls import LAB_REQUESTS
from kerkov.web.runtime.mcp import (
    MCP_REQUESTS,
    handle_mcp_message,
    is_prompt_command,
)
from kerkov.web.runtime.projects import read_projects
from kerkov.web.runtime.providers import REQUEST_ID_PATTERN, ProviderSelectionError
from kerkov.web.runtime.session import (
    STOPPABLE_COMMAND,
    WebKerkovSession,
    web_command,
)

MAX_USER_MESSAGE_CHARS = 32_000
MAX_USER_NOTE_CHARS = 2_000
MAX_MESSAGE_ID_CHARS = 128
MAX_PROVIDER_REQUESTS = 4
MAX_AGENT_REQUESTS = 8
MAX_QUEUED_MESSAGES = 20
MAX_EVENT_BYTES = 1024 * 1024
# Leave room for the envelope and worst-case JSON escaping of the ASCII slice.
EVENT_CHUNK_CHARS = 480 * 1024
PROVIDER_MUTATIONS = {
    "provider.switch",
    "provider.configure",
    "provider.default",
}
PROVIDER_REQUESTS = PROVIDER_MUTATIONS | {
    "provider.login",
    "provider.catalog",
    "provider.models",
    "provider.settings",
    "provider.test",
}
QUEUE_ACTIONS = {"top", "send_now", "resume", "edit", "remove"}
APPROVAL_DECISIONS = {
    "approve",
    "approve_once",
    "approve_save",
    "approve_save_broad",
    "deny",
}


def _event_frames(event: dict[str, Any]) -> Iterator[str]:
    """Keep each outgoing message within Daphne's default 1 MiB limit."""
    encoded = json.dumps(event, ensure_ascii=True)
    if len(encoded) <= MAX_EVENT_BYTES:
        yield encoded
        return
    event_id = uuid.uuid4().hex
    count = (len(encoded) + EVENT_CHUNK_CHARS - 1) // EVENT_CHUNK_CHARS
    for index in range(count):
        start = index * EVENT_CHUNK_CHARS
        payload = {
            "id": event_id,
            "index": index,
            "count": count,
            "data": encoded[start : start + EVENT_CHUNK_CHARS],
        }
        yield json.dumps(build_event("transport.chunk", payload))


class ConsoleConsumer(AsyncJsonWebsocketConsumer):
    """WebSocket transport for one browser-owned Kerkov runtime session."""

    async def connect(self) -> None:
        self.bus: Optional[WebEventBus] = None
        self.session: Optional[WebKerkovSession] = None
        self._drain_task: Optional[asyncio.Task[None]] = None
        self._message_task: Optional[asyncio.Task[None]] = None
        self._active_message_id: Optional[str] = None
        self._message_interrupt: Optional[EventInterrupt] = None
        self._workflow_running = False
        self._disconnecting = False
        # After Stop, finished agents wait for the operator's next message.
        self._reports_paused = False
        self._provider_tasks: set[asyncio.Task[None]] = set()
        self._provider_mutation_task: Optional[asyncio.Task[None]] = None
        self._agent_tasks: set[asyncio.Task[None]] = set()
        self._engagement_tasks: set[asyncio.Task[None]] = set()
        self._engagement_mutation_task: Optional[asyncio.Task[None]] = None
        self._lab_catalogs: LabCatalogs | None = None
        self._htb_task: Optional[asyncio.Task[None]] = None
        self._browser_task: Optional[asyncio.Task[None]] = None
        self._project_tasks: set[asyncio.Task[None]] = set()
        self._compliance_review_task: Optional[asyncio.Task[None]] = None
        self._pending_compliance_reviews: dict[str, dict[str, Any]] = {}
        self._review_evidence = ReviewEvidence()

        if not self._has_valid_access_token():
            await self.close(code=4403)
            return

        await self.accept()
        ensure_subprocess_support(asyncio.get_running_loop())
        self.bus = WebEventBus()
        self.session = await asyncio.to_thread(WebKerkovSession, self.bus)
        self.session.on_agent_report = self._start_next_turn
        self._drain_task = asyncio.create_task(self._drain_events())
        await self.session.initialize()

    async def _run_compliance_reviews(self, content: dict[str, Any]) -> None:
        assert self.session is not None
        await read_compliance_details(self.session, content, self._review_evidence)
        while self._pending_compliance_reviews:
            event_type = next(iter(self._pending_compliance_reviews))
            pending = self._pending_compliance_reviews.pop(event_type)
            await read_compliance_details(self.session, pending, self._review_evidence)

    async def disconnect(self, close_code: int) -> None:
        # Agents and task callbacks can finish while the first cleanup awaits.
        self._disconnecting = True
        if self.session is not None:
            # Before the first await, during which a running turn could read what
            # is queued, or end and start the next turn on it.
            self.session.discard_queue()
        project_tasks = tuple(self._project_tasks)
        for task in project_tasks:
            task.cancel()
        if project_tasks:
            await asyncio.gather(*project_tasks, return_exceptions=True)
        if self._lab_catalogs is not None:
            await self._lab_catalogs.close()
        if self._htb_task is not None:
            self._htb_task.cancel()
            await asyncio.gather(self._htb_task, return_exceptions=True)

        if self.session is not None:
            self.session.close()

        if self._browser_task is not None:
            self._browser_task.cancel()
            await asyncio.gather(self._browser_task, return_exceptions=True)

        if self._compliance_review_task is not None:
            self._compliance_review_task.cancel()
            await asyncio.gather(self._compliance_review_task, return_exceptions=True)

        engagement_tasks = tuple(self._engagement_tasks)
        for task in engagement_tasks:
            task.cancel()
        if engagement_tasks:
            await asyncio.gather(*engagement_tasks, return_exceptions=True)

        provider_tasks = tuple(self._provider_tasks)
        for task in provider_tasks:
            task.cancel()
        if provider_tasks:
            await asyncio.gather(*provider_tasks, return_exceptions=True)

        agent_tasks = tuple(self._agent_tasks)
        for task in agent_tasks:
            task.cancel()
        if agent_tasks:
            await asyncio.gather(*agent_tasks, return_exceptions=True)

        if self._message_task is not None and not self._message_task.done():
            self._message_task.cancel()
        if self._message_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._message_task

        try:
            if self.session is not None:
                await self.session.aclose()
        finally:
            if self._drain_task is not None:
                self._drain_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._drain_task

    async def receive(
        self,
        text_data: Optional[str] = None,
        bytes_data: Optional[bytes] = None,
        **kwargs: Any,
    ) -> None:
        # The base consumer lets an invalid-JSON, binary, or empty frame raise
        # out of decode_json, which tears the session down with an opaque 1011.
        # Fail these the same way receive_json fails a malformed object.
        if self.bus is None:
            return
        if text_data is None:
            self.bus.emit("error", {"detail": "WebSocket messages must be text JSON."})
            return
        try:
            content = json.loads(text_data)
        except ValueError:
            self.bus.emit("error", {"detail": "WebSocket messages must be valid JSON."})
            return
        await self.receive_json(content, **kwargs)

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        if self.bus is None or self.session is None:
            return
        if not isinstance(content, dict):
            self.bus.emit("error", {"detail": "WebSocket messages must be objects."})
            return

        event_type = content.get("type")
        if not isinstance(event_type, str):
            self.bus.emit(
                "error", {"detail": "Unsupported event type. Expected a string."}
            )
            return

        if event_type in LAB_CATALOG_REQUESTS:
            self._lab_catalogs = self.session.lab_controls.catalogs
            self._lab_catalogs.request(content)
            return

        if event_type in LAB_REQUESTS:
            self.session.lab_controls.request(
                content,
                busy=(
                    self._engagement_mutation_pending()
                    or self._provider_mutation_pending()
                    or (
                        event_type != "lab.status"
                        and self._message_task is not None
                        and not self._message_task.done()
                    )
                ),
            )
            return

        if event_type in ("htb.status", "htb.configure"):
            if self._htb_task is not None and not self._htb_task.done():
                self._reject_htb_request(
                    content, "An HTB request is still running. Wait and retry."
                )
                return
            self._htb_task = asyncio.create_task(self._handle_htb_message(content))
            return

        if event_type == "user.message.stop":
            self._stop_message(content)
            return

        if event_type == "queue.action":
            self._change_queue(content)
            return

        if event_type in ("browser.preview", "browser.action"):
            if self._engagement_mutation_pending():
                self.session.browser.reject(content, "Wait for the engagement to open.")
            elif self._browser_task is not None and not self._browser_task.done():
                self.session.browser.reject(
                    content, "A browser request is still running. Wait and retry."
                )
            else:
                self._browser_task = asyncio.create_task(
                    self.session.browser.handle(content)
                )
            return

        if event_type in ENGAGEMENT_REQUESTS:
            if len(self._engagement_tasks) >= 4 or self._engagement_mutation_pending():
                self.bus.emit(
                    "engagement.error",
                    {
                        "request_id": content.get("request_id", ""),
                        "operation": event_type.removeprefix("engagement."),
                        "detail": "Engagement requests are still running. Wait and retry.",
                    },
                )
                return
            task = asyncio.create_task(
                self.session.handle_engagement_message(
                    content,
                    message_pending=(
                        self._provider_mutation_pending()
                        or (
                            self._message_task is not None
                            and not self._message_task.done()
                        )
                    ),
                )
            )
            self._engagement_tasks.add(task)
            task.add_done_callback(self._engagement_tasks.discard)
            if event_type in {"engagement.resume", "engagement.new"}:
                self._engagement_mutation_task = task
                task.add_done_callback(self._start_next_turn)
            return

        if event_type in AGENT_REQUESTS:
            if self._engagement_mutation_pending():
                self.session.agents.reject(content, "Wait for the engagement to open.")
                return
            if len(self._agent_tasks) >= MAX_AGENT_REQUESTS:
                self.session.agents.reject(
                    content, "Agent requests are still running. Wait and retry."
                )
                return
            task = asyncio.create_task(self.session.handle_agent_message(content))
            self._agent_tasks.add(task)
            task.add_done_callback(self._agent_tasks.discard)
            return

        if event_type == "provider.login_cancel":
            await self.session.handle_provider_message(content)
            return

        if event_type in PROVIDER_REQUESTS:
            if len(self._provider_tasks) >= MAX_PROVIDER_REQUESTS or (
                event_type in PROVIDER_MUTATIONS
                and (
                    self._provider_mutation_pending()
                    or self._engagement_mutation_pending()
                )
            ):
                self._reject_provider_request(
                    content, "A provider request is still running. Wait and retry."
                )
                return
            if event_type == "provider.login":
                try:
                    self.session.providers.codex_login.reserve(content)
                except ProviderSelectionError as exc:
                    self._reject_provider_request(content, str(exc))
                    return
            task = asyncio.create_task(
                self._handle_provider_message(
                    content,
                    message_pending=(
                        self._engagement_mutation_pending()
                        or (
                            self._message_task is not None
                            and not self._message_task.done()
                        )
                    ),
                )
            )
            self._provider_tasks.add(task)
            task.add_done_callback(self._provider_tasks.discard)
            if event_type in PROVIDER_MUTATIONS:
                self._provider_mutation_task = task
                task.add_done_callback(self._start_next_turn)
            return

        if event_type in (
            "inventory.list",
            "inventory.save",
            "inventory.evidence",
            "inventory.profile",
            "inventory.ssh_access",
            "inventory.profile_evidence",
        ):
            await self.session.handle_inventory_message(
                content,
                message_pending=(
                    self._provider_mutation_pending()
                    or self._engagement_mutation_pending()
                    or (
                        self._message_task is not None and not self._message_task.done()
                    )
                ),
            )
            return

        if event_type in {
            "compliance.projects",
            "compliance.project.validate",
            "compliance.project.cached",
            "compliance.custom.save",
            "compliance.fixes",
            "compliance.fix.review",
        }:
            if event_type == "compliance.custom.save" and (
                self._engagement_mutation_pending()
                or self._provider_mutation_pending()
                or (self._message_task is not None and not self._message_task.done())
            ):
                self.bus.emit(
                    event_type,
                    {
                        "context_id": content.get("context_id"),
                        "request_id": content.get("request_id"),
                        "detail": "Wait for current work to finish and try again.",
                    },
                )
                return
            if len(self._project_tasks) >= 2:
                self.bus.emit(
                    event_type,
                    {
                        "context_id": content.get("context_id"),
                        "request_id": content.get("request_id"),
                        "detail": "A project request is still running. Wait and retry.",
                    },
                )
                return
            task = asyncio.create_task(read_projects(self.session, content))
            self._project_tasks.add(task)
            task.add_done_callback(self._project_tasks.discard)
            return

        if event_type == "compliance.list":
            await list_runs(self.session, content)
            return

        if event_type == "compliance.evidence":
            await read_evidence(self.session, content)
            return

        if event_type in (
            "compliance.ansible.check",
            "compliance.docker.check",
            "compliance.control",
            "compliance.controls",
            "compliance.datastream.inspect",
            "compliance.fix.plan",
            "compliance.export",
        ):
            request_id = content.get("request_id")
            if (
                not isinstance(request_id, str)
                or not 1 <= len(request_id) <= MAX_MESSAGE_ID_CHARS
                or content.get("context_id") != self.session.inventory.context_id
            ):
                return
            if event_type == "compliance.docker.check":
                # Another review can delay execution until after a new run starts.
                self.session.docker_recheck = DockerRecheck(request_id)
            if (
                self._compliance_review_task is not None
                and not self._compliance_review_task.done()
            ):
                self._pending_compliance_reviews[event_type] = content
            else:
                self._compliance_review_task = asyncio.create_task(
                    self._run_compliance_reviews(content)
                )
            return

        if event_type in ("scripts.list", "scripts.read"):
            await self.session.handle_scripts_message(content)
            return

        # Read-only and served from memory, so it needs neither the message lock
        # nor a task: status shows mid-run too.
        if event_type in MCP_REQUESTS:
            handle_mcp_message(self.session, content)
            return

        # Unlike /approval this bypasses the message lock, so the operator can
        # loosen or tighten gating while a run is waiting on approvals.
        if event_type == "settings.approval":
            approval_mode = content.get("approval_mode")
            if not isinstance(approval_mode, str):
                self.bus.emit("error", {"detail": "Invalid approval mode."})
                return
            if self._engagement_mutation_pending():
                self.bus.emit(
                    "error",
                    {"detail": "Wait for the engagement to open."},
                )
                return
            self.session.set_approval_mode(approval_mode)
            return

        if event_type == "approval.response":
            approval_id = content.get("approval_id")
            decision = content.get("decision")
            user_message = content.get("user_message")
            if (
                not isinstance(approval_id, str)
                or not approval_id
                or len(approval_id) > MAX_MESSAGE_ID_CHARS
                or not isinstance(decision, str)
                or decision not in APPROVAL_DECISIONS
                or (user_message is not None and not isinstance(user_message, str))
                or (
                    isinstance(user_message, str)
                    and len(user_message) > MAX_USER_NOTE_CHARS
                )
            ):
                self.bus.emit(
                    "approval.rejected",
                    {
                        "approval_id": (
                            approval_id if isinstance(approval_id, str) else ""
                        ),
                        "detail": "Invalid approval response.",
                    },
                )
                return

            handled = self.session.resolve_approval(
                approval_id,
                decision,
                user_message,
            )
            if not handled:
                self.bus.emit(
                    "approval.rejected",
                    {
                        "approval_id": approval_id,
                        "detail": "Approval response did not match an active request.",
                    },
                )
            else:
                self.bus.emit(
                    "approval.resolved",
                    {"approval_id": approval_id, "decision": decision},
                )
            return

        # Like approvals, an answer must get through while the run holds the lock.
        if event_type == "elicitation.response":
            elicitation_id = content.get("elicitation_id")
            action = content.get("action")
            if (
                not isinstance(elicitation_id, str)
                or not 1 <= len(elicitation_id) <= MAX_MESSAGE_ID_CHARS
                or not isinstance(action, str)
            ):
                self.bus.emit("error", {"detail": "Invalid request-for-input reply."})
                return
            self.session.elicitations.resolve(
                elicitation_id, action, content.get("answers")
            )
            return

        project_preparation = event_type == "compliance.project.prepare"
        if (
            event_type not in {"user.message", "compliance.run"}
            and not project_preparation
        ):
            self.bus.emit(
                "error", {"detail": f"Unsupported event type: {event_type!r}"}
            )
            return

        raw_message = (
            "Prepare profile project" if project_preparation else content.get("message")
        )
        message_id = content.get("message_id")
        if message_id is None:
            message_id = uuid.uuid4().hex
        if (
            not isinstance(message_id, str)
            or not message_id
            or len(message_id) > MAX_MESSAGE_ID_CHARS
        ):
            self._reject_message("Invalid message ID.", "")
            return
        if not isinstance(raw_message, str):
            self._reject_message("Message must be a string.", message_id)
            return
        if len(raw_message) > MAX_USER_MESSAGE_CHARS:
            self._reject_message(
                f"Message exceeds the {MAX_USER_MESSAGE_CHARS:,}-character limit.",
                message_id,
            )
            return

        message = raw_message.strip()
        if not message:
            self._reject_message("Message cannot be empty.", message_id)
            return
        workflow = event_type == "compliance.run" or project_preparation
        if workflow and content.get("context_id") != self.session.inventory.context_id:
            self._reject_message(
                "This engagement changed. Refresh and retry.", message_id
            )
            return
        running = self._turn_running()
        if running and workflow:
            self._reject_message("Kerkov is already working on a message.", message_id)
            return
        if not running and self._engagement_mutation_pending():
            self._reject_message("Wait for the engagement to open.", message_id)
            return
        if not running and self._provider_mutation_pending():
            self._reject_message("Wait for provider changes to finish.", message_id)
            return

        if workflow:
            self._begin_message(
                message,
                message_id,
                workflow=True,
                project_preparation=project_preparation,
                project_request=content.get("project_request"),
                workflow_request=content.get("workflow_request"),
            )
            return
        queue = self.session.message_queue
        is_command = web_command(message) is not None or is_prompt_command(message)
        # A command runs past a held queue: the operator may need it before
        # sending the rest.
        if running or queue.ready or (len(queue) and not is_command):
            self._queue_message(message, message_id, is_command)
        else:
            self._begin_message(message, message_id)

    def _begin_message(
        self,
        message: str,
        message_id: str,
        *,
        queued: bool = False,
        workflow: bool = False,
        **request: Any,
    ) -> None:
        assert self.bus is not None and self.session is not None
        # Reserve the interrupt before scheduling work: a Stop arriving before
        # the message coroutine starts must still belong to this exact turn.
        interrupt = EventInterrupt()
        self._active_message_id = message_id
        self._reports_paused = False
        self._workflow_running = workflow
        command = None if workflow else web_command(message)
        stoppable = command in (None, STOPPABLE_COMMAND)
        self._message_interrupt = interrupt if stoppable else None
        details = {
            "message_id": message_id,
            "stoppable": stoppable,
            "typed_command": command is not None,
        }
        if queued:
            request["queued"] = True
            self.bus.emit("queue.turn", {**details, "message": message})
        else:
            if command == "clear" and len(self.session.message_queue):
                entries = self.session.message_queue.entries
                request["leaves_behind"] = frozenset(entry.id for entry in entries)
            self.bus.emit("user.message.accepted", details)
        self._message_task = asyncio.create_task(
            self._handle_user_message(
                message, message_id, interrupt, workflow=workflow, **request
            )
        )
        self._message_task.add_done_callback(self._start_next_turn)

    def _queue_message(self, message: str, message_id: str, is_command: bool) -> None:
        assert self.bus is not None and self.session is not None
        queue = self.session.message_queue
        if len(queue) >= MAX_QUEUED_MESSAGES:
            self._reject_message(
                f"The queue is full ({MAX_QUEUED_MESSAGES} messages). "
                "Remove one, or wait for the next to be sent.",
                message_id,
            )
            return
        entry = queue.add(message, is_command=is_command)
        self.bus.emit(
            "user.message.queued", {"message_id": message_id, "entry_id": entry.id}
        )
        self._start_next_turn()

    def _change_queue(self, content: dict[str, Any]) -> None:
        if self.bus is None or self.session is None:
            return
        queue = self.session.message_queue
        action = content.get("action")
        entry_id = content.get("entry_id")
        detail = "That message was already sent."
        if (
            not isinstance(entry_id, str)
            or not isinstance(action, str)
            or action not in QUEUE_ACTIONS
        ):
            done, detail = False, "Invalid queue action."
        elif action == "send_now" and self._turn_running() and self._workflow_running:
            done = False
            detail = (
                "Send now is unavailable during a compliance run. "
                "Queued messages go out when it ends."
            )
        elif action == "send_now":
            done = queue.send_now(entry_id)
        elif action == "resume":
            done = (
                not self._turn_running()
                and not self._engagement_mutation_pending()
                and not self._provider_mutation_pending()
                and queue.resume(entry_id)
            )
            detail = (
                "The conversation changed. Review waiting messages before resuming."
            )
        elif action == "top":
            done = queue.move_to_top(entry_id)
        else:
            entry = queue.remove(entry_id)
            done = entry is not None
            if entry is not None and action == "edit":
                self.bus.emit(
                    "queue.edited", {"entry_id": entry.id, "message": entry.text}
                )
        if not done:
            self.bus.emit(
                "queue.rejected",
                {
                    "entry_id": entry_id if isinstance(entry_id, str) else "",
                    "detail": detail,
                },
            )
        elif action in {"send_now", "resume"}:
            self._start_next_turn()

    def _turn_running(self) -> bool:
        return self._message_task is not None and not self._message_task.done()

    def _start_next_turn(self, _task: Any = None) -> None:
        """Start on a queued message, else on finished agents, if nothing runs.

        Called when either arrives and again when the work that kept the
        conversation busy ends. A turn on a queued message delivers the reports
        too, so the two never start one each.
        """
        if (
            self._disconnecting
            or self.bus is None
            or self.session is None
            or self._turn_running()
            or self._engagement_mutation_pending()
            or self._provider_mutation_pending()
        ):
            return
        entry = self.session.message_queue.take_next()
        if entry is not None:
            self._begin_message(entry.text, entry.id, queued=True)
            return
        if self._reports_paused:
            return
        agents = self.session.claim_agent_reports()
        if not agents:
            return
        message_id = uuid.uuid4().hex
        interrupt = EventInterrupt()
        self._active_message_id = message_id
        self._message_interrupt = interrupt
        self._workflow_running = False
        self.bus.emit("agent.turn", {"message_id": message_id, "agents": agents})
        self._message_task = asyncio.create_task(
            self._handle_agent_reports(message_id, interrupt)
        )
        self._message_task.add_done_callback(self._start_next_turn)

    async def _handle_agent_reports(
        self, message_id: str, interrupt: EventInterrupt
    ) -> None:
        assert self.session is not None
        try:
            await self.session.handle_agent_reports(interrupt)
        finally:
            self._finish_turn(message_id, interrupt)

    def _stop_message(self, content: dict[str, Any]) -> None:
        if self.bus is None or self.session is None:
            return
        message_id = content.get("message_id")
        valid_id = (
            isinstance(message_id, str)
            and bool(message_id)
            and len(message_id) <= MAX_MESSAGE_ID_CHARS
        )
        interrupt = self._message_interrupt
        if not valid_id:
            detail = "Invalid message ID."
        elif (
            self._message_task is None
            or self._message_task.done()
            or message_id != self._active_message_id
        ):
            detail = "Stop did not match an active message."
        elif interrupt is None:
            detail = "This command cannot be stopped."
        else:
            if not interrupt.interrupt_requested.is_set():
                interrupt.interrupt_requested.set()
                self.session.message_queue.hold()
                self.session.approvals.cancel_all(
                    reason="Run stopped by user before approval."
                )
                self.session.elicitations.cancel_all(
                    reason="Run stopped by user before an answer."
                )
            self.bus.emit("user.message.stopping", {"message_id": message_id})
            return
        self.bus.emit(
            "user.message.stop_rejected",
            {"message_id": message_id if valid_id else "", "detail": detail},
        )

    def _engagement_mutation_pending(self) -> bool:
        return (
            self._engagement_mutation_task is not None
            and not self._engagement_mutation_task.done()
        )

    def _provider_mutation_pending(self) -> bool:
        return (
            self._provider_mutation_task is not None
            and not self._provider_mutation_task.done()
        ) or bool(self.session and self.session.providers.switching)

    def _reject_provider_request(self, content: dict[str, Any], detail: str) -> None:
        if self.bus is None:
            return
        request_id = content.get("request_id")
        valid_id = (
            isinstance(request_id, str)
            and REQUEST_ID_PATTERN.fullmatch(request_id) is not None
        )
        self.bus.emit(
            "provider.selection_error",
            {
                "request_id": request_id if valid_id else "",
                "operation": content["type"].removeprefix("provider."),
                "detail": detail,
            },
        )

    def _reject_htb_request(self, content: dict[str, Any], detail: str) -> None:
        request_id = content.get("request_id")
        valid_id = isinstance(request_id, str) and REQUEST_ID_PATTERN.fullmatch(
            request_id
        )
        self.bus.emit(
            "htb.error",
            {"request_id": request_id if valid_id else "", "detail": detail},
        )

    async def _handle_htb_message(self, content: dict[str, Any]) -> None:
        try:
            await handle_htb_message(self.session, content)
        except Exception:
            self._reject_htb_request(content, "The HTB request failed. Please retry.")

    async def _handle_provider_message(
        self, content: dict[str, Any], *, message_pending: bool
    ) -> None:
        if self.session is None:
            return
        try:
            await self.session.handle_provider_message(
                content, message_pending=message_pending
            )
        except Exception:
            self._reject_provider_request(
                content, "The provider request failed. Please retry."
            )

    async def _handle_user_message(
        self,
        message: str,
        message_id: str,
        interrupt: EventInterrupt,
        *,
        workflow: bool = False,
        project_preparation: bool = False,
        project_request: Any = None,
        workflow_request: Optional[dict[str, Any]] = None,
        **options: Any,
    ) -> None:
        session = self.session
        bus = self.bus
        if session is None or bus is None:
            return
        try:
            if project_preparation:
                await session.handle_project_preparation(
                    project_request, message_id, interrupt
                )
            elif workflow:
                if workflow_request is not None:
                    options["workflow_request"] = workflow_request
                await session.handle_user_message(
                    message, interrupt=interrupt, workflow_id=message_id, **options
                )
            else:
                await session.handle_user_message(
                    message, interrupt=interrupt, message_id=message_id, **options
                )
        finally:
            self._finish_turn(message_id, interrupt)

    def _finish_turn(self, message_id: str, interrupt: EventInterrupt) -> None:
        self._active_message_id = None
        self._message_interrupt = None
        stopped = interrupt.interrupt_requested.is_set()
        self._reports_paused = stopped
        if self.bus is not None:
            self.bus.emit(
                "user.message.complete",
                {"message_id": message_id, "stopped": stopped},
            )

    def _reject_message(self, detail: str, message_id: str) -> None:
        if self.bus is None:
            return
        self.bus.emit(
            "user.message.rejected",
            {"message_id": message_id, "detail": detail},
        )

    def _has_valid_access_token(self) -> bool:
        cookies = self.scope.get("cookies")
        if not isinstance(cookies, dict):
            return False
        token = cookies.get(settings.KERKOV_WEB_ACCESS_COOKIE_NAME)
        if not isinstance(token, str):
            return False
        return secrets.compare_digest(token, settings.KERKOV_WEB_ACCESS_TOKEN)

    async def _drain_events(self) -> None:
        bus = self.bus
        if bus is None:
            return
        while True:
            for frame in _event_frames(await bus.next_event()):
                await self.send(text_data=frame)
