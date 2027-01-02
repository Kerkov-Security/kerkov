"""How tool calls and results read on screen: one-line labels and group labels.

The approval box shows a call in full; everywhere else the operator gets a line
bounded to the terminal width, so a long argument or result cannot flood it.
The CLI, TUI and web console share this wording. The web console receives it
with each call, so the browser only counts.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

from kerkov.core.compliance.outcomes import display_counts
from kerkov.core.secret_arguments import secret_arguments
from kerkov.core.session.approval_rules import (
    escape_display_controls,
    render_call_string,
)

MAX_VALUE_CHARS = 60
PREVIEW_MAX_LINES = 3
CALL_LABEL_WIDTH = 240
_ELLIPSIS = "…"
_REDACTED = "[redacted]"

COMMAND_KEYS = ("command", "cmd")
EXIT_CODE_KEYS = ("exit_code", "returncode", "exit_status")
SCANNER_TOOLS = frozenset({"vulnerability_scan", "sast_scan"})
COMPLIANCE_PREFIX = "compliance_"
SEVERITY_ORDER = ("critical", "high", "medium", "low", "negligible", "info", "unknown")
COMPLIANCE_ORDER = ("passed", "failed", "error", "skipped", "waived")


@dataclass(frozen=True)
class CallKind:
    """How a group label counts one kind of call; `{count}` is filled in."""

    id: str
    singular: str
    plural: str
    # Count distinct values of this parameter instead of calls.
    distinct_param: Optional[str] = None


OTHER_CALLS = CallKind("other", "Made {count} other call", "Made {count} other calls")
CALL_KINDS: Dict[str, CallKind] = {
    "exec": CallKind("command", "Ran {count} command", "Ran {count} commands"),
    "read": CallKind("read", "Read {count} file", "Read {count} files", "file_path"),
    "write": CallKind(
        "write", "Wrote {count} file", "Wrote {count} files", "file_path"
    ),
    "search_files": CallKind(
        "search_files", "Searched files {count} time", "Searched files {count} times"
    ),
    "http": CallKind("request", "Sent {count} request", "Sent {count} requests"),
    "web_search": CallKind(
        "web_search", "Ran {count} web search", "Ran {count} web searches"
    ),
    "read_url": CallKind("page", "Read {count} page", "Read {count} pages"),
    "cve_lookup": CallKind(
        "cve_lookup", "Made {count} CVE lookup", "Made {count} CVE lookups"
    ),
}

# Scan counts are findings, playbooks can change hosts, and a `delegate` row
# opens its agent, so none of these may disappear into a group.
_NEVER_FOLDED = SCANNER_TOOLS | {"ansible", "delegate"}


@dataclass(frozen=True)
class FinishedCall:
    """What a group label needs to know about one successful call."""

    name: str
    params: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    seconds: Optional[float] = None


def call_kind(tool_name: str) -> CallKind:
    return CALL_KINDS.get(tool_name, OTHER_CALLS)


def call_folds(tool_name: str) -> bool:
    """Whether a successful call to this tool may be folded into a group."""
    return tool_name not in _NEVER_FOLDED and not tool_name.startswith(
        COMPLIANCE_PREFIX
    )


def distinct_item(
    tool_name: str, params: Dict[str, Any], metadata: Dict[str, Any]
) -> Optional[str]:
    """A short key for the file a call touched, when files are what is counted.

    A call restored without its arguments still has the path in its metadata.
    """
    param = call_kind(tool_name).distinct_param
    value = (params.get(param) or metadata.get(param)) if param else None
    if not isinstance(value, str) or not value:
        return None
    path = os.path.normpath(value)
    return hashlib.sha256(path.encode("utf-8", "surrogatepass")).hexdigest()[:16]


def group_label(calls: Sequence[FinishedCall], notices: int = 0) -> str:
    """Count `calls` by kind, such as "Ran 2 commands, read 1 file · 14s".

    `web/console/static/console/activity.js` builds the same label.
    """
    counted: Dict[CallKind, Set[Union[int, str]]] = {}
    for index, call in enumerate(calls):
        items = counted.setdefault(call_kind(call.name), set())
        items.add(distinct_item(call.name, call.params, call.metadata) or index)
    phrases = [
        (kind.singular if len(items) == 1 else kind.plural).format(count=len(items))
        for kind, items in counted.items()
    ]
    parts = [
        ", ".join(
            phrase if index == 0 else phrase[:1].lower() + phrase[1:]
            for index, phrase in enumerate(phrases)
        )
    ]
    nonzero = sum(nonzero_exit(call.name, call.metadata) for call in calls)
    if nonzero:
        parts.append(plural(nonzero, "nonzero exit"))
    if notices:
        parts.append(plural(notices, "notice"))
    seconds = [call.seconds for call in calls if call.seconds is not None]
    if seconds and len(seconds) == len(calls):
        parts.append(format_elapsed(sum(seconds)))
    return " · ".join(parts)


def format_elapsed(seconds: float) -> str:
    if seconds < 9.95:
        return f"{seconds:.1f}s"
    total = int(seconds + 0.5)
    return f"{total}s" if total < 60 else f"{total // 60}m {total % 60}s"


def call_label(
    tool_name: str, params: Dict[str, Any], width: int = CALL_LABEL_WIDTH
) -> str:
    """What a call does, on one line and without the tool's name."""
    argument = _main_argument(tool_name, params)
    if argument:
        return _clip(escape_display_controls(argument), width)
    prefix = f"{escape_display_controls(tool_name)}("
    summary = summarize_call(tool_name, params, width + len(prefix) + 1)
    if summary.startswith(prefix) and summary.endswith(")"):
        summary = summary[len(prefix) : -1]
    return _clip(summary, width)


