"""OpenAI's documented ChatGPT plan sign-in: endpoints, saved state and tokens.

Its state never shares a file or key names with the browser sign-in in `auth.py`,
so neither flow can load, overwrite or send the other's tokens.
"""

import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

import httpx

from kerkov.core.config_manager import ConfigManager, resolve_codex_state_path
from kerkov.core.private_files import (
    FileLease,
    is_lease_busy,
    prepare_private_parent,
    write_private_json,
)
from kerkov.providers.codex.auth import (
    CodexAuthConfig,
    CodexSignInError,
    CodexTokenManager,
    _state_lock,
    load_codex_state,
    normalize_codex_state_path,
)

PLAN_ISSUER = "https://auth.openai.com"
PLAN_AUTHORIZE_URL = f"{PLAN_ISSUER}/api/accounts/authorize"
PLAN_TOKEN_URL = f"{PLAN_ISSUER}/api/accounts/oauth/token"
PLAN_DISCOVERY_URL = f"{PLAN_ISSUER}/.well-known/openid-configuration"
PLAN_JWKS_URL = f"{PLAN_ISSUER}/.well-known/jwks.json"
PLAN_API_URL = "https://api.openai.com/v1"
PLAN_USE_SCOPE = "chatgpt.tokens.use.direct"
PLAN_SCOPE = f"openid profile email offline_access resource.invoke {PLAN_USE_SCOPE}"
PLAN_USAGE_URL = "https://chatgpt.com/settings/usage"

CLIENT_ID = "CHATGPT_PLAN_CLIENT_ID"
SUBJECT = "CHATGPT_PLAN_SUBJECT"
EMAIL = "CHATGPT_PLAN_EMAIL"
SCOPE = "CHATGPT_PLAN_SCOPE"
ACCESS_TOKEN = "CHATGPT_PLAN_ACCESS_TOKEN"
REFRESH_TOKEN = "CHATGPT_PLAN_REFRESH_TOKEN"
TOKEN_EXPIRES_AT = "CHATGPT_PLAN_TOKEN_EXPIRES_AT"
GRANTED = "CHATGPT_PLAN_GRANTED"  # plan use was allowed at least once
ENDED_ID = "CHATGPT_PLAN_ENDED_ID"  # replaced by every sign-out or refusal
HOST_ID = "CHATGPT_PLAN_HOST_ID"
_TOKEN_KEYS = (ACCESS_TOKEN, REFRESH_TOKEN, TOKEN_EXPIRES_AT)

_HOST_ID_PATTERN = re.compile(r"urn:uuid:[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_ERROR_CODE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# The refresh token can never work again; every other failure may pass.
_ENDED_SESSION_ERRORS = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)
_REVOCATION_DELAYS_SECONDS = (0.5, 1.0)
_REVOCATION_TIMEOUT_SECONDS = 10
_LOCK_TIMEOUT_SECONDS = 60.0
_LOCK_RETRY_SECONDS = 0.05
# Files whose lease the holder of their thread lock already has.
_HELD_LOCKS: Set[Path] = set()


class PlanSignInError(CodexSignInError):
    """A plan sign-in that failed; the message is safe to show in the browser."""


class PlanSignInRequired(PlanSignInError):
    """The ChatGPT plan sign-in is missing, ended or lacks plan use."""


def plan_state_path(config: ConfigManager) -> Path:
    return resolve_plan_state_path(
        config.codex_state_path, config.codex_plan_state_path
    )


def resolve_plan_state_path(browser_state: str, configured: Optional[str]) -> Path:
    """Where the plan sign-in is saved: by default, beside the browser sign-in."""
    browser_path = normalize_codex_state_path(Path(browser_state))
    if not configured:
        return browser_path.with_name(f"{browser_path.stem}-plan.json")
    path = normalize_codex_state_path(Path(configured))
    if path == browser_path:
        raise ValueError("CODEX_PLAN_STATE_PATH must differ from CODEX_STATE_PATH.")
    return path


def load_plan_state(state_path: Path) -> Dict[str, str]:
    try:
        return load_codex_state(state_path)
    except UnicodeDecodeError:
        return {}


@contextmanager
def _plan_lock(state_path: Path) -> Iterator[None]:
    """Serialize changes to a saved sign-in between threads and processes.

    OpenAI replaces the refresh token on use, so only one process may renew it.
    """
    state_path = normalize_codex_state_path(state_path)
    # The state file is replaced on every write, so lock a stable sibling.
    lock = state_path.with_name(f".{state_path.name}.lock")
    with _state_lock(state_path):
        if state_path in _HELD_LOCKS:
            yield
            return
        prepare_private_parent(
            lock.parent, managed_parent=resolve_codex_state_path().parent
        )
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                lease = FileLease(lock)
                break
            except OSError as exc:
                if not is_lease_busy(exc):
                    raise
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "Another Kerkov process is still changing the ChatGPT plan "
                        "sign-in. The sign-in is kept; try again."
                    ) from exc
            time.sleep(_LOCK_RETRY_SECONDS)
        _HELD_LOCKS.add(state_path)
        try:
            yield
        finally:
            _HELD_LOCKS.discard(state_path)
            lease.close()


