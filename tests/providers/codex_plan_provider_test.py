"""Codex requests paid for by a ChatGPT plan."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message
from kerkov.providers.base_provider import (
    conversation_scope,
    describe_provider_failure,
    provider_name,
)
from kerkov.providers.codex import plan_auth
from kerkov.providers.codex.plan_provider import ChatGPTPlanError, ChatGPTPlanProvider
from kerkov.providers.codex.provider import CodexModelNotAvailableError, CodexProvider
from kerkov.providers.labels import active_provider_label
from tests.providers.codex_plan_support import (
    plan_config,
    save_signed_in,
    token_response,
)

_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "exec",
    "namespace": "kerkov",
    "arguments": '{"command": "id"}',
}


def _create_mock_tool(name="exec"):
    schema = SimpleNamespace(
        name=name, description="Run.", parameters={"type": "object"}
    )
    return SimpleNamespace(get_generic_schema=lambda: schema)


def _completed(*output) -> httpx.Response:
    events = [{"type": "response.output_item.done", "item": item} for item in output]
    events.append({"type": "response.completed", "response": {"output": list(output)}})
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, text=body)


@pytest.fixture
def plan(tmp_path, monkeypatch):
    """A signed-in plan provider, with scripted replies and recorded requests."""
    config = plan_config(tmp_path)
    path = save_signed_in(config)
    requests: list[httpx.Request] = []
    replies: list[httpx.Response] = []

    def answer(request):
        requests.append(request)
        return replies.pop(0)

    for name in ("Client", "AsyncClient"):
        real = getattr(httpx, name)
        monkeypatch.setattr(
            httpx,
            name,
            lambda real=real, **kwargs: real(
                transport=httpx.MockTransport(answer), timeout=5
            ),
        )
    return SimpleNamespace(
        provider=ChatGPTPlanProvider(config),
        requests=requests,
        replies=replies,
        path=path,
    )


def _complete(plan, messages=None, **kwargs):
    messages = messages or [Message(role="user", content="hi")]
    return asyncio.run(plan.provider.complete(messages, **kwargs))


def test_requests_use_only_the_public_api_and_plan_token(plan):
    plan.replies.append(_completed(_CALL))

    with conversation_scope("engagement-1"):
        response = _complete(plan, tools=[_create_mock_tool()])

    request = plan.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer access-1"
    assert request.headers["session_id"] == "engagement-1"
    for name in ("chatgpt-account-id", "openai-beta", "originator"):
        assert name not in request.headers
    body = json.loads(request.content)
    assert body["store"] is False and body["stream"] is True
    assert body["prompt_cache_key"] == "engagement-1"
    assert [tool["type"] for tool in body["tools"]] == ["namespace"]
    assert body["tools"][0]["name"] == "kerkov"
    assert [tool["name"] for tool in body["tools"][0]["tools"]] == ["exec"]
    assert response.tool_calls[0].tool_name == "exec"
    assert response.raw_response["output"][0]["namespace"] == "kerkov"


def test_the_provider_is_still_codex_and_names_the_plan(plan):
    assert provider_name(plan.provider) == "codex"
    assert active_provider_label(plan.provider) == "Codex (ChatGPT plan)"


def test_calls_keep_their_namespace_through_save_resume_and_switches(plan, tmp_path):
    store = EngagementStore(tmp_path / "engagements")
    engagement_id = store.start_engagement("purple", "m", "normal", "normal")
    store.append_message(Message(role="user", content="who am I?"))
    store.append_message(Message(role="assistant", content="", raw_blocks=[_CALL]))
    store.append_message(Message(role="tool", content="uid=0", call_id="call_1"))
    saved = EngagementStore(tmp_path / "engagements").load_engagement(engagement_id)
    assert saved is not None
    messages = saved.messages

    replayed = plan.provider._convert_messages_to_responses_input(messages)
    assert replayed[1] == _CALL

    browser = CodexProvider("m", "https://chatgpt.com/backend-api", "t", "a")
    flat = browser._convert_messages_to_responses_input(messages)
    assert "namespace" not in flat[1]
    assert flat[1]["call_id"] == "call_1"
    assert messages[1].raw_blocks == [_CALL]


@pytest.mark.parametrize(
    "blocks",
    [
        [{key: value for key, value in _CALL.items() if key != "namespace"}],
        [
            {
                "type": "tool_use",
                "id": "call_1",
                "name": "exec",
                "input": {"command": "id"},
            }
        ],
    ],
    ids=["browser-sign-in", "anthropic"],
)
def test_calls_from_other_providers_join_the_namespace(plan, blocks):
    items = plan.provider._convert_messages_to_responses_input(
        [Message(role="assistant", content="", raw_blocks=blocks)]
    )
    assert items[0]["namespace"] == "kerkov"
    assert items[0]["name"] == "exec"


def test_reasoning_that_cannot_be_looked_up_is_not_replayed(plan):
    kept = {"type": "reasoning", "id": "rs_2", "encrypted_content": "sealed"}
    items = plan.provider._convert_messages_to_responses_input(
        [
            Message(
                role="assistant",
                content="",
                raw_blocks=[{"type": "reasoning", "id": "rs_1"}, kept, _CALL],
            )
        ]
    )
    assert items == [kept, _CALL]


def test_a_refused_token_is_renewed_once_at_the_plan_endpoint(plan):
    plan.replies += [
        httpx.Response(401, json={"detail": "expired"}),
        httpx.Response(200, json=token_response()),
        _completed(),
    ]
    _complete(plan)

    assert [str(request.url) for request in plan.requests] == [
        "https://api.openai.com/v1/responses",
        plan_auth.PLAN_TOKEN_URL,
        "https://api.openai.com/v1/responses",
    ]
    assert plan.requests[2].headers["authorization"] == "Bearer access-2"


@pytest.mark.parametrize("streamed", [False, True])
def test_a_usage_limit_links_to_chatgpt_settings(plan, streamed):
    error = {
        "code": "subscription_sharing_usage_limit_exceeded",
        "message": "echoed request text",
    }
    if streamed:
        event = {"type": "response.failed", "response": {"error": error}}
        plan.replies.append(httpx.Response(200, text=f"data: {json.dumps(event)}\n\n"))
    else:
        plan.replies.append(httpx.Response(429, json={"error": error}))

    with pytest.raises(ChatGPTPlanError) as failure:
        _complete(plan)

    shown = describe_provider_failure(failure.value, quote_provider=False)
    assert "https://chatgpt.com/settings/usage" in shown
    assert "echoed request text" not in shown
    # One attempt: nothing is retried or sent to another endpoint.
    assert len(plan.requests) == 1


def test_an_unsupported_capability_names_the_parameter(plan):
    error = {
        "code": "subscription_sharing_unsupported_capability",
        "message": "Unsupported.",
        "param": "tools[0]",
    }
    plan.replies.append(httpx.Response(400, json={"error": error}))
    with pytest.raises(ChatGPTPlanError, match=r"tools\[0\]"):
        _complete(plan)

    plan.replies.append(
        httpx.Response(400, json={"error": {**error, "param": "model"}})
    )
    with pytest.raises(CodexModelNotAvailableError):
        _complete(plan)


def test_the_model_list_reads_limits_and_access_programs(plan):
    plan.replies.append(
        httpx.Response(
            200,
            json={
                "models": [
                    {
                        "slug": "gpt-6.1-sol",
                        "visibility": "list",
                        "context_window": 500000,
                        "available_access_programs": {"cyber": ["standard"]},
                    },
                    {"slug": "internal", "visibility": "hide"},
                ]
            },
        )
    )
    assert plan.provider.list_models() == ["gpt-6.1-sol"]
    assert str(plan.requests[0].url) == "https://api.openai.com/v1/models"
    assert asyncio.run(plan.provider.get_max_context_tokens()) == 500000
    assert plan.provider.offers_standard_program()
    assert plan.provider.offered_daybreak_program() is None


def test_agents_share_the_token_manager(plan):
    fork = plan.provider.fork()
    assert isinstance(fork, ChatGPTPlanProvider)
    assert fork.token_manager is plan.provider.token_manager


def test_custom_codex_endpoints_do_not_redirect_plan_tokens(tmp_path):
    config = ConfigManager(
        codex_state_path=str(tmp_path / "auth.json"),
        codex_base_url="https://proxy.example",
        codex_oauth_token_url="https://proxy.example/token",
    )
    save_signed_in(config)
    provider = ChatGPTPlanProvider(config)
    assert provider._resolve_responses_url() == "https://api.openai.com/v1/responses"
    assert provider._resolve_models_url() == "https://api.openai.com/v1/models"
