"""EndTurnTool: how the main assistant says a turn is really over.

`ConversationEngine` reads the call and drops it before anything is saved or
shown, so `run()` never executes there and transcripts hold only the reply.
"""

from typing import Any, Dict, Literal, Optional, Type

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.turn_completion import END_TURN_TOOL_NAME
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


class EndTurnParams(ToolParams):
    status: Literal["done", "blocked", "needs_operator"] = Field(
        description=(
            '"done": the request is finished. "blocked": you cannot get further '
            'with the tools and access you have. "needs_operator": only the '
            "operator can decide or supply what comes next."
        )
    )


class EndTurnTool(BaseTool):
    """Marks the end of a turn; it has no effect of its own."""

    def __init__(self) -> None:
        super().__init__(
            name=END_TURN_TOOL_NAME,
            description=(
                "Hand the turn back to the operator. Write your full reply as "
                "normal text in the same response, and call no other tool with it. "
                "Do not call it while you still have a step you can take."
            ),
        )

    def get_params_class(self) -> Type[ToolParams]:
        return EndTurnParams

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        return ToolResult(success=True, output="Turn ended.")

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: it changes nothing."""
        return ApprovalScope.whole_tool()
