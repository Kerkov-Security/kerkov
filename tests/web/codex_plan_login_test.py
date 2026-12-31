"""The ChatGPT plan sign-in in the web console."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import httpx
import pytest

from kerkov.core.config_manager import load_user_setting, save_user_setting
from kerkov.providers.codex.auth import (
    CodexTokenManager,
    clear_codex_auth_state,
    persist_codex_state,
)
from kerkov.providers.codex.oauth import CodexLoginFlow
from kerkov.providers.codex.plan_auth import (
    CLIENT_ID,
    PLAN_API_URL,
    SCOPE,
    TOKEN_EXPIRES_AT,
    ChatGPTPlanTokenManager,
    load_plan_state,
    plan_is_signed_in,
    plan_state_path,
    save_declined_grant,
    sign_out_of_plan,
)
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from tests.providers.codex_plan_support import (
    ISSUED_CLIENT,
    FakeOpenAI,
    id_token,
    query,
    save_signed_in,
    token_response,
)
from tests.web.codex_login_test import _next, login_session
from tests.web.provider_runtime_test import request, session


@pytest.fixture
def openai(monkeypatch) -> FakeOpenAI:
    monkeypatch.delenv("CODEX_SIGN_IN", raising=False)
    return FakeOpenAI(monkeypatch)


async def _authorize(session, openai, *, callback=None, **claims):
    """Finish a plan sign-in's browser part; returns its task and URL query."""
    session.bus.drain_nowait()
    task = asyncio.create_task(
        session.handle_provider_message(
            {
                "type": "provider.login",
                "request_id": "login-1",
                "provider": "codex",
                "sign_in": "plan",
            }
        )
    )
    ready = await _next(session)
    assert ready["type"] == "provider.login_ready", ready
    assert set(ready["payload"]) == {"request_id", "provider", "url"}
    sent = query(ready["payload"]["url"])
    token = id_token(**{"nonce": sent["nonce"], **claims})
    openai.token_replies = [httpx.Response(200, json=token_response(id_token=token))]
    params = {"code": "auth-code", "state": sent["state"], "client_id": ISSUED_CLIENT}
    async with httpx.AsyncClient(trust_env=False) as client:
        await client.get(sent["redirect_uri"], params={**params, **(callback or {})})
    return task, sent


async def _sign_in(session, openai, **claims):
    """Run a plan sign-in to its last event; returns the authorize URL's query."""
    task, sent = await _authorize(session, openai, **claims)
    await asyncio.wait_for(task, 5)
    events = session.bus.drain_nowait()
    return sent, events


def _codex(rows):
    return next(row for row in rows if row["id"] == "codex")


@pytest.mark.asyncio
async def test_plan_sign_in_selects_the_plan_without_switching(login_session, openai):
    session = login_session
    original = session.provider

    _, events = await _sign_in(session, openai)

    assert [event["type"] for event in events] == [
        "provider.login_committing",
        "provider.configured",
    ]
    assert events[-1]["payload"] == {
        "request_id": "login-1",
        "provider": "codex",
        "persisted": True,
        "first_sign_in": True,
    }
    assert "access-2" not in json.dumps(events)
    assert session.provider is original
    assert load_user_setting("CODEX_SIGN_IN") == "plan"
    assert load_plan_state(plan_state_path(session.config))[CLIENT_ID] == ISSUED_CLIENT
    assert not Path(session.config.codex_state_path).exists()
    candidate = session.providers._build_candidate("codex")
    assert isinstance(candidate, ChatGPTPlanProvider)
    assert candidate.token_manager is session.providers._plan_token_manager

    catalog = await request(session, "catalog")
    row = _codex(catalog["payload"]["providers"])
    assert row["label"] == "Codex (ChatGPT plan)"
    assert row["endpoint"] == PLAN_API_URL
    assert row["configured"] is True


@pytest.mark.asyncio
async def test_a_returning_plan_sign_in_shows_no_welcome(login_session, openai):
    save_signed_in(login_session.config)
    sent, events = await _sign_in(login_session, openai)
    assert sent["client_id"] == ISSUED_CLIENT
    assert "first_sign_in" not in events[-1]["payload"]


@pytest.mark.asyncio
async def test_plan_sign_in_failures_are_explained(login_session, openai):
    _, events = await _sign_in(login_session, openai, nonce="replayed")
    assert events[-1]["type"] == "provider.selection_error"
    assert "does not belong to this sign-in" in events[-1]["payload"]["detail"]
    assert login_session.config.codex_sign_in == "browser"


