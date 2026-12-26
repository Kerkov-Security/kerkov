"""Compare two saved fixed-prompt benchmarks as a Markdown table."""

import argparse
import json
from pathlib import Path
from typing import Any


def _availability(row: dict[str, Any]) -> dict[str, str]:
    states = {}
    for key, state in (
        ("tools", "visible"),
        ("unavailable", "unavailable"),
        ("deferred", "deferred"),
    ):
        if not isinstance(row[key], dict if key == "tools" else list):
            raise ValueError(f"Invalid tool inventory for {key}")
        for name in row[key]:
            if not isinstance(name, str) or not name:
                raise ValueError("Expected a tool name")
            if name in states:
                raise ValueError(f"Conflicting tool states for {name}")
            states[name] = state
    return states


def _counts(row: dict[str, Any]) -> tuple[int, int, int, int]:
    fixed = row["fixed_tokens"]
    system = row["system_tokens"]
    tools = row["tools_tokens"]
    stripped = row["without_descriptions_tokens"]
    if any(type(n) is not int or n < 0 for n in (fixed, system, tools, stripped)):
        raise ValueError("Expected nonnegative integer token counts")
    if fixed != system + tools:
        raise ValueError("Fixed tokens must equal system plus tool tokens")
    return fixed, system, tools, tools - stripped


def compare(before: dict[str, Any], after: dict[str, Any], base: str, head: str) -> str:
    """Keep the measurement settings fixed and call out changes in tool access."""
    for key in (
        "tokenizer",
        "provider",
        "host",
        "missing_bins",
        "verbosity",
        "skills",
        "profiles",
    ):
        if before[key] != after[key]:
            raise ValueError(f"Different benchmark settings for {key}")
    old, new = before["fixtures"], after["fixtures"]
    if not old or old.keys() != new.keys():
        raise ValueError("Expected the same nonempty set of fixtures")

    missing = ", ".join(before["missing_bins"])
    lines = [
        f"Fixed input tokens from `{base}` to `{head}`",
        "",
        f"Measured {before['provider']} with {before['tokenizer']} "
        f"on {before['host']}. The fixture uses {before['verbosity']} verbosity, "
        f"{before['skills']} skills and {before['profiles']} profiles."
        + (f" Missing binaries include {missing}." if missing else ""),
        "",
        "| Fixture | Before | After | Change | System | Tool array | Descriptions |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    changes = []
    for name, row in old.items():
        previous = _counts(row)
        current = _counts(new[name])
        delta = current[0] - previous[0]
        change = f"{delta:+,}" if delta else "0"
        pairs = [f"{a:,} -> {b:,}" for a, b in zip(previous[1:], current[1:])]
        lines.append(
            f"| `{name}` | {previous[0]:,} | {current[0]:,} | {change} | "
            + " | ".join(pairs)
            + " |"
        )
        prior, latest = _availability(row), _availability(new[name])
        for tool in sorted(prior.keys() | latest.keys()):
            left, right = prior.get(tool, "absent"), latest.get(tool, "absent")
            if left != right:
                changes.append(
                    f"- In `{name}`, `{tool}` changed from {left} to {right}."
                )

    lines.extend(
        ["", "The tool array already includes descriptions and their JSON syntax."]
    )
    if changes:
        lines.extend(["", "**Tool availability changed**", "", *changes])
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--revisions", nargs=2, metavar=("BASE", "HEAD"), required=True)
    args = parser.parse_args()
    try:
        before = json.loads(args.before.read_bytes())
        after = json.loads(args.after.read_bytes())
        print(compare(before, after, *args.revisions))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.error(f"Cannot compare benchmark files ({exc})")


if __name__ == "__main__":
    main()
