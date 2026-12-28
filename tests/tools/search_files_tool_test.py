"""`search_files` finds text across the workspace and says what it did not cover."""

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.tools import search_files_tool
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.read_tool import ReadTool, ReadToolParams
from kerkov.tools.search_files_tool import SearchFilesParams, SearchFilesTool


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "workspace"
    (root / "repo/src/api").mkdir(parents=True)
    (root / "repo/src/api/auth.cs").write_bytes(
        "// café\r\nclass Auth {\r\n  Login();\r\n}\r\n".encode()
    )
    (root / "repo/src/app.tsx").write_text("Login()\nlogin()\n", encoding="utf-8")
    (root / "repo/readme.md").write_text("Login notes\n", encoding="utf-8")
    token = set_current_workspace(root)
    yield root
    reset_current_workspace(token)


def _search(config: ConfigManager | None = None, **params: Any) -> ToolResult:
    tool = SearchFilesTool(config=config or ConfigManager())
    parsed = SearchFilesParams(**params)
    problem = tool.validate_params(parsed)
    assert problem is None, problem
    return asyncio.run(tool.run(parsed))


def test_a_match_gives_the_line_and_an_offset_that_read_accepts(
    workspace: Path,
) -> None:
    result = _search(pattern=r"Login\(", glob="*.cs")
    assert result.output.splitlines()[0] == "repo/src/api/auth.cs"
    where = result.output.splitlines()[1]
    assert where.startswith("  3 @") and where.endswith(": Login();")
    offset = int(where.split("@")[1].split(":")[0])
    read = asyncio.run(
        ReadTool(config=ConfigManager()).run(
            ReadToolParams(file_path="repo/src/api/auth.cs", offset=offset)
        )
    )
    assert read.output.startswith("  Login();")


@pytest.mark.parametrize(
    "glob, expected",
    [
        ("*.{cs,tsx}", ["repo/src/app.tsx", "repo/src/api/auth.cs"]),
        ("src/*", ["repo/src/app.tsx"]),
        ("src/**/*.cs", ["repo/src/api/auth.cs"]),
        ("**/*.md", ["repo/readme.md"]),
        ("a?p.tsx", ["repo/src/app.tsx"]),
        ("*.c", []),
    ],
)
def test_globs_select_files(workspace: Path, glob: str, expected: list[str]) -> None:
    result = _search(path="repo", glob=glob)
    assert result.output.splitlines()[:-1] == expected
    assert result.metadata["results"] == len(expected)


def test_case_is_significant_unless_ignored(workspace: Path) -> None:
    path = "repo/src/app.tsx"
    assert _search(pattern="login", path=path).metadata["results"] == 1
    both = _search(pattern="login", path=path, ignore_case=True)
    assert both.metadata["results"] == 2


def test_pages_cover_every_match_once(workspace: Path) -> None:
    (workspace / "many.txt").write_text(
        "".join(f"hit {n}\n" for n in range(200)), encoding="utf-8"
    )
    config = ConfigManager(READ_MAX_CHARS=500)
    skip, seen = 0, []
    while skip is not None:
        result = _search(config, pattern=r"^hit", path="many.txt", skip=skip)
        seen += [line for line in result.output.splitlines() if ": hit " in line]
        skip = result.metadata["next_skip"]
        assert skip is None or f"continue with skip={skip}" in result.output
    assert [line.split(": ")[1] for line in seen] == [f"hit {n}" for n in range(200)]
    past = _search(config, pattern="^hit", path="many.txt", skip=200)
    assert not past.success


def test_what_was_not_searched_is_reported(workspace: Path) -> None:
    for name in (".git", "node_modules"):
        (workspace / "repo" / name).mkdir()
        (workspace / "repo" / name / "x.js").write_text("Login", encoding="utf-8")
    (workspace / "repo/logo.png").write_bytes(b"\x89PNG\0Login")
    result = _search(pattern="Login", path="repo")
    assert result.metadata["results"] == 3
    assert "1 binary, unreadable or over 10 MB" in result.output
    assert "skipped .git, node_modules" in result.output
    assert _search(pattern="Login", path="repo/node_modules").metadata["results"] == 1