def _main_argument(tool_name: str, params: Dict[str, Any]) -> str:
    """The argument that identifies a call, for tools that have one."""
    if tool_name in ("exec", "process"):
        for key in COMMAND_KEYS:
            command = params.get(key)
            if isinstance(command, str) and command.strip():
                return " ".join(command.split())
    if tool_name == "process":
        action = params.get("action")
        command = params.get("text") if action == "run" else None
        return " ".join(_join(action, params.get("session_id"), command).split())
    if tool_name == "http":
        method = str(params.get("method") or "GET").upper()
        return _join(method, params.get("url") or params.get("profile"))
    if tool_name == "write":
        return render_call_string(tool_name, params).removeprefix("write → ")
    if tool_name in SCANNER_TOOLS:
        return _join(params.get("target"))
    if tool_name.startswith(COMPLIANCE_PREFIX):
        keys = ("host", "profile", "source", "path")
        return _join(next((params[key] for key in keys if params.get(key)), None))
    return ""


def result_note(tool_name: str, metadata: Dict[str, Any]) -> Optional[str]:
    """What a finished call's metadata adds: an exit code, status or findings."""
    if tool_name in ("exec", "process"):
        code = _exit_code(metadata)
        return f"exit {code}" if code not in (None, 0) else None
    if tool_name == "http":
        parts = [metadata.get("status"), metadata.get("content_type")]
        note = " · ".join(str(part) for part in parts if part)
        return f"→ {note}" if metadata.get("status") is not None else None
    if tool_name in SCANNER_TOOLS:
        return _scan_note(metadata)
    if tool_name.startswith(COMPLIANCE_PREFIX):
        tallies = _counts_line(display_counts(metadata), COMPLIANCE_ORDER)
        found = [str(part) for part in (tallies, metadata.get("status")) if part]
        return " · ".join(found) or None
    return None


def nonzero_exit(tool_name: str, metadata: Dict[str, Any]) -> bool:
    """Whether a command exited nonzero; `exec` still reports most as successes."""
    return tool_name in ("exec", "process") and _exit_code(metadata) not in (None, 0)


def plural(count: int, noun: str, many: Optional[str] = None) -> str:
    return f"{count} {noun if count == 1 else (many or noun + 's')}"


def _exit_code(metadata: Dict[str, Any]) -> Any:
    return next(
        (metadata[key] for key in EXIT_CODE_KEYS if metadata.get(key) is not None),
        None,
    )


