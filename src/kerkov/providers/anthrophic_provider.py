import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

import anthropic

from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider, IncompleteStreamError
from kerkov.providers.replay import replay_tool_calls

if TYPE_CHECKING:
    from kerkov.tools.base_tool import BaseTool


_ASSISTANT_BLOCK_TYPES = {"text", "thinking", "redacted_thinking", "tool_use"}

# These models return a 400 for any non-default temperature, top_p or top_k.
_MODELS_WITHOUT_SAMPLING_PARAMS = (
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable",
    "claude-mythos",
)

THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"

# The tail Kerkov appends to the last user turn (ledger, transient prompts) is
# gone from that turn on the next request. Models that bind thinking blocks to
# the exact conversation before them reject the replayed blocks with this text.
_THINKING_BINDING_MISMATCH = "bound to a different conversation"


def accepts_sampling_params(model: str) -> bool:
    return not model.startswith(_MODELS_WITHOUT_SAMPLING_PARAMS)


def _is_thinking_binding_mismatch(error: Exception) -> bool:
    return isinstance(
        error, anthropic.BadRequestError
    ) and _THINKING_BINDING_MISMATCH in str(error)


def _is_effort_rejection(error: Exception) -> bool:
    return isinstance(error, anthropic.BadRequestError) and "effort" in str(error)


def _model_field(value: Any, name: str) -> Any:
    """Older SDKs preserve untyped Models API fields as dictionaries."""
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _efforts_from_capabilities(
    capabilities: Any,
) -> Optional[Tuple[ReasoningEffort, ...]]:
    """Levels the Models API lists for a model, or None if it lists nothing."""
    effort = _model_field(capabilities, "effort")
    if _model_field(effort, "supported") is False:
        return ()
    levels = tuple(
        level
        for level in ReasoningEffort
        if _model_field(_model_field(effort, level.value), "supported") is True
    )
    return levels or None


