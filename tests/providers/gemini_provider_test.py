"""Tests for GeminiProvider tool schemas and tool-call message round-tripping."""

import asyncio
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Literal, Optional, Union
from unittest.mock import AsyncMock, Mock, patch

import pytest
from google.genai import types
from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.conversation_engine import extract_raw_blocks
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message
from kerkov.providers.base_provider import IncompleteStreamError
from kerkov.providers.gemini_provider import GeminiProvider
from kerkov.routing.measurement import summarize_engagement
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


def _make_provider() -> GeminiProvider:
    return GeminiProvider(api_key="test-key", model="gemini-2.5-flash")


async def _aiter(items: List[Any]):
    for item in items:
        yield item


def test_empty_response_keeps_content_empty():
    provider = _make_provider()
    with patch.object(
        provider, "_generate", new=AsyncMock(return_value=([], None, False))
    ):
        response = asyncio.run(provider.complete([Message(role="user", content="go")]))
    assert response.content == ""


@pytest.mark.parametrize(
    "parts",
    [
        [],
        [types.Part(text="partial")],
        [types.Part(function_call=types.FunctionCall(name="echo", args={}))],
    ],
)
def test_stream_closed_before_finish_reason_raises(parts: List[types.Part]) -> None:
    provider = _make_provider()
    chunk = types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(parts=parts))]
    )
    provider.client.aio.models.generate_content_stream = AsyncMock(
        return_value=_aiter([chunk])
    )
    deltas = []
    with pytest.raises(IncompleteStreamError):
        asyncio.run(
            provider.complete(
                [Message(role="user", content="go")], on_delta=deltas.append
            )
        )
    assert deltas == [part.text for part in parts if part.text]


@pytest.mark.parametrize(
    "reason", [None, types.BlockedReason.BLOCKED_REASON_UNSPECIFIED]
)
def test_prompt_feedback_alone_cannot_complete_a_stream(
    reason: Optional[types.BlockedReason],
) -> None:
    provider = _make_provider()
    chunk = types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=reason)
    )
    provider.client.aio.models.generate_content_stream = AsyncMock(
        return_value=_aiter([chunk])
    )
    with pytest.raises(IncompleteStreamError):
        asyncio.run(
            provider.complete(
                [Message(role="user", content="go")], on_delta=lambda _: None
            )
        )


def test_blocked_prompt_without_candidates_keeps_usage() -> None:
    provider = _make_provider()
    chunk = types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(
            block_reason=types.BlockedReason.SAFETY
        ),
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=7, total_token_count=7
        ),
    )
    provider.client.aio.models.generate_content_stream = AsyncMock(
        return_value=_aiter([chunk])
    )
    response = asyncio.run(
        provider.complete([Message(role="user", content="go")], on_delta=lambda _: None)
    )
    assert not response.content and not response.tool_calls
    assert response.usage.total_tokens == 7


class ModelTokenLimitsTest(unittest.IsolatedAsyncioTestCase):
    """Both configured names and catalog resource names resolve model limits."""

    async def test_configured_model_name_resolves_and_caches_limits(self) -> None:
        provider = _make_provider()
        metadata = SimpleNamespace(input_token_limit=1_000_000, output_token_limit=8192)
        with patch.object(
            provider.client.models, "get", return_value=metadata
        ) as lookup:
            self.assertEqual(await provider.get_max_context_tokens(), 1_000_000)
            self.assertEqual(await provider.get_max_output_tokens(), 8192)
        lookup.assert_called_once_with(model="models/gemini-2.5-flash")

    async def test_selected_catalog_model_keeps_one_resource_prefix(self) -> None:
        provider = _make_provider()
        catalog_model = SimpleNamespace(
            name="models/gemini-catalog-model",
            supported_actions=["generateContent"],
        )
        metadata = SimpleNamespace(
            input_token_limit=2_000_000, output_token_limit=16384
        )
        with (
            patch.object(provider.client.models, "list", return_value=[catalog_model]),
            patch.object(
                provider.client.models, "get", return_value=metadata
            ) as lookup,
        ):
            provider.set_model(provider.list_models()[0])
            self.assertEqual(await provider.get_max_context_tokens(), 2_000_000)
            self.assertEqual(await provider.get_max_output_tokens(), 16384)
        lookup.assert_called_once_with(model="models/gemini-catalog-model")


