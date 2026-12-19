"""Provider names shown to the operator, shared by the CLI, TUI and web console."""

from typing import TYPE_CHECKING, Optional

from kerkov.core.custom_endpoint import CUSTOM_PROVIDER, endpoint_host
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
    "hinoki": "Hinoki",
    CUSTOM_PROVIDER: "Custom",
}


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
    return provider_label(provider_name(provider), getattr(provider, "base_url", None))
