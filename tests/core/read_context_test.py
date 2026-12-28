"""Reads are sized to the context window of the conversation that makes them."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.tools.read_tool import ReadTool
from kerkov.tools.text_pages import MAX_READ_BYTES, MIN_READ_BYTES


def _create_mock_provider(path: Path, reads: int, used: int) -> MagicMock:
    calls = [
        ToolCall(
            tool_name="read", parameters={"file_path": str(path)}, call_id=f"c{number}"
        )
        for number in range(reads)
    ]
    usage = TokenUsage(prompt_tokens=used, completion_tokens=0, total_tokens=used)
    provider = MagicMock(caches_prompt_prefix=False)
    provider.name, provider.model = "test", "test"
    provider.get_max_output_tokens = AsyncMock(return_value=2048)
    provider.complete = AsyncMock(
        side_effect=[
            LLMResponse(content="", model="test", tool_calls=calls, usage=usage),
            LLMResponse(content="done", model="test", usage=usage),
        ]
    )
    return provider


def _read_sizes(path: Path, *, window: int, used: int, reads: int = 1) -> list[int]:
    """What each read of one batch returned, in bytes."""
    tracker = TokenTracker()
    history = [Message(role="user", content="review it")]
    session = LoopSession(
        provider=_create_mock_provider(path, reads, used),
        history=history,
        tools=[ReadTool(config=ConfigManager())],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=3,
        token_tracker=tracker,
        compactor=ContextCompactor(tracker, window, 0.65, 200),
    )
    asyncio.run(ConversationEngine().run_loop(session))
    results = [m.content for m in history if m.role == "tool"]
    assert all("[PARTIAL: lines 1-" in result for result in results)
    return [len(result.encode()) for result in results]


def test_a_larger_window_gets_larger_parts(tmp_path: Path) -> None:
    path = tmp_path / "big.cs"
    path.write_text("some line of code;\n" * 20_000, encoding="utf-8")
    header = 1000
    (large,) = _read_sizes(path, window=200_000, used=1000)
    assert MAX_READ_BYTES * 0.9 < large < MAX_READ_BYTES + header
    (small,) = _read_sizes(path, window=32_000, used=1000)
    assert 32_000 * 0.3 * 0.9 < small < 32_000 * 0.3 + header


def test_parallel_reads_share_the_free_part_of_the_window(tmp_path: Path) -> None:
    path = tmp_path / "big.cs"
    path.write_text("some line of code;\n" * 20_000, encoding="utf-8")
    sizes = _read_sizes(path, window=200_000, used=120_000, reads=4)
    assert sizes[0] > MAX_READ_BYTES * 0.9
    assert sizes[1] < 80_000 - sizes[0] + 2000
    assert all(size < MIN_READ_BYTES + 1000 for size in sizes[2:])
