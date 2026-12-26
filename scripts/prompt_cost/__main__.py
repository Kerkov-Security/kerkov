"""Measure the prompt offline: `python scripts/prompt_cost fixed --help`."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

from harness import (
    ENCODING,
    FIXED_FIXTURES,
    Tokenizer,
    checkout_on_path,
    isolated_home,
    revision,
)


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="prompt_cost", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fixed = commands.add_parser("fixed", help="input sent before the first message")
    fixed.add_argument(
        "--fixture", action="append", choices=list(FIXED_FIXTURES), help="repeatable"
    )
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
    replay = commands.add_parser(
        "replay", help="what tool results and the ledger add to later requests"
    )
    replay.add_argument("--no-kb", action="store_true", help="knowledge base off")
    mcp = commands.add_parser(
        "mcp", help="sending every MCP schema against loading tools on demand"
    )
    for command in (fixed, replay, mcp):
        command.add_argument(
            "--tokenizer",
            choices=[ENCODING, "bytes"],
            default=ENCODING,
            help="`bytes` needs no extra package and no vocabulary download",
        )
        command.add_argument(
            "--save", type=Path, help="write the results as JSON; - prints only them"
        )
        command.add_argument(
            "--before", type=Path, help="a file from --save to compare against"
        )
    return parser.parse_args()


def _run_live(args: argparse.Namespace) -> int:
    checkout_on_path()
    # Resolved before the home is swapped, so the operator's sign-in is found.
    from kerkov.core.config_manager import load_config
    from kerkov.providers import create_initial_provider

    config = load_config()

    def provider() -> Any:
        return create_initial_provider(config)

    with isolated_home() as home:
        from live import SCENARIOS, render_live, run_scenario

        names = args.scenario or list(SCENARIOS)
        runs: Dict[str, List[Dict[str, Any]]] = {}
        for name in names:
            for attempt in range(args.repeat):
                result = asyncio.run(
                    run_scenario(
                        name,
                        home / f"{name}-{attempt}",
                        provider,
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
            "model": provider().model,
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


def _measure_fixed(
    args: argparse.Namespace, home: Path, tokenizer: Tokenizer, before: Any
) -> Tuple[dict, str]:
    from fixed import measure_fixed, render_fixed

    names = args.fixture or list(FIXED_FIXTURES)
    costs = asyncio.run(measure_fixed(names, home, tokenizer))
    results = {name: cost.as_dict() for name, cost in costs.items()}
    return results, render_fixed(results, before)


def _measure_replay(
    args: argparse.Namespace, home: Path, tokenizer: Tokenizer, before: Any
) -> Tuple[dict, str]:
    from replay import measure_ledger, measure_replay, render_replay

    results = asyncio.run(measure_replay(home / "replay", tokenizer, kb=not args.no_kb))
    results["ledger"] = asyncio.run(measure_ledger(home / "ledger", tokenizer))
    return results, render_replay(results, before)


def _measure_mcp(
    args: argparse.Namespace, home: Path, tokenizer: Tokenizer, before: Any
) -> Tuple[dict, str]:
    from discovery import measure_break_even, measure_mcp, render_mcp

    results = asyncio.run(measure_mcp(home / "mcp", tokenizer))
    results["break_even"] = asyncio.run(measure_break_even(home / "even", tokenizer))
    return results, render_mcp(results)


_MEASURES = {"fixed": _measure_fixed, "replay": _measure_replay, "mcp": _measure_mcp}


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
            "tiktoken is not installed. Run with `uv run --with tiktoken==0.14.0`, "
            "or pass --tokenizer bytes.",
            file=sys.stderr,
        )
        return 2
    before = json.loads(args.before.read_text("utf-8")) if args.before else None
    if before and before["tokenizer"] != tokenizer.label:
        print(f"--before used {before['tokenizer']}", file=sys.stderr)
        return 2
    checkout_on_path()
    with isolated_home() as home:
        measure = _MEASURES[args.command]
        results, body = measure(args, home, tokenizer, before and before["results"])
        report = {
            "tokenizer": tokenizer.label,
            "provider_shape": "codex",
            "revision": revision(),
            "results": results,
        }
    if str(args.save) == "-":
        print(json.dumps(report, indent=2))
        return 0
    print(f"Tokenizer: {tokenizer.label}. Provider shape: Codex Responses.")
    if before:
        print(f"Before: {before['revision']}. After: {report['revision']}.")
    else:
        print(f"Revision: {report['revision']}.")
    print(f"\n{body}")
    if args.save:
        args.save.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
