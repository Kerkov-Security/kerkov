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
    """Facts the engine passes to one tool call."""

    # Lets a tool leave out what another tool's deny rules cover.
    denied_by_rule: DenialCheck = _nothing_denied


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
