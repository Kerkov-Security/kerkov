"""Kerkov records which parts of a file `read` returned, and lists them on request."""

import asyncio
import os
import sqlite3
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.knowledge_base.file_reads import FileRead
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.tool_call_context import current_tool_call
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.tools.read_tool import ReadTool
from kerkov.tools.search_files_tool import SearchFilesParams, SearchFilesTool


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[Path]:
    root = tmp_path / "workspace"
    root.mkdir()
    for name, lines in (("long.cs", 1000), ("short.cs", 3), ("unread.cs", 3)):
        text = "".join(f"line {n}\n" for n in range(1, lines + 1))
        (root / name).write_text(text, encoding="utf-8")
    token = set_current_workspace(root)
    yield root
    reset_current_workspace(token)


@pytest.fixture
def knowledge_base(tmp_path: Path) -> Iterator[EngagementKnowledgeBase]:
    opened = EngagementKnowledgeBase("root", tmp_path / "store")
    yield opened
    opened.close()


def _run(
    knowledge_base: EngagementKnowledgeBase | None,
    *calls: tuple[str, dict[str, Any]],
    engagement_id: str = "root",
) -> list[str]:
    """Let a model make these calls in one turn; return what each one showed it."""
    config = ConfigManager(FILE_READ_MAX_BYTES=6000)
    provider = MagicMock(caches_prompt_prefix=False)
    provider.name, provider.model = "test", "test"
    provider.get_max_output_tokens = AsyncMock(return_value=2048)
    provider.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                content="",
                model="test",
                tool_calls=[
                    ToolCall(tool_name=name, parameters=params, call_id=f"c{number}")
                    for number, (name, params) in enumerate(calls)
                ],
            ),
            LLMResponse(content="done", model="test"),
        ]
    )
    store = MagicMock(engagement_id=engagement_id, loaded_tools=())
    history = [Message(role="user", content="review it")]
    session = LoopSession(
        provider=provider,
        history=history,
        tools=[ReadTool(config=config), SearchFilesTool(config=config)],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=3,
        engagement_store=store,
        knowledge_base=knowledge_base,
    )
    response = asyncio.run(ConversationEngine().run_loop(session))
    assert response is not None and response.content == "done"
    return [message.content for message in history if message.role == "tool"]


def _listing(knowledge_base: EngagementKnowledgeBase | None, **params: Any) -> str:
    return _run(knowledge_base, ("search_files", params))[0]


