"""Tests for the OpenRouter provider's OpenAI-compatible message handling."""

import asyncio
import json
from typing import Optional
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel, Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.findings_ledger import LEDGER_HEADER
from kerkov.models.basic_models import Message
from kerkov.providers import create_provider_from_name, list_providers
from kerkov.providers.openrouter_provider import OpenRouterProvider
from kerkov.routing.measurement import summarize_engagement
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


def _provider() -> OpenRouterProvider:
    return OpenRouterProvider(
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-4",
        http_referer="https://kerkov.example",
        app_title="Kerkov Test",
    )


class _NestedParams(BaseModel):
    title: str = Field(min_length=1)
    value: str


class _FakeParams(ToolParams):
    title: str = Field(description="Finding title")
    query: str = Field(description="Thing to inspect")
    nested: Optional[_NestedParams] = Field(None, description="Optional nested input")


class _FakeTool(BaseTool):
    def __init__(self) -> None:
        super().__init__("fake_tool", "fake tool")

    def get_params_class(self):
        return _FakeParams

    async def run(self, toolParams: _FakeParams) -> ToolResult:
        return ToolResult(success=True, output=toolParams.query)

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams) -> Optional[str]:
        return None


def test_headers_include_auth_and_optional_attribution() -> None:
    headers = _provider()._headers

    assert headers["Authorization"] == "Bearer test-key"
    assert headers["HTTP-Referer"] == "https://kerkov.example"
    assert headers["X-OpenRouter-Title"] == "Kerkov Test"


@pytest.mark.parametrize("status", [200, 401, 403, 503])
def test_validation_checks_key_when_public_catalog_succeeds(status, caplog):
    provider = _provider()
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": provider.model}]})
        return httpx.Response(
            status,
            json=(
                {"data": {"label": "credential"}}
                if status == 200
                else {"error": {"message": "bad test-key"}}
            ),
        )

    client_type = httpx.Client
    with patch(
        "kerkov.providers.openrouter_provider.httpx.Client",
        side_effect=lambda **kwargs: client_type(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        assert provider.list_models() == [provider.model]
        assert provider.validate_connection() is (status == 200)
    check = requests[-1]
    assert check.method == "GET"
    assert check.url.path == "/api/v1/key"
    assert check.headers["Authorization"] == "Bearer test-key"
    assert not check.content
    assert "test-key" not in caplog.text


@pytest.mark.parametrize("payload", [{}, {"error": "failed"}, {"data": []}])
def test_validation_rejects_non_key_success_body(payload):
    provider = _provider()
    client = httpx.Client(
        base_url=provider.base_url,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload)
        ),
    )
    with patch(
        "kerkov.providers.openrouter_provider.httpx.Client", return_value=client
    ):
        assert provider.validate_connection() is False


@pytest.mark.parametrize(
    ("base_url", "hosted"),
    [
        ("https://openrouter.ai/api/v1", True),
        ("https://OPENROUTER.ai:443/api/v1/", True),
        ("https://proxy.example/v1", False),
        ("http://127.0.0.1:8080/v1", False),
        ("https://openrouter.ai.proxy.example/api/v1", False),
        ("https://proxy.example/openrouter.ai/api/v1", False),
        ("https://openrouter.ai:8443/api/v1", False),
        ("https://openrouter.ai/custom/v1", False),
        ("http://openrouter.ai/api/v1", False),
        ("https://user@openrouter.ai/api/v1", False),
    ],
)
def test_validation_uses_key_route_only_for_canonical_hosted_api(base_url, hosted):
    provider = _provider()
    provider.base_url = base_url
    requests = []

    def respond(request):
        requests.append(request)
        payload = (
            {"data": {"label": "credential"}}
            if hosted
            else {"data": [{"id": "different-from-configured-model"}]}
        )
        return httpx.Response(200, json=payload)

    client = httpx.Client(
        base_url=provider.base_url, transport=httpx.MockTransport(respond)
    )
    with patch(
        "kerkov.providers.openrouter_provider.httpx.Client", return_value=client
    ):
        assert provider.validate_connection() is True
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path.endswith("/key" if hosted else "/models")
    assert not requests[0].content


