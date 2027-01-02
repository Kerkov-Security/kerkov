"""What the browser needs to show one tool call, live or from a saved turn."""

from __future__ import annotations

import json
from typing import Any

from kerkov.core.saved_tool_calls import read_saved_result
from kerkov.core.tool_call_display import (
    call_folds,
    call_kind,
    call_label,
    distinct_item,
    nonzero_exit,
    result_note,
)
from kerkov.core.tool_output import formatted_tool_name
from kerkov.providers.replay import ReplayToolCall

MAX_NAME_CHARS = 200
MAX_NOTE_CHARS = 300
SAVED_PARAMS_CHARS = 4_000


def call_display(
    tool_name: str, params: dict[str, Any], metadata: dict[str, Any] | None = None
) -> dict[str, Any]:
    """The call's label, and how a group counts it. The browser only counts."""
    kind = call_kind(tool_name)
    return {
        "label": call_label(tool_name, params),
        "kind": kind.id,
        "singular": kind.singular,
        "plural": kind.plural,
        "item": distinct_item(tool_name, params, metadata or {}),
        "folds": call_folds(tool_name),
    }


def result_display(tool_name: str, metadata: dict[str, Any]) -> dict[str, Any]:
    return {
        "note": (result_note(tool_name, metadata) or "")[:MAX_NOTE_CHARS],
        "nonzero_exit": nonzero_exit(tool_name, metadata),
    }


def error_line(error: str, output: str) -> str:
    """The first line of an error, past any output repeated before the reason."""
    reason = error.removeprefix(output).strip() or error.strip()
    return reason.partition("\n")[0].rstrip()[:MAX_NOTE_CHARS]


def saved_call_row(content: str, call: ReplayToolCall | None) -> dict[str, Any]:
    """Fields for a saved tool message; `call` is None when its turn has no blocks."""
    name = call.name if call is not None else formatted_tool_name(content) or ""
    params = call.arguments_dict() if call is not None else {}
    result = read_saved_result(content)
    row = {
        "status": result.status.value,
        "display": call_display(name, params, result.metadata),
        **result_display(name, result.metadata),
    }
    if name:
        row["tool_name"] = name[:MAX_NAME_CHARS]
    if result.error:
        row["error_line"] = error_line(result.error, "")
    if call is not None:
        text = (
            json.dumps(params, indent=2, ensure_ascii=False, default=str)
            if params
            else call.arguments_json()
        )
        row["params"] = text[:SAVED_PARAMS_CHARS]
        row["params_truncated"] = len(text) > SAVED_PARAMS_CHARS
    return row


def saved_row_size(row: dict[str, Any]) -> int:
    """The characters of a saved call's variable-length fields."""
    fields = ("tool_name", "params", "note", "error_line")
    return len(row["display"]["label"]) + sum(len(row.get(key, "")) for key in fields)
