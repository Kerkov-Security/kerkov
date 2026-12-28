"""What a running tool may know about the conversation that called it."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, Optional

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
