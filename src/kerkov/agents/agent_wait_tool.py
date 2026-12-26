"""AgentWaitTool — block until detached agents report back.

The collection half of the detached `delegate` contract. It is the model's
in-turn path to an agent's findings; the supervisor's turn-boundary delivery is
the safety net for when the model never calls it.
"""

from typing import Any, Dict, List, Optional, Type

from pydantic import Field

from kerkov.agents.agent_supervisor import AgentSupervisor
from kerkov.agents.report_format import build_report_result, report_history_metadata
from kerkov.core.approval_scope import ApprovalScope
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

WAIT_TOOL_NAME = "agent_wait"


class AgentWaitParams(ToolParams):
    """Which agents to wait for, and for how long."""

    ids: Optional[List[str]] = Field(
        default=None,
        description='Agent ids such as ["a1", "a2"]. Omit for every report you '
        "have not seen.",
    )
    timeout_s: Optional[float] = Field(
        default=None,
        description="Seconds to wait. Omit to wait for all of them.",
        gt=0,
    )


class AgentWaitTool(BaseTool):
    """Collect the reports of agents spawned by `delegate`."""

    def __init__(self, supervisor: AgentSupervisor):
        super().__init__(
            name=WAIT_TOOL_NAME,
            description=(
                "Wait for delegated agents and read their reports. A timeout "
                "returns the reports that are ready and the ids still running."
            ),
        )
        self._supervisor = supervisor

    def get_params_class(self) -> Type[ToolParams]:
        return AgentWaitParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: blocks on agents already spawned."""
        return ApprovalScope.whole_tool()

    def history_metadata(self, result: ToolResult) -> Optional[Dict[str, Any]]:
        """Leave out report text the output already renders."""
        return report_history_metadata(result.metadata or {})

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, AgentWaitParams)
        outcome = await self._supervisor.wait(
            ids=toolParams.ids, timeout=toolParams.timeout_s
        )
        # A timeout that strands finished agents' reports would lose work, so
        # a partial collection is a success, not an error.
        return build_report_result(
            outcome.reports,
            still_running=outcome.pending,
            unknown=outcome.unknown,
        )