@pytest.mark.parametrize("suffix", ["?route=proxy", "#proxy"])
def test_url_metadata_does_not_identify_canonical_hosted_api(suffix):
    provider = _provider()
    provider.base_url += suffix
    assert provider._is_hosted_openrouter() is False


@pytest.mark.parametrize("status", [200, 401, 403, 503])
def test_custom_endpoint_validates_model_access_when_catalog_is_public(status, caplog):
    provider = _provider()
    provider.base_url = "https://proxy.example/compatible/v1"
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": provider.model}]})
        if request.url.path.endswith("/key"):
            return httpx.Response(404, json={"error": "Unsupported endpoint"})
        return httpx.Response(
            status,
            json=(
                {"choices": [{"message": {"role": "assistant", "content": None}}]}
                if status == 200
                else {"error": {"message": "bad test-key"}}
            ),
        )

    client_type = httpx.Client
    with patch(
        "kerkov.providers.openrouter_provider.httpx.Client",
        side_effect=lambda **kwargs: client_type(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        assert provider.list_models() == [provider.model]
        assert provider.validate_model() is (status == 200)
    assert len(requests) == 2
    check = requests[-1]
    assert check.method == "POST"
    assert check.url.path == "/compatible/v1/chat/completions"
    assert check.headers["Authorization"] == "Bearer test-key"
    assert json.loads(check.content) == {
        "model": provider.model,
        "messages": [{"role": "user", "content": "Hi"}],
        "max_tokens": 1,
        "stream": False,
    }
    assert "test-key" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"data": {"label": "not-a-completion"}},
        {"error": "failed"},
        {"choices": []},
        {"choices": {}},
        {"choices": [None]},
        {"choices": [{}]},
        {"choices": [{"message": "wrong-type"}]},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"role": "user", "content": "echo"}}]},
        {"choices": [{"message": {"role": "assistant", "content": {}}}]},
    ],
)
def test_custom_endpoint_rejects_malformed_completion_payload(payload):
    provider = _provider()
    provider.base_url = "https://proxy.example/v1"
    client = httpx.Client(
        base_url=provider.base_url,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=payload)
        ),
    )
    with patch(
        "kerkov.providers.openrouter_provider.httpx.Client", return_value=client
    ):
        assert provider.validate_model() is False


@pytest.mark.parametrize("streaming", [False, True])
def test_cached_usage_is_preserved_and_priced(tmp_path, streaming):
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 15,
        "total_tokens": 115,
        "prompt_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 20},
        "completion_tokens_details": {"reasoning_tokens": 5},
    }

    def respond(request):
        assert json.loads(request.content)["stream"] is streaming
        if streaming:
            chunks = [
                {"choices": [{"delta": {"content": "Answer"}}]},
                {"choices": [], "usage": usage},
            ]
            body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
            return httpx.Response(
                200,
                text=body + "data: [DONE]\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Answer"}}], "usage": usage},
        )

    provider = _provider()
    real_client = httpx.AsyncClient
    deltas = []
    with patch(
        "kerkov.providers.openrouter_provider.httpx.AsyncClient",
        side_effect=lambda **kwargs: real_client(
            **kwargs, transport=httpx.MockTransport(respond)
        ),
    ):
        response = asyncio.run(
            provider.complete(
                [Message(role="user", content="Question")],
                on_delta=deltas.append if streaming else None,
            )
        )

    assert response.content == "Answer"
    assert deltas == (["Answer"] if streaming else [])
    assert response.usage.model_dump() == {
        "prompt_tokens": 100,
        "completion_tokens": 15,
        "total_tokens": 115,
        "cache_read_tokens": 30,
        "cache_creation_tokens": 20,
        "cache_reported": True,
    }
    store = EngagementStore(tmp_path)
    store.start_engagement(
        mode="audit",
        model=provider.model,
        verbosity="standard",
        approval_mode="normal",
        provider="OpenRouterProvider",
    )
    store.record_model_call(
        provider="OpenRouterProvider",
        model=provider.model,
        usage=response.usage,
        elapsed_seconds=1,
        status="completed",
    )
    rates = {"input": 10, "output": 20, "cache_read": 1, "cache_write": 12.5}
    totals = summarize_engagement(
        tmp_path,
        store.engagement_id,
        {f"OpenRouterProvider/{provider.model}": rates},
    )["totals"]
    assert totals["estimated_cost_usd"] == pytest.approx(0.00108)
    assert totals["unpriced_calls"] == 0
    for missing_rate in ["cache_read", "cache_write"]:
        totals = summarize_engagement(
            tmp_path,
            store.engagement_id,
            {
                f"OpenRouterProvider/{provider.model}": {
                    name: rate for name, rate in rates.items() if name != missing_rate
                }
            },
        )["totals"]
        assert totals["estimated_cost_usd"] is None
        assert totals["unpriced_calls"] == 1