def test_a_listing_marks_what_was_read(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    results = _run(
        knowledge_base,
        ("read", {"file_path": "long.cs", "start_line": 10, "end_line": 20}),
        ("read", {"file_path": "long.cs", "start_line": 21, "end_line": 25}),
        ("read", {"file_path": "long.cs", "start_line": 900, "end_line": 900}),
        ("read", {"file_path": "short.cs"}),
        ("search_files", {}),
    )
    assert "long.cs [partly read: lines 10-25, 900 of 1000]\n" in results[-1]
    assert "short.cs [read]\nunread.cs\n" in results[-1]
    assert "[3 files; 1 read in full; 1 in part]" in results[-1]

    opened = _listing(knowledge_base, opened=True)
    assert "unread.cs" not in opened and "2 files" in opened


def test_many_separate_reads_fit_in_one_listing(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    path = workspace / "long.cs"
    path.write_bytes(b"x\n" * 4000)
    stat = path.stat()
    reads = [
        FileRead(
            str(path),
            2 * i,
            2 * i + 2,
            8000,
            i + 1,
            i + 1,
            4000,
            stat.st_size,
            stat.st_mtime_ns,
        )
        for i in range(0, 4000, 2)
    ]
    asyncio.run(knowledge_base.add_file_reads("root", reads))
    for opened in (False, True):
        listed = _listing(knowledge_base, opened=opened)
        assert len(listed.encode("utf-8")) <= 6000
        assert "long.cs [partly read: lines 1, 3, 5" in listed
        assert "1992 more ranges of 4000]" in listed
        assert "0 read in full; 1 in part" in listed
    assert len(asyncio.run(knowledge_base.list_file_reads())) == 2000


def test_parts_that_cover_the_file_count_as_read(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    first = _run(knowledge_base, ("read", {"file_path": "long.cs"}))[0]
    assert "[partly read: lines 1-" in _listing(knowledge_base, opened=True)
    following = int(first.split("start_line=")[1].split(".")[0])
    _run(
        knowledge_base,
        ("read", {"file_path": "long.cs", "start_line": following}),
        engagement_id="agent-run",
    )
    seen = _listing(knowledge_base, opened=True)
    while "partly" in seen:
        last = int(seen.split("lines 1-")[1].split(" ")[0])
        _run(knowledge_base, ("read", {"file_path": "long.cs", "start_line": last}))
        seen = _listing(knowledge_base, opened=True)
    assert "long.cs [read]" in seen


def test_part_of_a_very_long_line_is_not_the_whole_file(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    (workspace / "min.js").write_text("x" * 9000, encoding="utf-8")
    first = _run(knowledge_base, ("read", {"file_path": "min.js"}))[0]
    offset = int(first.split("char_offset=")[1].split(".")[0])
    _run(knowledge_base, ("read", {"file_path": "min.js", "char_offset": offset + 5}))
    assert "partly read: lines 1 of 1" in _listing(knowledge_base, opened=True)
    _run(knowledge_base, ("read", {"file_path": "min.js", "char_offset": offset}))
    assert "min.js [read]" in _listing(knowledge_base, opened=True)


def test_a_changed_or_removed_file_no_longer_counts(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    for name in ("short.cs", "unread.cs"):
        _run(knowledge_base, ("read", {"file_path": name}))
    os.utime(workspace / "short.cs", ns=(1, 1))
    (workspace / "unread.cs").unlink()
    listed = _listing(knowledge_base, opened=True)
    assert listed.count("[changed or removed since it was read]") == 2
    assert "0 read in full; 0 in part" in listed


def test_only_read_counts_and_failures_do_not(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    (workspace / "blob.bin").write_bytes(b"\xff\xfe\x00")
    _run(
        knowledge_base,
        ("read", {"file_path": "blob.bin"}),
        ("read", {"file_path": "missing.cs"}),
        ("read", {"file_path": "short.cs", "start_line": 50}),
        ("search_files", {"pattern": "line"}),
    )
    assert asyncio.run(knowledge_base.list_file_reads()) == []


def test_files_read_outside_the_workspace_are_listed_too(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    outside = workspace.parent / "elsewhere.py"
    outside.write_text("import os\n", encoding="utf-8")
    (workspace / "sub").mkdir()
    _run(knowledge_base, ("read", {"file_path": str(outside)}))
    assert f"{outside.resolve().as_posix()} [read]" in _listing(
        knowledge_base, opened=True
    )
    assert "elsewhere.py" not in _listing(knowledge_base)
    assert "elsewhere.py" not in _listing(knowledge_base, opened=True, path="sub")


def test_without_a_knowledge_base_nothing_is_claimed(workspace: Path) -> None:
    _run(None, ("read", {"file_path": "short.cs"}))
    listed = _listing(None)
    assert "short.cs\n" in listed and "read in full" not in listed
    assert "KB_ENABLED" in _listing(None, opened=True)


def test_a_failed_save_does_not_fail_the_read(workspace: Path) -> None:
    broken = MagicMock(root_engagement_id="root")
    broken.add_artifact = AsyncMock(return_value=1)
    broken.add_file_reads = AsyncMock(side_effect=OSError("disk full"))
    assert "1\tline 1" in _run(broken, ("read", {"file_path": "short.cs"}))[0]


@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("locked"), OSError("disk I/O error")]
)
def test_a_record_that_does_not_load_leaves_listings_working(
    workspace: Path, knowledge_base: EngagementKnowledgeBase, error: Exception
) -> None:
    failure = AsyncMock(side_effect=error)
    with patch.object(knowledge_base, "list_file_reads", failure):
        listing, opened, search = _run(
            knowledge_base,
            ("search_files", {}),
            ("search_files", {"opened": True}),
            ("search_files", {"pattern": "line 3", "glob": "short.cs"}),
        )
    assert failure.await_count == 2
    assert "long.cs\nshort.cs\nunread.cs\n" in listing
    assert "which files were read is unknown" in listing
    assert "could not be loaded" in opened
    assert "short.cs" not in opened
    assert "1 matching line" in search


def test_repeats_are_stored_once_and_leave_with_their_engagement(
    workspace: Path, knowledge_base: EngagementKnowledgeBase
) -> None:
    for engagement_id in ("root", "root", "agent-run"):
        _run(
            knowledge_base,
            ("read", {"file_path": "short.cs"}),
            engagement_id=engagement_id,
        )
    assert len(asyncio.run(knowledge_base.list_file_reads())) == 2
    knowledge_base.delete_engagement_rows("agent-run")
    assert len(asyncio.run(knowledge_base.list_file_reads())) == 1


def test_calls_outside_the_engine_do_not_collect_reads(workspace: Path) -> None:
    tool = ReadTool(config=ConfigManager())
    assert asyncio.run(tool.execute({"file_path": "short.cs"})).success
    assert current_tool_call().file_reads == []


def test_opened_cannot_be_combined_with_a_pattern() -> None:
    tool = SearchFilesTool(config=ConfigManager())
    problem = tool.validate_params(SearchFilesParams(opened=True, pattern="x"))
    assert problem == "opened lists files; omit pattern"
