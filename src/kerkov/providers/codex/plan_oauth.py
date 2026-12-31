"""Sign in with a ChatGPT plan through OpenAI's flow for locally hosted apps.

https://developers.openai.com/siwc/token-sharing-open-source/sign-in
"""

import re
import secrets
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import httpx
import jwt

from kerkov.core.config_manager import ConfigManager
from kerkov.providers.codex.auth import CodexTokenManager
from kerkov.providers.codex.oauth import (
    OAuthLoginFlow,
    _callback_bind_host,
    _generate_code_challenge,
    _generate_code_verifier,
    _loopback_redirect,
    complete_browser_login,
)
from kerkov.providers.codex.plan_auth import (
    CLIENT_ID,
    EMAIL,
    GRANTED,
    PLAN_API_URL,
    PLAN_AUTHORIZE_URL,
    PLAN_ISSUER,
    PLAN_JWKS_URL,
    PLAN_SCOPE,
    PLAN_TOKEN_URL,
    PLAN_USAGE_URL,
    PLAN_USE_SCOPE,
    REFRESH_TOKEN,
    SCOPE,
    SUBJECT,
    ChatGPTPlanTokenManager,
    PlanSignInError,
    grant_version,
    load_plan_state,
    oauth_error_code,
    plan_host_id,
    plan_state_path,
    save_declined_grant,
    save_registration,
    token_updates,
)

REGISTRATION_CLIENT_ID = "dynamic_agent_client"
AGENT_NAME = "kerkov"
CALLBACK_HOST = "127.0.0.1"
# Registered with the first sign-in; OpenAI lets only the port change later.
CALLBACK_PATH = "/auth/callback"
PLAN_WELCOME = (
    "You're using your ChatGPT plan. Eligible requests from Kerkov use your plan's "
    f"included usage or credits. Manage usage: {PLAN_USAGE_URL}"
)

_CLIENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CLOCK_SKEW_SECONDS = 60


