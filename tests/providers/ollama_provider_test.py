"""Selected Ollama models must support chat before a provider is installed."""

import asyncio
import base64
import json
from unittest.mock import MagicMock

import httpx
import pytest

from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.config_manager import (
    USER_SETTINGS_FILE_ENV_VAR,
    ConfigManager,
    load_config,
)
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers import create_provider_from_name
from kerkov.providers.base_provider import (
    ContextOverflowError,
    IncompleteStreamError,
    conversation_scope,
)
from kerkov.providers.model_catalog import ModelCatalogError
from kerkov.providers.ollama_provider import OllamaProvider
from kerkov.tools.tool_suite import ToolSuite


def _mock_server(monkeypatch, handler):
    client_type = httpx.Client
    monkeypatch.setattr(
        "kerkov.providers.ollama_provider.httpx.Client",
        lambda **kwargs: client_type(**kwargs, transport=httpx.MockTransport(handler)),
    )


def _assert_metadata_request(request: httpx.Request) -> None:
    assert request.method == "POST"
    assert request.url.path == "/api/show"
    assert json.loads(request.content) == {"name": "selected-model"}


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({"capabilities": ["completion"]}, True),
        ({"capabilities": ["completion", "tools", "vision"]}, True),
        ({"capabilities": ["embedding"]}, False),
        ({"capabilities": []}, False),
        ({"capabilities": None}, False),
        ({"capabilities": "completion"}, False),
        ({"capabilities": {"completion": True}}, False),
        ({"capabilities": ["completion", None]}, False),
        ({"error": "model unavailable"}, False),
        ([], False),
        (None, False),
    ],
)
def test_selected_model_capabilities_are_checked_without_inference(
    monkeypatch, metadata, expected
):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, content=json.dumps(metadata))

    _mock_server(monkeypatch, respond)
    provider = OllamaProvider("http://localhost:11434", "selected-model")
    assert provider.validate_model() is expected
    (request,) = requests
    _assert_metadata_request(request)
    assert provider.model == "selected-model"


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"message": {"role": "assistant", "content": "Hi"}, "done": True}, True),
        (200, {"message": {"role": "assistant", "content": ""}, "done": True}, True),
        (200, {"error": "model does not support chat"}, False),
        (200, {"message": {"role": "assistant"}, "done": False}, False),
        (200, {"message": {"role": "user"}, "done": True}, False),
        (200, {"message": "invalid", "done": True}, False),
        (200, [], False),
        (400, {"message": {"role": "assistant", "content": "Hi"}, "done": True}, False),
        (503, {"message": {"role": "assistant", "content": "Hi"}, "done": True}, False),
    ],
)
def test_older_server_requires_minimal_successful_chat_probe(
    monkeypatch, status, payload, expected
):
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {}})
        return httpx.Response(status, json=payload)

    _mock_server(monkeypatch, respond)
    provider = OllamaProvider("http://localhost:11434", "selected-model")
    assert provider.validate_model() is expected
    show, chat = requests
    _assert_metadata_request(show)
    assert chat.method == "POST"
    assert chat.url.path == "/api/chat"
    assert json.loads(chat.content) == {
        "model": "selected-model",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": False,
        "options": {"num_predict": 1},
    }


@pytest.mark.parametrize("failure", ["missing", "timeout", "invalid_json"])
def test_failed_metadata_rejects_without_probing_or_logging_response_body(
    monkeypatch, caplog, failure
):
    requests = []

    def respond(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private response detail", request=request)
        if failure == "missing":
            return httpx.Response(
                404,
                json={
                    "capabilities": ["completion"],
                    "info": "private response detail",
                },
            )
        return httpx.Response(200, text="private response detail")

    _mock_server(monkeypatch, respond)
    provider = OllamaProvider("http://localhost:11434", "selected-model")
    assert provider.validate_model() is False
    (request,) = requests
    _assert_metadata_request(request)
    assert "private response detail" not in caplog.text


def test_connection_does_not_require_default_model_to_be_pulled(monkeypatch):
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json={"models": [{"name": "llama3.1"}]})

    _mock_server(monkeypatch, respond)
    provider = OllamaProvider("http://localhost:11434", "gpt-oss")
    assert provider.validate_connection()
    assert seen == [("GET", "/api/tags")]


