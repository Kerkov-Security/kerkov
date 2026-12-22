"""Behavior shared by the OpenAI-compatible chat-completions providers."""

import asyncio
import json
from typing import Any, Callable, Dict, List
from unittest.mock import patch

import httpx
import pytest

from kerkov.models.basic_models import Message
from kerkov.providers.base_provider import ProviderAPIError
from kerkov.providers.deepseek_provider import DeepSeekProvider
from kerkov.providers.nvidia_provider import NvidiaProvider
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.openrouter_provider import OpenRouterProvider

_FACTORIES: Dict[str, Callable[[], OpenAICompatibleProvider]] = {
    "deepseek": lambda: DeepSeekProvider(
        api_key="k", base_url="https://api.deepseek.com", model="m"
    ),
    "nvidia": lambda: NvidiaProvider(
        api_key="k", base_url="https://integrate.api.nvidia.com/v1", model="m"
    ),
    "openrouter": lambda: OpenRouterProvider(
        api_key="k", base_url="https://openrouter.ai/api/v1", model="a/m"
    ),
}
_LABELS = {"deepseek": "DeepSeek", "nvidia": "NVIDIA NIM", "openrouter": "OpenRouter"}
_PROVIDERS = sorted(_FACTORIES)


def _response_with_call(arguments: Any) -> Dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "sast_scan", "arguments": arguments},
                        }
                    ],
                }
            }
        ]
    }


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("arguments", [[], [1], 0, False, "src"])
def test_decoded_non_object_arguments_are_reported(
    provider: str, arguments: Any
) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        _response_with_call(arguments)
    )

    assert response.tool_calls
    call = response.tool_calls[0]
    assert call.parameters == {}
    assert call.argument_error is not None


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("arguments", [None, {"target": "src"}])
def test_decoded_object_or_missing_arguments_are_accepted(
    provider: str, arguments: Any
) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        _response_with_call(arguments)
    )

    assert response.tool_calls
    call = response.tool_calls[0]
    assert call.parameters == (arguments or {})
    assert call.argument_error is None


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_replay_keeps_the_rejected_arguments(provider: str) -> None:
    instance = _FACTORIES[provider]()
    response = instance._parse_completion_response(_response_with_call([]))
    history = [
        Message(
            role="assistant",
            content="",
            raw_blocks=response.raw_response["output"],
        )
    ]

    (assistant,) = instance._convert_messages(history)

    assert assistant["tool_calls"][0]["function"]["arguments"] == "[]"


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_tool_result_without_call_id_is_sent_as_user_text(provider: str) -> None:
    converted = _FACTORIES[provider]()._convert_messages(
        [Message(role="tool", content="output")]
    )

    assert converted == [{"role": "user", "content": "Tool result:\noutput"}]


