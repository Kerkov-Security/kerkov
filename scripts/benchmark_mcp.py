"""Compare offline MCP catalog strategies. Run with python -m scripts.benchmark_mcp."""

import asyncio
import json
from functools import lru_cache
from typing import Any
from unittest.mock import patch

from scripts.benchmark_prompt import Counter, _environment, fixed_fixture, load_encoding


def benchmark(count: Counter) -> list[dict[str, Any]]:
    """Isolate Kerkov paths and loggers before importing any application modules."""
    with _environment():
        return _compare(count)


def _compare(count: Counter) -> list[dict[str, Any]]:
    from kerkov.providers.anthrophic_provider import AnthropicProvider
    from kerkov.providers.codex.provider import CodexProvider
    from scripts.mcp_replay import WORKLOADS, agent_catalog, catalog, measure, replay

    main = fixed_fixture("purple")
    agent = fixed_fixture("analysis")
    codex = CodexProvider("fixture", "https://example.invalid", None)
    with patch("anthropic.AsyncAnthropic"):
        anthropic = AnthropicProvider("fixture", "fixture")
    small = asyncio.run(catalog({"shop": 2}))
    large = asyncio.run(catalog({"shop": 64}))
    multi = asyncio.run(catalog({"shop": 8, "shop_archive": 8}))
    scenarios = [
        ("none", (), "cli", ("idle",)),
        ("small", small, "cli", ("idle", "known", "repeat", "variety", "missing")),
        (
            "large",
            large,
            "cli",
            ("idle", "known", "intent", "repeat", "variety", "missing", "ambiguous"),
        ),
        ("multi", multi, "web", ("switch", "ambiguous", "known")),
        (
            "multi",
            agent_catalog(multi, ["mcp__shop__*", "mcp__shop_archive__*"]),
            "agent",
            ("known", "switch"),
        ),
        ("multi", agent_catalog(multi, ["read"]), "restricted", ("known",)),
    ]
    # Bracket the two Codex crossover points observed with the initial fixture.
    for size, case in ((13, "repeat"), (14, "repeat"), (53, "known"), (54, "known")):
        scenarios.append((f"shop-{size}", large[:size], "cli", (case,)))
    rows = []
    for name, tools, caller, cases in scenarios:
        base = main if caller in {"cli", "web"} else agent
        for case in cases:
            for strategy in ("eager", "server", "tool"):
                frames = list(replay(*base, tools, strategy, WORKLOADS[case], caller))
                rows.append(
                    {
                        "catalog": name,
                        "eligible": len(tools),
                        "caller": caller,
                        "case": case,
                        "strategy": strategy,
                        "codex": measure(codex, frames, count),
                        "anthropic": measure(anthropic, frames, count),
                    }
                )
    return rows


def main() -> None:
    import tiktoken

    encoding = load_encoding()

    @lru_cache(maxsize=128)
    def count(text: str) -> int:
        return len(encoding.encode_ordinary(text))

    report = {
        "tokenizer": f"tiktoken {tiktoken.__version__} / {encoding.name}",
        "measure": "Offline prompt field serialization only",
        "calls_with_cache_telemetry": 0,
        "reported_usage": {
            "input": None,
            "output": None,
            "cache_reads": None,
            "cache_creations": None,
        },
        "billing": None,
        "latency": None,
        "time_to_first_useful_result": None,
        "model_completion_rate": None,
        "workloads": benchmark(count),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
