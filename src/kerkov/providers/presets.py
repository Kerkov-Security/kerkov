"""Named vendors that need only settings on top of `OpenAICompatibleProvider`.

Add a vendor here when its API has no quirks, and check its values against a
real key: a wrong `replays_reasoning` fails only after the first tool call.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderPreset:
    """Fixed connection facts; the key and default model live in configuration."""

    name: str
    base_url: str
    context_tokens: int
    caches_prompt_prefix: bool
    replays_reasoning: bool


PROVIDER_PRESETS = {
    preset.name: preset
    for preset in (
        ProviderPreset(
            name="hinoki",
            base_url="https://inference.hinoki.security/v1",
            context_tokens=1_048_576,
            caches_prompt_prefix=True,
            replays_reasoning=False,
        ),
    )
}
