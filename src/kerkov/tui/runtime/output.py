"""TuiOutputSink: engine callbacks become transcript store changes."""

from __future__ import annotations

import contextlib
from typing import Any, Callable, ContextManager, Iterator, Optional

from kerkov.context.token_tracker import TokenSnapshot
from kerkov.core.conversation_engine import (
    INTERRUPTED_NOTICE,
    OUTPUT_LIMIT_NOTICE,
    OutputSink,
)
from kerkov.core.session.message_queue import QueuedMessage
from kerkov.models.basic_models import TokenUsage
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import ToolState, TranscriptStore

ModelGetter = Callable[[], tuple[Optional[str], Optional[str]]]


class TuiOutputSink(OutputSink):
    """Only callbacks run here; rendering happens in widgets watching the store."""

    def __init__(
        self,
        store: TranscriptStore,
        *,
        stream: bool = True,
        model_getter: Optional[ModelGetter] = None,
    ) -> None:
        self._store = store
        self._stream = stream
        self._model_getter = model_getter

    @property
    def supports_streaming(self) -> bool:
        return self._stream

    def begin_assistant_stream(self) -> None:
        self._store.begin_stream()

    def assistant_delta(self, text: str) -> None:
        self._store.stream_delta(text)

    def end_assistant_stream(self) -> None:
        self._store.end_stream()

    def start_turn(self) -> None:
        self._store.start_turn()

    def end_turn(self) -> None:
        provider, model = self._model_getter() if self._model_getter else (None, None)
        self._store.end_turn(provider, model)

    def status(self, label: str) -> ContextManager[Any]:
        return self._tool_running()

    @contextlib.contextmanager
    def _tool_running(self) -> Iterator[None]:
        # The engine enters this status only once a call is approved.
        tool = self._store.current_tool()
        if tool is not None and tool.state in (
            ToolState.STARTING,
            ToolState.AWAITING_APPROVAL,
        ):
            self._store.set_tool_state(tool, ToolState.RUNNING)
        yield

    def suspend_status(self) -> ContextManager[None]:
        return contextlib.nullcontext()

    # The CLI's attach view holds master narration back while it shows an
    # agent. The TUI shows agents in their own view, so nothing is ever held.
    buffering = False
    pending = 0

    def start_buffering(self) -> None:
        return None

    def flush(self) -> None:
        return None

    def info(self, msg: str) -> None:
        if msg == INTERRUPTED_NOTICE and self._store.reply_unfinished:
            # The streamed reply's own row is marked incomplete.
            return
        if msg.strip():
            self._store.add_notice(markup_text(msg, "dim"), level="info")

    def warning(self, msg: str) -> None:
        self._store.add_notice(markup_text(msg, "yellow"), level="warning")

    def error(self, msg: str) -> None:
        tool = self._store.current_tool()
        if tool is not None and tool.state is ToolState.STARTING:
            # Unknown tool or malformed arguments: the call never ran.
            self._store.set_tool_state(
                tool, ToolState.FAILED, error=markup_text(msg).plain
            )
            return
        self._store.add_notice(markup_text(msg, "red"), level="error")

    def operator_message(self, entry: QueuedMessage) -> None:
        self._store.add_user(entry.text)

    def assistant_text(self, content: str) -> None:
        self._store.assistant_message(content)

    def partial_response(self, content: str) -> None:
        self._store.assistant_message(content, partial=True)
        self.warning(OUTPUT_LIMIT_NOTICE)

    def final(self, content: str) -> None:
        self._store.assistant_message(content)

    def tool_start(self, tool_name: str, params: dict) -> None:
        self._store.add_tool(tool_name, params)

    def tool_pending_approval(self, tool_name: str, params: dict) -> None:
        tool = self._store.current_tool()
        if tool is not None and tool.state is ToolState.STARTING:
            self._store.set_tool_state(tool, ToolState.AWAITING_APPROVAL)

    def tool_succeeded(self, tool_name: str, result: ToolResult) -> None:
        self._finish(ToolState.SUCCEEDED, result)

    def tool_failed(self, tool_name: str, result: ToolResult) -> None:
        self._finish(ToolState.FAILED, result)

    def _finish(self, state: ToolState, result: ToolResult) -> None:
        tool = self._store.current_tool()
        if tool is None:
            return
        self._store.set_tool_state(
            tool,
            state,
            output=result.output or "",
            error=result.error,
            metadata=dict(result.metadata or {}),
        )

    def token_usage(
        self, usage: Optional[TokenUsage], snapshot: Optional[TokenSnapshot] = None
    ) -> None:
        self._store.record_usage(usage)