def update_plan_state(state_path: Path, updates: Mapping[str, Optional[str]]) -> None:
    """Merge into the saved state; a None value removes its key."""
    with _plan_lock(state_path):
        merged = {**load_plan_state(state_path), **updates}
        write_private_json(
            state_path,
            {key: value for key, value in merged.items() if value is not None},
            managed_parent=resolve_codex_state_path().parent,
            prefix=".codex-plan-auth-",
        )


def save_registration(state_path: Path, client_id: str) -> None:
    """Keep a newly issued client ID, unless another sign-in registered first."""
    with _plan_lock(state_path):
        saved = load_plan_state(state_path).get(CLIENT_ID)
        if saved not in {None, client_id}:
            raise PlanSignInError(
                "Another sign-in registered Kerkov while this one was open. Sign in "
                "again to use that registration."
            )
        update_plan_state(state_path, {CLIENT_ID: client_id})


def _ended_grant() -> Dict[str, Optional[str]]:
    return {**dict.fromkeys(_TOKEN_KEYS), ENDED_ID: uuid.uuid4().hex}


def save_declined_grant(state_path: Path, identity: Mapping[str, str]) -> None:
    """Record an account that no longer allows plan use, dropping earlier tokens."""
    update_plan_state(state_path, {**_ended_grant(), **identity})


def grant_version(state_path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Changes when a sign-out, a refusal or a deleted file ends earlier grants."""
    state = load_plan_state(state_path)
    return state.get(CLIENT_ID), state.get(ENDED_ID)


def plan_is_signed_in(config: ConfigManager) -> bool:
    try:
        state = load_plan_state(plan_state_path(config))
    except ValueError:
        return False
    return plan_state_is_signed_in(state)


def plan_state_is_signed_in(state: Mapping[str, str]) -> bool:
    return bool(state.get(ACCESS_TOKEN) or state.get(REFRESH_TOKEN))


def plan_host_id(state_path: Path) -> str:
    """This install's stable host ID, created on first use.

    It has its own file so that copying a sign-in to another machine does not
    copy the identity of the machine it came from.
    """
    path = state_path.with_name(f"{state_path.stem}-host.json")
    with _plan_lock(path):
        host_id = load_plan_state(path).get(HOST_ID, "")
        if not _HOST_ID_PATTERN.fullmatch(host_id):
            host_id = f"urn:uuid:{uuid.uuid4()}"
            update_plan_state(path, {HOST_ID: host_id})
        return host_id


def oauth_error_code(response: httpx.Response) -> str:
    """The machine-readable error of a token endpoint failure, or an empty string."""
    try:
        body = response.json()
    except ValueError:
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        error = error.get("code") or error.get("type")
    if isinstance(error, str) and _ERROR_CODE_PATTERN.fullmatch(error):
        return error
    return ""


def token_updates(data: Any) -> Dict[str, str]:
    """Read a token response, leaving out what it did not return."""
    if not isinstance(data, dict):
        raise PlanSignInError("OpenAI returned an invalid token response.")
    access_token = data.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise PlanSignInError("OpenAI did not return an access token.")
    updates = {ACCESS_TOKEN: access_token, TOKEN_EXPIRES_AT: ""}
    expires_in = data.get("expires_in")
    if isinstance(expires_in, int) and expires_in > 0:
        updates[TOKEN_EXPIRES_AT] = str(int(time.time()) + expires_in)
    for key, name in ((REFRESH_TOKEN, "refresh_token"), (SCOPE, "scope")):
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            updates[key] = value
    return updates


class ChatGPTPlanTokenManager(CodexTokenManager):
    """The plan sign-in's tokens, renewed under the lock its state file shares."""

    access_token_key = ACCESS_TOKEN
    refresh_token_key = REFRESH_TOKEN

    def __init__(self, state_path: Path, timeout_seconds: int) -> None:
        super().__init__(
            CodexAuthConfig(state_path, PLAN_TOKEN_URL, None, None, timeout_seconds)
        )
        self._adopt_state(load_plan_state(self.state_path))

    def install_login(self, updates: Dict[str, str]) -> None:
        with self._refresh_lock:
            update_plan_state(self.state_path, updates)
            self._was_saved = True
            self._adopt_state(load_plan_state(self.state_path))

    def install_grant(
        self, updates: Dict[str, str], version: Tuple[Optional[str], Optional[str]]
    ) -> None:
        """Save a new sign-in unless earlier grants were ended since `version`."""
        with _plan_lock(self.state_path):
            if grant_version(self.state_path) != version:
                raise PlanSignInError(
                    "The ChatGPT plan was signed out or plan use was declined while "
                    "this sign-in was finishing. Sign in again to use the plan."
                )
            self.install_login(updates)

    def _adopt_state(self, state: Dict[str, str]) -> None:
        self.access_token = state.get(ACCESS_TOKEN)
        self.refresh_token = state.get(REFRESH_TOKEN)
        self.expires_at = self._parse_unix_ts(state.get(TOKEN_EXPIRES_AT))
        self.client_id = state.get(CLIENT_ID)
        self.scope = state.get(SCOPE, "")

    def _checked_access_token(self) -> str:
        allowed = PLAN_USE_SCOPE in self.scope.split()
        if not self.access_token and (allowed or not self.scope):
            raise PlanSignInRequired(
                "The ChatGPT plan sign-in is missing or has ended. Sign in again "
                "with /provider codex plan, or with Manage providers in the web "
                "console."
            )
        if not self.access_token or not allowed:
            raise PlanSignInRequired(
                "This sign-in does not allow Kerkov to use your ChatGPT plan. Sign "
                "in again and allow plan use, or choose another provider."
            )
        return self.access_token

    def _refresh_access_token(self) -> None:
        with _plan_lock(self.state_path):
            state = load_plan_state(self.state_path)
            if (state.get(ACCESS_TOKEN), state.get(REFRESH_TOKEN)) != (
                self.access_token,
                self.refresh_token,
            ):
                # Another process changed the sign-in while this one waited.
                self._adopt_state(state)
                if self.access_token and not self._is_expiring_soon():
                    return
            self._renew_locked()

    def _renew_locked(self) -> None:
        sent = self.refresh_token
        if not sent or not self.client_id:
            self._end_session(sent)
            return
        try:
            with httpx.Client(timeout=self._auth_config.timeout_seconds) as client:
                response = client.post(
                    PLAN_TOKEN_URL,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": self.client_id,
                        "refresh_token": sent,
                        "resource": PLAN_API_URL,
                    },
                )
        except httpx.HTTPError as exc:
            raise ValueError(
                "Could not reach OpenAI to renew the ChatGPT plan sign-in "
                f"({type(exc).__name__}). The sign-in is kept; try again."
            ) from exc
        if response.status_code >= 400:
            code = oauth_error_code(response)
            transient = response.status_code == 429 or response.status_code >= 500
            if code in _ENDED_SESSION_ERRORS and not transient:
                self._end_session(sent)
                return
            raise ValueError(
                "OpenAI did not renew the ChatGPT plan sign-in (HTTP "
                f"{response.status_code}{f', {code}' if code else ''}). "
                "The sign-in is kept; try again."
            )
        try:
            updates = token_updates(response.json())
        except ValueError as exc:
            raise ValueError(
                "OpenAI returned an unusable response while renewing the ChatGPT "
                "plan sign-in. The sign-in is kept; try again."
            ) from exc
        if SCOPE in updates and PLAN_USE_SCOPE not in updates[SCOPE].split():
            save_declined_grant(self.state_path, {SCOPE: updates[SCOPE]})
            self._adopt_state(load_plan_state(self.state_path))
            return
        self.install_login(updates)

    def _end_session(self, sent: Optional[str]) -> None:
        """Drop tokens OpenAI no longer accepts, unless another process renewed them."""
        state = load_plan_state(self.state_path)
        if state.get(REFRESH_TOKEN) == sent:
            update_plan_state(self.state_path, dict.fromkeys(_TOKEN_KEYS))
            state = load_plan_state(self.state_path)
        self._adopt_state(state)


