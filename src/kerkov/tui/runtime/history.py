"""Rebuild transcript rows from a saved conversation."""

from __future__ import annotations

from typing import Iterable, Optional

from kerkov.core.conversation_engine import formatted_tool_result_success
from kerkov.core.tool_output import split_tool_output
from kerkov.models.basic_models import Message
from kerkov.providers.replay import is_missing_tool_result, replay_tool_calls
from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    Row,
    ToolRow,
    ToolState,
    TranscriptStore,
    UserRow,
)

ERROR_PREFIX = "Error: "
DENIED_PREFIX = "User denied"


def rows_from_history(store: TranscriptStore, messages: Iterable[Message]) -> list[Row]:
    """Rows for the visible conversation; the store numbers them.

    A call with no recorded result shows as *unknown*: restore wrote a
    stand-in, and the call may or may not have run.
    """
    rows: list[Row] = []
    pending: dict[str, ToolRow] = {}
    for message in messages:
        if message.context_only or message.role == "system":
            continue
        if message.summary_level:
            rows.append(
                NoticeRow(
                    store.next_id(),
                    body=markup_text(
                        "[dim]Earlier turns were compacted into a summary.[/dim]"
                    ),
                    level="info",
                )
            )
            continue
        if message.role == "user":
            if message.content.strip():
                rows.append(UserRow(store.next_id(), text=message.content))
        elif message.role == "assistant":
            if message.content.strip():
                rows.append(
                    AssistantRow(
                        store.next_id(), text=message.content, partial=message.partial
                    )
                )
            pending = {}
            for call in replay_tool_calls(message.raw_blocks):
                row = ToolRow(
                    store.next_id(),
                    name=call.name,
                    params=call.arguments_dict(),
                    state=ToolState.STARTING,
                )
                pending[call.call_id] = row
                rows.append(row)
        elif message.role == "tool":
            row = pending.pop(message.call_id or "", None)
            if row is None:
                row = ToolRow(store.next_id(), name="tool")
                rows.append(row)
            _apply_result(row, message.content)
    for row in rows:
        if isinstance(row, ToolRow) and row.state is ToolState.STARTING:
            row.state = ToolState.UNKNOWN
    return rows


def _apply_result(row: ToolRow, content: str) -> None:
    if is_missing_tool_result(content):
        row.state = ToolState.UNKNOWN
        return
    success = formatted_tool_result_success(content)
    if success is None:
        # Denied, skipped, interrupted, unknown-tool and bad-argument notices.
        if content.startswith(DENIED_PREFIX):
            row.state = ToolState.DENIED
        elif "interrupted" in content.lower() or "skipped" in content.lower():
            row.state = ToolState.INTERRUPTED
        else:
            row.state = ToolState.FAILED
            row.error = content.strip().splitlines()[0] if content.strip() else None
        return
    header, output = split_tool_output(content)
    row.output = output
    row.error = _error_line(header)
    row.state = ToolState.SUCCEEDED if success else ToolState.FAILED


def _error_line(header: str) -> Optional[str]:
    for line in header.splitlines():
        if line.startswith(ERROR_PREFIX):
            return line[len(ERROR_PREFIX) :]
    return None
