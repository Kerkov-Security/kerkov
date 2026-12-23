import json
import uuid
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Tuple,
)

import httpx

from kerkov.core.config_manager import DEFAULT_OLLAMA_NUM_CTX
from kerkov.core.tls import shared_tls_context
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import COMMON_EFFORTS, ReasoningEffort
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    ContextOverflowError,
    IncompleteStreamError,
    ProviderAPIError,
    current_completion_purpose,
    request_credentials,
)
from kerkov.providers.model_catalog import ModelCatalogError, fetch_model_ids
from kerkov.providers.replay import replay_tool_calls
from kerkov.providers.tool_arguments import parse_tool_arguments

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool


def _thinking_values(metadata: Dict[str, Any]) -> Tuple[Any, ...]:
    """What `think` may be set to: level names, booleans, or nothing.

    Older servers report only that a model can think. Of those models, gpt-oss
    takes levels and the rest take a boolean.
    """
    thinking = metadata.get("thinking")
    if isinstance(thinking, dict) and isinstance(thinking.get("values"), list):
        return tuple(thinking["values"])
    if "thinking" not in (metadata.get("capabilities") or []):
        return ()
    details = metadata.get("details")
    family = details.get("family") if isinstance(details, dict) else None
    if family in ("gptoss", "gpt-oss"):
        return tuple(level.value for level in COMMON_EFFORTS)
    return (True, False)