class AnthropicProvider(BaseLLMProvider):

    def __init__(self, api_key: str, model: str) -> None:
        super().__init__(api_key, model)
        self.client = anthropic.AsyncAnthropic(api_key=self.api_key)
        self._context_window_cache: Dict[str, Optional[int]] = {}
        self._max_output_cache: Dict[str, Optional[int]] = {}
        self._effort_cache: Dict[str, Optional[Tuple[ReasoningEffort, ...]]] = {}
        # The model that rejected replayed thinking; requests to it drop
        # mismatched blocks instead. A model switch leaves it behind.
        self._drops_mismatched_thinking_for: Optional[str] = None
        self.logger.info(f"Initialized AnthropicProvider with model '{model}'")

    @property
    def caches_prompt_prefix(self) -> bool:
        return True

    async def complete(
        self,
        messages: List[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List["BaseTool"]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        self.logger.info(
            f"complete() called: model={self.model}, "
            f"messages={len(messages)}, temp={temperature}, "
            f"max_tokens={max_tokens}, tools={len(tools) if tools else 0}, "
            f"effort={reasoning_effort.value if reasoning_effort else None}"
        )

        while True:
            request = self._build_request(
                messages,
                temperature,
                max_tokens,
                tools,
                await self.resolve_reasoning_effort(reasoning_effort),
            )
            try:
                message = await self._stream_message(request, on_delta)
                break
            except anthropic.BadRequestError as e:
                # The 400 arrives before any text streams, so retrying cannot
                # repeat output. Each adjustment is remembered, so it is made once.
                if not self._adjust_to_rejection(e, request):
                    raise

        # get_final_message() returns the accumulated snapshot even on early EOF.
        if not message.stop_reason:
            raise IncompleteStreamError(
                "Anthropic stream ended before the response completed"
            )
        content = ""
        tool_calls = []
        for block in message.content:
            if block.type == "text":
                content += block.text
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        tool_name=block.name,
                        parameters=block.input,
                        call_id=block.id,
                    )
                )

        usage = self._usage_from_message(message)

        self.logger.info(
            f"complete() response: tool_calls={len(tool_calls)}, "
            f"content_length={len(content)}, usage={usage}"
        )

        return LLMResponse(
            content=content,
            model=self.model,
            usage=usage,
            tool_calls=tool_calls if tool_calls else None,
            raw_response=message,
            output_limit_reached=message.stop_reason == "max_tokens",
        )

    def _adjust_to_rejection(
        self, error: anthropic.BadRequestError, request: Dict[str, Any]
    ) -> bool:
        """Drop what the model refused from later requests; False if unrelated."""
        if (
            _is_thinking_binding_mismatch(error)
            and not self._drops_mismatched_thinking()
        ):
            self.logger.warning(
                f"{self.model} rejected replayed thinking blocks; dropping "
                "mismatched blocks for the rest of this session"
            )
            self._drops_mismatched_thinking_for = self.model
            return True
        if "output_config" in request and _is_effort_rejection(error):
            self._remember_effort_rejection()
            return True
        return False

    async def _supported_reasoning_efforts(
        self,
    ) -> Optional[Tuple[ReasoningEffort, ...]]:
        if self.model not in self._effort_cache:
            await self._populate_model_caches()
        return self._effort_cache.get(self.model)

    async def _stream_message(
        self, request: Dict[str, Any], on_delta: Optional[Callable[[str], None]]
    ) -> Any:
        try:
            async with self.client.messages.stream(**request) as stream:
                if on_delta is not None:
                    async for text in stream.text_stream:
                        on_delta(text)
                return await stream.get_final_message()
        except asyncio.CancelledError:
            self.logger.info("Anthropic stream cancelled by user")
            raise
        except Exception as e:
            self.logger.error(f"Anthropic API call failed: {e}")
            raise

    def _drops_mismatched_thinking(self) -> bool:
        return self._drops_mismatched_thinking_for == self.model

    def _build_request(
        self,
        messages: List[Message],
        temperature: Optional[float],
        max_tokens: Optional[int],
        tools: Optional[List["BaseTool"]],
        effort: Optional[ReasoningEffort] = None,
    ) -> Dict[str, Any]:
        """Assemble the Messages API request with rolling cache breakpoints.

        Two ephemeral breakpoints follow the standard rolling pattern: one on
        the stable system+tools prelude, one on the last content block of the
        most recent turn. Mutable working state (the findings ledger, transient
        prompts) arrives as trailing `system` messages and is appended *after*
        the second breakpoint so it never enters the cached prefix.
        """
        work = list(messages)
        system_prompt = ""
        if work and work[0].role == "system":
            system_prompt = work[0].content
            work = work[1:]

        tail_start = len(work)
        while tail_start > 0 and work[tail_start - 1].role == "system":
            tail_start -= 1
        conversation = work[:tail_start]
        volatile_tail = work[tail_start:]

        anthropic_messages = self._convert_messages(conversation)
        anthropic_tools = (
            [self._convert_to_anthropic_tool_schema(tool) for tool in tools]
            if tools
            else []
        )

        system = self._system_with_cache(system_prompt, anthropic_tools)
        self._mark_last_turn_cache_breakpoint(anthropic_messages)
        self._append_volatile_tail(anthropic_messages, volatile_tail)

        request: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens or 4096,
            "tools": anthropic_tools,
            "system": system,
            "messages": anthropic_messages,
        }
        if temperature is not None and accepts_sampling_params(self.model):
            request["temperature"] = temperature
        if effort is not None:
            request["output_config"] = {"effort": effort.value}
        if self._drops_mismatched_thinking():
            request["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }
            request["extra_headers"] = {"anthropic-beta": THINKING_BINDING_BETA}
        return request

    def _system_with_cache(
        self, system_prompt: str, anthropic_tools: List[Dict[str, Any]]
    ) -> Any:
        """Cache the tool schemas + stable system prelude behind one breakpoint.

        Anthropic renders tools then system, so a breakpoint on the last system
        block caches both. With no system prompt, fall back to a breakpoint on
        the last tool so the tool prelude still caches; with neither, there is
        nothing stable to cache. Below the model's minimum cacheable prefix
        Anthropic simply ignores the directive — no error, no cache write.
        """
        if system_prompt:
            return [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if anthropic_tools:
            anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
        return ""

    def _mark_last_turn_cache_breakpoint(
        self, anthropic_messages: List[Dict[str, Any]]
    ) -> None:
        """Roll the second breakpoint onto the last block of the last turn."""
        if not anthropic_messages:
            return
        last = anthropic_messages[-1]
        blocks = self._as_block_list(last["content"])
        if not blocks or not isinstance(blocks[-1], dict):
            return
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        last["content"] = blocks

    def _append_volatile_tail(
        self, anthropic_messages: List[Dict[str, Any]], volatile_tail: List[Message]
    ) -> None:
        """Append mutable working state after the cached prefix.

        Merged into the trailing user turn when there is one, so no breakpoint
        covers it and no consecutive same-role turn is produced.
        """
        text = "\n\n".join(m.content for m in volatile_tail if m.content)
        if not text:
            return
        block = {"type": "text", "text": text}
        if anthropic_messages and anthropic_messages[-1]["role"] == "user":
            blocks = self._as_block_list(anthropic_messages[-1]["content"])
            blocks.append(block)
            anthropic_messages[-1]["content"] = blocks
        else:
            anthropic_messages.append({"role": "user", "content": [block]})

    @staticmethod
    def _as_block_list(content: Any) -> List[Any]:
        if isinstance(content, list):
            return list(content)
        return [{"type": "text", "text": content}]

    def _usage_from_message(self, message: Any) -> Optional[TokenUsage]:
        """Sum uncached + cached input so the tracker sees the full prompt size.

        With caching on, `usage.input_tokens` is only the uncached remainder;
        the authoritative prompt size adds the cache read and cache write counts.
        """
        if not message.usage:
            return None
        input_tokens = message.usage.input_tokens or 0
        reported_read = getattr(message.usage, "cache_read_input_tokens", None)
        cache_read = reported_read or 0
        cache_creation = getattr(message.usage, "cache_creation_input_tokens", 0) or 0
        prompt_tokens = input_tokens + cache_read + cache_creation
        completion_tokens = message.usage.output_tokens or 0
        return TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            cache_reported=reported_read is not None,
        )

    def _convert_messages(self, messages: List[Message]) -> List[Dict[str, Any]]:
        anthropic_messages: List[Dict[str, Any]] = []
        pending_tool_results: List[Dict[str, Any]] = []

        for msg in messages:
            if msg.role == "tool":
                pending_tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": msg.call_id,
                        "content": msg.content,
                    }
                )
            else:
                if pending_tool_results:
                    anthropic_messages.append(
                        {
                            "role": "user",
                            "content": pending_tool_results,
                        }
                    )
                    pending_tool_results = []

                if msg.role in ("user", "system"):
                    if anthropic_messages and anthropic_messages[-1]["role"] == "user":
                        prev = anthropic_messages[-1]["content"]
                        if isinstance(prev, str):
                            anthropic_messages[-1]["content"] = (
                                prev + "\n\n" + msg.content
                            )
                        else:
                            # prev is a list (tool_results block), start a new user turn
                            anthropic_messages.append(
                                {"role": "user", "content": msg.content}
                            )
                    else:
                        anthropic_messages.append(
                            {"role": "user", "content": msg.content}
                        )
                elif msg.role == "assistant":
                    # Raw history is shared across provider switches. Preserve
                    # native content blocks, but use portable text for a foreign
                    # provider's message/output envelope.
                    content: Any = msg.content
                    if isinstance(msg.raw_blocks, list) and msg.raw_blocks:
                        if all(
                            (
                                block.get("type")
                                if isinstance(block, dict)
                                else getattr(block, "type", None)
                            )
                            in _ASSISTANT_BLOCK_TYPES
                            for block in msg.raw_blocks
                        ):
                            content = msg.raw_blocks
                        else:
                            calls = replay_tool_calls(msg.raw_blocks)
                            if calls:
                                content = (
                                    [{"type": "text", "text": msg.content}]
                                    if msg.content
                                    else []
                                ) + [
                                    {
                                        "type": "tool_use",
                                        "id": call.call_id,
                                        "name": call.name,
                                        "input": call.arguments_dict(),
                                    }
                                    for call in calls
                                ]
                    if (
                        anthropic_messages
                        and anthropic_messages[-1]["role"] == "assistant"
                    ):
                        prev = anthropic_messages[-1]["content"]
                        if isinstance(prev, list) or isinstance(content, list):
                            # Can't safely merge block lists, start new turn
                            anthropic_messages.append(
                                {"role": "assistant", "content": content}
                            )
                        else:
                            anthropic_messages[-1]["content"] = prev + "\n\n" + content
                    else:
                        anthropic_messages.append(
                            {"role": "assistant", "content": content}
                        )

        if pending_tool_results:
            anthropic_messages.append(
                {
                    "role": "user",
                    "content": pending_tool_results,
                }
            )

        return anthropic_messages

    def _convert_to_anthropic_tool_schema(self, tool: "BaseTool") -> Dict[str, Any]:
        generic_schema = tool.get_generic_schema()
        return {
            "name": generic_schema.name,
            "description": generic_schema.description,
            "input_schema": generic_schema.parameters,
        }

    async def get_max_context_tokens(self) -> Optional[int]:
        if self.model in self._context_window_cache:
            return self._context_window_cache[self.model]
        await self._populate_model_caches()
        return self._context_window_cache.get(self.model)

    async def get_max_output_tokens(self) -> Optional[int]:
        if self.model in self._max_output_cache:
            return self._max_output_cache[self.model]
        await self._populate_model_caches()
        return self._max_output_cache.get(self.model)

    async def _populate_model_caches(self) -> None:
        """Fetch model metadata once and cache its limits and effort levels."""
        window: Optional[int] = None
        max_output: Optional[int] = None
        efforts: Optional[Tuple[ReasoningEffort, ...]] = None
        try:
            model_info = await self.client.models.retrieve(model_id=self.model)
            window = _model_field(model_info, "max_input_tokens")
            max_output = _model_field(model_info, "max_tokens")
            efforts = _efforts_from_capabilities(
                _model_field(model_info, "capabilities")
            )
        except Exception as e:
            self.logger.warning(f"Failed to retrieve model token limits: {e}")
        self._context_window_cache[self.model] = window
        self._max_output_cache[self.model] = max_output
        self._effort_cache[self.model] = efforts

    def validate_connection(self) -> bool:
        self.logger.info(f"Validating connection to Anthropic (model={self.model})")
        try:
            client = anthropic.Anthropic(api_key=self.api_key)
            client.messages.count_tokens(
                model=self.model,
                messages=[{"role": "user", "content": "test"}],
            )
            self.logger.info("Connection validated successfully")
            return True
        except Exception as e:
            self.logger.error(f"Connection validation failed: {e}")
            return False

    def list_models(self) -> List[str]:
        self.logger.info("Listing available Anthropic models")
        client = anthropic.Anthropic(api_key=self.api_key)
        models = client.models.list()
        model_ids = [model.id for model in models.data]
        self.logger.info(f"Found {len(model_ids)} models")
        return model_ids