class ChatGPTPlanLoginFlow(OAuthLoginFlow):
    """Register Kerkov with a ChatGPT account once, then sign in to it again."""

    def __init__(self, config: ConfigManager) -> None:
        self.state_path = self.configured_state_path(config)
        self._timeout_seconds = config.max_timeout_seconds
        self._redirect = urllib.parse.urlsplit(
            f"http://{CALLBACK_HOST}:{_loopback_redirect(config).port}{CALLBACK_PATH}"
        )
        self.bind_host = _callback_bind_host(config, CALLBACK_HOST)
        saved = load_plan_state(self.state_path)
        self._client_id = saved.get(CLIENT_ID)
        self._registering = self._client_id is None
        self._subject = saved.get(SUBJECT)
        self.first_sign_in = GRANTED not in saved
        self._grant_version = grant_version(self.state_path)
        self._verifier = _generate_code_verifier()
        self._state = secrets.token_urlsafe(24)
        self._nonce = secrets.token_urlsafe(24)
        self.authorize_url = self._build_authorize_url(saved)

    def _build_authorize_url(self, saved: Dict[str, str]) -> str:
        params = {
            "client_id": self._client_id or REGISTRATION_CLIENT_ID,
            "ext_agent_host_id": plan_host_id(self.state_path),
            "response_type": "code",
            "redirect_uri": self._redirect.geturl(),
            "scope": PLAN_SCOPE,
            "resource": PLAN_API_URL,
            "state": self._state,
            "nonce": self._nonce,
            "code_challenge_method": "S256",
            "code_challenge": _generate_code_challenge(self._verifier),
        }
        if self._registering:
            params["agent_name_hint"] = AGENT_NAME
        elif SCOPE in saved and PLAN_USE_SCOPE not in saved[SCOPE].split():
            # A routine sign-in skips the consent page where plan use is allowed.
            params["prompt"] = "consent"
        if EMAIL in saved:
            params["login_hint"] = saved[EMAIL]
        return f"{PLAN_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    @staticmethod
    def configured_state_path(config: ConfigManager) -> Path:
        return plan_state_path(config)

    def wait_for_callback(self, *args: Any, **kwargs: Any) -> Dict[str, Optional[str]]:
        result = super().wait_for_callback(*args, **kwargs)
        if result["code"]:
            error = self._callback_problem(result["client_id"], result["iss"])
            if error:
                return {**result, "code": None, "error": error}
        return result

    def manual_code(self, raw: str) -> str:
        raw = raw.strip()
        if not raw:
            raise ValueError("No authorization code found in pasted input.")
        if "://" not in raw:
            if self._registering:
                raise ValueError(
                    "Paste the full URL from the browser's address bar. The first "
                    "sign-in also needs the client ID it contains."
                )
            return raw
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query)

        def value(name: str) -> str:
            return query.get(name, [""])[0]

        if not secrets.compare_digest(value("state").encode(), self._state.encode()):
            raise ValueError("Pasted callback state did not match expected state.")
        if value("error"):
            raise ValueError("Sign-in was not completed in the browser.")
        if not value("code"):
            raise ValueError("No authorization code found in pasted input.")
        error = self._callback_problem(value("client_id") or None, value("iss") or None)
        if error:
            raise ValueError(f"The pasted callback cannot be used: {error}.")
        return value("code")

    def _callback_problem(
        self, client_id: Optional[str], issuer: Optional[str]
    ) -> Optional[str]:
        """Take the client ID of a new registration, or say why it is unusable."""
        if issuer is not None and issuer != PLAN_ISSUER:
            return "issuer_mismatch"
        if not self._registering:
            return (
                "client_id_mismatch"
                if client_id not in {None, self._client_id}
                else None
            )
        if client_id is None or client_id == REGISTRATION_CLIENT_ID:
            return "missing_client_id"
        if not _CLIENT_ID_PATTERN.fullmatch(client_id):
            return "invalid_client_id"
        self._client_id = client_id
        return None

    def exchange(self, code: str) -> Dict[str, str]:
        client_id = self._client_id
        if client_id is None:
            raise PlanSignInError("The sign-in did not return a client ID.")
        if self._registering:
            # Kept even if the rest fails, so a retry does not register again.
            save_registration(self.state_path, client_id)
        # Signing out from here on is newer than this sign-in and must win.
        self._grant_version = (client_id, grant_version(self.state_path)[1])
        with httpx.Client(timeout=self._timeout_seconds) as client:
            response = client.post(
                PLAN_TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "code_verifier": self._verifier,
                    "redirect_uri": self._redirect.geturl(),
                    "resource": PLAN_API_URL,
                },
            )
        if response.status_code >= 400:
            reason = oauth_error_code(response)
            raise PlanSignInError(
                f"OpenAI rejected the sign-in (HTTP {response.status_code}"
                f"{f', {reason}' if reason else ''}). Try signing in again."
            )
        data = response.json()
        updates = token_updates(data)
        claims = verify_id_token(
            data.get("id_token"), client_id, self._nonce, self._timeout_seconds
        )
        if self._subject is not None and claims["sub"] != self._subject:
            raise PlanSignInError(
                "That is a different ChatGPT account from the one Kerkov is "
                "registered with. Choose the same account, or delete "
                f"{self.state_path} to register another one."
            )
        email = claims.get("email")
        identity = {SUBJECT: claims["sub"], SCOPE: updates.get(SCOPE, "")}
        if isinstance(email, str) and email:
            identity[EMAIL] = email
        if PLAN_USE_SCOPE not in identity[SCOPE].split():
            save_declined_grant(self.state_path, identity)
            raise PlanSignInError(
                "ChatGPT plan use was not allowed for Kerkov. Sign in again and allow "
                "it, or choose another provider."
            )
        if REFRESH_TOKEN not in updates:
            raise PlanSignInError("OpenAI did not return a refresh token.")
        return {**updates, **identity, CLIENT_ID: client_id, GRANTED: "1"}

    def install(
        self,
        updates: Dict[str, str],
        existing: Optional[CodexTokenManager] = None,
    ) -> ChatGPTPlanTokenManager:
        manager = (
            existing
            if isinstance(existing, ChatGPTPlanTokenManager)
            and existing.state_path == self.state_path
            else ChatGPTPlanTokenManager(self.state_path, self._timeout_seconds)
        )
        manager.install_grant(updates, self._grant_version)
        return manager


def verify_id_token(
    id_token: Any, client_id: str, nonce: str, timeout_seconds: int
) -> Dict[str, Any]:
    """Return the claims of an ID token OpenAI signed for this sign-in attempt."""
    if not isinstance(id_token, str) or not id_token:
        raise PlanSignInError("OpenAI did not return an ID token.")
    with httpx.Client(timeout=timeout_seconds) as client:
        response = client.get(PLAN_JWKS_URL)
        response.raise_for_status()
        published = response.json()
    try:
        key = jwt.PyJWKSet.from_dict(published)[
            jwt.get_unverified_header(id_token).get("kid", "")
        ]
        claims: Dict[str, Any] = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=PLAN_ISSUER,
            leeway=_CLOCK_SKEW_SECONDS,
            options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"]},
        )
    except (jwt.PyJWTError, KeyError, AttributeError, TypeError) as exc:
        raise PlanSignInError(
            f"OpenAI's ID token could not be verified ({type(exc).__name__})."
        ) from exc
    if claims["aud"] not in (client_id, [client_id]):
        raise PlanSignInError("OpenAI's ID token was issued to more than this client.")
    if not secrets.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
        raise PlanSignInError(
            "OpenAI's ID token does not belong to this sign-in attempt."
        )
    return claims


def run_plan_browser_login(
    config: ConfigManager, timeout_seconds: int = 300
) -> Tuple[bool, str]:
    try:
        flow = ChatGPTPlanLoginFlow(config)
        print("\nOpening browser to continue with ChatGPT...")
        complete_browser_login(
            flow, timeout_seconds, "paste the full URL from the address bar:"
        )
    except ValueError as exc:
        return False, str(exc)
    message = f"ChatGPT plan sign-in complete. Tokens saved to {flow.state_path}."
    return True, f"{message}\n{PLAN_WELCOME}" if flow.first_sign_in else message
