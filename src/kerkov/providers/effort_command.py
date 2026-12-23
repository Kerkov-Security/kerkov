"""The `/effort` command, shared by the terminal and web front ends."""

import asyncio
from dataclasses import dataclass
from typing import Optional

from kerkov.core.saved_setting import override_notice, save_choice
from kerkov.core.session.reasoning_effort_manager import ReasoningEffortManager
from kerkov.models.reasoning_effort import (
    REASONING_EFFORT_DESCRIPTIONS,
    ReasoningEffort,
    parse_reasoning_effort,
)
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.providers.provider_manager import ProviderManager

EFFORT_SETTING = "REASONING_EFFORT"
LOOKUP_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class EffortReply:
    title: str
    detail: str
    effort: ReasoningEffort
    changed: bool


async def run_effort_command(
    manager: ProviderManager,
    efforts: ReasoningEffortManager,
    argument: Optional[str],
) -> EffortReply:
    """Report or change the level, raising `ValueError` with a displayable cause."""
    previous = efforts.current
    provider = manager.provider
    default = ReasoningEffort.MEDIUM.value
    if argument is None:
        parts = [
            f"{REASONING_EFFORT_DESCRIPTIONS[previous]}.",
            await _describe_sent(provider, previous),
            override_notice(EFFORT_SETTING, default=default),
            _describe_agents(manager, efforts),
        ]
    else:
        effort = efforts.set(parse_reasoning_effort(argument))
        parts = [
            await _describe_sent(provider, effort),
            _next_turn_notice(provider, effort is not previous),
            save_choice(EFFORT_SETTING, effort.value, default=default),
            _describe_agents(manager, efforts) if efforts.agent_override else "",
        ]
    return EffortReply(
        title=f"Reasoning effort: {efforts.current.value}",
        detail=" ".join(part for part in parts if part),
        effort=efforts.current,
        changed=argument is not None,
    )


def _describe_agents(manager: ProviderManager, efforts: ReasoningEffortManager) -> str:
    override = efforts.agent_override
    if override is None:
        text = "New agents use the same level"
    else:
        text = f"New agents use {override.value} (AGENT_REASONING_EFFORT)"
    if manager.agent_routing_enabled:
        text += ", except low for small tasks and medium for medium ones"
    return f"{text}."


def _next_turn_notice(provider: Optional[BaseLLMProvider], changed: bool) -> str:
    if changed and provider is not None and provider.caches_prompt_prefix:
        return (
            "Applies from the next turn, which may rewrite the prompt cache and cost "
            "more once."
        )
    return "Applies from the next turn."


async def _describe_sent(
    provider: Optional[BaseLLMProvider], requested: ReasoningEffort
) -> str:
    """Say what the active model receives, which can differ from the request."""
    if provider is None:
        return "Select a provider to see what its model accepts."
    model = provider.model
    try:
        resolved = await asyncio.wait_for(
            provider.resolve_reasoning_effort(requested), LOOKUP_TIMEOUT_SECONDS
        )
    except Exception as exc:
        provider.logger.warning(
            "Could not look up effort levels (%s)", type(exc).__name__
        )
        return f"Could not check which levels {model} accepts."
    if resolved is None:
        return f"Kerkov sends no effort to {model}, so its own default applies."
    sent = provider.describe_reasoning_effort(resolved)
    if resolved is requested:
        return f"{model} is sent {sent}."
    return f"{model} does not offer {requested.value}, so it is sent {sent}."
