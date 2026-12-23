"""Shared base for providers that speak the OpenAI chat-completions format."""

import json
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Collection,
    Dict,
    List,
    Mapping,
    Optional,
)

import httpx

from kerkov.core.tls import shared_tls_context
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import COMMON_EFFORTS, ReasoningEffort
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    ProviderAPIError,
    request_credentials,
)
from kerkov.providers.model_catalog import (
    ModelCatalogError,
    context_window,
    display_endpoint,
    fetch_model_entries,
    fetch_payload,
)
from kerkov.providers.openai_stream import content_to_text, reconstruct_openai_stream
from kerkov.providers.tool_arguments import parse_tool_arguments

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool


MODEL_LIST_TIMEOUT_SECONDS = 10
# Statuses that mean "no usable `/models` here", not "the endpoint is broken".
# 403 is included because a key scoped to inference may not read the catalog.
CATALOG_MISSING_STATUSES = frozenset({403, 404, 405, 501})


def _token_count(value: object) -> Optional[int]:
    """Accept whole, non-negative counts without guessing or rounding."""
    if isinstance(value, str) and value.strip().isdecimal():
        try:
            return int(value)
        except ValueError:
            return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 0 else None


class OpenAICompatibleProvider(BaseLLMProvider):
    """Chat-completions transport, tool calls, replay and error handling.

    Used directly for an endpoint that needs nothing special; subclass it only
    when a vendor's API behaves differently.
    """

    # Names the service in API error messages.
    api_label: ClassVar[str] = "OpenAI-compatible endpoint"
    # What an assistant turn without text sends as `content`.
    empty_assistant_content: ClassVar[Optional[str]] = None
    # Whether `reasoning_content` is replayed on later requests.
    replays_reasoning: bool = False
    # Hosted chat-completions APIs cache an unchanged prompt prefix on their own.
    caches_prompt_prefix = True
    # Canonical identity; None derives it from the class name.
    declared_name: Optional[str] = None
    # The operator's cap on the context window, if one is configured.
    context_tokens: Optional[int] = None
    # Request field that carries the reasoning effort.
    effort_field: ClassVar[str] = "reasoning_effort"
    effort_error_pattern: ClassVar[str] = r"\breasoning_effort\b"
    # Whether the model is known to take `reasoning_effort`.
    accepts_reasoning_effort: bool = False
    # Whether the endpoint is unknown, so `/models` and token usage may be absent.
    unverified_endpoint: bool = False

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: int = 60,
        *,
        provider_name: Optional[str] = None,
        context_tokens: Optional[int] = None,
        caches_prompt_prefix: Optional[bool] = None,
        replays_reasoning: Optional[bool] = None,
        accepts_reasoning_effort: Optional[bool] = None,
        unverified_endpoint: Optional[bool] = None,
    ) -> None:
        super().__init__(api_key=api_key, model=model)
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        overrides = {
            "declared_name": provider_name,
            "context_tokens": context_tokens,
            "caches_prompt_prefix": caches_prompt_prefix,
            "replays_reasoning": replays_reasoning,
            "accepts_reasoning_effort": accepts_reasoning_effort,
            "unverified_endpoint": unverified_endpoint,
        }
        for name, value in overrides.items():
            if value is not None:
                setattr(self, name, value)
        self._reported_windows: Dict[str, int] = {}
        self._reports_prompt_tokens: Optional[bool] = None
        self._accepts_stream_options = True
        self.logger.info(
            f"Initialized {type(self).__name__}: "
            f"model='{model}', base_url='{self.base_url}'"
        )

    @property
    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def get_model_info(self) -> Dict[str, Any]:
        info = super().get_model_info()
        if self.declared_name is not None:
            info["provider"] = self.declared_name
        return info

    @property
    def model_selection_notice(self) -> Optional[str]:
        """What an unverified endpoint does not tell Kerkov, for the operator."""
        if not self.unverified_endpoint:
            return None
        notices = []
        if self._context_limit() is None:
            notices.append(
                "The endpoint does not report this model's context window, so "
                "MAX_CONTEXT_TOKENS applies. Set CUSTOM_CONTEXT_TOKENS to correct it."
            )
        if self._reports_prompt_tokens is False:
            notices.append(
                "The endpoint does not report token usage for the prompt. "
                "Kerkov cannot compact long conversations or show the context "
                "size. Use /clear before the context window fills."
            )
        return " ".join(notices) or None

    async def complete(
        self,
        messages: List[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List["BaseTool"]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        streaming = on_delta is not None
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": self._convert_messages(messages),
            "stream": streaming,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if tools:
            payload["tools"] = [self._convert_tool_schema(tool) for tool in tools]
            payload["tool_choice"] = "auto"
        if streaming and self._accepts_stream_options:
            payload["stream_options"] = {"include_usage": True}
        effort = await self.resolve_reasoning_effort(reasoning_effort)
        if effort is not None:
            payload[self.effort_field] = self._effort_value(effort)
        self._adjust_payload(payload)
        if self.effort_field not in payload:
            self._record_sent_effort(None)

        async with httpx.AsyncClient(
            base_url=self.base_url,
            headers=self._headers,
            timeout=self.timeout_seconds,
            verify=await shared_tls_context(),
        ) as client:
            if streaming:
                data = await self._stream_completion(client, payload, on_delta)
            else:
                response = await client.post("/chat/completions", json=payload)
                if self._drops_refused_effort(response, payload):
                    response = await client.post("/chat/completions", json=payload)
                self._raise_for_status(response)
                data = response.json()

        return self._parse_completion_response(data)

    async def _stream_completion(
        self,
        client: httpx.AsyncClient,
        payload: Dict[str, Any],
        on_delta: Optional[Callable[[str], None]],
    ) -> Dict[str, Any]:
        async with client.stream("POST", "/chat/completions", json=payload) as response:
            if response.status_code >= 400:
                await response.aread()
            if not (
                self._drops_refused_stream_options(response, payload)
                or self._drops_refused_effort(response, payload)
            ):
                self._raise_for_status(response)
                return await reconstruct_openai_stream(
                    response.aiter_lines(),
                    on_delta,
                    secrets=request_credentials(response),
                )
        return await self._stream_completion(client, payload, on_delta)

    def _drops_refused_stream_options(
        self, response: httpx.Response, payload: Dict[str, Any]
    ) -> bool:
        """Remove the usage option from `payload` if an older server refused it."""
        if (
            "stream_options" not in payload
            or response.status_code not in (400, 422)
            or not (
                "stream_options" in response.text or "include_usage" in response.text
            )
        ):
            return False
        self.logger.warning(
            "%s rejects stream_options; streaming without token usage.", self.api_label
        )
        self._accepts_stream_options = False
        self._reports_prompt_tokens = False
        del payload["stream_options"]
        return True

    def _drops_refused_effort(
        self, response: httpx.Response, payload: Dict[str, Any]
    ) -> bool:
        """Remove the effort field from `payload` if the API refused it."""
        if self.effort_field not in payload or response.status_code not in (400, 422):
            return False
        detail = response.text.lower()
        if not re.search(self.effort_error_pattern, detail):
            return False
        self._remember_effort_rejection()
        del payload[self.effort_field]
        return True

    async def _supported_reasoning_efforts(
        self,
    ) -> Optional[Collection[ReasoningEffort]]:
        return COMMON_EFFORTS if self.accepts_reasoning_effort else ()

    def _effort_value(self, effort: ReasoningEffort) -> Any:
        return effort.value

    def validate_connection(self) -> bool:
        """Check the endpoint and key without requiring an inference call."""
        try:
            with self._sync_client(self.timeout_seconds) as client:
                response = client.get("/models")
            if self._lacks_catalog(response.status_code):
                return self.validate_model()
            response.raise_for_status()
        except Exception as exc:
            self.logger.error(
                "%s connection validation failed (%s)",
                self.api_label,
                (
                    exc.response.status_code
                    if isinstance(exc, httpx.HTTPStatusError)
                    else type(exc).__name__
                ),
            )
            return False
        try:
            self._record_windows(response.json().get("data") or [])
        except (AttributeError, TypeError, ValueError):
            self.logger.warning("%s model list is unreadable.", self.api_label)
        return True

    def validate_model(self) -> bool:
        """Prove access to the selected model; this may consume tokens."""
        try:
            self.check_model()
        except ModelCatalogError as exc:
            self.logger.error("%s model check failed: %s", self.api_label, exc)
            return False
        return True

    def check_model(self) -> None:
        """Send one minimal completion, raising `ModelCatalogError` if it fails.

        It never sends engagement history.
        """
        request: Dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 1,
            "stream": False,
        }

        def post() -> httpx.Response:
            with self._sync_client(self.timeout_seconds) as client:
                response = client.post("/chat/completions", json=request)
                if response.status_code == 400:
                    # Some reasoning models refuse `max_tokens` or a cap this low.
                    del request["max_tokens"]
                    response = client.post("/chat/completions", json=request)
                return response

        data = fetch_payload(self.api_label, self.base_url, post, "test request")
        choices = data.get("choices") if isinstance(data, dict) else None
        if not (
            isinstance(choices, list)
            and choices
            and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)
        ):
            raise ModelCatalogError(
                f"{self.api_label} at {display_endpoint(self.base_url)} did not "
                "return a chat completion."
            )
        usage = self._parse_usage(data.get("usage"))
        self._reports_prompt_tokens = bool(usage and usage.prompt_tokens)

    def list_models(self) -> List[str]:
        try:
            models = self.load_catalog()
        except ModelCatalogError as exc:
            if not self._lacks_catalog(exc.status_code):
                raise
            models = []
        if self.unverified_endpoint and self.model and self.model not in models:
            models.insert(0, self.model)
        return models

    def load_catalog(self) -> List[str]:
        """List `/models` ids, raising `ModelCatalogError` if there is no catalog."""
        return self._list_model_ids(
            min(self.timeout_seconds, MODEL_LIST_TIMEOUT_SECONDS)
        )

    def reported_context_tokens(self) -> Optional[int]:
        """The window the catalog gave for the selected model, once loaded."""
        return self._reported_windows.get(self.model)

    @property
    def reported_context_windows(self) -> Dict[str, int]:
        """Every window the catalog gave, by model ID, once loaded."""
        return dict(self._reported_windows)

    def remember_context_windows(self, windows: Mapping[str, int]) -> None:
        """Adopt windows another instance read from this endpoint's catalog."""
        self._reported_windows.update(windows)

    def _list_model_ids(self, timeout: float) -> List[str]:
        """List `/models` ids, raising `ModelCatalogError` if the API fails."""

        def get_models() -> httpx.Response:
            with self._sync_client(timeout) as client:
                return client.get("/models")

        try:
            entries = fetch_model_entries(
                self.api_label, self.base_url, get_models, "data", "id"
            )
        except ModelCatalogError as exc:
            self.logger.error("Failed to list models: %s", exc)
            raise
        self._record_windows(entries)
        return [entry["id"] for entry in entries]

    def _sync_client(self, timeout: float) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url, headers=self._headers, timeout=timeout
        )

    def _lacks_catalog(self, status_code: Optional[int]) -> bool:
        return self.unverified_endpoint and status_code in CATALOG_MISSING_STATUSES

    def _record_windows(self, entries: List[Any]) -> None:
        if not self.unverified_endpoint:
            return
        for entry in entries:
            window = context_window(entry) if isinstance(entry, dict) else None
            if window is not None and isinstance(entry.get("id"), str):
                self._reported_windows[entry["id"]] = window

    def _adjust_payload(self, payload: Dict[str, Any]) -> None:
        """Apply provider-specific request changes before sending."""

    async def get_max_context_tokens(self) -> Optional[int]:
        return self._context_limit()

    def _context_limit(self) -> Optional[int]:
        """The configured cap, lowered to a smaller window the server reports."""
        limits = (self.context_tokens, self.reported_context_tokens())
        return min((limit for limit in limits if limit), default=None)

    async def get_max_output_tokens(self) -> Optional[int]:
        return None

    def _parse_completion_response(self, data: Dict[str, Any]) -> LLMResponse:
        choices = data.get("choices", [])
        choice = choices[0] if choices else {}
        message = choice.get("message", {})
        content = content_to_text(message.get("content"))
        raw_message = self._assistant_message_for_replay(message, content)
        tool_calls = self._parse_tool_calls(raw_message.get("tool_calls", []))

        # The sanitized message is the replay record: later turns send its tool
        # calls back so their results can be paired by id.
        raw_response = {"output": [raw_message]} if raw_message else data
        return LLMResponse(
            content=content,
            model=data.get("model") or self.model,
            usage=self._parse_usage(data.get("usage")),
            tool_calls=tool_calls or None,
            raw_response=raw_response,
            output_limit_reached=choice.get("finish_reason") == "length",
        )

    def _parse_usage(self, usage_data: object) -> Optional[TokenUsage]:
        """Keep usable counters even if the endpoint omits or mangles the rest."""
        if not isinstance(usage_data, dict):
            return None
        prompt = _token_count(usage_data.get("prompt_tokens"))
        completion = _token_count(usage_data.get("completion_tokens"))
        total = _token_count(usage_data.get("total_tokens"))
        if prompt is None and completion is None and total is None:
            return None
        # A malformed component must not turn a partial sum into a billable total.
        if total is None and (
            (prompt is None and usage_data.get("prompt_tokens") is not None)
            or (completion is None and usage_data.get("completion_tokens") is not None)
        ):
            return None
        details = usage_data.get("prompt_tokens_details")
        cache_read = _token_count(self._cache_read_tokens(usage_data))
        cache_write = (
            _token_count(details.get("cache_write_tokens"))
            if isinstance(details, dict)
            else None
        )
        return TokenUsage(
            prompt_tokens=prompt or 0,
            completion_tokens=completion or 0,
            total_tokens=total or (prompt or 0) + (completion or 0),
            cache_read_tokens=cache_read or 0,
            cache_creation_tokens=cache_write or 0,
            cache_reported=cache_read is not None,
        )

    def _cache_read_tokens(self, usage_data: Dict[str, Any]) -> Any:
        """Cached prompt tokens, or None when the server does not report them."""
        details = usage_data.get("prompt_tokens_details")
        return details.get("cached_tokens") if isinstance(details, dict) else None

    def _convert_messages(self, messages: List[Message]) -> List[Dict[str, Any]]:
        converted: List[Dict[str, Any]] = []
        for msg in messages:
            converted.extend(self._convert_message(msg))
        return converted

    def _convert_message(self, msg: Message) -> List[Dict[str, Any]]:
        if msg.role == "assistant" and msg.raw_blocks:
            raw_messages = self._raw_blocks_to_messages(msg)
            if raw_messages:
                return raw_messages
        if msg.role == "tool":
            if msg.call_id:
                return [
                    {
                        "role": "tool",
                        "content": msg.content,
                        "tool_call_id": msg.call_id,
                    }
                ]
            return [{"role": "user", "content": f"Tool result:\n{msg.content}"}]
        return [{"role": msg.role, "content": msg.content}]

    def _raw_blocks_to_messages(self, msg: Message) -> List[Dict[str, Any]]:
        if not isinstance(msg.raw_blocks, list):
            return []

        converted: List[Dict[str, Any]] = []
        text_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        for block in msg.raw_blocks:
            if hasattr(block, "model_dump"):
                block = block.model_dump()
            if not isinstance(block, dict):
                continue

            # A Responses turn splits its text and calls into sibling items;
            # they must rejoin as one chat turn or the text is sent twice.
            if block.get("type") == "message" and block.get("role") == "assistant":
                text = content_to_text(block.get("content"))
                if text:
                    text_parts.append(text)
                continue

            if block.get("role") == "assistant":
                converted.append(self._sanitize_assistant_message(block))
                continue

            if block.get("type") in ("text", "output_text") and block.get("text"):
                text_parts.append(str(block["text"]))
                continue

            converted_tool_call = self._cross_provider_block_to_tool_call(block)
            if converted_tool_call:
                tool_calls.append(converted_tool_call)

        if tool_calls:
            converted.append(
                {
                    "role": "assistant",
                    "content": "\n".join(text_parts)
                    or msg.content
                    or self.empty_assistant_content,
                    "tool_calls": tool_calls,
                }
            )
        elif text_parts:
            converted.append({"role": "assistant", "content": "\n".join(text_parts)})
        return converted

    def _sanitize_assistant_message(self, message: Dict[str, Any]) -> Dict[str, Any]:
        content = content_to_text(message.get("content"))
        sanitized: Dict[str, Any] = {
            "role": "assistant",
            "content": content or self.empty_assistant_content,
        }
        reasoning = message.get("reasoning_content")
        if self.replays_reasoning and isinstance(reasoning, str):
            sanitized["reasoning_content"] = reasoning
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list) and tool_calls:
            sanitized["tool_calls"] = [
                self._sanitize_tool_call(raw_call)
                for raw_call in tool_calls
                if isinstance(raw_call, dict)
            ]
        return sanitized

    def _assistant_message_for_replay(
        self, message: Dict[str, Any], content: str
    ) -> Dict[str, Any]:
        if not message:
            return {}
        return self._sanitize_assistant_message(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": message.get("tool_calls", []),
                "reasoning_content": message.get("reasoning_content"),
            }
        )

    def _sanitize_tool_call(self, raw_call: Dict[str, Any]) -> Dict[str, Any]:
        function = raw_call.get("function", {})
        if not isinstance(function, dict):
            function = {}
        return {
            "id": raw_call.get("id") or self._fallback_call_id(raw_call),
            "type": "function",
            "function": {
                "name": function.get("name") or "",
                "arguments": self._arguments_to_json(function.get("arguments")),
            },
        }

    def _cross_provider_block_to_tool_call(
        self, block: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        if block.get("type") not in ("function_call", "tool_use"):
            return None
        name = block.get("name")
        if not name:
            return None
        arguments = (
            block.get("arguments")
            if "arguments" in block
            else block.get("args", block.get("input", {}))
        )
        return {
            "id": block.get("call_id")
            or block.get("id")
            or self._fallback_call_id(block),
            "type": "function",
            "function": {
                "name": name,
                "arguments": self._arguments_to_json(arguments),
            },
        }

    def _convert_tool_schema(self, tool: "BaseTool") -> Dict[str, Any]:
        schema = tool.get_generic_schema()
        return {
            "type": "function",
            "function": {
                "name": schema.name,
                "description": schema.description,
                "parameters": schema.parameters,
            },
        }

    def _parse_tool_calls(self, raw_calls: List[Dict[str, Any]]) -> List[ToolCall]:
        parsed: List[ToolCall] = []
        for raw_call in raw_calls:
            function = raw_call.get("function", {})
            name = function.get("name")
            if not name:
                continue
            arguments = parse_tool_arguments(function.get("arguments"))
            parsed.append(
                ToolCall(
                    tool_name=name,
                    parameters=arguments.parameters,
                    argument_error=arguments.error,
                    call_id=raw_call.get("id"),
                )
            )
        return parsed

    @classmethod
    def _raise_for_status(cls, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        detail = response.text
        try:
            payload = response.json()
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error", {})
            detail = error.get("message", error) if isinstance(error, dict) else error
        raise ProviderAPIError(
            f"{cls.api_label} API error {response.status_code}: {detail}",
            status_code=response.status_code,
            secrets=request_credentials(response),
        )

    @staticmethod
    def _arguments_to_json(arguments: Any) -> str:
        if isinstance(arguments, str):
            return arguments
        # Only absent arguments mean `{}`. A falsy non-object such as `[]` must
        # stay visible so the tool-call parser reports it instead of running
        # the tool on its defaults.
        return json.dumps({} if arguments is None else arguments)

    @staticmethod
    def _fallback_call_id(raw_call: Dict[str, Any]) -> str:
        function = raw_call.get("function", {})
        name = (
            function.get("name") if isinstance(function, dict) else raw_call.get("name")
        )
        payload = json.dumps(raw_call, sort_keys=True, default=str)
        return f"call_{abs(hash(payload))}_{name or 'tool'}"
