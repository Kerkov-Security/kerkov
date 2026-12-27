"""LoadToolsTool — bring deferred tools' schemas into the conversation."""

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Type

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.tools.base_tool import BaseTool, GenericToolSchema, ToolParams, ToolResult
from kerkov.tools.tool_groups import (
    LOAD_TOOLS_NAME,
    MAX_SEARCH_MATCHES,
    DeferredGroup,
    LoadOutcome,
    deferred_groups,
    load_tools,
    search_deferred,
)

if TYPE_CHECKING:
    from kerkov.core.engagement.engagement_store import EngagementStore

# Server-supplied text: bounded, and only ever shown as a search result.
SUMMARY_MAX_CHARS = 160
# One MCP server's tool names in the description; `query` finds the rest.
INDEX_MAX_CHARS = 2_000

_DESCRIPTION = (
    "Load specialist tools that are not in your tool list yet. Loading runs nothing; "
    "the tools are callable from your next step and stay loaded. Use it whenever a "
    "task or your instructions call for one of these, instead of improvising with "
    "`exec`:"
)
_MCP_NOTE = (
    "From an mcp: server load only the tools the task needs, all in one call, as "
    "mcp:<server>:<tool>. Use query only when no listed name fits."
)


class LoadToolsParams(ToolParams):
    names: List[str] = Field(
        default_factory=list,
        description="Group or tool names from the list above.",
        max_length=20,
    )
    query: Optional[str] = Field(
        default=None,
        description="Instead of names: search these tools by keyword, loading none.",
        max_length=200,
    )


class LoadToolsTool(BaseTool):
    """Makes registered tools visible to the main model; never registers or runs one."""

    def __init__(
        self,
        tools_getter: Callable[[], Sequence[BaseTool]],
        store_getter: Callable[[], "EngagementStore"],
        *,
        mcp_schema_limit: int = 0,
    ) -> None:
        super().__init__(name=LOAD_TOOLS_NAME, description=_DESCRIPTION)
        self.mcp_schema_limit = mcp_schema_limit
        # Late-bound: resume replaces the store, and MCP servers change the pool.
        self._tools_getter = tools_getter
        self._store_getter = store_getter

    def get_params_class(self) -> Type[ToolParams]:
        return LoadToolsParams

    def get_generic_schema(self) -> GenericToolSchema:
        """List the groups this session has, loaded or not, so the text never moves."""
        schema = super().get_generic_schema()
        groups = self._groups().values()
        lines = [_DESCRIPTION, *(_catalog_line(group) for group in groups)]
        if any(group.is_mcp for group in groups):
            lines.append(_MCP_NOTE)
        schema.description = "\n".join(lines)
        return schema

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the whole tool: it only changes which schemas are shown."""
        return ApprovalScope.whole_tool()

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        assert isinstance(toolParams, LoadToolsParams)
        if bool(toolParams.names) == bool((toolParams.query or "").strip()):
            return "Pass either names or query."
        return None

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, LoadToolsParams)
        if not toolParams.names:
            return self._search(toolParams.query or "")
        try:
            outcome = load_tools(
                self._store_getter(),
                self._tools_getter(),
                toolParams.names,
                mcp_schema_limit=self.mcp_schema_limit,
            )
        except (OSError, ValueError) as exc:
            return ToolResult(
                success=False,
                output="",
                error=f"Nothing was loaded: the engagement could not be saved ({exc}).",
            )
        lines = []
        if outcome.loaded:
            lines.append(f"Loaded: {', '.join(t.name for t in outcome.loaded)}.")
        if outcome.already_loaded:
            lines.append(f"Already loaded: {', '.join(outcome.already_loaded)}.")
        problems = self._problems(outcome)
        success = bool(lines)
        return ToolResult(
            success=success,
            output="\n".join(lines + problems) if success else "",
            error=None if success else " ".join(problems),
        )

    def _problems(self, outcome: LoadOutcome) -> List[str]:
        problems = [
            f"'{name}' could be {' or '.join(matches)}; use the full name."
            for name, matches in outcome.ambiguous
        ]
        if outcome.unavailable:
            problems.append(
                f"Not available in this session: {', '.join(outcome.unavailable)}."
            )
        if outcome.unknown:
            problems.append(
                f"Unknown: {', '.join(outcome.unknown)}. Groups: "
                f"{', '.join(self._groups()) or 'none'}."
            )
        return problems

    def _search(self, query: str) -> ToolResult:
        tools = self._tools_getter()
        matches = search_deferred(query, tools, self.mcp_schema_limit)
        if not matches:
            return ToolResult(
                success=True,
                output="No tool matches. Try other keywords, or a name listed in "
                f"{LOAD_TOOLS_NAME}.",
            )
        lines = [f"- {tool.name}: {_one_line(tool.description)}" for tool in matches]
        if len(matches) == MAX_SEARCH_MATCHES:
            lines.append("Only the best matches are shown.")
        return ToolResult(success=True, output="\n".join(lines))

    def _groups(self) -> Dict[str, DeferredGroup]:
        return deferred_groups(self._tools_getter(), self.mcp_schema_limit)


def _catalog_line(group: DeferredGroup) -> str:
    names = [group.short_name(tool) for tool in group.tools]
    if not group.is_mcp:
        return f"- {group.name} ({', '.join(names)}): {group.summary}"
    shown: List[str] = []
    for name in names:
        if len(", ".join([*shown, name])) > INDEX_MAX_CHARS:
            break
        shown.append(name)
    rest = len(names) - len(shown)
    return f"- {group.name}: {', '.join(shown)}" + (f", and {rest} more" * bool(rest))


def _one_line(text: str) -> str:
    line = " ".join(text.split())
    return (
        line if len(line) <= SUMMARY_MAX_CHARS else line[: SUMMARY_MAX_CHARS - 1] + "…"
    )