@pytest.mark.asyncio
async def test_unknown_sign_ins_are_rejected(login_session, openai):
    for operation in ("login", "configure"):
        event = await request(
            login_session, operation, provider="codex", sign_in="other"
        )
        assert event["type"] == "provider.selection_error"
        assert event["payload"]["detail"] == "Unsupported Codex sign-in."


@pytest.mark.asyncio
async def test_returning_to_a_saved_sign_in_keeps_the_token_managers_apart(
    login_session, openai
):
    session = login_session
    persist_codex_state(
        Path(session.config.codex_state_path),
        {"CODEX_ACCESS_TOKEN": "browser-access", "CODEX_ACCOUNT_ID": "account"},
    )
    save_signed_in(session.config)
    browser = session.providers._build_candidate("codex")
    assert type(browser) is CodexProvider

    event = await request(session, "configure", provider="codex", sign_in="plan")
    assert event["type"] == "provider.configured"
    plan = session.providers._build_candidate("codex")
    assert isinstance(plan, ChatGPTPlanProvider)
    assert isinstance(plan.token_manager, ChatGPTPlanTokenManager)
    assert plan.token_manager.ensure_valid_token() == "access-1"

    settings = await request(session, "settings")
    row = _codex(settings["payload"]["providers"])
    assert row["sign_in"] == "plan"
    assert row["signed_in"] == ["browser", "plan"]
    assert row["label"] == row["sign_in_labels"]["plan"] == "Codex (ChatGPT plan)"
    assert row["sign_in_labels"]["browser"] == "Codex"

    await request(session, "configure", provider="codex", sign_in="browser")
    again = session.providers._build_candidate("codex")
    assert type(again.token_manager) is CodexTokenManager
    assert again.token_manager is browser.token_manager
    assert again.access_token == "browser-access"


@pytest.mark.asyncio
async def test_a_browser_manager_never_reaches_the_plan_endpoint(login_session, openai):
    session = login_session
    save_signed_in(session.config)
    browser_state = {
        "CODEX_ACCESS_TOKEN": "browser-access",
        "CODEX_OAUTH_REFRESH_TOKEN": "browser-refresh",
        "CODEX_ACCOUNT_ID": "account",
        "CODEX_TOKEN_EXPIRES_AT": "",
    }
    flow = CodexLoginFlow(session.config)
    session.config = session.config.model_copy(update={"codex_sign_in": "plan"})
    session.providers._keep_manager(flow.install(browser_state, None))

    models, _, _ = session.providers._load_models("codex")

    assert models
    assert {
        (str(request.url), request.headers["authorization"])
        for request in openai.requests
    } == {("https://api.openai.com/v1/models", "Bearer access-1")}


def _save_browser_sign_in(session) -> None:
    persist_codex_state(
        Path(session.config.codex_state_path),
        {"CODEX_ACCESS_TOKEN": "browser-access", "CODEX_ACCOUNT_ID": "account"},
    )


TOKENS = {"plan": "Bearer access-1", "browser": "Bearer browser-access"}
HOSTS = {"plan": "api.openai.com", "browser": "chatgpt.com"}


@pytest.mark.asyncio
@pytest.mark.parametrize("before, after", [("plan", "browser"), ("browser", "plan")])
async def test_a_model_lookup_keeps_one_sign_in_during_a_switch(
    login_session, openai, monkeypatch, before, after
):
    session = login_session
    _save_browser_sign_in(session)
    save_signed_in(session.config)
    await request(session, "configure", provider="codex", sign_in=before)
    providers = session.providers
    providers._build_candidate("codex")  # keeps a manager for the first sign-in
    pick = providers._session_manager
    picked, resume = threading.Event(), threading.Event()

    def pause_once(*args):
        manager = pick(*args)
        if not picked.is_set():
            picked.set()
            assert resume.wait(5)
        return manager

    monkeypatch.setattr(providers, "_session_manager", pause_once)
    session.bus.drain_nowait()
    lookup = asyncio.create_task(
        session.handle_provider_message(
            {"type": "provider.models", "request_id": "models-1", "provider": "codex"}
        )
    )
    try:
        assert await asyncio.to_thread(picked.wait, 5)
        switched = await request(session, "configure", provider="codex", sign_in=after)
        assert switched["type"] == "provider.configured"
    finally:
        resume.set()
        await asyncio.wait_for(lookup, 5)
    assert [event["type"] for event in session.bus.drain_nowait()] == [
        "provider.models"
    ]
    providers._load_models("codex")

    assert [
        (sent.url.host, sent.headers["authorization"]) for sent in openai.requests
    ] == [(HOSTS[before], TOKENS[before]), (HOSTS[after], TOKENS[after])]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["environment", "another tab"])