@pytest.mark.parametrize("details", [None, {}, {"cached_tokens": None}])
def test_missing_cache_details_default_to_zero(details):
    response = _provider()._parse_completion_response(
        {
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "prompt_tokens_details": details,
            }
        }
    )

    assert response.usage.prompt_tokens == 10
    assert response.usage.cache_read_tokens == 0
    assert response.usage.cache_creation_tokens == 0


def test_tool_calls_are_parsed_and_preserved_for_replay() -> None:
    response = _provider()._parse_completion_response(
        {
            "model": "openai/gpt-4",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Checking.",
                        "tool_calls": [
                            {
                                "id": "call_123",
                                "type": "function",
                                "function": {
                                    "name": "exec",
                                    "arguments": '{"command":"pwd"}',
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            },
        }
    )

    assert response.content == "Checking."
    assert response.tool_calls[0].tool_name == "exec"
    assert response.tool_calls[0].parameters == {"command": "pwd"}
    assert response.tool_calls[0].call_id == "call_123"
    assert response.usage.total_tokens == 15
    assert response.raw_response["output"][0]["tool_calls"][0]["id"] == "call_123"
    json.dumps(response.raw_response)


def test_missing_tool_call_id_uses_same_generated_id_for_raw_replay() -> None:
    response = _provider()._parse_completion_response(
        {
            "model": "openai/gpt-4",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "exec",
                                    "arguments": '{"command":"pwd"}',
                                },
                            }
                        ],
                    }
                }
            ],
        }
    )

    assert response.tool_calls[0].call_id
    assert (
        response.tool_calls[0].call_id
        == response.raw_response["output"][0]["tool_calls"][0]["id"]
    )


def test_tool_call_and_result_round_trip() -> None:
    raw_tool_calls = [
        {
            "id": "call_123",
            "type": "function",
            "function": {
                "name": "read_file",
                "arguments": '{"path":"README.md"}',
            },
        }
    ]
    messages = [
        Message(role="user", content="Read the README"),
        Message(
            role="assistant",
            content="",
            raw_blocks=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": raw_tool_calls,
                }
            ],
        ),
        Message(role="tool", content="contents", call_id="call_123"),
    ]

    converted = _provider()._convert_messages(messages)

    assert converted[1]["tool_calls"] == raw_tool_calls
    assert converted[2] == {
        "role": "tool",
        "content": "contents",
        "tool_call_id": "call_123",
    }


def test_cross_provider_function_blocks_convert_to_openai_tool_calls() -> None:
    converted = _provider()._convert_messages(
        [
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {"type": "text", "text": "I will call a tool."},
                    {
                        "type": "function_call",
                        "id": "call_abc",
                        "name": "process",
                        "args": {"action": "paste"},
                    },
                ],
            )
        ]
    )

    assert converted[0]["content"] == "I will call a tool."
    assert converted[0]["tool_calls"][0]["id"] == "call_abc"
    assert converted[0]["tool_calls"][0]["function"]["name"] == "process"
    arguments = converted[0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(arguments) == {"action": "paste"}


def test_responses_output_text_blocks_convert_to_plain_chat_content() -> None:
    converted = _provider()._convert_messages(
        [
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Prior answer."}],
                    }
                ],
            )
        ]
    )

    assert converted == [{"role": "assistant", "content": "Prior answer."}]


