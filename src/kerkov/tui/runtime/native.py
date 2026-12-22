"""TUI-native versions of commands that the CLI answers with tables and typed
choices: the resume and engagement pickers, and output dialogs for `/usage`,
`/mcp` status and `/help`. Everything else still runs the shared handler.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Optional

from kerkov.agents.agent_session import truncate_task
from kerkov.cli.messages.engagements_message import EngagementsMessage
from kerkov.cli.messages.help_message import HelpMessage
from kerkov.cli.messages.mcp_message import McpMessage
from kerkov.cli.messages.resume_message import ResumeMessage
from kerkov.cli.messages.training_message import TrainingMessage
from kerkov.cli.messages.usage_message import UsageMessage
from kerkov.cli.messages.user_message import UserMessage
from kerkov.core.engagement.engagement_store import EngagementInfo, EngagementStore
from kerkov.tui.dialogs import SelectOption
from kerkov.tui.dialogs.engagements import EngagementDialog
from kerkov.tui.dialogs.info import InfoDialog

if TYPE_CHECKING:
    from kerkov.tui.runtime.host import TuiHost


def _updated(info: EngagementInfo) -> str:
    return info.updated_at[:19].replace("T", " ")


def conversation_option(info: EngagementInfo) -> SelectOption:
    return SelectOption(
        info.id,
        f"{info.id}  {info.mode}  {info.message_count} messages",
        f"{_updated(info)}  {info.model}  {info.summary}".strip(),
    )


def agent_run_option(info: EngagementInfo) -> SelectOption:
    parent = f"parent {info.parent_engagement_id or '?'}"
    task = " ".join((info.task_instruction or info.summary).split())
    return SelectOption(
        info.id,
        f"{info.id}  {info.agent_type or 'agent'}",
        f"{parent}  {task}".rstrip(),
        description_preview=f"{parent}  {truncate_task(task, limit=60)}".rstrip(),
    )


def _engagement_options(store: EngagementStore, agents: bool) -> list[SelectOption]:
    kind = "agent" if agents else "conversation"
    build = agent_run_option if agents else conversation_option
    return [build(info) for info in store.list_engagements(limit=None, kind=kind)]


async def pick_engagement(host: "TuiHost", *, agents: bool = False) -> Optional[str]:
    """Choose a saved conversation (or agent sub-run); None when cancelled."""
    app = host.app
    if app is None:
        return None
    options = await asyncio.to_thread(
        _engagement_options, host.engagement_store, agents
    )
    if not options:
        app.notify(
            "No agent sub-runs saved." if agents else "No saved engagements.",
            timeout=4,
        )
        return None
    title = "Agent sub-runs (opens read-only)" if agents else "Resume a conversation"
    placeholder = (
        "Search by ID, profile, parent or task"
        if agents
        else "Search by ID, summary, mode or model"
    )
    return await app.dialogs.open(
        EngagementDialog(title, options, placeholder=placeholder)
    )


async def _show_output(host: "TuiHost", title: str, message: UserMessage) -> None:
    app = host.app
    if app is None:
        return
    with host.console.capture() as captured:  # type: ignore[attr-defined]
        await message.execute(host)
    await app.dialogs.open(InfoDialog(title, captured))


async def run_native(host: "TuiHost", message: UserMessage) -> bool:
    """Run a TUI-native version of `message`; False to use the shared handler."""
    if isinstance(message, ResumeMessage) and not message.engagement_id:
        chosen = await pick_engagement(host)
        if chosen is not None:
            await ResumeMessage(chosen).execute(host)
        return True
    if isinstance(message, EngagementsMessage):
        chosen = await pick_engagement(host, agents=message.show_agents)
        if chosen is not None:
            await ResumeMessage(chosen).execute(host)
        return True
    if (
        host.app is not None
        and isinstance(message, TrainingMessage)
        and message.action in {"review", "status", "export"}
    ):
        await _show_output(host, "Local training examples", message)
        return True
    if isinstance(message, UsageMessage) and not message.invalid:
        await _show_output(host, "Usage", message)
        return True
    if isinstance(message, McpMessage) and message.action == "status":
        await _show_output(host, "MCP servers", message)
        return True
    if isinstance(message, HelpMessage):
        await _show_output(host, "Commands", message)
        return True
    return False
