"""List and search workspace files without running a command."""

import asyncio
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import regex
from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.knowledge_base.file_reads import (
    FileCoverage,
    FileRead,
    file_coverage,
    path_key,
)
from kerkov.core.run_workspace import get_current_workspace, resolve_file_path
from kerkov.core.tool_call_context import current_tool_call
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.text_pages import file_read_budget

SKIPPED_DIRECTORIES = frozenset({".git", ".hg", ".svn", "node_modules"})
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_RESULTS = 5000
MAX_LINE_CHARS = 200
MAX_PAGE_BYTES = 20000
SEARCH_TIMEOUT_SECONDS = 30.0
_BINARY_PROBE_BYTES = 8192


class SearchFilesParams(ToolParams):
    pattern: Optional[str] = Field(
        default=None,
        description="Regular expression; omit it to list files",
    )
    path: str = Field(default=".", description="Workspace directory or file")
    glob: Optional[str] = Field(
        default=None, description="e.g. *.{ts,tsx} or src/**/*.cs"
    )
    ignore_case: bool = Field(default=False)
    opened: bool = Field(default=False, description="List only files `read` opened")
    skip: int = Field(default=0, description="Results to skip")


@dataclass
class _Search:
    """What one walk found and what it could not cover."""

    deadline: float
    cancelled: threading.Event
    results: List[Tuple[str, str]] = field(default_factory=list)
    searched: int = 0
    unread: int = 0
    withheld: int = 0
    skipped_directories: set[str] = field(default_factory=set)
    unlisted_directories: int = 0
    stopped: Optional[str] = None
    # What `read` returned of each file; None when nothing records it.
    coverage: Optional[Dict[str, FileCoverage]] = None
    reads_unavailable: bool = False
    read_fully: int = 0
    read_partly: int = 0

    def add_file(self, path: Path, shown: str) -> None:
        """List a file, marked with what has been read of it."""
        covered = (self.coverage or {}).get(path_key(path))
        if covered is not None:
            shown += f" [{covered.describe()}]"
            self.read_fully += covered.complete
            self.read_partly += not covered.complete and not covered.changed
        self.results.append((shown, ""))

    def note_unlisted(self, _error: OSError) -> None:
        self.unlisted_directories += 1

    @property
    def gap(self) -> Optional[str]:
        """Why the search covered less than it was asked to, if it did."""
        if self.stopped:
            return f"{self.stopped}; narrow path, glob or pattern"
        if self.unlisted_directories:
            return f"{self.unlisted_directories} directories could not be opened"
        return None

    def should_stop(self) -> bool:
        if self.stopped is None:
            if self.cancelled.is_set():
                self.stopped = "the search was cancelled"
            elif time.monotonic() >= self.deadline:
                self.stopped = f"it reached {SEARCH_TIMEOUT_SECONDS:g} seconds"
            elif len(self.results) >= MAX_RESULTS:
                self.stopped = f"it reached {MAX_RESULTS} results"
        return self.stopped is not None


def glob_expression(glob: str) -> str:
    """Translate a glob with `**` and `{a,b}` into a regular expression."""
    parts: List[str] = []
    position, depth = 0, 0
    while position < len(glob):
        if glob.startswith("**/", position):
            parts.append("(?:.*/)?")
            position += 3
            continue
        if glob.startswith("**", position):
            parts.append(".*")
            position += 2
            continue
        character = glob[position]
        if character == "{":
            depth += 1
            parts.append("(?:")
        elif character == "}" and depth:
            depth -= 1
            parts.append(")")
        elif character == "," and depth:
            parts.append("|")
        else:
            parts.append(
                {"*": "[^/]*", "?": "[^/]"}.get(character, regex.escape(character))
            )
        position += 1
    if depth:
        raise ValueError("glob has an unclosed {")
    return "".join(parts)


def _leads_elsewhere(path: str) -> bool:
    """Whether a directory is a symlink or, on Windows, a junction."""
    if os.path.islink(path):
        return True
    return os.name == "nt" and os.path.normcase(
        os.path.realpath(path)
    ) != os.path.normcase(path)


def _is_regular_file(path: Path) -> bool:
    """False for links, and for pipes and devices, where a read could block."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _walk(target: Path, search: _Search) -> Iterator[Path]:
    """Yield regular files in a stable order, never leaving `target`."""
    if target.is_file():
        yield target
        return
    for directory, names, files in os.walk(target, onerror=search.note_unlisted):
        if search.should_stop():
            return
        kept = []
        for name in sorted(names):
            if search.should_stop():
                return
            if name in SKIPPED_DIRECTORIES:
                search.skipped_directories.add(name)
            elif not _leads_elsewhere(os.path.join(directory, name)):
                kept.append(name)
        names[:] = kept
        for name in sorted(files):
            if search.should_stop():
                return
            path = Path(directory, name)
            if _is_regular_file(path):
                yield path


def _opened(target: Path, root: Path, search: _Search) -> Iterator[Path]:
    """Files `read` opened below `target`, and any outside for the whole workspace."""
    for key in sorted(search.coverage or {}):
        path = (search.coverage or {})[key].path
        if path.is_relative_to(target) or (
            target == root and not path.is_relative_to(root)
        ):
            yield path


def _load_text(path: Path) -> Optional[Tuple[str, bool]]:
    """A file's text and whether `read` can open it, or None if it is not text."""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:_BINARY_PROBE_BYTES]:
        return None
    try:
        text, exact = data.decode("utf-8"), True
    except UnicodeDecodeError:
        text, exact = data.decode("latin-1"), False
    # `read` counts characters after this translation, so offsets must too.
    return text.replace("\r\n", "\n").replace("\r", "\n"), exact