def _refused(request):
    try:
        raise ConnectionRefusedError(10061, "actively refused")
    except ConnectionRefusedError as exc:
        raise httpx.ConnectError(f"refused {request.url}") from exc


def _timed_out(request):
    raise httpx.ConnectTimeout(f"timed out {request.url}")


def _unreachable(request):
    raise httpx.ConnectError(f"name resolution failed {request.url}")


def test_model_catalog_lists_named_models(monkeypatch):
    def respond(request):
        assert request.method == "GET"
        assert request.url.path == "/api/tags"
        return httpx.Response(
            200, json={"models": [{"name": "llama3"}, {}, {"name": ""}, "x"]}
        )

    _mock_server(monkeypatch, respond)
    assert OllamaProvider("http://localhost:11434", "m").list_models() == ["llama3"]


def test_empty_model_catalog_is_not_an_error(monkeypatch):
    _mock_server(monkeypatch, lambda request: httpx.Response(200, json={"models": []}))
    assert OllamaProvider("http://localhost:11434", "m").list_models() == []


@pytest.mark.parametrize(
    "handler, message",
    [
        (
            _refused,
            "Couldn't reach Ollama at http://localhost:11434 (connection refused).",
        ),
        (_timed_out, "Couldn't reach Ollama at http://localhost:11434 (timed out)."),
        (
            _unreachable,
            "Couldn't reach Ollama at http://localhost:11434 (connection failed).",
        ),
        (
            lambda request: httpx.Response(404, text="404 page body"),
            "Ollama at http://localhost:11434 returned HTTP 404 Not Found "
            "for its model list.",
        ),
        (
            lambda request: httpx.Response(200, text="<html>proxy login</html>"),
            "Ollama at http://localhost:11434 returned an unreadable model list.",
        ),
        (
            lambda request: httpx.Response(200, json={"error": "nope"}),
            "Ollama at http://localhost:11434 returned an unreadable model list.",
        ),
    ],
)
def test_model_catalog_failures_name_their_cause(monkeypatch, handler, message):
    _mock_server(monkeypatch, handler)
    with pytest.raises(ModelCatalogError) as caught:
        OllamaProvider("http://localhost:11434", "m").list_models()
    assert str(caught.value) == message


def test_model_catalog_failure_hides_endpoint_userinfo_path_and_query(monkeypatch):
    _mock_server(monkeypatch, _refused)
    provider = OllamaProvider(
        "https://operator:hunter2@ollama.internal:8443/proxy-token?key=abc", "m"
    )
    with pytest.raises(ModelCatalogError) as caught:
        provider.list_models()
    assert str(caught.value) == (
        "Couldn't reach Ollama at https://ollama.internal:8443 (connection refused)."
    )
    assert caught.value.__cause__ is None


def test_ledger_stays_high_without_a_verified_prefix_cache():
    provider = OllamaProvider("http://localhost:11434", "selected-model")

    assert provider.caches_prompt_prefix is False


_REPLY = {"message": {"role": "assistant", "content": "ok"}, "done": True}
_OVERFLOWS = [
    "the input length exceeds the context length",
    "request (40000 tokens) exceeds the available context size (32768 tokens), "
    "try increasing it",
]


def _mock_chat_server(monkeypatch, *, model_window=131072, chat=None):
    """Serve model metadata and chat replies, returning the chat payloads seen."""
    client_type = httpx.AsyncClient
    payloads = []

    def respond(request):
        if request.url.path == "/api/show":
            if model_window is None:
                return httpx.Response(500)
            return httpx.Response(
                200, json={"model_info": {"llama.context_length": model_window}}
            )
        assert request.url.path == "/api/chat"
        payloads.append(json.loads(request.content))
        return chat or httpx.Response(200, json=_REPLY)

    monkeypatch.setattr(
        "kerkov.providers.ollama_provider.httpx.AsyncClient",
        lambda **kwargs: client_type(**kwargs, transport=httpx.MockTransport(respond)),
    )
    return payloads


