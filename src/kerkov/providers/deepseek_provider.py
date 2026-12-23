"""DeepSeek provider using its OpenAI-compatible chat API."""

from typing import Any, Collection, Dict, List

import httpx

from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import ProviderAPIError
from kerkov.providers.openai_compatible import OpenAICompatibleProvider


class DeepSeekProvider(OpenAICompatibleProvider):
    """Hosted inference through DeepSeek API endpoints."""

    api_label = "DeepSeek"
    empty_assistant_content = ""
    replays_reasoning = True

    async def _supported_reasoning_efforts(self) -> Collection[ReasoningEffort]:
        return (ReasoningEffort.LOW, ReasoningEffort.HIGH, ReasoningEffort.MAX)

    def describe_reasoning_effort(self, resolved: ReasoningEffort) -> str:
        return (
            f"{resolved.value} unless tools are enabled and a prior reply lacks "
            "reasoning. In that case, Kerkov disables thinking and omits effort"
        )

    def _adjust_payload(self, payload: Dict[str, Any]) -> None:
        if "tools" not in payload:
            return
        # Thinking with tools requires reasoning for every assistant turn,
        # including turns without calls. Keep imported conversations usable
        # in non-thinking mode until incompatible history is compacted away.
        if any(
            message["role"] == "assistant" and "reasoning_content" not in message
            for message in payload["messages"]
        ):
            payload["thinking"] = {"type": "disabled"}
            payload.pop(self.effort_field, None)
            for message in payload["messages"]:
                message.pop("reasoning_content", None)

    def validate_model(self) -> bool:
        # The catalog requires the key, so it proves access without inference.
        return self.validate_connection()

    def _cache_read_tokens(self, usage_data: Dict[str, Any]) -> Any:
        cached_tokens = usage_data.get("prompt_cache_hit_tokens")
        if cached_tokens is None:
            return super()._cache_read_tokens(usage_data)
        return cached_tokens

    def _convert_message(self, msg: Message) -> List[Dict[str, Any]]:
        if msg.summary_level is not None:
            # Compactor summaries are supplied context, not model turns
            # with replayable reasoning. Keep them out of the assistant
            # history so compaction alone never disables thinking.
            return [{"role": "user", "content": msg.content}]
        return super()._convert_message(msg)

    @classmethod
    def _raise_for_status(cls, response: httpx.Response) -> None:
        if response.status_code == 402:
            raise ProviderAPIError(
                "DeepSeek API error 402: Insufficient balance. "
                "Please top up your DeepSeek account.",
                status_code=402,
                quotes_provider=False,
            )
        super()._raise_for_status(response)