class CredentialIsolationTest(unittest.IsolatedAsyncioTestCase):
    """Testing another key must never change a live provider's SDK client."""

    async def test_failed_candidate_keeps_live_catalog_limits_and_completions(self):
        metadata = SimpleNamespace(
            name="models/gemini-live",
            input_token_limit=32_000,
            output_token_limit=4096,
            supported_actions=["generateContent"],
        )
        response = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    finish_reason=types.FinishReason.STOP,
                    content=SimpleNamespace(
                        parts=[SimpleNamespace(text="still live", function_call=None)]
                    ),
                )
            ],
            usage_metadata=None,
        )

        live_client = Mock()
        live_client.models.list.return_value = [metadata]
        live_client.models.get.return_value = metadata
        live_client.aio.models.generate_content = AsyncMock(return_value=response)
        live_client.aio.models.generate_content_stream = AsyncMock(
            side_effect=lambda *a, **k: _aiter([response])
        )
        candidate_client = Mock()
        candidate_client.models.list.side_effect = ValueError("invalid candidate")

        with patch(
            "kerkov.providers.gemini_provider.genai.Client",
            side_effect=[live_client, candidate_client],
        ) as clients:
            live = GeminiProvider("live-key", "gemini-live")
            candidate = GeminiProvider("candidate-key", "gemini-candidate")
            self.assertFalse(candidate.validate_connection())
            self.assertTrue(live.validate_connection())
            self.assertEqual(live.list_models(), ["models/gemini-live"])
            self.assertEqual(await live.get_max_context_tokens(), 32_000)
            self.assertEqual(await live.get_max_output_tokens(), 4096)
            self.assertEqual(
                (
                    await live.complete([Message(role="user", content="continue")])
                ).content,
                "still live",
            )
            deltas: List[str] = []
            self.assertEqual(
                (
                    await live.complete(
                        [Message(role="user", content="continue")],
                        on_delta=deltas.append,
                    )
                ).content,
                "still live",
            )

        self.assertEqual(
            [call.kwargs for call in clients.call_args_list],
            [{"api_key": "live-key"}, {"api_key": "candidate-key"}],
        )
        self.assertEqual(deltas, ["still live"])
        live_client.aio.models.generate_content.assert_awaited_once()
        live_client.aio.models.generate_content_stream.assert_awaited_once()
        candidate_client.aio.models.generate_content.assert_not_called()


