"""The input every conversation pays for before the operator types anything."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List

from harness import FIXED_FIXTURES, CapturedRequest, Tokenizer, Workbench, compact_json


@dataclass
class FixedCost:
    """One fixture's first request, split into the parts that make it up."""

    title: str
    total: int
    tools_total: int
    system_total: int
    schema_without_descriptions: int
    sections: Dict[str, int] = field(default_factory=dict)
    tools: Dict[str, int] = field(default_factory=dict)
    # Registered for the session, but sent only once loaded.
    deferred: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _without_descriptions(node: object) -> object:
    if isinstance(node, dict):
        return {
            key: _without_descriptions(value)
            for key, value in node.items()
            # A property may itself be called "description"; its value is a schema.
            if not (key == "description" and isinstance(value, str))
        }
    if isinstance(node, list):
        return [_without_descriptions(item) for item in node]
    return node


def _sections(bench: Workbench, request: CapturedRequest) -> Dict[str, str]:
    """Name each part of the assembled system text; "other" holds what is left."""
    from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER

    if bench.fixture.agent_type is not None:
        profile = bench.agents.get_profile(bench.fixture.agent_type)
        assert profile is not None
        parts = {"Agent profile": profile.system_prompt.strip()}
    else:
        behavior, _, role = bench.mode.prompt_for(bench.tool_names).partition("\nMODE:")
        style, _, _ = (
            request.instructions.partition(VERBOSITY_MARKER.strip())[2]
            .strip()
            .partition("\n\n")
        )
        parts = {
            "Shared behavior and scope": behavior.strip(),
            f"{bench.mode.name} role": f"MODE:{role}".strip(),
            "Skill catalog": bench.skills.get_catalog_summary(),
            "Agent index and delegation": bench.agents.get_index_summary(
                bench.disabled
            ),
            "Verbosity and formatting": style,
        }
    rest = request.instructions
    for name, text in parts.items():
        if text and text not in rest:
            raise RuntimeError(f"{name} is not in the assembled prompt")
        rest = rest.replace(text, "", 1) if text else rest
    rest = rest.replace(VERBOSITY_MARKER.strip(), "").strip()
    if rest:
        parts["Confirmed-connection guidance"] = rest
    return {name: text for name, text in parts.items() if text}


async def measure_fixed(
    names: List[str], home: Path, tokenizer: Tokenizer
) -> Dict[str, FixedCost]:
    results = {}
    for name in names:
        fixture = FIXED_FIXTURES[name]
        bench = Workbench(fixture, home / name)
        try:
            request = (await bench.run([]))[0]
            sections = _sections(bench, request)
        finally:
            bench.close()
        tools_total = tokenizer.count(compact_json(request.tools))
        system_total = tokenizer.count(request.instructions)
        results[name] = FixedCost(
            title=fixture.title,
            total=tools_total + system_total,
            tools_total=tools_total,
            system_total=system_total,
            schema_without_descriptions=tokenizer.count(
                compact_json(_without_descriptions(request.tools))
            ),
            sections={key: tokenizer.count(text) for key, text in sections.items()},
            tools={
                tool["name"]: tokenizer.count(compact_json(tool))
                for tool in request.tools
            },
            deferred=(
                sorted(bench.tool_names - {tool["name"] for tool in request.tools})
                if fixture.agent_type is None
                else []
            ),
        )
    return results


def render_fixed(results: Dict[str, dict], before: Dict[str, dict] | None) -> str:
    """Markdown tables, with a change column when an earlier run is given."""
    lines = _table(
        "Fixture",
        {cost["title"]: cost["total"] for cost in results.values()},
        {cost["title"]: cost["total"] for cost in (before or {}).values()},
        before is not None,
    )
    for name, cost in results.items():
        old = (before or {}).get(name, {})
        lines += ["", f"### {cost['title']}", ""]
        lines += _table(
            "Component",
            {
                f"Tool definitions ({len(cost['tools'])})": cost["tools_total"],
                "Tool definitions without descriptions": cost[
                    "schema_without_descriptions"
                ],
                "System text": cost["system_total"],
                **cost["sections"],
            },
            (
                {
                    f"Tool definitions ({len(cost['tools'])})": old["tools_total"],
                    "Tool definitions without descriptions": old[
                        "schema_without_descriptions"
                    ],
                    "System text": old["system_total"],
                    **old["sections"],
                }
                if old
                else {}
            ),
            before is not None,
        )
        lines += [""]
        tools = {**dict.fromkeys(old.get("tools", {}), 0), **cost["tools"]}
        ordered = dict(
            sorted(
                tools.items(),
                key=lambda item: -max(item[1], old.get("tools", {}).get(item[0], 0)),
            )
        )
        lines += _table("Tool", ordered, old.get("tools", {}), before is not None)
        if cost["deferred"]:
            lines += ["", f"Deferred until loaded: {', '.join(cost['deferred'])}."]
    return "\n".join(lines)


def _table(
    label: str, now: Dict[str, int], old: Dict[str, int], compare: bool
) -> List[str]:
    if not compare:
        return [f"| {label} | Size |", "|---|---:|"] + [
            f"| {name} | {value:,} |" for name, value in now.items()
        ]
    lines = [f"| {label} | Before | After | Change |", "|---|---:|---:|---:|"]
    for name, value in now.items():
        was = old.get(name)
        change = f"{(value - was) / was:+.0%}" if was else "—"
        lines.append(
            f"| {name} | {was if was is None else format(was, ',')} | {value:,} "
            f"| {change} |".replace("| None |", "| — |")
        )
    return lines
