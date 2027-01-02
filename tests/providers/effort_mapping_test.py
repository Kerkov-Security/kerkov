"""Gemini, Ollama and the chat-completions providers send effort their own way."""

import asyncio
import json
import warnings
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from google.genai import errors, types

from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import conversation_scope
from kerkov.providers.deepseek_provider import DeepSeekProvider
from kerkov.providers.gemini_provider import GeminiProvider
from kerkov.providers.nvidia_provider import NvidiaProvider
from kerkov.providers.ollama_provider import OllamaProvider
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.openrouter_provider import OpenRouterProvider
from kerkov.routing.measurement import summarize_engagement

LOW, MEDIUM, HIGH, XHIGH, MAX = ReasoningEffort
HELLO = [Message(role="user", content="hi")]
OPENROUTER_URL = "https://openrouter.ai/api/v1"


def _serve(
    monkeypatch, respond: Callable[[httpx.Request], httpx.Response]
) -> List[httpx.Request]:
    """Answer every async request with `respond` and record them."""
    seen: List[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)

    client_type = httpx.AsyncClient

    def create(**kwargs: Any) -> httpx.AsyncClient:
        return client_type(**{**kwargs, "transport": httpx.MockTransport(record)})

    monkeypatch.setattr(httpx, "AsyncClient", create)
    return seen


