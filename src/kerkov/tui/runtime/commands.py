"""`COMMAND_SPECS` for the TUI: palette entries and `/` completions.

The shared registry stays the single list of slash commands. The TUI only
decides how to offer each one: run it at once when its bare name is a complete
command, otherwise put it in the prompt for the operator to finish.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

from textual.fuzzy import Matcher

from kerkov.core.commands.registry import COMMAND_SPECS, CommandSpec

# Commands that need the terminal itself, which the TUI owns.
UNSUPPORTED_COMMANDS = {"/prompt": "/prompt opens an external editor; use the CLI."}

MAX_SUGGESTIONS = 8


@dataclass(frozen=True)
class SlashCommand:
    name: str
    aliases: tuple[str, ...]
    summary: str
    category: str
    syntax: tuple[str, ...]

    @property
    def runs_bare(self) -> bool:
        """Whether the bare name is a complete invocation."""
        return not self.syntax or self.name in self.syntax

    @property
    def usage(self) -> str:
        """The first form that takes arguments, as a hint."""
        for form in self.syntax:
            if form != self.name:
                return form
        return self.name


def _from_spec(spec: CommandSpec) -> SlashCommand:
    return SlashCommand(
        name=spec.name,
        aliases=tuple(spec.aliases),
        summary=spec.help.summary,
        category=spec.help.category,
        syntax=tuple(spec.help.syntax),
    )


@lru_cache(maxsize=1)
def slash_commands() -> tuple[SlashCommand, ...]:
    return tuple(
        _from_spec(spec)
        for spec in COMMAND_SPECS
        if spec.name.startswith("/") and spec.name not in UNSUPPORTED_COMMANDS
    )


def find_command(name: str) -> Optional[SlashCommand]:
    for command in slash_commands():
        if name == command.name or name in command.aliases:
            return command
    return None


def unsupported_reason(text: str) -> Optional[str]:
    """Why a typed command cannot run in the TUI, if it cannot."""
    head = text.strip().split(maxsplit=1)[0] if text.strip() else ""
    return UNSUPPORTED_COMMANDS.get(head)


def suggest(text: str, limit: int = MAX_SUGGESTIONS) -> list[SlashCommand]:
    """Completions for a partly typed command name; prefix matches first."""
    if not text.startswith("/") or " " in text:
        return []
    query = text.lower()
    prefix = [
        command
        for command in slash_commands()
        if any(name.startswith(query) for name in (command.name, *command.aliases))
    ]
    if len(query) > 1:
        matcher = Matcher(query[1:])
        scored = sorted(
            (
                (matcher.match(f"{command.name[1:]} {command.summary}"), index, command)
                for index, command in enumerate(slash_commands())
                if command not in prefix
            ),
            key=lambda item: (-item[0], item[1]),
        )
        prefix += [command for score, _, command in scored if score > 0]
    return prefix[:limit]
