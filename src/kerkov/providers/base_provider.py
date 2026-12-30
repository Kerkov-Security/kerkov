"""
Base provider interface for LLM integrations.
"""

import hashlib
import re
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

from kerkov.core.logging.logger_factory import get_logger
from kerkov.models.basic_models import LLMResponse, Message
from kerkov.models.reasoning_effort import (
    COMMON_EFFORTS,
    ReasoningEffort,
    nearest_effort,
)

if TYPE_CHECKING:
    import httpx

    from kerkov.tools.base_tool import BaseTool


# Per call rather than per instance: one provider serves a conversation across
# `/clear` and `/resume`, and a provider switch must not change the key.
_CONVERSATION_ID: ContextVar[Optional[str]] = ContextVar(
    "conversation_id", default=None
)
_COMPLETION_PURPOSE: ContextVar[str] = ContextVar(
    "completion_purpose", default="completion"
)


@dataclass
class SentOptions:
    """What the provider put in one call, filled in while the call runs."""

    reasoning_effort: Optional[ReasoningEffort] = None


_SENT_OPTIONS: ContextVar[Optional[SentOptions]] = ContextVar(
    "sent_options", default=None
)


_SENDABLE_CONVERSATION_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _sendable_conversation_id(conversation_id: Optional[str]) -> Optional[str]:
    """`conversation_id` itself when it is a short ASCII token, else a digest.

    Providers send the id in request headers, which must be ASCII, and in
    bodies, where a hand-edited transcript header must not carry anything long.
    """
    if conversation_id is None or _SENDABLE_CONVERSATION_ID.fullmatch(conversation_id):
        return conversation_id
    digest = hashlib.sha256(conversation_id.encode("utf-8", "surrogatepass"))
    return digest.hexdigest()[:32]


@contextmanager
def conversation_scope(
    conversation_id: Optional[str], *, purpose: str = "completion"
) -> Iterator[SentOptions]:
    """Identify this provider call, and collect the options it is sent with."""
    sent = SentOptions()
    token = _CONVERSATION_ID.set(conversation_id)
    purpose_token = _COMPLETION_PURPOSE.set(purpose)
    sent_token = _SENT_OPTIONS.set(sent)
    try:
        yield sent
    finally:
        _SENT_OPTIONS.reset(sent_token)
        _COMPLETION_PURPOSE.reset(purpose_token)
        _CONVERSATION_ID.reset(token)


def current_conversation_id() -> Optional[str]:
    """The id `conversation_scope` set, in a form safe to send in a header."""
    return _sendable_conversation_id(_CONVERSATION_ID.get())


def current_completion_purpose() -> str:
    return _COMPLETION_PURPOSE.get()


_PROVIDER_NAMES = {
    alias: canonical
    for canonical, aliases in {
        "anthropic": ("AnthropicProvider", "claude"),
        "gemini": ("GeminiProvider", "google", "google-gemini"),
        "nvidia": ("NvidiaProvider", "nim", "nvidia-nim"),
        "openrouter": ("OpenRouterProvider", "open-router"),
        "deepseek": ("DeepSeekProvider",),
        "ollama": ("OllamaProvider",),
        "codex": ("CodexProvider", "ChatGPTPlanProvider", "openai-codex"),
        "custom": ("openai-compatible",),
    }.items()
    for alias in (canonical, *(name.lower() for name in aliases))
}


def normalize_provider_name(name: str) -> str:
    """Canonicalize built-in names and legacy class labels, preserving custom names."""
    name = name.strip()
    return _PROVIDER_NAMES.get(name.lower(), name)


def provider_name(provider: "BaseLLMProvider") -> str:
    """Resolve the provider's declared identity with a legacy class-name fallback."""
    info = provider.get_model_info()
    name = info.get("provider") if isinstance(info, dict) else None
    if not isinstance(name, str) or not name.strip():
        name = type(provider).__name__
    return normalize_provider_name(name)


class ContextOverflowError(ValueError):
    """A prompt too large for the model; the message is safe to show in the browser."""


class IncompleteStreamError(ValueError):
    """A streamed response that ended before the provider signalled completion."""


_REDACTED = "<redacted>"
# Shorter values are placeholders such as Ollama's, and replacing them would
# mangle ordinary words in the message.
_MIN_REDACTED_SECRET_CHARS = 8
_URL_USERINFO = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")
_CREDENTIAL_HEADERS = ("authorization", "x-api-key", "api-key")
_AUTH_SCHEME = re.compile(r"^(?:bearer|basic|token)\s+", re.IGNORECASE)


class FailureReason(StrEnum):
    """Stable failure causes, saved in usage logs and read by scripts."""

    POLICY_REFUSAL = "policy_refusal"
    ACCESS = "access"


