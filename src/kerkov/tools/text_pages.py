"""Split a text file into parts that each reach the model whole."""

from dataclasses import dataclass
from typing import Optional

MIN_PAGE_CHARS = 200
MAX_SECTIONS_CHARS = 1000


@dataclass(frozen=True)
class TextPage:
    """One part of a text and where the next one starts."""

    output: str
    next_offset: Optional[int]


def markdown_sections(text: str) -> list[tuple[int, str]]:
    """Offsets and titles of the `##` headings outside code fences."""
    sections = []
    position, fence = 0, ""
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[: len(stripped) - len(stripped.lstrip(stripped[0]))]
        elif line.startswith("## "):
            sections.append((position, stripped[3:]))
        position += len(line)
    return sections


def _footer(start: int, end: int, total: int, sections: list[tuple[int, str]]) -> str:
    """Say how to go on, listing later sections while they fit."""
    lines = [f"[Characters {start}-{end} of {total}. Continue with offset={end}.]"]
    listed = 0
    for count, (offset, title) in enumerate(sections):
        entry = f"offset={offset}: {title}"
        listed += len(entry) + 1
        if listed > MAX_SECTIONS_CHARS:
            lines.append(f"… and {len(sections) - count} more sections")
            break
        lines.append(entry)
    if sections:
        lines.insert(1, "Later sections:")
    return "\n\n" + "\n".join(lines)


def page_text(
    text: str,
    offset: int,
    *,
    max_chars: int,
    max_bytes: int,
    sections: list[tuple[int, str]],
) -> TextPage:
    """The part of `text` at `offset`, ending at a line where one is near."""
    rest = text[offset:]
    if len(rest) <= max_chars and len(rest.encode("utf-8")) <= max_bytes:
        return TextPage(rest, None)
    later = [section for section in sections if section[0] > offset]
    total = len(text)
    # The final footer lists no more than this one, so the page cannot overflow.
    reserved = _footer(offset, total, total, later)
    chars = max(max_chars - len(reserved), MIN_PAGE_CHARS)
    size = max(max_bytes - len(reserved.encode("utf-8")), MIN_PAGE_CHARS)
    page = rest[:chars].encode("utf-8")[:size].decode("utf-8", errors="ignore")
    if len(page) == len(rest):
        return TextPage(rest, None)
    line_end = page.rfind("\n") + 1
    if line_end > len(page) // 2:
        page = page[:line_end]
    end = offset + len(page)
    footer = _footer(offset, end, total, [s for s in later if s[0] >= end])
    return TextPage(page + footer, end)
