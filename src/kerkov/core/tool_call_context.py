"""What a running tool may know about the conversation that called it."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterator, List, Optional

from kerkov.core.knowledge_base.file_reads import FileRead

# Whether the operator's rules deny a call, given its tool name and params.
DenialCheck = Callable[[str, Dict[str, Any]], bool]


def _nothing_denied(tool_name: str, params: Dict[str, Any]) -> bool:
    return False


@dataclass(frozen=True)
class ToolCallContext:
    """Facts the engine passes to one tool call; None means unknown."""

    context_window: Optional[int] = None
    # Tokens left before the window is full, less what this batch already returned.
    free_context: Optional[int] = None
    # Lets a tool leave out what another tool's deny rules cover.
    denied_by_rule: DenialCheck = _nothing_denied
    # Filled by `read`; the engine saves it once the result is in history.
    file_reads: List[FileRead] = field(default_factory=list)
    # Everything read so far in this engagement; None without a knowledge base.
    load_file_reads: Optional[Callable[[], Awaitable[List[FileRead]]]] = None


_current: ContextVar[Optional[ToolCallContext]] = ContextVar(
    "tool_call_context", default=None
)


def current_tool_call() -> ToolCallContext:
    """The running call's context, or an empty one outside the engine."""
    return _current.get() or ToolCallContext()


@contextmanager
def running_tool_call(context: ToolCallContext) -> Iterator[None]:
    """Make `context` visible to the tool this block runs."""
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)
