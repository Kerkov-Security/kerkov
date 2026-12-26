"""Deciding whether a reply without a tool call really ends the turn.

Providers end a response the same way whether the task is finished or the model
only stopped to describe its next step. The main assistant marks a finished
turn with `end_turn`; an unmarked one gets a bounded check from the engine.
"""

import re
from dataclasses import dataclass
from typing import Any, List, Literal, Optional, Tuple

from pydantic import Field, ValidationError

from kerkov.models.basic_models import LLMResponse, ToolCall
from kerkov.tools.base_tool import ToolParams

END_TURN_TOOL_NAME = "end_turn"
# Unmarked stops questioned per turn. Each needs new tool calls after the last
# one, so this bounds a model that keeps stopping, not one that makes progress.
MAX_COMPLETION_CHECKS = 5

COMPLETION_CHECK_PROMPT = (
    "[Automatic check from Kerkov, not from the operator] Your last response made "
    "no tool call, which hands the turn back. If the request is not finished and "
    "you can take the next step with your tools, take it now with a tool call. "
    "Otherwise call `end_turn` with the matching status and write nothing else: "
    "the operator already has your reply. Do not work around a denied call."
)
MISSING_REPLY_PROMPT = (
    "[Automatic check from Kerkov, not from the operator] You ended the turn "
    "without a reply. Write your reply to the operator now."
)

_DEFERRED = re.compile(
    r"\b(i['\u2019]ll|i will|i['\u2019]m going to|i am going to"
    r"|let me(?! know)|(i['\u2019]m |i am )?about to"
    r"|(the |my )?next (useful |logical )?step)\b",
    re.IGNORECASE,
)


class EndTurnParams(ToolParams):
    status: Literal["done", "blocked", "needs_operator"] = Field(
        description=(
            '"done": the request is finished. "blocked": you cannot get further '
            'with the tools and access you have. "needs_operator": only the '
            "operator can decide or supply what comes next."
        )
    )


@dataclass
class TurnCompletion:
    """What one turn has shown about whether it is finished."""

    status: Optional[str] = None
    used_tools: bool = False
    checks: int = 0
    # A check was answered without a tool call; asking again would only repeat it.
    checked_since_tools: bool = False
    asked_for_reply: bool = False
    # The operator or their deny rule refused a call, or the operator interrupted
    # one. Later permitted calls do not clear it: no check may push past a refusal.
    operator_intervened: bool = False


def looks_like_deferred_execution(content: str) -> bool:
    """Whether a reply announces work instead of reporting it."""
    return _DEFERRED.search(content) is not None


def tried_to_end_turn(response: LLMResponse) -> bool:
    """Whether a response calls `end_turn`, even with arguments that do not count."""
    return any(
        call.tool_name == END_TURN_TOOL_NAME for call in response.tool_calls or []
    )


def split_end_turn(response: LLMResponse) -> Tuple[LLMResponse, Optional[str]]:
    """Remove `end_turn` from a response; return its status if it ended the turn.

    Beside other calls it does not count: their results are still unread. Nor
    does a malformed one: it is removed, and the reply counts as unmarked.
    """
    calls = response.tool_calls or []
    marks = [call for call in calls if call.tool_name == END_TURN_TOOL_NAME]
    if not marks:
        return response, None
    others = [call for call in calls if call.tool_name != END_TURN_TOOL_NAME]
    blocks = _without_end_turn(extract_raw_blocks(response.raw_response))
    remaining = response.model_copy(
        update={
            "tool_calls": others or None,
            "raw_response": {"output": blocks} if blocks else None,
        }
    )
    if others:
        return remaining, None
    return remaining, _declared_status(marks[-1])


def _declared_status(call: ToolCall) -> Optional[str]:
    if call.argument_error:
        return None
    try:
        return EndTurnParams.model_validate(call.parameters).status
    except ValidationError:
        return None


def extract_raw_blocks(raw_response: Any) -> Optional[List[Any]]:
    """Normalize provider-specific raw assistant blocks for conversation replay."""
    if raw_response is None:
        return None
    if isinstance(raw_response, dict):
        output = raw_response.get("output")
        return output if isinstance(output, list) else None
    return getattr(raw_response, "content", None)


def _without_end_turn(raw_blocks: Optional[List[Any]]) -> List[Any]:
    """Drop the call from the block shapes `replay_tool_calls` reads.

    Left in, it would be replayed as a call that never got a result.
    """
    if not isinstance(raw_blocks, list):
        return []
    kept: List[Any] = []
    for block in raw_blocks:
        is_dict = isinstance(block, dict)
        kind = block.get("type") if is_dict else getattr(block, "type", None)
        name = block.get("name") if is_dict else getattr(block, "name", None)
        if kind in ("function_call", "tool_use") and name == END_TURN_TOOL_NAME:
            continue
        if is_dict and block.get("tool_calls"):
            calls = [
                call
                for call in block["tool_calls"]
                if (call.get("function") or {}).get("name") != END_TURN_TOOL_NAME
            ]
            block = {key: val for key, val in block.items() if key != "tool_calls"}
            if calls:
                block["tool_calls"] = calls
        kept.append(block)
    return kept
