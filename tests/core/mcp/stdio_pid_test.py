"""The PID of a stdio server, taken from the SDK's spawn."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.mcp import connection as mcp_connection
from kerkov.core.mcp.manager import McpManager

pytest.importorskip("mcp")

_SERVER = """
import os
from mcp.server.mcpserver import MCPServer

server = MCPServer("pid")


@server.tool()
def pids() -> str:
    return f"{os.getpid()} {os.getppid()}"


server.run()
"""


def test_the_sdk_still_has_the_spawn_kerkov_wraps() -> None:
    from mcp.client import stdio

    assert hasattr(stdio, "_create_platform_compatible_process")


def test_status_reports_each_running_stdio_server_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_connection,
        "server_log_path",
        lambda key: tmp_path / f"{key}.log",
    )
    script = tmp_path / "server.py"
    script.write_text(_SERVER, encoding="utf-8")
    entry = {"command": sys.executable, "args": [str(script)]}
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"one": entry, "two": entry}}))
    manager = McpManager(
        path,
        credentials=CredentialManager(
            environment={}, persistent_store=MemorySecretStore()
        ),
        environment={},
    )

    async def scenario() -> None:
        await manager.start(set())
        try:
            rows = manager.status()
            assert [row.state for row in rows] == ["connected", "connected"]
            tools = {tool.name: tool for tool in manager.tools()}
            for row in rows:
                result = await tools[f"mcp__{row.key}__pids"].execute({})
                # A Windows venv's python is a launcher: the server is its child.
                assert str(row.pid) in result.output.split()
            await manager.disconnect("one")
            assert [row.pid is None for row in manager.status()] == [True, False]
        finally:
            await manager.close()

    asyncio.run(scenario())
