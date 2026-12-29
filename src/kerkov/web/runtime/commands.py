"""The slash commands the web console offers and how it classifies them.

Single source of truth for two things that must agree: the suggestion menu the
browser renders and the runtime's decision about which messages are local
commands rather than prompts for the model. The menu can only ever offer a
command the console actually handles, because both are built from the
web-exposed subset of `core.commands` here. Summaries come from the shared
registry so the wording cannot drift from the terminal's `/help`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, List, Optional, Tuple

from kerkov.core.commands import spec_by_name, unknown_command_detail
from kerkov.core.session.approval_mode_manager import (
    APPROVAL_MODE_DESCRIPTIONS,
    ApprovalMode,
)
from kerkov.core.session.continuation import CONTINUATION_DESCRIPTIONS
from kerkov.core.session.mode_manager import ModeManager
from kerkov.core.session.verbosity_manager import VERBOSITY_DESCRIPTIONS, Verbosity
from kerkov.models.reasoning_effort import REASONING_EFFORT_DESCRIPTIONS
from kerkov.providers.codex.daybreak import DAYBREAK_DESCRIPTIONS, DaybreakChoice


class WebCommandScope(str, Enum):
    """Where a web command runs once chosen."""

    SERVER = "server"  # sent over the socket, handled by _handle_web_command
    CLIENT = "client"  # resolved entirely in the browser, never sent


@dataclass(frozen=True)
class WebCommandArg:
    """One value a command accepts, shown as a second-level suggestion."""

    value: str
    summary: str


@dataclass(frozen=True)
class WebCommand:
    """A slash command the console exposes in the suggestion menu."""

    name: str
    scope: WebCommandScope
    summary: str
    args: Tuple[WebCommandArg, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "scope": self.scope.value,
            "summary": self.summary,
            "args": [{"value": arg.value, "summary": arg.summary} for arg in self.args],
        }


@dataclass(frozen=True)
class _WebCommandSpec:
    """How the console exposes one shared intent: its scope, args, and any
    web-specific summary override (otherwise the registry summary is used)."""

    name: str
    scope: WebCommandScope
    summary_override: Optional[str] = None
    args: Callable[[ModeManager], Tuple[WebCommandArg, ...]] = lambda _manager: ()


def _registry_summary(name: str, fallback: str) -> str:
    """The shared registry's one-line summary for a command name."""
    spec = spec_by_name(name)
    return spec.help.summary if spec is not None else fallback


