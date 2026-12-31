"""The ChatGPT plan's saved sign-in: isolation, renewal and sign-out."""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from kerkov.core import config_manager
from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR, load_config
from kerkov.core.private_files import FileLease, is_lease_busy
from kerkov.providers import MissingCodexAuthError, create_provider_from_name
from kerkov.providers.codex import plan_auth
from kerkov.providers.codex.auth import load_codex_state, persist_codex_state
from kerkov.providers.codex.plan_auth import (
    ChatGPTPlanTokenManager,
    PlanSignInRequired,
    load_plan_state,
    plan_host_id,
    plan_is_signed_in,
    plan_state_path,
    sign_out_of_plan,
    update_plan_state,
)
from kerkov.providers.codex.plan_provider import ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.codex.sign_in import CodexSignIn, codex_is_signed_in
from tests.providers.codex_plan_support import (
    ISSUED_CLIENT,
    SUBJECT,
    FakeOpenAI,
    plan_config,
    save_signed_in,
    token_response,
)


@pytest.fixture
def openai(monkeypatch):
    monkeypatch.setattr(plan_auth, "_REVOCATION_DELAYS_SECONDS", (0, 0))
    return FakeOpenAI(monkeypatch)


def _manager(path) -> ChatGPTPlanTokenManager:
    return ChatGPTPlanTokenManager(path, timeout_seconds=5)


def test_each_sign_in_keeps_its_own_file_and_tokens(tmp_path):
    config = plan_config(tmp_path)
    browser = {"CODEX_ACCESS_TOKEN": "browser-access", "CODEX_ACCOUNT_ID": "account"}
    persist_codex_state(tmp_path / "auth.json", browser)
    path = save_signed_in(config)

    assert path == tmp_path / "auth-plan.json"
    assert load_codex_state(tmp_path / "auth.json") == browser
    assert not any(key.startswith("CODEX_") for key in load_plan_state(path))


def test_the_plan_file_may_not_be_the_browser_sign_in_file(tmp_path):
    shared = str(tmp_path / "auth.json")
    config = plan_config(tmp_path, codex_plan_state_path=shared)

    with pytest.raises(ValueError, match="CODEX_PLAN_STATE_PATH"):
        plan_state_path(config)
    assert not codex_is_signed_in(config, CodexSignIn.PLAN)


def test_the_selected_sign_in_decides_the_provider(tmp_path):
    config = plan_config(tmp_path)
    config = config.model_copy(update={"codex_access_token": "browser-access"})

    with pytest.raises(MissingCodexAuthError):
        create_provider_from_name(config, "codex")
    save_signed_in(config)
    assert isinstance(create_provider_from_name(config, "codex"), ChatGPTPlanProvider)

    browser = config.model_copy(update={"codex_sign_in": "browser"})
    assert type(create_provider_from_name(browser, "codex")) is CodexProvider


def test_the_browser_sign_in_stays_the_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("CODEX_STATE_PATH", str(tmp_path / "auth.json"))
    monkeypatch.delenv("CODEX_SIGN_IN", raising=False)

    config = load_config(env_file=str(tmp_path / "missing.env"))
    assert config.codex_sign_in == "browser"

    (tmp_path / ".env").write_text("CODEX_SIGN_IN=plan\n", encoding="utf-8")
    assert load_config().codex_sign_in == "browser"


def test_a_relative_plan_path_ignores_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("CODEX_PLAN_STATE_PATH", "state/plan.json")
    monkeypatch.setattr(config_manager, "operator_data_dir", lambda: tmp_path / "home")

    config = load_config(env_file=str(tmp_path / "missing.env"))
    assert plan_state_path(config) == tmp_path / "home" / "state" / "plan.json"

    monkeypatch.setenv("CODEX_PLAN_STATE_PATH", "")
    config = load_config(env_file=str(tmp_path / "missing.env"))
    assert plan_state_path(config).name == "auth-plan.json"


def test_the_host_id_is_stable_and_not_copied_with_the_sign_in(tmp_path):
    path = save_signed_in(plan_config(tmp_path))
    host_id = plan_host_id(path)

    assert host_id.startswith("urn:uuid:")
    assert plan_host_id(path) == host_id
    assert host_id not in path.read_text(encoding="utf-8")

    other = tmp_path / "vm" / path.name
    other.parent.mkdir()
    other.write_bytes(path.read_bytes())
    assert plan_host_id(other) != host_id


@pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")
def test_saved_files_are_owner_only(tmp_path):
    path = save_signed_in(plan_config(tmp_path))
    plan_host_id(path)
    for saved in tmp_path.glob("*.json"):
        assert saved.stat().st_mode & 0o777 == 0o600


