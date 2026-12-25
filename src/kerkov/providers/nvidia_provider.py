"""NVIDIA NIM provider using its OpenAI-compatible chat API."""

from typing import Collection

from kerkov.models.reasoning_effort import COMMON_EFFORTS, ReasoningEffort
from kerkov.providers.openai_compatible import OpenAICompatibleProvider


class NvidiaProvider(OpenAICompatibleProvider):
    """Hosted inference through NVIDIA NIM API endpoints.

    The model catalog is public, so only the inherited model check proves a key.
    """

    api_label = "NVIDIA NIM"

    async def _supported_reasoning_efforts(self) -> Collection[ReasoningEffort]:
        # Other NIM models switch thinking through their own chat templates.
        return COMMON_EFFORTS if "gpt-oss" in self.model.lower() else ()