async def test_a_default_is_not_saved_for_the_other_sign_in(
    login_session, openai, monkeypatch, source
):
    session = login_session
    save_signed_in(session.config)
    save_user_setting("LLM_PROVIDER", "gemini")
    if source == "environment":
        monkeypatch.setenv("CODEX_SIGN_IN", "browser")
    chosen = await request(session, "configure", provider="codex", sign_in="plan")
    assert chosen["type"] == "provider.configured"
    if source == "another tab":
        save_user_setting("CODEX_SIGN_IN", "browser")
    monkeypatch.setattr(ChatGPTPlanProvider, "validate_model", lambda self: True)

    event = await request(session, "default", provider="codex", model="gpt-6.1-sol")

    assert event["type"] == "provider.selection_error"
    assert "New sessions use Codex's browser sign-in" in event["payload"]["detail"]
    assert load_user_setting("LLM_PROVIDER") == "gemini"

    monkeypatch.delenv("CODEX_SIGN_IN", raising=False)
    save_user_setting("CODEX_SIGN_IN", "plan")
    event = await request(session, "default", provider="codex", model="gpt-6.1-sol")
    assert event["type"] == "provider.default_saved"


@pytest.mark.asyncio
async def test_a_sign_in_saved_in_another_tab_can_be_chosen_and_used(
    login_session, openai, monkeypatch
):
    session = login_session
    save_signed_in(session.config)
    await request(session, "configure", provider="codex", sign_in="plan")
    session.provider_manager.set_provider(ChatGPTPlanProvider(session.config))
    _save_browser_sign_in(session)

    event = await request(session, "configure", provider="codex", sign_in="browser")
    assert event["type"] == "provider.configured"
    catalog = await request(session, "catalog")
    assert _codex(catalog["payload"]["providers"])["configured"] is True
    listed = await request(session, "models", provider="codex")
    assert listed["type"] == "provider.models"
    monkeypatch.setattr(CodexProvider, "validate_model", lambda self: True)
    switched = await request(session, "switch", provider="codex", model="gpt-6.1-sol")
    assert switched["type"] == "provider.changed"
    assert type(session.provider) is CodexProvider


@pytest.mark.asyncio
async def test_a_damaged_browser_file_leaves_the_plan_usable(login_session, openai):
    session = login_session
    Path(session.config.codex_state_path).write_bytes(b"\xff\xfe not utf-8")
    save_signed_in(session.config)

    settings = await request(session, "settings")
    assert _codex(settings["payload"]["providers"])["signed_in"] == ["plan"]
    event = await request(session, "configure", provider="codex", sign_in="plan")
    assert event["type"] == "provider.configured"
    catalog = await request(session, "catalog")
    assert _codex(catalog["payload"]["providers"])["configured"] is True


@pytest.mark.asyncio
async def test_an_active_plan_is_not_adopted_by_the_browser_sign_in(
    login_session, openai
):
    session = login_session
    save_signed_in(session.config)
    session.provider_manager.set_provider(ChatGPTPlanProvider(session.config))
    active = session.providers.active()
    assert active["chatgpt_plan"] is True
    assert active["label"] == "Codex (ChatGPT plan)"

    # The configured sign-in is the browser's, which is not signed in.
    event = await request(session, "models", provider="codex")
    assert event["type"] == "provider.selection_error"
    assert session.providers._codex_token_manager is None


@pytest.mark.asyncio
async def test_a_sign_in_must_exist_before_it_can_be_used(login_session, openai):
    event = await request(login_session, "configure", provider="codex", sign_in="plan")
    assert event["payload"]["detail"] == "Sign in first to use this sign-in."
    assert login_session.config.codex_sign_in == "browser"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["sign out", "decline"])