@pytest.mark.parametrize("provider", _PROVIDERS)
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reason", ["stop", "length"])
def test_output_limit_is_reported_without_losing_chat_text(
    provider: str, streaming: bool, reason: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        message = {"role": "assistant", "content": "hello"}
        if json.loads(request.content)["stream"]:
            chunk = {"choices": [{"delta": message}]}
            end = {"choices": [{"delta": {}, "finish_reason": reason}]}
            text = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(end)}\n\n"
            return httpx.Response(200, text=text + "data: [DONE]\n\n")
        choice = {"message": message, "finish_reason": reason}
        return httpx.Response(200, json={"choices": [choice]})

    instance = _FACTORIES[provider]()
    client = httpx.AsyncClient(
        base_url=instance.base_url, transport=httpx.MockTransport(respond)
    )
    deltas: List[str] = []
    with patch(
        "kerkov.providers.openai_compatible.httpx.AsyncClient", return_value=client
    ):
        response = asyncio.run(
            instance.complete(
                [Message(role="user", content="hi")],
                on_delta=deltas.append if streaming else None,
            )
        )

    assert response.output_limit_reached is (reason == "length")
    assert response.content == "hello"
    assert deltas == (["hello"] if streaming else [])


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_usage_breaks_out_cached_prompt_tokens(provider: str) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        {
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 60},
            },
        }
    )

    assert response.usage is not None
    assert response.usage.prompt_tokens == 100
    assert response.usage.total_tokens == 105
    assert response.usage.cache_read_tokens == 60
    assert response.usage.cache_reported


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_null_usage_counters_stay_unknown(provider: str) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        {
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
            },
        }
    )

    assert response.usage is None


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_explicit_zero_usage_counters_are_known(provider: str) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        {
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
    )

    assert response.usage is not None
    assert response.usage.total_tokens == 0


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_ledger_rides_the_tail_for_hosted_prefix_caches(provider: str) -> None:
    assert _FACTORIES[provider]().caches_prompt_prefix is True


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_usage_without_cache_details_is_unreported(provider: str) -> None:
    response = _FACTORIES[provider]()._parse_completion_response(
        {
            "choices": [{"message": {"role": "assistant", "content": "hi"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 5},
        }
    )

    assert response.usage is not None
    assert response.usage.cache_read_tokens == 0
    assert not response.usage.cache_reported


@pytest.mark.parametrize("provider", _PROVIDERS)
def test_api_errors_name_the_provider(provider: str) -> None:
    error = httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    with pytest.raises(
        ValueError, match=f"^{_LABELS[provider]} API error 401: Invalid API key$"
    ):
        _FACTORIES[provider]()._raise_for_status(error)


def test_api_errors_carry_the_status_and_hide_the_sent_key() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        echoed = f"Incorrect API key provided: {request.headers['authorization']}"
        return httpx.Response(401, json={"error": {"message": echoed}})

    provider = NvidiaProvider(
        api_key="nvapi-private-key-0123",
        base_url="https://integrate.api.nvidia.com/v1",
        model="m",
    )
    client_type = httpx.AsyncClient
    with patch(
        "kerkov.providers.openai_compatible.httpx.AsyncClient",
        side_effect=lambda **kwargs: client_type(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        with pytest.raises(ProviderAPIError) as raised:
            asyncio.run(provider.complete([Message(role="user", content="go")]))

    assert raised.value.status_code == 401
    assert "nvapi-private-key-0123" not in str(raised.value)
    assert "<redacted>" in str(raised.value)


def test_stream_errors_hide_the_sent_key() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        echoed = f"gateway rejected {request.headers['authorization']}"
        event = json.dumps({"error": {"message": echoed}})
        return httpx.Response(200, text=f"data: {event}\n\n")

    provider = NvidiaProvider(
        api_key="nvapi-private-key-0123",
        base_url="https://integrate.api.nvidia.com/v1",
        model="m",
    )
    client_type = httpx.AsyncClient
    with patch(
        "kerkov.providers.openai_compatible.httpx.AsyncClient",
        side_effect=lambda **kwargs: client_type(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        with pytest.raises(ProviderAPIError, match="stream error") as raised:
            asyncio.run(
                provider.complete(
                    [Message(role="user", content="go")], on_delta=lambda _: None
                )
            )

    assert "nvapi-private-key-0123" not in str(raised.value)
    assert "<redacted>" in str(raised.value)


@pytest.mark.parametrize(
    "provider, status, message, expected",
    [(provider, 429, "slow down", "slow down") for provider in _PROVIDERS]
    + [
        ("deepseek", 401, "Invalid key", "Invalid key"),
        ("deepseek", 402, "Invalid key", "Insufficient balance"),
    ],
)
def test_streaming_errors_read_the_body_before_raising(
    provider: str, status: int, message: str, expected: str
) -> None:
    requests: List[httpx.Request] = []
    # Using json= would preload the body and hide a missing await response.aread().
    error = json.dumps({"error": {"message": message}}).encode()
    response = httpx.Response(status, stream=httpx.ByteStream(error))

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response

    client_type = httpx.AsyncClient
    with patch(
        "kerkov.providers.openai_compatible.httpx.AsyncClient",
        side_effect=lambda **kwargs: client_type(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        with pytest.raises(
            ValueError, match=f"^{_LABELS[provider]} API error {status}: {expected}"
        ):
            asyncio.run(
                _FACTORIES[provider]().complete(
                    [Message(role="user", content="go")], on_delta=lambda _: None
                )
            )

    assert response.is_stream_consumed
    (request,) = requests
    assert request.url.path.endswith("/chat/completions")
    body = json.loads(request.content)
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
