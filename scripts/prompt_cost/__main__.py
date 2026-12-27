"""Measure tool loading: `python scripts/prompt_cost mcp --help`."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

from harness import (
    ENCODING,
    Tokenizer,
    checkout_on_path,
    isolated_home,
    revision,
)


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="prompt_cost", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    live = commands.add_parser(
        "live", help="scenarios against the configured provider; uses your quota"
    )
    live.add_argument("--scenario", action="append", help="repeatable")
    live.add_argument("--repeat", type=int, default=1)
    live.add_argument("--effort", default="medium")
    live.add_argument(
        "--mcp-limit",
        type=int,
        default=0,
        help="defer MCP servers whose schemas exceed this many bytes",
    )
    live.add_argument("--save", type=Path, help="write the results as JSON")
    mcp = commands.add_parser(
        "mcp", help="sending every MCP schema against loading tools on demand"
    )
    mcp.add_argument(
        "--tokenizer",
        choices=[ENCODING, "bytes"],
        default=ENCODING,
        help="`bytes` needs no extra package and no vocabulary download",
    )
    mcp.add_argument(
        "--part",
        choices=["catalogs", "break-even"],
        help="measure one half; run both halves side by side to finish sooner",
    )
    mcp.add_argument("--save", type=Path, help="write the results as JSON")
    return parser.parse_args()


def _run_live(args: argparse.Namespace) -> int:
    checkout_on_path()
    # Resolved before the home is swapped, so the operator's sign-in is found.
    from kerkov.core.config_manager import load_config
    from kerkov.core.credentials import get_credential_manager
    from kerkov.providers import create_initial_provider

    config = load_config()
    provider = create_initial_provider(config, get_credential_manager())
    if provider is None:
        raise ValueError(f"Unknown provider: {config.llm_provider}")

    # Forked providers share their SDK clients, so keep them on one event loop.
    with isolated_home() as home, asyncio.Runner() as runner:
        from live import SCENARIOS, render_live, run_scenario

        names = args.scenario or list(SCENARIOS)
        runs: Dict[str, List[Dict[str, Any]]] = {}
        for name in names:
            for attempt in range(args.repeat):
                result = runner.run(
                    run_scenario(
                        name,
                        home / f"{name}-{attempt}",
                        provider.fork,
                        args.effort,
                        args.mcp_limit,
                    )
                )
                runs.setdefault(name, []).append(result.as_dict())
                state = "ok" if result.completed else "INCOMPLETE"
                print(
                    f"{name} #{attempt + 1}: {state} {result.calls} "
                    f"{result.invalid or ''} {result.error or ''}",
                    file=sys.stderr,
                )
        report = {
            "model": provider.model,
            "effort": args.effort,
            "revision": revision(),
            "runs": runs,
        }
        body = render_live(runs)
    print(
        f"Model: {report['model']} ({args.effort}). Revision: {report['revision']}. "
        f"Means of {args.repeat} run(s).\n\n{body}"
    )
    if args.save:
        args.save.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    return 0


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    args = _parse()
    if args.command == "live":
        return _run_live(args)
    try:
        tokenizer = Tokenizer(args.tokenizer)
    except ImportError:
        print(
            "tiktoken is not installed. Run with `uv run --with tiktoken==0.12.0`, "
            "or pass --tokenizer bytes.",
            file=sys.stderr,
        )
        return 2
    checkout_on_path()
    with isolated_home() as home:
        from discovery import measure_break_even, measure_mcp, render_mcp

        results: Dict[str, Any] = {}
        if args.part != "break-even":
            results["rows"] = asyncio.run(measure_mcp(home / "mcp", tokenizer))
        if args.part != "catalogs":
            results["break_even"] = asyncio.run(
                measure_break_even(home / "even", tokenizer)
            )
        body = render_mcp(results)
        report = {
            "tokenizer": tokenizer.label,
            "provider_shape": "codex",
            "revision": revision(),
            "results": results,
        }
    print(f"Tokenizer: {tokenizer.label}. Provider shape: Codex Responses.")
    print(f"Revision: {report['revision']}.")
    print(f"\n{body}")
    if args.save:
        args.save.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
