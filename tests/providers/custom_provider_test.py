"""The OpenAI-compatible base used directly for an operator's own endpoint."""

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.custom_endpoint import custom_credential_spec
from kerkov.models.basic_models import Message
from kerkov.providers import (
    CustomEndpointConfigError,
    create_provider_from_name,
    list_providers,
)
from kerkov.providers.base_provider import normalize_provider_name, provider_name
from kerkov.providers.labels import active_provider_label, provider_label
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.openai_compatible import OpenAICompatibleProvider

_URL = "https://api.example.com/v1"
_COMPLETION = {
    "choices": [{"message": {"role": "assistant", "content": "Hi"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}
Handler = Callable[[httpx.Request], httpx.Response]


def _create_provider(**overrides: Any) -> OpenAICompatibleProvider:
    settings: Dict[str, Any] = {
        "api_key": "test-key",
        "base_url": _URL,
        "model": "model-a",
        "provider_name": "custom",
        "unverified_endpoint": True,
    }
    return OpenAICompatibleProvider(**{**settings, **overrides})


class _Server:
    """Serve both httpx client types from one handler and record requests."""

    def __init__(self, handler: Handler) -> None:
        self.requests: List[httpx.Request] = []
        self._handler = handler
        self._patches: List[Any] = []

    def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def __enter__(self) -> "_Server":
        for name in ("Client", "AsyncClient"):
            original = getattr(httpx, name)
            patcher = patch(
                f"kerkov.providers.openai_compatible.httpx.{name}",
                side_effect=lambda original=original, **kwargs: original(
                    **kwargs, transport=httpx.MockTransport(self._respond)
                ),
            )
            patcher.start()
            self._patches.append(patcher)
        return self

    def __exit__(self, *_: Any) -> None:
        for patcher in self._patches:
            patcher.stop()

    @property
    def paths(self) -> List[str]:
        return [request.url.path for request in self.requests]


def _serve(
    models: httpx.Response, completion: Optional[httpx.Response] = None
) -> _Server:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return models
        return completion or httpx.Response(200, json=_COMPLETION)

    return _Server(respond)


def test_instance_settings_set_identity_and_behavior() -> None:
    provider = _create_provider(
        context_tokens=200_000, caches_prompt_prefix=False, replays_reasoning=True
    )

    assert provider_name(provider) == "custom"
    assert provider.get_model_info() == {"provider": "custom", "model": "model-a"}
    assert asyncio.run(provider.get_max_context_tokens()) == 200_000
    assert provider.caches_prompt_prefix is False
    assert provider.replays_reasoning is True


def test_fork_keeps_the_endpoint_for_a_delegated_agent() -> None:
    provider = _create_provider(
        context_tokens=200_000, caches_prompt_prefix=False, replays_reasoning=True
    )

    fork = provider.fork("model-b")

    assert isinstance(fork, OpenAICompatibleProvider)
    assert (provider.model, fork.model) == ("model-a", "model-b")
    assert (fork.base_url, fork.api_key) == (_URL, "test-key")
    assert provider_name(fork) == "custom"
    assert asyncio.run(fork.get_max_context_tokens()) == 200_000
    assert fork.caches_prompt_prefix is False
    assert fork.replays_reasoning is True


@pytest.mark.parametrize("key, header", [("k", "Bearer k"), ("", None)])
def test_authorization_is_sent_only_with_a_key(key: str, header: Optional[str]) -> None:
    with _serve(httpx.Response(200, json={"data": []})) as server:
        assert _create_provider(api_key=key).validate_connection()

    assert server.requests[0].headers.get("Authorization") == header


def test_reported_window_lowers_the_configured_cap_per_model() -> None:
    catalog = {
        "data": [
            {"id": "model-a", "max_model_len": 1_000_000},
            {"id": "small", "context_length": 32_768},
            {"id": "silent"},
        ]
    }
    provider = _create_provider(context_tokens=200_000)
    with _serve(httpx.Response(200, json=catalog)):
        assert provider.list_models() == ["model-a", "small", "silent"]

    windows = {}
    for model in ("model-a", "small", "silent"):
        provider.set_model(model)
        windows[model] = asyncio.run(provider.get_max_context_tokens())
    assert windows == {"model-a": 200_000, "small": 32_768, "silent": 200_000}


@pytest.mark.parametrize("status", [403, 404, 405, 501])
def test_missing_catalog_falls_back_to_the_model_check(status: int) -> None:
    provider = _create_provider()
    with _serve(httpx.Response(status)) as server:
        assert provider.validate_connection() is True
        assert provider.list_models() == ["model-a"]

    assert server.paths[:2] == ["/v1/models", "/v1/chat/completions"]


@pytest.mark.parametrize("status", [401, 429, 503])
def test_catalog_failures_are_not_mistaken_for_a_missing_catalog(status: int) -> None:
    provider = _create_provider()
    with _serve(httpx.Response(status)) as server:
        assert provider.validate_connection() is False
        with pytest.raises(ModelCatalogError, match=f"HTTP {status}"):
            provider.list_models()

    assert set(server.paths) == {"/v1/models"}


def test_wrong_url_fails_the_model_check_too() -> None:
    with _serve(httpx.Response(404), httpx.Response(404)):
        assert _create_provider().validate_connection() is False


def test_known_vendors_do_not_gain_the_unverified_fallbacks() -> None:
    provider = _create_provider(unverified_endpoint=False)
    with _serve(httpx.Response(404)) as server:
        assert provider.validate_connection() is False
        with pytest.raises(ModelCatalogError, match="HTTP 404"):
            provider.list_models()

    assert set(server.paths) == {"/v1/models"}
    assert provider.model_selection_notice is None


def test_model_check_retries_without_a_token_cap() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "max_tokens" in json.loads(request.content):
            return httpx.Response(400, json={"error": {"message": "max_tokens"}})
        return httpx.Response(200, json=_COMPLETION)

    with _Server(respond) as server:
        assert _create_provider().validate_model() is True

    assert len(server.requests) == 2


def test_model_check_failure_hides_the_key_and_body(caplog) -> None:
    body = {"error": {"message": "bad key test-key body-detail"}}
    with _serve(httpx.Response(200), httpx.Response(401, json=body)):
        with pytest.raises(ModelCatalogError) as caught:
            _create_provider().check_model()
        assert _create_provider().validate_model() is False

    assert caught.value.status_code == 401
    for text in (str(caught.value), caplog.text):
        assert "test-key" not in text
        assert "body-detail" not in text


def test_notice_names_what_the_endpoint_leaves_out() -> None:
    provider = _create_provider()
    no_usage = {"choices": _COMPLETION["choices"]}
    with _serve(httpx.Response(404), httpx.Response(200, json=no_usage)):
        provider.check_model()

    assert "CUSTOM_CONTEXT_TOKENS" in (provider.model_selection_notice or "")
    assert "cannot compact" in (provider.model_selection_notice or "")

    provider = _create_provider(context_tokens=128_000)
    with _serve(httpx.Response(404)):
        provider.check_model()
    assert provider.model_selection_notice is None


def _stream(*chunks: Dict[str, Any]) -> httpx.Response:
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    return httpx.Response(200, content="".join([*lines, "data: [DONE]\n\n"]).encode())


def test_streamed_content_parts_match_the_complete_reply() -> None:
    parts = [
        {"type": "text", "text": "Hello"},
        ", ",
        {"type": "image_url", "image_url": {"url": "https://example.org"}},
        {"content": "world"},
        "!",
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["stream"]:
            return _stream(
                {"choices": [{"delta": {"content": parts[:2]}}]},
                {"choices": [{"delta": {"content": parts[2:3]}}]},
                {"choices": [{"delta": {"content": parts[3]}}]},
                {"choices": [{"delta": {"content": "!"}, "finish_reason": "length"}]},
                {"choices": [], "usage": _COMPLETION["usage"]},
            )
        choice = {"message": {"content": parts}, "finish_reason": "length"}
        return httpx.Response(200, json={**_COMPLETION, "choices": [choice]})

    provider = _create_provider()
    prompt = [Message(role="user", content="hello")]
    deltas: List[str] = []
    with _Server(respond):
        plain = asyncio.run(provider.complete(prompt))
        streamed = asyncio.run(provider.complete(prompt, on_delta=deltas.append))

    assert deltas == ["Hello, ", "world", "!"]
    assert streamed.content == "Hello, world!"
    assert streamed == plain


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "usage",
    [
        "n/a",
        [1, 2],
        {"prompt_tokens": "unknown"},
        {"completion_tokens": -1},
        {"prompt_tokens": 12, "completion_tokens": "n/a"},
        {"prompt_tokens": -1, "completion_tokens": 3},
        {"total_tokens": 0.5},
        {"prompt_tokens": True},
    ],
)
def test_unusable_usage_preserves_the_reply(streaming: bool, usage: Any) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["stream"]:
            return _stream(
                {"choices": [{"delta": {"content": "Hi"}}]}, {"usage": usage}
            )
        return httpx.Response(200, json={**_COMPLETION, "usage": usage})

    deltas: List[str] = []
    with _Server(respond) as server:
        response = asyncio.run(
            _create_provider().complete(
                [Message(role="user", content="hello")],
                on_delta=deltas.append if streaming else None,
            )
        )

    assert response.content == "Hi"
    assert response.usage is None
    assert deltas == (["Hi"] if streaming else [])
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "details", ["n/a", ["unknown"], {"cached_tokens": -1, "cache_write_tokens": "?"}]
)
def test_invalid_cache_details_keep_measured_usage(details: Any) -> None:
    usage = {
        "prompt_tokens": "12",
        "completion_tokens": 3,
        "prompt_tokens_details": details,
    }
    response = _create_provider()._parse_completion_response(
        {**_COMPLETION, "usage": usage}
    )

    assert response.content == "Hi"
    assert response.usage is not None
    assert response.usage.prompt_tokens == 12
    assert response.usage.total_tokens == 15
    assert not response.usage.cache_reported
    assert response.usage.cache_creation_tokens == 0


def test_invalid_prompt_count_preserves_a_reported_total_and_cache_hit() -> None:
    usage = {
        "prompt_tokens": "unknown",
        "completion_tokens": 3,
        "total_tokens": 20,
        "prompt_tokens_details": {"cached_tokens": 5},
    }
    response = _create_provider()._parse_completion_response(
        {**_COMPLETION, "usage": usage}
    )

    assert response.usage is not None
    assert response.usage.prompt_tokens == 0
    assert response.usage.completion_tokens == 3
    assert response.usage.total_tokens == 20
    assert response.usage.cache_reported
    assert response.usage.cache_read_tokens == 5


@pytest.mark.parametrize(
    "usage",
    [
        "unavailable",
        {"prompt_tokens": None, "completion_tokens": None},
        {"completion_tokens": 12},
        {"total_tokens": 15},
        {"prompt_tokens": 0, "completion_tokens": 0},
    ],
)
def test_setup_warns_without_a_usable_prompt_count(usage: Any) -> None:
    provider = _create_provider(context_tokens=8000)
    completion = httpx.Response(200, json={**_COMPLETION, "usage": usage})
    with _serve(httpx.Response(404), completion):
        provider.check_model()

    assert "cannot compact" in (provider.model_selection_notice or "")


def test_streaming_retries_once_without_rejected_usage_option() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if "stream_options" in json.loads(request.content):
            return httpx.Response(
                400, json={"error": {"message": "unknown field stream_options"}}
            )
        return _stream({"choices": [{"delta": {"content": "ok"}}]})

    provider = _create_provider()
    deltas: List[str] = []
    prompt = [Message(role="user", content="go")]
    with _Server(respond) as server:
        first = asyncio.run(provider.complete(prompt, on_delta=deltas.append))
        asyncio.run(provider.complete(prompt, on_delta=deltas.append))

    assert (first.content, first.usage) == ("ok", None)
    assert deltas == ["ok", "ok"]
    assert len(server.requests) == 3


def test_streaming_reports_an_unrelated_rejection_without_retrying() -> None:
    error = httpx.Response(400, json={"error": {"message": "context too long"}})
    with _Server(lambda _: error) as server:
        with pytest.raises(ValueError, match="API error 400: context too long"):
            asyncio.run(
                _create_provider().complete(
                    [Message(role="user", content="go")], on_delta=lambda _: None
                )
            )

    assert len(server.requests) == 1


def _create_credentials() -> CredentialManager:
    return CredentialManager(environment={}, persistent_store=MemorySecretStore())


def _create_config(**overrides: Any) -> ConfigManager:
    settings = {
        "CUSTOM_BASE_URL": f"{_URL}/",
        "DEFAULT_CUSTOM_MODEL": "model-a",
        "CUSTOM_CONTEXT_TOKENS": 128_000,
        "MAX_TIMEOUT_SECONDS": 42,
    }
    return ConfigManager(**{**settings, **overrides})


@pytest.mark.parametrize("name", ["custom", "openai-compatible"])
def test_factory_builds_a_keyless_endpoint(name: str) -> None:
    provider = create_provider_from_name(_create_config(), name, _create_credentials())

    assert type(provider) is OpenAICompatibleProvider
    assert provider.api_key == ""
    assert provider.base_url == _URL
    assert provider.model == "model-a"
    assert provider.timeout_seconds == 42
    assert provider.unverified_endpoint is True
    assert provider.caches_prompt_prefix is False
    assert provider.replays_reasoning is False
    assert asyncio.run(provider.get_max_context_tokens()) == 128_000
    assert normalize_provider_name(name) == "custom"
    assert "custom" in list_providers()


def test_factory_applies_optional_settings() -> None:
    config = _create_config(
        CUSTOM_API_KEY="env-key",
        CUSTOM_CACHES_PROMPT_PREFIX="true",
        CUSTOM_REPLAYS_REASONING="true",
        CUSTOM_ACCEPTS_REASONING_EFFORT="true",
    )
    provider = create_provider_from_name(config, "custom")

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.api_key == "env-key"
    assert provider.caches_prompt_prefix is True
    assert provider.accepts_reasoning_effort is True
    assert provider.replays_reasoning is True


def test_factory_never_sends_a_stored_key_to_another_origin() -> None:
    credentials = _create_credentials()
    credentials.save(custom_credential_spec(_URL), "first-key")

    same = create_provider_from_name(_create_config(), "custom", credentials)
    moved = create_provider_from_name(
        _create_config(CUSTOM_BASE_URL="https://other.example.com/v1"),
        "custom",
        credentials,
    )

    assert same is not None and same.api_key == "first-key"
    assert moved is not None and moved.api_key == ""


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"CUSTOM_BASE_URL": None}, "needs a URL and a model"),
        ({"DEFAULT_CUSTOM_MODEL": None}, "needs a URL and a model"),
        ({"CUSTOM_BASE_URL": "http://api.example.com"}, "must use https://"),
    ],
)
def test_factory_explains_an_unusable_setup(overrides: Any, message: str) -> None:
    with pytest.raises(CustomEndpointConfigError, match=message):
        create_provider_from_name(_create_config(**overrides), "custom")


def test_labels_name_the_custom_host() -> None:
    assert provider_label("claude") == "Anthropic"
    assert provider_label("custom") == "Custom"
    assert provider_label("deepseek", _URL) == "DeepSeek"
    assert active_provider_label(_create_provider()) == "Custom (api.example.com)"
    assert active_provider_label(
        _create_provider(base_url="http://localhost:8000/v1")
    ) == ("Custom (localhost:8000)")