def sign_out_of_plan(state_path: Path) -> bool:
    """Revoke and remove the tokens; returns whether OpenAI confirmed it.

    The client ID and account subject stay, so the next sign-in reuses the
    registration instead of adding another one to the ChatGPT account.
    """
    with _plan_lock(state_path):
        state = load_plan_state(state_path)
        refresh_token, client_id = state.get(REFRESH_TOKEN), state.get(CLIENT_ID)
        confirmed = bool(
            refresh_token and client_id and _revoke(refresh_token, client_id)
        )
        update_plan_state(state_path, {**_ended_grant(), EMAIL: None, SCOPE: None})
        return confirmed


def _revoke(refresh_token: str, client_id: str) -> bool:
    for delay in (*_REVOCATION_DELAYS_SECONDS, None):
        try:
            with httpx.Client(timeout=_REVOCATION_TIMEOUT_SECONDS) as client:
                response = client.post(
                    _revocation_url(client),
                    data={
                        "token": refresh_token,
                        "token_type_hint": "refresh_token",
                        "client_id": client_id,
                    },
                )
            if response.status_code < 500:
                return response.status_code == 200
        except (httpx.HTTPError, ValueError):
            pass
        if delay is not None:
            time.sleep(delay)
    return False


def _revocation_url(client: httpx.Client) -> str:
    response = client.get(PLAN_DISCOVERY_URL)
    response.raise_for_status()
    body = response.json()
    url = body.get("revocation_endpoint") if isinstance(body, dict) else None
    if not isinstance(url, str):
        raise ValueError("OpenAI did not publish a revocation endpoint.")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != urlsplit(PLAN_ISSUER).netloc:
        raise ValueError("OpenAI's revocation endpoint is not on its sign-in host.")
    return url