def _chat_reply(request: httpx.Request) -> httpx.Response:
    if json.loads(request.content)["stream"]:
        event = {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n")
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def _bodies(requests: List[httpx.Request]) -> List[Dict[str, Any]]:
    return [json.loads(item.content) for item in requests if item.method == "POST"]


def _complete(provider, effort, messages=HELLO, **kwargs):
    return asyncio.run(provider.complete(messages, reasoning_effort=effort, **kwargs))


# Chat completions ----------------------------------------------------------


@pytest.mark.parametrize(
    ("effort", "sent"),
    [(LOW, "low"), (MEDIUM, "high"), (HIGH, "high"), (XHIGH, "high"), (MAX, "max")],
)
def test_deepseek_rounds_to_its_three_levels(monkeypatch, effort, sent) -> None:
    seen = _serve(monkeypatch, _chat_reply)
    _complete(
        DeepSeekProvider("k", "https://api.deepseek.com", "deepseek-flash"), effort
    )
    (body,) = _bodies(seen)
    assert body["reasoning_effort"] == sent
    assert "thinking" not in body


def test_deepseek_history_without_reasoning_still_turns_thinking_off(
    monkeypatch,
    tmp_path,
) -> None:
    seen = _serve(monkeypatch, _chat_reply)
    tool = MagicMock()
    tool.get_generic_schema.return_value = SimpleNamespace(
        name="read", description="d", parameters={"type": "object"}
    )
    history = [
        Message(role="user", content="hi"),
        Message(role="assistant", content="from another provider"),
        Message(role="user", content="go on"),
    ]
    provider = DeepSeekProvider("k", "https://api.deepseek.com", "deepseek-flash")
    store = EngagementStore(store_dir=tmp_path)
    root = store.start_engagement("purple", provider.model, "s", "normal")
    session = LoopSession(
        provider=provider,
        history=history,
        tools=[tool],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=1,
        engagement_store=store,
        reasoning_effort=MAX,
    )
    asyncio.run(ConversationEngine().run_loop(session))
    (body,) = _bodies(seen)
    assert body["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in body
    (row,) = summarize_engagement(store.store_dir, root)["by_model"]
    assert row["reasoning_effort"] is None
    assert asyncio.run(provider.resolve_reasoning_effort(MAX)) is MAX


@pytest.mark.parametrize(
    ("model", "effort", "sent"),
    [
        ("openai/gpt-oss-120b", MEDIUM, "medium"),
        ("openai/gpt-oss-120b", MAX, "high"),
        ("z-ai/glm-5.2", HIGH, None),
    ],
)
def test_nvidia_sends_effort_only_to_gpt_oss(monkeypatch, model, effort, sent) -> None:
    seen = _serve(monkeypatch, _chat_reply)
    _complete(NvidiaProvider("k", "https://nim.example/v1", model), effort)
    assert _bodies(seen)[0].get("reasoning_effort") == sent


@pytest.mark.parametrize(("accepts", "sent"), [(True, "high"), (False, None)])
def test_custom_endpoint_needs_the_operator_to_opt_in(
    monkeypatch, accepts, sent
) -> None:
    seen = _serve(monkeypatch, _chat_reply)
    provider = OpenAICompatibleProvider(
        "k", "https://llm.example/v1", "m", accepts_reasoning_effort=accepts
    )
    _complete(provider, XHIGH)
    assert _bodies(seen)[0].get("reasoning_effort") == sent


@pytest.mark.parametrize("streaming", [False, True])
def test_refused_effort_is_retried_once_and_remembered(monkeypatch, streaming) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "reasoning_effort" in json.loads(request.content):
            return httpx.Response(
                400, json={"error": {"message": "Unknown field: reasoning_effort"}}
            )
        return _chat_reply(request)

    seen = _serve(monkeypatch, respond)
    provider = OpenAICompatibleProvider(
        "k", "https://llm.example/v1", "m", accepts_reasoning_effort=True
    )
    on_delta = MagicMock() if streaming else None
    for _ in range(2):
        assert _complete(provider, HIGH, on_delta=on_delta).content == "ok"
    assert ["reasoning_effort" in body for body in _bodies(seen)] == [
        True,
        False,
        False,
    ]


def test_a_server_can_refuse_usage_and_effort_in_turn(monkeypatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        for field in ("stream_options", "reasoning_effort"):
            if field in body:
                return httpx.Response(422, text=f"unexpected {field}")
        return _chat_reply(request)

    seen = _serve(monkeypatch, respond)
    provider = OpenAICompatibleProvider(
        "k", "https://llm.example/v1", "m", accepts_reasoning_effort=True
    )
    assert _complete(provider, HIGH, on_delta=MagicMock()).content == "ok"
    assert len(seen) == 3


@pytest.mark.parametrize("openrouter", [False, True])
@pytest.mark.parametrize(
    "detail",
    [
        "The reasoning_content in the thinking mode must be passed back",
        "Assistant message is missing reasoning details",
    ],
)
def test_other_errors_are_not_retried(monkeypatch, openrouter, detail) -> None:
    seen = _serve(monkeypatch, lambda _request: httpx.Response(400, text=detail))
    provider = (
        OpenRouterProvider("k", OPENROUTER_URL, "author/model")
        if openrouter
        else DeepSeekProvider("k", "https://api.deepseek.com", "deepseek-flash")
    )
    with pytest.raises(ValueError, match=detail):
        _complete(provider, HIGH)
    assert len(_bodies(seen)) == 1
    assert asyncio.run(provider.resolve_reasoning_effort(HIGH)) is HIGH


# OpenRouter ----------------------------------------------------------------


@pytest.mark.parametrize("detail", ["Unknown field: reasoning", "Bad reasoning.effort"])
def test_openrouter_retries_without_rejected_reasoning(monkeypatch, detail) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(503)
        if "reasoning" in json.loads(request.content):
            return httpx.Response(400, text=detail)
        return _chat_reply(request)

    seen = _serve(monkeypatch, respond)
    provider = OpenRouterProvider("k", OPENROUTER_URL, "author/model")
    assert _complete(provider, HIGH).content == "ok"
    assert [body.get("reasoning") for body in _bodies(seen)] == [
        {"effort": "high"},
        None,
    ]


def _create_mock_openrouter(
    monkeypatch, metadata: Optional[Dict[str, Any]], url: str = OPENROUTER_URL
):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if metadata is None:
                return httpx.Response(503, text="down")
            return httpx.Response(200, json={"data": metadata})
        return _chat_reply(request)

    seen = _serve(monkeypatch, respond)
    return OpenRouterProvider("k", url, "author/model"), seen


@pytest.mark.parametrize(
    ("metadata", "effort", "sent"),
    [
        ({"reasoning": {"supported_efforts": ["high", "low", "none"]}}, LOW, "low"),
        ({"reasoning": {"supported_efforts": ["high", "low"]}}, MAX, "high"),
        ({"reasoning": {"supported_efforts": None}}, XHIGH, "xhigh"),
        ({"reasoning": {"mandatory": False}}, HIGH, None),
        ({"context_length": 1000}, HIGH, None),
        # The catalog is down: send a level every effort model accepts.
        (None, MAX, "high"),
    ],
)
def test_openrouter_follows_its_catalog(monkeypatch, metadata, effort, sent) -> None:
    provider, seen = _create_mock_openrouter(monkeypatch, metadata)
    for _ in range(2):
        _complete(provider, effort)
    expected = None if sent is None else {"effort": sent}
    assert [body.get("reasoning") for body in _bodies(seen)] == [expected, expected]
    assert sum(request.method == "GET" for request in seen) == 1


def test_openrouter_sends_nothing_to_another_server(monkeypatch) -> None:
    provider, seen = _create_mock_openrouter(
        monkeypatch, {"reasoning": {"supported_efforts": None}}, "https://proxy.test/v1"
    )
    _complete(provider, HIGH)
    assert "reasoning" not in _bodies(seen)[0]
    assert len(seen) == 1


# Ollama --------------------------------------------------------------------


def _create_mock_ollama(
    monkeypatch, metadata: Dict[str, Any], *, refuses_think: bool = False
):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(200, json=metadata)
        body = json.loads(request.content)
        if refuses_think and "think" in body:
            return httpx.Response(400, json={"error": '"m" does not support thinking'})
        reply = {"message": {"content": "ok"}, "done": True}
        return httpx.Response(200, text=json.dumps(reply))

    seen = _serve(monkeypatch, respond)
    return OllamaProvider("http://localhost:11434", "m"), seen


def _ollama_think(seen: List[httpx.Request]) -> List[Any]:
    return [
        json.loads(request.content).get("think", "omitted")
        for request in seen
        if request.url.path == "/api/chat"
    ]


@pytest.mark.parametrize(
    ("metadata", "effort", "sent", "shown"),
    [
        ({"thinking": {"values": ["low", "high", False]}}, MAX, "high", "high"),
        ({"thinking": {"values": [True, False]}}, LOW, False, "thinking off"),
        ({"thinking": {"values": [True, False]}}, MEDIUM, True, "thinking on"),
        ({"thinking": {"values": [True]}}, LOW, True, "thinking on"),
        ({"capabilities": ["thinking"]}, LOW, False, "thinking off"),
        (
            {"capabilities": ["thinking"], "details": {"family": "gptoss"}},
            XHIGH,
            "high",
            "high",
        ),
    ],
)
def test_ollama_sends_a_level_or_a_switch(
    monkeypatch, metadata, effort, sent, shown
) -> None:
    provider, seen = _create_mock_ollama(monkeypatch, metadata)
    _complete(provider, effort)
    assert _ollama_think(seen) == [sent]
    resolved = asyncio.run(provider.resolve_reasoning_effort(effort))
    assert provider.describe_reasoning_effort(resolved) == shown


@pytest.mark.parametrize(
    "metadata",
    [{}, {"thinking": {"values": [False]}}, {"capabilities": ["completion"]}],
)
def test_ollama_omits_think_for_other_models(monkeypatch, metadata) -> None:
    provider, seen = _create_mock_ollama(monkeypatch, metadata)
    _complete(provider, HIGH)
    assert _ollama_think(seen) == ["omitted"]


@pytest.mark.parametrize("streaming", [False, True])
def test_ollama_refusal_is_retried_once(monkeypatch, streaming) -> None:
    provider, seen = _create_mock_ollama(
        monkeypatch, {"capabilities": ["thinking"]}, refuses_think=True
    )
    on_delta = MagicMock() if streaming else None
    for _ in range(2):
        assert _complete(provider, HIGH, on_delta=on_delta).content == "ok"
    assert _ollama_think(seen) == [True, "omitted", "omitted"]


def test_ollama_compaction_never_thinks(monkeypatch) -> None:
    provider, seen = _create_mock_ollama(
        monkeypatch, {"thinking": {"values": ["low", "high"]}}
    )
    with conversation_scope("c", purpose="compaction"):
        _complete(provider, HIGH)
    assert _ollama_think(seen) == [False]


@pytest.mark.parametrize("streaming", [False, True])
def test_ollama_compaction_refusal_keeps_named_levels(monkeypatch, streaming) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"thinking": {"values": ["low", "high"]}})
        if json.loads(request.content).get("think") is False:
            return httpx.Response(400, json={"error": "think must be a level"})
        return httpx.Response(200, json={"message": {"content": "ok"}, "done": True})

    seen = _serve(monkeypatch, respond)
    provider = OllamaProvider("http://localhost:11434", "m")
    with conversation_scope("c", purpose="compaction"):
        on_delta = MagicMock() if streaming else None
        assert _complete(provider, LOW, on_delta=on_delta).content == "ok"
    _complete(provider, HIGH)
    assert _ollama_think(seen) == [False, "omitted", "high"]


# Gemini --------------------------------------------------------------------


def _gemini_reply(finish_reason: Optional[types.FinishReason] = None):
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text="ok")]),
                finish_reason=finish_reason,
            )
        ]
    )


