"""Compare sending every MCP schema with listing names and loading on demand."""

from __future__ import annotations

from dataclasses import dataclass
from os.path import commonprefix
from pathlib import Path
from typing import Any, Dict, List, Sequence

from harness import Fixture, Tokenizer, Workbench, compact_json, tool_reply
from mcp_catalog import CATALOGS, mcp_tools

# Providers bill a cache read at a fraction of new input. An assumption for the
# weighted column, not a measured or quoted rate.
CACHE_READ_WEIGHT = 0.1
_RESULT = "\n".join(f"HOST-{n} 192.0.2.{n} owner=ops status=open" for n in range(1, 13))

STRATEGIES = {
    "eager": "Every schema",
    "server": "Load the server",
    "select": "Load one tool by name",
    "search": "Search, then load one tool",
}


@dataclass
class Played:
    """What one scripted conversation sent."""

    requests: int
    first: int
    total: int
    repeated: int
    prefix_changes: int

    @property
    def weighted(self) -> int:
        """Input priced with cache reads discounted; the first request is all new."""
        return round(self.total - self.repeated + CACHE_READ_WEIGHT * self.repeated)


def _script(strategy: str, server: str, uses: int) -> List[Any]:
    name = f"mcp__{server}__search_host"
    load = {
        "eager": [],
        "server": [{"names": [f"mcp:{server}"]}],
        "select": [{"names": [name]}],
        "search": [{"query": "search host records"}, {"names": [name]}],
    }[strategy]
    replies = (
        [tool_reply("load_tools", **arguments) for arguments in load] if uses else []
    )
    return replies + [tool_reply(name, query="web") for _ in range(uses)]


async def _play(
    home: Path, servers: Dict[str, int], strategy: str, uses: int, count: Any
) -> Played:
    from kerkov.tools.base_tool import ToolResult

    limit = 0 if strategy == "eager" else 1
    bench = Workbench(Fixture("mcp", mcp=servers), home, mcp_schema_limit=limit)
    for tool in (tool for tool in bench.tools if tool.mcp_server):

        async def execute(params: Any, **_: Any) -> ToolResult:
            return ToolResult(
                success=True,
                output=_RESULT,
                metadata={"mcp_server": "desk", "mcp_tool": "search_host"},
            )

        tool.execute = execute
    server = next(iter(servers), "desk")
    try:
        requests = await bench.run(_script(strategy, server, uses if servers else 0))
    finally:
        bench.close()
    texts = [request.prefix_text() for request in requests]
    shared = [commonprefix([before, after]) for before, after in zip(texts, texts[1:])]
    return Played(
        requests=len(texts),
        first=count(texts[0]),
        total=sum(count(text) for text in texts),
        repeated=sum(count(text) for text in shared),
        prefix_changes=sum(
            compact_json(a.tools) != compact_json(b.tools)
            for a, b in zip(requests, requests[1:])
        ),
    )


async def measure_mcp(
    home: Path, tokenizer: Tokenizer, uses: Sequence[int] = (0, 1, 4, 12)
) -> List[dict]:
    rows = []
    for number, (title, servers) in enumerate(CATALOGS.items()):
        schemas = sum(tool.schema_bytes for tool in mcp_tools(servers))
        for strategy in STRATEGIES if servers else ("eager",):
            for calls in uses if servers else (0,):
                played = await _play(
                    home / f"{number}-{strategy}-{calls}",
                    servers,
                    strategy,
                    calls,
                    tokenizer.count,
                )
                rows.append(
                    {
                        "catalog": title,
                        "tools": sum(servers.values()),
                        "schema_bytes": schemas,
                        "strategy": strategy,
                        "calls": calls,
                        **vars(played),
                        "weighted": played.weighted,
                    }
                )
    return rows


async def measure_break_even(home: Path, tokenizer: Tokenizer) -> List[dict]:
    """Server sizes against eager, loading one tool and calling it `calls` times."""
    points = []
    for size in (3, 5, 8, 12, 20, 40, 80):
        servers = {"desk": max(size, 3)}
        tools = mcp_tools(servers)
        row: Dict[str, Any] = {
            "tools": size,
            "schema_bytes": sum(tool.schema_bytes for tool in tools),
        }
        for calls in (0, 1, 4, 12):
            costs = {}
            for strategy in ("eager", "select"):
                costs[strategy] = await _play(
                    home / f"even-{size}-{strategy}-{calls}",
                    servers,
                    strategy,
                    calls,
                    tokenizer.count,
                )
            row[f"total_{calls}"] = costs["select"].total - costs["eager"].total
            row[f"weighted_{calls}"] = (
                costs["select"].weighted - costs["eager"].weighted
            )
        points.append(row)
    return points


def render_mcp(results: Dict[str, List[dict]]) -> str:
    parts = []
    if "rows" in results:
        parts.append(_render_catalogs(results["rows"]))
    if "break_even" in results:
        parts.append(_render_break_even(results["break_even"]))
    return "\n\n".join(parts)


def _render_catalogs(rows: List[dict]) -> str:
    lines = [
        "| Catalog | Tools | Strategy | MCP calls | Requests | First input "
        "| Total input | Repeated prefix | Weighted | Tool list changes |",
        "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['catalog']} | {row['tools']} | {STRATEGIES[row['strategy']]} "
            f"| {row['calls']} | {row['requests']} | {row['first']:,} "
            f"| {row['total']:,} | {row['repeated']:,} | {row['weighted']:,} "
            f"| {row['prefix_changes']} |"
        )
    return "\n".join(lines)


def _render_break_even(points: List[dict]) -> str:
    lines = [
        "Loading one tool by name instead of sending every schema. Negative is a "
        f"saving. Weighted counts repeated prefix at {CACHE_READ_WEIGHT:.0%}.",
        "",
        "| Tools | Schema bytes | No call | 1 call | 4 calls | 12 calls "
        "| Weighted, no call | Weighted, 1 call | Weighted, 4 | Weighted, 12 |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in points:
        cells = [row[f"total_{n}"] for n in (0, 1, 4, 12)]
        cells += [row[f"weighted_{n}"] for n in (0, 1, 4, 12)]
        lines.append(
            f"| {row['tools']} | {row['schema_bytes']:,} | "
            + " | ".join(f"{cell:+,}" for cell in cells)
            + " |"
        )
    return "\n".join(lines)
