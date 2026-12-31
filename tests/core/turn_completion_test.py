"""A turn ends when the model says so, not whenever it stops calling tools."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from rich.console import Console

from kerkov.context.token_tracker import TokenTracker
from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.conversation_engine import (
    ConsoleSink,
    ConversationEngine,
    InterruptedByUser,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.continuation import CONTINUATION_PROMPTS, Continuation
from kerkov.core.turn_completion import (
    COMPLETION_CHECK_PROMPT,
    MAX_COMPLETION_CHECKS,
    MISSING_REPLY_PROMPT,
    looks_like_deferred_execution,
    split_end_turn,
)
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.tools.end_turn_tool import EndTurnTool
from tests.core.conversation_engine_test import _EchoTool, _make_provider

STOPPED = "Found port 80. The next useful step is to enumerate the web app."


class _Sink(QuietSink):
    def __init__(self) -> None:
        super().__init__()
        self.finals: list[str] = []
        self.texts: list[str] = []

    def final(self, content: str) -> None:
        self.finals.append(content)

    def assistant_text(self, content: str) -> None:
        self.texts.append(content)


def _say(text: str) -> LLMResponse:
    return LLMResponse(content=text, model="test")


def _end(status: str = "done", text: str = "") -> LLMResponse:
    call = ToolCall(tool_name="end_turn", parameters={"status": status}, call_id="e")
    return LLMResponse(content=text, model="test", tool_calls=[call])


def _echo(text: str = "x") -> LLMResponse:
    call = ToolCall(tool_name="echo", parameters={"text": text}, call_id=f"c-{text}")
    return LLMResponse(content="", model="test", tool_calls=[call])


def _run(responses, **overrides) -> LoopSession:
    settings = {
        "provider": _make_provider(responses),
        "history": [Message(role="user", content="scan the box")],
        "tools": [_EchoTool(), EndTurnTool()],
        "approval": WhitelistAutoApproval(),
        "output": _Sink(),
        "max_iterations": 20,
        "continuation": Continuation.AUTO,
        "check_completion": True,
        **overrides,
    }
    session = LoopSession(**settings)
    asyncio.run(ConversationEngine().run_loop(session))
    return session


def _calls(session: LoopSession) -> int:
    return session.provider.complete.await_count


def test_an_unmarked_stop_after_tools_carries_on():
    session = _run([_echo("a"), _say(STOPPED), _echo("b"), _end("done", "All done.")])
    assert _calls(session) == 4
    assert session.output.texts[-1] == STOPPED
    assert session.output.finals == ["All done."]
    [nudge] = [m for m in session.history if m.content == COMPLETION_CHECK_PROMPT]
    # The model needs it for a coherent history; restored chat must not show it.
    assert nudge.context_only
    assert [m.call_id for m in session.history if m.role == "tool"] == ["c-a", "c-b"]


def test_a_cut_off_completion_check_cannot_mark_the_turn_done() -> None:
    check = _end()
    check.output_limit_reached = True
    session = _run([_say(STOPPED), check])
    assert _calls(session) == 2
    assert session.completion.status is None
    assert session.outcome == "stuck"
    assert not session.output.finals
    assert session.history[-1].role == "assistant"
    assert session.history[-1].content == STOPPED
    assert not any(m.content == COMPLETION_CHECK_PROMPT for m in session.history)


def test_a_confirmed_stop_leaves_no_trace_of_the_check():
    session = _run([_echo(), _say("Port 80 is open."), _end("done")])
    assert session.output.finals == ["Port 80 is open."]
    assert session.history[-1].content == "Port 80 is open."
    assert not any(m.content == COMPLETION_CHECK_PROMPT for m in session.history)
    assert session.completion.status == "done"


def test_a_marked_reply_costs_no_extra_call():
    session = _run([_echo(), _end("needs_operator", "Which host first?")])
    assert _calls(session) == 2
    assert session.output.finals == ["Which host first?"]
    assert not any(m.role == "tool" and m.call_id == "e" for m in session.history)


def test_plain_chat_is_not_questioned_but_announced_work_is():
    assert _calls(_run([_say("Port 22 is SSH.")])) == 1
    session = _run([_say("I\u2019ll scan it now."), _echo(), _end("done", "Done.")])
    assert _calls(session) == 3


def test_checks_are_bounded_when_the_model_keeps_stopping():
    turns = [r for i in range(9) for r in (_echo(str(i)), _say(STOPPED))]
    session = _run([_echo("first"), _say(STOPPED), *turns], max_iterations=50)
    assert session.completion.checks == MAX_COMPLETION_CHECKS
    assert session.output.finals == [STOPPED]


def test_a_check_answered_with_words_is_not_repeated():
    session = _run([_echo(), _say(STOPPED), _say("I need your decision.")])
    assert _calls(session) == 3
    assert session.output.finals == ["I need your decision."]


@pytest.mark.parametrize(
    "overrides",
    [
        {"continuation": Continuation.STEP},
        {"check_completion": False},
        {"awaiting_agents": lambda: True},
    ],
    ids=["step", "compliance", "agents-running"],
)
def test_turns_that_may_stop_are_not_questioned(overrides):
    session = _run([_echo(), _say(STOPPED)], **overrides)
    assert _calls(session) == 2
    assert session.output.finals == [STOPPED]


@pytest.mark.parametrize("by_rule", [True, False])
@pytest.mark.parametrize("reminder", [None, "Please report"])
def test_a_denial_is_never_pushed_past(by_rule, reminder):
    denied = ToolApprovalResult(approved=False, denied_by_rule=by_rule)
    approval = SimpleNamespace(approve=AsyncMock(return_value=denied))
    session = _run(
        [_echo(), _say(STOPPED)], approval=approval, missing_report_prompt=reminder
    )
    assert _calls(session) == 2


@pytest.mark.parametrize("by_rule", [True, False])
def test_a_permitted_batch_does_not_clear_an_earlier_denial(by_rule):
    denied = ToolApprovalResult(approved=False, denied_by_rule=by_rule)
    permitted = ToolApprovalResult(approved=True)
    approval = SimpleNamespace(
        approve=AsyncMock(side_effect=[denied, permitted]),
        permits_unprompted=lambda tool, params: False,
        denied_by_rule=lambda tool_name, params: False,
    )
    session = _run([_echo("a"), _echo("b"), _say(STOPPED)], approval=approval)
    assert _calls(session) == 3
    assert session.output.finals == [STOPPED]
    assert session.completion.checks == 0


@pytest.mark.parametrize("failure", [RuntimeError("503"), InterruptedByUser()])
def test_a_failed_or_stopped_check_keeps_the_reply(failure):
    session = _run([_echo(), _say(STOPPED), failure])
    assert session.output.finals == [STOPPED]
    assert session.history[-1].content == STOPPED


def test_a_cancelled_check_keeps_the_reply_in_history_and_on_disk(tmp_path):
    store = EngagementStore(store_dir=tmp_path)
    responses = iter([_echo(), _say(STOPPED)])
    checking = asyncio.Event()

    async def complete(**kwargs):
        response = next(responses, None)
        if response is not None:
            return response
        checking.set()
        await asyncio.Event().wait()

    provider = _make_provider([])
    provider.model = "test"
    provider.complete = AsyncMock(side_effect=complete)
    session = LoopSession(
        provider=provider,
        history=[Message(role="user", content="scan the box")],
        tools=[_EchoTool(), EndTurnTool()],
        approval=WhitelistAutoApproval(),
        output=_Sink(),
        max_iterations=20,
        continuation=Continuation.AUTO,
        check_completion=True,
        engagement_store=store,
    )

    async def disconnect_during_check():
        store.start_engagement("purple", "test", "normal", "normal")
        task = asyncio.create_task(ConversationEngine().run_loop(session))
        await asyncio.wait_for(checking.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(disconnect_during_check())
    assert session.outcome == "cancelled"
    saved = store.load_engagement(store.engagement_id).messages
    for messages in (session.history, saved):
        assert messages[-1].content == STOPPED
        assert not messages[-1].partial
        assert [m.content for m in messages].count(STOPPED) == 1


def _malformed(text: str = "", **call) -> LLMResponse:
    settings = {"parameters": {}, **call}
    end = ToolCall(tool_name="end_turn", call_id="e", **settings)
    return LLMResponse(content=text, model="test", tool_calls=[end])


_MALFORMED = pytest.mark.parametrize(
    "call",
    [
        {"argument_error": "Tool arguments were not valid JSON."},
        {"parameters": {}},
        {"parameters": {"status": "finished"}},
        {"parameters": {"status": {"value": "done"}}},
    ],
    ids=["malformed-json", "missing", "unknown", "not-a-string"],
)


def _run_recorded(tmp_path, responses) -> tuple[LoopSession, list[dict]]:
    """Run one turn and return its usage history as well."""
    store = EngagementStore(store_dir=tmp_path)
    store.start_engagement("purple", "test", "normal", "normal")
    provider = _make_provider(responses)
    provider.model = "test"
    session = _run([], provider=provider, engagement_store=store)
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    events = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    return session, events


@_MALFORMED
def test_a_malformed_end_turn_leaves_the_reply_unmarked(tmp_path, call):
    session, events = _run_recorded(
        tmp_path, [_echo(), _malformed("Port 80 is open.", **call), _end("blocked")]
    )
    assert _calls(session) == 3
    assert session.completion.checks == 1
    assert session.output.finals == ["Port 80 is open."]
    assert not any(m.call_id == "e" for m in session.history)
    assert [e["type"] for e in events].count("model_call") == 3
    assert events[-1]["turn_end"] == "blocked"


@_MALFORMED
def test_a_check_answered_with_a_malformed_end_turn_records_no_status(tmp_path, call):
    session, events = _run_recorded(
        tmp_path, [_echo(), _say("Port 80 is open."), _malformed(**call)]
    )
    assert session.output.finals == ["Port 80 is open."]
    assert session.completion.status is None
    assert events[-1]["type"] == "run_outcome" and events[-1]["turn_end"] is None


def test_a_malformed_end_turn_without_a_reply_still_asks_for_one():
    session = _run([_echo(), _malformed(), _end("done", "Port 80 is open.")])
    assert session.output.finals == ["Port 80 is open."]


def _used(response: LLMResponse, prompt: int, completion: int) -> LLMResponse:
    usage = TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
    )
    return response.model_copy(update={"usage": usage})


@pytest.mark.parametrize(
    ("after_reply", "expected"),
    [
        ([_used(_end("done"), 125, 4)], "Turn: 225 in, 9 out\n"),
        ([RuntimeError("503")], "Turn: 100 in, 5 out (partial)\n"),
        (
            [_used(_echo(), 125, 4), _used(_end("done", "Done."), 150, 6)],
            "Turn: 375 in, 15 out\n",
        ),
    ],
    ids=["confirmed", "failed", "continued"],
)
def test_the_turn_summary_counts_the_check_once(after_reply, expected):
    console = Console(file=io.StringIO(), width=200, color_system=None)
    tracker = TokenTracker()
    _run(
        [_used(_say("I'll scan it now."), 100, 5), *after_reply],
        output=ConsoleSink(console, stream=False),
        token_tracker=tracker,
    )
    assert expected in console.file.getvalue()


@pytest.mark.parametrize("blank", ["", "   ", "\n"])
def test_ending_without_a_reply_asks_for_one_once(blank):
    session = _run([_echo(), _end("done", blank), _end("done", "Port 80 is open.")])
    assert session.history[-2].role == "tool"
    assert session.history[-1].content == "Port 80 is open."
    assert session.output.finals == ["Port 80 is open."]
    sent = session.provider.complete.await_args.kwargs["messages"]
    assert sent[-1].content == MISSING_REPLY_PROMPT
    assert not any(m.content == MISSING_REPLY_PROMPT for m in session.history)
    assert _calls(_run([_echo(), _end("done"), _end("done")])) == 3


def test_end_turn_beside_other_calls_does_not_end_the_turn():
    both = _echo("a")
    both.tool_calls += _end().tool_calls
    session = _run([both, _end("done", "Read the result.")])
    assert _calls(session) == 2
    assert [m.call_id for m in session.history if m.role == "tool"] == ["c-a"]


def test_the_policy_rides_in_the_system_prompt_and_not_in_history():
    history = [
        Message(role="system", content="base"),
        Message(role="user", content="q"),
    ]
    session = _run([_say("answer")], history=history)
    [system, *_] = session.provider.complete.await_args.kwargs["messages"]
    assert system.content == "base\n\n" + CONTINUATION_PROMPTS[Continuation.AUTO]
    assert session.history[0].content == "base"


@pytest.mark.parametrize(
    "blocks",
    [
        [
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "id": "e", "name": "end_turn", "input": {}},
        ],
        [
            {"type": "message", "content": "hi"},
            {"type": "function_call", "call_id": "e", "name": "end_turn"},
        ],
        [
            SimpleNamespace(type="text", text="hi"),
            SimpleNamespace(type="tool_use", id="e", name="end_turn"),
        ],
    ],
    ids=["anthropic-dict", "responses", "sdk-objects"],
)
def test_end_turn_is_removed_from_replayed_blocks(blocks):
    response = _end("blocked", "hi").model_copy(
        update={"raw_response": {"output": blocks}}
    )
    remaining, status = split_end_turn(response)
    assert status == "blocked"
    assert remaining.raw_response == {"output": blocks[:1]}


def test_end_turn_is_removed_from_chat_completion_messages():
    calls = [{"id": n, "function": {"name": n}} for n in ("echo", "end_turn")]
    message = {"role": "assistant", "content": "hi", "tool_calls": calls}
    response = _end().model_copy(update={"raw_response": {"output": [message]}})
    remaining, _ = split_end_turn(response)
    assert remaining.raw_response["output"][0]["tool_calls"] == calls[:1]
    assert len(message["tool_calls"]) == 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I'll scan now.", True),
        ("I\u2019m going to check the login form.", True),
        ("Let me check this.", True),
        ("The next logical step is fuzzing.", True),
        ("Let me know if you want more.", False),
        ("Done. Port 80 is open.", False),
    ],
)
def test_announced_work_is_recognized(text, expected):
    assert looks_like_deferred_execution(text) is expected
