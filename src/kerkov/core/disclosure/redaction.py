"""Mask sensitive draft text before any preview, excerpt or file write."""

from __future__ import annotations

import asyncio
import json
import re
from bisect import bisect_right
from dataclasses import dataclass, field
from itertools import accumulate
from urllib.parse import quote, quote_plus, unquote, unquote_plus

from kerkov.core.knowledge_base import FindingsLedger, LedgerEntry, LedgerSection

_KEY_LABEL = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
_PRIVATE_KEY = re.compile("-----BEGIN " + _KEY_LABEL, re.I)
_KEY_END = re.compile("-----END " + _KEY_LABEL, re.I)
_JSON_ESCAPES = re.compile(r'(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))+')
_ASSIGNMENT = r"""[\\'"\s]*(?:[:=]|\bis\b)"""
_SECRET_NAME = r"(?:password|passwd|secret|api[-_ ]?key|access[-_ ]?key|token)"
# Only skip -p where the command gives the flag an unambiguous meaning.
# Elsewhere even a short sequence of digits may be a password.
_SAFE_P_PREFIX = re.compile(
    r"^\s*(?:\$\s+)?(?:mkdir\s+-p(?=\s)"
    r"|(?:ssh|http-server)\s+-p(?=\s*[0-9]{1,5}(?:\s|$)))"
)
_PATTERNS = {
    "authorization": re.compile(rf"\bauthorization\b{_ASSIGNMENT}|\bbearer\s+\S", re.I),
    "cookie": re.compile(rf"\bcookie\b{_ASSIGNMENT}", re.I),
    "secret field": re.compile(
        rf"(?:{_SECRET_NAME}|passphrase|private[-_ ]?key){_ASSIGNMENT}", re.I
    ),
    "command credential": re.compile(
        rf"(?<!\S)(?:--(?:[\w-]+[-_])?(?:{_SECRET_NAME}|pass|passphrase)(?:\s+|=)\S"
        r"""|(?:-u(?!(?:\s+|=)['"]?https?://[^\s/])|--user)"""
        r"(?:\s+|=)?[^\s:]*:\S|-p\s*\S)",
        re.I,
    ),
    "token": re.compile(
        r"\b(?:sk-|hf_|gh[pousr]_|github_pat_|AKIA)[\w-]{8,}"
        r"|\beyJ[\w-]+\.[\w-]+\.[\w-]+"
    ),
    "URL credentials": re.compile(r"://[^\s/@]+@"),
}


@dataclass(frozen=True)
class RedactedDraft:
    """Draft and review checklist, with no copies of matched values."""

    text: str = field(repr=False)
    masked: tuple[str, ...]


async def redact_draft(text: str, ledger: FindingsLedger) -> RedactedDraft:
    """Read the full tree's credentials, propagating failures to block export."""
    rows = await ledger.list(section=LedgerSection.CREDENTIALS)
    return await asyncio.to_thread(_redact, text, rows)


def _values(rows: list[LedgerEntry]) -> set[str]:
    values = set()
    for row in rows:
        for key in ("secret", "password"):
            value = row.entry.get(key)
            if value is None or value == "":
                continue
            # Include booleans too. A recorded credential must be masked in
            # both its ledger display form and its JSON representation.
            if isinstance(value, (bool, int, float)):
                values.update((str(value), json.dumps(value)))
                continue
            if not isinstance(value, str):
                raise ValueError("Cannot redact a structured ledger credential.")
            normalized = value.replace("\r\n", "\n")
            values.update(
                (
                    value,
                    normalized,
                    normalized.replace("\n", "\r\n"),
                    json.dumps(value)[1:-1],
                    json.dumps(value, ensure_ascii=False)[1:-1],
                    quote(value, safe=""),
                    quote_plus(value),
                )
            )
    return values


def _matching_lines(lines: list[str], values: set[str]) -> set[int]:
    # Keep the original line boundaries even when a decoded value contains newlines.
    starts = list(accumulate(map(len, lines), initial=0))
    text = "".join(lines)
    hidden = set()
    for value in values:
        start = text.find(value)
        while start >= 0:
            first = bisect_right(starts, start) - 1
            end = bisect_right(starts, start + len(value) - 1)
            hidden.update(range(first, end))
            start = text.find(value, start + 1)
    return hidden


def _credential_lines(lines: list[str], values: set[str]) -> set[int]:
    if not values:
        return set()
    hidden = _matching_lines(lines, values)
    if any("%" in line for line in lines):
        hidden.update(_matching_lines([unquote(line) for line in lines], values))
    if any("+" in line for line in lines):
        hidden.update(_matching_lines([unquote_plus(line) for line in lines], values))
    if any("\\" in line for line in lines):
        # Decode adjacent JSON escapes together so surrogate pairs stay intact.
        decoded = [
            _JSON_ESCAPES.sub(lambda m: json.loads(f'"{m[0]}"'), line) for line in lines
        ]
        hidden.update(_matching_lines(decoded, values))
    return hidden


def _redact(text: str, rows: list[LedgerEntry]) -> RedactedDraft:
    lines = text.splitlines(keepends=True)
    masked = set()
    private_key = continuation = False
    # Mark original lines first. Replacing a short secret can hide the start
    # of another value, a sensitive header, or the end of a key block.
    hidden = _credential_lines(lines, _values(rows))
    if hidden:
        masked.add("ledger credential")
    for index, line in enumerate(lines):
        if _PRIVATE_KEY.search(line):
            private_key = True
            masked.add("private key")
        continuation = continuation and line.startswith((" ", "\t"))
        if private_key or continuation:
            hidden.add(index)
        if private_key and _KEY_END.search(line):
            private_key = False
        safe_prefix = _SAFE_P_PREFIX.match(line)
        for name, pattern in _PATTERNS.items():
            start = (
                safe_prefix.end() if safe_prefix and name == "command credential" else 0
            )
            if pattern.search(line, start):
                masked.add(name)
                hidden.add(index)
                continuation = True

    for index in hidden:
        line = lines[index]
        lines[index] = "[redacted]" + line[len(line.rstrip("\r\n")) :]
    return RedactedDraft("".join(lines), tuple(sorted(masked)))
