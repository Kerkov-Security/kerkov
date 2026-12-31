import asyncio
import base64
import binascii
import re
import uuid
import warnings
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from google import genai
from google.genai import errors, types

from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import COMMON_EFFORTS, ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider, IncompleteStreamError
from kerkov.providers.replay import replay_tool_calls
from kerkov.providers.workers import ProviderWorkersBusy, run_provider_worker
from kerkov.tools.schema import transform_schema

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool


def _const_as_enum(node: Dict[str, Any]) -> Dict[str, Any]:
    """Gemini's JSON Schema subset lists `enum` but not `const`."""
    if "const" not in node or "enum" in node:
        return node
    rewritten = {key: value for key, value in node.items() if key != "const"}
    rewritten["enum"] = [node["const"]]
    return rewritten


# Gemini 3 rejects a replayed step whose first function call lacks the opaque
# signature returned with it. Stored base64 so transcripts stay JSON.
_SIGNATURE_KEY = "thought_signature"


def _call_signatures(raw_blocks: Any) -> Dict[str, bytes]:
    """Signatures this provider saved on its own function_call blocks, by call id."""
    signatures: Dict[str, bytes] = {}
    if not isinstance(raw_blocks, list):
        return signatures
    for block in raw_blocks:
        if not isinstance(block, dict) or block.get("type") != "function_call":
            continue
        encoded = block.get(_SIGNATURE_KEY)
        call_id = block.get("id")
        if not isinstance(encoded, str) or not isinstance(call_id, str):
            continue
        try:
            signatures[call_id] = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            continue
    return signatures


# Gemini 2.5 takes a cap on thinking tokens instead of a level.
_THINKING_BUDGETS = {
    ReasoningEffort.LOW: 1024,
    ReasoningEffort.MEDIUM: 8192,
    ReasoningEffort.HIGH: 24576,
}
_XHIGH_FAMILIES = ("helium", "neon", "hydrogen")


def _gemini_version(model: str) -> Optional[Tuple[int, int]]:
    """The generation in a model name; None for aliases such as `flash-latest`."""
    match = re.match(r"gemini-(\d+)(?:\.(\d+))?(?:-|$)", model.removeprefix("models/"))
    return (int(match[1]), int(match[2] or 0)) if match else None


def _model_efforts(model: str) -> Tuple[ReasoningEffort, ...]:
    """Levels from Gemini's thinking guide; the Models API does not list them."""
    name = model.removeprefix("models/")
    version = _gemini_version(model)
    if not name.startswith("gemini-") or (version is not None and version < (2, 5)):
        return ()
    if name.startswith("gemini-3-pro"):
        return (ReasoningEffort.LOW, ReasoningEffort.HIGH)
    if any(family in name for family in _XHIGH_FAMILIES):
        return (*COMMON_EFFORTS, ReasoningEffort.XHIGH)
    return COMMON_EFFORTS


