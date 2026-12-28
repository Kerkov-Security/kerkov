"""Which parts of which files `read` has returned to a model."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

MAX_LISTED_RANGES = 8


@dataclass(frozen=True)
class FileRead:
    """One span of one version of a file, in characters and in lines."""

    path: str
    start: int
    end: int
    total: int
    first_line: int
    last_line: int
    total_lines: int
    size_bytes: int
    mtime_ns: int


@dataclass
class FileCoverage:
    """What has been read of one file as it is on disk now."""

    path: Path
    changed: bool = False
    complete: bool = False
    total_lines: int = 0
    lines: List[Tuple[int, int]] = field(default_factory=list)

    def describe(self) -> str:
        if self.changed:
            return "changed or removed since it was read"
        if self.complete:
            return "read"
        spans = ", ".join(
            str(first) if first == last else f"{first}-{last}"
            for first, last in self.lines[:MAX_LISTED_RANGES]
        )
        omitted = len(self.lines) - MAX_LISTED_RANGES
        if omitted > 0:
            noun = "range" if omitted == 1 else "ranges"
            spans += f" and {omitted} more {noun}"
        return f"partly read: lines {spans} of {self.total_lines}"


def path_key(path: str | Path) -> str:
    """The same key for every spelling of a path the system treats as one."""
    return os.path.normcase(str(path))


def _merge(spans: Iterable[Tuple[int, int]], gap: int) -> List[Tuple[int, int]]:
    """Join spans that overlap or are at most `gap` apart."""
    merged: List[Tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + gap:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def file_coverage(reads: Iterable[FileRead]) -> Dict[str, FileCoverage]:
    """Combine the reads of each file, ignoring those of an older version."""
    by_path: Dict[str, List[FileRead]] = {}
    for entry in reads:
        by_path.setdefault(path_key(entry.path), []).append(entry)
    return {key: _cover(entries) for key, entries in by_path.items()}


def _cover(entries: List[FileRead]) -> FileCoverage:
    path = Path(entries[-1].path)
    try:
        stat = path.stat()
        version = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return FileCoverage(path, changed=True)
    current = [e for e in entries if (e.size_bytes, e.mtime_ns) == version]
    if not current:
        return FileCoverage(path, changed=True)
    spans = _merge(((e.start, e.end) for e in current), gap=0)
    return FileCoverage(
        path,
        complete=spans == [(0, current[0].total)],
        total_lines=current[0].total_lines,
        lines=_merge(((e.first_line, e.last_line) for e in current), gap=1),
    )
