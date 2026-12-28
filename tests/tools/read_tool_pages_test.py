"""`read` in parts: every part of a long file reaches the model whole."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import (
    KB_CLIP_EXEMPT_TOOLS,
    ConversationEngine,
    LoopSession,
)
from kerkov.core.tool_call_context import ToolCallContext, running_tool_call
from kerkov.models.basic_models import ToolCall
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.read_tool import ReadTool, ReadToolParams
from kerkov.tools.text_pages import (
    MAX_READ_BYTES,
    MIN_READ_BYTES,
    file_read_budget,
    markdown_sections,
)

LONG_PAGE = Path(__file__).parents[2] / "docs/reference/configuration.md"


def _config(max_bytes: int = 6000) -> ConfigManager:
    return ConfigManager(FILE_READ_MAX_BYTES=max_bytes)


def _read(path: Path, config: ConfigManager | None = None, **params: Any) -> ToolResult:
    tool = ReadTool(config=config or _config())
    parsed = ReadToolParams(file_path=str(path), **params)
    problem = tool.validate_params(parsed)
    assert problem is None, problem
    return asyncio.run(tool.run(parsed))


def _lines(result: ToolResult) -> list[str]:
    """The file's own lines in a result, checked against their numbers."""
    assert result.metadata is not None
    first, last = result.metadata["first_line"], result.metadata["last_line"]
    body = result.output.split("\n")[-(last - first + 1) :]
    numbers, lines = zip(*(line.split("\t", 1) for line in body))
    assert [int(number) for number in numbers] == list(range(first, last + 1))
    return list(lines)


def _body(result: ToolResult) -> str:
    """The text a result holds, without line numbers and notices."""
    assert result.metadata is not None
    count = result.metadata["last_line"] - result.metadata["first_line"] + 1
    numbered = result.output.split("\n")[-count:]
    return "\n".join(line.split("\t", 1)[1] for line in numbered)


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
    session = _create_mock_session(with_kb)
    call = ToolCall(call_id="c1", tool_name="read", parameters={})
    start, seen, total = 1, [], None
    while total is None or start <= total:
        result = _read(LONG_PAGE, _config(20000), start_line=start)
        kept, _ = asyncio.run(
            ConversationEngine()._ingest_and_clip(session, call, result)
        )
        assert kept.output == result.output
        assert kept.metadata == result.metadata
        assert len(result.output.encode()) <= 20000
        seen += _lines(result)
        total = result.metadata["total_lines"]
        start = result.metadata["last_line"] + 1
        notice = result.output.split("\n", 1)[0]
        assert notice.startswith("[PARTIAL: lines ")
        assert (f"Continue with start_line={start}." in notice) is (start <= total)
    assert seen == LONG_PAGE.read_text(encoding="utf-8").splitlines()


def test_a_part_points_to_later_sections() -> None:
    lines = LONG_PAGE.read_text(encoding="utf-8").splitlines()
    first = _read(LONG_PAGE)
    number = lines.index("## Tool execution") + 1
    assert f"start_line={number}: Tool execution" in first.output
    section = _read(LONG_PAGE, start_line=number)
    assert _lines(section)[0] == "## Tool execution"
    assert f"start_line={number}:" not in section.output


def test_a_range_returns_only_its_lines(tmp_path: Path) -> None:
    path = tmp_path / "code.cs"
    path.write_text("".join(f"line {n}\n" for n in range(1, 101)), encoding="utf-8")
    result = _read(path, start_line=40, end_line=42)
    assert result.output == (
        "[PARTIAL: lines 40-42 of 100.]\n40\tline 40\n41\tline 41\n42\tline 42"
    )
    assert _lines(_read(path, start_line=99, end_line=500)) == ["line 99", "line 100"]
    assert _read(path, end_line=100).output.startswith("1\tline 1\n")


def test_headings_in_code_fences_are_not_sections() -> None:
    text = "## One\n````md\n## No\n```\n## No\n````\n### Deep\n## Two\n"
    assert markdown_sections(text) == [(1, "One"), (8, "Two")]


@pytest.mark.parametrize("letter", ["x", "漢"])
def test_a_line_longer_than_a_part_continues_by_character(
    tmp_path: Path, letter: str
) -> None:
    path = tmp_path / "bundle.min.js"
    text = "short\n" + letter * 9000 + "\nlast\n"
    path.write_text(text, encoding="utf-8")
    config = _config(2500)
    assert _lines(_read(path, config)) == ["short"]

    result = _read(path, config, start_line=2)
    seen = ""
    while "char_offset=" in result.output:
        assert result.output.startswith("[PARTIAL: part of line 2 of 3.")
        assert len(result.output.encode()) <= 2500
        seen += result.output.split("\t", 1)[1]
        offset = int(result.output.split("char_offset=")[1].split(".")[0])
        assert text[offset - len(seen) : offset] == seen
        result = _read(path, config, char_offset=offset)
    rest = _lines(result)
    assert seen + rest[0] == letter * 9000
    assert rest[1:] == ["last"]
    assert "from inside line 2" in result.output