def _create_mock_gemini(
    model: str, *, thinking: Optional[bool] = True, outcomes: Optional[list] = None
) -> GeminiProvider:
    provider = GeminiProvider(api_key="test-key", model=model)
    provider.client = MagicMock()
    provider.client.models.get.return_value = SimpleNamespace(
        input_token_limit=1000, output_token_limit=100, thinking=thinking
    )
    provider.client.aio.models.generate_content = AsyncMock(
        side_effect=outcomes or [_gemini_reply()]
    )
    return provider


def _gemini_thinking(provider: GeminiProvider) -> List[Any]:
    calls = provider.client.aio.models.generate_content.call_args_list
    configs = [call.kwargs["config"].thinking_config for call in calls]
    return [
        config.model_dump(mode="json", exclude_none=True) if config else None
        for config in configs
    ]


@pytest.mark.parametrize(
    ("model", "effort", "sent"),
    [
        ("gemini-2.5-flash", LOW, {"thinking_budget": 1024}),
        ("models/gemini-2.5-pro", MAX, {"thinking_budget": 24576}),
        ("gemini-3.8-flash", MEDIUM, {"thinking_level": "MEDIUM"}),
        ("gemini-3.8-flash", MAX, {"thinking_level": "HIGH"}),
        ("gemini-3-pro-preview", MEDIUM, {"thinking_level": "HIGH"}),
        ("gemini-4-neon", MAX, {"thinking_level": "XHIGH"}),
        ("gemini-flash-latest", LOW, {"thinking_level": "LOW"}),
        ("gemini-2.0-flash", HIGH, None),
        ("gemma-4-27b-it", HIGH, None),
    ],
)
def test_gemini_sends_a_level_or_a_budget(model, effort, sent) -> None:
    provider = _create_mock_gemini(model)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _complete(provider, effort)
    assert _gemini_thinking(provider) == [sent]