class ModelCatalogTest(unittest.TestCase):
    def test_only_generate_content_models_are_selectable(self) -> None:
        catalog = [
            SimpleNamespace(
                name="models/embedding-only",
                supported_actions=["embedContent", "batchEmbedContents"],
            ),
            SimpleNamespace(
                name="models/gemini-chat",
                supported_actions=["generateContent", "countTokens"],
            ),
            SimpleNamespace(
                name="models/legacy-chat",
                supported_actions=["generateMessage"],
            ),
            SimpleNamespace(
                name="models/another-chat",
                supported_actions=["generateContent"],
            ),
            SimpleNamespace(
                name="models/token-counter",
                supported_actions=["countTokens"],
            ),
        ]
        provider = _make_provider()
        with patch.object(provider.client.models, "list", return_value=iter(catalog)):
            self.assertEqual(
                provider.list_models(),
                ["models/gemini-chat", "models/another-chat"],
            )

    def test_unknown_capabilities_and_unnamed_models_are_excluded(self) -> None:
        catalog = [
            SimpleNamespace(name="models/missing-capabilities"),
            SimpleNamespace(name="models/no-capabilities", supported_actions=[]),
            SimpleNamespace(name="models/null-capabilities", supported_actions=None),
            SimpleNamespace(supported_actions=["generateContent"]),
        ]
        provider = _make_provider()
        with patch.object(provider.client.models, "list", return_value=iter(catalog)):
            self.assertEqual(provider.list_models(), [])


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("finish_reason", "cut_off"),
    [(types.FinishReason.STOP, False), ("CONTINUATION", True)],
)
def test_thinking_and_cached_usage_can_be_priced(
    tmp_path, streaming, finish_reason, cut_off
):
    metadata = SimpleNamespace(
        prompt_token_count=100,
        candidates_token_count=20,
        total_token_count=150,
        cached_content_token_count=60,
        thoughts_token_count=30,
    )
    provider = _make_provider()
    candidate = SimpleNamespace(
        finish_reason=finish_reason,
        content=SimpleNamespace(
            parts=[SimpleNamespace(text="Answer", function_call=None)]
        ),
    )
    final = SimpleNamespace(candidates=[candidate], usage_metadata=metadata)

    async def chunks():
        yield SimpleNamespace(candidates=[], usage_metadata=None)
        yield final

    deltas: list = []
    if streaming:
        provider.client.aio.models.generate_content_stream = AsyncMock(
            side_effect=lambda *a, **k: chunks()
        )
    else:
        provider.client.aio.models.generate_content = AsyncMock(return_value=final)

    response = asyncio.run(
        provider.complete(
            [Message(role="user", content="Question")],
            on_delta=deltas.append if streaming else None,
        )
    )

    assert response.content == "Answer"
    assert response.output_limit_reached is cut_off
    assert deltas == (["Answer"] if streaming else [])
    assert response.usage.model_dump() == {
        "prompt_tokens": 100,
        "completion_tokens": 50,
        "total_tokens": 150,
        "cache_read_tokens": 60,
        "cache_creation_tokens": 0,
        "cache_reported": True,
    }
    store = EngagementStore(tmp_path)
    store.start_engagement(
        mode="audit",
        model=provider.model,
        verbosity="standard",
        approval_mode="normal",
        provider="GeminiProvider",
    )
    store.record_model_call(
        provider="GeminiProvider",
        model=provider.model,
        usage=response.usage,
        elapsed_seconds=1,
        status="completed",
    )
    totals = summarize_engagement(
        tmp_path,
        store.engagement_id,
        {
            f"GeminiProvider/{provider.model}": {
                "input": 10,
                "output": 20,
                "cache_read": 1,
            }
        },
    )["totals"]
    assert totals["estimated_cost_usd"] == pytest.approx(0.00146)
    assert totals["unpriced_calls"] == 0


def test_explicit_thought_count_preserves_unmatched_provider_total():
    usage = GeminiProvider._usage_from(
        SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=100,
                candidates_token_count=20,
                thoughts_token_count=30,
                total_token_count=160,
            )
        )
    )

    assert usage.prompt_tokens == 100
    assert usage.completion_tokens == 50
    assert usage.total_tokens == 160
    assert usage.cache_read_tokens == 0


def test_usage_without_thinking_keeps_candidate_count():
    usage = GeminiProvider._usage_from(
        SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=100,
                candidates_token_count=20,
                total_token_count=120,
                thoughts_token_count=None,
            )
        )
    )

    assert usage.completion_tokens == 20
    assert usage.total_tokens == 120
    assert usage.cache_read_tokens == 0


def test_empty_usage_metadata_stays_unknown():
    response = SimpleNamespace(
        usage_metadata=types.GenerateContentResponseUsageMetadata()
    )

    assert GeminiProvider._usage_from(response) is None


def test_explicit_zero_usage_metadata_is_known():
    usage = GeminiProvider._usage_from(
        SimpleNamespace(
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=0, candidates_token_count=0, total_token_count=0
            )
        )
    )

    assert usage is not None
    assert usage.total_tokens == 0


def test_usage_metadata_with_only_thoughts_count_is_known():
    usage = GeminiProvider._usage_from(
        SimpleNamespace(
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                thoughts_token_count=62
            )
        )
    )

    assert usage is not None
    assert usage.completion_tokens == 62


class _UnionParams(ToolParams):
    value: Union[str, int] = Field(description="Either form")
    mode: Literal["get"] = "get"
    count: int = Field(5, ge=1, le=10)
    headers: Optional[Dict[str, str]] = None