@pytest.mark.parametrize("length", [11735, 11736, 11737])
@pytest.mark.parametrize("ending", ["", "\n"])
def test_continuation_stops_at_the_last_character(
    tmp_path: Path, length: int, ending: str
) -> None:
    path = tmp_path / "exact.txt"
    text = "x" * length
    path.write_bytes((text + ending).encode())
    result = _read(path)
    seen = _body(result)
    while "char_offset=" in result.output:
        offset = int(result.output.split("char_offset=")[1].split(".")[0])
        assert offset == len(seen) < length
        result = _read(path, char_offset=offset)
        assert result.success and len(result.output.encode()) <= 6000
        seen += _body(result)
    assert seen == text


def test_too_small_for_a_numbered_character(tmp_path: Path) -> None:
    path = tmp_path / "small.txt"
    path.write_bytes(b"x" * 1000)
    result = _read(path, _config(1))
    assert not result.success and "FILE_READ_MAX_BYTES" in result.error
    assert result.output == ""


@pytest.mark.parametrize(
    "max_bytes,length",
    [(100, 20)]
    + [(size, length) for size in (500, 6000) for length in (20, 200, 3000)],
)
@pytest.mark.parametrize("letter", ["x", "漢"])
def test_long_headings_do_not_overflow_a_part(
    tmp_path: Path, letter: str, length: int, max_bytes: int
) -> None:
    path = tmp_path / "headings.md"
    lines = ["Intro"]
    for number in range(40):
        lines += [f"## {letter * length} {number}", "body " * 12]
    text = "\n".join(lines) + "\n"
    path.write_text(text, encoding="utf-8")
    result, seen = _read(path, _config(max_bytes)), ""
    while True:
        assert result.success, result.error
        assert len(result.output.encode()) <= max_bytes
        seen += _body(result)
        notice = result.output.split("]\n", 1)[0]
        if "char_offset=" in notice:
            offset = int(notice.split("char_offset=")[1].rstrip("."))
            result = _read(path, _config(max_bytes), char_offset=offset)
        elif "start_line=" in notice:
            seen += "\n"
            line = int(notice.split("start_line=")[1].rstrip("."))
            result = _read(path, _config(max_bytes), start_line=line)
        else:
            break
    assert seen + "\n" == text


def test_only_a_newline_ends_a_line(tmp_path: Path) -> None:
    path = tmp_path / "odd.txt"
    path.write_bytes("a\x0cb\u2028c\r\nd\r\n".encode())
    assert _read(path).output == "1\ta\x0cb\u2028c\n2\td"


def test_short_and_empty_files_and_bad_positions(tmp_path: Path) -> None:
    short, empty = tmp_path / "short.md", tmp_path / "empty.md"
    short.write_text("hello\n", encoding="utf-8")
    empty.touch()
    assert _read(short).output == "1\thello"
    assert _read(empty).success and _read(empty).output == ""
    past = _read(short, start_line=2)
    assert not past.success and "past the end of the file (1 lines)" in past.error
    past = _read(short, char_offset=6)
    assert not past.success and "past the end of the file (6 char" in past.error


@pytest.mark.parametrize(
    "params, problem",
    [
        ({"start_line": 0}, "start_line must be 1 or greater"),
        ({"start_line": 5, "end_line": 4}, "end_line must not come before"),
        ({"end_line": 0}, "end_line must not come before"),
        ({"char_offset": -1}, "char_offset must be 0 or greater"),
        ({"char_offset": 5, "start_line": 1}, "not both"),
    ],
)
def test_bad_ranges_are_refused(params: dict[str, int], problem: str) -> None:
    found = ReadTool().validate_params(ReadToolParams(file_path="a", **params))
    assert found is not None and problem in found


@pytest.mark.parametrize(
    "window, free, expected",
    [
        (200_000, None, MAX_READ_BYTES),
        (1_000_000, 900_000, MAX_READ_BYTES),
        (100_000, 90_000, 30_000),
        (8_000, None, MIN_READ_BYTES),
        (200_000, 25_000, 25_000),
        (200_000, 0, MIN_READ_BYTES),
    ],
)
def test_a_part_fits_the_window_of_the_model_that_reads(
    window: int, free: int | None, expected: int
) -> None:
    with running_tool_call(ToolCallContext(window, free)):
        assert file_read_budget(ConfigManager()) == expected
        assert file_read_budget(_config(1234)) == 1234