def _mode_args(mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(
        WebCommandArg(mode.mode_type.value, mode.description)
        for mode in mode_manager.list_modes().values()
    )


# The settings commands' options come from their enums, not the mode manager,
# so these arg providers ignore the manager they are handed.
def _verbosity_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(WebCommandArg(v.value, VERBOSITY_DESCRIPTIONS[v]) for v in Verbosity)


def _approval_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(
        WebCommandArg(a.value, APPROVAL_MODE_DESCRIPTIONS[a]) for a in ApprovalMode
    )


def _continuation_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(
        WebCommandArg(continuation.value, description)
        for continuation, description in CONTINUATION_DESCRIPTIONS.items()
    )


def _effort_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(
        WebCommandArg(effort.value, description)
        for effort, description in REASONING_EFFORT_DESCRIPTIONS.items()
    )


def _daybreak_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return tuple(
        WebCommandArg(c.value, DAYBREAK_DESCRIPTIONS[c])
        for c in (DaybreakChoice.ON, DaybreakChoice.OFF, DaybreakChoice.AUTO)
    )


def _mcp_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return (
        WebCommandArg("status", "Servers, connection and auth state."),
        WebCommandArg("list", "Mapped tool names beside the originals."),
        WebCommandArg("prompts", "Prompt templates the servers offer."),
        WebCommandArg("prompt", "Send a server's prompt as your next message."),
        WebCommandArg("connect", "Re-read mcp.json and connect servers."),
        WebCommandArg("disconnect", "Close one server and withdraw its tools."),
    )


def _browser_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return (
        WebCommandArg("status", "What is connected, and the tabs it can use."),
        WebCommandArg("local", "Connect the Chrome or Edge you have open."),
        WebCommandArg("off", "Disconnect and leave your tabs open."),
    )


def _skill_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return (
        WebCommandArg("search", "Find skills by keyword."),
        WebCommandArg("reload", "Pick up added, edited and removed skills."),
    )


def _workflow_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return (
        WebCommandArg(
            "compliance assess", "Set up a compliance assessment in Conversation."
        ),
        WebCommandArg("compliance restart", "Choose a saved assessment to repeat."),
        WebCommandArg("ctf", "Whether the CTF objective is active."),
        WebCommandArg("ctf start", "Set the CTF objective for this engagement."),
        WebCommandArg("ctf stop", "End the CTF objective; later turns run plain."),
    )


def _assess_args(_mode_manager: ModeManager) -> Tuple[WebCommandArg, ...]:
    return (
        WebCommandArg("restart", "Choose a saved assessment to repeat without fixes."),
    )


# The intents the console exposes in the menu, in display order. Keep every
# SERVER entry dispatchable by `web_command()` (enforced by
# tests/web/command_catalog_test.py).
_WEB_COMMANDS: Tuple[_WebCommandSpec, ...] = (
    _WebCommandSpec(
        name="/help",
        scope=WebCommandScope.CLIENT,
        # The console's /help lists these commands rather than opening the CLI's
        # per-command detail pages, so its summary is web-specific.
        summary_override="List the commands the console understands.",
    ),
    _WebCommandSpec(name="/clear", scope=WebCommandScope.SERVER),
    _WebCommandSpec(name="/mode", scope=WebCommandScope.SERVER, args=_mode_args),
    _WebCommandSpec(
        name="/continuation", scope=WebCommandScope.SERVER, args=_continuation_args
    ),
    _WebCommandSpec(
        name="/verbosity", scope=WebCommandScope.SERVER, args=_verbosity_args
    ),
    _WebCommandSpec(
        name="/approval", scope=WebCommandScope.SERVER, args=_approval_args
    ),
    _WebCommandSpec(name="/effort", scope=WebCommandScope.SERVER, args=_effort_args),
    _WebCommandSpec(
        name="/daybreak", scope=WebCommandScope.SERVER, args=_daybreak_args
    ),
    _WebCommandSpec(
        name="/mcp",
        scope=WebCommandScope.SERVER,
        # Keys, logins and mcp.json edits stay in the CLI.
        summary_override="Show, connect or disconnect MCP servers, or use a prompt.",
        args=_mcp_args,
    ),
    _WebCommandSpec(
        name="/skill",
        scope=WebCommandScope.SERVER,
        summary_override="List, search or reload skills.",
        args=_skill_args,
    ),
    _WebCommandSpec(name="/browser", scope=WebCommandScope.SERVER, args=_browser_args),
    _WebCommandSpec(name="/assess", scope=WebCommandScope.SERVER, args=_assess_args),
    _WebCommandSpec(
        name="/workflow",
        scope=WebCommandScope.SERVER,
        summary_override="List workflows, set up an assessment or manage the CTF objective.",
        args=_workflow_args,
    ),
)


def web_commands(mode_manager: Optional[ModeManager] = None) -> List[WebCommand]:
    """Build the command list, filling `/mode` options from the live modes."""
    manager = mode_manager or ModeManager()
    return [
        WebCommand(
            name=entry.name,
            scope=entry.scope,
            summary=entry.summary_override or _registry_summary(entry.name, entry.name),
            args=entry.args(manager),
        )
        for entry in _WEB_COMMANDS
    ]


def command_catalog(mode_manager: Optional[ModeManager] = None) -> List[dict[str, Any]]:
    """The serialized command list sent to the browser in `session.ready`."""
    return [command.to_payload() for command in web_commands(mode_manager)]


def unsupported_command_detail(
    message: str, mode_manager: Optional[ModeManager] = None
) -> str:
    """The error for a typed command the console has no handler for."""
    token = message.split()[0]
    offered = [command.name for command in web_commands(mode_manager)]
    spec = spec_by_name(token)
    if spec is None:
        return unknown_command_detail(token, offered)
    if spec.name in offered:
        return (
            f"{message} is not supported in the web console. "
            "Type /help to list the commands it understands."
        )
    return (
        f"{token} is only available in the terminal CLI. "
        "Type /help to list the commands the console understands."
    )