def test_empty_response_keeps_content_empty(monkeypatch):
    chat = httpx.Response(200, json={"message": {"content": ""}, "done": True})
    _mock_chat_server(monkeypatch, chat=chat)
    assert _complete(OllamaProvider("http://localhost:11434", "m")).content == ""


def _complete(provider, *, streaming=False, **kwargs):
    on_delta = (lambda _text: None) if streaming else None
    return asyncio.run(
        provider.complete(
            [Message(role="user", content="go")], on_delta=on_delta, **kwargs
        )
    )


@pytest.mark.parametrize("streaming", [False, True])
def test_chat_sends_every_tool_and_refuses_silent_truncation(monkeypatch, streaming):
    payloads = _mock_chat_server(monkeypatch)
    tools = ToolSuite.get_tools(config=ConfigManager())

    _complete(
        OllamaProvider("http://localhost:11434", "m"), streaming=streaming, tools=tools
    )

    (payload,) = payloads
    assert [tool["function"]["name"] for tool in payload["tools"]] == [
        tool.name for tool in tools
    ]
    assert payload["options"]["num_ctx"] == 32768
    assert "num_predict" not in payload["options"]
    assert payload["truncate"] is False


@pytest.mark.parametrize("streaming", [False, True])
def test_chat_forwards_the_output_budget(monkeypatch, streaming):
    payloads = _mock_chat_server(monkeypatch, model_window=8192)
    provider = OllamaProvider("http://localhost:11434", "m")

    _complete(provider, streaming=streaming, max_tokens=37, temperature=0.0)

    assert "think" not in payloads[0]
    assert payloads[0]["options"] == {
        "num_ctx": 8192,
        "num_predict": 37,
        "temperature": 0.0,
    }


@pytest.mark.parametrize("recorded", [False, True])
def test_only_compaction_requests_no_thinking(monkeypatch, recorded):
    payloads = _mock_chat_server(monkeypatch)
    tracker = TokenTracker()
    session = LoopSession(
        provider=OllamaProvider("http://localhost:11434", "qwen3"),
        history=[],
        tools=[],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=1,
        engagement_store=MagicMock() if recorded else None,
        compactor=ContextCompactor(tracker, 8192, 0.65, 200),
        token_tracker=tracker,
    )

    async def scenario():
        summarize = ConversationEngine()._make_summarize_fn(session)
        assert await summarize("Summarize") == "ok"
        await session.provider.complete(
            [Message(role="user", content="Summarize")], temperature=0.0, max_tokens=200
        )

    asyncio.run(scenario())

    summary, chat = payloads
    assert summary["options"]["num_predict"] == 200
    assert summary["think"] is False
    assert "think" not in chat


def test_a_compliance_summary_requests_no_thinking(monkeypatch):
    payloads = _mock_chat_server(monkeypatch)
    provider = OllamaProvider("http://localhost:11434", "qwen3")

    async def scenario():
        with conversation_scope(None, purpose="compliance_summary"):
            await provider.complete(
                [Message(role="user", content="Summarize")],
                max_tokens=3072,
                reasoning_effort=ReasoningEffort.LOW,
            )

    asyncio.run(scenario())

    assert payloads[0]["think"] is False


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("reason", ["length", "stop"])
def test_output_limit_is_reported_without_losing_chat_text(
    monkeypatch, streaming, reason
):
    chat = httpx.Response(200, json={**_REPLY, "done_reason": reason})
    _mock_chat_server(monkeypatch, chat=chat)
    provider = OllamaProvider("http://localhost:11434", "m")

    response = _complete(provider, streaming=streaming, max_tokens=37)

    assert response.content == "ok"
    assert response.output_limit_reached is (reason == "length")


@pytest.mark.parametrize(
    "model_window, expected", [(131072, 16384), (8192, 8192), (None, 16384)]
)
def test_reported_window_is_the_one_requested(monkeypatch, model_window, expected):
    payloads = _mock_chat_server(monkeypatch, model_window=model_window)
    provider = OllamaProvider("http://localhost:11434", "m", num_ctx=16384)

    _complete(provider)

    assert payloads[0]["options"]["num_ctx"] == expected
    assert asyncio.run(provider.get_max_context_tokens()) == expected


