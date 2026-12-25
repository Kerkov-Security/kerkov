"""Synthetic catalogs and serialized conversation replays for the MCP benchmark."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from os.path import commonprefix
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from kerkov.agents.agent_tool import AgentTaskSpec, SpawnAgentTool
from kerkov.agents.models import AgentProfile
from kerkov.core.conversation_engine import (
    ApprovalStrategy,
    ConversationEngine,
    LoopSession,
    QuietSink,
    format_tool_result,
)
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.mcp.connection import McpToolInfo
from kerkov.core.mcp.manager import McpManager
from kerkov.models.basic_models import Message
from kerkov.providers.anthrophic_provider import AnthropicProvider
from kerkov.providers.codex.provider import CodexProvider
from kerkov.tools.base_tool import BaseTool, GenericToolSchema, ToolResult
from kerkov.tools.mcp.mcp_tool import McpServerTool
from kerkov.tools.mcp.results import adapt_call_result
from scripts.benchmark_prompt import Counter, _json

Provider = CodexProvider | AnthropicProvider
Catalog = tuple[McpServerTool, ...]
PEN = "mcp__shop__stock_000"
PAPER = "mcp__shop__stock_001"
ARCHIVE = "mcp__shop_archive__stock_000"
WORKLOADS = {
    "idle": (),
    "known": (PEN,),
    "intent": ("fountain pens",),
    "repeat": (PEN,) * 8,
    "variety": (PEN, PAPER) * 4,
    "switch": (PEN, ARCHIVE, PEN),
    "missing": ("watercolours",),
    "ambiguous": ("stock",),
}


def listing(size: int) -> list[McpToolInfo]:
    params = {
        "type": "object",
        "properties": {
            "branch": {"type": "string"},
            "options": {
                "type": "object",
                "properties": {"pack": {"type": "integer", "minimum": 1}},
            },
        },
        "required": ["branch"],
    }
    items = ["fountain pens", "recycled paper"]
    return [
        McpToolInfo(
            name=f"stock_{i:03d}",
            description=f"Look up stock of {items[i] if i < 2 else f'notebook {i}'}. "
            + "List quantities by shelf and paper size. " * 6,
            input_schema=params,
        )
        for i in reversed(range(size))
    ]


async def catalog(servers: dict[str, int]) -> Catalog:
    """Freeze sorted adapters from in-memory listings, then disconnect."""

    @asynccontextmanager
    async def client(key: str) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(
            server_capabilities=SimpleNamespace(tools=True),
            list_tools=AsyncMock(
                return_value=SimpleNamespace(
                    tools=listing(servers[key]), next_cursor=None
                )
            ),
        )

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "mcp.json"
        config = {
            key: {"command": "fixture", "trusted": key == "shop"} for key in servers
        }
        path.write_text(_json({"mcpServers": config}), encoding="utf-8")
        manager = McpManager(
            path,
            credentials=CredentialManager(
                environment={}, persistent_store=MemorySecretStore()
            ),
            environment={},
            client_factory_provider=lambda server: lambda: client(server.config.key),
        )
        try:
            await manager.start(set())
            tools = tuple(manager.tools())
            if len(tools) != sum(servers.values()):
                raise ValueError("Incomplete fixture catalog")
            return tools
        finally:
            await manager.close()


def agent_catalog(tools: Catalog, grants: list[str]) -> Catalog:
    """Apply the regular profile filter to a synthetic parent pool."""
    profile = AgentProfile(
        name="fixture",
        description="Stock",
        system_prompt="Check stock.",
        allowed_tools=grants,
    )
    spawn = SpawnAgentTool(Mock(), list(tools), Mock(), Mock(), Mock())
    task = AgentTaskSpec(agent_type=profile.name, instruction="Check stock.")
    return tuple(
        t for t in spawn._granted_tools(profile, task) if isinstance(t, McpServerTool)
    )


def selector(tools: Catalog, strategy: str) -> BaseTool:
    """A schema only. Remote descriptions never enter this index."""
    index = ", ".join(sorted({t.server_key for t in tools}))
    schema = GenericToolSchema(
        name="discover",
        description=(
            "Find one MCP tool by qualified name or intent. "
            f"Activate its {strategy}. Servers: {index}."
        ),
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string", "maxLength": 80}},
            "required": ["query"],
        },
    )
    tool = Mock(spec=BaseTool)
    tool.name = schema.name
    tool.get_generic_schema.return_value = schema
    return tool


def resolve(tools: Catalog, query: str) -> McpServerTool | None:
    if not query.strip() or len(query) > 80:
        return None
    if query.startswith("mcp__"):
        return next((t for t in tools if t.name == query), None)
    matches = [t for t in tools if query.casefold() in t.description[:128].casefold()]
    return matches[0] if len(matches) == 1 else None


def append_result(
    history: list[Message], name: str, arguments: dict[str, str], result: ToolResult
) -> None:
    call_id = f"call_{len(history)}"
    block = {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
    history.append(Message(role="assistant", content="", raw_blocks=[block]))
    history.append(
        Message(role="tool", call_id=call_id, content=format_tool_result(name, result))
    )


@dataclass(frozen=True)
class Frame:
    tools: list[BaseTool]
    history: list[Message]
    discoveries: int
    results: int
    failed: bool = False


def replay(
    base: list[BaseTool],
    prompt: str,
    tools: Catalog,
    strategy: str,
    queries: tuple[str, ...],
    caller: str = "cli",
) -> Iterator[Frame]:
    """Include discovery, each MCP result and the final answer request."""
    at = next(
        (
            i
            for i, t in enumerate(base)
            if (caller == "web" and t.name == "delegate") or t.name == "report"
        ),
        len(base),
    )
    history = [
        Message(role="system", content=prompt),
        Message(
            role="user",
            content=(
                "Check stock: " + ", ".join(queries)
                if queries
                else "Summarize this note: stationery."
            ),
        ),
    ]
    if strategy not in {"eager", "server", "tool"}:
        raise ValueError(f"Unknown strategy {strategy}")
    visible = set(tools) if strategy == "eager" else set()
    index = [selector(tools, strategy)] if tools and strategy != "eager" else []
    discoveries = results = 0

    def frame(failed: bool = False) -> Frame:
        selected = [t for t in tools if t in visible]
        return Frame(
            base[:at] + index + selected + base[at:],
            history.copy(),
            discoveries,
            results,
            failed,
        )

    for query in queries:
        target = resolve(tools, query)
        if target not in visible and index:
            yield frame()
            discoveries += 1
            if target:
                visible.add(target)
                if strategy == "server":
                    visible.update(
                        t for t in tools if t.server_key == target.server_key
                    )
            result = ToolResult(
                success=target is not None,
                output=target.name if target else "No unique match.",
            )
            append_result(history, "discover", {"query": query}, result)
        if target is None:
            yield frame(failed=True)
            return
        yield frame()
        results += 1
        stock = SimpleNamespace(type="text", text="Shelf B: 24 packs available.")
        result = adapt_call_result(
            SimpleNamespace(content=[stock]),
            server_key=target.server_key,
            tool_name=target.original_name,
            call_id=None,
        )
        append_result(history, target.name, {"branch": "central"}, result)
    yield frame()


def request(
    provider: Provider, frame: Frame
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return prompt fields and history without transient state or cache tags."""
    session = LoopSession(
        provider=provider,
        history=frame.history,
        tools=frame.tools,
        approval=Mock(spec=ApprovalStrategy),
        output=QuietSink(),
        max_iterations=1,
        transient_prompts=["Group by shelf."] if frame.results == 1 else [],
        ledger_block=f"Stock checks: {frame.results}" if frame.results else None,
    )
    messages = ConversationEngine()._messages_for_provider(session)
    if isinstance(provider, CodexProvider):
        return {
            "tools": [provider._convert_tool(t) for t in frame.tools],
            "instructions": provider._extract_instructions(messages),
            "input": provider._convert_messages_to_responses_input(messages),
        }, provider._convert_messages_to_responses_input(frame.history)
    payload = provider._build_request(messages, None, None, frame.tools)
    return {
        k: payload[k] for k in ("tools", "system", "messages")
    }, provider._convert_messages(frame.history[1:])


