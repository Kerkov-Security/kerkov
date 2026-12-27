"""Synthetic MCP servers: fixed names, descriptions, schemas and results."""

from __future__ import annotations

import itertools
from typing import Any, Dict, List, Sequence
from unittest import mock

_NOUNS = (
    "host subnet certificate ticket scan report finding asset owner service account "
    "group policy rule alert"
).split()
_VERBS = {
    "list": "List {noun} records, newest first, one page at a time.",
    "get": "Return one {noun} record by its identifier, including its history.",
    "search": "Search {noun} records by free text and by field filters.",
    "create": "Create a {noun} record and return its new identifier.",
    "update": "Change fields of an existing {noun} record. Omitted fields stay as is.",
    "archive": "Archive a {noun} record so it no longer appears in listings.",
}
_LONG = (
    " Results respect the caller's workspace permissions. Dates are ISO 8601 with a "
    "timezone. Large results are paged: pass the returned cursor to continue. Rate "
    "limits apply per workspace; back off when the server says so."
)


def _schema(verb: str, noun: str) -> Dict[str, Any]:
    text = {"type": "string"}
    properties: Dict[str, Any] = {
        "workspace": {**text, "description": "Workspace slug. Defaults to `main`."}
    }
    required: List[str] = []
    if verb in ("get", "update", "archive"):
        properties["id"] = {**text, "description": f"The {noun}'s identifier."}
        required.append("id")
    if verb in ("list", "search"):
        properties["cursor"] = {**text, "description": "From the previous page."}
        properties["limit"] = {"type": "integer", "minimum": 1, "maximum": 100}
    if verb == "search":
        properties["query"] = {**text, "description": f"Words to find in a {noun}."}
        properties["filters"] = {
            "type": "object",
            "description": "Every filter given must match.",
            "properties": {
                "status": {"type": "string", "enum": ["open", "closed", "any"]},
                "owner": {**text, "description": "Login of the owner."},
                "updated_after": {**text, "description": "ISO 8601 timestamp."},
                "tags": {"type": "array", "items": text},
            },
        }
        required.append("query")
    if verb in ("create", "update"):
        properties["fields"] = {
            "type": "object",
            "properties": {
                "name": text,
                "summary": {**text, "description": "Markdown, up to 4,000 characters."},
                "severity": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "critical"],
                },
                "links": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"title": text, "url": text},
                        "required": ["url"],
                    },
                },
            },
        }
        required.append("fields")
    return {"type": "object", "properties": properties, "required": required}


def mcp_server(key: str, count: int) -> List[Any]:
    """One connected server's tools; the same `count` always gives the same tools."""
    from kerkov.tools.mcp.mcp_tool import TrustedMcpTool

    pairs = [(verb, noun) for noun, verb in itertools.product(_NOUNS, _VERBS)][:count]
    return [
        TrustedMcpTool(
            name=f"mcp__{key}__{verb}_{noun}",
            server_key=key,
            original_name=f"{verb}_{noun}",
            description=_VERBS[verb].format(noun=noun) + _LONG,
            input_schema=_schema(verb, noun),
            caller=mock.AsyncMock(),
            timeout_seconds=5,
        )
        for verb, noun in sorted(pairs, key=lambda pair: f"{pair[0]}_{pair[1]}")
    ]


CATALOGS: Dict[str, Dict[str, int]] = {
    "No MCP": {},
    "One small server": {"desk": 5},
    "One medium server": {"desk": 20},
    "One large server": {"desk": 80},
    "Three servers, similar names": {"desk": 20, "vault": 20, "wiki": 5},
}


def mcp_tools(servers: Dict[str, int]) -> List[Any]:
    """Every server's tools in the order `McpManager.tools` gives them."""
    tools: List[Any] = []
    for key, count in servers.items():
        tools += mcp_server(key, count)
    return sorted(tools, key=lambda tool: tool.name)


def full_names(servers: Sequence[str], *names: str) -> List[str]:
    return [f"mcp__{server}__{name}" for server in servers for name in names]
