"""Registering and signing in with a ChatGPT plan."""

import socket
import threading
import urllib.request
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from kerkov.providers.codex import plan_auth
from kerkov.providers.codex.plan_auth import (
    ChatGPTPlanTokenManager,
    PlanSignInError,
    load_plan_state,
    plan_host_id,
    plan_state_path,
)
from kerkov.providers.codex.plan_oauth import (
    ChatGPTPlanLoginFlow,
    run_plan_browser_login,
)
from tests.providers.codex_plan_support import (
    ISSUED_CLIENT,
    SUBJECT,
    FakeOpenAI,
    id_token,
    plan_config,
    query,
    save_signed_in,
    token_response,
)


@pytest.fixture
def openai(monkeypatch):
    return FakeOpenAI(monkeypatch)


def _pasted(flow, **overrides) -> str:
    sent = query(flow.authorize_url)
    params = {
        "code": "auth-code",
        "state": sent["state"],
        "client_id": ISSUED_CLIENT,
        **overrides,
    }
    kept = {name: value for name, value in params.items() if value is not None}
    return f"{sent['redirect_uri']}?{httpx.QueryParams(kept)}"


def _reply_with(flow, openai, claims=None, **overrides) -> None:
    nonce = query(flow.authorize_url)["nonce"]
    token = id_token(**{"nonce": nonce, **(claims or {})})
    openai.token_replies = [
        httpx.Response(200, json=token_response(id_token=token, **overrides))
    ]


def test_registration_sends_only_the_documented_parameters(tmp_path):
    config = plan_config(tmp_path)
    sent = query(ChatGPTPlanLoginFlow(config).authorize_url)

    assert sent.pop("state") and sent.pop("nonce") and sent.pop("code_challenge")
    assert sent == {
        "client_id": "dynamic_agent_client",
        "agent_name_hint": "kerkov",
        "ext_agent_host_id": plan_host_id(plan_state_path(config)),
        "response_type": "code",
        "redirect_uri": "http://127.0.0.1:1455/auth/callback",
        "scope": "openid profile email offline_access resource.invoke "
        "chatgpt.tokens.use.direct",
        "resource": "https://api.openai.com/v1",
        "code_challenge_method": "S256",
    }


def test_registration_saves_the_issued_client_and_verified_account(tmp_path, openai):
    config = plan_config(tmp_path)
    flow = ChatGPTPlanLoginFlow(config)
    code = flow.manual_code(_pasted(flow))
    _reply_with(flow, openai)

    manager = flow.install(flow.exchange(code))

    form = openai.forms("/token")[0]
    assert form.pop("code_verifier")
    assert form == {
        "grant_type": "authorization_code",
        "client_id": ISSUED_CLIENT,
        "code": "auth-code",
        "redirect_uri": "http://127.0.0.1:1455/auth/callback",
        "resource": "https://api.openai.com/v1",
    }
    assert flow.first_sign_in
    assert manager.ensure_valid_token() == "access-2"
    state = load_plan_state(flow.state_path)
    assert state[plan_auth.CLIENT_ID] == ISSUED_CLIENT
    assert state[plan_auth.SUBJECT] == SUBJECT


def test_a_returning_sign_in_reuses_the_registration(tmp_path, openai):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    existing = ChatGPTPlanTokenManager(path, 5)
    flow = ChatGPTPlanLoginFlow(config)
    sent = query(flow.authorize_url)

    assert sent["client_id"] == ISSUED_CLIENT
    assert sent["login_hint"] == "user@example.com"
    assert not {"agent_name_hint", "prompt", "id_token_hint"} & set(sent)
    assert not flow.first_sign_in
    assert flow.manual_code("bare-code") == "bare-code"

    _reply_with(flow, openai)
    assert flow.install(flow.exchange("bare-code"), existing) is existing
    assert existing.access_token == "access-2"