def test_text_that_is_not_utf8_is_searched_without_an_offset(workspace: Path) -> None:
    (workspace / "old.php").write_bytes("$café = eval($x);\n".encode("latin-1"))
    output = _search(pattern="eval", path="old.php").output
    assert "  1: $café = eval($x);" in output


def test_a_long_line_is_trimmed_around_the_match(workspace: Path) -> None:
    (workspace / "min.js").write_text("a" * 5000 + "SINK" + "b" * 5000)
    line = _search(pattern="SINK", path="min.js").output.splitlines()[1]
    assert "SINK" in line and len(line) < 250


def test_paths_outside_the_workspace_are_refused(workspace: Path) -> None:
    outside = workspace.parent / "secret.txt"
    outside.write_text("Login", encoding="utf-8")
    for path in ("../secret.txt", str(outside), str(outside.parent)):
        result = _search(pattern="Login", path=path)
        assert not result.success and not result.output


def test_links_in_a_checkout_do_not_lead_out(workspace: Path) -> None:
    outside = workspace.parent / "private"
    outside.mkdir()
    (outside / "key.txt").write_text("Login", encoding="utf-8")
    try:
        (workspace / "dir").symlink_to(outside, target_is_directory=True)
        (workspace / "key.txt").symlink_to(outside / "key.txt")
    except OSError as exc:
        pytest.skip(f"symlinks are unavailable: {exc}")
    assert "key.txt" not in _search(pattern="Login").output


@pytest.mark.skipif(os.name != "nt", reason="junctions exist only on Windows")
def test_junctions_do_not_lead_out(workspace: Path) -> None:
    import _winapi

    outside = workspace.parent / "private"
    outside.mkdir()
    (outside / "key.txt").write_text("Login", encoding="utf-8")
    _winapi.CreateJunction(str(outside), str(workspace / "dir"))
    assert "key.txt" not in _search(pattern="Login").output


def test_a_slow_pattern_is_stopped_and_the_event_loop_keeps_running(
    workspace: Path,
) -> None:
    (workspace / "slow.txt").write_text("a" * 40 + "!", encoding="utf-8")
    tool = SearchFilesTool(config=ConfigManager())
    longest_gap = 0.0

    async def scenario() -> ToolResult:
        nonlocal longest_gap
        # Backreferences keep the engine from optimizing the backtracking away.
        task = asyncio.create_task(
            tool.run(SearchFilesParams(pattern=r"(a|a)*(a|a)*\1\2$", path="slow.txt"))
        )
        while not task.done():
            before = time.monotonic()
            await asyncio.sleep(0.01)
            longest_gap = max(longest_gap, time.monotonic() - before)
        return task.result()

    with patch.object(search_files_tool, "SEARCH_TIMEOUT_SECONDS", 1.0):
        result = asyncio.run(scenario())
    assert result.metadata["complete"] is False
    assert "INCOMPLETE: the pattern was too slow on slow.txt" in result.output
    assert longest_gap < 0.8


def test_too_many_results_are_reported_as_incomplete(workspace: Path) -> None:
    (workspace / "many.txt").write_text("x\n" * 50, encoding="utf-8")
    with patch.object(search_files_tool, "MAX_RESULTS", 10):
        result = _search(pattern="x", path="many.txt")
    assert result.metadata == {"results": 10, "next_skip": None, "complete": False}
    assert "INCOMPLETE: it reached 10 results" in result.output


@pytest.mark.parametrize(
    "params",
    [
        {"pattern": "("},
        {"pattern": ""},
        {"glob": "*.{cs"},
        {"glob": " "},
        {"path": ""},
        {"skip": -1},
    ],
)
def test_invalid_parameters_are_rejected(params: dict[str, Any]) -> None:
    assert SearchFilesTool().validate_params(SearchFilesParams(**params))


def test_a_workspace_is_required() -> None:
    token = set_current_workspace(None)
    try:
        result = _search(pattern="x")
    finally:
        reset_current_workspace(token)
    assert not result.success and "workspace" in (result.error or "")