def test_renewal_uses_the_issued_client_and_saves_the_rotated_tokens(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    openai.token_replies = [httpx.Response(200, json=token_response())]

    assert _manager(path).ensure_valid_token() == "access-2"

    assert openai.forms("/token") == [
        {
            "grant_type": "refresh_token",
            "client_id": ISSUED_CLIENT,
            "refresh_token": "refresh-1",
            "resource": "https://api.openai.com/v1",
        }
    ]
    state = load_plan_state(path)
    assert state[plan_auth.REFRESH_TOKEN] == "refresh-2"
    assert int(state[plan_auth.TOKEN_EXPIRES_AT]) > time.time()
    assert state[plan_auth.SUBJECT] == SUBJECT


def test_concurrent_renewals_spend_the_refresh_token_once(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    started = threading.Barrier(4)

    def slow_reply(request):
        time.sleep(0.05)
        return httpx.Response(200, json=token_response())

    openai.token_replies = [slow_reply]
    managers = [_manager(path) for _ in range(4)]

    def renew(manager):
        started.wait(timeout=5)
        return manager.ensure_valid_token()

    with ThreadPoolExecutor(4) as pool:
        assert set(pool.map(renew, managers)) == {"access-2"}
    assert len(openai.forms("/token")) == 1


def _wait_until(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_renewal_waits_for_another_process_and_uses_its_token(
    tmp_path, openai, monkeypatch
):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    renewed = {
        **load_plan_state(path),
        plan_auth.ACCESS_TOKEN: "their-access",
        plan_auth.REFRESH_TOKEN: "their-refresh",
        plan_auth.TOKEN_EXPIRES_AT: str(int(time.time()) + 3600),
    }
    waits = []
    monkeypatch.setattr(
        plan_auth.time,
        "sleep",
        lambda delay, real=time.sleep: (waits.append(1), real(delay)),
    )
    # A lease from another descriptor conflicts exactly as another process's does.
    other_process = FileLease(path.with_name(f".{path.name}.lock"))
    with ThreadPoolExecutor(1) as pool:
        try:
            token = pool.submit(_manager(path).ensure_valid_token)
            _wait_until(lambda: waits)
            path.write_text(json.dumps(renewed), encoding="utf-8")
        finally:
            other_process.close()
        assert token.result(timeout=5) == "their-access"
    assert openai.requests == []


def test_other_processes_cannot_change_the_sign_in_during_a_renewal(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})

    def reply_while_locked(request):
        # A sign-out elsewhere needs this lease, so it runs after the renewal is
        # saved and removes the renewed tokens instead of being undone by them.
        with pytest.raises(OSError) as busy:
            FileLease(path.with_name(f".{path.name}.lock"))
        assert is_lease_busy(busy.value)
        return httpx.Response(200, json=token_response())

    openai.token_replies = [reply_while_locked]
    openai.revoke_replies = [reply_while_locked]
    manager = _manager(path)

    assert manager.ensure_valid_token() == "access-2"
    assert sign_out_of_plan(path)
    assert openai.forms("/revoke")[0]["token"] == "refresh-2"
    with pytest.raises(PlanSignInRequired):
        manager.ensure_valid_token()


def test_a_stuck_process_does_not_cost_the_sign_in(tmp_path, openai, monkeypatch):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    before = load_plan_state(path)
    monkeypatch.setattr(plan_auth, "_LOCK_TIMEOUT_SECONDS", 0)
    other_process = FileLease(path.with_name(f".{path.name}.lock"))
    try:
        with pytest.raises(ValueError, match="sign-in is kept"):
            _manager(path).ensure_valid_token()
    finally:
        other_process.close()
    assert load_plan_state(path) == before
    assert openai.requests == []


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(503),
        httpx.Response(503, json={"error": "invalid_grant"}),
        httpx.Response(429, json={"error": "invalid_grant"}),
        httpx.Response(429, json={"error": "rate_limited"}),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"access_token": ""}),
        httpx.ConnectError("offline"),
    ],
)
def test_an_outage_during_renewal_keeps_the_sign_in(tmp_path, openai, reply):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    before = load_plan_state(path)
    openai.token_replies = [reply]

    with pytest.raises(ValueError, match="sign-in is kept") as failure:
        _manager(path).ensure_valid_token()

    assert "refresh-1" not in str(failure.value)
    assert load_plan_state(path) == before


@pytest.mark.parametrize(
    "body",
    [
        {"error": "invalid_grant"},
        {"error": {"code": "refresh_token_expired", "message": "expired"}},
    ],
)
def test_an_ended_session_clears_tokens_but_keeps_the_registration(
    tmp_path, openai, body
):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})
    openai.token_replies = [httpx.Response(400, json=body)]

    with pytest.raises(PlanSignInRequired):
        _manager(path).ensure_valid_token()

    state = load_plan_state(path)
    assert state[plan_auth.CLIENT_ID] == ISSUED_CLIENT
    assert plan_auth.ACCESS_TOKEN not in state
    assert plan_auth.REFRESH_TOKEN not in state