class OllamaProvider(BaseLLMProvider):
    """Ollama LLM provider."""

    def __init__(
        self,
        base_url: str,
        model: str,
        timeout_seconds: int = 60,
        num_ctx: int = DEFAULT_OLLAMA_NUM_CTX,
    ):
        """
        Initialize the Ollama provider.

        Args:
            base_url: Base URL for the Ollama server
            model: Model name (e.g., llama3)
            timeout_seconds: Request timeout in seconds
            num_ctx: Context window to request, capped at the model's own
        """
        super().__init__(api_key="", model=model)
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.num_ctx = num_ctx
        self._context_window_cache: Dict[str, Optional[int]] = {}
        self._thinking_cache: Dict[str, Tuple[Any, ...]] = {}
        self.logger.info(
            f"Initialized OllamaProvider: model='{model}', "
            f"base_url='{self.base_url}', timeout={timeout_seconds}s, "
            f"num_ctx={num_ctx}"
        )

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
        Generate a completion from Ollama.

        Args:
            messages: List of conversation messages
            temperature: Sampling temperature. When None, the model's own
                default sampling is used.
            max_tokens: Maximum tokens to generate
            tools: Optional list of tools (not used by Ollama generate API)

        Returns:
            LLMResponse object with the completion
        """
        self.logger.info(
            f"complete() called: model={self.model}, "
            f"messages={len(messages)}, temp={temperature}, "
            f"max_tokens={max_tokens}, tools={len(tools) if tools else 0}"
        )

        ollama_messages = self._convert_messages_to_chat(messages)

        options: Dict[str, Any] = {"num_ctx": await self.get_max_context_tokens()}
        if temperature is not None:
            options["temperature"] = temperature
        if max_tokens is not None:
            options["num_predict"] = max_tokens

        streaming = on_delta is not None
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": ollama_messages,
            "stream": streaming,
            # Ollama otherwise fits an oversized prompt by silently dropping its
            # start, which is where the tool definitions are.
            "truncate": False,
            "options": options,
        }
        if current_completion_purpose() == "compaction":
            # Reasoning shares num_predict with the summary text.
            payload["think"] = False
        else:
            effort = await self.resolve_reasoning_effort(reasoning_effort)
            if effort is not None:
                payload["think"] = self._think_value(effort)

        if tools:
            payload["tools"] = [
                self._convert_to_ollama_tool_schema(tool) for tool in tools
            ]

        async with httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_seconds,
            verify=await shared_tls_context(),
        ) as client:
            data = await self._request_chat(client, payload, on_delta)

        message = data.get("message", {}) if isinstance(data, dict) else {}
        content = (message.get("content") or "") if isinstance(message, dict) else ""

        usage = None
        if isinstance(data, dict) and (
            data.get("prompt_eval_count") is not None
            or data.get("eval_count") is not None
        ):
            prompt_tokens = int(data.get("prompt_eval_count", 0) or 0)
            completion_tokens = int(data.get("eval_count", 0) or 0)
            usage = TokenUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            )

        tool_calls = None
        if isinstance(message, dict) and message.get("tool_calls"):
            tool_calls = []
            for tool_call in message.get("tool_calls", []):
                function_call = tool_call.get("function", {})
                name = function_call.get("name")
                if not name:
                    continue
                # Ollama usually omits IDs. Persist the same local ID that the
                # engine puts on tool results so another provider can pair them.
                tool_call["id"] = tool_call.get("id") or f"call_{uuid.uuid4().hex}"
                arguments = parse_tool_arguments(function_call.get("arguments"))
                tool_calls.append(
                    ToolCall(
                        tool_name=name,
                        parameters=arguments.parameters,
                        argument_error=arguments.error,
                        call_id=tool_call.get("id"),
                    )
                )

        if not content and not tool_calls:
            self.logger.warning(
                "Ollama returned empty response (no content or tool calls)"
            )

        self.logger.info(
            f"complete() response: tool_calls={len(tool_calls) if tool_calls else 0}, "
            f"content_length={len(content)}, usage={usage}"
        )

        return LLMResponse(
            content=content,
            model=self.model,
            usage=usage,
            tool_calls=tool_calls,
            output_limit_reached=data.get("done_reason") == "length",
            raw_response=(
                {**data, "output": [{"role": "assistant", **message}]}
                if message
                else data
            ),
        )

    async def _request_chat(
        self,
        client: httpx.AsyncClient,
        payload: Dict[str, Any],
        on_delta: Optional[Callable[[str], None]],
    ) -> Dict[str, Any]:
        """Send the request, once more without `think` if the model refuses it."""
        if not payload["stream"]:
            response = await client.post("/api/chat", json=payload)
            if self._drops_refused_think(response, payload):
                response = await client.post("/api/chat", json=payload)
            if response.status_code >= 400:
                self._raise_ollama_error(response)
            data: Dict[str, Any] = response.json()
            return data
        async with client.stream("POST", "/api/chat", json=payload) as response:
            if response.status_code < 400:
                return await self._reconstruct_chat_stream(
                    response.aiter_lines(),
                    on_delta,
                    secrets=request_credentials(response),
                )
            await response.aread()
            if not self._drops_refused_think(response, payload):
                self._raise_ollama_error(response)
        return await self._request_chat(client, payload, on_delta)

    def _drops_refused_think(
        self, response: httpx.Response, payload: Dict[str, Any]
    ) -> bool:
        if (
            "think" not in payload
            or response.status_code != 400
            or "think" not in response.text.lower()
        ):
            return False
        # Compaction forces false even on models that only accept named levels.
        if current_completion_purpose() != "compaction":
            self._remember_effort_rejection()
        del payload["think"]
        return True

    async def _supported_reasoning_efforts(self) -> Tuple[ReasoningEffort, ...]:
        # Loads the metadata if this is the model's first use.
        await self.get_max_context_tokens()
        values = self._thinking_cache.get(self.model, ())
        levels = tuple(level for level in ReasoningEffort if level.value in values)
        if levels:
            return levels
        return tuple(ReasoningEffort) if True in values else ()

    def _think_value(self, effort: ReasoningEffort) -> Any:
        """The level name, or on/off for a model without levels: `low` is off."""
        values = self._thinking_cache.get(self.model, ())
        if effort.value in values:
            return effort.value
        return effort is not ReasoningEffort.LOW or False not in values

    def describe_reasoning_effort(self, resolved: ReasoningEffort) -> str:
        value = self._think_value(resolved)
        if isinstance(value, bool):
            return "thinking on" if value else "thinking off"
        return resolved.value

    def _raise_ollama_error(self, response: httpx.Response) -> None:
        detail = response.text
        try:
            detail_json = response.json()
            detail = detail_json.get("error", detail)
        except Exception:
            pass

        if response.status_code == 404 and "model" in detail.lower():
            self.logger.error(f"Model '{self.model}' not found on Ollama server")
            raise ProviderAPIError(
                f"Ollama model '{self.model}' not found. Run: ollama pull {self.model}",
                status_code=404,
                quotes_provider=False,
            )

        error = ProviderAPIError(
            f"Ollama API error {response.status_code} at {response.request.url}: "
            f"{detail}",
            status_code=response.status_code,
            secrets=request_credentials(response),
        )
        self.logger.error("%s", error)
        self._raise_if_overflow(detail)
        raise error

    def _raise_if_overflow(self, detail: Any) -> None:
        text = str(detail).lower()
        # Ollama's own errors say "length"; those it passes on from llama.cpp
        # say "size".
        if "context length" not in text and "context size" not in text:
            return
        raise ContextOverflowError(
            "The conversation does not fit the "
            f"{self._effective_num_ctx():,}-token context Kerkov requested from "
            "Ollama. Raise OLLAMA_NUM_CTX, choose a model with a larger context "
            "window, or start a new conversation with /clear."
        )

    async def _reconstruct_chat_stream(
        self,
        lines: Any,
        on_delta: Optional[Callable[[str], None]],
        secrets: Iterable[str] = (),
    ) -> Dict[str, Any]:
        """Fold Ollama's NDJSON chat stream into a single aggregated response."""
        content_parts: List[str] = []
        tool_calls: List[Dict[str, Any]] = []
        final: Dict[str, Any] = {}
        async for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
            except json.JSONDecodeError:
                continue
            # Ollama reports mid-stream failures as a 200 NDJSON object carrying
            # `error` and no `message`/`done`; skipping it would return the
            # truncated content so far as a successful answer.
            if chunk.get("error"):
                error = ProviderAPIError(
                    f"Ollama streaming error: {chunk['error']}", secrets=secrets
                )
                self.logger.error("%s", error)
                self._raise_if_overflow(chunk["error"])
                raise error
            message = chunk.get("message") or {}
            fragment = message.get("content") or ""
            if fragment:
                content_parts.append(fragment)
                if on_delta is not None:
                    on_delta(fragment)
            if message.get("tool_calls"):
                tool_calls.extend(message["tool_calls"])
            if chunk.get("done"):
                final = chunk

        # A connection closed cleanly mid-answer ends the iterator like a finished
        # stream; only the `done` object marks the text as the whole response.
        if not final:
            raise IncompleteStreamError(
                "Ollama stream ended before the response completed"
            )
        data = dict(final)
        aggregated: Dict[str, Any] = {
            "role": "assistant",
            "content": "".join(content_parts),
        }
        if tool_calls:
            aggregated["tool_calls"] = tool_calls
        data["message"] = aggregated
        return data

    async def get_max_output_tokens(self) -> Optional[int]:
        return None

    async def get_max_context_tokens(self) -> int:
        """The window each request asks for, not the most the model supports."""
        if self.model not in self._context_window_cache:
            self._context_window_cache[self.model] = await self._fetch_model_window()
        return self._effective_num_ctx()

    def _effective_num_ctx(self) -> int:
        return min(
            self.num_ctx, self._context_window_cache.get(self.model) or self.num_ctx
        )

    async def _fetch_model_window(self) -> Optional[int]:
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                verify=await shared_tls_context(),
            ) as client:
                response = await client.post("/api/show", json={"name": self.model})
                response.raise_for_status()
                data = response.json()

            self._thinking_cache[self.model] = _thinking_values(data)
            model_info = data.get("model_info", {})
            for key, value in model_info.items():
                if "context_length" in key:
                    return int(value)
        except Exception as e:
            self.logger.warning(f"Failed to retrieve model context window: {e}")
        return None

    def validate_connection(self) -> bool:
        """Check server reachability without requiring the default chat model."""
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
            ) as client:
                response = client.get("/api/tags")
                response.raise_for_status()
            return True
        except Exception as exc:
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else type(exc).__name__
            )
            self.logger.error("Ollama connection validation failed (%s)", status)
            return False

    def validate_model(self) -> bool:
        """Validate chat support for the selected model, not just server access."""
        self.logger.info(f"Validating connection to Ollama at {self.base_url}")
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
            ) as client:
                response = client.post("/api/show", json={"name": self.model})
                response.raise_for_status()
                metadata = response.json()
                if not isinstance(metadata, dict) or metadata.get("error"):
                    return False
                if "capabilities" in metadata:
                    capabilities = metadata["capabilities"]
                    # /api/tags includes embedding models. Ollama's chat
                    # endpoint requires the completion capability.
                    return (
                        isinstance(capabilities, list)
                        and all(isinstance(value, str) for value in capabilities)
                        and "completion" in capabilities
                    )
                # Older Ollama releases omit capability metadata. Confirm chat
                # with a bounded probe that never includes engagement history.
                response = client.post(
                    "/api/chat",
                    json={
                        "model": self.model,
                        "messages": [{"role": "user", "content": "Hi"}],
                        "stream": False,
                        "options": {"num_predict": 1},
                    },
                )
                response.raise_for_status()
                result = response.json()
                return (
                    isinstance(result, dict)
                    and not result.get("error")
                    and result.get("done") is True
                    and isinstance(result.get("message"), dict)
                    and result["message"].get("role") == "assistant"
                )
        except Exception as exc:
            self.logger.error(
                "Ollama connection validation failed (%s)", type(exc).__name__
            )
            return False

    def list_models(self) -> List[str]:
        """List Ollama models, raising `ModelCatalogError` if the server fails."""
        self.logger.info("Listing available Ollama models")
        try:
            models = fetch_model_ids(
                "Ollama", self.base_url, self._get_tags, "models", "name"
            )
        except ModelCatalogError as exc:
            self.logger.error("Failed to list models: %s", exc)
            raise
        self.logger.info(f"Found {len(models)} models")
        return models

    def _get_tags(self) -> httpx.Response:
        with httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout_seconds,
        ) as client:
            return client.get("/api/tags")

    def _convert_messages_to_chat(
        self, messages: List[Message]
    ) -> List[Dict[str, Any]]:
        """
        Convert standard messages to Ollama chat format.

        Args:
            messages: List of standard Message objects

        Returns:
            List of Ollama-formatted message dictionaries
        """
        chat_messages: List[Dict[str, Any]] = []
        call_id_to_name: Dict[str, str] = {}
        for msg in messages:
            if msg.role == "system":
                chat_messages.append({"role": "system", "content": msg.content})
            elif msg.role == "user":
                chat_messages.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                assistant: Dict[str, Any] = {
                    "role": "assistant",
                    "content": msg.content,
                }
                calls = replay_tool_calls(msg.raw_blocks)
                if calls:
                    assistant["tool_calls"] = [
                        {
                            "function": {
                                "name": call.name,
                                "arguments": call.arguments_dict(),
                            }
                        }
                        for call in calls
                    ]
                    call_id_to_name.update({call.call_id: call.name for call in calls})
                chat_messages.append(assistant)
            elif msg.role == "tool":
                result = {"role": "tool", "content": msg.content}
                name = call_id_to_name.get(msg.call_id or "")
                if name:
                    result["tool_name"] = name
                chat_messages.append(result)

        return chat_messages

    def _convert_to_ollama_tool_schema(self, tool: "BaseTool") -> Dict[str, Any]:
        schema = tool.get_generic_schema()
        return {
            "type": "function",
            "function": {
                "name": schema.name,
                "description": schema.description,
                "parameters": schema.parameters,
            },
        }
