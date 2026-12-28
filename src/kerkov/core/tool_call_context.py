"""What a running tool may know about the conversation that called it."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class ToolCallContext:
    """Facts the engine passes to one tool call; None means unknown."""

    context_window: Optional[int] = None
    # Tokens left before the window is full, less what this batch already returned.
    free_context: Optional[int] = None


_current: ContextVar[ToolCallContext] = ContextVar(
    "tool_call_context", default=ToolCallContext()
)


def current_tool_call() -> ToolCallContext:
    return _current.get()


@contextmanager
def running_tool_call(context: ToolCallContext) -> Iterator[None]:
    """Make `context` visible to the tool this block runs."""
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)
