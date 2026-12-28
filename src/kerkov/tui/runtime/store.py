"""Transcript and turn state, independent of any widget.

`TuiOutputSink` and the host write here; widgets subscribe and render. Keeping
the state out of the widgets is what lets the transcript be rebuilt (resume,
agent views, windowing) and tested without a terminal. Event names follow the
web console's (`turn.start`, `assistant.stream.delta`, `tool.result`, ...).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, ClassVar, Optional

from rich.console import RenderableType

from kerkov.models.basic_models import TokenUsage

# A DENIED row's `error` when a deny rule, not the operator, refused the call.
RULE_DENIAL_LABEL = "denied by rule"


class ToolState(str, Enum):
    STARTING = "starting"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    INTERRUPTED = "interrupted"
    # A saved call with no recorded result: it may or may not have run.
    UNKNOWN = "unknown"

    @property
    def finished(self) -> bool:
        return self not in (
            ToolState.STARTING,
            ToolState.AWAITING_APPROVAL,
            ToolState.RUNNING,
        )


@dataclass(eq=False)
class Row:
    id: int
    kind: ClassVar[str] = "row"


@dataclass(eq=False)
class UserRow(Row):
    text: str = ""
    kind: ClassVar[str] = "user"


@dataclass(eq=False)
class AssistantRow(Row):
    text: str = ""
    streaming: bool = False
    # Match the transcript when a stream or output limit cuts the reply short.
    partial: bool = False
    kind: ClassVar[str] = "assistant"


@dataclass(eq=False)
class NoticeRow(Row):
    body: RenderableType = ""
    level: str = "output"
    kind: ClassVar[str] = "notice"


@dataclass(eq=False)
class ToolRow(Row):
    name: str = ""
    params: dict = field(default_factory=dict)
    state: ToolState = ToolState.STARTING
    output: str = ""
    error: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    started_at: float = 0.0
    finished_at: Optional[float] = None
    kind: ClassVar[str] = "tool"

    @property
    def elapsed(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        return self.finished_at - self.started_at


@dataclass(eq=False)
class TurnFooterRow(Row):
    provider: Optional[str] = None
    model: Optional[str] = None
    seconds: float = 0.0
    output_tokens: Optional[int] = None
    kind: ClassVar[str] = "turn_footer"


@dataclass(eq=False)
class ReportRow(Row):
    """A delegated agent's report, as delivered to the main conversation."""

    agent: str = ""
    status: str = ""
    text: str = ""
    kind: ClassVar[str] = "report"


@dataclass(frozen=True)
class ApprovalOption:
    key: str
    label: str
    detail: str = ""


@dataclass(frozen=True)
class ApprovalAnswer:
    key: str
    message: Optional[str] = None


@dataclass(eq=False)
class ApprovalRequest:
    """One tool call waiting for the operator; the prompt resolves `future`."""

    tool_name: str
    call: str
    options: list[ApprovalOption]
    future: "asyncio.Future[ApprovalAnswer]"
    requester: Optional[str] = None
    # The call's arguments, for a readable card; `call` is the fallback.
    params: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class StoreEvent:
    name: str
    row: Optional[Row] = None
    text: str = ""


Listener = Callable[[StoreEvent], None]


