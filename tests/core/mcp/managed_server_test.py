"""Servers Kerkov starts for itself: their working directory and client name."""

import asyncio
import sys
from pathlib import Path

import pytest

from kerkov.core.mcp import connection as mcp_connection
from kerkov.core.mcp.config import STDIO, McpServerConfig, ResolvedServer
from kerkov.core.mcp.connection import McpConnection

pytest.importorskip("mcp")

_SERVER = """
import os
from mcp.server.mcpserver import MCPServer

server = MCPServer("where")


@server.tool()
def where() -> str:
    return os.getcwd()


server.run()
"""


def _resolved(script: Path, **own: object) -> ResolvedServer:
    args = (str(script),)
    return ResolvedServer(
        config=McpServerConfig(key="own", transport=STDIO, elicitation=False),
        command=sys.executable,
        args=args,
        env={},
        url=None,
        headers={},
        key_sources={},
        absent_optional=(),
        **own,  # type: ignore[arg-type]
    )


def test_a_managed_server_runs_in_the_directory_kerkov_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mcp_connection, "server_log_path", lambda key: tmp_path / f"{key}.log"
    )
    script, home = tmp_path / "server.py", tmp_path / "home"
    script.write_text(_SERVER, encoding="utf-8")
    home.mkdir()

    async def scenario() -> str:
        connection = McpConnection(_resolved(script, cwd=home))
        await connection.start()
        try:
            result = await connection.call_tool("where", {}, 30)
            return str(result.content[0].text)
        finally:
            await connection.close()

    assert Path(asyncio.run(scenario())).resolve() == home.resolve()


def test_only_a_named_client_introduces_itself(tmp_path: Path) -> None:
    named = McpConnection(_resolved(tmp_path, client_name="Kerkov"))
    unnamed = McpConnection(_resolved(tmp_path))

    assert named._client_options()["client_info"].name == "Kerkov"
    assert unnamed._client_options() == {}