def test_gemini_omits_the_setting_when_the_model_does_not_think() -> None:
    provider = _create_mock_gemini("gemini-2.5-flash-image", thinking=False)
    _complete(provider, HIGH)
    assert _gemini_thinking(provider) == [None]


def test_gemini_describes_a_budget_in_tokens() -> None:
    provider = _create_mock_gemini("gemini-2.5-flash")
    assert provider.describe_reasoning_effort(LOW) == "up to 1,024 thinking tokens"


def _client_error(message: str) -> errors.ClientError:
    return errors.ClientError(400, {"error": {"code": 400, "message": message}})


def test_gemini_refusal_is_retried_once_and_remembered() -> None:
    refusal = _client_error("Thinking level is not supported for this model.")
    provider = _create_mock_gemini(
        "gemini-3.8-flash", outcomes=[refusal, _gemini_reply(), _gemini_reply()]
    )
    for _ in range(2):
        assert _complete(provider, HIGH).content == "ok"
    assert [bool(item) for item in _gemini_thinking(provider)] == [True, False, False]


def test_gemini_other_errors_are_not_retried() -> None:
    provider = _create_mock_gemini(
        "gemini-3.8-flash", outcomes=[_client_error("Bad schema")]
    )
    with pytest.raises(errors.ClientError):
        _complete(provider, HIGH)
    assert len(_gemini_thinking(provider)) == 1


@pytest.mark.parametrize("partial", [False, True])
def test_gemini_only_retries_before_the_first_delta(partial) -> None:
    async def refused():
        if partial:
            yield _gemini_reply()
        raise _client_error("Thinking level is not supported for this model.")

    async def success():
        yield _gemini_reply(types.FinishReason.STOP)

    provider = _create_mock_gemini("gemini-3.8-flash")
    stream = AsyncMock(side_effect=[refused(), success()])
    provider.client.aio.models.generate_content_stream = stream
    deltas = []
    if partial:
        with pytest.raises(errors.ClientError):
            _complete(provider, HIGH, on_delta=deltas.append)
        assert stream.await_count == 1
        assert asyncio.run(provider.resolve_reasoning_effort(HIGH)) is HIGH
    else:
        assert _complete(provider, HIGH, on_delta=deltas.append).content == "ok"
        assert stream.await_count == 2
        assert stream.call_args.kwargs["config"].thinking_config is None
    assert deltas == ["ok"]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("reason", "cut_off"),
    [(types.FinishReason.MAX_TOKENS, True), (types.FinishReason.STOP, False)],
)
def test_gemini_reports_a_reply_cut_off_by_the_output_limit(
    streaming, reason, cut_off
) -> None:
    provider = _create_mock_gemini("gemini-2.5-flash", outcomes=[_gemini_reply(reason)])

    async def chunks():
        yield _gemini_reply()
        yield _gemini_reply(reason)

    provider.client.aio.models.generate_content_stream = AsyncMock(
        return_value=chunks()
    )
    on_delta = MagicMock() if streaming else None
    assert _complete(provider, None, on_delta=on_delta).output_limit_reached is cut_off
