"""Queued operator messages reaching the main conversation's loop."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.conversation_engine import ApprovalStrategy, ConversationEngine
from kerkov.core.session.continuation import Continuation
from kerkov.core.session.message_queue import MessageQueue
from kerkov.core.turn_completion import COMPLETION_CHECK_PROMPT, MAX_COMPLETION_CHECKS
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.tools.base_tool import ToolResult
from tests.core.conversation_engine_test import (
    _EchoTool,
    _make_provider,
    _make_session,
    _RecordingSink,
)

ENDS_TURN = pytest.mark.parametrize("ends_turn", [True, False])


class _QueueSink(_RecordingSink):
    def __init__(self) -> None:
        super().__init__()
        self.delivered: list[str] = []

    def operator_message(self, entry) -> None:
        self.delivered.append(entry.text)


class _HookTool(_EchoTool):
    """Echo tool that runs a callback first and can then block until cancelled."""

    def __init__(self, hook: Callable[[], Any], *, blocks: bool = False) -> None:
        super().__init__()
        self.hook = hook
        self.blocks = blocks
        self.runs = 0

    async def run(self, params) -> ToolResult:
        self.runs += 1
        self.hook()
        if self.blocks:
            await asyncio.Event().wait()
        return ToolResult(success=True, output="ran")


def _call(*call_ids: str) -> LLMResponse:
    return LLMResponse(
        content="",
        model="test",
        tool_calls=[
            ToolCall(tool_name="echo", parameters={}, call_id=call_id)
            for call_id in call_ids
        ],
    )


def _say(text: str) -> LLMResponse:
    return LLMResponse(content=text, model="test")


def _queue_session(provider, queue: MessageQueue, *, ends_turn=True, **kwargs):
    session = _make_session(
        provider,
        history=[Message(role="user", content="start")],
        output=_QueueSink(),
        interrupt=kwargs.pop("interrupt", None) or EventInterrupt(),
        interrupt_ends_turn=ends_turn,
        **kwargs,
    )
    session.message_queue = queue
    return session


def _run_loop(session) -> Optional[LLMResponse]:
    async def run():
        return await asyncio.wait_for(ConversationEngine().run_loop(session), 10)

    return asyncio.run(run())


def _outline(session) -> list[tuple[str, str]]:
    return [(message.role, message.content) for message in session.history]


def _requested(provider, index: int) -> list[str]:
    return [
        m.content for m in provider.complete.await_args_list[index].kwargs["messages"]
    ]


def _answered_calls(session) -> list[Optional[str]]:
    return [m.call_id for m in session.history if m.role == "tool"]


@ENDS_TURN
def test_a_message_sent_during_a_tool_call_reaches_the_next_request(ends_turn):
    queue = MessageQueue()
    provider = _make_provider([_call("c1", "c2"), _say("done")])
    tool = _HookTool(lambda: queue.add(f"message {tool.runs}"))
    session = _queue_session(provider, queue, ends_turn=ends_turn, tools=[tool])

    _run_loop(session)

    # Both calls ran, and the messages follow their results in the order sent.
    assert _answered_calls(session) == ["c1", "c2"]
    assert _outline(session)[-3:] == [
        ("user", "message 1"),
        ("user", "message 2"),
        ("assistant", "done"),
    ]
    assert "message 2" in _requested(provider, 1)
    assert session.output.delivered == ["message 1", "message 2"]
    assert len(queue) == 0


def test_a_command_and_what_follows_it_wait_for_the_turn_to_end():
    queue = MessageQueue()

    def send():
        queue.add("now")
        queue.add("/clear", is_command=True)
        queue.add("later")

    provider = _make_provider([_call("c1"), _say("done")])
    session = _queue_session(provider, queue, tools=[_HookTool(send)])

    _run_loop(session)

    assert session.output.delivered == ["now"]
    assert [entry.text for entry in queue.entries] == ["/clear", "later"]


def test_a_held_queue_is_not_delivered():
    queue = MessageQueue()

    def send_and_hold():
        queue.add("held")
        queue.hold()

    provider = _make_provider([_call("c1"), _say("done")])
    session = _queue_session(provider, queue, tools=[_HookTool(send_and_hold)])

    _run_loop(session)

    assert session.output.delivered == []
    assert queue.held


def test_a_message_sent_during_the_final_reply_waits_for_the_next_turn_unquestioned():
    queue = MessageQueue()
    provider = _make_provider([])

    async def complete(**kwargs):
        queue.add("late")
        return _say("Next I'll scan the other host.")

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue)
    session.continuation = Continuation.AUTO
    session.check_completion = True

    _run_loop(session)

    # The reply announces work, which alone would draw a completion check.
    assert provider.complete.await_count == 1
    assert session.outcome == "completed"
    assert queue.ready and queue.take_next().text == "late"


def test_a_message_sent_during_a_completion_check_follows_the_calls_it_drew():
    queue = MessageQueue()
    tool = _HookTool(lambda: None)
    responses = [_call("c1"), _say("I'll check the port next."), _call("c2")]
    provider = _make_provider([])

    async def complete(**kwargs):
        if len(responses) == 1:
            queue.add("late")
        return responses.pop(0) if responses else _say("answered")

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue, tools=[tool])
    session.continuation = Continuation.AUTO
    session.check_completion = True

    _run_loop(session)

    roles = [role for role, _ in _outline(session)]
    assert roles[-4:] == ["assistant", "tool", "user", "assistant"]
    assert _outline(session)[-2:] == [("user", "late"), ("assistant", "answered")]


@ENDS_TURN
def test_send_now_cancels_a_running_tool_and_skips_the_rest(ends_turn):
    queue = MessageQueue()
    provider = _make_provider([_call("c1", "c2")])
    tool = _HookTool(lambda: queue.send_now(queue.add("urgent").id), blocks=True)
    interrupt = EventInterrupt()
    session = _queue_session(
        provider, queue, ends_turn=ends_turn, tools=[tool], interrupt=interrupt
    )

    _run_loop(session)

    assert tool.runs == 1
    assert _answered_calls(session) == ["c1", "c2"]
    assert session.outcome == "cancelled"
    # Left for the front end, which starts the next turn on it.
    assert queue.take_next().text == "urgent"
    assert not queue.send_now_requested.is_set()
    assert not interrupt.interrupt_requested.is_set()


@ENDS_TURN
def test_send_now_as_a_tool_finishes_starts_no_further_call_or_request(ends_turn):
    queue = MessageQueue()
    provider = _make_provider([_call("c1", "c2")])
    tool = _HookTool(lambda: queue.send_now(queue.add("urgent").id))
    session = _queue_session(provider, queue, ends_turn=ends_turn, tools=[tool])

    _run_loop(session)

    assert tool.runs == 1
    assert _answered_calls(session) == ["c1", "c2"]
    assert provider.complete.await_count == 1
    assert session.output.delivered == []
    assert queue.ready


@ENDS_TURN
def test_send_now_cancels_the_model_request(ends_turn):
    queue = MessageQueue()
    provider = _make_provider([])
    cancelled = []

    async def complete(**kwargs):
        queue.send_now(queue.add("urgent").id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue, ends_turn=ends_turn)

    _run_loop(session)

    assert cancelled == [True]
    assert session.outcome == "cancelled"
    assert queue.take_next().text == "urgent"


@ENDS_TURN
def test_send_now_withdraws_a_pending_approval_without_running_the_call(ends_turn):
    queue = MessageQueue()
    withdrawn = []

    class _WaitingApproval(ApprovalStrategy):
        async def approve(self, tool, params) -> ToolApprovalResult:
            queue.send_now(queue.add("urgent").id)
            try:
                await asyncio.Event().wait()
            finally:
                withdrawn.append(tool.name)

    provider = _make_provider([_call("c1", "c2")])
    tool = _HookTool(lambda: None)
    session = _queue_session(provider, queue, ends_turn=ends_turn, tools=[tool])
    session.approval = _WaitingApproval()

    _run_loop(session)

    assert withdrawn == ["echo"]
    assert tool.runs == 0
    assert _answered_calls(session) == ["c1", "c2"]
    assert queue.take_next().text == "urgent"


@ENDS_TURN
def test_a_call_approved_as_send_now_arrives_does_not_run(ends_turn):
    queue = MessageQueue()

    class _RacingApproval(ApprovalStrategy):
        async def approve(self, tool, params) -> ToolApprovalResult:
            queue.send_now(queue.add("urgent").id)
            return ToolApprovalResult(approved=True)

    tool = _HookTool(lambda: None)
    session = _queue_session(
        _make_provider([_call("c1")]), queue, ends_turn=ends_turn, tools=[tool]
    )
    session.approval = _RacingApproval()

    _run_loop(session)

    assert tool.runs == 0
    assert _answered_calls(session) == ["c1"]


@ENDS_TURN
def test_send_now_cancels_compaction_and_keeps_the_history(ends_turn):
    queue = MessageQueue()
    compactor = Mock()
    compactor.should_compact.return_value = True

    async def compact(history, *, summarize_fn):
        queue.send_now(queue.add("urgent").id)
        await asyncio.Event().wait()

    compactor.compact = AsyncMock(side_effect=compact)
    session = _queue_session(
        _make_provider([_say("answer")]),
        queue,
        ends_turn=ends_turn,
        compactor=compactor,
    )

    _run_loop(session)

    assert _outline(session) == [("user", "start"), ("assistant", "answer")]
    assert queue.take_next().text == "urgent"


def test_an_escape_that_lost_to_a_finishing_tool_does_not_cancel_the_answer():
    queue = MessageQueue()
    interrupt = EventInterrupt()

    def escape_with_a_message_waiting():
        queue.add("next")
        interrupt.interrupt_requested.set()

    provider = _make_provider([_call("c1"), _say("answered")])
    session = _queue_session(
        provider,
        queue,
        ends_turn=False,
        tools=[_HookTool(escape_with_a_message_waiting)],
        interrupt=interrupt,
    )

    async def slow_answer(**kwargs):
        # Long enough for the interrupt watcher to see a flag left set.
        await asyncio.sleep(0.12 if provider.complete.await_count > 1 else 0)
        return responses.pop(0)

    responses = [_call("c1"), _say("answered")]
    provider.complete.side_effect = slow_answer

    _run_loop(session)

    assert _outline(session)[-2:] == [("user", "next"), ("assistant", "answered")]


def test_a_denial_still_rules_out_completion_checks_after_a_queued_message():
    queue = MessageQueue()

    class _Denies(ApprovalStrategy):
        async def approve(self, tool, params) -> ToolApprovalResult:
            queue.add("also check port 80")
            return ToolApprovalResult(approved=False)

    provider = _make_provider([_call("c1"), _say("Next I'll try another way.")])
    session = _queue_session(provider, queue, tools=[_HookTool(lambda: None)])
    session.approval = _Denies()
    session.continuation = Continuation.AUTO
    session.check_completion = True

    _run_loop(session)

    assert session.output.delivered == ["also check port 80"]
    assert provider.complete.await_count == 2


UNUSABLE_REPLY = pytest.mark.parametrize(
    "reply",
    [
        pytest.param(LLMResponse(content="", model="test"), id="empty"),
        pytest.param(
            LLMResponse(content="", model="test", output_limit_reached=True),
            id="empty-at-limit",
        ),
        pytest.param(
            LLMResponse(content="Half of", model="test", output_limit_reached=True),
            id="partial",
        ),
    ],
)


@UNUSABLE_REPLY
@ENDS_TURN
def test_an_unusable_reply_holds_what_is_queued(ends_turn, reply):
    queue = MessageQueue()
    provider = _make_provider([])

    async def complete(**kwargs):
        queue.add("follow-up")
        return reply

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue, ends_turn=ends_turn)

    _run_loop(session)

    assert provider.complete.await_count == 1
    assert session.outcome == "stuck"
    assert queue.held and not queue.ready
    assert [entry.text for entry in queue.entries] == ["follow-up"]
    assert ("user", "follow-up") not in _outline(session)


@UNUSABLE_REPLY
def test_send_now_still_goes_after_an_unusable_reply(reply):
    queue = MessageQueue()
    provider = _make_provider([])

    async def complete(**kwargs):
        queue.send_now(queue.add("urgent").id)
        return reply

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue)

    _run_loop(session)

    assert session.outcome == "cancelled"
    assert queue.ready and queue.take_next().text == "urgent"


@ENDS_TURN
def test_a_turn_the_iteration_cap_cut_short_holds_what_is_queued(ends_turn):
    queue = MessageQueue()

    def send():
        queue.add("/clear", is_command=True)
        queue.add("follow-up")

    provider = _make_provider([_call("c1"), _say("Unwanted.")])
    session = _queue_session(
        provider,
        queue,
        ends_turn=ends_turn,
        tools=[_HookTool(send)],
        max_iterations=1,
    )

    _run_loop(session)

    assert provider.complete.await_count == 1
    assert session.outcome == "stuck"
    assert [entry.text for entry in queue.entries] == ["/clear", "follow-up"]
    assert queue.held


def test_work_announced_on_the_last_iteration_holds_a_queued_command():
    queue = MessageQueue()
    provider = _make_provider([])

    async def complete(**kwargs):
        queue.add("/clear", is_command=True)
        return LLMResponse(content="Let me scan the host now.", model="test")

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue, max_iterations=1)
    session.continuation = Continuation.AUTO
    session.check_completion = True

    _run_loop(session)

    assert session.outcome == "stuck"
    assert queue.held


def test_an_answer_on_the_last_iteration_releases_what_is_queued():
    queue = MessageQueue()
    provider = _make_provider([])

    async def complete(**kwargs):
        queue.add("follow-up")
        return _say("Port 80 is open.")

    provider.complete.side_effect = complete
    session = _queue_session(provider, queue, max_iterations=1)

    _run_loop(session)

    assert session.outcome == "completed"
    assert queue.ready


def test_send_now_still_goes_after_the_iteration_cap():
    queue = MessageQueue()
    provider = _make_provider([_call("c1")])
    tool = _HookTool(lambda: queue.send_now(queue.add("urgent").id))
    session = _queue_session(provider, queue, tools=[tool], max_iterations=1)

    _run_loop(session)

    assert queue.ready


def test_a_message_during_the_turn_does_not_renew_its_completion_checks():
    queue = MessageQueue()
    checks = []

    async def complete(**kwargs):
        if kwargs["messages"][-1].content == COMPLETION_CHECK_PROMPT:
            checks.append(True)
            return _call(f"c{len(checks)}")
        return _say("Next I'll scan the other host.")

    def queue_during_the_last_checked_call():
        if tool.runs == MAX_COMPLETION_CHECKS:
            queue.add("also port 80")

    provider = _make_provider([])
    provider.complete.side_effect = complete
    tool = _HookTool(queue_during_the_last_checked_call)
    session = _queue_session(provider, queue, tools=[tool], max_iterations=40)
    session.continuation = Continuation.AUTO
    session.check_completion = True

    _run_loop(session)

    assert session.output.delivered == ["also port 80"]
    assert len(checks) == MAX_COMPLETION_CHECKS
