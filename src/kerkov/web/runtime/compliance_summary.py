"""Public progress and a short narrative for a saved Blue compliance assessment."""

from __future__ import annotations

import asyncio
import json
import time
from copy import copy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from kerkov.core.compliance.review import ReviewEvidence
from kerkov.core.compliance.workflows import WorkflowStore
from kerkov.core.session.modes import ModeType
from kerkov.models.basic_models import LLMResponse, Message
from kerkov.models.reasoning_effort import SUMMARY_EFFORT
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    conversation_scope,
    provider_name,
)

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession


_INSTRUCTIONS = """Write a concise public update and summary of a saved compliance
assessment from the supplied outcome counts. Return only newline-delimited JSON.
First write one line {"progress":"..."} describing what you are checking in the
totals. Then write one line {"summary":"..."} with the final plain-text report
in two to four sentences. Keep each field on a single line. No private reasoning.
Distinguish failures from skipped, waived, untested and errored controls. Compare
before and after only when both are present. Never infer causes, certification,
remediation, individual controls, or actions taken from counts alone."""
_OUTCOMES = ("passed", "failed", "error", "skipped", "waived", "no_tests")
_MAX_OUTPUT = 8192


def _verified_counts(workspace: Path, run_id: str) -> dict[str, dict[str, int]]:
    record = WorkflowStore(workspace).load(run_id)
    if record["request"]["action"] != "assess" or record["status"] not in (
        "passed",
        "attention",
    ):
        raise ValueError("Expected a completed assessment")
    evidence = ReviewEvidence()
    result = {}
    for phase in ("before", "after"):
        if saved := record.get(phase):
            report, _ = evidence.load(workspace, saved)
            counts = {name: report["counts"][name] for name in _OUTCOMES}
            if not all(type(value) is int and value >= 0 for value in counts.values()):
                raise ValueError("Invalid outcome totals")
            result[phase] = counts
    if not result:
        raise ValueError("Missing evidence")
    return result


def _public_text(line: str, field: str) -> str:
    try:
        obj = json.loads(line)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(obj, dict) or obj.keys() != {field}:
        return ""
    text = obj[field]
    if not isinstance(text, str) or len(text) > (320 if field == "progress" else 2500):
        return ""
    return " ".join(text.split())


