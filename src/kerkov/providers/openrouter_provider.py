"""OpenRouter provider using its OpenAI-compatible chat API."""

from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from kerkov.core.knowledge_base.findings_ledger import LEDGER_HEADER
from kerkov.core.tls import shared_tls_context
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.openai_compatible import OpenAICompatibleProvider

_CACHE_BREAKPOINT = {"type": "ephemeral"}

# Models that cache only behind explicit `cache_control` breakpoints: every
# Claude model, and the Qwen models OpenRouter lists for Alibaba's explicit
# caching (its dated snapshot endpoints are excluded). The others cache
# automatically, and Gemini uses only the last breakpoint, which would sit on
# the changing ledger and pay for a new cache entry every call.
_EXPLICIT_CACHE_QWEN_MODELS = frozenset(
    {
        "qwen/qwen3-max",
        "qwen/qwen-plus",
        "qwen/qwen3.6-plus",
        "qwen/qwen3-coder-plus",
        "qwen/qwen3-coder-flash",
    }
)


def _cache_family(model: str) -> Optional[str]:
    """`anthropic`, `qwen` or None; `~` marks OpenRouter's latest-model aliases."""
    slug = model.removeprefix("~")
    if slug.startswith("anthropic/"):
        return "anthropic"
    if slug.partition(":")[0] in _EXPLICIT_CACHE_QWEN_MODELS:
        return "qwen"
    return None


def _with_breakpoint(message: Dict[str, Any]) -> Dict[str, Any]:
    """Mark the message's last text part; text-less messages stay unmarked."""
    content = message.get("content")
    if isinstance(content, str):
        parts: List[Any] = [{"type": "text", "text": content}] if content else []
    elif isinstance(content, list):
        parts = list(content)
    else:
        return message
    for index in range(len(parts) - 1, -1, -1):
        part = parts[index]
        if isinstance(part, dict) and part.get("type") == "text" and part["text"]:
            parts[index] = {**part, "cache_control": dict(_CACHE_BREAKPOINT)}
            return {**message, "content": parts}
    return message


def add_cache_breakpoints(
    messages: List[Dict[str, Any]], family: str
) -> List[Dict[str, Any]]:
    """Cache the system prompt and the conversation, not the volatile tail.

    The trailing system messages (findings ledger, per-turn prompts) change
    between calls, so the second breakpoint goes on the last message before
    them, as `AnthropicProvider` places it. For Claude the ledger is sent as
    user text: system messages after the first may be folded into the top-level
    system prompt, which would put it ahead of the whole cached prefix. Other
    tail messages, such as a workflow overlay, are trusted instructions that
    are static for the turn, so they keep the `system` role and its priority.
    """
    result = list(messages)
    leading = 0
    while leading < len(result) and result[leading]["role"] == "system":
        leading += 1
    tail = len(result)
    while tail > leading and result[tail - 1]["role"] == "system":
        tail -= 1
    if leading:
        result[leading - 1] = _with_breakpoint(result[leading - 1])
    if tail > leading:
        result[tail - 1] = _with_breakpoint(result[tail - 1])
    if family == "anthropic":
        for index in range(tail, len(result)):
            if _is_ledger(result[index]):
                result[index] = {**result[index], "role": "user"}
    return result


def _is_ledger(message: Dict[str, Any]) -> bool:
    content = message.get("content")
    return isinstance(content, str) and content.startswith(LEDGER_HEADER)


def _efforts_from_metadata(metadata: Dict[str, Any]) -> Tuple[ReasoningEffort, ...]:
    """Levels the catalog lists for the model; empty if it offers no choice.

    A null list means every level is accepted. A missing one means the model
    reasons without letting the request choose how much.
    """
    reasoning = metadata.get("reasoning")
    if not isinstance(reasoning, dict) or "supported_efforts" not in reasoning:
        return ()
    listed = reasoning["supported_efforts"]
    if listed is None:
        return tuple(ReasoningEffort)
    if not isinstance(listed, list):
        return ()
    return tuple(level for level in ReasoningEffort if level.value in listed)