def measure(
    provider: Provider, frames: Sequence[Frame], count: Counter
) -> dict[str, Any]:
    if not frames:
        raise ValueError("Expected at least one request")
    previous = b""
    history: list[dict[str, Any]] = []
    changes = []
    sizes = []
    first_result = None
    for number, frame in enumerate(frames, 1):
        payload, stable = request(provider, frame)
        rows = payload["tools"]
        system = payload["system"] if "system" in payload else payload["instructions"]
        prelude = _json([rows, system]).encode()
        if number == 1:
            index = [row for row in rows if row["name"] == "discover"]
            initial = {
                "tools": len(rows),
                "schema_tokens": count(_json(rows)),
                "index_tokens": count(_json(index[0])) if index else 0,
                "system_tokens": count(frame.history[0].content),
            }
        elif prelude != previous:
            earlier = {t.name for t in frames[number - 2].tools}
            changes.append(
                {
                    "request": number,
                    "byte_offset": len(commonprefix([previous, prelude])),
                    "added": [t.name for t in frame.tools if t.name not in earlier],
                }
            )
        if stable[: len(history)] != history:
            raise ValueError("Provider history changed during replay")
        history, previous = stable, prelude
        sizes.append(count(_json(payload)))
        if first_result is None and frame.results:
            first_result = number - 1
    return {
        "initial": initial,
        "request_tokens": sizes,
        "total_input_tokens": sum(sizes),
        "discoveries": frame.discoveries,
        "completions": len(sizes),
        "tool_results": frame.results,
        "failed_selection": frame.failed,
        "first_result_after_completion": first_result,
        "prelude_changes": changes,
        "stable_extensions": len(sizes) - 1 - len(changes),
    }