def _scan_note(metadata: Dict[str, Any]) -> Optional[str]:
    parts = []
    total = metadata.get("match_count", metadata.get("finding_count"))
    if isinstance(total, int):
        parts.append(plural(total, "finding"))
    counts = _counts_line(metadata.get("counts_by_severity"), SEVERITY_ORDER)
    if counts:
        parts.append(counts)
    artifacts = metadata.get("artifacts")
    report = artifacts.get("report") if isinstance(artifacts, dict) else None
    if report:
        parts.append(f"report {report}")
    if not parts and metadata.get("status"):
        parts.append(str(metadata["status"]))
    return " · ".join(parts) or None


def _counts_line(counts: Any, order: Tuple[str, ...]) -> Optional[str]:
    if not isinstance(counts, dict):
        return None
    rank = {name: index for index, name in enumerate(order)}
    items = sorted(
        (
            (str(name).lower(), count)
            for name, count in counts.items()
            if isinstance(count, int) and count
        ),
        key=lambda item: rank.get(item[0], len(order)),
    )
    return " · ".join(f"{count} {name}" for name, count in items) or None


def _join(*parts: Any) -> str:
    return " ".join(str(part) for part in parts if part)


def summarize_call(tool_name: str, params: Dict[str, Any], width: int) -> str:
    """Render `tool(key=value, …)` on one line no wider than `width`.

    Values of arguments that look like credentials are left out.
    """
    if tool_name == "write":
        return _clip(render_call_string(tool_name, params), width)
    # A list or object shows only its size, so it can keep its count.
    secret = {
        key
        for key in secret_arguments(params)
        if not isinstance(params[key], (list, tuple, dict))
    }
    pieces = [
        f"{escape_display_controls(str(key))}="
        f"{_REDACTED if key in secret else _format_value(value)}"
        for key, value in params.items()
    ]
    return _fit(f"{escape_display_controls(tool_name)}(", pieces, ")", width)


def summarize_output(output: str, width: int) -> List[str]:
    """Return at most a few lines previewing `output`, each within `width`."""
    if not output.strip():
        return []
    structured = _summarize_json(output, width)
    if structured is not None:
        return [structured]
    lines = output.strip("\n").splitlines()
    preview = [
        _clip(escape_display_controls(line.expandtabs(4)), width)
        for line in lines[:PREVIEW_MAX_LINES]
    ]
    hidden = len(lines) - len(preview)
    if hidden:
        preview.append(f"{_ELLIPSIS} +{hidden} more line{'s' if hidden != 1 else ''}")
    return preview


def _summarize_json(output: str, width: int) -> Any:
    stripped = output.strip()
    if not stripped.startswith(("{", "[")):
        return None
    try:
        value = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    if isinstance(value, dict):
        pieces = [
            f"{escape_display_controls(str(key))}: {_format_value(item)}"
            for key, item in value.items()
        ]
        return _fit("{", pieces, "}", width)
    if isinstance(value, list):
        return _format_value(value)
    return None


def _format_value(value: Any) -> str:
    if isinstance(value, str):
        if len(value) > MAX_VALUE_CHARS:
            value = value[:MAX_VALUE_CHARS] + _ELLIPSIS
        # repr escapes newlines and non-printable (including bidi) characters.
        return repr(value)
    if isinstance(value, (list, tuple)):
        return _count(len(value), "item", "[", "]")
    if isinstance(value, dict):
        return _count(len(value), "key", "{", "}")
    if value is None or isinstance(value, (bool, int, float)):
        return repr(value)
    return _clip(escape_display_controls(repr(value)), MAX_VALUE_CHARS)


def _count(count: int, noun: str, opening: str, closing: str) -> str:
    if not count:
        return opening + closing
    return f"{opening}{count} {noun}{'s' if count != 1 else ''}{closing}"


def _fit(opening: str, pieces: List[str], closing: str, width: int) -> str:
    """Join as many pieces as fit, noting how many were left out."""
    shown: List[str] = []
    for index, piece in enumerate(pieces):
        remaining = len(pieces) - index - 1
        suffix = f", +{remaining} more" if remaining else ""
        candidate = opening + ", ".join([*shown, piece]) + suffix + closing
        if shown and len(candidate) > width:
            break
        shown.append(piece)
    hidden = len(pieces) - len(shown)
    suffix = f", +{hidden} more" if hidden else ""
    return _clip(opening + ", ".join(shown) + suffix + closing, width)


def _clip(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: max(width - 1, 0)] + _ELLIPSIS
