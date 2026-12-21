"""The shared TLS context: loaded once, never on the event loop's thread."""

import asyncio
import ssl
import threading
from typing import Any, Awaitable, Callable, List

import httpx
import pytest

from kerkov.core import tls
from kerkov.core.intel.cve_sources import EpssSource
from kerkov.core.websearch.searxng_backend import SearxngBackend
from kerkov.core.websearch.tavily_backend import TavilyBackend
from kerkov.models.basic_models import Message
from kerkov.providers.codex.daybreak import DaybreakChoice
from kerkov.providers.codex.provider import CodexProvider
from kerkov.providers.nvidia_provider import NvidiaProvider
from kerkov.providers.ollama_provider import OllamaProvider
from kerkov.providers.openrouter_provider import OpenRouterProvider
from kerkov.tools.http_tool import HTTPTool
from kerkov.tools.read_url_tool import ReadUrlTool

_URL = "https://service.test"


@pytest.fixture
def ca_loads(monkeypatch: pytest.MonkeyPatch) -> List[int]:
    """The thread of every CA bundle load; requests fail before any network use."""
    loads: List[int] = []
    create = ssl.create_default_context

    def record(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        loads.append(threading.get_ident())
        return create(*args, **kwargs)

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(tls, "_context", None)
    monkeypatch.setattr(ssl, "create_default_context", record)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    return loads


def _codex() -> CodexProvider:
    provider = CodexProvider.__new__(CodexProvider)
    provider.__dict__.update(
        model="m",
        timeout_seconds=5,
        session_id=None,
        token_manager=None,
        _temperature_warned=True,
        daybreak=DaybreakChoice.AUTO,
        _ensure_auth=lambda **_: None,
        _resolve_responses_url=lambda: _URL,
        _build_headers=lambda: {},
    )
    return provider


_HELLO = [Message(role="user", content="hello")]
_REQUESTS: dict[str, Callable[[], Awaitable[Any]]] = {
    "codex": lambda: _codex().complete(_HELLO),
    "openai-compatible": lambda: NvidiaProvider("k", _URL, "m").complete(_HELLO),
    "openrouter": lambda: OpenRouterProvider("k", _URL, "a/m")._fetch_model_metadata(),
    "ollama": lambda: OllamaProvider(_URL, "m").complete(_HELLO),
    "ollama-window": lambda: OllamaProvider(_URL, "m").get_max_context_tokens(),
    "tavily": lambda: TavilyBackend("k", 5).search("q", 1),
    "searxng": lambda: SearxngBackend(_URL, 5).search("q", 1),
    "cve": lambda: EpssSource(5).fetch("CVE-2024-0001"),
    "http": lambda: HTTPTool().execute({"url": _URL, "method": "GET"}),
    "read_url": lambda: ReadUrlTool()._fetch_html(_URL),
}


@pytest.mark.parametrize("name", _REQUESTS)
def test_requests_share_one_context_loaded_off_the_loop(
    name: str, ca_loads: List[int]
) -> None:
    async def scenario() -> None:
        for _ in range(2):
            await asyncio.gather(_REQUESTS[name](), return_exceptions=True)

    asyncio.run(scenario())
    assert len(ca_loads) == 1
    assert ca_loads[0] != threading.get_ident()


def test_the_shared_context_verifies_certificates() -> None:
    context = asyncio.run(tls.shared_tls_context())
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname
