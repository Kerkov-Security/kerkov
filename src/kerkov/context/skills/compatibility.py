"""What a skill says about itself, as bounded plain text for listings and prompts."""

import unicodedata
from fnmatch import fnmatchcase
from typing import Collection, Optional, Sequence

from kerkov.context.skills.models import (
    EligibilityResult,
    IneligibilityReason,
    SkillEntry,
)

# The Agent Skills specification's own limits for these two fields.
MAX_DESCRIPTION_CHARS = 1024
MAX_COMPATIBILITY_CHARS = 500
MAX_LABEL_CHARS = 100
MAX_TOOL_NAME_CHARS = 64
MAX_ALLOWED_TOOLS = 100
MAX_NAMES_SHOWN = 10

UNDECLARED_REQUIREMENTS = "requirements not declared"

# Reordering marks can make a line read differently from what it says.
_BIDI_CONTROLS = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e") | frozenset(
    "\u2066\u2067\u2068\u2069"
)


def visible_text(value: str) -> str:
    """Drop characters that would act on a terminal instead of showing."""
    return "".join(
        char
        for char in value
        if unicodedata.category(char) not in ("Cc", "Cs") and char not in _BIDI_CONTROLS
    )


def plain_text(value: str, limit: int) -> str:
    """Put a skill author's text on one line, without control characters."""
    visible = visible_text(" ".join(value.split()))
    if len(visible) <= limit:
        return visible
    return visible[: limit - 1].rstrip() + "…"


def optional_text(value: object, limit: int) -> Optional[str]:
    """`plain_text` for an optional field; anything but text counts as absent."""
    return (plain_text(value, limit) or None) if isinstance(value, str) else None


def parse_allowed_tools(value: object) -> list[str]:
    """Read tool names from `allowed-tools`, dropping any `(...)` argument filter.

    Agents write it as a YAML list or as one string separated by spaces or commas,
    and a filter such as `Bash(git add *)` may contain either separator.
    """
    names: dict[str, None] = {}
    for item in value if isinstance(value, list) else [value]:
        if not isinstance(item, str):
            continue
        name, depth = "", 0
        for char in item + " ":
            if char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            elif depth:
                continue
            elif char == "," or char.isspace():
                cleaned = plain_text(name, MAX_TOOL_NAME_CHARS)
                if cleaned:
                    names[cleaned] = None
                name = ""
            else:
                name += char
            if len(names) >= MAX_ALLOWED_TOOLS:
                return list(names)
    return list(names)


def unavailable_tools(entry: SkillEntry, tool_names: Collection[str]) -> list[str]:
    """Names in `allowed-tools` that match no registered tool, ignoring case."""
    available = [name.lower() for name in tool_names]
    return [
        wanted
        for wanted in entry.allowed_tools
        if not any(fnmatchcase(name, wanted.lower()) for name in available)
    ]


def join_names(names: Sequence[str]) -> str:
    """List names, counting the ones past the display limit."""
    shown = ", ".join(plain_text(n, MAX_LABEL_CHARS) for n in names[:MAX_NAMES_SHOWN])
    hidden = len(names) - MAX_NAMES_SHOWN
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def ineligibility_text(eligibility: EligibilityResult) -> str:
    """Say which checked requirements are unmet; empty when none are."""
    parts = []
    if IneligibilityReason.MISSING_BINS in eligibility.reasons:
        parts.append(f"missing: {join_names(eligibility.missing_bins)}")
    if IneligibilityReason.NEEDS_ELEVATION in eligibility.reasons:
        parts.append("needs elevated privileges")
    return "; ".join(parts)


def compatibility_notes(
    entry: SkillEntry, tool_names: Optional[Collection[str]] = None
) -> list[str]:
    """What the skill declares about where it works, one line per fact."""
    notes = []
    if entry.compatibility:
        notes.append(f"Compatibility: {entry.compatibility}")
    if entry.license:
        notes.append(f"License: {entry.license}")
    missing = unavailable_tools(entry, tool_names) if tool_names is not None else []
    if missing:
        notes.append(f"Tools Kerkov does not have: {join_names(missing)}")
    return notes


def load_notes(
    entry: SkillEntry, tool_names: Optional[Collection[str]] = None
) -> list[str]:
    """`compatibility_notes`, plus a caution when Kerkov had nothing to check."""
    notes = compatibility_notes(entry, tool_names)
    if not entry.requirements_declared:
        notes.append(
            "Requirements: not declared, so Kerkov has not checked that this skill "
            "can run here."
        )
    return notes
