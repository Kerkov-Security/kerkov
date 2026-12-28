"""Number a file's lines and split them into parts that each reach the model whole."""

from dataclasses import dataclass
from typing import Optional, Sequence

from kerkov.core.config_manager import ConfigManager
from kerkov.core.tool_call_context import current_tool_call

MIN_READ_BYTES = 6000
MAX_READ_BYTES = 60000
MAX_SECTIONS_BYTES = 1000
_NOTICE_BYTES = 130
_LIST_FRAME_BYTES = 50


def file_read_budget(config: ConfigManager) -> int:
    """Bytes one call may return, sized to the window of the model that asked.

    A token is at least one byte, so holding a batch to as many bytes as there are
    free tokens keeps parallel reads from overflowing the window without an estimate.
    """
    if config.file_read_max_bytes is not None:
        return config.file_read_max_bytes
    call = current_tool_call()
    window = call.context_window or config.max_context_tokens
    budget = min(window * 3 // 10, MAX_READ_BYTES)
    if call.free_context is not None:
        budget = min(budget, call.free_context)
    return max(budget, MIN_READ_BYTES)


@dataclass(frozen=True)
class TextPage:
    """Numbered lines of a text, and the span of it they cover."""

    output: str
    first_line: int
    last_line: int
    total_lines: int
    start: int
    end: int


@dataclass(frozen=True)
class _Part:
    """The lines that fit a budget; `cut` when the last one is unfinished."""

    body: str
    last_line: int
    end: int
    cut: bool


def split_lines(text: str) -> list[str]:
    """Lines as an editor numbers them: only a newline ends one."""
    lines = text.split("\n")
    if len(lines) > 1 and not lines[-1]:
        lines.pop()
    return lines


def markdown_sections(text: str) -> list[tuple[int, str]]:
    """Line numbers and titles of the `##` headings outside code fences."""
    sections = []
    fence = ""
    for number, line in enumerate(split_lines(text), start=1):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[: len(stripped) - len(stripped.lstrip(stripped[0]))]
        elif line.startswith("## "):
            sections.append((number, stripped[3:]))
    return sections


def _fill(
    lines: Sequence[str], first: int, final: int, column: int, start: int, budget: int
) -> _Part:
    """Number lines from `first` until `final` or the budget is reached."""
    entries: list[str] = []
    used, end, number = 0, start, first
    while number <= final:
        content = lines[number - 1][column if number == first else 0 :]
        prefix = f"{number}\t"
        entry = f"{prefix}{content}"
        size = len(entry.encode("utf-8")) + (1 if entries else 0)
        if used + size > budget:
            if entries:
                break
            kept = entry.encode("utf-8")[: max(0, budget)].decode(
                "utf-8", errors="ignore"
            )
            if len(kept) <= len(prefix):
                raise ValueError(
                    "FILE_READ_MAX_BYTES is too small for a numbered character and notice"
                )
            return _Part(kept, number, start + len(kept) - len(prefix), True)
        entries.append(entry)
        used += size
        end += len(content) + 1
        number += 1
    return _Part("\n".join(entries), number - 1, end, False)


def _section_list(sections: Sequence[tuple[int, str]], limit: int) -> str:
    """Where the later sections start, while they fit."""
    listed = ["Later sections:"]
    used = 0
    for count, (number, title) in enumerate(sections):
        entry = f"start_line={number}: {title}"
        used += len(entry.encode("utf-8")) + 1
        if used > limit:
            listed.append(f"… and {len(sections) - count} more sections")
            break
        listed.append(entry)
    return "\n".join(listed) + "\n"


def _notice(part: _Part, first: int, final: int, total: int, column: int) -> str:
    """Say which lines these are and how to go on."""
    if part.cut:
        covered = f"part of line {first} of {total}"
        following = f" Continue with char_offset={part.end}."
    else:
        covered = f"lines {first}-{part.last_line} of {total}"
        if column:
            covered += f", from inside line {first}"
        following = (
            f" Continue with start_line={part.last_line + 1}."
            if part.last_line < final
            else ""
        )
    return f"[PARTIAL: {covered}.{following}]\n"


def page_text(
    text: str,
    *,
    max_bytes: int,
    start_line: int = 1,
    end_line: Optional[int] = None,
    char_offset: Optional[int] = None,
    sections: Sequence[tuple[int, str]] = (),
) -> TextPage:
    """The requested lines, or as many as fit, under a notice if any are missing."""
    lines = split_lines(text)
    total = len(lines)
    if not text:
        return TextPage("", 1, 1, 1, 0, 0)
    final = min(end_line or total, total)
    if char_offset is None:
        first, column = start_line, 0
        start = sum(len(line) + 1 for line in lines[: first - 1])
    else:
        start = char_offset
        first = text.count("\n", 0, start) + 1
        column = start - (text.rfind("\n", 0, start) + 1)

    def page(part: _Part, notice: str = "") -> TextPage:
        end = min(part.end, len(text))
        return TextPage(notice + part.body, first, part.last_line, total, start, end)

    if start == 0 and final == total:
        whole = _fill(lines, first, final, column, start, max_bytes)
        if whole.last_line == total and not whole.cut:
            return page(whole)
    later = [section for section in sections if section[0] > first]
    # The list of sections is a convenience; the part must fit with it.
    limit = min(MAX_SECTIONS_BYTES, max_bytes // 4)
    reserved = _NOTICE_BYTES + (limit + _LIST_FRAME_BYTES if later else 0)
    # Small pages may fit the actual notice even when the normal reserve is too big.
    budget = max_bytes - reserved if reserved <= max_bytes // 2 else max_bytes
    while True:
        part = _fill(lines, first, final, column, start, budget)
        notice = _notice(part, first, final, total, column)
        room = max_bytes - len(notice.encode("utf-8")) - len(part.body.encode("utf-8"))
        if room >= 0:
            break
        budget += room
    later = [section for section in later if section[0] > part.last_line]
    if later and part.last_line < final:
        hints = _section_list(later, limit)
        if len(hints.encode("utf-8")) <= room:
            notice += hints
    return page(part, notice)