def test_a_renewal_another_process_won_is_adopted(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path), **{plan_auth.TOKEN_EXPIRES_AT: "1"})

    def other_process_first(request):
        update_plan_state(
            path,
            {
                plan_auth.ACCESS_TOKEN: "their-access",
                plan_auth.REFRESH_TOKEN: "their-refresh",
                plan_auth.TOKEN_EXPIRES_AT: str(int(time.time()) + 3600),
            },
        )
        return httpx.Response(400, json={"error": "refresh_token_reused"})

    openai.token_replies = [other_process_first]

    assert _manager(path).ensure_valid_token() == "their-access"
    assert load_plan_state(path)[plan_auth.REFRESH_TOKEN] == "their-refresh"


def test_tokens_without_plan_use_are_never_handed_out(tmp_path, openai):
    path = save_signed_in(
        plan_config(tmp_path), **{plan_auth.SCOPE: "openid offline_access"}
    )
    with pytest.raises(PlanSignInRequired, match="does not allow"):
        _manager(path).ensure_valid_token()
    assert openai.requests == []


@pytest.mark.parametrize(
    "tokens",
    [{}, {"access_token": "access-1", "refresh_token": "refresh-1"}],
    ids=["rotated", "unchanged"],
)
def test_a_renewal_that_loses_plan_use_ends_the_sign_in(tmp_path, openai, tokens):
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    renewing, other = _manager(path), _manager(path)
    assert other.ensure_valid_token() == "access-1"
    reply = token_response(scope="openid profile email", **tokens)
    openai.token_replies = [httpx.Response(200, json=reply)]

    with pytest.raises(PlanSignInRequired, match="does not allow"):
        renewing.ensure_valid_token(force_refresh=True)

    for manager in (other, _manager(path)):
        with pytest.raises(PlanSignInRequired, match="does not allow"):
            manager.ensure_valid_token()
    assert not plan_is_signed_in(config)
    assert len(openai.forms("/token")) == 1


def test_a_renewal_that_omits_the_scope_keeps_the_saved_one(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path))
    reply = token_response()
    del reply["scope"]
    openai.token_replies = [httpx.Response(200, json=reply)]

    assert _manager(path).ensure_valid_token(force_refresh=True) == "access-2"
    assert load_plan_state(path)[plan_auth.SCOPE] == plan_auth.PLAN_SCOPE


def test_a_deleted_file_stops_a_live_manager(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path))
    manager = _manager(path)
    path.unlink()

    with pytest.raises(PlanSignInRequired):
        manager.ensure_valid_token()
    assert openai.requests == []


def test_a_sign_out_elsewhere_stops_a_live_manager(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path))
    manager = _manager(path)
    openai.revoke_replies = [httpx.Response(200)]
    assert manager.ensure_valid_token() == "access-1"

    assert sign_out_of_plan(path)

    with pytest.raises(PlanSignInRequired):
        manager.ensure_valid_token()


def test_sign_out_revokes_and_keeps_only_the_registration(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path))
    host_id = plan_host_id(path)
    openai.revoke_replies = [httpx.Response(503), httpx.Response(200)]

    assert sign_out_of_plan(path) is True

    assert openai.forms("/revoke")[-1] == {
        "token": "refresh-1",
        "token_type_hint": "refresh_token",
        "client_id": ISSUED_CLIENT,
    }
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.pop(plan_auth.ENDED_ID)
    assert saved == {
        plan_auth.CLIENT_ID: ISSUED_CLIENT,
        plan_auth.SUBJECT: SUBJECT,
        plan_auth.GRANTED: "1",
    }
    assert plan_host_id(path) == host_id


@pytest.mark.parametrize(
    "replies, attempts",
    [([httpx.ConnectError("offline")] * 3, 3), ([httpx.Response(400)], 1)],
)
def test_unconfirmed_revocation_still_clears_the_tokens(
    tmp_path, openai, replies, attempts
):
    path = save_signed_in(plan_config(tmp_path))
    openai.revoke_replies = list(replies)

    assert sign_out_of_plan(path) is False

    assert len(openai.forms("/revoke")) == attempts
    assert plan_auth.REFRESH_TOKEN not in load_plan_state(path)


def test_the_refresh_token_is_never_sent_to_another_host(tmp_path, openai):
    path = save_signed_in(plan_config(tmp_path))
    openai.discovery = {"revocation_endpoint": "https://elsewhere.example/revoke"}

    assert sign_out_of_plan(path) is False
    assert {request.url.host for request in openai.requests} == {"auth.openai.com"}
