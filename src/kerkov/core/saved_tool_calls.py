"""Read back what a saved tool message says about its call.

A transcript keeps only the text the model was given, so this recovers the
status, output and metadata that both front ends show after a resume.
"""

import ast
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional

from kerkov.core.approval_types import RULE_DENIAL_MESSAGE
from kerkov.core.conversation_engine import formatted_tool_result_success
from kerkov.core.tool_output import split_tool_output
from kerkov.providers.replay import is_missing_tool_result

DENIED_PREFIX = "User denied"
ERROR_PREFIX = "Error: "
METADATA_PREFIX = "Metadata: "
# Parsing is on the event loop, and a clipped result's metadata is far smaller.
MAX_METADATA_CHARS = 64_000


class SavedStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    DENIED_BY_RULE = "denied_by_rule"
    INTERRUPTED = "interrupted"
    SKIPPED = "skipped"
    # Restore's stand-in for a missing result: the call may or may not have run.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SavedResult:
    status: SavedStatus
    output: str = ""
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def read_saved_result(content: str) -> SavedResult:
    if is_missing_tool_result(content):
        return SavedResult(SavedStatus.UNKNOWN)
    success = formatted_tool_result_success(content)
    if success is None:
        return _read_notice(content)
    header, output = split_tool_output(content)
    if not success:
        return SavedResult(SavedStatus.FAILED, output, _error_line(header))
    return SavedResult(SavedStatus.SUCCEEDED, output, metadata=_metadata(header))


def _read_notice(content: str) -> SavedResult:
    """Classify the text the engine saves for a call that returned no result."""
    if content.startswith(DENIED_PREFIX):
        return SavedResult(SavedStatus.DENIED)
    if content.startswith(RULE_DENIAL_MESSAGE):
        return SavedResult(SavedStatus.DENIED_BY_RULE)
    lowered = content.lower()
    if lowered.startswith("skipped"):
        return SavedResult(SavedStatus.SKIPPED)
    if "interrupted" in lowered:
        return SavedResult(SavedStatus.INTERRUPTED)
    # An unknown tool or malformed arguments: the call was rejected, not run.
    lines = content.strip().splitlines()
    return SavedResult(SavedStatus.FAILED, error=lines[0] if lines else None)


def _error_line(header: str) -> Optional[str]:
    for line in header.splitlines():
        if line.startswith(ERROR_PREFIX):
            return line[len(ERROR_PREFIX) :]
    return None


def _metadata(header: str) -> Dict[str, Any]:
    """The metadata `format_tool_result` wrote as a Python literal, if readable."""
    line = next(
        (line for line in header.splitlines() if line.startswith(METADATA_PREFIX)), ""
    )
    if not line or len(line) > MAX_METADATA_CHARS:
        return {}
    try:
        value = ast.literal_eval(line[len(METADATA_PREFIX) :])
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}
