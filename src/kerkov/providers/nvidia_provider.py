"""NVIDIA NIM provider using its OpenAI-compatible chat API."""

from kerkov.providers.openai_compatible import OpenAICompatibleProvider


class NvidiaProvider(OpenAICompatibleProvider):
    """Hosted inference through NVIDIA NIM API endpoints.

    The model catalog is public, so only the inherited model check proves a key.
    """

    api_label = "NVIDIA NIM"
