"""Markdown for transcript rows: the parser, and where a stream may split."""

from __future__ import annotations

import asyncio
import re
from typing import Optional

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore

# A streamed reply starts a new Markdown widget once its current one holds this
# many lines, so each append re-renders a bounded block rather than the whole
# reply. A cut at a blank line separates blocks exactly; without one, the cut
# is made anyway at twice the length and the reply is re-rendered whole once
# the stream ends.
STREAM_CHUNK_LINES = 40
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")


def markdown_parser() -> MarkdownIt:
    """GFM-like Markdown that keeps every newline as a line break.

    Replies often carry line-oriented text (port lists, hashes, command
    output) without fencing it; CommonMark's soft breaks would join it into
    one paragraph.
    """
    parser = MarkdownIt("gfm-like")
    parser.core.ruler.push("hard_breaks", _hard_breaks)
    return parser


def _hard_breaks(state: StateCore) -> None:
    for token in state.tokens:
        for child in token.children or ():
            if child.type == "softbreak":
                child.type = "hardbreak"


def stream_split(
    text: str, rendered: int, min_lines: int = STREAM_CHUNK_LINES
) -> Optional[tuple[int, bool]]:
    """Where `text` may continue in a new widget, and whether the cut is clean.

    Only offsets from `rendered` on are candidates, since text before it is
    already on screen. A cut needs the next line's first character, and is
    never made inside a fence, before a table row or before indented text.
    """
    if text.count("\n") < min_lines:
        return None
    fence: Optional[str] = None
    lines = 0
    start = 0
    while (end := text.find("\n", start)) != -1:
        line = text[start:end]
        start = end + 1
        lines += 1
        if match := _FENCE.match(line):
            marker = match[1]
            suffix = line[match.end() :]
            if fence is None:
                if marker[0] != "`" or "`" not in suffix:
                    fence = marker
            elif marker.startswith(fence) and not suffix.strip(" \t\r"):
                fence = None
        if fence or lines < min_lines or not rendered <= start < len(text):
            continue
        following = text[start]
        if following.isspace() or following == "|":
            continue
        if not line.strip():
            return start, True
        if lines >= 2 * min_lines:
            return start, False
    return None


async def drain(queue: "asyncio.Queue[Optional[str]]") -> tuple[str, bool]:
    """Everything queued so far, waiting for at least one item; True at the end."""
    parts = []
    item = await queue.get()
    while item is not None:
        parts.append(item)
        if queue.empty():
            return "".join(parts), False
        item = queue.get_nowait()
    return "".join(parts), True