class _UnionTool(BaseTool):
    def __init__(self) -> None:
        super().__init__("union_tool", "union tool")

    def get_params_class(self):
        return _UnionParams

    async def run(self, toolParams: _UnionParams) -> ToolResult:
        return ToolResult(success=True, output="")

    def validate_params(self, toolParams) -> Optional[str]:
        return None

    def approval_scope(self, params):
        return ApprovalScope.exact_only()


class GeminiToolSchemaTest(unittest.TestCase):
    """Gemini receives the normalized JSON Schema, not a hand-built `Schema`."""

    def setUp(self) -> None:
        self.declaration = _make_provider()._convert_to_gemini_tool_schema(_UnionTool())

    def test_sends_parameters_json_schema_only(self) -> None:
        self.assertIsNone(self.declaration.parameters)
        self.assertEqual(self.declaration.parameters_json_schema["type"], "object")
        self.assertEqual(self.declaration.parameters_json_schema["required"], ["value"])

    def test_keeps_multi_type_unions_bounds_and_maps(self) -> None:
        properties = self.declaration.parameters_json_schema["properties"]

        self.assertEqual(
            properties["value"]["anyOf"], [{"type": "string"}, {"type": "integer"}]
        )
        self.assertEqual(properties["count"]["minimum"], 1)
        self.assertEqual(properties["count"]["maximum"], 10)
        self.assertEqual(
            properties["headers"],
            {"type": "object", "additionalProperties": {"type": "string"}},
        )

    def test_rewrites_const_as_single_value_enum(self) -> None:
        mode = self.declaration.parameters_json_schema["properties"]["mode"]

        self.assertNotIn("const", mode)
        self.assertEqual(mode["enum"], ["get"])


class ConvertMessagesToolCallTest(unittest.TestCase):
    """Regression: assistant tool calls must round-trip as function_call /
    function_response parts, not collapse into empty 'model' turns (issue: the
    model re-issued the same tool call forever because it never saw it had
    already acted)."""

    def setUp(self) -> None:
        self.provider = _make_provider()

    def _tool_call_turn(self):
        """Mimic what the engine stores for a Gemini assistant tool-call turn."""
        return [
            Message(role="user", content="Please import sys"),
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {
                        "type": "function_call",
                        "id": "call_abc123",
                        "name": "process",
                        "args": {"action": "paste", "text": "import sys"},
                    }
                ],
            ),
            Message(
                role="tool",
                content="Pasted 10 chars to session 054b7173.",
                call_id="call_abc123",
            ),
        ]

    def test_assistant_call_becomes_function_call_part(self) -> None:
        result = self.provider._convert_messages(self._tool_call_turn())

        model_turn = result[1]
        self.assertEqual(model_turn.role, "model")
        self.assertEqual(len(model_turn.parts), 1)
        fc = model_turn.parts[0].function_call
        self.assertEqual(fc.name, "process")
        self.assertEqual(dict(fc.args)["action"], "paste")

    def test_tool_result_becomes_function_response_part(self) -> None:
        result = self.provider._convert_messages(self._tool_call_turn())

        tool_turn = result[2]
        self.assertEqual(tool_turn.role, "user")
        fr = tool_turn.parts[0].function_response
        # Name must match the originating call so Gemini can pair them.
        self.assertEqual(fr.name, "process")
        self.assertEqual(
            dict(fr.response)["result"], "Pasted 10 chars to session 054b7173."
        )

    def test_assistant_turn_is_not_empty(self) -> None:
        """The original bug: the model turn was an empty-text part."""
        result = self.provider._convert_messages(self._tool_call_turn())

        model_turn = result[1]
        part = model_turn.parts[0]
        # A function_call part, not a stray empty text part.
        self.assertFalse(getattr(part, "text", ""))
        self.assertTrue(part.function_call.name)

    def test_consecutive_tool_results_coalesce_into_one_user_turn(self) -> None:
        messages = [
            Message(role="user", content="do two things"),
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {
                        "type": "function_call",
                        "id": "c1",
                        "name": "process",
                        "args": {},
                    },
                    {"type": "function_call", "id": "c2", "name": "exec", "args": {}},
                ],
            ),
            Message(role="tool", content="r1", call_id="c1"),
            Message(role="tool", content="r2", call_id="c2"),
        ]

        result = self.provider._convert_messages(messages)

        # user, model(2 calls), user(2 responses) — not two separate user turns.
        self.assertEqual(len(result), 3)
        responses = result[2].parts
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0].function_response.name, "process")
        self.assertEqual(responses[1].function_response.name, "exec")

    def test_unmatched_tool_result_falls_back_to_text(self) -> None:
        messages = [
            Message(role="assistant", content="hi", raw_blocks=None),
            Message(role="tool", content="orphan result", call_id="missing"),
        ]

        result = self.provider._convert_messages(messages)

        tool_turn = result[1]
        self.assertEqual(tool_turn.role, "user")
        self.assertIn("orphan result", tool_turn.parts[0].text)

    def test_plain_text_assistant_turn_preserved(self) -> None:
        messages = [
            Message(role="user", content="hello"),
            Message(role="assistant", content="hi there", raw_blocks=None),
        ]

        result = self.provider._convert_messages(messages)

        self.assertEqual(result[1].role, "model")
        self.assertEqual(result[1].parts[0].text, "hi there")