def test_a_new_registration_needs_the_full_pasted_url(tmp_path):
    flow = ChatGPTPlanLoginFlow(plan_config(tmp_path))
    with pytest.raises(ValueError, match="full URL"):
        flow.manual_code("bare-code")


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"state": "forged"}, "state"),
        ({"state": None}, "state"),
        ({"code": None}, "No authorization code"),
        ({"code": None, "error": "access_denied"}, "not completed"),
        ({"client_id": None}, "missing_client_id"),
        ({"client_id": "dynamic_agent_client"}, "missing_client_id"),
        ({"client_id": "../x"}, "invalid_client_id"),
        ({"iss": "https://evil.example"}, "issuer_mismatch"),
    ],
)
def test_unusable_callbacks_are_refused(tmp_path, overrides, message):
    flow = ChatGPTPlanLoginFlow(plan_config(tmp_path))
    with pytest.raises(ValueError, match=message):
        flow.manual_code(_pasted(flow, **overrides))


def test_a_returning_sign_in_refuses_another_client(tmp_path):
    config = plan_config(tmp_path)
    save_signed_in(config)
    flow = ChatGPTPlanLoginFlow(config)

    assert flow.manual_code(_pasted(flow, client_id=None)) == "auth-code"
    with pytest.raises(ValueError, match="client_id_mismatch"):
        flow.manual_code(_pasted(flow, client_id="oaiapp_other"))