def test_tool_schema_resolves_defs_and_drops_schema_titles() -> None:
    schema = _provider()._convert_tool_schema(_FakeTool())
    parameters = schema["function"]["parameters"]

    assert schema["type"] == "function"
    assert schema["function"]["name"] == "fake_tool"
    assert "$defs" not in parameters
    assert "title" not in parameters


def test_tool_schema_preserves_title_parameters_at_each_level() -> None:
    parameters = _provider()._convert_tool_schema(_FakeTool())["function"]["parameters"]

    assert parameters["properties"]["title"] == {
        "type": "string",
        "description": "Finding title",
    }
    assert set(parameters["required"]) == {"title", "query"}
    nested = parameters["properties"]["nested"]
    assert nested["properties"]["title"] == {"type": "string", "minLength": 1}
    assert set(nested["required"]) == {"title", "value"}
    assert "title" not in nested


def test_model_context_limit_is_cached_without_defaulting_max_output() -> None:
    provider = _provider()

    async def fake_fetch():
        return {
            "context_length": 32000,
            "top_provider": {"max_completion_tokens": "4096"},
        }

    provider._fetch_model_metadata = fake_fetch

    asyncio.run(provider._populate_model_token_caches())

    assert provider._context_window_cache["openai/gpt-4"] == 32000
    assert provider._max_output_cache["openai/gpt-4"] is None
    assert asyncio.run(provider.get_max_output_tokens()) is None


def test_list_models_uses_short_http_timeout() -> None:
    seen = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"data": [{"id": "openai/gpt-4"}]}

    class FakeClient:
        def __init__(self, **kwargs):
            seen["timeout"] = kwargs["timeout"]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def get(self, path):
            assert path == "/models"
            return FakeResponse()

    provider = OpenRouterProvider(
        api_key="test-key",
        base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-4",
        timeout_seconds=180,
    )

    with patch("kerkov.providers.openrouter_provider.httpx.Client", FakeClient):
        assert provider.list_models() == ["openai/gpt-4"]

    assert seen["timeout"] == 10


def test_raise_for_status_falls_back_to_response_text_for_non_json() -> None:
    response = httpx.Response(500, content=b"upstream unavailable")

    with pytest.raises(ValueError) as exc:
        OpenRouterProvider._raise_for_status(response)

    assert "upstream unavailable" in str(exc.value)


def test_factory_supports_openrouter() -> None:
    config = ConfigManager(
        OPENROUTER_API_KEY="test-key",
        LLM_PROVIDER="openrouter",
        DEFAULT_OPENROUTER_MODEL="openrouter/auto",
        MAX_TIMEOUT_SECONDS=42,
    )

    provider = create_provider_from_name(config, "openrouter")

    assert isinstance(provider, OpenRouterProvider)
    assert provider.model == "openrouter/auto"
    assert provider.timeout_seconds == 42
    assert "openrouter" in list_providers()


def _cache_provider(model: str) -> OpenRouterProvider:
    return OpenRouterProvider(
        api_key="test-key", base_url="https://openrouter.ai/api/v1", model=model
    )


def _payload_messages(model: str, messages: list) -> list:
    provider = _cache_provider(model)
    payload = {"messages": provider._convert_messages(messages)}
    provider._adjust_payload(payload)
    return payload["messages"]


_LEDGER = f"{LEDGER_HEADER}\nhost 10.0.0.5 open 22"
_CONVERSATION = [
    Message(role="system", content="base prompt"),
    Message(role="user", content="scan the host"),
    Message(role="system", content=_LEDGER),
]
_MARK = {"type": "ephemeral"}


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-5", "~anthropic/latest"])
def test_claude_caches_the_prompt_and_conversation_but_not_the_ledger(model):
    messages = _payload_messages(model, _CONVERSATION)

    assert messages == [
        {
            "role": "system",
            "content": [
                {"type": "text", "text": "base prompt", "cache_control": _MARK}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "scan the host", "cache_control": _MARK}
            ],
        },
        {"role": "user", "content": _LEDGER},
    ]


