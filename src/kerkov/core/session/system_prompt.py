"""The conversation's system message: how it is built and how a mode change edits it."""

from typing import List, Optional, Sequence

from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.modes import Mode
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER, VERBOSITY_PROMPTS
from kerkov.core.workflows.registry import engagement_workflow
from kerkov.models.basic_models import Message


def build_system_prompt(
    mode: Mode, skill_index: str, agent_index: str, verbosity: Verbosity
) -> str:
    """Assemble the system prompt, with the verbosity fragment last."""
    sections = [mode.system_prompt, skill_index, agent_index]
    body = "\n\n".join(section for section in sections if section)
    return body + VERBOSITY_MARKER + VERBOSITY_PROMPTS[verbosity]


def sync_mode_prompt(
    history: List[Message],
    mode: Mode,
    skill_index: str,
    agent_index: str,
    verbosity: Verbosity,
) -> None:
    """Rebuild the system message in place if it was built for another mode.

    A transcript keeps the message it started with, so a resumed conversation
    that switched mode needs this as much as the switch itself does.
    """
    if not history or history[0].role != "system":
        return
    if history[0].content.startswith(mode.system_prompt):
        return
    history[0].content = build_system_prompt(mode, skill_index, agent_index, verbosity)


def mode_switch_message(old: Mode, new: Mode) -> Message:
    """Tell the model that earlier turns ran under another role."""
    return Message(
        role="user",
        content=(
            f"[The operator switched the mode from {old.name} to {new.name}. "
            f"Follow the {new.name} instructions from here on; how earlier turns "
            f"behaved under {old.name} no longer applies.]"
        ),
        context_only=True,
    )


def mode_switch_refusal(current: Mode, agents: Sequence[str]) -> str:
    """Say why the mode did not change: agents of the old role outlived the stop."""
    verb = "is" if len(agents) == 1 else "are"
    return (
        f"Mode not switched: {', '.join(agents)} {verb} still running after being "
        f"told to stop. Still in {current.name}. Try /mode again."
    )


def end_mismatched_workflow(store: EngagementStore, mode: Mode) -> Optional[str]:
    """Stop an engagement workflow that does not run in `mode`; return its title."""
    definition = engagement_workflow(store.workflow)
    if definition is None or mode.mode_type in definition.modes:
        return None
    store.update_workflow(None)
    return definition.title
