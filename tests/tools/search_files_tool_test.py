"""`search_files` finds text across the workspace and says what it did not cover."""

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kerkov.agents.agent_approval import AgentDenyRules, SupervisedAgentApproval
from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import (
    ConversationEngine,
    InteractiveApproval,
    QuietSink,
)
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.session.approval_mode_manager import ApprovalMode, ApprovalModeManager
from kerkov.core.session.approval_rules import ApprovalRulesEngine, parse_rules
from kerkov.models.basic_models import ToolCall
from kerkov.tools import search_files_tool
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.read_tool import ReadTool, ReadToolParams
from kerkov.tools.search_files_tool import SearchFilesParams, SearchFilesTool
from kerkov.web.runtime.approval import WebApprovalStrategy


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


def _read(**params: Any) -> ToolResult:
    tool = ReadTool(config=ConfigManager())
    return asyncio.run(tool.run(ReadToolParams(**params)))


def test_a_match_gives_the_line_that_read_shows(workspace: Path) -> None:
    result = _search(pattern=r"Login\(", glob="*.cs")
    assert result.output.splitlines()[:2] == [
        "repo/src/api/auth.cs",
        "  3: Login();",
    ]
    read = _read(file_path="repo/src/api/auth.cs", start_line=3, end_line=3)
    assert read.output.endswith("\n3\t  Login();")


def test_a_trimmed_line_gives_a_character_offset_that_read_accepts(
    workspace: Path,
) -> None:
    line = "é" * 700 + "Login()" + "y" * 700
    (workspace / "bundle.js").write_bytes(f"// é\r\n{line}\r\n".encode())
    entry = _search(pattern="Login", glob="*.js").output.splitlines()[1]
    where, excerpt = entry.strip().split(": ")
    assert where.startswith("2 @")
    read = _read(file_path="bundle.js", char_offset=int(where.split("@")[1]))
    assert read.output.splitlines()[1].startswith("2\t" + excerpt.strip("…"))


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
    config = ConfigManager(FILE_READ_MAX_BYTES=500)
    skip, seen = 0, []
    while skip is not None:
        result = _search(config, pattern=r"^hit", path="many.txt", skip=skip)
        seen += [line for line in result.output.splitlines() if ": hit " in line]
        assert len(result.output.encode()) <= 500
        skip = result.metadata["next_skip"]
        assert skip is None or f"continue with skip={skip}" in result.output
    assert [line.split(": ")[1] for line in seen] == [f"hit {n}" for n in range(200)]
    past = _search(config, pattern="^hit", path="many.txt", skip=200)
    assert not past.success


def test_one_wide_match_fits_with_its_offset_and_summary(workspace: Path) -> None:
    path = workspace / "wide.txt"
    path.write_text(("hit " + "漢" * 200 + "\n") * 2, encoding="utf-8")
    config = ConfigManager(FILE_READ_MAX_BYTES=500)
    for skip, following in [(0, 1), (1, None)]:
        page = _search(config, pattern="hit", path=path.name, skip=skip)
        assert page.success and len(page.output.encode()) <= 500
        assert page.metadata["next_skip"] == following
        assert f"  {skip + 1} @{205 * skip}: hit " in page.output
        assert "…" in page.output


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
    line = "$café = eval($x);" + " " * 10 + "y" * 300
    (workspace / "old.php").write_bytes(line.encode("latin-1"))
    output = _search(pattern="eval", path="old.php").output
    assert "  1: $café = eval($x);" in output


def test_an_empty_match_after_the_last_newline_is_not_a_line(workspace: Path) -> None:
    path = workspace / "blank.txt"
    path.write_bytes(b"ok\n")
    assert _search(pattern="^$", path="blank.txt").metadata["results"] == 0
    path.write_bytes(b"ok\n\n")
    result = _search(pattern="^$", path="blank.txt")
    assert result.metadata["results"] == 1
    assert result.output.splitlines()[1].startswith("  2:")
    read = _read(file_path=path.name, start_line=2)
    assert read.success and read.output.endswith("\n2\t")