def test_configured_window_reaches_the_provider(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("OLLAMA_NUM_CTX", "65536")
    payloads = _mock_chat_server(monkeypatch)

    config = load_config(env_file=str(tmp_path / "missing.env"))
    _complete(create_provider_from_name(config, "ollama"))

    assert payloads[0]["options"]["num_ctx"] == 65536


@pytest.mark.parametrize("overflow", _OVERFLOWS)
@pytest.mark.parametrize("streaming, status", [(False, 400), (True, 400), (True, 200)])
def test_oversized_prompt_error_names_the_setting(
    monkeypatch, streaming, status, overflow
):
    chat = httpx.Response(status, text=json.dumps({"error": overflow}) + "\n")
    _mock_chat_server(monkeypatch, chat=chat)

    with pytest.raises(
        ContextOverflowError, match=r"32,768-token context.*OLLAMA_NUM_CTX"
    ) as caught:
        _complete(OllamaProvider("http://localhost:11434", "m"), streaming=streaming)
    assert overflow not in str(caught.value)
    assert "localhost" not in str(caught.value)


@pytest.mark.parametrize("streaming, status", [(False, 500), (True, 500), (True, 200)])
def test_other_server_errors_keep_their_detail(monkeypatch, streaming, status):
    chat = httpx.Response(status, text=json.dumps({"error": "out of memory"}) + "\n")
    _mock_chat_server(monkeypatch, chat=chat)

    with pytest.raises(ValueError, match="out of memory") as caught:
        _complete(OllamaProvider("http://localhost:11434", "m"), streaming=streaming)
    assert not isinstance(caught.value, ContextOverflowError)


@pytest.mark.parametrize("cause", ["out of memory", "exceeds the context length"])
@pytest.mark.parametrize("streaming, status", [(False, 500), (True, 500), (True, 200)])
def test_echoed_credentials_stay_out_of_the_error_and_log(
    monkeypatch, caplog, streaming, status, cause
):
    token = base64.b64encode(b"operator:synthetic-pass").decode()
    detail = f"{cause}; sent Basic {token} to http://operator:synthetic-pass@proxy/"
    chat = httpx.Response(status, text=json.dumps({"error": detail}) + "\n")
    _mock_chat_server(monkeypatch, chat=chat)
    provider = OllamaProvider("http://operator:synthetic-pass@localhost:11434", "m")
    caplog.clear()

    with pytest.raises(ValueError) as caught:
        _complete(provider, streaming=streaming)

    assert cause in caplog.text
    for text in (str(caught.value), caplog.text):
        assert token not in text
        assert "synthetic-pass" not in text


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "counts, expected_total",
    [
        ({"prompt_eval_count": None, "eval_count": None}, None),
        ({"prompt_eval_count": 0, "eval_count": 0}, 0),
        ({"prompt_eval_count": "18", "eval_count": 4}, 22),
        ({"prompt_eval_count": "n/a", "eval_count": 4}, None),
        ({"prompt_eval_count": 18, "eval_count": []}, None),
        ({"prompt_eval_count": -1, "eval_count": 4}, None),
        ({"prompt_eval_count": True, "eval_count": 4}, None),
    ],
)
def test_completed_reply_survives_unusable_counts(
    monkeypatch, counts, expected_total, streaming
):
    _mock_chat_server(monkeypatch, chat=httpx.Response(200, json={**_REPLY, **counts}))

    response = _complete(
        OllamaProvider("http://localhost:11434", "m"), streaming=streaming
    )

    assert response.content == "ok"
    total = None if response.usage is None else response.usage.total_tokens
    assert total == expected_total


def test_malformed_counts_do_not_complete_an_interrupted_stream(monkeypatch):
    chat = httpx.Response(200, json={**_REPLY, "done": False, "eval_count": "?"})
    _mock_chat_server(monkeypatch, chat=chat)
    with pytest.raises(IncompleteStreamError):
        _complete(OllamaProvider("http://localhost:11434", "m"), streaming=True)
