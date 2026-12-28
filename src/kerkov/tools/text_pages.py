"""Split a text file into parts that each reach the model whole."""

from dataclasses import dataclass
from typing import Optional

MIN_PAGE_CHARS = 200
MAX_SECTIONS_BYTES = 1000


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


def _footer(
    start: int, end: int, total: int, sections: list[tuple[int, str]], limit: int
) -> str:
    """Say how to go on, listing later sections while they fit."""
    lines = [f"[Characters {start}-{end} of {total}. Continue with offset={end}.]"]
    listed = 0
    for count, (offset, title) in enumerate(sections):
        entry = f"offset={offset}: {title}"
        listed += len(entry.encode("utf-8")) + 1
        if listed > limit:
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
    # The list of sections is a convenience; the page must fit with it.
    limit = min(MAX_SECTIONS_BYTES, max_chars // 4, max_bytes // 4)
    reserved = _footer(offset, total, total, later, limit)
    chars = max(max_chars - len(reserved), MIN_PAGE_CHARS)
    size = max(max_bytes - len(reserved.encode("utf-8")), MIN_PAGE_CHARS)
    while True:
        page = rest[:chars].encode("utf-8")[:size].decode("utf-8", errors="ignore")
        if len(page) == len(rest):
            return TextPage(rest, None)
        line_end = page.rfind("\n") + 1
        if line_end > len(page) // 2:
            page = page[:line_end]
        end = offset + len(page)
        remaining = [section for section in later if section[0] >= end]
        output = page + _footer(offset, end, total, remaining, limit)
        # Passing a long heading can let more of the later ones into this footer
        # than into the reserved one, so measure the page as it will be sent.
        extra_chars = max(len(output) - max_chars, 0)
        extra_bytes = max(len(output.encode("utf-8")) - max_bytes, 0)
        if (not extra_chars or chars == MIN_PAGE_CHARS) and (
            not extra_bytes or size == MIN_PAGE_CHARS
        ):
            return TextPage(output, end)
        chars = max(chars - extra_chars, MIN_PAGE_CHARS)
        size = max(size - extra_bytes, MIN_PAGE_CHARS)
