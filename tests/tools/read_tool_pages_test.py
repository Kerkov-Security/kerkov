"""`read` in parts: every part of a long file reaches the model whole."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import (
    KB_CLIP_EXEMPT_TOOLS,
    ConversationEngine,
    LoopSession,
)
from kerkov.models.basic_models import ToolCall
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.read_tool import ReadTool, ReadToolParams
from kerkov.tools.text_pages import markdown_sections

LONG_PAGE = Path(__file__).parents[2] / "docs/reference/configuration.md"


def _read(
    path: Path, offset: int | None, config: ConfigManager | None = None
) -> ToolResult:
    tool = ReadTool(config=config or ConfigManager())
    return asyncio.run(tool.run(ReadToolParams(file_path=str(path), offset=offset)))


def _create_mock_session(with_kb: bool) -> LoopSession:
    knowledge_base = None
    if with_kb:
        knowledge_base = MagicMock(root_engagement_id="root")
        knowledge_base.add_artifact = AsyncMock(return_value=7)
    return LoopSession(
        provider=MagicMock(),
        history=[],
        tools=[],
        approval=MagicMock(),
        output=MagicMock(),
        max_iterations=1,
        knowledge_base=knowledge_base,
        kb_clip_threshold_bytes=8000,
    )


@pytest.mark.parametrize("with_kb", [True, False])
def test_every_part_of_a_long_page_stays_whole_in_history(with_kb: bool) -> None:
    assert "read" in KB_CLIP_EXEMPT_TOOLS
    text = LONG_PAGE.read_text(encoding="utf-8")
    session = _create_mock_session(with_kb)
    call = ToolCall(call_id="c1", tool_name="read", parameters={})
    offset, seen = 0, ""
    while offset is not None:
        result = _read(LONG_PAGE, offset)
        kept, _ = asyncio.run(
            ConversationEngine()._ingest_and_clip(session, call, result)
        )
        assert kept.output == result.output
        assert kept.metadata == result.metadata
        following = result.metadata["next_offset"]
        part = text[offset:following]
        assert kept.output.startswith(part)
        seen += part
        offset = following
    assert seen == text


def test_a_part_points_to_later_sections() -> None:
    text = LONG_PAGE.read_text(encoding="utf-8")
    config = ConfigManager(READ_MAX_CHARS=6000)
    first = _read(LONG_PAGE, 0, config)
    following = first.metadata["next_offset"]
    assert f"Continue with offset={following}." in first.output
    offset = text.index("## Tool execution")
    assert f"offset={offset}: Tool execution" in first.output
    assert _read(LONG_PAGE, offset, config).output.startswith("## Tool execution\n")
    assert (
        "Tool execution"
        not in _read(LONG_PAGE, offset, config).output.split("Later sections:")[-1]
    )


def test_headings_in_code_fences_are_not_sections() -> None:
    text = "## One\n````md\n## No\n```\n## No\n````\n### Deep\n## Two\n"
    assert markdown_sections(text) == [(0, "One"), (text.index("## Two"), "Two")]


def test_parts_count_bytes_and_respect_configured_limits(tmp_path: Path) -> None:
    path = tmp_path / "wide.txt"
    path.write_text("漢字かな" * 3000, encoding="utf-8")
    result = _read(path, 0, ConfigManager(READ_MAX_CHARS=2500))
    assert len(result.output.encode()) <= 2500
    assert "Later sections" not in result.output

    tiny = _read(path, 0, ConfigManager(READ_MAX_CHARS=1))
    assert not tiny.success and "READ_MAX_CHARS" in tiny.error
    assert tiny.output == ""


def test_small_pages_keep_the_marker_and_make_progress(tmp_path: Path) -> None:
    path = tmp_path / "small.md"
    text = "漢" * 80 + "\n## Later\n" + "x" * 100
    path.write_bytes(text.encode())
    config = ConfigManager(READ_MAX_CHARS=100)
    offset = 0
    while offset is not None:
        result = _read(path, offset, config)
        assert result.success and len(result.output.encode()) <= 100
        following = result.metadata["next_offset"]
        assert result.output.startswith(text[offset:following])
        if following is not None:
            assert offset < following < len(text)
            assert f"Continue with offset={following}." in result.output
        offset = following


@pytest.mark.parametrize("letter", ["x", "漢"])
@pytest.mark.parametrize("long_title", [900, 1200, 3000])
@pytest.mark.parametrize("max_bytes", [500, 6000])
def test_a_long_early_heading_does_not_overflow_the_part(
    tmp_path: Path, letter: str, long_title: int, max_bytes: int
) -> None:
    path = tmp_path / "headings.md"
    later = "".join(f"## {letter * 20} {n}\n{'body ' * 12}\n" for n in range(300))
    text = f"Intro\n## {letter * long_title}\n{later}"
    path.write_text(text, encoding="utf-8")
    config = ConfigManager(READ_MAX_CHARS=max_bytes)
    offset, seen = 0, ""
    while offset is not None:
        result = _read(path, offset, config)
        assert len(result.output.encode()) <= config.read_max_chars
        following = result.metadata["next_offset"]
        seen += text[offset:following]
        assert result.output.startswith(text[offset:following])
        offset = following
    assert seen == text


def test_short_and_empty_files_and_bad_offsets(tmp_path: Path) -> None:
    short, empty = tmp_path / "short.md", tmp_path / "empty.md"
    short.write_text("hello\n", encoding="utf-8")
    empty.touch()
    assert _read(short, 0).output == "hello\n"
    assert _read(short, 0).metadata["next_offset"] is None
    assert _read(empty, 0).success
    past = _read(short, 6)
    assert not past.success and "past the end" in (past.error or "")
    problem = ReadTool().validate_params(ReadToolParams(file_path="a", offset=-1))
    assert problem == "Offset must be 0 or greater"


def test_without_an_offset_only_a_long_file_is_split(tmp_path: Path) -> None:
    short, long = tmp_path / "short.cs", tmp_path / "long.cs"
    config = ConfigManager()
    short.write_text("x" * config.read_max_chars, encoding="utf-8")
    result = _read(short, None, config)
    assert result.output == "x" * config.read_max_chars
    assert set(result.metadata) == {"file_path", "file_size", "encoding"}

    long.write_text("line of code\n" * 5000, encoding="utf-8")
    result = _read(long, None, config)
    assert result.output == _read(long, 0, config).output
    assert f"Continue with offset={result.metadata['next_offset']}." in result.output