class GeminiProvider(BaseLLMProvider):
    """Google Gemini LLM provider."""

    def __init__(self, api_key: str, model: str):
        """
        Initialize the Gemini provider.

        Args:
            api_key: Google API key
            model: Model name (default: gemini-pro)
        """
        super().__init__(api_key, model)
        # The google-genai Client holds its key per instance, so a detached
        # setup candidate cannot change another provider's authentication.
        self.client = genai.Client(api_key=api_key)
        self._context_window_cache: Dict[str, Optional[int]] = {}
        self._max_output_cache: Dict[str, Optional[int]] = {}
        self._thinks_cache: Dict[str, Optional[bool]] = {}
        self.logger.info(f"Initialized GeminiProvider with model '{model}'")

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
        Generate a completion from Gemini.

        Args:
            messages: List of conversation messages
            temperature: Sampling temperature (0.0 to 2.0 for Gemini). When
                None, Gemini's own default is used.
            max_tokens: Maximum tokens to generate
            tools: Optional list of tools the model can use

        Returns:
            LLMResponse object with the completion
        """
        self.logger.info(
            f"complete() called: model={self.model}, "
            f"messages={len(messages)}, temp={temperature}, "
            f"max_tokens={max_tokens}, tools={len(tools) if tools else 0}"
        )

        gemini_messages = self._convert_messages(messages)

        config_kwargs: Dict[str, Any] = {"max_output_tokens": max_tokens}
        if temperature is not None:
            config_kwargs["temperature"] = temperature
        if tools:
            tool_declarations = [
                self._convert_to_gemini_tool_schema(tool) for tool in tools
            ]
            config_kwargs["tools"] = [
                types.Tool(function_declarations=tool_declarations)
            ]
        effort = await self.resolve_reasoning_effort(reasoning_effort)
        if effort is not None:
            config_kwargs["thinking_config"] = self._thinking_config(effort)

        emitted_text = False

        def forward_delta(text: str) -> None:
            nonlocal emitted_text
            if on_delta is not None:
                emitted_text = True
                on_delta(text)

        while True:
            try:
                parts, usage, output_limit_reached = await self._generate(
                    gemini_messages,
                    types.GenerateContentConfig(**config_kwargs),
                    forward_delta if on_delta is not None else None,
                )
                break
            except errors.ClientError as exc:
                if emitted_text or not self._drops_refused_thinking(exc, config_kwargs):
                    raise

        tool_calls: Optional[List[ToolCall]] = None
        content = ""
        raw_blocks: List[Dict[str, Any]] = []
        for part in parts:
            function_call = getattr(part, "function_call", None)
            if function_call and function_call.name:
                if tool_calls is None:
                    tool_calls = []
                # The new SDK returns call args as a native, JSON-safe dict.
                args = dict(function_call.args) if function_call.args else {}
                # Gemini doesn't return tool-call ids, but the engine needs
                # one to pair the result back to the call on the next turn.
                call_id = f"call_{uuid.uuid4().hex[:8]}"
                tool_calls.append(
                    ToolCall(
                        tool_name=function_call.name,
                        parameters=args,
                        call_id=call_id,
                    )
                )
                block: Dict[str, Any] = {
                    "type": "function_call",
                    "id": call_id,
                    "name": function_call.name,
                    "args": args,
                }
                signature = getattr(part, "thought_signature", None)
                if signature:
                    block[_SIGNATURE_KEY] = base64.b64encode(signature).decode("ascii")
                raw_blocks.append(block)
            elif getattr(part, "text", ""):
                content += part.text
                raw_blocks.append({"type": "text", "text": part.text})

        if not content and not tool_calls:
            self.logger.warning(
                "Gemini returned empty response (no content or tool calls)"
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
            # JSON-safe assistant blocks so the engine can persist them and
            # replay function_call/function_response parts on the next turn.
            raw_response={"output": raw_blocks} if raw_blocks else None,
            output_limit_reached=output_limit_reached,
        )

    async def _supported_reasoning_efforts(self) -> Tuple[ReasoningEffort, ...]:
        if self.model not in self._thinks_cache:
            await self._populate_model_token_caches()
        if self._thinks_cache.get(self.model) is False:
            return ()
        return _model_efforts(self.model)

    def _drops_refused_thinking(
        self, error: errors.ClientError, config: Dict[str, Any]
    ) -> bool:
        """Remove the thinking setting from `config` if the API refused it."""
        if (
            "thinking_config" not in config
            or error.code != 400
            or "thinking" not in str(error).lower()
        ):
            return False
        self._remember_effort_rejection()
        del config["thinking_config"]
        return True

    def _uses_thinking_budget(self) -> bool:
        return _gemini_version(self.model) == (2, 5)

    def _thinking_config(self, effort: ReasoningEffort) -> types.ThinkingConfig:
        if self._uses_thinking_budget():
            return types.ThinkingConfig(thinking_budget=_THINKING_BUDGETS[effort])
        with warnings.catch_warnings():
            # The SDK passes on levels newer than its own enum, with a warning.
            warnings.simplefilter("ignore", UserWarning)
            return types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(effort.value.upper())
            )

    def describe_reasoning_effort(self, resolved: ReasoningEffort) -> str:
        if self._uses_thinking_budget():
            return f"up to {_THINKING_BUDGETS[resolved]:,} thinking tokens"
        return super().describe_reasoning_effort(resolved)

    async def _generate(
        self,
        gemini_messages: List[Any],
        generation_config: Any,
        on_delta: Optional[Callable[[str], None]],
    ) -> Tuple[List[Any], Optional[TokenUsage], bool]:
        """Run one Gemini call, streaming text deltas when a callback is given.

        Returns the flat list of response parts (text and function_call), the
        final usage and whether the output limit cut the reply off, so the
        caller's single parse path serves both modes.
        """
        parts: List[Any] = []
        usage: Optional[TokenUsage] = None
        finish_reason = None
        try:
            if on_delta is not None:
                stream = await self.client.aio.models.generate_content_stream(
                    model=self.model,
                    contents=gemini_messages,
                    config=generation_config,
                )
                blocked = False
                async for chunk in stream:
                    usage = self._usage_from(chunk) or usage
                    finish_reason = self._finish_reason(chunk) or finish_reason
                    feedback = getattr(chunk, "prompt_feedback", None)
                    block_reason = getattr(feedback, "block_reason", None)
                    if block_reason and block_reason != "BLOCKED_REASON_UNSPECIFIED":
                        blocked = True
                    for part in self._parts_of(chunk):
                        parts.append(part)
                        text = getattr(part, "text", "")
                        if text:
                            on_delta(text)
                # Blocked prompts return feedback instead of a candidate.
                if not finish_reason and (parts or not blocked):
                    raise IncompleteStreamError(
                        "Gemini stream ended before the response completed"
                    )
            else:
                response = await self.client.aio.models.generate_content(
                    model=self.model,
                    contents=gemini_messages,
                    config=generation_config,
                )
                usage = self._usage_from(response)
                finish_reason = self._finish_reason(response)
                parts = list(self._parts_of(response))
        except asyncio.CancelledError:
            self.logger.info("Gemini request cancelled by user")
            raise
        except Exception as e:
            self.logger.error(f"Gemini API call failed: {e}")
            raise
        # Older SDKs lack the CONTINUATION enum. Newer ones clear it when
        # they automatically resume a generation across requests.
        cut_off = finish_reason in (types.FinishReason.MAX_TOKENS, "CONTINUATION")
        return parts, usage, cut_off

    @staticmethod
    def _finish_reason(response: Any) -> Optional[types.FinishReason]:
        if not response.candidates:
            return None
        reason: Optional[types.FinishReason] = getattr(
            response.candidates[0], "finish_reason", None
        )
        if reason == types.FinishReason.FINISH_REASON_UNSPECIFIED:
            return None
        return reason

    @staticmethod
    def _usage_from(response: Any) -> Optional[TokenUsage]:
        meta = getattr(response, "usage_metadata", None)
        if not meta or all(
            getattr(meta, field, None) is None
            for field in (
                "prompt_token_count",
                "candidates_token_count",
                "thoughts_token_count",
                "total_token_count",
            )
        ):
            return None
        prompt = meta.prompt_token_count or 0
        candidates = meta.candidates_token_count or 0
        total = meta.total_token_count or 0
        thoughts = getattr(meta, "thoughts_token_count", None)
        if thoughts is None:
            # Without a thoughts count, Gemini still bills total as
            # prompt + thoughts + candidates; everything generated is output.
            completion_tokens = max(candidates, total - prompt)
        else:
            completion_tokens = candidates + thoughts
        return TokenUsage(
            prompt_tokens=prompt,
            completion_tokens=completion_tokens,
            total_tokens=total,
            cache_read_tokens=getattr(meta, "cached_content_token_count", 0) or 0,
            # Gemini omits the cached count when nothing was read from cache.
            cache_reported=True,
        )

    @staticmethod
    def _parts_of(response: Any) -> List[Any]:
        if not response.candidates:
            return []
        content = response.candidates[0].content
        if content and content.parts:
            return list(content.parts)
        return []

    async def get_max_context_tokens(self) -> Optional[int]:
        if self.model in self._context_window_cache:
            return self._context_window_cache[self.model]
        await self._populate_model_token_caches()
        return self._context_window_cache.get(self.model)

    async def get_max_output_tokens(self) -> Optional[int]:
        if self.model in self._max_output_cache:
            return self._max_output_cache[self.model]
        await self._populate_model_token_caches()
        return self._max_output_cache.get(self.model)

    async def _populate_model_token_caches(self) -> None:
        """Fetch model metadata once and cache both context and output limits."""
        window: Optional[int] = None
        max_output: Optional[int] = None
        thinks: Optional[bool] = None
        try:
            model_name = f"models/{self.model.removeprefix('models/')}"
            # The blocking lookup runs in the bounded provider worker pool so a
            # canceled request cannot leak a thread or exceed capacity.
            model_info = await run_provider_worker(
                self.client.models.get, model=model_name
            )
            window = getattr(model_info, "input_token_limit", None)
            max_output = getattr(model_info, "output_token_limit", None)
            thinks = getattr(model_info, "thinking", None)
        except ProviderWorkersBusy:
            # A capacity limit is temporary, not unknown model metadata. Let
            # selection fail safely without caching fallback context limits.
            raise
        except Exception as e:
            self.logger.warning(f"Failed to retrieve model token limits: {e}")
        self._context_window_cache[self.model] = window
        self._max_output_cache[self.model] = max_output
        self._thinks_cache[self.model] = thinks

    def validate_connection(self) -> bool:
        """
        Validate the Gemini API connection and credentials.

        Returns:
            True if connection is valid, False otherwise
        """
        self.logger.info(f"Validating connection to Gemini (model={self.model})")
        try:
            list(self.client.models.list())
            self.logger.info("Connection validated successfully")
            return True
        except Exception as e:
            self.logger.error(f"Connection validation failed: {e}")
            return False

    def list_models(self) -> List[str]:
        """
        List Gemini models supporting the generateContent chat endpoint.

        Returns:
            List of model names
        """
        self.logger.info("Listing available Gemini models")
        models = []
        for model in self.client.models.list():
            model_name = getattr(model, "name", None)
            actions = getattr(model, "supported_actions", None) or []
            # The catalog also contains embeddings and legacy generation APIs
            # that cannot serve this provider's generate_content calls.
            if model_name and "generateContent" in actions:
                models.append(model_name)
        self.logger.info(f"Found {len(models)} models")
        return models

    def _convert_messages(self, messages: List[Message]) -> List[Any]:
        """
        Convert standard messages to Gemini format.

        Gemini uses 'user' and 'model' roles, not 'assistant'. System messages
        are folded into the next user turn. Assistant tool calls and their
        results are rebuilt as function_call / function_response parts so the
        model sees its own prior actions. Without this, tool turns collapse into
        empty 'model' turns and the model re-issues the same call forever.

        Returns a list of Gemini Content objects for generate_content.
        """
        gemini_messages: List[Any] = []
        system_content = ""
        call_id_to_name: Dict[str, str] = {}
        pending_tool_parts: List[Any] = []

        def flush_tool_parts() -> None:
            if pending_tool_parts:
                gemini_messages.append(
                    types.Content(role="user", parts=list(pending_tool_parts))
                )
                pending_tool_parts.clear()

        for msg in messages:
            if msg.role != "tool":
                flush_tool_parts()

            if msg.role == "system":
                system_content += msg.content + "\n"
            elif msg.role == "user":
                content = msg.content
                if system_content:
                    content = system_content + content
                    system_content = ""
                gemini_messages.append(
                    types.Content(role="user", parts=[types.Part(text=content)])
                )
            elif msg.role == "assistant":
                if system_content:
                    gemini_messages.append(
                        types.Content(
                            role="user",
                            parts=[types.Part(text=system_content.strip())],
                        )
                    )
                    system_content = ""
                gemini_messages.append(
                    types.Content(
                        role="model",
                        parts=self._assistant_parts(msg, call_id_to_name),
                    )
                )
            elif msg.role == "tool":
                pending_tool_parts.append(self._tool_part(msg, call_id_to_name))

        flush_tool_parts()

        # Safety check: leftover system content with no following turn.
        if system_content:
            gemini_messages.append(
                types.Content(
                    role="user", parts=[types.Part(text=system_content.strip())]
                )
            )

        return gemini_messages

    def _assistant_parts(
        self, msg: Message, call_id_to_name: Dict[str, str]
    ) -> List[Any]:
        """Rebuild an assistant turn's parts, including any function_call parts."""
        parts: List[Any] = [types.Part(text=msg.content)] if msg.content else []
        signatures = _call_signatures(msg.raw_blocks)
        for call in replay_tool_calls(msg.raw_blocks):
            call_id_to_name[call.call_id] = call.name
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(
                        name=call.name,
                        args=call.arguments_dict(),
                    ),
                    thought_signature=signatures.get(call.call_id),
                )
            )

        return parts or [types.Part(text=msg.content or " ")]

    def _tool_part(self, msg: Message, call_id_to_name: Dict[str, str]) -> Any:
        """Rebuild a tool result as a function_response part (text on fallback)."""
        name = call_id_to_name.get(msg.call_id or "")
        if name:
            return types.Part(
                function_response=types.FunctionResponse(
                    name=name,
                    response={"result": msg.content},
                )
            )
        # No matching call (legacy data or a skipped call). The API rejects a
        # function_response with an unknown name, so surface it as plain text.
        return types.Part(text=f"[tool result] {msg.content}")

    def _convert_to_gemini_tool_schema(
        self, tool: "BaseTool"
    ) -> types.FunctionDeclaration:
        schema = tool.get_generic_schema()
        return types.FunctionDeclaration(
            name=schema.name,
            description=schema.description,
            parameters_json_schema=transform_schema(schema.parameters, _const_as_enum),
        )
