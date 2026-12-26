"""Which registered tools the main model sees, and which it must load first.

A registered tool exists for the session: agents draw on it, web actions call it,
workflows run it. Its schema reaches the main model on every request only while it
is visible. The built-in groups below, and any MCP server whose schemas are larger
than the configured limit, stay hidden until the conversation loads them, through
`load_tools` or a workflow that needs them.

Only this module maps a name to tools. Skills, files, server descriptions and model
text can ask for one but never define one, and loading approves nothing: each call
still passes validation, deny rules and approval.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Dict, List, Protocol, Sequence

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool

LOAD_TOOLS_NAME = "load_tools"
MCP_GROUP_PREFIX = "mcp:"
MAX_SEARCH_MATCHES = 10
_WORD = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class ToolGroup:
    """Specialist tools that are loaded together."""

    name: str
    summary: str
    tools: tuple[str, ...]


TOOL_GROUPS: tuple[ToolGroup, ...] = (
    ToolGroup(
        name="compliance",
        summary="assess hosts against security baselines, run Ansible playbooks",
        tools=(
            "compliance_scan",
            "compliance_profile",
            "compliance_report",
            "ansible",
        ),
    ),
    ToolGroup(
        name="supply_chain",
        summary="SBOMs, known-vulnerability scans, source code scans",
        tools=("sbom_generate", "vulnerability_scan", "sast_scan"),
    ),
    ToolGroup(
        name="browser",
        summary="drive a real browser: JavaScript pages, clicks, storage, screenshots",
        tools=("browser",),
    ),
    ToolGroup(
        name="proxy",
        summary="OWASP ZAP spidering and active web scanning",
        tools=("zap",),
    ),
    ToolGroup(
        name="containers",
        summary="Docker Compose startup, readiness and shutdown",
        tools=("container_lifecycle",),
    ),
)


class LoadedToolStore(Protocol):
    """Where a conversation keeps the names it loaded: its engagement."""

    @property
    def loaded_tools(self) -> tuple[str, ...]: ...

    def update_loaded_tools(self, names: Sequence[str]) -> None: ...


@dataclass(frozen=True)
class DeferredGroup:
    """Registered tools that share one name in `load_tools`."""

    name: str
    tools: tuple[BaseTool, ...]
    summary: str = ""

    @property
    def is_mcp(self) -> bool:
        return self.name.startswith(MCP_GROUP_PREFIX)

    def short_name(self, tool: BaseTool) -> str:
        """An MCP tool's name without the part every tool of its server shares."""
        if not self.is_mcp:
            return tool.name
        return tool.name.removeprefix(f"mcp__{self.name[len(MCP_GROUP_PREFIX):]}__")


@dataclass(frozen=True)
class LoadOutcome:
    """What one request to load tools changed."""

    loaded: tuple[BaseTool, ...] = ()
    already_loaded: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    ambiguous: tuple[tuple[str, tuple[str, ...]], ...] = ()


def deferred_groups(
    tools: Sequence[BaseTool], mcp_schema_limit: int
) -> Dict[str, DeferredGroup]:
    """The registered tools that must be loaded: built-in groups, then MCP servers.

    An MCP server is deferred when its schemas together exceed `mcp_schema_limit`
    bytes; 0 never defers one.
    """
    found: Dict[str, DeferredGroup] = {}
    for group in TOOL_GROUPS:
        members = tuple(tool for tool in tools if tool.name in group.tools)
        if members:
            found[group.name] = DeferredGroup(group.name, members, group.summary)
    if mcp_schema_limit:
        servers: Dict[str, List[BaseTool]] = {}
        for tool in tools:
            if tool.mcp_server is not None:
                servers.setdefault(tool.mcp_server, []).append(tool)
        for key in sorted(servers):
            if sum(tool.schema_bytes for tool in servers[key]) > mcp_schema_limit:
                name = MCP_GROUP_PREFIX + key
                found[name] = DeferredGroup(name, tuple(servers[key]))
    return found


