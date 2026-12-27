"""The conversation's system message: how it is built and how a mode change edits it."""

from typing import Collection, List, Optional, Sequence

from kerkov.context.skills.skill_manager import SKILL_CATALOG_HEADING
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.modes import Mode
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import VERBOSITY_MARKER, VERBOSITY_PROMPTS
from kerkov.core.workflows.registry import engagement_workflow
from kerkov.models.basic_models import Message


def build_system_prompt(
    mode: Mode,
    tool_names: Collection[str],
    skill_index: str,
    agent_index: str,
    verbosity: Verbosity,
) -> str:
    """Assemble the system prompt for the tools on offer, verbosity fragment last."""
    sections = [mode.prompt_for(tool_names), skill_index, agent_index]
    body = "\n\n".join(section for section in sections if section)
    return body + VERBOSITY_MARKER + VERBOSITY_PROMPTS[verbosity]


def sync_mode_prompt(
    history: List[Message],
    mode: Mode,
    tool_names: Collection[str],
    skill_index: str,
    agent_index: str,
    verbosity: Verbosity,
) -> None:
    """Rebuild the system message in place unless it was built for `mode` and tools.

    A transcript keeps the message it started with, so a resumed conversation
    that switched mode needs this as much as the switch itself does.
    """
    if not history or history[0].role != "system":
        return
    if history[0].content.startswith(mode.prompt_for(tool_names)):
        return
    history[0].content = build_system_prompt(
        mode, tool_names, skill_index, agent_index, verbosity
    )


def sync_skill_catalog(
    history: List[Message],
    mode: Mode,
    tool_names: Collection[str],
    skill_index: str,
    agent_index: str,
    verbosity: Verbosity,
) -> bool:
    """Rebuild the system message if it lists other skills; say whether it did.

    An unchanged catalog leaves the message alone, so the cached prefix survives.
    """
    if not history or history[0].role != "system":
        return False
    content = history[0].content or ""
    # The section must end where the catalog does: a shorter catalog is also the
    # beginning of the one it replaces.
    if skill_index:
        current = any(
            f"\n\n{skill_index}{end}" in content for end in ("\n\n", VERBOSITY_MARKER)
        )
    else:
        current = SKILL_CATALOG_HEADING not in content
    if current:
        return False
    history[0].content = build_system_prompt(
        mode, tool_names, skill_index, agent_index, verbosity
    )
    return True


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


def record_mode_switch(store: EngagementStore, mode: Mode) -> Optional[str]:
    """Save `mode`, ending a workflow it does not run; return that workflow's title.

    Both land in one metadata record. Raises `OSError`, or `ValueError` with no
    engagement selected, when it cannot be written: the caller must then keep
    the old mode live, or a retry would see nothing left to switch.
    """
    definition = engagement_workflow(store.workflow)
    ends = definition is not None and mode.mode_type not in definition.modes
    store.update_mode(mode.name, end_workflow=ends)
    return definition.title if definition is not None and ends else None


def mode_switch_save_failure(current: Mode, error: Exception) -> str:
    """Say why the mode did not change: the engagement could not record it."""
    return (
        f"Mode not switched: the engagement could not be saved ({error}). "
        f"Still in {current.name}."
    )


def mode_switch_note_failure(new: Mode, error: Exception) -> str:
    """Say the switch stands but its note to the model was not saved."""
    return (
        f"Switched to {new.name}, but the switch note could not be saved "
        f"({error}). A resumed conversation will not tell the model when the "
        f"mode changed."
    )
