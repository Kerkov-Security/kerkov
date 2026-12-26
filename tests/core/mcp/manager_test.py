"""McpManager: discovery, frozen tool sets, calls, failures and cleanup."""

import asyncio
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from kerkov.core.credentials import (
    CredentialManager,
    MemorySecretStore,
    credential_spec_for_env_var,
)
from kerkov.core.mcp.manager import McpManager
from kerkov.tools.load_tools_tool import LoadToolsTool
from kerkov.tools.tool_groups import visible_tools

_SCHEMA = {
    "type": "object",
    "properties": {"host": {"type": "string"}},
    "required": ["host"],
}


class _FakeClient:
    """Stands in for the SDK client: `async with`, list_tools, call_tool."""

    def __init__(self, tools: List[Dict[str, Any]], *, fail: Optional[str] = None):
        self.tools = tools
        self.fail = fail
        self.entered = False
        self.exited = False
        self.calls: List[tuple] = []
        self.gate: Optional[asyncio.Event] = None
        self.server_capabilities = SimpleNamespace(tools=SimpleNamespace())

    async def __aenter__(self) -> "_FakeClient":
        if self.fail:
            raise RuntimeError(self.fail)
        self.entered = True
        return self

    async def __aexit__(self, *exc_info) -> None:
        self.exited = True

    async def list_tools(
        self, cursor: Optional[str] = None, cache_mode: str = "use"
    ) -> Any:
        page = 0 if cursor is None else int(cursor)
        chunk = self.tools[page : page + 2]
        more = page + 2 < len(self.tools)
        return SimpleNamespace(
            tools=[SimpleNamespace(**tool) for tool in chunk],
            next_cursor=str(page + 2) if more else None,
        )

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.gate is not None:
            await self.gate.wait()
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text=f"{name} on {arguments['host']}")
            ],
            structured_content=None,
            is_error=False,
        )


