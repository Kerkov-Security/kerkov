"""What tool results and the ledger add to every later request of a conversation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

from harness import Fixture, Tokenizer, Workbench, tool_reply

_REPORT = (
    "192.0.2.{n} runs OpenSSH 9.6 on 22/tcp and nginx 1.24 on 80/tcp. The web root "
    "serves a login form that sets a session cookie without HttpOnly. "
)


def _http_result(body: Any) -> Any:
    import httpx

    from kerkov.tools.http_tool import HTTPTool

    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    kind = "text/html" if isinstance(body, str) else "application/json"
    response = httpx.Response(
        200,
        text=text,
        headers={"content-type": kind, "server": "nginx"},
        request=httpx.Request("GET", "http://192.0.2.40/api"),
    )
    return HTTPTool()._process_response(response, "http://192.0.2.40/api")


def _agent_result(agents: int, sentences: int) -> Any:
    from kerkov.agents.agent_session import AgentSession
    from kerkov.agents.models import AgentRunReport
    from kerkov.agents.report_format import build_report_result

    entries = []
    for n in range(1, agents + 1):
        session = AgentSession(
            id=f"a{n}", agent_run_id=f"run-{n}", profile="recon", task=f"host {n}"
        )
        session.name, session.provider = f"host-{n}", "codex"
        session.model, session.routing_reason = "fixture", "inherited"
        report = AgentRunReport(
            status="completed",
            findings=_REPORT.format(n=n) * sentences,
            next_steps="Check the login form for default credentials.",
            agent_type="recon",
            agent_run_id=f"run-{n}",
            engagement_id=f"2026-01-01-{n:08d}",
            tokens_used=41_000,
        )
        entries.append((session, report))
    return build_report_result(entries)


def _mcp_result(text: str) -> Any:
    from types import SimpleNamespace

    from kerkov.tools.mcp.results import adapt_call_result

    return adapt_call_result(
        SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            structured_content=None,
            is_error=False,
        ),
        server_key="inventory",
        tool_name="lookup_host",
        call_id="c",
    )


def _results() -> List[Tuple[str, str, Any]]:
    """`(row, tool, result)` for every fixed result, controls last."""
    from kerkov.tools.base_tool import ToolResult

    host = {"host": "192.0.2.10", "os": "Debian 12", "ports": [22, 80], "tls": False}
    return [
        ("HTTP JSON, short", "http", _http_result(host)),
        ("HTTP JSON, medium", "http", _http_result([host] * 25)),
        ("HTTP JSON, just under the clip limit", "http", _http_result([host] * 70)),
        ("HTTP JSON, large", "http", _http_result([host] * 400)),
        ("Agent report, one agent", "agent_wait", _agent_result(1, 2)),
        ("Agent reports, three agents", "agent_wait", _agent_result(3, 4)),
        ("MCP text, short", "mcp__inventory__lookup_host", _mcp_result("Debian 12")),
        (
            "MCP text, medium",
            "mcp__inventory__lookup_host",
            _mcp_result("\n".join(f"port {n} closed" for n in range(200))),
        ),
        ("Control: HTML page", "http", _http_result("<h1>It works</h1>")),
        (
            "Control: command output",
            "exec",
            ToolResult(
                success=True,
                output="6.8.0-41-generic\n",
                metadata={"mode": "one_shot", "exit_code": 0},
            ),
        ),
        (
            "Control: repeated lines",
            "exec",
            ToolResult(
                success=True,
                output="retrying\n" * 2_000,
                metadata={"mode": "one_shot", "exit_code": 0},
            ),
        ),
    ]


def _add_mcp_tool(bench: Workbench) -> None:
    from kerkov.tools.mcp.mcp_tool import McpTool

    bench.tools.append(
        McpTool(
            name="mcp__inventory__lookup_host",
            server_key="inventory",
            original_name="lookup_host",
            description="Look up a host.",
            input_schema={"type": "object", "properties": {}},
            caller=mock.AsyncMock(),
            timeout_seconds=5,
        )
    )


async def measure_replay(home: Path, tokenizer: Tokenizer, *, kb: bool = True) -> dict:
    """Play every fixed result through one conversation, one result a turn."""
    rows = _results()
    bench = Workbench(Fixture("replay", kb=kb), home)
    _add_mcp_tool(bench)
    queue = [result for _, _, result in rows]
    for tool in bench.tools:

        async def execute(params: Any, **_: Any) -> Any:
            return queue.pop(0)

        tool.execute = execute
    try:
        requests = await bench.run([tool_reply(tool) for _, tool, _ in rows])
        saved = [m.content for m in bench.session.history if m.role == "tool"]
        blank = tokenizer.count(requests[0].prefix_text())
        inputs = [tokenizer.count(request.prefix_text()) for request in requests]
    finally:
        bench.close()
    results = {}
    for (row, _, _), content in zip(rows, saved, strict=True):
        head, _, body = content.partition("Output:\n")
        results[row] = {
            "stored": tokenizer.count(content),
            "header": tokenizer.count(head),
            "body": tokenizer.count(body),
        }
    return {
        "results": results,
        "cumulative_input": sum(inputs),
        "cumulative_history": sum(inputs) - blank * len(inputs),
        "requests": len(inputs),
    }


async def measure_ledger(home: Path, tokenizer: Tokenizer) -> Dict[str, dict]:
    """The injected ledger block for an empty, a typical and an oversized ledger."""
    from kerkov.core.knowledge_base.models import LedgerSection

    sizes = {}
    for name, hosts in (("Empty", 0), ("Typical", 6), ("Over the budget", 150)):
        bench = Workbench(Fixture("ledger"), home / name.split()[0].lower())
        bench.start()
        assert bench.ledger is not None and bench.store.engagement_id is not None

        async def add(section: str, entry: Dict[str, Any], **extra: Any) -> Any:
            return await bench.ledger.add(
                LedgerSection(section),
                entry,
                engagement_id=bench.store.engagement_id,
                **extra,
            )

        for n in range(hosts):
            ip = f"192.0.2.{n + 1}"
            await add("targets", {"kind": "ip", "value": ip, "name": f"h{n}"})
            await add("hosts", {"ip": ip, "hostname": f"h{n}.example", "os": "Linux"})
            for port, service in ((22, "ssh"), (80, "http")):
                await add("services", {"host": ip, "port": port, "service": service})
            if n % 3 == 0:
                await add(
                    "findings",
                    {
                        "title": f"Session cookie without HttpOnly on {ip}",
                        "severity": "medium",
                        "affected_asset": ip,
                        "description": "The login form sets a readable cookie.",
                        "remediation": "Set HttpOnly.",
                    },
                )
            if n % 4 == 0:
                await add(
                    "credentials",
                    {"username": "ops", "secret": f"pw-{n}", "host": ip, "kind": "ssh"},
                )
            await add("next_steps", {"step": f"Check default pages on {ip}"})
        block = await bench.ledger.serialize()
        rows = len(await bench.ledger.list())
        bench.close()
        sizes[name] = {
            "entries": rows,
            "bytes": len(block.encode("utf-8")),
            "tokens": tokenizer.count(block) if block else 0,
            "lines": block.count("\n- ") + block.count("\n  - "),
            "block": block,
        }
    return sizes


def render_replay(after: dict, before: dict | None) -> str:
    old = before or after
    lines = [
        "| Stored tool result | Tokens before | Tokens after | Header before "
        "| Header after |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, row in after["results"].items():
        was = old["results"][name]
        lines.append(
            f"| {name} | {was['stored']:,} | {row['stored']:,} | {was['header']:,} "
            f"| {row['header']:,} |"
        )
    lines += [
        "",
        f"Over {after['requests']} requests, total input went from "
        f"{old['cumulative_input']:,} to {after['cumulative_input']:,} tokens in "
        f"total. History alone: {old['cumulative_history']:,} to "
        f"{after['cumulative_history']:,}.",
        "",
        "| Ledger | Entries | Entries injected | Bytes | Tokens before "
        "| Tokens after |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for name, row in after["ledger"].items():
        lines.append(
            f"| {name} | {row['entries']} | {row['lines']} | {row['bytes']:,} "
            f"| {old['ledger'][name]['tokens']:,} | {row['tokens']:,} |"
        )
    return "\n".join(lines)