def redact_provider_message(message: str, secrets: Iterable[str]) -> str:
    """Remove credentials and URL userinfo before limiting a provider message."""
    for secret in secrets:
        if len(secret) >= _MIN_REDACTED_SECRET_CHARS:
            message = message.replace(secret, _REDACTED)
    return _URL_USERINFO.sub(r"\1", message)


class ProviderAPIError(ValueError):
    """A provider's failure response, with request credentials redacted.

    Providers echo request keys and URLs back in error bodies, so construction
    redacts each of `secrets` and the userinfo of every URL in the message. The
    message can still quote request content the provider echoed, so surfaces
    beyond the local terminal show `summary` instead. A message Kerkov wrote
    itself passes `quotes_provider=False` and is its own summary.
    """

    failure_reason: Optional[FailureReason] = None

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        secrets: Iterable[str] = (),
        quotes_provider: bool = True,
    ) -> None:
        super().__init__(redact_provider_message(message, secrets))
        self.status_code = status_code
        self.quotes_provider = quotes_provider

    @property
    def summary(self) -> str:
        """The failure in Kerkov's words, without text the provider sent back."""
        if not self.quotes_provider:
            return str(self)
        status = self.status_code
        if status is None:
            return "The provider reported an error during the response."
        try:
            phrase = f" {HTTPStatus(status).phrase}"
        except ValueError:
            phrase = ""
        return f"The provider returned HTTP {status}{phrase}."

    @property
    def hint(self) -> Optional[str]:
        """What the operator can do about this status, if it suggests something."""
        status = self.status_code
        if status in (401, 403):
            return "Check the provider's API key or sign-in."
        if status == 429:
            return "The provider is rate limiting requests; wait and try again."
        if status is not None and status >= 500:
            return "The provider reported a server error; try again shortly."
        return None


def failure_reason(error: BaseException) -> Optional[FailureReason]:
    """The machine-readable cause of `error`, or None when it is unclassified."""
    return error.failure_reason if isinstance(error, ProviderAPIError) else None


def describe_provider_failure(error: Exception, *, quote_provider: bool = True) -> str:
    """`error`'s message, then the operator hint of a provider status that has one.

    With `quote_provider` False a `ProviderAPIError` is described by its
    `summary`, so nothing the provider sent back is repeated.
    """
    if not isinstance(error, ProviderAPIError):
        return str(error)
    text = str(error) if quote_provider else error.summary
    hint = error.hint
    return f"{text} {hint}" if hint else text


def credential_values(headers: Mapping[str, str]) -> Tuple[str, ...]:
    """The credential values among request `headers`, without their auth scheme."""
    values = (
        value for name, value in headers.items() if name.lower() in _CREDENTIAL_HEADERS
    )
    return tuple(_AUTH_SCHEME.sub("", value).strip() for value in values if value)


def request_credentials(response: "httpx.Response") -> Tuple[str, ...]:
    """The credential header values sent with the request `response` answers."""
    try:
        headers = response.request.headers
    except RuntimeError:  # A response built without a request.
        return ()
    return credential_values(headers)


