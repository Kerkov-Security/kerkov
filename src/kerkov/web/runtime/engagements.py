"""Saved conversation navigation for the local web console."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
import weakref
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, Container

from kerkov.context.history_fit import saved_history_fits
from kerkov.core.conversation_engine import formatted_tool_result_success
from kerkov.core.engagement.engagement_restore import (
    restored_setting,
    restored_workflow,
)
from kerkov.core.engagement.engagement_store import (
    EngagementSnapshot,
    EngagementStore,
    Engangement,
)
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import ApprovalRulesEngine
from kerkov.core.session.modes import ModeType
from kerkov.core.session.system_prompt import sync_mode_prompt
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import apply_verbosity_to_system_prompt
from kerkov.core.training.review import (
    FEEDBACK,
    ReviewError,
    rateable_turns,
    run_action,
    usage_path,
)
from kerkov.models.basic_models import Message
from kerkov.providers.replay import is_missing_tool_result, replay_tool_calls
from kerkov.routing.measurement import load_token_snapshot
from kerkov.tools import tool_groups as groups
from kerkov.tools.browser.local_browser_tool import without_local_browser_tools
from kerkov.tools.tool_suite import unoffered_tools
from kerkov.web.runtime.compliance import compliance_readiness
from kerkov.web.runtime.markdown_html import render_markdown
from kerkov.web.runtime.provider_history import HISTORY_TOO_LARGE
from kerkov.web.runtime.providers import (
    PROVIDER_REQUEST_TIMEOUT_SECONDS,
    REQUEST_ID_PATTERN,
    ProviderSelectionError,
)

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession

logger = logging.getLogger(__name__)

ENGAGEMENT_REQUESTS = {
    "engagement.list",
    "engagement.resume",
    "engagement.new",
    "engagement.history",
    "engagement.training",
}
ENGAGEMENT_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
PAGE_SIZE = 20
HISTORY_PAGE_SIZE = 50
HISTORY_PAGE_CHARS = 64_000
MESSAGE_PREVIEW_CHARS = 8_000
MAX_TRANSCRIPT_BYTES = 20 * 1024 * 1024


class EngagementRequestError(ValueError):
    """A safe user-facing navigation failure."""


class WebEngagements:
    """List saved roots and replace a session only after validating a candidate."""

    _owners: weakref.WeakValueDictionary[str, WebKerkovSession] = (
        weakref.WeakValueDictionary()
    )

    def __init__(self, session: WebKerkovSession) -> None:
        self.session = session
        self.context_id = uuid.uuid4().hex
        self._claimed: str | None = None
        self._history_messages: list[Message] = []
        self._rateable: Container[str | None] = ()
        self._tool_names: dict[int, str] = {}

    def _is_closed(self) -> bool:
        """Read lifecycle state afresh after awaited disk and cleanup operations."""
        return self.session._closed

    def _key(self, engagement_id: str) -> str:
        return str(self.session.engagement_store.store_dir.resolve() / engagement_id)

    def claim(self, engagement_id: str) -> None:
        key = self._key(engagement_id)
        owner = self._owners.get(key)
        if owner is not None and owner is not self.session and not owner._closed:
            raise EngagementRequestError(
                "This engagement is open in another browser session."
            )
        self._owners[key] = self.session
        self._claimed = key

    def release(self) -> None:
        if self._claimed and self._owners.get(self._claimed) is self.session:
            del self._owners[self._claimed]
        self._claimed = None

    def reset(self) -> None:
        self.release()
        self._history_messages = []
        self._rateable = ()
        self._tool_names = {}
        self.context_id = uuid.uuid4().hex

    def _emit(self, event: str, payload: dict[str, Any]) -> None:
        if not self.session._closed:
            self.session.bus.emit(event, {**payload, "context_id": self.context_id})

    async def handle(
        self, content: dict[str, Any], *, message_pending: bool = False
    ) -> None:
        if self.session._closed:
            return
        request_id = content.get("request_id")
        operation = str(content.get("type", "")).removeprefix("engagement.")
        if not isinstance(request_id, str) or not REQUEST_ID_PATTERN.fullmatch(
            request_id
        ):
            self._emit(
                "engagement.error",
                {
                    "request_id": "",
                    "operation": operation,
                    "detail": "Invalid engagement request ID.",
                },
            )
            return
        try:
            if operation == "list":
                await self._list(content, request_id)
                return
            if content.get("context_id") != self.context_id:
                raise EngagementRequestError(
                    "The session changed. Refresh engagements and retry."
                )
            if operation == "history":
                before = content.get("before")
                if type(before) is not int or not 0 < before <= len(
                    self._history_messages
                ):
                    raise EngagementRequestError("Invalid conversation page.")
                self._emit(
                    "engagement.history",
                    {"request_id": request_id, **self._history(before)},
                )
                return
            if operation not in {"resume", "new", "training"}:
                raise EngagementRequestError("Unsupported engagement operation.")
            session = self.session
            if (
                message_pending
                or session._lock.locked()
                or session.agent_supervisor.active()
            ):
                raise EngagementRequestError(
                    "Wait for the current message, provider change, and agents to finish."
                )
            async with session._lock:
                if operation == "training":
                    await self._training(content, request_id)
                elif operation == "new":
                    await session._handle_web_command("/clear", session.bus)
                    self._emit(
                        "engagement.started",
                        {"request_id": request_id, "engagement_id": None},
                    )
                else:
                    await self._resume(content.get("engagement_id"), request_id)
        except (EngagementRequestError, ReviewError) as exc:
            self._emit(
                "engagement.error",
                {"request_id": request_id, "operation": operation, "detail": str(exc)},
            )
        except Exception:
            logger.exception("Saved engagement request failed")
            self._emit(
                "engagement.error",
                {
                    "request_id": request_id,
                    "operation": operation,
                    "detail": "The saved engagement could not be opened. Refresh and retry.",
                },
            )

    async def _training(self, content: dict[str, Any], request_id: str) -> None:
        action = content.get("action")
        value = content.get("value", "")
        turn_id = content.get("turn_id", "")
        if (
            not isinstance(action, str)
            or not isinstance(value, str)
            or not isinstance(turn_id, str)
            or (action in FEEDBACK and not re.fullmatch("[0-9a-f]{32}", turn_id))
        ):
            raise EngagementRequestError("Invalid training request.")
        result = await asyncio.to_thread(
            run_action,
            self.session.engagement_store,
            tuple(self.session.conversation_history),
            action,
            value,
            turn_id=turn_id,
        )
        self._emit("engagement.training", {"request_id": request_id, **asdict(result)})

    async def _list(self, content: dict[str, Any], request_id: str) -> None:
        query = content.get("query", "")
        offset = content.get("offset", 0)
        if not isinstance(query, str) or len(query) > 200:
            raise EngagementRequestError("Search must be at most 200 characters.")
        if type(offset) is not int or not 0 <= offset <= 1_000_000:
            raise EngagementRequestError("Invalid engagement page.")
        # Read the preceding row in the same sorted listing as the new page.
        overlap = 1 if offset else 0
        rows = await asyncio.to_thread(
            self.session.engagement_store.list_engagements,
            PAGE_SIZE + 1 + overlap,
            kind="conversation",
            query=query,
            offset=offset - overlap,
        )
        previous_id = rows.pop(0).id if offset and rows else None
        active = self.session.inventory.engagement_id
        self._emit(
            "engagement.list",
            {
                "request_id": request_id,
                "query": query,
                "offset": offset,
                "previous_id": previous_id,
                "next_offset": offset + PAGE_SIZE if len(rows) > PAGE_SIZE else None,
                "active_id": active,
                "engagements": [
                    {
                        "id": row.id,
                        "summary": row.summary[:240],
                        "mode": row.mode[:40],
                        "model": row.model[:256],
                        "updated_at": row.updated_at_utc,
                        "message_count": row.message_count,
                        "approval_mode": row.approval_mode,
                        "in_use": self._owners.get(self._key(row.id))
                        not in (None, self.session),
                    }
                    for row in rows[:PAGE_SIZE]
                ],
            },
        )

    def _load(self, engagement_id: Any) -> tuple[EngagementStore, EngagementSnapshot]:
        if not isinstance(engagement_id, str) or not ENGAGEMENT_ID_PATTERN.fullmatch(
            engagement_id
        ):
            raise EngagementRequestError("Invalid engagement ID.")
        store = EngagementStore(self.session.engagement_store.store_dir)
        path = store.store_dir / f"{engagement_id}.jsonl"
        if path.is_symlink() or path.resolve().parent != store.store_dir.resolve():
            raise EngagementRequestError("Invalid engagement path.")
        if not path.is_file():
            raise EngagementRequestError(
                "This engagement no longer exists. Refresh the list."
            )
        if path.stat().st_size > MAX_TRANSCRIPT_BYTES:
            raise EngagementRequestError(
                "This engagement is too large for the web console. Open it in the CLI."
            )
        snapshot = store.read_snapshot(engagement_id)
        if snapshot is None or snapshot.engagement.metadata.id != engagement_id:
            raise EngagementRequestError("The saved engagement has invalid metadata.")
        engagement = snapshot.engagement
        if (
            engagement.metadata.kind != "conversation"
            or engagement.metadata.parent_engagement_id
        ):
            raise EngagementRequestError(
                "Only saved conversations can be resumed here."
            )
        if not engagement.messages or engagement.messages[0].role != "system":
            raise EngagementRequestError(
                "The saved conversation has no system context."
            )
        return store, snapshot

    async def _resume(self, engagement_id: Any, request_id: str) -> None:
        session = self.session
        if engagement_id == session.inventory.engagement_id:
            raise EngagementRequestError("This engagement is already open.")
        store, snapshot = await asyncio.to_thread(self._load, engagement_id)
        engagement = snapshot.engagement
        metadata = engagement.metadata
        try:
            mode = restored_setting(
                ModeType,
                metadata.mode,
                metadata.id,
                "mode",
                by_name=True,
            )
            verbosity = restored_setting(
                Verbosity, metadata.verbosity, metadata.id, "verbosity"
            )
            approval = restored_setting(
                ApprovalMode, metadata.approval_mode, metadata.id, "approval mode"
            )
            restored_workflow(metadata.workflow, metadata.id)
        except Exception:
            raise EngagementRequestError(
                "This engagement records settings this version cannot restore."
            ) from None
        # Prepare disk state before retiring the current conversation. No completion
        # call or transcript rewrite is required just to open a saved session.
        workspace = session.workspace_manager.path_for_engagement(metadata.id)
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
        try:
            workspace_rules = await asyncio.to_thread(
                ApprovalRulesEngine.from_file, workspace / "approvals.yaml"
            )
        except ValueError as exc:
            raise EngagementRequestError(
                "This engagement has invalid workspace approvals.yaml rules. "
                "Fix that file before resuming; your current conversation is unchanged."
            ) from exc
        if self._is_closed():
            return
        key = self._key(metadata.id)
        owner = self._owners.get(key)
        if owner is not None and owner is not session and not owner._closed:
            raise EngagementRequestError(
                "This engagement is open in another browser session."
            )
        # Reserve the candidate across the await that settles old observers.
        self._owners[key] = session
        try:
            apply_verbosity_to_system_prompt(engagement.messages, verbosity)
            sync_mode_prompt(
                engagement.messages,
                session.mode_manager.get_mode(mode),
                {tool.name for tool in session.tools},
                session.skill_manager.get_catalog_summary(),
                session.agent_manager.get_index_summary(unoffered_tools(session.tools)),
                verbosity,
            )
            try:
                await asyncio.wait_for(
                    self._validate_history(engagement),
                    timeout=PROVIDER_REQUEST_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                raise EngagementRequestError(
                    "Checking the saved conversation against the current model timed "
                    "out. Your current conversation is unchanged. Retry or choose "
                    "another model."
                ) from None
            restored = await asyncio.to_thread(
                load_token_snapshot, store.store_dir, metadata.id
            )
            try:
                rateable = await asyncio.to_thread(
                    rateable_turns, engagement.messages, usage_path(store, metadata.id)
                )
            except OSError:
                # A readable conversation can still open without rating controls.
                rateable = {}
            try:
                await asyncio.to_thread(store.select_snapshot, snapshot)
            except (OSError, ValueError) as exc:
                raise EngagementRequestError(
                    "The saved conversation changed or became unavailable. "
                    "Your current conversation is unchanged. Refresh and retry."
                ) from exc
            if self._is_closed():
                return
            warning = await session._retire_engagement()
            if self._is_closed():
                return
            session.engagement_store = store
            self.claim(metadata.id)
            # The supervisor and delegate tool must capture the newly loaded store.
            await session._reset_agents()
            if self._is_closed():
                return
            session.approvals.cancel_all()
            session.approval_strategy.clear_session_rules()
            session.mode_manager.switch_mode(mode)
            session.verbosity_manager.set(verbosity)
            session.approval_mode_manager.set(approval)
            session.conversation_history = engagement.messages
            self._history_messages = list(session.conversation_history)
            self._rateable = frozenset(rateable)
            self._tool_names = _tool_call_names(self._history_messages)
            session.token_tracker.restore(restored)
            session.compactor = None
            session.compaction_warning_shown = False
            session.workspace_path = workspace
            session.approval_strategy.set_workspace(
                workspace, rules=workspace_rules.file_rules
            )
            session._open_knowledge_base(metadata.id)
            session.inventory.engagement_id = metadata.id
            session.scripts.engagement_id = metadata.id
            self._emit(
                "engagement.resumed",
                {
                    "request_id": request_id,
                    "engagement_id": metadata.id,
                    "mode": mode.value,
                    "mode_name": session.mode_manager.current_mode.name,
                    "approval_mode": approval.value,
                    "verbosity": verbosity.value,
                    "saved_model": metadata.model,
                    "token_usage": asdict(restored),
                    "workflow": session.engagement_store.workflow,
                    "compliance": compliance_readiness(session),
                    **self._history(),
                },
            )
            if warning:
                session.bus.emit("log.warning", {"message": warning})
        finally:
            if self._claimed != key and self._owners.get(key) is session:
                del self._owners[key]

    async def _validate_history(self, engagement: Engangement) -> None:
        """Reject history that cannot fit before retiring the current conversation."""
        session = self.session
        provider = session.provider
        if provider is None:
            # Selecting a provider later validates the installed history through
            # the same preparation helper before activating the selected model.
            return
        try:
            max_context, max_output = await session.providers._candidate_limits(
                provider
            )
            if self._is_closed():
                return
            fits = await saved_history_fits(
                engagement,
                tools=groups.visible_tools(
                    without_local_browser_tools(session.tools),
                    engagement.metadata.loaded_tools,
                ),
                config=session.config,
                store_dir=session.engagement_store.store_dir,
                max_context=max_context,
                max_output=max_output,
                continuation=session.continuation_manager.current,
            )
        except ProviderSelectionError as exc:
            raise EngagementRequestError(str(exc)) from None
        if not fits:
            raise EngagementRequestError(HISTORY_TOO_LARGE)

    def _history(self, before: int | None = None) -> dict[str, Any]:
        history = self._history_messages
        cursor = len(history) if before is None else before
        rows: list[dict[str, Any]] = []
        remaining = HISTORY_PAGE_CHARS
        while cursor > 0:
            message = history[cursor - 1]
            if (
                message.context_only
                or message.role not in {"user", "assistant", "tool"}
                or not message.content
                or (
                    message.role != "tool"
                    and not message.partial
                    and message.content.isspace()
                )
            ):
                cursor -= 1
                continue
            # An earlier page needs at least one visible message.
            if len(rows) >= HISTORY_PAGE_SIZE:
                break
            text = message.content[:MESSAGE_PREVIEW_CHARS]
            row: dict[str, Any] = {
                "role": message.role,
                "content": text,
                "truncated": len(text) < len(message.content),
                "partial": message.partial,
            }
            if message.role == "tool":
                row["status"] = _tool_status(message.content)
                name = self._tool_names.get(cursor - 1)
                if name is not None:
                    row["tool_name"] = name
            if message.role == "assistant":
                if message.turn_id in self._rateable:
                    row["turn_id"] = message.turn_id
                html = render_markdown(text)
                # Rendering can grow a bounded preview past a whole page; such a
                # row stays plain text so it still fits and the cursor advances.
                if len(text) + len(html) <= HISTORY_PAGE_CHARS:
                    row["html"] = html
            size = len(text) + len(row.get("html", "")) + len(row.get("tool_name", ""))
            if size > remaining:
                break
            cursor -= 1
            remaining -= size
            rows.append(row)
        return {"messages": list(reversed(rows)), "before": cursor or None}


def _tool_call_names(history: list[Message]) -> dict[int, str]:
    """Name each tool result by the call it answers in the preceding assistant turn."""
    names: dict[int, str] = {}
    batch: dict[str, str] = {}
    for index, message in enumerate(history):
        if message.role == "assistant":
            batch = {
                call.call_id: call.name
                for call in replay_tool_calls(message.raw_blocks)
            }
        elif message.role != "tool":
            batch = {}
        elif message.call_id in batch:
            names[index] = batch[message.call_id]
    return names


def _tool_status(content: str) -> str:
    """Classify a saved tool message for the console's activity view."""
    if is_missing_tool_result(content):
        return "unknown"
    success = formatted_tool_result_success(content)
    if success is None:
        # Denied, skipped, interrupted, unknown-tool and bad-argument notices.
        return "not_completed"
    return "succeeded" if success else "failed"