class ComplianceSummaries:
    """Keep a single optional report request isolated from conversation turns."""

    def __init__(self, session: WebKerkovSession) -> None:
        self.session = session
        self.task: asyncio.Task[None] | None = None
        self._request: dict[str, str] = {}

    def _allowed(self) -> bool:
        return (
            self.session.mode_manager.current_mode.mode_type == ModeType.BLUE
            and not self.session.engagement_store.workflow
        )

    def _emit(self, request: dict[str, str], phase: str, text: str) -> None:
        if not self.session._closed and (
            request["context_id"] == self.session.inventory.context_id
        ):
            self.session.bus.emit(
                "compliance.summary", {**request, "phase": phase, "text": text}
            )

    def handle(self, content: dict[str, Any], *, busy: bool = False) -> None:
        request: dict[str, str] = {}
        for key in ("context_id", "run_id", "request_id"):
            value = content.get(key)
            if not isinstance(value, str) or not 1 <= len(value) <= 128:
                return
            request[key] = value
        if (
            self.session._closed
            or request["context_id"] != self.session.inventory.context_id
        ):
            return
        if content["type"] == "compliance.summary.cancel":
            if request == self._request:
                self.cancel()
            return
        if not self._allowed():
            self._emit(
                request,
                "error",
                "Report summaries require Blue mode without an active workflow.",
            )
            return
        if self.task and not self.task.done():
            if request == self._request:
                return
            busy = True
        if busy:
            self._emit(request, "error", "Wait for current work to finish, then retry.")
            return
        if self.session.provider is None:
            self._emit(request, "error", "Select a model to summarize this report.")
            return
        self._request = request
        self.task = asyncio.create_task(self._run(request))

    def cancel(self) -> None:
        if self.task and not self.task.done() and not self.task.cancelling():
            self.task.cancel()
            self._emit(self._request, "cancelled", "Report summary stopped.")

    async def close(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self, request: dict[str, str]) -> None:
        session = self.session
        workspace = session.workspace_path
        active = session.provider
        task = asyncio.current_task()

        def current() -> bool:
            return (
                not session._closed
                and session.inventory.context_id == request["context_id"]
                and session.workspace_path == workspace
                and session.provider is active
                and self._allowed()
                and task is not None
                and self.task is task
                and not task.done()
                and not task.cancelling()
            )

        if not current():
            return
        try:
            if workspace is None:
                raise ValueError("No workspace")
            counts = await asyncio.to_thread(
                _verified_counts, workspace, request["run_id"]
            )
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError):
            self._emit(
                request,
                "error",
                "Could not verify a completed assessment. Review its saved evidence.",
            )
            return
        if not current() or active is None:
            return
        self._emit(request, "task", "Verified saved evidence")
        total = sum(sum(phase.values()) for phase in counts.values())
        self._emit(
            request,
            "task",
            f"Counted {total:,} control outcome{'s' if total != 1 else ''}",
        )
        buffer = ""
        announced = False

        def delta(chunk: str) -> None:
            nonlocal buffer, announced
            if announced or not current() or len(buffer) >= _MAX_OUTPUT:
                return
            buffer += chunk[: _MAX_OUTPUT - len(buffer)]
            for line in buffer.splitlines(keepends=True):
                if line.endswith(("\r", "\n")) and (
                    note := _public_text(line, "progress")
                ):
                    self._emit(request, "progress", note)
                    announced = True
                    return

        try:
            response = await self._complete(active.fork(), counts, delta)
            if not current():
                return
            if (
                response.output_limit_reached
                or response.tool_calls
                or len(response.content) > _MAX_OUTPUT
            ):
                raise ValueError("Invalid report response")
            lines = response.content.splitlines()
            summaries = [s for line in lines if (s := _public_text(line, "summary"))]
            if len(summaries) != 1:
                raise ValueError("Missing report summary")
            if not announced:
                for line in lines:
                    if note := _public_text(line, "progress"):
                        self._emit(request, "progress", note)
                        break
            self._emit(request, "complete", summaries[0])
        except TimeoutError:
            if current():
                self._emit(request, "error", "Report summary timed out. Try again.")
        except Exception:
            if current():
                self._emit(
                    request,
                    "error",
                    "Could not generate a report summary. Your assessment is unchanged.",
                )

    async def _complete(
        self,
        provider: BaseLLMProvider,
        counts: dict[str, dict[str, int]],
        delta: Callable[[str], None],
    ) -> LLMResponse:
        session = self.session
        context = session.inventory.context_id
        # Retirement can detach or reuse the store during provider cancellation.
        original = copy(session.engagement_store)
        messages = [
            Message(role="system", content=_INSTRUCTIONS),
            Message(role="user", content=json.dumps(counts)),
        ]
        started = time.monotonic()
        response = None
        status = "failed"
        with conversation_scope(None, purpose="compliance_summary") as sent:
            try:
                async with asyncio.timeout(60):
                    response = await provider.complete(
                        messages=messages,
                        # Some providers share this limit with a 1,024-token
                        # reasoning budget even at the lowest effort.
                        max_tokens=3072,
                        reasoning_effort=SUMMARY_EFFORT,
                        on_delta=delta if session.config.stream_output else None,
                    )
                status = "completed"
                return response
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            finally:
                same_context = session.inventory.context_id == context
                store = session.engagement_store if same_context else original
                usage = response.usage if response else None
                store.record_model_call(
                    provider=provider_name(provider),
                    model=provider.model,
                    usage=usage,
                    elapsed_seconds=time.monotonic() - started,
                    status=status,
                    purpose="compliance_summary",
                    reasoning_effort=sent.reasoning_effort,
                )
                if same_context:
                    session.token_tracker.record_call(usage)
                    session.output.token_usage(None, session.token_tracker.snapshot())
