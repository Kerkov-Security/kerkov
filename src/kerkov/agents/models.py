"""Pydantic models for the agent subsystem."""

import re
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

ReportStatus = Literal["completed", "partial", "stuck"]

# Server keys cannot contain `__`, so the prefix names exactly one server.
_MCP_SERVER_GRANT = re.compile(r"mcp__([A-Za-z0-9][A-Za-z0-9_-]*)__\*")


def tool_grant_matches(entry: str, tool_name: str) -> bool:
    """An exact tool name, or `mcp__<server>__*` for every tool of one MCP server."""
    if entry == tool_name:
        return True
    server = _MCP_SERVER_GRANT.fullmatch(entry)
    return server is not None and tool_name.startswith(f"mcp__{server.group(1)}__")


class AgentRunReport(BaseModel):
    """The structured outcome of an agent run, returned to the master.

    `engagement_id` is the JSONL file id; callers can open or `/resume`
    the full transcript with it.
    """

    status: ReportStatus
    findings: str
    next_steps: str = ""
    agent_type: str
    agent_run_id: str
    engagement_id: Optional[str] = None
    tokens_used: int = Field(
        default=0,
        description="Tokens this run billed — the master's only view of what "
        "it spends on fan-out, since agent usage never reaches its tracker.",
    )


class AgentProfile(BaseModel):
    """The reusable definition of an agent.

    `allowed_tools` is the MAXIMUM tool whitelist for any spawn of this
    profile, and for every agent beneath it: a nested delegate draws from its
    parent's tools. A spawn call may narrow the set (request a subset) but may
    never widen it — see `effective_tools()`.

    Sources are tracked so the manager can warn on duplicate names and so
    listings can distinguish built-in from user-defined profiles.
    """

    name: str = Field(description="Profile name (unique key)")
    description: str = Field(
        description="Short description shown to the master LLM in the index"
    )
    system_prompt: str = Field(
        description="Stripped-down, task-completion focused system prompt"
    )
    allowed_tools: List[str] = Field(description="Maximum tool whitelist — tool names")
    max_iterations: int = Field(
        default=30,
        description="Per-agent loop cap (lower than the master's 100)",
        gt=0,
    )
    required_tool: Optional[str] = Field(
        default=None,
        description="Tool this profile is pointless without; unavailable if disabled",
    )
    source: str = Field(
        default="builtin",
        description='Where this profile came from: "builtin" or an AGENT.md path',
    )

    def grants(self, tool_name: str) -> bool:
        return any(tool_grant_matches(entry, tool_name) for entry in self.allowed_tools)

    def effective_tools(self, requested: Optional[List[str]] = None) -> List[str]:
        """Resolve the effective tool grants for a spawn against this profile.

        A request may narrow an `mcp__<server>__*` grant to single tools of it.
        """
        if requested is None:
            return list(self.allowed_tools)
        requested_set = set(requested)
        kept = [name for name in self.allowed_tools if name in requested_set]
        return kept + [
            name for name in requested if name not in kept and self.grants(name)
        ]
