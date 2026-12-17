"""Put an MCP server's mid-call request for input in front of the browser operator.

Answers pass from the socket to the server only: they are never emitted back,
logged or added to the conversation.
"""

from __future__ import annotations

import asyncio
import urllib.parse
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from kerkov.core.mcp.elicitation import (
    ElicitationField,
    ElicitationRequest,
    ElicitationResponse,
    Elicitor,
    check_field,
    coerce_answer,
)
from kerkov.web.runtime.events import WebEventBus

ELICITATION_ACTIONS = frozenset({"accept", "decline", "cancel"})
MAX_ANSWER_CHARS = 4_000


@dataclass
class _Pending:
    request: ElicitationRequest
    future: "asyncio.Future[ElicitationResponse]"


class WebElicitor(Elicitor):
    """Holds each request open until the browser answers it or the run ends."""

    def __init__(self, bus: WebEventBus) -> None:
        self._bus = bus
        self._pending: Dict[str, _Pending] = {}
        self._closed = False

    async def elicit(self, request: ElicitationRequest) -> ElicitationResponse:
        if self._closed:
            return ElicitationResponse(action="cancel")
        elicitation_id = uuid.uuid4().hex
        pending = _Pending(request, asyncio.get_running_loop().create_future())
        self._pending[elicitation_id] = pending
        self._bus.emit("elicitation.request", _payload(elicitation_id, request))
        try:
            return await pending.future
        finally:
            self._pending.pop(elicitation_id, None)
            # The call was stopped or timed out while the form was still open.
            if pending.future.cancelled():
                self._cancelled(elicitation_id, "The call ended before an answer.")

    def resolve(self, elicitation_id: str, action: str, answers: Any = None) -> None:
        """Apply one browser response; a rejected answer leaves the request open."""
        pending = self._pending.get(elicitation_id)
        if (
            pending is None
            or pending.future.done()
            or action not in ELICITATION_ACTIONS
        ):
            self._rejected(elicitation_id, "No request is waiting for that answer.")
            return
        request = pending.request
        content: Optional[Dict[str, Any]] = None
        if action == "accept" and request.mode == "url":
            if not _openable(request.url):
                self._rejected(elicitation_id, "Only http and https pages can open.")
                return
        elif action == "accept":
            content, errors = _read_answers(request, answers)
            if errors:
                self._bus.emit(
                    "elicitation.invalid",
                    {"elicitation_id": elicitation_id, "errors": errors},
                )
                return
        pending.future.set_result(ElicitationResponse(action=action, content=content))
        self._bus.emit(
            "elicitation.resolved",
            {"elicitation_id": elicitation_id, "action": action},
        )

    def cancel_all(self, *, reason: str) -> None:
        for elicitation_id, pending in list(self._pending.items()):
            if not pending.future.done():
                pending.future.set_result(ElicitationResponse(action="cancel"))
                self._cancelled(elicitation_id, reason)

    def close(self) -> None:
        self._closed = True
        self.cancel_all(reason="Browser session disconnected before an answer.")

    def _cancelled(self, elicitation_id: str, detail: str) -> None:
        self._bus.emit(
            "elicitation.cancelled",
            {"elicitation_id": elicitation_id, "detail": detail},
        )

    def _rejected(self, elicitation_id: str, detail: str) -> None:
        self._bus.emit(
            "elicitation.rejected",
            {"elicitation_id": elicitation_id, "detail": detail},
        )


def _openable(url: Optional[str]) -> bool:
    # The server chooses the URL; `javascript:` and local schemes must not open.
    return urllib.parse.urlsplit(url or "").scheme.lower() in ("http", "https")


def _payload(elicitation_id: str, request: ElicitationRequest) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "elicitation_id": elicitation_id,
        "server": request.server,
        "mode": request.mode,
        "message": request.message,
    }
    if request.mode == "url":
        payload.update(
            url=request.url or "",
            origin=request.url_origin,
            openable=_openable(request.url),
        )
    else:
        payload["fields"] = [_field(item) for item in request.fields]
    return payload


def _field(item: ElicitationField) -> Dict[str, Any]:
    return {
        "name": item.name,
        "kind": item.kind,
        "label": item.label,
        "description": item.description,
        "required": item.required,
        "secret": item.secret,
        "default": item.default,
        "choices": [
            {"value": value, "label": label}
            for value, label in zip(item.choices, item.choice_labels)
        ],
    }


def _read_answers(
    request: ElicitationRequest, answers: Any
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Typed content and the problem per field, under the request's own limits."""
    given: Mapping[str, Any] = answers if isinstance(answers, dict) else {}
    content: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    for item in request.fields:
        if item.name in given:
            value, problem = _read_answer(request, item, given[item.name])
        elif item.required and item.default is None:
            value, problem = None, f"{item.label} is required"
        else:
            value, problem = item.default, None
        if problem:
            errors[item.name] = problem
        elif value is not None:
            content[item.name] = value
    return content, errors


def _read_answer(
    request: ElicitationRequest, item: ElicitationField, raw: Any
) -> Tuple[Any, Optional[str]]:
    # The form shows defaults already filled in, so a blank answer is one the
    # operator cleared; `answer_field` would put the default back.
    if item.kind == "choices":
        return _read_choices(request, item, raw)
    if not isinstance(raw, str) or len(raw) > MAX_ANSWER_CHARS:
        return None, "that answer is too long or not text"
    if item.kind == "choice" and raw:
        # The option's own value: the CLI's menu numbers would misread "2".
        if raw not in item.choices:
            return None, "pick one of the listed options"
        value, problem = raw, None
    else:
        value, problem = coerce_answer(item, raw)
    if problem is None and value is not None:
        problem = check_field(request, item, value)
    return value, problem


def _read_choices(
    request: ElicitationRequest, item: ElicitationField, raw: Any
) -> Tuple[Any, Optional[str]]:
    # A list, not the CLI's comma-separated text: a choice may contain commas.
    if not isinstance(raw, list) or any(value not in item.choices for value in raw):
        return None, "pick from the listed options"
    problem = check_field(request, item, raw)
    if problem and not raw and not item.required and item.default is None:
        # Nothing was ticked to begin with, so the optional field was skipped.
        return None, None
    return raw, problem