def _shorten(line: str, column: int) -> Tuple[str, Optional[int]]:
    """The line, or the part around the match and the column where it starts."""
    stripped = line.strip()
    if len(stripped) <= MAX_LINE_CHARS:
        return stripped, None
    start = max(column - MAX_LINE_CHARS // 4, 0)
    end = start + MAX_LINE_CHARS
    excerpt = (
        ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
    )
    return excerpt.strip(), start


def _matching_lines(
    text: str, exact: bool, expression: Any, search: _Search
) -> Iterator[str]:
    """One entry per line that starts a match."""
    line_number, counted_to, last_line = 1, 0, 0
    remaining = max(search.deadline - time.monotonic(), 0.01)
    # `concurrent` releases the GIL, so a slow pattern cannot stall the event loop.
    for match in expression.finditer(text, timeout=remaining, concurrent=True):
        position = match.start()
        if position == len(text) and text.endswith("\n"):
            return  # An empty match after the last newline is on no line.
        line_number += text.count("\n", counted_to, position)
        counted_to = position
        if line_number == last_line:
            continue
        last_line = line_number
        start = text.rfind("\n", 0, position) + 1
        end = text.find("\n", position)
        line = text[start : end if end >= 0 else len(text)]
        excerpt, column = _shorten(line, position - start)
        where = str(line_number)
        if exact and column is not None:
            where += f" @{start + column}"
        yield f"  {where}: {excerpt}"


class SearchFilesTool(BaseTool):
    """Find files and text in the engagement workspace."""

    def __init__(self, config: Optional[ConfigManager] = None):
        self._config = config
        super().__init__(
            name="search_files",
            description=(
                "List or search workspace files. `@N` after a line number is a "
                "`char_offset` for `read`."
            ),
        )

    def get_params_class(self) -> type[SearchFilesParams]:
        return SearchFilesParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Offer the whole tool: it cannot leave the workspace."""
        return ApprovalScope.whole_tool(volatile=("skip",))

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        if not isinstance(toolParams, SearchFilesParams):
            return "invalid search_files parameters"
        if not toolParams.path.strip() or "\0" in toolParams.path:
            return "path must be a workspace path"
        if toolParams.skip < 0:
            return "skip must be 0 or greater"
        if toolParams.pattern is not None:
            if not toolParams.pattern:
                return "pattern must not be empty; omit it to list files"
            try:
                regex.compile(toolParams.pattern)
            except regex.error as exc:
                return f"pattern is not a valid regular expression: {exc}"
            if toolParams.opened:
                return "opened lists files; omit pattern"
        if toolParams.glob is not None:
            if not toolParams.glob.strip():
                return "glob must not be empty"
            try:
                glob_expression(toolParams.glob)
            except ValueError as exc:
                return str(exc)
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        if not isinstance(toolParams, SearchFilesParams):
            raise TypeError("expected SearchFilesParams")
        cancelled = threading.Event()
        load = current_tool_call().load_file_reads
        if toolParams.opened and load is None:
            return self._failure("Files read are recorded only with KB_ENABLED=true")
        reads: Optional[List[FileRead]] = None
        reads_unavailable = False
        if load and toolParams.pattern is None:
            try:
                reads = await load()
            except Exception as exc:
                self.logger.warning(
                    f"Could not load file read history: {type(exc).__name__}"
                )
                if toolParams.opened:
                    return self._failure("The record of files read could not be loaded")
                reads_unavailable = True
        try:
            return await asyncio.to_thread(
                self._run, toolParams, cancelled, reads, reads_unavailable
            )
        except asyncio.CancelledError:
            cancelled.set()
            raise

    def _run(
        self,
        params: SearchFilesParams,
        cancelled: threading.Event,
        reads: Optional[List[FileRead]],
        reads_unavailable: bool,
    ) -> ToolResult:
        workspace = get_current_workspace()
        if workspace is None:
            return self._failure("There is no active engagement workspace to search")
        root = workspace.resolve()
        try:
            target = resolve_file_path(params.path)
        except (OSError, RuntimeError, ValueError) as exc:
            return self._failure(str(exc))
        if not target.is_relative_to(root):
            return self._failure(
                f"search_files covers only the engagement workspace: {root}. "
                "Clone or copy the files there first"
            )
        if not target.exists():
            return self._failure(f"Path not found: {params.path}")
        search = _Search(time.monotonic() + SEARCH_TIMEOUT_SECONDS, cancelled)
        if reads is not None:
            search.coverage = file_coverage(reads)
        search.reads_unavailable = reads_unavailable
        self._collect(params, root, target, search)
        return self._page(params, search)

    @staticmethod
    def _failure(message: str) -> ToolResult:
        return ToolResult(success=False, output="", error=message)

    @staticmethod
    def _collect(
        params: SearchFilesParams, root: Path, target: Path, search: _Search
    ) -> None:
        flags = regex.MULTILINE | (regex.IGNORECASE if params.ignore_case else 0)
        expression = regex.compile(params.pattern, flags) if params.pattern else None
        wanted = regex.compile(glob_expression(params.glob)) if params.glob else None
        whole_path = params.glob is not None and "/" in params.glob
        base = target if target.is_dir() else target.parent
        denied = current_tool_call().denied_by_rule
        for path in (
            _opened(target, root, search) if params.opened else _walk(target, search)
        ):
            if search.should_stop():
                return
            inside = path.is_relative_to(base)
            subject = (
                path.relative_to(base).as_posix()
                if whole_path and inside
                else path.name
            )
            if wanted is not None and not wanted.fullmatch(subject):
                continue
            if denied("read", {"file_path": str(path)}):
                search.withheld += 1
                continue
            shown = (path.relative_to(root) if inside else path).as_posix()
            if expression is None:
                search.searched += 1
                search.add_file(path, shown)
                continue
            loaded = _load_text(path)
            if loaded is None:
                search.unread += 1
                continue
            try:
                for entry in _matching_lines(*loaded, expression, search):
                    search.results.append((shown, entry))
                    if search.should_stop():
                        return
            except TimeoutError:
                search.stopped = f"the pattern was too slow on {shown}"
                return
            search.searched += 1

    def _page(self, params: SearchFilesParams, search: _Search) -> ToolResult:
        """Render results from `skip` on, with what the search left out."""
        total = len(search.results)
        if params.skip and params.skip >= total:
            return self._failure(f"skip {params.skip} is past the last of {total}")
        summary = self._summary(params, search, total, total)
        budget = min(file_read_budget(self._config or get_config()), MAX_PAGE_BYTES)
        budget -= len(summary.encode("utf-8"))
        lines: List[str] = []
        used, shown_to, heading = 0, params.skip, None
        for name, entry in search.results[params.skip :]:
            added = [entry] if entry and name == heading else [name, entry]
            added = [line for line in added if line]
            size = sum(len(line.encode("utf-8")) + 1 for line in added)
            if used + size > budget:
                if lines:
                    break
                # Keep the path and location usable even when one excerpt is too wide.
                location, _, excerpt = entry.partition(": ")
                prefix = f"{location}: "
                room = budget - len(f"{name}\n{prefix}…\n".encode("utf-8"))
                if not entry or room < 0:
                    return self._failure(
                        "The page limit is too small for this file path"
                    )
                text = excerpt.encode("utf-8")[:room].decode("utf-8", errors="ignore")
                lines.extend([name, f"{prefix}{text}…"])
                shown_to += 1
                break
            lines.extend(added)
            used += size
            heading = name
            shown_to += 1
        following = shown_to if shown_to < total else None
        lines.append(self._summary(params, search, shown_to, following))
        return ToolResult(
            success=True,
            output="\n".join(lines),
            metadata={
                "results": total,
                "next_skip": following,
                "complete": search.gap is None,
            },
        )

    @staticmethod
    def _summary(
        params: SearchFilesParams,
        search: _Search,
        shown_to: int,
        following: Optional[int],
    ) -> str:
        total = len(search.results)
        noun = "matching line" if params.pattern else "file"
        noun += "" if total == 1 else "s"
        notes = [f"{total} {noun}" if total else f"No {noun}"]
        if following is not None or params.skip:
            notes[0] = f"{noun} {params.skip + 1}-{shown_to} of {total}"
        if following is not None:
            notes.append(f"continue with skip={following}")
        if params.pattern:
            notes.append(f"{search.searched} files searched")
        elif search.coverage is not None:
            notes.append(f"{search.read_fully} read in full")
            notes.append(f"{search.read_partly} in part")
        elif search.reads_unavailable:
            notes.append("which files were read is unknown: the record did not load")
        if search.unread:
            notes.append(f"{search.unread} binary, unreadable or over 10 MB")
        if search.withheld:
            notes.append(f"{search.withheld} withheld by deny rules for read")
        if search.skipped_directories:
            notes.append("skipped " + ", ".join(sorted(search.skipped_directories)))
        if search.gap:
            notes.append(f"INCOMPLETE: {search.gap}")
        return f"[{'; '.join(notes)}]"
