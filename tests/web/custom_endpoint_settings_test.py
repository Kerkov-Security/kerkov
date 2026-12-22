"""Custom endpoints are set up, saved and selected from the web console."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional
from unittest.mock import patch

import httpx
import pytest

from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR, ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.custom_endpoint import custom_credential_spec
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from tests.web.provider_runtime_test import FakeProvider, request, session

_URL = "https://api.example.com/v1"
_OTHER_URL = "https://other.example.com/v1"
_COMPLETION = {
    "choices": [{"message": {"role": "assistant", "content": "Hi"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}
_SETUP = {"provider": "custom", "base_url": f"{_URL}/", "model": "model-a"}


@pytest.fixture(autouse=True)
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    for name in ("LLM_PROVIDER", "DEFAULT_CUSTOM_MODEL", "CUSTOM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in (
        "CUSTOM_API_KEY",
        "CUSTOM_CONTEXT_TOKENS",
        "CUSTOM_CACHES_PROMPT_PREFIX",
    ):
        monkeypatch.delenv(name, raising=False)
    return path


class _Server:
    """An endpoint without `/models` unless a catalog is given."""

    def __init__(self) -> None:
        self.catalog: Optional[dict[str, Any]] = None
        self.catalog_error: Optional[httpx.Response | httpx.TimeoutException] = None
        self.key: Optional[str] = None
        self.completion: Callable[[], httpx.Response] = lambda: httpx.Response(
            200, json=_COMPLETION
        )
        self.requests: list[httpx.Request] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        sent = request.headers.get("Authorization")
        if self.key is not None and sent != f"Bearer {self.key}":
            return httpx.Response(401, json={"error": {"message": f"bad {sent}"}})
        if request.url.path.endswith("/models"):
            if isinstance(self.catalog_error, httpx.TimeoutException):
                raise self.catalog_error
            if self.catalog_error is not None:
                return self.catalog_error
            if self.catalog is None:
                return httpx.Response(404)
            return httpx.Response(200, json=self.catalog)
        return self.completion()


@pytest.fixture
def server():
    result = _Server()
    original = httpx.Client
    with patch(
        "kerkov.providers.openai_compatible.httpx.Client",
        side_effect=lambda **kwargs: original(
            **kwargs, transport=httpx.MockTransport(result.respond)
        ),
    ):
        yield result


def _custom_row(event: dict[str, Any]) -> dict[str, Any]:
    (row,) = [row for row in event["payload"]["providers"] if row["id"] == "custom"]
    return row


@pytest.mark.asyncio
async def test_setup_without_a_catalog_saves_selects_and_labels_the_endpoint(
    session: WebKerkovSession, server: _Server, settings_file
) -> None:
    server.key = "sk-private"
    row = _custom_row(await request(session, "settings"))
    assert (row["auth_kind"], row["configured"]) == ("endpoint", False)

    event = await request(
        session,
        "configure",
        **_SETUP,
        api_key="sk-private",
        context_tokens=200_000,
        caches_prompt_prefix=True,
        persist=True,
    )

    assert event["type"] == "provider.configured"
    assert event["payload"]["persisted"] is True
    assert event["payload"]["base_url"] == _URL
    assert event["payload"]["models"] == ["model-a"]
    assert event["payload"]["has_key"] is True
    assert event["payload"]["label"] == "Custom (api.example.com)"
    assert json.loads(settings_file.read_text()) == {
        "CUSTOM_BASE_URL": _URL,
        "DEFAULT_CUSTOM_MODEL": "model-a",
        "CUSTOM_CONTEXT_TOKENS": "200000",
        "CUSTOM_CACHES_PROMPT_PREFIX": "true",
    }
    assert session.credentials.get(custom_credential_spec(_URL)) == "sk-private"

    settings = await request(session, "settings")
    row = _custom_row(settings)
    assert (row["base_url"], row["model"]) == (_URL, "model-a")
    assert (row["context_tokens"], row["has_key"]) == (200_000, True)
    assert row["caches_prompt_prefix"] is True
    listed = _custom_row(await request(session, "catalog"))
    assert listed["label"] == "Custom (api.example.com)"
    assert listed["endpoint"] == _URL
    assert listed["configured"] is True

    switched = await request(session, "switch", provider="custom", model="typed-model")
    assert switched["payload"]["active"] == {
        "provider": "custom",
        "model": "typed-model",
        "label": "Custom (api.example.com)",
        "endpoint": _URL,
    }
    assert session.provider is not None
    assert await session.provider.get_max_context_tokens() == 200_000
    assert session.provider.caches_prompt_prefix is True
    assert "sk-private" not in str([event, settings, listed, switched])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure, cause",
    [
        (httpx.Response(500, text="private body"), "HTTP 500"),
        (httpx.Response(401, text="private body"), "HTTP 401"),
        (httpx.Response(200, text="private body"), "unreadable model list"),
        (httpx.ReadTimeout("private body"), "timed out"),
    ],
)
async def test_custom_picker_checks_typed_model_when_catalog_fails(
    session: WebKerkovSession,
    server: _Server,
    failure: httpx.Response | httpx.TimeoutException,
    cause: str,
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    original = session.provider
    server.catalog_error = failure
    server.requests.clear()

    listing = await request(session, "models", provider="custom")

    assert listing["type"] == "provider.models"
    assert listing["payload"]["models"] == ["model-a"]
    assert listing["payload"]["selected_model"] == "model-a"
    assert cause in listing["payload"]["warning"]
    assert "private body" not in str(listing)
    assert session.provider is original
    assert [r.method for r in server.requests] == ["GET"]

    switched = await request(session, "switch", provider="custom", model="typed-id")

    assert switched["type"] == "provider.changed"
    assert switched["payload"]["active"]["model"] == "typed-id"
    assert session.provider is not None
    assert await session.provider.get_max_context_tokens() == 8_000
    assert [r.method for r in server.requests] == ["GET", "POST"]
    checks = [json.loads(r.content) for r in server.requests if r.method == "POST"]
    assert len(checks) == 1
    assert checks[0]["model"] == "typed-id"
    assert checks[0]["messages"] == [{"role": "user", "content": "Hi"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [None, {"data": []}, {"data": [{"id": "other"}]}])
async def test_custom_picker_keeps_an_unlisted_active_model(
    session: WebKerkovSession, server: _Server, catalog: Optional[dict[str, Any]]
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    await request(session, "switch", provider="custom", model="typed-id")
    server.catalog = catalog

    listing = await request(session, "models", provider="custom")

    assert listing["payload"]["selected_model"] == "typed-id"
    assert listing["payload"]["models"].count("typed-id") == 1
    assert "model-a" in listing["payload"]["models"]
    assert "warning" not in listing["payload"]


@pytest.mark.asyncio
async def test_custom_picker_reserves_room_for_active_model_in_full_catalog(
    session: WebKerkovSession, server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kerkov.web.runtime.providers.MAX_MODEL_COUNT", 2)
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    await request(session, "switch", provider="custom", model="typed-id")
    server.catalog = {"data": [{"id": "model-a"}, {"id": "other"}]}

    listing = await request(session, "models", provider="custom")

    assert listing["payload"]["selected_model"] == "typed-id"
    assert listing["payload"]["models"] == ["typed-id", "model-a"]


@pytest.mark.asyncio
async def test_custom_picker_preserves_active_id_and_refreshes_after_failure(
    session: WebKerkovSession, server: _Server
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    await request(session, "switch", provider="custom", model="typed-id")
    server.catalog_error = httpx.ReadTimeout("no reply")

    listing = await request(session, "models", provider="custom")
    assert listing["payload"]["models"] == ["typed-id", "model-a"]
    assert listing["payload"]["selected_model"] == "typed-id"

    server.catalog_error = None
    server.catalog = {"data": [{"id": "other", "max_model_len": 4_096}]}
    refreshed = await request(session, "models", provider="custom")
    assert "warning" not in refreshed["payload"]
    assert refreshed["payload"]["selected_model"] == "typed-id"
    assert "other" in refreshed["payload"]["models"]
    await request(session, "switch", provider="custom", model="other")
    assert session.provider is not None
    assert await session.provider.get_max_context_tokens() == 4_096


@pytest.mark.asyncio
async def test_catalog_failure_and_active_model_stay_with_their_endpoint(
    session: WebKerkovSession, server: _Server
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    await request(session, "switch", provider="custom", model="old-id")
    server.catalog_error = httpx.Response(500)
    await request(session, "models", provider="custom")

    server.catalog_error = None
    other = {**_SETUP, "base_url": _OTHER_URL}
    await request(session, "configure", **other, context_tokens=8_000, persist=False)
    server.catalog = {"data": [{"id": "new-id", "max_model_len": 2_048}]}
    await request(session, "switch", provider="custom", model="new-id")
    assert session.provider is not None
    assert await session.provider.get_max_context_tokens() == 2_048

    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    server.requests.clear()
    server.catalog_error = httpx.Response(500)
    listing = await request(session, "models", provider="custom")

    assert listing["payload"]["models"] == ["model-a"]
    assert listing["payload"]["selected_model"] == "model-a"
    assert [r.method for r in server.requests] == ["GET"]


@pytest.mark.asyncio
async def test_failed_custom_check_after_catalog_error_keeps_current_provider(
    session: WebKerkovSession, server: _Server
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=False)
    original = session.provider
    server.catalog_error = httpx.Response(500)
    server.completion = lambda: httpx.Response(404, text="private body")
    server.requests.clear()

    event = await request(session, "switch", provider="custom", model="unknown")

    assert event["type"] == "provider.selection_error"
    assert "private body" not in str(event)
    assert session.provider is original
    assert [r.method for r in server.requests] == ["GET", "POST"]


@pytest.mark.asyncio
async def test_testing_an_endpoint_saves_nothing(
    session: WebKerkovSession, server: _Server, settings_file
) -> None:
    server.catalog = {"data": [{"id": "model-a", "max_model_len": 131_072}]}

    event = await request(session, "test", **_SETUP)

    assert event["type"] == "provider.tested"
    assert event["payload"]["context_tokens"] == 131_072
    assert session.config.custom_base_url is None
    assert not settings_file.exists()


@pytest.mark.asyncio
async def test_setup_for_this_session_only_is_not_saved(
    session: WebKerkovSession, server: _Server, settings_file
) -> None:
    event = await request(
        session, "configure", **_SETUP, context_tokens=8_000, persist=False
    )

    assert event["payload"]["persisted"] is False
    assert session.config.custom_base_url == _URL
    assert not settings_file.exists()

    default = await request(session, "default", provider="custom", model="model-a")
    assert default["type"] == "provider.selection_error"
    assert "Save for future sessions" in default["payload"]["detail"]


@pytest.mark.asyncio
async def test_saved_endpoint_can_become_the_default_with_a_typed_model(
    session: WebKerkovSession, server: _Server, settings_file
) -> None:
    await request(session, "configure", **_SETUP, context_tokens=8_000, persist=True)

    event = await request(session, "default", provider="custom", model="typed-model")

    assert event["type"] == "provider.default_saved"
    saved = json.loads(settings_file.read_text())
    assert saved["LLM_PROVIDER"] == "custom"
    assert saved["DEFAULT_CUSTOM_MODEL"] == "typed-model"
    settings = await request(session, "settings")
    assert settings["payload"]["default"] == {
        "provider": "custom",
        "model": "typed-model",
    }


@pytest.mark.asyncio
async def test_another_server_never_receives_the_stored_key(
    session: WebKerkovSession, server: _Server
) -> None:
    await request(
        session,
        "configure",
        **_SETUP,
        api_key="sk-private",
        context_tokens=8_000,
        persist=True,
    )
    server.requests.clear()

    event = await request(
        session, "test", **{**_SETUP, "base_url": _OTHER_URL}, context_tokens=8_000
    )

    assert event["type"] == "provider.tested"
    assert server.requests
    assert all("Authorization" not in sent.headers for sent in server.requests)

    server.requests.clear()
    await request(session, "test", **_SETUP, context_tokens=8_000)
    assert {sent.headers["Authorization"] for sent in server.requests} == {
        "Bearer sk-private"
    }


@pytest.fixture
def env_key_session(tmp_path, monkeypatch):
    """A session whose environment sets `CUSTOM_API_KEY` for `_URL`."""
    credentials = CredentialManager(
        environment={"CUSTOM_API_KEY": "env-key"},
        persistent_store=MemorySecretStore(),
    )
    monkeypatch.setattr(
        "kerkov.web.runtime.session.get_credential_manager", lambda: credentials
    )
    web = WebKerkovSession(
        WebEventBus(),
        config=ConfigManager(
            CUSTOM_BASE_URL=_URL,
            CUSTOM_API_KEY="env-key",
            DEFAULT_CUSTOM_MODEL="model-a",
            KB_ENABLED=False,
            EXECUTION_ENABLED=False,
            WORKSPACE_DIR=str(tmp_path / "workspaces"),
            USER_APPROVALS_PATH=str(tmp_path / "approvals.yaml"),
            HTTP_PROFILES_PATH=str(tmp_path / "missing-http-profiles.yaml"),
            codex_state_path=str(tmp_path / "codex-auth.json"),
        ),
    )
    web.provider_manager.set_provider(FakeProvider())
    yield web
    web.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["test", "configure"])
async def test_a_blank_key_field_never_sends_the_environment_key_elsewhere(
    env_key_session: WebKerkovSession, server: _Server, operation: str
) -> None:
    other = {**_SETUP, "base_url": _OTHER_URL}

    event = await request(env_key_session, operation, **other, context_tokens=8_000)

    assert event["type"] in {"provider.tested", "provider.configured"}
    assert event["payload"].get("has_key", False) is False
    assert server.requests
    assert all("Authorization" not in sent.headers for sent in server.requests)
    assert (
        env_key_session.credentials.get(
            custom_credential_spec(_OTHER_URL), environment=False
        )
        is None
    )

    server.requests.clear()
    await request(env_key_session, "test", **_SETUP, context_tokens=8_000)
    assert {sent.headers["Authorization"] for sent in server.requests} == {
        "Bearer env-key"
    }


@pytest.mark.asyncio
async def test_failures_say_why_without_exposing_the_key(
    session: WebKerkovSession, server: _Server, settings_file
) -> None:
    missing_window = await request(session, "configure", **_SETUP)
    assert "context window" in missing_window["payload"]["detail"]

    server.key = "right"
    rejected = await request(
        session, "configure", **_SETUP, api_key="sk-wrong", context_tokens=8_000
    )
    assert rejected["type"] == "provider.selection_error"
    assert "HTTP 401" in rejected["payload"]["detail"]
    assert "sk-wrong" not in str(rejected)

    server.key = None
    server.completion = lambda: httpx.Response(404, json={"error": "no model"})
    unknown = await request(session, "configure", **_SETUP, context_tokens=8_000)
    assert "HTTP 404" in unknown["payload"]["detail"]

    assert session.config.custom_base_url is None
    assert not settings_file.exists()


@pytest.mark.asyncio
async def test_missing_usage_is_reported(
    session: WebKerkovSession, server: _Server
) -> None:
    server.completion = lambda: httpx.Response(
        200, json={"choices": _COMPLETION["choices"]}
    )

    event = await request(session, "test", **_SETUP, context_tokens=8_000)

    assert "does not report token usage" in event["payload"]["warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values, detail",
    [
        ({"base_url": "http://api.example.com/v1"}, "must use https://"),
        ({"base_url": "https://u:p@api.example.com/v1"}, "must not contain"),
        ({"base_url": None}, "valid endpoint URL"),
        ({"model": ""}, "valid model ID"),
        ({"model": "has space"}, "valid model ID"),
        ({"context_tokens": 0}, "whole number"),
        ({"context_tokens": "8000"}, "whole number"),
        ({"context_tokens": True}, "whole number"),
        ({"caches_prompt_prefix": "yes"}, "prompt caching"),
        ({"unexpected": "x"}, "Unsupported provider settings field"),
    ],
)
async def test_invalid_input_is_refused_before_any_request(
    session: WebKerkovSession, server: _Server, values, detail
) -> None:
    event = await request(session, "configure", **{**_SETUP, **values})

    assert event["type"] == "provider.selection_error"
    assert detail in event["payload"]["detail"]
    assert server.requests == []


@pytest.mark.asyncio
async def test_endpoint_fields_are_refused_for_other_providers(
    session: WebKerkovSession,
) -> None:
    event = await request(session, "test", provider="gemini", model="x")
    assert "Unsupported provider settings field" in event["payload"]["detail"]

    event = await request(session, "test", provider="gemini", base_url=_URL)
    assert "Only Ollama and custom endpoints" in event["payload"]["detail"]