@pytest.mark.parametrize(
    "claims",
    [
        {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
        {"kid": "unpublished"},
        {"iss": "https://evil.example"},
        {"aud": "oaiapp_other"},
        {"aud": [ISSUED_CLIENT, "oaiapp_other"]},
        {"exp": 1},
        {"nonce": "replayed"},
        {"nonce": None},
        {"sub": None},
    ],
    ids=lambda claims: "-".join(claims),
)
def test_a_bad_id_token_saves_no_credentials(tmp_path, openai, claims):
    flow = ChatGPTPlanLoginFlow(plan_config(tmp_path))
    code = flow.manual_code(_pasted(flow))
    _reply_with(flow, openai, claims)

    with pytest.raises(PlanSignInError, match="ID token"):
        flow.exchange(code)

    # The registration is kept so that a retry does not add another client.
    assert load_plan_state(flow.state_path) == {plan_auth.CLIENT_ID: ISSUED_CLIENT}


def test_a_missing_id_token_is_refused(tmp_path, openai):
    flow = ChatGPTPlanLoginFlow(plan_config(tmp_path))
    code = flow.manual_code(_pasted(flow))
    openai.token_replies = [httpx.Response(200, json=token_response())]
    with pytest.raises(PlanSignInError, match="ID token"):
        flow.exchange(code)


def test_another_account_cannot_replace_the_registered_one(tmp_path, openai):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    before = load_plan_state(path)
    flow = ChatGPTPlanLoginFlow(config)
    _reply_with(flow, openai, {"sub": "user-2"})

    with pytest.raises(PlanSignInError, match="different ChatGPT account"):
        flow.exchange("bare-code")
    assert load_plan_state(path) == before


def test_declined_plan_use_asks_for_consent_next_time(tmp_path, openai):
    config = plan_config(tmp_path)
    flow = ChatGPTPlanLoginFlow(config)
    code = flow.manual_code(_pasted(flow))
    _reply_with(flow, openai, scope="openid profile email")

    with pytest.raises(PlanSignInError, match="not allowed"):
        flow.exchange(code)

    assert plan_auth.ACCESS_TOKEN not in load_plan_state(flow.state_path)
    retry = query(ChatGPTPlanLoginFlow(config).authorize_url)
    assert retry["client_id"] == ISSUED_CLIENT
    assert retry["prompt"] == "consent"


def test_a_declined_renewed_consent_ends_the_earlier_grant(tmp_path, openai):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    live = ChatGPTPlanTokenManager(path, 5)
    assert live.ensure_valid_token() == "access-1"
    flow = ChatGPTPlanLoginFlow(config)
    _reply_with(flow, openai, scope="openid profile email")

    with pytest.raises(PlanSignInError, match="not allowed"):
        flow.exchange("bare-code")

    assert not plan_auth.plan_is_signed_in(config)
    for manager in (live, ChatGPTPlanTokenManager(path, 5)):
        with pytest.raises(PlanSignInError):
            manager.ensure_valid_token()
    assert query(ChatGPTPlanLoginFlow(config).authorize_url)["prompt"] == "consent"


def test_the_usage_notice_waits_for_the_first_grant(tmp_path, openai):
    config = plan_config(tmp_path)
    declined = ChatGPTPlanLoginFlow(config)
    code = declined.manual_code(_pasted(declined))
    _reply_with(declined, openai, scope="openid profile email")
    with pytest.raises(PlanSignInError):
        declined.exchange(code)

    allowed = ChatGPTPlanLoginFlow(config)
    assert allowed.first_sign_in
    _reply_with(allowed, openai)
    allowed.install(allowed.exchange("bare-code"))
    assert not ChatGPTPlanLoginFlow(config).first_sign_in


def test_a_stale_first_sign_in_cannot_replace_the_registration(tmp_path, openai):
    config = plan_config(tmp_path)
    winner, stale = ChatGPTPlanLoginFlow(config), ChatGPTPlanLoginFlow(config)
    code = winner.manual_code(_pasted(winner))
    stale_code = stale.manual_code(_pasted(stale, client_id="oaiapp_stale"))
    _reply_with(winner, openai)
    winner.install(winner.exchange(code))
    before = load_plan_state(winner.state_path)

    with pytest.raises(PlanSignInError, match="Another sign-in registered"):
        stale.exchange(stale_code)

    assert load_plan_state(winner.state_path) == before
    assert len(openai.forms("/token")) == 1


@pytest.mark.parametrize("ending", ["sign out", "decline", "delete"])
def test_a_finished_sign_in_cannot_undo_a_later_sign_out(tmp_path, openai, ending):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    flow = ChatGPTPlanLoginFlow(config)
    _reply_with(flow, openai)
    updates = flow.exchange("bare-code")
    if ending == "sign out":
        openai.revoke_replies = [httpx.Response(200)]
        assert plan_auth.sign_out_of_plan(path)
    elif ending == "decline":
        plan_auth.save_declined_grant(path, {plan_auth.SCOPE: "openid"})
    else:
        path.unlink()
    before = load_plan_state(path)

    with pytest.raises(PlanSignInError, match="Sign in again"):
        flow.install(updates, ChatGPTPlanTokenManager(path, 5))

    assert load_plan_state(path) == before
    assert not plan_auth.plan_is_signed_in(config)


def test_a_sign_in_replaces_a_session_that_openai_ended_meanwhile(tmp_path, openai):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    flow = ChatGPTPlanLoginFlow(config)
    _reply_with(flow, openai)
    updates = flow.exchange("bare-code")
    openai.token_replies = [httpx.Response(400, json={"error": "invalid_grant"})]
    with pytest.raises(PlanSignInError):
        ChatGPTPlanTokenManager(path, 5).ensure_valid_token(force_refresh=True)

    assert flow.install(updates).ensure_valid_token() == "access-2"


def test_a_rejected_code_reports_openai_reason_without_secrets(tmp_path, openai):
    flow = ChatGPTPlanLoginFlow(plan_config(tmp_path))
    code = flow.manual_code(_pasted(flow))
    openai.token_replies = [
        httpx.Response(400, json={"error": "invalid_grant", "code": "auth-code"})
    ]
    with pytest.raises(PlanSignInError, match="HTTP 400, invalid_grant") as failure:
        flow.exchange(code)
    assert "auth-code" not in str(failure.value)


def test_the_loopback_callback_captures_the_issued_client(tmp_path, openai):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    config = plan_config(
        tmp_path, codex_oauth_redirect_uri=f"http://localhost:{port}/auth/callback"
    )
    opened = {}

    def browser(url, new=0):
        opened["sent"] = query(url)
        nonce = opened["sent"]["nonce"]
        openai.token_replies = [
            httpx.Response(200, json=token_response(id_token=id_token(nonce=nonce)))
        ]
        target = _callback_url(opened["sent"])
        threading.Timer(
            0.2, lambda: urllib.request.urlopen(target, timeout=5).read()
        ).start()

    with patch("kerkov.providers.codex.oauth.webbrowser.open", side_effect=browser):
        success, message = run_plan_browser_login(config, timeout_seconds=10)

    assert success, message
    assert opened["sent"]["redirect_uri"] == f"http://127.0.0.1:{port}/auth/callback"
    assert "You're using your ChatGPT plan" in message
    state = load_plan_state(plan_state_path(config))
    assert state[plan_auth.CLIENT_ID] == ISSUED_CLIENT


def _callback_url(sent) -> str:
    params = httpx.QueryParams(
        code="auth-code", state=sent["state"], client_id=ISSUED_CLIENT
    )
    return f"{sent['redirect_uri']}?{params}"