class BaseLLMProvider(ABC):
    """Abstract base class for LLM providers."""

    def __init__(self, api_key: str, model: str):
        """
        Initialize the LLM provider.

        Args:
            api_key: API key for the provider
            model: Model identifier to use
        """
        self.api_key = api_key
        self.model = model
        self.logger = get_logger(self.__class__.__name__)
        self._effort_rejected_models: Set[str] = set()
        self._effort_notices: Set[Tuple[str, ReasoningEffort]] = set()

    def set_model(self, model: str):
        self.logger.info(f"Switching model from '{self.model}' to '{model}'")
        self.model = model

    def fork(self, model: Optional[str] = None) -> "BaseLLMProvider":
        """Snapshot model selection without recreating transport or auth resources.

        Provider model state and local cache containers belong to the new object.
        SDK clients and auth managers are intentionally shared: rebuilding them
        can reconfigure SDK globals or race rotating credentials. Subclasses with
        additional mutable per-run state must override this method to isolate it.
        ``set_model`` preserves provider-specific local catalog validation without
        performing a remote model lookup or changing the source provider.
        """
        selected = self.model if model is None else model
        if not selected or any(char.isspace() for char in selected):
            raise ValueError("Model must be a nonempty ID without whitespace.")
        provider = copy(self)
        for name, value in vars(self).items():
            if isinstance(value, (dict, list, set)):
                setattr(provider, name, copy(value))
        provider.set_model(selected)
        return provider

    @property
    def caches_prompt_prefix(self) -> bool:
        """Whether the provider caches a stable prompt prefix across turns.

        When True, the engine keeps mutable working state (the findings ledger)
        out of the cached prefix by placing it at the tail of the request rather
        than near the front. Other providers keep the ledger high, where it is
        most salient. This is a placement hint; the provider handles any cache
        configuration or relies on the API's automatic prefix caching.
        """
        return False

    @abstractmethod
    async def complete(
        self,
        messages: List[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List["BaseTool"]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        """
        Generate a completion from the LLM.

        Args:
            messages: List of conversation messages
            temperature: Sampling temperature. When None, the provider's own
                default is used (no value is forwarded to the API). Accepted
                ranges vary per provider — Anthropic/Ollama: 0.0–1.0,
                Gemini/OpenAI/DeepSeek: 0.0–2.0 (DeepSeek defaults to 1.0).
                DeepSeek thinking mode and Codex Responses ignore this value.
            max_tokens: Maximum tokens to generate
            tools: Optional list of tools the LLM can use
            on_delta: Optional callback invoked with each chunk of assistant
                text as it streams. When None the provider accumulates the
                response internally and returns it whole (the agent path); the
                returned `LLMResponse` is identical either way.
            reasoning_effort: How much the model reasons before answering. Each
                provider rounds it to a level the model accepts and sends its own
                field, or omits the field when the model has no such control or
                this is None.

        Returns:
            LLMResponse object with the completion
        """
        pass

    async def resolve_reasoning_effort(
        self, requested: Optional[ReasoningEffort]
    ) -> Optional[ReasoningEffort]:
        """The level the current model is sent for `requested`; None omits it."""
        if requested is None or self.model in self._effort_rejected_models:
            return None
        supported = await self._supported_reasoning_efforts()
        if supported is None:
            supported = COMMON_EFFORTS
        resolved = nearest_effort(requested, supported)
        if resolved is not requested:
            self._note_effort_change(requested, resolved)
        self._record_sent_effort(resolved)
        return resolved

    @staticmethod
    def _record_sent_effort(effort: Optional[ReasoningEffort]) -> None:
        sent = _SENT_OPTIONS.get()
        if sent is not None:
            sent.reasoning_effort = effort

    async def _supported_reasoning_efforts(
        self,
    ) -> Optional[Collection[ReasoningEffort]]:
        """Levels the current model accepts: empty for none, None if unknown.

        A provider that translates effort overrides this. The default keeps the
        field out of requests to every other one.
        """
        return ()

    def describe_reasoning_effort(self, resolved: ReasoningEffort) -> str:
        """What the request carries for a resolved level, in the operator's words."""
        return resolved.value

    def _note_effort_change(
        self, requested: ReasoningEffort, resolved: Optional[ReasoningEffort]
    ) -> None:
        """Log once per model and level that the requested level is not sent."""
        notice = (self.model, requested)
        if notice in self._effort_notices:
            return
        self._effort_notices.add(notice)
        outcome = f"sending {resolved.value}" if resolved else "leaving it out"
        self.logger.info(
            f"{self.model} does not accept reasoning effort {requested.value}; "
            f"{outcome}."
        )

    def _remember_effort_rejection(self) -> None:
        """Stop sending effort to the current model after the API refused it."""
        self._effort_rejected_models.add(self.model)
        self._record_sent_effort(None)
        self.logger.warning(
            f"{self.model} rejected the reasoning effort field; retrying without "
            "it and leaving it out for the rest of this session."
        )

    @abstractmethod
    def validate_connection(self) -> bool:
        """
        Validate the provider connection and credentials.

        Returns:
            True if connection is valid, False otherwise
        """
        pass

    def validate_model(self) -> bool:
        """Validate the selected chat model before an explicit web switch.

        Providers may override this with a model probe while keeping startup
        connection checks inexpensive and independent of model availability.
        """
        return self.validate_connection()

    @abstractmethod
    def list_models(self) -> List[str]:
        """List available model identifiers.

        An empty list means the provider answered with no models. Report a
        failed lookup by raising, never as an empty list: `ModelCatalogError`
        carries a displayable cause, and front ends show any other exception
        only as a generic failure.
        """
        pass

    @abstractmethod
    async def get_max_context_tokens(self) -> Optional[int]:
        """
        Return the maximum context window size (in tokens) for the current model.

        Implementations should cache per-model results and avoid blocking the
        event loop for any HTTP or SDK calls used to resolve the window.

        Returns:
            Maximum number of tokens the model's context window supports,
            or None if the provider cannot determine it.
        """
        pass

    @abstractmethod
    async def get_max_output_tokens(self) -> Optional[int]:
        """
        Return the maximum output (response) tokens the current model can generate per turn.

        Implementations should cache per-model results and avoid blocking the
        event loop for any HTTP or SDK calls used to resolve the cap.

        Returns:
            Maximum output tokens per response, or None if the provider does
            not use/expose this value.
        """
        pass

    def get_model_info(self) -> Dict[str, Any]:
        """
        Get information about the current model.

        Returns:
            Dictionary with model information
        """
        return {
            "provider": normalize_provider_name(type(self).__name__),
            "model": self.model,
        }