class OpenRouterProvider(OpenAICompatibleProvider):
    """Hosted inference through OpenRouter API endpoints."""

    api_label = "OpenRouter"
    effort_field = "reasoning"
    # A missing reasoning_content or a general mention of reasoning is not
    # a rejection of the reasoning object or its effort setting.
    effort_error_pattern = (
        r"\breasoning[._ ]effort\b"
        r"|\b(?:field|parameter|option)\W+reasoning\b(?!\.\w)"
        r"|\breasoning\W+(?:is )?(?:not supported|unsupported|not allowed)\b"
    )

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        http_referer: Optional[str] = None,
        app_title: Optional[str] = None,
        timeout_seconds: int = 60,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
        )
        self.http_referer = http_referer
        self.app_title = app_title
        self._context_window_cache: Dict[str, Optional[int]] = {}
        self._max_output_cache: Dict[str, Optional[int]] = {}
        self._effort_cache: Dict[str, Optional[Tuple[ReasoningEffort, ...]]] = {}

    async def _supported_reasoning_efforts(
        self,
    ) -> Optional[Tuple[ReasoningEffort, ...]]:
        if not self._is_hosted_openrouter():
            return ()
        if self.model not in self._effort_cache:
            await self._populate_model_token_caches()
        return self._effort_cache.get(self.model)

    def _effort_value(self, effort: ReasoningEffort) -> Dict[str, str]:
        return {"effort": effort.value}

    def _adjust_payload(self, payload: Dict[str, Any]) -> None:
        # A custom OPENROUTER_BASE_URL may be any OpenAI-compatible server,
        # which can reject content parts or OpenRouter's cache fields.
        if not self._is_hosted_openrouter():
            return
        family = _cache_family(self.model)
        if family is not None:
            payload["messages"] = add_cache_breakpoints(payload["messages"], family)

    @property
    def _headers(self) -> Dict[str, str]:
        headers = super()._headers
        if self.http_referer:
            headers["HTTP-Referer"] = self.http_referer
        if self.app_title:
            headers["X-OpenRouter-Title"] = self.app_title
        return headers

    def validate_connection(self) -> bool:
        try:
            hosted_openrouter = self._is_hosted_openrouter()
            with httpx.Client(
                base_url=self.base_url,
                headers=self._headers,
                timeout=self.timeout_seconds,
            ) as client:
                if hosted_openrouter:
                    # The hosted catalog is public; /key validates credentials
                    # without generating billable model output.
                    response = client.get("/key")
                else:
                    # Startup checks must remain cheap and model-independent.
                    response = client.get("/models")
                response.raise_for_status()
                data = response.json()
            expected = dict if hosted_openrouter else list
            return isinstance(data, dict) and isinstance(data.get("data"), expected)
        except Exception as exc:
            self.logger.error(
                "OpenRouter connection validation failed (%s)", type(exc).__name__
            )
            return False

    def validate_model(self) -> bool:
        if self._is_hosted_openrouter():
            return self.validate_connection()
        try:
            # A custom catalog can be public. Explicit model selection/setup
            # verifies authenticated inference without sending engagement history.
            with httpx.Client(
                base_url=self.base_url,
                headers=self._headers,
                timeout=self.timeout_seconds,
            ) as client:
                response = client.post(
                    "/chat/completions",
                    json={
                        "model": self.model,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "max_tokens": 1,
                        "stream": False,
                    },
                )
                response.raise_for_status()
                data = response.json()
            choices = data.get("choices") if isinstance(data, dict) else None
            if not isinstance(choices, list) or not choices:
                return False
            message = (
                choices[0].get("message") if isinstance(choices[0], dict) else None
            )
            return (
                isinstance(message, dict)
                and message.get("role") == "assistant"
                and (
                    isinstance(message.get("content"), str)
                    or ("content" in message and message["content"] is None)
                )
            )
        except Exception as exc:
            self.logger.error(
                "OpenRouter model validation failed (%s)", type(exc).__name__
            )
            return False

    def _is_hosted_openrouter(self) -> bool:
        """Only the canonical API origin and prefix guarantee the /key route."""
        url = urlsplit(self.base_url)
        return (
            url.scheme == "https"
            and url.hostname == "openrouter.ai"
            and url.port in (None, 443)
            and url.path.rstrip("/") == "/api/v1"
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
        )

    async def get_max_context_tokens(self) -> Optional[int]:
        if self.model in self._context_window_cache:
            return self._context_window_cache[self.model]
        await self._populate_model_token_caches()
        return self._context_window_cache.get(self.model)

    async def _populate_model_token_caches(self) -> None:
        context_window: Optional[int] = None
        efforts: Optional[Tuple[ReasoningEffort, ...]] = None
        try:
            metadata = await self._fetch_model_metadata()
            context_window, _ = self._extract_model_token_limits(metadata)
            efforts = _efforts_from_metadata(metadata)
        except Exception as exc:
            self.logger.warning(
                f"Failed to retrieve OpenRouter model token limits: {exc}"
            )
        self._context_window_cache[self.model] = context_window
        self._effort_cache[self.model] = efforts
        # Avoid sending OpenRouter's largest provider cap as per-turn
        # max_tokens.
        self._max_output_cache[self.model] = None

    async def _fetch_model_metadata(self) -> Dict[str, Any]:
        author, slug = self._split_model_slug(self.model)
        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._headers,
            timeout=self.timeout_seconds,
            verify=await shared_tls_context(),
        ) as client:
            response = await client.get(f"/model/{author}/{slug}")
            self._raise_for_status(response)
            data = response.json()

        model_data = data.get("data") if isinstance(data, dict) else None
        return model_data if isinstance(model_data, dict) else data

    @staticmethod
    def _split_model_slug(model: str) -> Tuple[str, str]:
        if "/" not in model:
            raise ValueError(
                "OpenRouter model must be an author/slug pair: " f"{model}"
            )
        author, slug = model.split("/", 1)
        if not author or not slug:
            raise ValueError(
                "OpenRouter model must be an author/slug pair: " f"{model}"
            )
        return author, slug

    @staticmethod
    def _extract_model_token_limits(
        metadata: Dict[str, Any],
    ) -> Tuple[Optional[int], Optional[int]]:
        top_provider = metadata.get("top_provider")
        if not isinstance(top_provider, dict):
            top_provider = {}

        context_window = OpenRouterProvider._coerce_optional_int(
            metadata.get("context_length") or top_provider.get("context_length")
        )
        max_output = OpenRouterProvider._coerce_optional_int(
            top_provider.get("max_completion_tokens")
        )
        return context_window, max_output

    @staticmethod
    def _coerce_optional_int(value: Any) -> Optional[int]:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