def test_qwen_marks_the_same_points_and_keeps_the_tail_as_system():
    messages = _payload_messages("qwen/qwen3-max", _CONVERSATION)

    assert messages[0]["content"][0]["cache_control"] == _MARK
    assert messages[1]["content"][0]["cache_control"] == _MARK
    assert messages[2] == {"role": "system", "content": _LEDGER}


def test_tool_result_before_the_ledger_carries_the_breakpoint():
    messages = _payload_messages(
        "anthropic/claude-sonnet-5",
        [
            Message(role="system", content="base prompt"),
            Message(role="user", content="scan"),
            Message(role="tool", content="22/tcp open", call_id="c1"),
            Message(role="system", content=_LEDGER),
        ],
    )

    assert messages[2]["role"] == "tool"
    assert messages[2]["content"] == [
        {"type": "text", "text": "22/tcp open", "cache_control": _MARK}
    ]
    assert "cache_control" not in str(messages[1])


def test_claude_keeps_the_workflow_overlay_above_the_operator():
    messages = _payload_messages(
        "anthropic/claude-sonnet-5",
        [
            Message(role="system", content="base prompt"),
            Message(role="user", content="run the assessment"),
            Message(role="system", content="workflow overlay"),
            Message(role="system", content=_LEDGER),
        ],
    )

    assert messages[1]["role"] == "user"
    assert messages[1]["content"][0]["cache_control"] == _MARK
    assert messages[2] == {"role": "system", "content": "workflow overlay"}
    assert messages[3] == {"role": "user", "content": _LEDGER}


def test_claude_keeps_a_workflow_overlay_without_a_ledger_as_system():
    messages = _payload_messages(
        "anthropic/claude-sonnet-5",
        [
            Message(role="system", content="base prompt"),
            Message(role="user", content="run the assessment"),
            Message(role="system", content="workflow overlay"),
        ],
    )

    assert messages[2] == {"role": "system", "content": "workflow overlay"}


def test_empty_content_is_never_marked():
    messages = _payload_messages(
        "anthropic/claude-sonnet-5",
        [Message(role="system", content="base"), Message(role="user", content="")],
    )

    assert messages[1] == {"role": "user", "content": ""}


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-4",
        "google/gemini-2.5-pro",
        "deepseek/deepseek-chat",
        "qwen/qwen3.5-plus-02-15",
        "qwen/qwen3.5-flash-02-23",
        "qwen/qwen3-235b-a22b",
    ],
)
def test_models_without_explicit_caching_are_sent_unchanged(model):
    messages = _payload_messages(model, _CONVERSATION)

    assert messages == _cache_provider(model)._convert_messages(_CONVERSATION)


@pytest.mark.parametrize(
    "model",
    [
        "qwen/qwen3-max",
        "qwen/qwen-plus",
        "qwen/qwen3.6-plus",
        "qwen/qwen3-coder-plus",
        "qwen/qwen3-coder-flash",
        "qwen/qwen3-coder-flash:free",
    ],
)
def test_listed_qwen_models_get_breakpoints(model):
    messages = _payload_messages(model, _CONVERSATION)

    assert messages[0]["content"][0]["cache_control"] == _MARK


@pytest.mark.parametrize(
    "base_url",
    [
        "https://proxy.example/api/v1",
        "http://localhost:8080/v1",
        "https://openrouter.ai/api/v1/custom",
    ],
)
@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-5", "qwen/qwen3-max"])
def test_custom_endpoints_get_the_standard_payload(base_url, model):
    provider = OpenRouterProvider(api_key="test-key", base_url=base_url, model=model)
    standard = provider._convert_messages(_CONVERSATION)
    payload = {"messages": provider._convert_messages(_CONVERSATION)}

    provider._adjust_payload(payload)

    assert payload["messages"] == standard
