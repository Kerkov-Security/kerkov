"""Anthropic and Codex send reasoning effort in their own request fields."""

import asyncio
import json
import types
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import anthropic
import httpx
import pytest

from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.anthrophic_provider import AnthropicProvider
from kerkov.providers.codex.provider import CodexProvider

LEVELS = tuple(ReasoningEffort)
LOW, MEDIUM, HIGH, XHIGH, MAX = LEVELS
HELLO = [Message(role="user", content="hi")]


def _bad_request(message: str) -> anthropic.BadRequestError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.BadRequestError(
        message, response=httpx.Response(400, request=request), body=None
    )


class _AnthropicStream:
    def __init__(self, error: Optional[Exception]) -> None:
        self._error = error

    async def __aenter__(self):
        if self._error is not None:
            raise self._error
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_final_message(self):
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text="ok")],
            stop_reason="end_turn",
            usage=types.SimpleNamespace(input_tokens=1, output_tokens=1),
        )


def _model_info(supported: Optional[tuple]) -> types.SimpleNamespace:
    """A Models API entry; None leaves capabilities out, () means no effort."""
    if supported is None:
        return types.SimpleNamespace(max_input_tokens=1000, max_tokens=100)
    levels = {
        level.value: types.SimpleNamespace(supported=level in supported)
        for level in LEVELS
    }
    return types.SimpleNamespace(
        max_input_tokens=200_000,
        max_tokens=64_000,
        capabilities=types.SimpleNamespace(
            effort=types.SimpleNamespace(supported=bool(supported), **levels)
        ),
    )


def _create_mock_anthropic(
    supported: Optional[tuple] = LEVELS,
    outcomes: Optional[List[Optional[Exception]]] = None,
) -> AnthropicProvider:
    provider = AnthropicProvider(api_key="test-key", model="claude-test")
    stream = provider.client.messages.stream
    provider.client = MagicMock()
    provider.client.models.retrieve = AsyncMock(return_value=_model_info(supported))
    provider.client.messages.stream = create_autospec(
        stream, side_effect=[_AnthropicStream(error) for error in outcomes or [None]]
    )
    return provider


def _anthropic_sent(provider: AnthropicProvider) -> List[Dict[str, Any]]:
    return [call.kwargs for call in provider.client.messages.stream.call_args_list]


@pytest.mark.parametrize("effort", LEVELS)
def test_anthropic_sends_each_level(effort) -> None:
    provider = _create_mock_anthropic()

    asyncio.run(provider.complete(HELLO, reasoning_effort=effort))

    (sent,) = _anthropic_sent(provider)
    assert sent["output_config"] == {"effort": effort.value}
    assert "thinking" not in sent


@pytest.mark.parametrize(
    ("supported", "requested", "expected"),
    [
        ((LOW, MEDIUM, HIGH, MAX), XHIGH, "high"),
        ((LOW, MEDIUM, HIGH), MAX, "high"),
        # Without capabilities, only levels common to every effort model are sent.
        (None, MAX, "high"),
    ],
)
def test_anthropic_rounds_to_reported_levels(supported, requested, expected) -> None:
    provider = _create_mock_anthropic(supported)

    asyncio.run(provider.complete(HELLO, reasoning_effort=requested))

    assert _anthropic_sent(provider)[0]["output_config"] == {"effort": expected}


@pytest.mark.parametrize(("supported", "effort"), [((), HIGH), (LEVELS, None)])
def test_anthropic_omits_the_field(supported, effort) -> None:
    provider = _create_mock_anthropic(supported)

    asyncio.run(provider.complete(HELLO, reasoning_effort=effort))

    assert "output_config" not in _anthropic_sent(provider)[0]


@pytest.mark.parametrize("use_sdk", [True, False], ids=["sdk", "raw-capabilities"])
@pytest.mark.parametrize("supported", [True, False])
def test_anthropic_reads_effort_from_models_api(use_sdk: bool, supported: bool) -> None:
    provider = _create_mock_anthropic()
    effort = {level.value: {"supported": supported} for level in LEVELS}
    model = {
        "id": provider.model,
        "type": "model",
        "created_at": "2026-01-01T00:00:00Z",
        "display_name": "Test",
        "capabilities": {"effort": {"supported": supported, **effort}},
    }

    async def run() -> None:
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=model))
        async with anthropic.AsyncAnthropic(
            api_key="test-key", http_client=httpx.AsyncClient(transport=transport)
        ) as client:
            if use_sdk:
                provider.client.models = client.models
            else:
                # SDK 0.77 preserves capabilities as untyped JSON.
                provider.client.models.retrieve.return_value = types.SimpleNamespace(
                    **model
                )
            await provider.complete(HELLO, reasoning_effort=MAX)

    asyncio.run(run())

    (sent,) = _anthropic_sent(provider)
    if supported:
        assert sent["output_config"] == {"effort": "max"}
    else:
        assert "output_config" not in sent


def test_anthropic_looks_capabilities_up_once_with_the_token_limits() -> None:
    provider = _create_mock_anthropic(outcomes=[None, None])

    async def run() -> None:
        assert await provider.get_max_output_tokens() == 64_000
        assert await provider.get_max_context_tokens() == 200_000
        for _ in range(2):
            await provider.complete(HELLO, reasoning_effort=HIGH)

    asyncio.run(run())

    provider.client.models.retrieve.assert_awaited_once()


