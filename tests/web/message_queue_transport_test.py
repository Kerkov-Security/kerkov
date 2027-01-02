"""Messages sent during a turn wait in a queue the browser can change."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.models.basic_models import LLMResponse, ToolCall
from kerkov.providers.base_provider import ProviderAPIError
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.compliance_profile_tool import ComplianceProfileTool
from kerkov.web.console.consumers import MAX_QUEUED_MESSAGES
from kerkov.web.runtime.compliance import build_run
from kerkov.web.runtime.lab_catalogs import LabCatalogs
from tests.core.workflows.compliance_run_test import _create_mock_request
from tests.web.agent_panel_test import _report, _spawn
from tests.web.inventory_transport_test import _communicator, _until, runtime
from tests.web.stop_transport_test import _consumer
from tests.web.web_runtime_test import _EchoTool, _FakeProvider


class _Model(_FakeProvider):
    """Plays replies back in order, blocking on "wait" until released."""

    def __init__(self, *replies: Any) -> None:
        super().__init__(list(replies))
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.efforts: list[Any] = []

    async def complete(self, messages, *args, **kwargs) -> LLMResponse:
        self.requests.append(list(messages))
        self.efforts.append(kwargs.get("reasoning_effort"))
        reply = self.responses.pop(0)
        if reply == "wait":
            self.waiting.set()
            await self.release.wait()
            self.release.clear()
            self.waiting.clear()
            reply = self.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, LLMResponse):
            return reply
        # Marked finished, so no completion check follows a tool call.
        end = ToolCall(tool_name="end_turn", parameters={"status": "done"}, call_id="e")
        return LLMResponse(content=reply, model="fake-model", tool_calls=[end])

    def asked(self, index: int) -> list[str]:
        return [m.content for m in self.requests[index] if m.role == "user"]


class _SlowTool(_EchoTool):
    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def run(self, toolParams) -> ToolResult:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return ToolResult(success=True, output="open ports")


class _Console:
    """One browser connection, remembering every event it was sent."""

    def __init__(self, communicator: Any, web: Any) -> None:
        self.communicator = communicator
        self.web = web
        self.sent = 0

    async def send(self, message: str) -> str:
        self.sent += 1
        message_id = f"m{self.sent}"
        await self.communicator.send_json_to(
            {"type": "user.message", "message_id": message_id, "message": message}
        )
        return message_id

    async def queue(self, message: str) -> str:
        """Send during a turn; returns the queue entry's ID."""
        message_id = await self.send(message)
        queued = await self.until("user.message.queued")
        assert queued["message_id"] == message_id
        return queued["entry_id"]

    async def act(self, action: Any, entry_id: Any) -> None:
        await self.communicator.send_json_to(
            {"type": "queue.action", "action": action, "entry_id": entry_id}
        )

    async def stop(self, message_id: str) -> None:
        await self.communicator.send_json_to(
            {"type": "user.message.stop", "message_id": message_id}
        )

    async def until(self, event_type: str) -> dict:
        return await _until(self.communicator, event_type)

    async def settle(self) -> None:
        """Let everything that would start on its own start and finish."""
        for _ in range(200):
            await asyncio.sleep(0.01)
            if not self.web._lock.locked() and not self.web.message_queue.ready:
                await asyncio.sleep(0.05)
                if not self.web._lock.locked():
                    return
        raise AssertionError("the console is still working")

    @property
    def queued(self) -> list[str]:
        return [entry.text for entry in self.web.message_queue.entries]

    @property
    def said(self) -> list[str]:
        return [m.content for m in self.web.conversation_history if m.role == "user"]


async def _connect(runtime, model: _Model) -> _Console:
    communicator = _communicator()
    assert (await communicator.connect())[0]
    await _until(communicator, "session.ready")
    web = runtime[0]
    web.provider_manager.set_provider(model)
    return _Console(communicator, web)


def _calls(count: int = 1) -> LLMResponse:
    return LLMResponse(
        content="",
        model="fake-model",
        tool_calls=[
            ToolCall(tool_name="echo", parameters={"text": "x"}, call_id=f"call-{n}")
            for n in range(count)
        ],
    )


def _add_tool(web: Any, *, approve: bool = True) -> _SlowTool:
    tool = _SlowTool()
    web.tools.append(tool)
    if approve:
        web.approval_mode_manager.set(ApprovalMode.PERMISSIVE)
    return tool


