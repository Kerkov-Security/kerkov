"""Usage follows requests, including retries and interrupted/failed runs."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from kerkov.agents.agent_runner import AgentRunner
from kerkov.agents.models import AgentProfile
from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenSnapshot, TokenTracker
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.continuation import Continuation
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.providers.base_provider import FailureReason
from kerkov.providers.codex import CodexAccessError


def provider(responses):
    result = MagicMock()
    result.model = "small"
    result.get_model_info.return_value = {"provider": "test", "model": "small"}
    result.get_max_output_tokens = AsyncMock(return_value=1000)
    result.get_max_context_tokens = AsyncMock(return_value=100_000)
    result.complete = AsyncMock(side_effect=responses)
    result.caches_prompt_prefix = False
    return result


def session(model):
    return LoopSession(
        provider=model,
        history=[Message(role="user", content="Read supplied values")],
        tools=[],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=3,
        engagement_store=MagicMock(),
    )


def response(text="done", **kwargs):
    return LLMResponse(
        content=text,
        model="small",
        usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
        **kwargs,
    )


def test_request_recorded_before_tool_processing_fails():

    async def scenario():
        run = session(
            provider(
                [response("", tool_calls=[ToolCall(tool_name="bad", parameters={})])]
            )
        )
        engine = ConversationEngine()
        run.token_tracker = TokenTracker()
        engine._handle_tool_calls = AsyncMock(side_effect=RuntimeError("tool failure"))
        with pytest.raises(RuntimeError, match="tool failure"):
            await engine.run_loop(run)
        call = run.engagement_store.record_model_call.call_args.kwargs
        assert call["usage"].prompt_tokens == 100
        assert call["status"] == "completed"
        assert call["provider"] == "test"
        assert run.token_tracker.cumulative_tokens == 110
        assert call["model"] == "small"
        assert (
            run.engagement_store.record_run_outcome.call_args.kwargs["status"]
            == "failed"
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error,status",
    [(RuntimeError("down"), "failed"), (asyncio.CancelledError(), "cancelled")],
)
def test_failed_or_cancelled_request_has_unknown_usage(error, status):

    async def scenario():
        run = session(provider([error]))
        run.token_tracker = TokenTracker()
        with pytest.raises(type(error)):
            await ConversationEngine().run_loop(run)
        run.engagement_store.record_model_call.assert_called_once()
        call = run.engagement_store.record_model_call.call_args.kwargs
        assert call["usage"] is None
        assert run.token_tracker.snapshot() == TokenSnapshot(None, 0, False)
        assert call["status"] == status
        assert (
            run.engagement_store.record_run_outcome.call_args.kwargs["status"] == status
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error,reason",
    [
        (
            CodexAccessError("blocked", reason=FailureReason.POLICY_REFUSAL),
            "policy_refusal",
        ),
        (CodexAccessError("not enabled"), "access"),
        (RuntimeError("down"), None),
    ],
)
def test_failed_events_store_the_reason(tmp_path, error, reason):
    store = EngagementStore(store_dir=tmp_path)
    engagement_id = store.start_engagement(
        mode="purple", model="small", verbosity="standard", approval_mode="normal"
    )
    run = session(provider([error]))
    run.engagement_store = store
    with pytest.raises(type(error)):
        asyncio.run(ConversationEngine().run_loop(run))

    lines = (tmp_path / "usage" / f"{engagement_id}.jsonl").read_text().splitlines()
    events = {event["type"]: event for event in map(json.loads, lines)}
    for name in ("model_call", "run_outcome"):
        assert events[name]["status"] == "failed"
        assert events[name]["failure_reason"] == reason


def test_empty_response_is_still_a_billable_call():

    async def scenario():
        run = session(provider([response("")]))
        await ConversationEngine().run_loop(run)
        run.engagement_store.record_model_call.assert_called_once()
        assert (
            run.engagement_store.record_model_call.call_args.kwargs[
                "usage"
            ].total_tokens
            == 110
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("output", [0, 7])
def test_zero_prompt_keeps_compaction_baseline_and_counts_output(output):
    async def scenario():
        usage = TokenUsage(completion_tokens=output, total_tokens=output)
        reply = LLMResponse(content="cached", model="small", usage=usage)
        run = session(provider([response(), reply]))
        run.token_tracker = TokenTracker()
        compactor = ContextCompactor(run.token_tracker, 200, 0.5, 20)
        engine = ConversationEngine()
        await engine.run_loop(run)
        assert compactor.should_compact()
        await engine.run_loop(run)
        assert compactor.should_compact()
        assert run.token_tracker.total_tokens == 110
        assert run.token_tracker.snapshot() == TokenSnapshot(None, 110 + output, True)

    asyncio.run(scenario())


def test_unreported_call_keeps_later_session_totals_partial():
    async def scenario():
        run = session(
            provider(
                [response(), LLMResponse(content="missing", model="small"), response()]
            )
        )
        run.token_tracker = TokenTracker()
        engine = ConversationEngine()
        await engine.run_loop(run)
        assert run.token_tracker.snapshot() == TokenSnapshot(110, 110, True)
        await engine.run_loop(run)
        assert run.token_tracker.snapshot() == TokenSnapshot(None, 110, False)
        await engine.run_loop(run)
        assert run.token_tracker.snapshot() == TokenSnapshot(110, 220, False)
        assert any(
            "Session total (this agent only): 220 (partial)" in line
            for line in run.output.buffer
        )

    asyncio.run(scenario())


def test_usage_keeps_the_model_selected_when_request_started():

    async def scenario():
        model = provider([])

        async def complete(**kwargs):
            model.model = "new-model"
            return response()

        model.complete.side_effect = complete
        run = session(model)
        await ConversationEngine().run_loop(run)
        assert (
            run.engagement_store.record_model_call.call_args.kwargs["model"] == "small"
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("label", ["AnthropicProvider", "anthropic", "claude"])
def test_recorded_usage_uses_canonical_provider_identity(label):

    async def scenario():
        model = provider([response()])
        model.get_model_info.return_value["provider"] = label
        run = session(model)
        await ConversationEngine().run_loop(run)
        assert (
            run.engagement_store.record_model_call.call_args.kwargs["provider"]
            == "anthropic"
        )

    asyncio.run(scenario())


def test_completion_check_and_compaction_requests_are_counted_once_each():

    async def scenario():
        run = session(
            provider(
                [
                    response("Next step: scan the host."),
                    response(),
                    response("summary"),
                ]
            )
        )
        run.continuation, run.check_completion = Continuation.AUTO, True
        run.token_tracker = TokenTracker()
        engine = ConversationEngine()
        await engine.run_loop(run)
        assert run.provider.complete.await_count == 2
        await engine._make_summarize_fn(run)("Summarize the supplied history")
        calls = run.engagement_store.record_model_call.call_args_list
        assert len(calls) == 3
        assert run.token_tracker.snapshot() == TokenSnapshot(110, 330, True)
        assert [call.kwargs["purpose"] for call in calls] == [
            "completion",
            "completion",
            "compaction",
        ]
        assert (
            run.engagement_store.record_run_outcome.call_args.kwargs["iterations"] == 2
        )

    asyncio.run(scenario())


def test_announced_work_at_the_iteration_cap_is_not_completed():

    async def scenario():
        run = session(provider([response("Next step: scan the host.")]))
        run.continuation, run.check_completion = Continuation.AUTO, True
        run.max_iterations = 1
        await ConversationEngine().run_loop(run)
        outcome = run.engagement_store.record_run_outcome.call_args.kwargs
        assert outcome["status"] == "stuck"
        assert outcome["iterations"] == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["completed", "partial", "stuck"])
def test_agent_records_one_outcome_with_report_status(status):

    async def scenario():
        store = MagicMock()
        model = provider(
            [
                response(
                    "",
                    tool_calls=[
                        ToolCall(
                            tool_name="report",
                            parameters={"status": status, "findings": "result"},
                        )
                    ],
                )
            ]
        )
        runner = AgentRunner(
            profile=AgentProfile(
                name="analysis",
                description="test",
                system_prompt="test",
                allowed_tools=[],
            ),
            instruction="Read the supplied values",
            provider=model,
            tools=[],
            engagement_store=store,
        )
        store.start_engagement.return_value = None
        await runner.run()
        store.record_model_call.assert_called_once()
        store.record_run_outcome.assert_called_once()
        outcome = store.record_run_outcome.call_args.kwargs
        assert outcome["status"] == status
        assert outcome["report_status"] == status
        assert outcome["iterations"] == 1

    asyncio.run(scenario())


def test_agent_provider_failure_keeps_a_terminal_outcome():

    async def scenario():
        store = MagicMock()
        store.start_engagement.return_value = None
        runner = AgentRunner(
            profile=AgentProfile(
                name="analysis",
                description="test",
                system_prompt="test",
                allowed_tools=[],
            ),
            instruction="Read the supplied values",
            provider=provider([RuntimeError("unavailable")]),
            tools=[],
            engagement_store=store,
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            await runner.run()
        store.record_run_outcome.assert_called_once()
        assert store.record_run_outcome.call_args.kwargs["status"] == "failed"

    asyncio.run(scenario())