def visible_tools(tools: Sequence[BaseTool], loaded: Sequence[str]) -> List[BaseTool]:
    """The tools whose schemas go to the model, in a cache-friendly order.

    Loaded tools follow every always-visible one, in the order they were loaded, so
    loading leaves the definitions before them unchanged. A pool without
    `load_tools`, such as an agent's, has no way to load anything and is shown whole.
    A loaded name whose tools are no longer registered shows nothing.
    """
    loader = next((tool for tool in tools if tool.name == LOAD_TOOLS_NAME), None)
    if loader is None:
        return list(tools)
    groups = deferred_groups(tools, getattr(loader, "mcp_schema_limit", 0))
    hidden = {tool.name: tool for group in groups.values() for tool in group.tools}
    visible = {
        tool.name: tool
        for tool in tools
        if tool.name not in hidden and (groups or tool is not loader)
    }
    for name in loaded:
        members = groups[name].tools if name in groups else (hidden.get(name),)
        for tool in members:
            if tool is not None:
                visible.setdefault(tool.name, tool)
    return list(visible.values())


def load_tools(
    store: LoadedToolStore,
    tools: Sequence[BaseTool],
    names: Sequence[str],
    *,
    mcp_schema_limit: int = 0,
) -> LoadOutcome:
    """Load what `names` identify: a group, an MCP server or a single tool.

    A built-in tool brings its whole group; an MCP tool comes alone, because one
    server can have hundreds. The selection is saved before it takes effect: an
    `OSError` leaves the conversation with the tools it had.
    """
    groups = deferred_groups(tools, mcp_schema_limit)
    before = {tool.name for tool in visible_tools(tools, store.loaded_tools)}
    entries: List[str] = []
    already: List[str] = []
    unavailable: List[str] = []
    unknown: List[str] = []
    ambiguous: List[tuple[str, tuple[str, ...]]] = []
    for name in dict.fromkeys(name.strip() for name in names):
        matches = _entries_named(name, groups)
        if len(matches) > 1:
            ambiguous.append((name, tuple(matches)))
        elif matches:
            [entry] = matches
            members = groups[entry].tools if entry in groups else ()
            shown = {tool.name for tool in members} or {entry}
            (already if shown <= before else entries).append(entry)
        elif name in before:
            already.append(name)
        elif any(name == group.name or name in group.tools for group in TOOL_GROUPS):
            unavailable.append(name)
        else:
            unknown.append(name)
    entries = list(dict.fromkeys(entries))
    if entries:
        store.update_loaded_tools([*store.loaded_tools, *entries])
    return LoadOutcome(
        loaded=tuple(
            tool
            for tool in visible_tools(tools, store.loaded_tools)
            if entries and tool.name not in before
        ),
        already_loaded=tuple(dict.fromkeys(already)),
        unavailable=tuple(unavailable),
        unknown=tuple(unknown),
        ambiguous=tuple(ambiguous),
    )


def _entries_named(name: str, groups: Dict[str, DeferredGroup]) -> List[str]:
    """What to save for a requested name: more than one entry means it is unclear."""
    if name in groups:
        return [name]
    exact, short = [], []
    for group in groups.values():
        for tool in group.tools:
            entry = tool.name if group.is_mcp else group.name
            if name in (tool.name, f"{group.name}:{group.short_name(tool)}"):
                exact.append(entry)
            elif group.is_mcp and name == group.short_name(tool):
                short.append(entry)
    return exact or short


def search_deferred(
    query: str, tools: Sequence[BaseTool], mcp_schema_limit: int
) -> List[BaseTool]:
    """The deferred tools that best match a query, name matches first."""
    words = set(_WORD.findall(query.lower()))
    ranked = []
    for group in deferred_groups(tools, mcp_schema_limit).values():
        for tool in group.tools:
            name = set(_WORD.findall(tool.name.lower()))
            text = set(_WORD.findall(f"{group.summary} {tool.description}".lower()))
            score = 3 * len(words & name) + len(words & text)
            if score:
                ranked.append((-score, tool.name, tool))
    ranked.sort(key=lambda row: row[:2])
    return [tool for _, _, tool in ranked[:MAX_SEARCH_MATCHES]]


def not_loaded_error(name: str) -> str:
    """Tell the model how to reach a registered tool it cannot see yet."""
    return (
        f"Tool '{name}' was not run: it is not loaded. Call {LOAD_TOOLS_NAME} with "
        f'names=["{name}"], then call it with the parameters its schema lists.'
    )
