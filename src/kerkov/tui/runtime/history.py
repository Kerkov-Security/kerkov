"""Rebuild transcript rows from a saved conversation."""

from __future__ import annotations

import re
from typing import Iterable, Optional

from kerkov.core.saved_tool_calls import SavedStatus, read_saved_result
from kerkov.core.tool_output import formatted_tool_name
from kerkov.models.basic_models import Message
from kerkov.providers.replay import replay_tool_calls
from kerkov.tui.runtime.console import markup_text
from kerkov.tui.runtime.store import (
    RULE_DENIAL_LABEL,
    AssistantRow,
    NoticeRow,
    ReportRow,
    Row,
    ToolRow,
    ToolState,
    TranscriptStore,
    UserRow,
)

SAVED_STATES = {
    SavedStatus.SUCCEEDED: ToolState.SUCCEEDED,
    SavedStatus.FAILED: ToolState.FAILED,
    SavedStatus.DENIED: ToolState.DENIED,
    SavedStatus.DENIED_BY_RULE: ToolState.DENIED,
    SavedStatus.INTERRUPTED: ToolState.INTERRUPTED,
    SavedStatus.SKIPPED: ToolState.INTERRUPTED,
    SavedStatus.UNKNOWN: ToolState.UNKNOWN,
}
# The first line `format_report_for_injection` writes for a delivered report.
REPORT_HEADER = re.compile(
    r"^Agent (?P<agent>.+?) \((?P<profile>[^,]+), id: (?P<id>[\w-]+).*?\) "
    r"reported \[(?P<status>[\w-]+)\]\."
)


def report_header(content: str) -> Optional[tuple[str, str]]:
    """(agent label, status) when `content` is a delivered agent report."""
    match = REPORT_HEADER.match(content)
    if match is None:
        return None
    label = f"{match['agent']} ({match['id']}, {match['profile']})"
    return label, match["status"]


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
            report = report_header(message.content)
            if report is not None:
                agent, status = report
                rows.append(
                    ReportRow(
                        store.next_id(),
                        agent=agent,
                        status=status,
                        text=message.content,
                    )
                )
            elif message.content.strip():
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
                call_row = ToolRow(
                    store.next_id(),
                    name=call.name,
                    params=call.arguments_dict(),
                    state=ToolState.STARTING,
                )
                pending[call.call_id] = call_row
                rows.append(call_row)
        elif message.role == "tool":
            result_row = pending.pop(message.call_id or "", None)
            if result_row is None:
                name = formatted_tool_name(message.content) or "tool"
                result_row = ToolRow(store.next_id(), name=name)
                rows.append(result_row)
            _apply_result(result_row, message.content)
    for row in rows:
        if isinstance(row, ToolRow) and row.state is ToolState.STARTING:
            row.state = ToolState.UNKNOWN
    return rows


def _apply_result(row: ToolRow, content: str) -> None:
    saved = read_saved_result(content)
    row.state = SAVED_STATES[saved.status]
    row.output = saved.output
    row.error = saved.error
    if saved.status is SavedStatus.DENIED_BY_RULE:
        row.error = RULE_DENIAL_LABEL
    if row.name != "delegate":
        # Agent ids restart each session, so a saved one could open a new agent.
        row.metadata = saved.metadata
