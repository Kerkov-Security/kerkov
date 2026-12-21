import uuid
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class TokenUsage(BaseModel):
    """Token usage tracking.

    With prompt caching, `prompt_tokens` is the full prompt size (uncached
    remainder plus cache reads and cache writes); `cache_read_tokens` and
    `cache_creation_tokens` break out the cached portion for diagnostics.
    `cache_reported` tells a provider that reported no cache reads apart from
    one that does not report caching at all, whose zero means unknown.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_reported: bool = False


class ToolCall(BaseModel):
    """Represents a tool call request from the LLM."""

    tool_name: str
    parameters: Dict[str, Any]
    call_id: Optional[str] = None  # For tracking multiple tool calls
    # Set when the provider's raw arguments could not be read as a JSON object;
    # the engine answers the call with this error instead of running the tool.
    argument_error: Optional[str] = None


class LLMResponse(BaseModel):
    """Standard response from LLM providers."""

    content: str
    model: str
    usage: Optional[TokenUsage] = None
    tool_calls: Optional[List[ToolCall]] = None
    raw_response: Optional[Any] = None
    output_limit_reached: bool = False


class Message(BaseModel):
    """Standard message format for conversations."""

    role: str  # "user", "assistant", "system", "tool"
    content: str
    call_id: Optional[str] = (
        None  # For tool result messages, references the ToolCall.call_id
    )
    raw_blocks: Optional[Any] = (
        None  # Provider-specific raw content blocks (e.g. tool_use blocks)
    )
    # Compaction provenance. `summary_level` marks a message the compactor
    # produced (1 = summary of raw history, 2 = rolled-up summary) so it is
    # never fed back in as fresh narrative; `artifact_ref` is the knowledge-base
    # artifact behind a role="tool" message, which lets compaction evict the
    # body and keep the handle. Both persist, so the marks survive /resume.
    summary_level: Optional[int] = None
    artifact_ref: Optional[int] = None
    # True for an assistant turn that was cut off mid-stream by a user interrupt
    # and recorded so the visible partial text is not lost from history.
    partial: bool = False
    # Workflow history is model context, excluded from visible chat on resume.
    context_only: bool = False
    # ISO 8601 UTC time the message was first persisted; set by the engagement
    # store so a compaction rewrite keeps each surviving message's own time.
    timestamp: Optional[str] = None
    # A local correlation key, never part of a provider request.
    turn_id: Optional[str] = Field(default=None, exclude=True)

    @classmethod
    def user_turn(cls, content: str) -> "Message":
        """Start a visible operator turn, distinct from injected user-role context."""
        return cls(role="user", content=content, turn_id=uuid.uuid4().hex)
