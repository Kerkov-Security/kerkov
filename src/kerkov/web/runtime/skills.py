"""`/skill` in the web console: list, search and reload."""

from __future__ import annotations

import asyncio
from typing import Any

from kerkov.context.skills.listing import describe_catalog, describe_skill
from kerkov.web.runtime.events import WebEventBus

_CLI_ONLY = (
    "Installing, updating and removing skills needs a review in the CLI or terminal "
    "UI. Run `/skill {verb}` there, then `/skill reload` here."
)
_USAGE = (
    "Use `/skill`, `/skill search <query>` or `/skill reload`. To use a skill here, "
    "ask for it by name in a message; `/skill <name>` runs in the CLI."
)


async def run_skill_command(session: Any, message: str, bus: WebEventBus) -> None:
    """Answer one typed `/skill` command with a `skill.result` event."""
    verb, *rest = message.split()[1:] or ["list"]
    verb = verb.lower()
    manager = session.skill_manager
    tool_names = {tool.name for tool in session.tools}
    if verb == "list" and not rest:
        listing = await asyncio.to_thread(describe_catalog, manager, tool_names)
        _result(bus, "Skills", listing or "No skills loaded.")
    elif verb == "search" and rest:
        query = " ".join(rest)
        found = [
            await asyncio.to_thread(describe_skill, manager, entry, tool_names)
            for entry in manager.search(query=query)
        ]
        _result(
            bus,
            f"Skills matching {query}",
            "\n".join(found) or "No skills matched.",
        )
    elif verb == "reload" and not rest:
        report = await session.reload_skills()
        _result(bus, "Skills reloaded", "\n".join(report.lines()))
    elif verb in ("install", "update", "remove"):
        title = f"/skill {verb} runs in the CLI"
        _result(bus, title, _CLI_ONLY.format(verb=verb), failed=True)
    else:
        _result(bus, "Skill command not run", _USAGE, failed=True)


def _result(bus: WebEventBus, title: str, detail: str, *, failed: bool = False) -> None:
    bus.emit("skill.result", {"title": title, "detail": detail, "failed": failed})