class TranscriptStore:
    """Ordered transcript rows plus the live turn's state."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._listeners: list[Listener] = []
        self._next_id = 1
        self.rows: list[Row] = []
        self.busy = False
        self.turn_started_at: Optional[float] = None
        self.turn_output_tokens: Optional[int] = None
        self.last_usage: Optional[TokenUsage] = None
        self._stream_row: Optional[AssistantRow] = None
        self.pending_approval: Optional[ApprovalRequest] = None
        # The row a completed stream belongs to, until its final text lands.
        self._streamed_row: Optional[AssistantRow] = None

    # Subscription ---------------------------------------------------------

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def _emit(self, name: str, row: Optional[Row] = None, text: str = "") -> None:
        event = StoreEvent(name, row, text)
        for listener in list(self._listeners):
            listener(event)

    def _add(self, row: Row) -> Row:
        self.rows.append(row)
        self._emit("row.added", row)
        return row

    def next_id(self) -> int:
        row_id = self._next_id
        self._next_id += 1
        return row_id

    def updated(self, row: Row) -> None:
        """Tell listeners a row changed in place."""
        self._emit("row.updated", row)

    # Rows -----------------------------------------------------------------

    def add_user(self, text: str) -> UserRow:
        row = UserRow(self.next_id(), text=text)
        self._add(row)
        return row

    def add_notice(self, body: RenderableType, level: str = "output") -> NoticeRow:
        row = NoticeRow(self.next_id(), body=body, level=level)
        self._add(row)
        return row

    def add_assistant(self, text: str, *, partial: bool = False) -> AssistantRow:
        row = AssistantRow(self.next_id(), text=text, partial=partial)
        self._add(row)
        return row

    def add_report(self, agent: str, status: str, text: str) -> ReportRow:
        row = ReportRow(self.next_id(), agent=agent, status=status, text=text)
        self._add(row)
        return row

    def add_tool(
        self, name: str, params: dict, state: ToolState = ToolState.STARTING
    ) -> ToolRow:
        row = ToolRow(
            self.next_id(),
            name=name,
            params=dict(params or {}),
            state=state,
            started_at=self._clock(),
        )
        self._add(row)
        return row

    def replace_rows(self, rows: list[Row]) -> None:
        """Swap in a rebuilt transcript (resume); listeners re-render it."""
        self._reset(list(rows))

    def clear(self) -> None:
        self._reset([])

    def remove_rows(self, ids: set[int]) -> None:
        """Drop rows by id between turns; listeners re-render the rest."""
        kept = [row for row in self.rows if row.id not in ids]
        if len(kept) != len(self.rows):
            self._reset(kept)

    def _reset(self, rows: list[Row]) -> None:
        self.rows = rows
        self._stream_row = None
        self._streamed_row = None
        self.last_usage = None
        self._emit("transcript.cleared")

    # Streaming ------------------------------------------------------------

    def begin_stream(self) -> AssistantRow:
        row = AssistantRow(self.next_id(), streaming=True)
        self._stream_row = row
        self._streamed_row = None
        self._add(row)
        return row

    def stream_delta(self, text: str) -> None:
        row = self._stream_row
        if row is None or not text:
            return
        row.text += text
        self._emit("assistant.stream.delta", row, text)

    @property
    def reply_unfinished(self) -> bool:
        """A reply streamed in and its completed text has not arrived."""
        return self._stream_row is not None or self._streamed_row is not None

    def end_stream(self) -> None:
        row = self._stream_row
        if row is None:
            return
        self._stream_row = None
        row.streaming = False
        self._streamed_row = row
        self._emit("assistant.stream.end", row)

    def assistant_message(self, content: str, *, partial: bool = False) -> AssistantRow:
        """Replace any streamed preview with the provider's response text."""
        row = self._streamed_row
        self._streamed_row = None
        if row is None:
            return self.add_assistant(content, partial=partial)
        row.text = content
        row.partial = partial
        self.updated(row)
        return row

    # Tools ----------------------------------------------------------------

    def current_tool(self) -> Optional[ToolRow]:
        for row in reversed(self.rows):
            if isinstance(row, ToolRow):
                return None if row.state.finished else row
        return None

    def set_tool_state(self, row: ToolRow, state: ToolState, **changes: Any) -> None:
        row.state = state
        if state is ToolState.RUNNING:
            # Waiting for the operator's approval is not run time.
            row.started_at = self._clock()
        for name, value in changes.items():
            setattr(row, name, value)
        if state.finished and row.finished_at is None:
            row.finished_at = self._clock()
        self.updated(row)

    # Approvals ------------------------------------------------------------

    def request_approval(self, request: ApprovalRequest) -> None:
        self.pending_approval = request
        self._emit("approval.requested")

    def resolve_approval(self, answer: ApprovalAnswer) -> None:
        request = self.pending_approval
        if request is not None and not request.future.done():
            request.future.set_result(answer)
        self.withdraw_approval(request)

    def withdraw_approval(self, request: Optional[ApprovalRequest]) -> None:
        """Drop `request` if it is still the pending one (answered or abandoned)."""
        if request is None or self.pending_approval is not request:
            return
        self.pending_approval = None
        self._emit("approval.resolved")

    # Turn -----------------------------------------------------------------

    def start_turn(self) -> None:
        self.busy = True
        self.turn_started_at = self._clock()
        self.turn_output_tokens = None
        self._emit("turn.start")

    def record_usage(self, usage: Optional[TokenUsage]) -> None:
        if usage is None:
            return
        self.last_usage = usage
        self.turn_output_tokens = (self.turn_output_tokens or 0) + (
            usage.completion_tokens or 0
        )
        self._emit("token.usage")

    def end_turn(
        self, provider: Optional[str] = None, model: Optional[str] = None
    ) -> None:
        """Close the turn: settle open rows and add the turn footer."""
        if self._stream_row is not None:
            self._stream_row.partial = True
            self.end_stream()
        if self._streamed_row is not None:
            # No completed text followed the stream: it was interrupted.
            self._streamed_row.partial = True
            self.updated(self._streamed_row)
            self._streamed_row = None
        tool = self.current_tool()
        if tool is not None:
            self.set_tool_state(tool, ToolState.INTERRUPTED)
        started = self.turn_started_at
        self.busy = False
        self.turn_started_at = None
        if started is not None:
            footer = TurnFooterRow(
                self.next_id(),
                provider=provider,
                model=model,
                seconds=self._clock() - started,
                output_tokens=self.turn_output_tokens,
            )
            self._add(footer)
        self._emit("turn.end")
