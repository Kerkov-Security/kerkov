"""Provider names shown to the operator, shared by the CLI, TUI and web console."""

from typing import TYPE_CHECKING, Optional

from kerkov.core.credentials import PROVIDER_ALIASES
from kerkov.core.custom_endpoint import (
    CUSTOM_PROVIDER,
    endpoint_host,
    is_custom_provider,
)
from kerkov.providers.base_provider import normalize_provider_name, provider_name

if TYPE_CHECKING:
    from kerkov.providers.base_provider import BaseLLMProvider

PROVIDER_LABELS = {
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "nvidia": "NVIDIA",
    "openrouter": "OpenRouter",
    "deepseek": "DeepSeek",
    "ollama": "Ollama",
    "codex": "Codex",
    CUSTOM_PROVIDER: "Custom",
}


def configured_provider_id(name: str) -> str:
    """Resolve startup aliases without accepting legacy class names as settings."""
    name = name.strip().lower()
    if is_custom_provider(name):
        return CUSTOM_PROVIDER
    if name == "openai-codex":
        return "codex"
    return PROVIDER_ALIASES.get(name, name)


def provider_label(name: str, base_url: Optional[str] = None) -> str:
    """Label a provider; a custom endpoint also names the host it talks to."""
    canonical = normalize_provider_name(name)
    label = PROVIDER_LABELS.get(canonical, canonical)
    if canonical == CUSTOM_PROVIDER and isinstance(base_url, str):
        host = endpoint_host(base_url)
        if host:
            return f"{label} ({host})"
    return label


def active_provider_label(provider: "BaseLLMProvider") -> str:
    label = provider_label(provider_name(provider), getattr(provider, "base_url", None))
    plan = getattr(provider, "plan_label", None)
    return f"{label} ({plan})" if isinstance(plan, str) else label