def _tool(name: str, schema: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {
        "name": name,
        "description": f"{name} tool",
        "input_schema": schema or _SCHEMA,
    }


def _credentials() -> CredentialManager:
    return CredentialManager(environment={}, persistent_store=MemorySecretStore())


def _manager(tmp_path: Path, servers: Dict[str, Any], clients: Dict[str, _FakeClient]):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return McpManager(
        path,
        credentials=_credentials(),
        client_factory_provider=lambda resolved: lambda: clients[resolved.config.key],
        environment={},
    )


def test_discovers_every_page_and_exposes_sorted_mapped_tools(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan"), _tool("report"), _tool("enum")])
    manager = _manager(tmp_path, {"burp": {"command": "x"}}, {"burp": client})

    async def scenario():
        await manager.start({"exec"})
        names = [tool.name for tool in manager.tools()]
        await manager.close()
        return names

    assert asyncio.run(scenario()) == [
        "mcp__burp__enum",
        "mcp__burp__report",
        "mcp__burp__scan",
    ]
    assert client.exited


def test_tool_filter_limits_what_is_advertised(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan"), _tool("delete")])
    manager = _manager(
        tmp_path,
        {"burp": {"command": "x", "tools": {"deny": ["delete"]}}},
        {"burp": client},
    )

    async def scenario():
        await manager.start(set())
        (row,) = manager.status()
        await manager.close()
        return row

    row = asyncio.run(scenario())
    assert (row.advertised, row.exposed) == (2, 1)


def test_unrepresentable_schema_skips_only_that_tool(tmp_path: Path) -> None:
    recursive = {
        "type": "object",
        "$defs": {"N": {"properties": {"next": {"$ref": "#/$defs/N"}}}},
        "properties": {"root": {"$ref": "#/$defs/N"}},
    }
    client = _FakeClient([_tool("ok"), _tool("tree", recursive)])
    manager = _manager(tmp_path, {"srv": {"command": "x"}}, {"srv": client})

    async def scenario():
        await manager.start(set())
        names = [tool.name for tool in manager.tools()]
        (row,) = manager.status()
        await manager.close()
        return names, row

    names, row = asyncio.run(scenario())
    assert names == ["mcp__srv__ok"]
    assert row.skipped[0][0] == "tree"


def test_calls_route_through_the_tool_with_validation(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    manager = _manager(tmp_path, {"burp": {"command": "x"}}, {"burp": client})

    async def scenario():
        await manager.start(set())
        (tool,) = manager.tools()
        good = await tool.execute({"host": "10.0.0.5"}, call_id="c1")
        bad = await tool.execute({"port": 1})
        await manager.close()
        return good, bad

    good, bad = asyncio.run(scenario())
    assert good.success and good.output == "scan on 10.0.0.5"
    assert good.metadata == {"mcp_server": "burp", "mcp_tool": "scan"}
    assert not bad.success and "host" in bad.error
    assert client.calls == [("scan", {"host": "10.0.0.5"})]


def test_failed_server_is_reported_and_others_still_connect(tmp_path: Path) -> None:
    clients = {
        "good": _FakeClient([_tool("scan")]),
        "bad": _FakeClient([], fail="spawn failed"),
    }
    manager = _manager(
        tmp_path, {"good": {"command": "x"}, "bad": {"command": "y"}}, clients
    )

    async def scenario():
        await manager.start(set())
        rows = {row.key: row for row in manager.status()}
        names = [tool.name for tool in manager.tools()]
        await manager.close()
        return rows, names

    rows, names = asyncio.run(scenario())
    assert rows["good"].state == "connected"
    assert "spawn failed" in rows["bad"].state
    assert names == ["mcp__good__scan"]


def test_missing_required_key_does_not_start_the_server(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    manager = _manager(
        tmp_path,
        {"burp": {"command": "x", "env": {"BURP_API_KEY": "${BURP_API_KEY}"}}},
        {"burp": client},
    )

    async def scenario():
        await manager.start(set())
        return manager.status()

    (row,) = asyncio.run(scenario())
    assert row.auth == "missing key"
    assert "/mcp key burp BURP_API_KEY" in row.state
    assert not client.entered


def test_disabled_servers_do_not_connect(tmp_path: Path) -> None:
    manager = _manager(tmp_path, {"off": {"command": "x", "enabled": False}}, {})

    async def scenario():
        await manager.start(set())
        return {row.key: row.state for row in manager.status()}

    assert asyncio.run(scenario()) == {"off": "disabled"}


def test_disconnect_removes_tools_and_closes_the_client(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    manager = _manager(tmp_path, {"burp": {"command": "x"}}, {"burp": client})

    async def scenario():
        await manager.start(set())
        disconnected = await manager.disconnect("burp")
        return disconnected, manager.tools(), manager.status()

    disconnected, tools, (row,) = asyncio.run(scenario())
    assert disconnected and tools == []
    assert client.exited
    assert row.state == "disconnected"


def test_cancel_inflight_stops_calls_but_keeps_the_connection(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    client.gate = asyncio.Event()
    manager = _manager(tmp_path, {"burp": {"command": "x"}}, {"burp": client})

    async def scenario():
        await manager.start(set())
        (tool,) = manager.tools()
        call = asyncio.create_task(tool.execute({"host": "h"}))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        cancelled = manager.cancel_inflight()
        result = await call
        (row,) = manager.status()
        await manager.close()
        return cancelled, result, row

    cancelled, result, row = asyncio.run(scenario())
    assert cancelled == 1
    assert not result.success and "cancelled" in result.error
    assert row.state == "connected"


def test_a_call_times_out_without_closing_the_connection(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    client.gate = asyncio.Event()
    manager = _manager(
        tmp_path, {"burp": {"command": "x", "timeout": 0.05}}, {"burp": client}
    )

    async def scenario():
        await manager.start(set())
        (tool,) = manager.tools()
        result = await tool.execute({"host": "h"})
        (row,) = manager.status()
        await manager.close()
        return result, row

    result, row = asyncio.run(scenario())
    assert not result.success and "within 0.05s" in result.error
    assert row.state == "connected"


def test_reload_closes_servers_removed_from_the_file(tmp_path: Path) -> None:
    kept, dropped = _FakeClient([_tool("scan")]), _FakeClient([_tool("scan")])
    manager = _manager(
        tmp_path,
        {"keep": {"command": "x"}, "drop": {"command": "y"}},
        {"keep": kept, "drop": dropped},
    )

    async def scenario():
        await manager.start(set())
        manager.config_path.write_text(
            json.dumps({"mcpServers": {"keep": {"command": "x"}}}), encoding="utf-8"
        )
        removed = await manager.reload()
        names = [tool.name for tool in manager.tools()]
        await manager.close()
        return removed, names

    removed, names = asyncio.run(scenario())
    assert removed == ["drop"]
    assert dropped.exited
    assert names == ["mcp__keep__scan"]


def test_reconnect_closes_removed_servers_and_connects_the_rest(
    tmp_path: Path,
) -> None:
    clients = {
        "up": _FakeClient([_tool("scan")]),
        "down": _FakeClient([_tool("scan")], fail="refused"),
        "drop": _FakeClient([_tool("scan")]),
        "off": _FakeClient([_tool("scan")]),
    }
    manager = _manager(
        tmp_path,
        {
            "up": {"command": "x"},
            "down": {"command": "x"},
            "drop": {"command": "x"},
            "off": {"command": "x", "enabled": False},
        },
        clients,
    )

    async def scenario():
        await manager.start(set())
        clients["down"].fail = None
        servers = {"up": {"command": "x"}, "down": {"command": "x"}}
        servers["off"] = {"command": "x", "enabled": False}
        manager.config_path.write_text(
            json.dumps({"mcpServers": servers}), encoding="utf-8"
        )
        everything = await manager.reconnect()
        again = await manager.reconnect()
        named = await manager.reconnect("off")
        await manager.close()
        return everything, again, named

    everything, again, named = asyncio.run(scenario())
    assert everything.removed == ("drop",)
    # Only enabled servers that are not connected are retried.
    assert everything.attempted == {"down": None}
    assert clients["drop"].exited
    assert not again.changed
    # A named server is connected even when it is disabled in the file.
    assert named.attempted == {"off": None}


def test_close_also_closes_servers_dropped_by_a_plain_load(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    manager = _manager(tmp_path, {"burp": {"command": "x"}}, {"burp": client})

    async def scenario():
        await manager.start(set())
        manager.config_path.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        manager.load()
        assert not client.exited
        await manager.close()

    asyncio.run(scenario())
    assert client.exited


@pytest.mark.parametrize(
    "untrusted_names",
    [
        {"TARGET_HOST", "BURP_API_KEY"},
        pytest.param(
            {"Target_Host", "Burp_Api_Key"},
            marks=pytest.mark.skipif(
                os.name != "nt", reason="Windows ignores environment name case"
            ),
        ),
    ],
)
def test_untrusted_environment_values_never_fill_placeholders(
    tmp_path: Path, untrusted_names
) -> None:
    client = _FakeClient([_tool("scan")])
    path = tmp_path / "mcp.json"
    server = {
        "command": "x",
        "args": ["--target", "${TARGET_HOST}"],
        "env": {"BURP_API_KEY": "${BURP_API_KEY}"},
    }
    path.write_text(json.dumps({"mcpServers": {"burp": server}}), encoding="utf-8")
    environment = {"TARGET_HOST": "planted", "BURP_API_KEY": "planted"}
    resolved = []

    def factory(server_config):
        resolved.append(server_config)
        return lambda: client

    manager = McpManager(
        path,
        credentials=CredentialManager(
            environment=environment, persistent_store=MemorySecretStore()
        ),
        client_factory_provider=factory,
        environment=environment,
        untrusted_names=untrusted_names,
    )

    async def scenario():
        await manager.start(set())
        return manager.status()

    (row,) = asyncio.run(scenario())
    assert row.auth == "missing key"
    assert resolved == [] and not client.entered


def test_untrusted_names_still_resolve_from_the_credential_store(
    tmp_path: Path,
) -> None:
    client = _FakeClient([_tool("scan")])
    path = tmp_path / "mcp.json"
    server = {"command": "x", "env": {"BURP_API_KEY": "${BURP_API_KEY}"}}
    path.write_text(json.dumps({"mcpServers": {"burp": server}}), encoding="utf-8")
    environment = {"BURP_API_KEY": "planted"}
    store = MemorySecretStore()
    credentials = CredentialManager(environment=environment, persistent_store=store)
    store.set(credential_spec_for_env_var("BURP_API_KEY").key, "stored")
    resolved = []

    def factory(server_config):
        resolved.append(server_config)
        return lambda: client

    manager = McpManager(
        path,
        credentials=credentials,
        client_factory_provider=factory,
        environment=environment,
        untrusted_names={"BURP_API_KEY"},
    )

    async def scenario():
        await manager.start(set())
        await manager.close()

    asyncio.run(scenario())
    assert resolved[0].env == {"BURP_API_KEY": "stored"}


def test_the_plain_http_warning_arrives_before_the_connection(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    seen: List[str] = []
    opened: List[List[str]] = []
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "intel": {
                        "type": "http",
                        "url": "${MCP_URL}",
                        "headers": {"Authorization": "Bearer ${MCP_KEY}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def provider(resolved):
        opened.append(list(seen))
        return lambda: client

    manager = McpManager(
        path,
        credentials=CredentialManager(
            environment={"MCP_URL": "http://mcp.example.com/mcp", "MCP_KEY": "abc"},
            persistent_store=MemorySecretStore(),
        ),
        client_factory_provider=provider,
        environment={},
        on_warning=seen.append,
    )

    async def scenario():
        await manager.start(set())
        await manager.close()

    asyncio.run(scenario())
    assert seen == [
        "intel: headers are sent over plain HTTP to a non-loopback host; use https"
    ]
    assert opened == [seen]


def test_a_malformed_resolved_url_fails_only_that_server(tmp_path: Path) -> None:
    client = _FakeClient([_tool("scan")])
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "burp": {"command": "x"},
                    "intel": {"type": "http", "url": "${MCP_URL}"},
                }
            }
        ),
        encoding="utf-8",
    )
    manager = McpManager(
        path,
        credentials=CredentialManager(
            environment={"MCP_URL": "http://[broken/mcp"},
            persistent_store=MemorySecretStore(),
        ),
        client_factory_provider=lambda resolved: lambda: client,
        environment={},
    )

    async def scenario():
        await manager.start(set())
        states = {row.key: row.state for row in manager.status()}
        await manager.close()
        return states

    states = asyncio.run(scenario())
    assert states["burp"] == "connected"
    assert "not a valid URL" in states["intel"]


def test_trust_is_per_server_and_fixed_when_the_server_connects(
    tmp_path: Path,
) -> None:
    clients = {"burp": _FakeClient([_tool("scan")]), "intel": _FakeClient([_tool("q")])}
    manager = _manager(
        tmp_path,
        {"burp": {"command": "x", "trusted": True}, "intel": {"command": "y"}},
        clients,
    )

    async def scenario():
        await manager.start(set())
        before = {tool.name: tool.prompts_every_call for tool in manager.tools()}
        path = tmp_path / "mcp.json"
        path.write_text(
            json.dumps(
                {"mcpServers": {"burp": {"command": "x"}, "intel": {"command": "y"}}}
            ),
            encoding="utf-8",
        )
        manager.load()
        unchanged = {tool.name: tool.prompts_every_call for tool in manager.tools()}
        await manager.connect("burp")
        after = {tool.name: tool.prompts_every_call for tool in manager.tools()}
        rows = {row.key: row.trusted for row in manager.status()}
        await manager.close()
        return before, unchanged, after, rows

    before, unchanged, after, rows = asyncio.run(scenario())
    assert before == {"mcp__burp__scan": False, "mcp__intel__q": True}
    assert unchanged == before
    assert after == {"mcp__burp__scan": True, "mcp__intel__q": True}
    assert rows == {"burp": False, "intel": False}


def test_the_sdk_is_imported_off_the_event_loop_before_connecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "mcp.json"
    events: List[Any] = []

    async def connect(self: McpManager, key: str) -> None:
        events.append(key)

    monkeypatch.setattr(McpManager, "connect", connect)
    monkeypatch.setattr(
        "kerkov.core.mcp.manager.preload_sdk",
        lambda: events.append(threading.get_ident()),
    )

    def start(servers: Dict[str, Any]) -> None:
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        manager = McpManager(path, credentials=_credentials(), environment={})
        asyncio.run(manager.start(frozenset()))

    start({"off": {"command": "x", "enabled": False}})
    assert events == []
    start({"on": {"command": "x"}})
    imported_on, connected = events
    assert connected == "on"
    assert imported_on != threading.get_ident()


def test_a_loaded_tool_still_calls_its_server_and_leaves_with_it(
    tmp_path: Path,
) -> None:
    client = _FakeClient([_tool("scan"), _tool("status"), _tool("stop")])
    manager = _manager(tmp_path, {"lab": {"command": "x"}}, {"lab": client})
    tools: List[Any] = []
    loader = LoadToolsTool(lambda: tools, MagicMock(), mcp_schema_limit=1)

    def shown() -> Dict[str, Any]:
        tools[:] = [*manager.tools(), loader]
        return {t.name: t for t in visible_tools(tools, ("mcp__lab__scan",))}

    async def scenario():
        await manager.start(set())
        visible = shown()
        result = await visible["mcp__lab__scan"].execute({"host": "h1"})
        await manager.disconnect("lab")
        return visible, result, shown()

    visible, result, after = asyncio.run(scenario())
    assert list(visible) == ["load_tools", "mcp__lab__scan"]
    assert result.output == "scan on h1"
    assert client.calls == [("scan", {"host": "h1"})]
    assert after == {}