def test_anthropic_rejection_retries_once_and_is_remembered_per_model() -> None:
    error = _bad_request("This model does not support the effort parameter.")
    provider = _create_mock_anthropic(None, [error, None, None, None])

    for _ in range(2):
        asyncio.run(provider.complete(HELLO, reasoning_effort=HIGH))
    provider.set_model("claude-other")
    asyncio.run(provider.complete(HELLO, reasoning_effort=HIGH))

    sent = ["output_config" in request for request in _anthropic_sent(provider)]
    assert sent == [True, False, False, True]


def test_anthropic_recovers_from_effort_and_thinking_rejections_together() -> None:
    provider = _create_mock_anthropic(
        None,
        [
            _bad_request("thinking is bound to a different conversation"),
            _bad_request("output_config.effort: not supported"),
            None,
        ],
    )

    asyncio.run(provider.complete(HELLO, reasoning_effort=HIGH))

    final = _anthropic_sent(provider)[-1]
    assert "thinking" in final and "output_config" not in final


def test_anthropic_unrelated_bad_request_is_raised() -> None:
    provider = _create_mock_anthropic(outcomes=[_bad_request("prompt is too long")])

    with pytest.raises(anthropic.BadRequestError):
        asyncio.run(provider.complete(HELLO, reasoning_effort=HIGH))

    assert len(_anthropic_sent(provider)) == 1


def test_rounding_is_logged_once_per_model_and_level() -> None:
    provider = _create_mock_anthropic((LOW, MEDIUM, HIGH))
    provider.logger = MagicMock()

    async def run() -> None:
        for effort in (MAX, MAX, HIGH, XHIGH):
            await provider.resolve_reasoning_effort(effort)

    asyncio.run(run())

    assert provider.logger.info.call_count == 2


def test_a_fork_learns_about_rejections_on_its_own() -> None:
    provider = _create_mock_anthropic(
        None, [_bad_request("effort is not supported"), None]
    )
    fork = provider.fork()

    asyncio.run(fork.complete(HELLO, reasoning_effort=HIGH))

    assert asyncio.run(fork.resolve_reasoning_effort(HIGH)) is None
    assert asyncio.run(provider.resolve_reasoning_effort(HIGH)) is HIGH


class _CodexStream:
    def __init__(self, error: Optional[str]) -> None:
        self.status_code = 400 if error else 200
        self._body = json.dumps({"error": {"message": error}}).encode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aread(self) -> bytes:
        return self._body

    async def aiter_lines(self):
        completed = {"type": "response.completed", "response": {"output": []}}
        yield f"data: {json.dumps(completed)}"


def _create_mock_codex(efforts: Optional[tuple] = LEVELS) -> CodexProvider:
    provider = CodexProvider(
        model="gpt-test", base_url="https://codex.test", access_token="token"
    )
    provider._ensure_auth = lambda **kwargs: None  # type: ignore[method-assign]
    if efforts is not None:
        provider._model_efforts = {"gpt-test": efforts}
    return provider


def _codex_sent(
    provider: CodexProvider,
    effort: Optional[ReasoningEffort],
    errors: Optional[List[Optional[str]]] = None,
) -> List[Dict[str, Any]]:
    """Complete once, returning a copy of every request body."""
    bodies: List[Dict[str, Any]] = []
    outcomes = iter(errors or [None])

    def stream(*args: Any, **kwargs: Any) -> _CodexStream:
        bodies.append(json.loads(json.dumps(kwargs["json"])))
        return _CodexStream(next(outcomes))

    client = MagicMock()
    client.__aenter__.return_value = client
    client.stream.side_effect = stream
    with patch(
        "kerkov.providers.codex.provider.httpx.AsyncClient", return_value=client
    ):
        asyncio.run(provider.complete(HELLO, reasoning_effort=effort))
    return bodies


@pytest.mark.parametrize("effort", LEVELS)
def test_codex_sends_each_level_and_keeps_encrypted_reasoning(effort) -> None:
    (sent,) = _codex_sent(_create_mock_codex(), effort)

    assert sent["reasoning"] == {"effort": effort.value}
    assert sent["include"] == ["reasoning.encrypted_content"]


@pytest.mark.parametrize(
    ("efforts", "requested", "expected"),
    [
        ((LOW, MEDIUM, HIGH, XHIGH), MAX, {"effort": "xhigh"}),
        (None, MAX, {"effort": "high"}),
        ((), HIGH, None),
        (LEVELS, None, None),
    ],
)
def test_codex_rounds_or_omits(efforts, requested, expected) -> None:
    (sent,) = _codex_sent(_create_mock_codex(efforts), requested)

    assert sent.get("reasoning") == expected


def test_codex_rejection_retries_once_and_is_remembered() -> None:
    provider = _create_mock_codex()

    first = _codex_sent(
        provider, HIGH, ["Unsupported value for reasoning.effort", None]
    )
    second = _codex_sent(provider, HIGH)

    assert ["reasoning" in body for body in first + second] == [True, False, False]


def test_codex_unrelated_bad_request_is_raised() -> None:
    with pytest.raises(ValueError, match="too long"):
        _codex_sent(_create_mock_codex(), HIGH, ["input is too long"])


def test_codex_reads_levels_from_the_catalog() -> None:
    provider = _create_mock_codex(None)
    entry = {
        "slug": "gpt-test",
        "supported_reasoning_levels": [
            {"effort": "low"},
            {"effort": "max"},
            {"effort": "ultra"},
        ],
    }
    response = httpx.Response(200, json={"models": [entry, {"slug": "gpt-plain"}]})
    with patch("kerkov.providers.codex.provider.httpx.Client") as client_class:
        client_class.return_value.__enter__.return_value.get.return_value = response
        provider.list_models()

    assert provider._model_efforts == {"gpt-test": (LOW, MAX)}