def _signed_call_response() -> Any:
    parts = [
        types.Part(text="Checking."),
        types.Part(
            function_call=types.FunctionCall(name="echo", args={"text": "Hi"}),
            thought_signature=b"fixture-signature",
        ),
        types.Part(function_call=types.FunctionCall(name="echo", args={"text": "Yo"})),
    ]
    return SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(parts=parts),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=None,
    )


def _complete_signed_call(provider: GeminiProvider, streaming: bool) -> Any:
    if streaming:
        provider.client.aio.models.generate_content_stream = AsyncMock(
            side_effect=lambda *a, **k: _aiter([_signed_call_response()])
        )
    else:
        provider.client.aio.models.generate_content = AsyncMock(
            return_value=_signed_call_response()
        )
    return asyncio.run(
        provider.complete(
            [Message(role="user", content="Say hi")],
            on_delta=(lambda _text: None) if streaming else None,
        )
    )


def _replayed_call_parts(provider: GeminiProvider, history: List[Message]) -> Any:
    provider.client.aio.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(parts=[types.Part(text="Done")])
                )
            ],
            usage_metadata=None,
        )
    )
    asyncio.run(provider.complete(history))
    contents = provider.client.aio.models.generate_content.call_args.kwargs["contents"]
    return [part for part in contents[1].parts if part.function_call]


@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
def test_function_call_signature_survives_replay(tmp_path, streaming, resumed):
    provider = _make_provider()
    response = _complete_signed_call(provider, streaming)
    calls = response.tool_calls
    history = [
        Message(role="user", content="Say hi"),
        Message(
            role="assistant",
            content=response.content,
            raw_blocks=extract_raw_blocks(response.raw_response),
        ),
        Message(role="tool", content="Hi", call_id=calls[0].call_id),
        Message(role="tool", content="Yo", call_id=calls[1].call_id),
    ]
    if resumed:
        store = EngagementStore(tmp_path)
        store.start_engagement(
            mode="purple",
            model=provider.model,
            verbosity="standard",
            approval_mode="normal",
            provider="gemini",
        )
        for message in history:
            store.append_message(message)
        history = (
            EngagementStore(tmp_path).load_engagement(store.engagement_id).messages
        )

    replayed = _replayed_call_parts(provider, history)

    assert "fixture-signature" not in response.content
    assert [part.function_call.args["text"] for part in replayed] == ["Hi", "Yo"]
    # Only the call Gemini signed carries it; the parallel call stays unsigned.
    assert [part.thought_signature for part in replayed] == [
        b"fixture-signature",
        None,
    ]


def test_malformed_saved_signature_replays_unsigned():
    message = Message(
        role="assistant",
        content="",
        raw_blocks=[
            {
                "type": "function_call",
                "id": "c1",
                "name": "echo",
                "args": {},
                "thought_signature": "not base64!",
            }
        ],
    )

    parts = _make_provider()._convert_messages([message])[0].parts

    assert parts[0].function_call.name == "echo"
    assert parts[0].thought_signature is None


if __name__ == "__main__":
    unittest.main()


def test_ledger_stays_high_until_trailing_turns_are_verified():
    assert _make_provider().caches_prompt_prefix is False