def test_a_directory_that_cannot_be_opened_makes_the_search_incomplete(
    workspace: Path,
) -> None:
    scandir = os.scandir

    def denied(path: Any) -> Any:
        if Path(path).name == "api":
            raise PermissionError("denied")
        return scandir(path)

    with patch("os.scandir", denied):
        result = _search(pattern="class Auth")
    assert "INCOMPLETE: 1 directories could not be opened" in result.output
    assert result.metadata["complete"] is False


@pytest.mark.parametrize("cancel", [True, False])
def test_empty_directory_walk_stops_without_yielding_a_file(
    workspace: Path, cancel: bool
) -> None:
    search = search_files_tool._Search(float("inf"), threading.Event())

    def directories() -> Iterator[tuple[str, list[str], list[str]]]:
        yield str(workspace), ["empty"], []
        if cancel:
            search.cancelled.set()
        else:
            search.deadline = 0
        yield str(workspace / "empty"), [], []
        pytest.fail("walk continued after cancellation or timeout")

    with patch("os.walk", return_value=directories()):
        assert list(search_files_tool._walk(workspace, search)) == []
    assert search.gap is not None
    assert ("cancelled" if cancel else "seconds") in search.gap


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_does_not_block_the_search(workspace: Path) -> None:
    os.mkfifo(workspace / "repo/pipe")
    started = time.monotonic()
    assert _search(pattern="Login").metadata["results"] == 3
    assert "repo/pipe" not in _search().output
    assert time.monotonic() - started < 10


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


def _create_mock_approval(front_end: str, mode: ApprovalMode, *rules: str) -> Any:
    engine = ApprovalRulesEngine(parse_rules([{"deny": rule} for rule in rules]))
    modes = ApprovalModeManager(initial=mode)
    if front_end == "cli":
        helper = ToolApprovalCliHelper(MagicMock(), rules_engine=engine)
        return InteractiveApproval(helper, modes)
    if front_end == "web":
        return WebApprovalStrategy(
            bus=MagicMock(),
            controller=MagicMock(),
            rules_engine=engine,
            mode_manager=modes,
        )
    return SupervisedAgentApproval(
        MagicMock(), deny_rules=AgentDenyRules(engine, modes)
    )


def _run_through_engine(approval: Any, **params: Any) -> ToolResult:
    """Run the tool as the engine does, past its own approval."""
    call = ToolCall(tool_name="search_files", parameters=params, call_id="c1")
    with patch.object(
        type(approval), "approve", AsyncMock(return_value=MagicMock(approved=True))
    ):
        _, result = asyncio.run(
            ConversationEngine().execute_tool_call(
                SearchFilesTool(config=ConfigManager()),
                call,
                approval=approval,
                output=QuietSink(),
                interrupt=None,
                stop_sensitive=False,
            )
        )
    assert result is not None and result.success
    return result


@pytest.mark.parametrize("front_end", ["cli", "web", "agent"])
@pytest.mark.parametrize(
    "rule",
    [
        'read({"file_path": "repo/src/*"})',
        'read({"file_path": "re:/src/"})',
        'read({"file_path": "*/workspace/repo/src/*"})',
    ],
)
def test_files_that_read_denies_are_left_out(
    workspace: Path, front_end: str, rule: str
) -> None:
    approval = _create_mock_approval(front_end, ApprovalMode.NORMAL, rule)
    found = _run_through_engine(approval, pattern="Login")
    assert found.output.splitlines()[0] == "repo/readme.md"
    assert "src" not in found.output
    assert "2 withheld by deny rules for read" in found.output
    listed = _run_through_engine(approval)
    assert listed.output.splitlines()[:-1] == ["repo/readme.md"]
    direct = _run_through_engine(approval, pattern="Login", path="repo/src/app.tsx")
    assert direct.metadata["results"] == 0


@pytest.mark.parametrize("front_end", ["cli", "web", "agent"])
def test_yolo_and_other_rules_withhold_nothing(workspace: Path, front_end: str) -> None:
    rule = 'read({"file_path": "repo/*"})'
    yolo = _create_mock_approval(front_end, ApprovalMode.YOLO, rule)
    other = _create_mock_approval(
        front_end, ApprovalMode.NORMAL, 'write({"file_path": "repo/*"})'
    )
    for approval in (yolo, other):
        output = _run_through_engine(approval).output
        assert output.splitlines()[-1] == "[3 files]"
