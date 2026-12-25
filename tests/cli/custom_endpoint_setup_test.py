"""Interactive setup of a custom OpenAI-compatible endpoint."""

import asyncio
import json
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from rich.console import Console

from kerkov.cli.custom_endpoint_setup import (
    TYPE_MODEL_ID,
    CustomEndpoint,
    CustomEndpointSetup,
    parse_token_count,
)
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.credentials_message import CredentialsMessage
from kerkov.cli.messages.logout_message import LogoutMessage
from kerkov.cli.messages.model_info_message import ModelInfoMessage
from kerkov.cli.messages.switch_model_message import SwitchModelMessage
from kerkov.core import config_manager
from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR, ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.custom_endpoint import custom_credential_spec
from kerkov.core.session.reasoning_effort_manager import ReasoningEffortManager
from kerkov.providers import create_provider_from_name
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.providers.provider_manager import ProviderManager

_URL = "https://api.example.com/v1"
_OTHER_URL = "https://other.example.com/v1"
_COMPLETION = {
    "choices": [{"message": {"role": "assistant", "content": "Hi"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def user_settings_path(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for name in list(config_manager.os.environ):
        if name.startswith("CUSTOM_") or name in (
            "LLM_PROVIDER",
            "DEFAULT_CUSTOM_MODEL",
        ):
            monkeypatch.delenv(name)
    return path


class _Answers:
    """Scripted input. `None` for a text prompt accepts the offered default."""

    is_watching_for_interrupt = False

    def __init__(self, *answers: Any) -> None:
        self._answers = list(answers)
        self.defaults: List[str] = []
        self.secret_prompts: List[str] = []
        self.messages: List[str] = []
        self.options: List[Dict[str, Any]] = []

    def _next(self) -> Any:
        if not self._answers:
            raise KeyboardInterrupt
        return self._answers.pop(0)

    async def get_text(self, prompt: str = "", *, default: str = "") -> str:
        self.defaults.append(default)
        answer = self._next()
        return default if answer is None else answer

    async def get_secret(self, prompt: str = "") -> str:
        self.secret_prompts.append(prompt)
        return self._next()

    async def choose(self, message, options, *, default=None) -> Optional[str]:
        self.messages.append(message)
        self.options.append(dict(options))
        answer = self._next()
        return default if answer is None else answer


def _create_credentials() -> CredentialManager:
    return CredentialManager(environment={}, persistent_store=MemorySecretStore())


def _serve(handler: Handler, requests: Optional[List[httpx.Request]] = None) -> Any:
    original = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return handler(request)

    return patch(
        "kerkov.providers.openai_compatible.httpx.Client",
        side_effect=lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    )


def _server(models: httpx.Response, completion: Any = None) -> Handler:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return models
        return completion or httpx.Response(200, json=_COMPLETION)

    return respond


def _run_setup(
    answers: _Answers,
    handler: Handler,
    *,
    credentials: Optional[CredentialManager] = None,
    config: Optional[ConfigManager] = None,
    requests: Optional[List[httpx.Request]] = None,
) -> tuple[CustomEndpoint, str]:
    output = StringIO()
    setup = CustomEndpointSetup(
        answers,  # type: ignore[arg-type]
        Console(file=output, color_system=None, width=200),
        credentials or _create_credentials(),
        config or ConfigManager(),
    )
    with _serve(handler, requests):
        return asyncio.run(setup.run()), output.getvalue()


def test_keyless_server_with_a_catalog_needs_few_answers() -> None:
    catalog = {"data": [{"id": "llama", "max_model_len": 131_072}, {"id": "qwen"}]}
    answers = _Answers("http://localhost:8000/v1/", "", "llama", None, None)

    endpoint, _ = _run_setup(answers, _server(httpx.Response(200, json=catalog)))

    assert endpoint == CustomEndpoint("http://localhost:8000/v1", "llama", 131_072)
    assert list(answers.options[0]) == ["llama", "qwen", TYPE_MODEL_ID]


@pytest.mark.parametrize(
    "models", [httpx.Response(404), httpx.Response(200, json={"data": []})]
)
def test_missing_or_empty_catalog_accepts_a_typed_model(models) -> None:
    answers = _Answers(_URL, "key", "bad model", "typed-model", "1,048,576", None)

    endpoint, output = _run_setup(answers, _server(models))

    assert endpoint == CustomEndpoint(_URL, "typed-model", 1_048_576, api_key="key")
    assert answers.messages == ["Does this service cache prompts?"]
    assert "without spaces" in output


def test_model_missing_from_the_catalog_can_be_typed() -> None:
    catalog = {"data": [{"id": "listed"}]}
    answers = _Answers(_URL, "key", TYPE_MODEL_ID, "unlisted", "8000", None)

    endpoint, _ = _run_setup(answers, _server(httpx.Response(200, json=catalog)))

    assert endpoint.model == "unlisted"


def test_context_window_is_required_when_the_server_does_not_report_it() -> None:
    answers = _Answers(_URL, "", "m", "", "lots", "0", "128000", None)

    endpoint, output = _run_setup(answers, _server(httpx.Response(404)))

    assert endpoint.context_tokens == 128_000
    assert output.count("Enter a whole number") == 3


def test_rejected_key_is_asked_for_again_without_retyping_the_url() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != "Bearer good":
            return httpx.Response(401, json={"error": {"message": "bad wrong"}})
        return _server(httpx.Response(200, json={"data": [{"id": "m"}]}))(request)

    answers = _Answers(_URL, "wrong", None, "good", "m", "8000", None)

    endpoint, output = _run_setup(answers, respond)

    assert endpoint.api_key == "good"
    assert answers.defaults[1] == _URL
    assert "HTTP 401" in output and "Check the API key" in output
    assert "wrong" not in output and "good" not in output


def test_failed_model_check_starts_over_instead_of_saving() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/completions":
            return httpx.Response(404)
        return _server(httpx.Response(404))(request)

    answers = _Answers("https://api.example.com", "", "m", _URL, "", "m", "8000", None)

    endpoint, output = _run_setup(answers, respond)

    assert endpoint.base_url == _URL
    assert "usually /v1" in output


def test_unsafe_url_is_refused_before_any_request() -> None:
    requests: List[httpx.Request] = []
    answers = _Answers("http://api.example.com/v1")

    with pytest.raises(KeyboardInterrupt):
        _run_setup(answers, _server(httpx.Response(200)), requests=requests)

    assert requests == []


def test_rerun_offers_saved_values_and_keeps_the_stored_key() -> None:
    credentials = _create_credentials()
    credentials.save(custom_credential_spec(_URL), "stored")
    config = ConfigManager(
        CUSTOM_BASE_URL=_URL, DEFAULT_CUSTOM_MODEL="m", CUSTOM_CONTEXT_TOKENS=64_000
    )
    requests: List[httpx.Request] = []

    endpoint, _ = _run_setup(
        _Answers(None, "", None, None, None),
        _server(httpx.Response(404)),
        credentials=credentials,
        config=config,
        requests=requests,
    )

    assert endpoint == CustomEndpoint(_URL, "m", 64_000)
    assert {request.headers["Authorization"] for request in requests} == {
        "Bearer stored"
    }


def test_new_url_never_receives_the_previous_endpoint_key_or_model() -> None:
    credentials = _create_credentials()
    credentials.save(custom_credential_spec(_URL), "stored")
    config = ConfigManager(
        CUSTOM_BASE_URL=_URL, DEFAULT_CUSTOM_MODEL="m", CUSTOM_CONTEXT_TOKENS=64_000
    )
    requests: List[httpx.Request] = []
    answers = _Answers(_OTHER_URL, "", "n", "8000", None)

    _run_setup(
        answers,
        _server(httpx.Response(404)),
        credentials=credentials,
        config=config,
        requests=requests,
    )

    assert requests
    assert all("Authorization" not in request.headers for request in requests)
    assert answers.defaults == [_URL, "", ""]


def _create_credentials_with_environment_key(
    stored: Optional[str],
) -> CredentialManager:
    """`CUSTOM_API_KEY` in the environment, plus a key kept for `_OTHER_URL`."""
    store = MemorySecretStore()
    if stored:
        store.set(custom_credential_spec(_OTHER_URL).key, stored)
    return CredentialManager(
        environment={"CUSTOM_API_KEY": "env-key"}, persistent_store=store
    )


@pytest.mark.parametrize(
    "url, stored, expected",
    [
        (_URL, None, {"Bearer env-key"}),
        (_OTHER_URL, None, None),
        (_OTHER_URL, "other-key", {"Bearer other-key"}),
    ],
)
def test_the_environment_key_reaches_only_its_configured_origin(
    url, stored, expected
) -> None:
    credentials = _create_credentials_with_environment_key(stored)
    config = ConfigManager(CUSTOM_BASE_URL=_URL, CUSTOM_API_KEY="env-key")
    requests: List[httpx.Request] = []

    _run_setup(
        _Answers(url, "", "n", "8000", None),
        _server(httpx.Response(404)),
        credentials=credentials,
        config=config,
        requests=requests,
    )

    assert requests
    sent = {request.headers.get("Authorization") for request in requests}
    assert sent == (expected or {None})


@pytest.mark.parametrize(
    "environment, settings, stored, expected",
    [
        ({"CUSTOM_BASE_URL": _URL}, {}, None, "env-key"),
        # Setup saved another URL; the environment's key stays with its own.
        ({}, {"CUSTOM_BASE_URL": _OTHER_URL}, None, ""),
        ({}, {"CUSTOM_BASE_URL": _OTHER_URL}, "other-key", "other-key"),
    ],
)
def test_startup_sends_the_environment_key_only_to_its_configured_origin(
    monkeypatch, user_settings_path, environment, settings, stored, expected
) -> None:
    environment = {**environment, "CUSTOM_API_KEY": "env-key"}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    user_settings_path.write_text(
        json.dumps({**settings, "DEFAULT_CUSTOM_MODEL": "m"}), encoding="utf-8"
    )
    credentials = _create_credentials_with_environment_key(stored)

    provider = create_provider_from_name(
        config_manager.load_config(), "custom", credentials
    )

    assert provider is not None
    assert provider.api_key == expected


@pytest.mark.parametrize(
    "saved_url, saved, expected_default",
    [(_URL, True, "yes"), (_URL, False, "no"), (_OTHER_URL, True, "no")],
)
def test_prompt_caching_is_offered_as_saved_only_for_the_same_url(
    saved_url, saved, expected_default
) -> None:
    config = ConfigManager(
        CUSTOM_BASE_URL=saved_url,
        DEFAULT_CUSTOM_MODEL="m",
        CUSTOM_CACHES_PROMPT_PREFIX=saved,
    )
    defaults: List[Optional[str]] = []
    answers = _Answers(_URL, "", "m", "8000", None)
    choose = answers.choose

    async def record_default(message, options, *, default=None):
        defaults.append(default)
        return await choose(message, options, default=default)

    answers.choose = record_default  # type: ignore[method-assign]

    endpoint, output = _run_setup(answers, _server(httpx.Response(404)), config=config)

    assert defaults == [expected_default]
    assert endpoint.caches_prompt_prefix is (expected_default == "yes")
    assert "findings ledger last" in output


def test_missing_usage_is_reported_during_setup() -> None:
    completion = httpx.Response(200, json={"choices": _COMPLETION["choices"]})
    answers = _Answers(_URL, "", "m", "8000", None)

    _, output = _run_setup(answers, _server(httpx.Response(404), completion))

    assert "does not report token usage" in output
    assert "CUSTOM_CONTEXT_TOKENS" not in output


@pytest.mark.parametrize(
    "value, expected",
    [("128000", 128_000), (" 128,000 ", 128_000), ("1_000", 1_000)]
    + [(value, None) for value in ("", "0", "-5", "1.5", "128k", "²")],
)
def test_token_counts(value: str, expected: Optional[int]) -> None:
    assert parse_token_count(value) == expected


def _create_cli(answers: _Answers) -> tuple[KerkovCLI, StringIO]:
    output = StringIO()
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.console = Console(file=output, color_system=None, width=200)
    cli.credentials = _create_credentials()
    cli.config = config_manager.get_config(reload=True)
    cli.provder_manager = ProviderManager(cli.config, cli.credentials)
    cli.reasoning_effort_manager = ReasoningEffortManager()
    cli.input_manager = answers  # type: ignore[assignment]
    cli._reconfigure_context_for_provider = AsyncMock()  # type: ignore[method-assign]
    return cli, output


def test_activation_saves_settings_but_never_the_key(user_settings_path) -> None:
    cli, output = _create_cli(_Answers(_URL, "sk-secret", "m", "128000", "yes"))

    with _serve(_server(httpx.Response(404))):
        assert asyncio.run(cli.activate_provider_interactive("openai-compatible"))

    assert json.loads(user_settings_path.read_text()) == {
        "CUSTOM_BASE_URL": _URL,
        "DEFAULT_CUSTOM_MODEL": "m",
        "CUSTOM_CONTEXT_TOKENS": "128000",
        "CUSTOM_CACHES_PROMPT_PREFIX": "true",
        "LLM_PROVIDER": "custom",
    }
    assert cli.credentials.get(custom_credential_spec(_URL)) == "sk-secret"
    assert "Switched provider to Custom (api.example.com)" in output.getvalue()
    assert "sk-secret" not in output.getvalue()

    # The next start reads the saved setup back.
    restarted, _ = _create_cli(_Answers())
    restarted.credentials.save(custom_credential_spec(_URL), "sk-secret")
    with _serve(_server(httpx.Response(404))):
        asyncio.run(restarted._initialize_provider())
    provider = restarted.provder_manager.provider
    assert provider is not None
    assert (provider.model, provider.api_key) == ("m", "sk-secret")
    assert asyncio.run(provider.get_max_context_tokens()) == 128_000
    assert provider.caches_prompt_prefix is True


def test_cancelled_setup_changes_nothing(user_settings_path) -> None:
    cli, output = _create_cli(_Answers(_URL, "sk-secret"))

    with _serve(_server(httpx.Response(404))):
        assert not asyncio.run(cli.activate_provider_interactive("custom"))

    assert not user_settings_path.exists()
    assert cli.credentials.get(custom_credential_spec(_URL)) is None
    assert cli.provder_manager.provider is None
    assert "cancelled" in output.getvalue()


def test_activation_warns_when_the_environment_overrides_the_setup(monkeypatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", " OpenAI-Compatible ")
    monkeypatch.setenv("DEFAULT_CUSTOM_MODEL", "from-env")
    cli, output = _create_cli(_Answers(_URL, "", "m", "128000", None))

    with _serve(_server(httpx.Response(404))):
        assert asyncio.run(cli.activate_provider_interactive("custom"))

    assert cli.provder_manager.provider.model == "m"
    assert "DEFAULT_CUSTOM_MODEL in the environment" in output.getvalue()
    assert "LLM_PROVIDER in the environment" not in output.getvalue()


@pytest.mark.parametrize(
    "environment, message",
    [
        ({}, "needs a URL and a model"),
        (
            {"CUSTOM_BASE_URL": "http://api.example.com", "DEFAULT_CUSTOM_MODEL": "m"},
            "must use https://",
        ),
        (
            {"CUSTOM_BASE_URL": _URL, "DEFAULT_CUSTOM_MODEL": "m"},
            "Custom (api.example.com) could not be reached",
        ),
    ],
)
def test_startup_enters_setup_mode(monkeypatch, environment, message) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "custom")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    cli, output = _create_cli(_Answers())

    with _serve(_server(httpx.Response(503))):
        asyncio.run(cli._initialize_provider())

    assert cli.provder_manager.provider is None
    assert message in output.getvalue()


@pytest.mark.parametrize(
    "alias,expected",
    [
        (" OpenAI-Compatible ", "custom"),
        ("claude", "anthropic"),
        ("openai-codex", "codex"),
    ],
)
def test_picker_preselects_the_configured_alias_without_an_active_provider(
    alias: str, expected: str, monkeypatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", alias)
    answers = _Answers(None)
    cli, _ = _create_cli(answers)

    assert asyncio.run(cli.select_provider_interactive()) == expected
    assert expected in answers.options[0]


def test_picker_shows_the_configured_host(monkeypatch) -> None:
    answers = _Answers("custom", "custom")
    cli, _ = _create_cli(answers)
    asyncio.run(cli.select_provider_interactive())
    monkeypatch.setenv("CUSTOM_BASE_URL", _URL)
    asyncio.run(cli.select_provider_interactive())

    assert answers.options[0]["custom"] == "Custom — any OpenAI-compatible URL"
    assert answers.options[1]["custom"] == "Custom (api.example.com) — configured"


def test_credential_commands_manage_the_configured_endpoint_key(monkeypatch) -> None:
    cli, output = _create_cli(_Answers("remove"))
    cli.prompt_for_credential = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(value="sk-secret", persist=True)
    )
    cli.current_provider_name = MagicMock(  # type: ignore[method-assign]
        return_value=None
    )

    asyncio.run(CredentialsMessage("set", "custom").execute(cli))
    assert "No custom endpoint is set up" in output.getvalue()
    cli.prompt_for_credential.assert_not_awaited()

    monkeypatch.setenv("CUSTOM_BASE_URL", _URL)
    spec = custom_credential_spec(_URL)
    asyncio.run(CredentialsMessage("set", "custom").execute(cli))
    assert cli.credentials.get(spec) == "sk-secret"
    asyncio.run(CredentialsMessage().execute(cli))
    assert "custom: configured" in output.getvalue()

    asyncio.run(LogoutMessage("openai-compatible").execute(cli))
    assert cli.credentials.get(spec) is None
    assert "sk-secret" not in output.getvalue()


@pytest.mark.parametrize(
    "environment, settings, listed",
    [
        ({"CUSTOM_BASE_URL": _URL}, {}, "custom: configured (environment)"),
        # The key is never sent to a URL saved by setup, so it is not listed.
        ({}, {"CUSTOM_BASE_URL": _URL}, "custom: not configured"),
    ],
)
def test_credential_commands_count_the_environment_key_only_for_its_origin(
    monkeypatch, user_settings_path, environment, settings, listed
) -> None:
    for name, value in {**environment, "CUSTOM_API_KEY": "env-key"}.items():
        monkeypatch.setenv(name, value)
    user_settings_path.write_text(json.dumps(settings), encoding="utf-8")
    cli, output = _create_cli(_Answers())
    cli.credentials = CredentialManager(persistent_store=MemorySecretStore())
    cli.current_provider_name = MagicMock(  # type: ignore[method-assign]
        return_value=None
    )

    asyncio.run(CredentialsMessage().execute(cli))
    asyncio.run(CredentialsMessage("remove", "custom").execute(cli))

    assert listed in output.getvalue()
    still_supplied = "CUSTOM_API_KEY is still supplied" in output.getvalue()
    assert still_supplied == bool(environment)


@pytest.mark.parametrize(
    "catalog, model", [(None, "unlisted"), ([], "auto"), ([{"id": "listed"}], "other")]
)
def test_model_picker_checks_a_typed_id_without_resending_history(
    catalog: Optional[List[Dict[str, str]]], model: str, user_settings_path: Path
) -> None:
    answers = _Answers(TYPE_MODEL_ID, "bad id", model)
    cli, output = _create_cli(answers)
    provider = OpenAICompatibleProvider(
        "",
        _URL,
        "current",
        provider_name="custom",
        unverified_endpoint=True,
        context_tokens=8192,
    )
    cli.provder_manager.set_provider(provider)
    cli.provder_manager.agent_routing_enabled = True
    requests: List[httpx.Request] = []
    models = (
        httpx.Response(404)
        if catalog is None
        else httpx.Response(200, json={"data": catalog})
    )
    with _serve(_server(models), requests):
        asyncio.run(ModelInfoMessage().execute(cli))

    assert TYPE_MODEL_ID in answers.options[0]
    assert "without spaces" in output.getvalue()
    assert [r.method for r in requests] == ["GET", "POST"]
    check = json.loads(requests[1].content)
    assert check["model"] == provider.model == model
    assert check["messages"] == [{"role": "user", "content": "Hi"}]
    assert asyncio.run(provider.get_max_context_tokens()) == 8192
    assert not cli.provder_manager.agent_routing_enabled
    assert not user_settings_path.exists()
    cli._reconfigure_context_for_provider.assert_awaited_once()


@pytest.mark.parametrize(
    "status", [500, 401, pytest.param(200, id="unreadable-catalog")]
)
def test_model_picker_still_checks_a_typed_id_after_catalog_failure(
    status: int,
) -> None:
    answers = _Answers(TYPE_MODEL_ID, "alternate")
    cli, output = _create_cli(answers)
    provider = OpenAICompatibleProvider(
        "", _URL, "current", provider_name="custom", unverified_endpoint=True
    )
    cli.provder_manager.set_provider(provider)
    requests: List[httpx.Request] = []
    catalog = httpx.Response(status, text="private body")
    with (
        _serve(_server(catalog), requests),
        patch.object(answers, "choose", wraps=answers.choose) as choose,
    ):
        asyncio.run(ModelInfoMessage().execute(cli))

    cause = "unreadable model list" if status == 200 else f"HTTP {status}"
    assert cause in output.getvalue()
    assert "still type a model ID" in output.getvalue()
    assert "private body" not in output.getvalue()
    assert choose.await_args.kwargs["default"] == "current"
    assert {"current", TYPE_MODEL_ID} <= answers.options[0].keys()
    assert [r.method for r in requests] == ["GET", "POST"]
    check = json.loads(requests[1].content)
    assert check["model"] == provider.model == "alternate"
    assert check["messages"] == [{"role": "user", "content": "Hi"}]
    cli._reconfigure_context_for_provider.assert_awaited_once()


def test_model_picker_can_cancel_typed_entry_after_catalog_timeout() -> None:
    answers = _Answers(TYPE_MODEL_ID)
    cli, output = _create_cli(answers)
    provider = OpenAICompatibleProvider(
        "", _URL, "current", provider_name="custom", unverified_endpoint=True
    )
    cli.provder_manager.set_provider(provider)
    cli.provder_manager.agent_routing_enabled = True
    with (
        patch.object(provider, "list_models", side_effect=asyncio.TimeoutError),
        patch.object(OpenAICompatibleProvider, "check_model") as check,
    ):
        asyncio.run(ModelInfoMessage().execute(cli))

    assert "Timed out listing models" in output.getvalue()
    assert "still type a model ID" in output.getvalue()
    assert {"current", TYPE_MODEL_ID} <= answers.options[0].keys()
    check.assert_not_called()
    assert provider.model == "current"
    assert cli.provder_manager.agent_routing_enabled
    cli._reconfigure_context_for_provider.assert_not_awaited()


def test_model_picker_leaves_the_active_model_alone_on_rejection() -> None:
    cli, output = _create_cli(_Answers(TYPE_MODEL_ID, "unknown"))
    provider = OpenAICompatibleProvider(
        "", _URL, "current", provider_name="custom", unverified_endpoint=True
    )
    cli.provder_manager.set_provider(provider)
    cli.provder_manager.agent_routing_enabled = True
    failure = httpx.Response(404, text="not for display")
    with _serve(_server(httpx.Response(404), failure)):
        asyncio.run(ModelInfoMessage().execute(cli))
    assert "HTTP 404" in output.getvalue()
    assert "not for display" not in output.getvalue()
    assert provider.model == "current"
    assert cli.provder_manager.agent_routing_enabled
    cli._reconfigure_context_for_provider.assert_not_awaited()


def test_a_direct_model_switch_keeps_the_catalog_window_from_setup() -> None:
    catalog = {
        "data": [
            {"id": "large", "max_model_len": 131_072},
            {"id": "small", "max_model_len": 32_768},
        ]
    }
    cli, _ = _create_cli(_Answers(_URL, "", "large", None, None))

    with _serve(_server(httpx.Response(200, json=catalog))):
        assert asyncio.run(cli.activate_provider_interactive("custom"))
    provider = cli.provder_manager.provider
    assert asyncio.run(provider.get_max_context_tokens()) == 131_072

    # No `/models` request: the window must come from the catalog setup read.
    with _serve(lambda request: httpx.Response(500)):
        asyncio.run(SwitchModelMessage("small").execute(cli))

    assert provider.model == "small"
    assert asyncio.run(provider.get_max_context_tokens()) == 32_768


@pytest.mark.parametrize(
    "message", [LogoutMessage("custom"), CredentialsMessage("remove", "custom")]
)
def test_credential_removal_targets_the_active_endpoint(monkeypatch, message) -> None:
    """The environment still names `_URL`; setup switched to `_OTHER_URL`."""
    monkeypatch.setenv("CUSTOM_BASE_URL", _URL)
    monkeypatch.setenv("CUSTOM_API_KEY", "env-key")
    store = MemorySecretStore()
    store.set(custom_credential_spec(_URL).key, "a-key")
    store.set(custom_credential_spec(_OTHER_URL).key, "b-key")
    answers = _Answers("remove")
    cli, output = _create_cli(answers)
    cli.credentials = CredentialManager(
        environment={"CUSTOM_API_KEY": "env-key"}, persistent_store=store
    )
    cli.provder_manager.set_provider(
        OpenAICompatibleProvider(
            api_key="b-key",
            base_url=_OTHER_URL,
            model="m",
            provider_name="custom",
            unverified_endpoint=True,
        )
    )

    asyncio.run(message.execute(cli))

    assert store.get(custom_credential_spec(_OTHER_URL).key) is None
    assert store.get(custom_credential_spec(_URL).key) == "a-key"
    assert cli.provder_manager.provider is None
    assert "other.example.com" in " ".join(answers.messages) + output.getvalue()
    assert "CUSTOM_API_KEY is still supplied" not in output.getvalue()


def test_logout_confirmation_names_the_endpoint_host(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOM_BASE_URL", _URL)
    answers = _Answers("cancel")
    cli, _ = _create_cli(answers)
    cli.credentials.save(custom_credential_spec(_URL), "a-key")
    cli.current_provider_name = MagicMock(  # type: ignore[method-assign]
        return_value=None
    )

    asyncio.run(LogoutMessage("custom").execute(cli))

    assert answers.messages == [
        "Remove local Custom endpoint (api.example.com) credential?"
    ]
    assert cli.credentials.get(custom_credential_spec(_URL)) == "a-key"
