"""A scripted OpenAI for the ChatGPT plan sign-in tests."""

import json
import time
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from kerkov.core.config_manager import ConfigManager
from kerkov.providers.codex import plan_auth
from kerkov.providers.codex.plan_auth import update_plan_state

ISSUED_CLIENT = "oaiapp_issued"
SUBJECT = "user-1"
SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KEY_ID = "test-key"


def plan_config(tmp_path: Path, **settings) -> ConfigManager:
    return ConfigManager(
        codex_state_path=str(tmp_path / "auth.json"),
        CODEX_SIGN_IN="plan",
        **settings,
    )


def save_signed_in(config: ConfigManager, **overrides) -> Path:
    path = plan_auth.plan_state_path(config)
    update_plan_state(
        path,
        {
            plan_auth.CLIENT_ID: ISSUED_CLIENT,
            plan_auth.SUBJECT: SUBJECT,
            plan_auth.GRANTED: "1",
            plan_auth.EMAIL: "user@example.com",
            plan_auth.SCOPE: plan_auth.PLAN_SCOPE,
            plan_auth.ACCESS_TOKEN: "access-1",
            plan_auth.REFRESH_TOKEN: "refresh-1",
            plan_auth.TOKEN_EXPIRES_AT: str(int(time.time()) + 3600),
            **overrides,
        },
    )
    return path


def id_token(*, key=SIGNING_KEY, kid=_KEY_ID, **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": plan_auth.PLAN_ISSUER,
        "aud": ISSUED_CLIENT,
        "sub": SUBJECT,
        "email": "user@example.com",
        "iat": now,
        "exp": now + 600,
        **claims,
    }
    return jwt.encode(
        {name: value for name, value in payload.items() if value is not None},
        key,
        algorithm="RS256",
        headers={"kid": kid},
    )


def token_response(**overrides) -> dict:
    return {
        "access_token": "access-2",
        "refresh_token": "refresh-2",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": plan_auth.PLAN_SCOPE,
        **overrides,
    }


class FakeOpenAI:
    """Answers the sign-in endpoints and records every request."""

    def __init__(self, monkeypatch) -> None:
        self.requests: list[httpx.Request] = []
        self.token_replies: list = []
        self.revoke_replies: list = []
        self.discovery = {
            "revocation_endpoint": f"{plan_auth.PLAN_ISSUER}/api/accounts/oauth/revoke"
        }
        real_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(self._answer), **kwargs
            ),
        )

    def forms(self, suffix: str) -> list[dict[str, str]]:
        return [
            dict(parse_qsl(request.content.decode()))
            for request in self.requests
            if request.url.path.endswith(suffix)
        ]

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url == plan_auth.PLAN_JWKS_URL:
            jwk = json.loads(
                jwt.algorithms.RSAAlgorithm.to_jwk(SIGNING_KEY.public_key())
            )
            return httpx.Response(
                200, json={"keys": [{**jwk, "kid": _KEY_ID, "alg": "RS256"}]}
            )
        if url == plan_auth.PLAN_DISCOVERY_URL:
            return httpx.Response(200, json=self.discovery)
        if url == plan_auth.PLAN_TOKEN_URL:
            return self._reply(self.token_replies.pop(0), request)
        if request.url.path == "/v1/models" and request.url.host == "api.openai.com":
            return httpx.Response(
                200, json={"models": [{"slug": "gpt-6.1-sol", "visibility": "list"}]}
            )
        if url == self.discovery["revocation_endpoint"]:
            return self._reply(self.revoke_replies.pop(0), request)
        raise AssertionError(f"Unexpected request to {url}")

    @staticmethod
    def _reply(reply, request: httpx.Request) -> httpx.Response:
        if callable(reply):
            reply = reply(request)
        if isinstance(reply, Exception):
            raise reply
        return reply


def query(url: str) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}