async def test_a_queued_sign_in_cannot_undo_a_sign_out_elsewhere(
    login_session, openai, ending
):
    session = login_session
    path = save_signed_in(session.config)
    await session._lock.acquire()
    try:
        login, _ = await _authorize(session, openai)
        assert (await _next(session))["type"] == "provider.login_waiting"
        if ending == "sign out":
            openai.revoke_replies = [httpx.Response(200)]
            assert await asyncio.to_thread(sign_out_of_plan, path)
        else:
            save_declined_grant(path, {SCOPE: "openid"})
        after = load_plan_state(path)
    finally:
        session._lock.release()
    await asyncio.wait_for(login, 5)
    events = session.bus.drain_nowait()

    assert [event["type"] for event in events] == [
        "provider.login_committing",
        "provider.selection_error",
    ]
    assert "Sign in again" in events[-1]["payload"]["detail"]
    assert load_plan_state(path) == after
    assert not plan_is_signed_in(session.config)
    assert load_user_setting("CODEX_SIGN_IN") is None
    assert not session.providers.switching


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["model list", "startup"])
async def test_a_browser_sign_in_removed_elsewhere_cannot_be_chosen(
    login_session, openai, source
):
    session = login_session
    _save_browser_sign_in(session)
    save_signed_in(session.config)
    if source == "model list":
        listed = await request(session, "models", provider="codex")
        assert listed["type"] == "provider.models"
    else:
        session.config = session.config.model_copy(
            update={"codex_access_token": "browser-access"}
        )
    await request(session, "configure", provider="codex", sign_in="plan")
    panel = await request(session, "settings")
    assert _codex(panel["payload"]["providers"])["signed_in"] == ["browser", "plan"]
    openai.requests.clear()
    state_path = Path(session.config.codex_state_path)
    clear_codex_auth_state(state_path)

    event = await request(session, "configure", provider="codex", sign_in="browser")

    assert event["type"] == "provider.selection_error"
    assert event["payload"]["detail"] == "Sign in first to use this sign-in."
    assert session.config.codex_sign_in == "plan"
    assert load_user_setting("CODEX_SIGN_IN") == "plan"
    panel = await request(session, "settings")
    assert _codex(panel["payload"]["providers"])["signed_in"] == ["plan"]
    assert openai.requests == []
    assert not state_path.exists()


@pytest.mark.asyncio
async def test_a_browser_sign_in_removed_elsewhere_stops_model_lookups(
    login_session, openai
):
    session = login_session
    _save_browser_sign_in(session)
    await request(session, "models", provider="codex")
    openai.requests.clear()
    clear_codex_auth_state(Path(session.config.codex_state_path))

    catalog = await request(session, "catalog")
    assert _codex(catalog["payload"]["providers"])["configured"] is False
    listed = await request(session, "models", provider="codex")
    assert "not configured" in listed["payload"]["detail"]
    assert openai.requests == []


@pytest.mark.asyncio
async def test_the_default_names_the_sign_in_a_restart_uses(
    login_session, openai, monkeypatch
):
    session = login_session
    _save_browser_sign_in(session)
    save_signed_in(session.config)
    monkeypatch.setenv("LLM_PROVIDER", "codex")
    monkeypatch.setenv("CODEX_SIGN_IN", "browser")

    chosen = await request(session, "configure", provider="codex", sign_in="plan")
    assert chosen["payload"]["persisted"] is False
    panel = await request(session, "settings")
    row = _codex(panel["payload"]["providers"])
    assert row["label"] == "Codex (ChatGPT plan)"
    assert panel["payload"]["default"]["label"] == "Codex"

    monkeypatch.delenv("CODEX_SIGN_IN")
    panel = await request(session, "settings")
    assert panel["payload"]["default"]["label"] == "Codex (ChatGPT plan)"


@pytest.mark.asyncio
async def test_a_turn_says_when_the_plan_sign_in_has_ended(login_session, openai):
    session = login_session
    save_signed_in(session.config, **{TOKEN_EXPIRES_AT: "1"})
    openai.token_replies = [httpx.Response(400, json={"error": "invalid_grant"})]
    session.provider_manager.set_provider(ChatGPTPlanProvider(session.config))
    session.bus.drain_nowait()

    await session.handle_user_message("hello")

    events = session.bus.drain_nowait()
    assert "error" not in [event["type"] for event in events]
    [failure] = [event for event in events if event["type"] == "provider.error"]
    assert "sign-in is missing or has ended" in failure["payload"]["detail"]
    assert "Manage providers" in failure["payload"]["detail"]