async def _wait(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), 5)


@pytest.mark.asyncio
async def test_a_message_sent_during_a_tool_call_joins_the_same_turn(runtime):
    model = _Model(_calls(), "Done.")
    console = await _connect(runtime, model)
    tool = _add_tool(console.web)
    try:
        turn_id = await console.send("go")
        await _wait(tool.started)
        entry_id = await console.queue("also port 80")
        assert "also port 80" not in console.said
        tool.release.set()
        delivered = await console.until("user.message.delivered")
        assert delivered == {"entry_id": entry_id, "message": "also port 80"}
        done = await console.until("user.message.complete")
        assert done == {"message_id": turn_id, "stopped": False}
        assert len(model.requests) == 2
        assert model.asked(1) == ["go", "also port 80"]
        saved = console.web.engagement_store.load_engagement(
            console.web.engagement_store.engagement_id
        ).messages
        assert [m.content for m in saved if m.role == "user"] == ["go", "also port 80"]
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_message_sent_during_the_final_reply_starts_the_next_turn(runtime):
    model = _Model("wait", "First.", "Second.")
    console = await _connect(runtime, model)
    try:
        first = await console.send("one")
        await _wait(model.waiting)
        entry_id = await console.queue("two")
        model.release.set()
        assert (await console.until("user.message.complete"))["message_id"] == first
        assert await console.until("queue.turn") == {
            "message_id": entry_id,
            "message": "two",
            "stoppable": True,
            "typed_command": False,
        }
        assert (await console.until("user.message.complete"))["message_id"] == entry_id
        assert console.said == ["one", "two"]
        assert console.web.conversation_history[-1].content == "Second."
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_queued_message_and_a_finished_agent_start_one_turn(runtime):
    model = _Model("wait", "First.", "Both read.")
    console = await _connect(runtime, model)

    async def run(agent):
        return _report(agent)

    try:
        await console.send("one")
        await _wait(model.waiting)
        await console.queue("two")
        agent = _spawn(console.web, run)
        await asyncio.wait_for(agent.task_handle, 5)
        model.release.set()
        await console.until("queue.turn")
        await console.until("user.message.complete")
        await console.settle()
        assert len(model.requests) == 2
        assert agent.report_delivered
        reports = [text for text in console.said if "Found one issue" in text]
        assert len(reports) == 1
        assert console.said[-1] == "two"
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_entries_can_be_moved_edited_and_removed(runtime):
    model = _Model("wait", "First.", "Second.")
    console = await _connect(runtime, model)
    try:
        await console.send("go")
        await _wait(model.waiting)
        alpha, beta, gamma = [
            await console.queue(t) for t in ("alpha", "beta", "gamma")
        ]
        await console.act("top", gamma)
        update = await console.until("queue.updated")
        assert [e["preview"] for e in update["entries"]] == ["gamma", "alpha", "beta"]
        assert update["held"] is False
        await console.act("remove", alpha)
        await console.act("edit", beta)
        edited = await console.until("queue.edited")
        assert edited == {"entry_id": beta, "message": "beta"}
        assert console.queued == ["gamma"]

        model.release.set()
        await console.until("queue.turn")
        for action in ("top", "send_now", "edit", "remove"):
            await console.act(action, gamma)
            rejected = await console.until("queue.rejected")
            assert rejected == {
                "entry_id": gamma,
                "detail": "That message was already sent.",
            }
        await console.settle()
        assert console.said == ["go", "gamma"]
        assert len(model.requests) == 2
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,entry_id", [("drop", "x"), (None, "x"), ([], "x"), ("top", 7)]
)
async def test_invalid_queue_actions_are_refused(action, entry_id):
    consumer = _consumer(AsyncMock())
    await consumer.receive_json(
        {"type": "queue.action", "action": action, "entry_id": entry_id}
    )
    [event] = consumer.bus.drain_nowait()
    assert event["type"] == "queue.rejected"
    assert event["payload"]["detail"] == "Invalid queue action."


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["reply", "tool", "approval", "limits"])
async def test_send_now_interrupts_and_is_answered_once(runtime, phase):
    replies = {"reply": ["wait"], "tool": [_calls(2)], "approval": [_calls(2)]}
    model = _Model(*replies.get(phase, []), "Answered.")
    console = await _connect(runtime, model)
    tool = _add_tool(console.web, approve=phase != "approval")
    limits_requested = asyncio.Event()
    try:
        if phase == "limits":

            async def never(*args):
                limits_requested.set()
                await asyncio.Event().wait()

            limits, model.get_max_context_tokens = model.get_max_context_tokens, never
        first = await console.send("go")
        if phase == "approval":
            await console.until("approval.request")
        else:
            started = {"reply": model.waiting, "tool": tool.started}
            await _wait(started.get(phase, limits_requested))
        if phase == "limits":
            model.get_max_context_tokens = limits
        entry_id = await console.queue("urgent")
        if phase == "approval":
            assert console.web.approvals._pending
        await console.act("send_now", entry_id)
        if phase == "approval":
            await console.until("approval.cancelled")
        done = await console.until("user.message.complete")
        assert done == {"message_id": first, "stopped": False}
        turn = await console.until("queue.turn")
        assert turn["message_id"] == entry_id
        await console.until("user.message.complete")
        await console.settle()

        assert console.said == ["go", "urgent"]
        history = console.web.conversation_history
        assert history[-1].content == "Answered."
        assert model.asked(-1) == ["go", "urgent"]
        results = [m.call_id for m in history if m.role == "tool"]
        calls = ["call-0", "call-1"] if phase in ("tool", "approval") else []
        assert [call_id for call_id in results if call_id != "e"] == calls
        assert tool.calls == (1 if phase == "tool" else 0)
        assert not console.web.message_queue.send_now_requested.is_set()
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_stop_holds_the_queue_until_the_operator_sends_again(runtime):
    model = _Model("wait", "Both read.")
    console = await _connect(runtime, model)
    try:
        first = await console.send("go")
        await _wait(model.waiting)
        await console.queue("held")
        await console.stop(first)
        assert (await console.until("user.message.complete"))["stopped"] is True
        await console.settle()
        assert console.queued == ["held"]
        assert console.web.message_queue.held
        assert len(model.requests) == 1

        await console.queue("continue")
        await console.until("user.message.complete")
        assert console.said == ["go", "held", "continue"]
        assert len(model.requests) == 2
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_resume_only_releases_the_held_messages_after_cleanup(runtime):
    model = _Model("wait", "Both read.")
    console = await _connect(runtime, model)
    try:
        turn = await console.send("go")
        await _wait(model.waiting)
        first = await console.queue("first")
        second = await console.queue("second")
        await console.act("resume", first)
        await console.until("queue.rejected")
        assert not console.web.message_queue.send_now_requested.is_set()
        await console.stop(turn)
        await console.until("user.message.complete")
        await console.settle()
        await console.act("resume", second)
        await console.until("queue.rejected")
        assert console.web.message_queue.held
        await console.act("resume", first)
        await console.until("user.message.complete")
        assert console.said == ["go", "first", "second"]
        assert len(model.requests) == 2
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_failed_turn_holds_the_queue_and_a_command_can_go_first(runtime):
    failure = ProviderAPIError("unavailable")
    model = _Model("wait", failure, "Answered.")
    console = await _connect(runtime, model)
    try:
        await console.send("go")
        await _wait(model.waiting)
        entry_id = await console.queue("held")
        model.release.set()
        await console.until("provider.error")
        await console.settle()
        assert console.queued == ["held"]

        await console.send("/effort high")
        await console.until("user.message.accepted")
        await console.settle()
        assert console.queued == ["held"]
        assert len(model.requests) == 1

        await console.act("send_now", entry_id)
        await console.until("queue.turn")
        await console.settle()
        assert console.said == ["go", "held"]
        assert model.efforts[-1].value == "high"
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_commands_run_in_order_after_the_turn(runtime):
    model = _Model(_calls(), "First.", "Second.")
    console = await _connect(runtime, model)
    tool = _add_tool(console.web)
    try:
        await console.send("go")
        await _wait(tool.started)
        command = await console.queue("/effort high")
        await console.queue("then this")
        tool.release.set()
        turn = await console.until("queue.turn")
        assert (turn["message_id"], turn["typed_command"]) == (command, True)
        changed = await console.until("settings.changed")
        assert changed["reply_to"] == command
        await console.until("queue.turn")
        await console.settle()
        # The running turn read neither; the second began after the command.
        assert model.asked(1) == ["go"]
        assert [effort.value for effort in model.efforts] == [
            "medium",
            "medium",
            "high",
        ]
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "action", "prefix"),
    [
        ("Can you start a compliance assessment?", "assess", None),
        ("/assess", "assess", None),
        ("/workflow compliance assess", "assess", None),
        ("/workflow compliance restart", "restart", None),
        ("Run compliance again", "restart", None),
        ("/assess RESTART AABB99", "restart", "aabb99"),
    ],
)
async def test_assessment_prompt_opens_a_guide_without_a_model_or_a_scan(
    runtime, line, action, prefix
):
    model = _Model()
    console = await _connect(runtime, model)
    try:
        message_id = await console.send(line)
        accepted = await console.until("user.message.accepted")
        assert accepted["typed_command"] and not accepted["stoppable"]
        assert await console.until("compliance.guide") == {
            "context_id": console.web.inventory.context_id,
            "reply_to": message_id,
            "action": action,
            "run_prefix": prefix,
        }
        await console.until("user.message.complete")
        assert model.requests == [] and console.said == []
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("line", "action", "host"),
    [
        ("/assess fix", "fix", None),
        ("/assess review 127.0.0.1:2251", "review", "127.0.0.1:2251"),
        ("/workflow compliance fix host.test", "fix", "host.test"),
        ("/workflow compliance show", "review", None),
    ],
)
async def test_host_shortcuts_open_a_picker_without_running_tools(
    runtime, line, action, host
):
    model = _Model()
    console = await _connect(runtime, model)
    try:
        message_id = await console.send(line)
        assert await console.until("compliance.guide") == {
            "context_id": console.web.inventory.context_id,
            "reply_to": message_id,
            "action": action,
            "host": host,
        }
        await console.until("user.message.complete")
        assert model.requests == []
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "line", ["/assess apply", "/assess restart abc", "/assess restart abcdef extra"]
)
async def test_bad_assessment_shortcut_stays_local(runtime, line):
    model = _Model()
    console = await _connect(runtime, model)
    try:
        await console.send(line)
        detail = await console.until("command.unsupported")
        assert "/assess restart" in detail["detail"]
        await console.until("user.message.complete")
        assert model.requests == []
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_assessment_prompt_during_a_reply_waits_for_the_turn(runtime):
    model = _Model("wait", "First.")
    console = await _connect(runtime, model)
    try:
        await console.send("go")
        await _wait(model.waiting)
        command = await console.queue("Start compliance")
        assert console.web.message_queue.entries[0].is_command
        model.release.set()
        assert (await console.until("queue.turn"))["message_id"] == command
        assert (await console.until("compliance.guide"))["reply_to"] == command
        await console.settle()
        assert len(model.requests) == 1 and console.said == ["go"]
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_what_follows_a_queued_clear_goes_to_the_new_conversation(runtime):
    model = _Model("wait", "First.", "Fresh.")
    console = await _connect(runtime, model)
    try:
        await console.send("old")
        await _wait(model.waiting)
        old_id = console.web.engagement_store.engagement_id
        await console.queue("/clear")
        await console.queue("new")
        model.release.set()
        await console.until("session.cleared")
        await console.until("queue.turn")
        await console.settle()
        assert console.said == ["new"]
        assert console.web.engagement_store.engagement_id != old_id
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["/clear", "engagement.new"])
async def test_a_held_message_does_not_reach_another_engagement(runtime, switch):
    model = _Model("wait", "Fresh.")
    console = await _connect(runtime, model)
    try:
        first = await console.send("old")
        await _wait(model.waiting)
        await console.queue("held")
        await console.stop(first)
        await console.until("user.message.complete")
        if switch == "/clear":
            await console.send(switch)
            await console.until("session.cleared")
        else:
            await console.communicator.send_json_to(
                {
                    "type": switch,
                    "request_id": "new-1",
                    "context_id": console.web.engagements.context_id,
                }
            )
            await console.until("engagement.started")
        await console.settle()
        assert console.queued == []
        await console.send("new")
        await console.until("user.message.accepted")
        await console.until("user.message.complete")
        assert console.said == ["new"]
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_queued_resume_holds_what_was_meant_for_the_other_conversation(runtime):
    model = _Model("wait", "First.")
    console = await _connect(runtime, model)
    try:
        await console.send("go")
        await _wait(model.waiting)
        await console.queue("/resume")
        await console.queue("for the other")
        model.release.set()
        await console.until("command.unsupported")
        await console.settle()
        assert console.queued == ["for the other"]
        assert console.said == ["go"]
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_compliance_run_finishes_before_queued_messages_go_out():
    finish = asyncio.Event()
    handled = []

    async def handle(message, **options):
        handled.append((message, options.get("queued", False)))
        if message == "assess":
            await finish.wait()

    consumer = _consumer(handle)
    consumer.session.inventory = SimpleNamespace(context_id="current")
    await consumer.receive_json(
        {
            "type": "compliance.run",
            "context_id": "current",
            "message_id": "run",
            "message": "assess",
        }
    )
    await consumer.receive_json(
        {"type": "user.message", "message_id": "m1", "message": "later"}
    )
    [entry] = consumer.session.message_queue.entries
    await consumer.receive_json(
        {"type": "queue.action", "action": "send_now", "entry_id": entry.id}
    )
    events = consumer.bus.drain_nowait()
    assert events[-1]["type"] == "queue.rejected"
    assert "compliance run" in events[-1]["payload"]["detail"]
    assert not consumer.session.message_queue.send_now_requested.is_set()
    finish.set()
    await consumer._message_task
    await asyncio.sleep(0)
    await consumer._message_task
    assert handled == [("assess", False), ("later", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("content, cut_off", [("", False), ("Partial", True)])
async def test_an_unusable_workflow_reply_holds_the_queue(runtime, content, cut_off):
    reply = LLMResponse(
        content=content, model="fake-model", output_limit_reached=cut_off
    )
    model = _Model("wait", reply, "Unwanted.")
    console = await _connect(runtime, model)
    web = console.web
    handle = web.handle_user_message

    async def as_workflow(message, *, message_id=None, **options):
        await handle(message, workflow_id=message_id, **options)

    try:
        with patch.object(web, "handle_user_message", as_workflow):
            await console.send("assess")
            await _wait(model.waiting)
            await console.queue("hold me")
            model.release.set()
            await console.until("user.message.complete")
            await console.settle()
        assert len(model.requests) == 1
        assert console.queued == ["hold me"]
        assert web.message_queue.held
        assert "hold me" not in console.said
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision, result, held",
    [
        ("deny", None, True),
        ("approve_once", ToolResult(success=False, output="", error="No."), True),
        ("approve_once", RuntimeError("Broken."), True),
        ("approve_once", ToolResult(success=True, output="Ready."), False),
    ],
    ids=["denied", "failed", "error", "ready"],
)
@pytest.mark.parametrize(
    "request_fields",
    [
        {"url": "https://github.com/example/profile", "commit": "a" * 40},
        {"fix_id": "pci-dss-rhel9"},
    ],
    ids=["project", "fix"],
)
async def test_only_a_successful_preparation_sends_the_queue(
    runtime, request_fields, decision, result, held
):
    model = _Model("Answered.")
    console = await _connect(runtime, model)
    web = console.web
    web.config = web.config.model_copy(update={"execution_enabled": True})
    web.set_approval_mode("strict")
    tool = next(tool for tool in web.tools if isinstance(tool, ComplianceProfileTool))
    run = AsyncMock(side_effect=[result])
    try:
        with (
            patch.object(tool, "validate_params", return_value=None),
            patch.object(tool, "execute", run),
        ):
            await console.communicator.send_json_to(
                {
                    "type": "compliance.project.prepare",
                    "context_id": web.inventory.context_id,
                    "message_id": "prepare",
                    "project_request": request_fields,
                }
            )
            approval = await console.until("approval.request")
            await console.queue("hold me")
            await console.communicator.send_json_to(
                {
                    "type": "approval.response",
                    "approval_id": approval["approval_id"],
                    "decision": decision,
                }
            )
            await console.until("user.message.complete")
            await console.settle()
        assert run.await_count == (0 if decision == "deny" else 1)
        assert console.queued == (["hold me"] if held else [])
        assert web.message_queue.held is held
        assert ("hold me" in console.said) is not held
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("status, held", [("failed", True), ("attention", False)])
@pytest.mark.parametrize("community", [False, True])
async def test_a_compliance_run_that_falls_short_holds_the_queue(
    runtime, tmp_path, status, held, community
):
    model = (
        _Model("Answered.")
        if community
        else _Model("wait", "The run is over.", "Answered.")
    )
    console = await _connect(runtime, model)
    web = console.web
    web.engagement_workspace()
    request = _create_mock_request(tmp_path, "assess").model_dump()
    if community:
        request["baseline_id"] = None
    run = build_run(web, request, "assessment")
    if community:
        run.record["plan"]["profile_bundle"] = {
            "source": {"verification": "cache-verified"}
        }
    run.prepare = AsyncMock()
    run.plan_message = MagicMock(return_value="plan")

    async def direct(selected, engine, tools, _interrupt):
        assert selected is run and community
        assert engine is web.engine and tools is web.tools
        model.waiting.set()
        await model.release.wait()

    async def finish(_interrupt):
        run.record["status"] = status

    run.finish = finish

    try:
        with (
            patch("kerkov.web.runtime.session.build_run", return_value=run),
            patch("kerkov.web.runtime.session.run_community_plan", direct),
        ):
            await console.communicator.send_json_to(
                {
                    "type": "compliance.run",
                    "context_id": web.inventory.context_id,
                    "message_id": "assessment",
                    "message": "assess",
                    "workflow_request": request,
                }
            )
            await _wait(model.waiting)
            await console.queue("later")
            model.release.set()
            await console.until("user.message.complete")
            await console.settle()
        assert web.message_queue.held is held
        assert console.queued == (["later"] if held else [])
        expected = [] if community else ["plan"]
        assert console.said == (expected if held else [*expected, "later"])
        assert run.plan_message.call_count == (0 if community else 1)
    finally:
        await console.communicator.disconnect()


@pytest.mark.asyncio
async def test_a_full_queue_refuses_another_message():
    release = asyncio.Event()

    async def handle(message, **options):
        await release.wait()

    consumer = _consumer(handle)
    for index in range(MAX_QUEUED_MESSAGES + 2):
        await consumer.receive_json(
            {"type": "user.message", "message_id": f"m{index}", "message": "hello"}
        )
    [rejected] = [
        event["payload"]
        for event in consumer.bus.drain_nowait()
        if event["type"] == "user.message.rejected"
    ]
    assert rejected["message_id"] == f"m{MAX_QUEUED_MESSAGES + 1}"
    assert "queue is full" in rejected["detail"]
    consumer._message_task.cancel()


@pytest.mark.asyncio
async def test_disconnecting_discards_the_queue(runtime):
    model = _Model("wait")
    console = await _connect(runtime, model)
    await console.send("go")
    await _wait(model.waiting)
    await console.queue("never")
    await console.communicator.disconnect()
    assert console.queued == []
    assert console.said == ["go"]
    assert len(model.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ends_with", ["reply", "tool call"])
async def test_a_slow_disconnect_sends_nothing_that_was_queued(
    runtime, monkeypatch, ends_with
):
    cleaning, cleaned = asyncio.Event(), asyncio.Event()

    async def close(_catalogs) -> None:
        cleaning.set()
        await cleaned.wait()

    monkeypatch.setattr(LabCatalogs, "close", close)
    monkeypatch.setattr(LabCatalogs, "request", lambda _catalogs, _content: None)
    model = _Model("wait", "First.", "Unwanted.")
    if ends_with == "tool call":
        model = _Model(_calls(), "First.", "Unwanted.")
    console = await _connect(runtime, model)
    tool = _add_tool(console.web)
    await console.communicator.send_json_to({"type": "vulnhub.search"})
    await console.send("go")
    await _wait(model.waiting if ends_with == "reply" else tool.started)
    await console.queue("never")

    disconnect = asyncio.create_task(console.communicator.disconnect())
    await _wait(cleaning)
    # The turn finishes while cleanup is still waiting.
    model.release.set()
    tool.release.set()
    await console.settle()
    cleaned.set()
    await disconnect

    assert console.said == ["go"]
    assert len(model.requests) == (1 if ends_with == "reply" else 2)
