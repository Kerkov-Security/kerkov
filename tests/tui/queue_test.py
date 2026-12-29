"""Queued messages in the TUI: real engine turns driven through the app."""

import asyncio
import unittest
from collections import Counter
from typing import Any, Optional
from unittest.mock import patch

from kerkov.agents.agent_session import AgentState
from kerkov.cli.messages.workflow_message import WorkflowMessage
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.providers.base_provider import ProviderAPIError
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.runtime.store import NoticeRow, ReportRow, ToolRow, ToolState, UserRow
from tests.tui.agents_test import _create_mock_session, _report
from tests.tui.host_test import _EchoTool, _run, _wait_for_approval, _wait_idle

WAIT_SECONDS = 10.0


class _ScanTool(_EchoTool):
    """Runs until released, so a test can act while a tool is running."""

    def __init__(self) -> None:
        super().__init__()
        self.name = "scan"
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, toolParams) -> ToolResult:
        self.started.set()
        await self.release.wait()
        return ToolResult(success=True, output="open ports")


class _Model:
    """Plays replies back in order; a reply given as "wait" blocks until released."""

    def __init__(self, host: Any, *replies: Any) -> None:
        self.replies = list(replies)
        self.requests: list[list[Message]] = []
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        host.provder_manager.provider.complete = self.complete

    async def complete(self, messages, on_delta=None, **kwargs: Any) -> LLMResponse:
        self.requests.append(list(messages))
        reply = self.replies.pop(0)
        if reply == "wait":
            self.waiting.set()
            await self.release.wait()
            self.release.clear()
            self.waiting.clear()
            reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, LLMResponse):
            return reply
        if on_delta is not None:
            on_delta(reply)
        # Marked finished, so no completion check follows a tool call.
        end = ToolCall(tool_name="end_turn", parameters={"status": "done"}, call_id="e")
        return LLMResponse(content=reply, model="m", tool_calls=[end])

    def asked(self, index: int) -> list[str]:
        """The operator's messages in one request."""
        return [m.content for m in self.requests[index] if m.role == "user"]


def _calls(*names: str) -> LLMResponse:
    return LLMResponse(
        content="",
        model="m",
        tool_calls=[
            ToolCall(tool_name=name, parameters={}, call_id=f"call-{index}")
            for index, name in enumerate(names)
        ],
    )


def _scan_tool(host: Any) -> _ScanTool:
    tool = _ScanTool()
    host.tools.append(tool)
    host.approval_mode_manager.set_for_engagement(
        ApprovalMode.PERMISSIVE, host.engagement_store
    )
    return tool


async def _wait_for(pilot: Any, condition: Any, what: str) -> None:
    deadline = asyncio.get_running_loop().time() + WAIT_SECONDS
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await pilot.pause(0.02)


async def _wait_drained(app: Any, host: Any, pilot: Any) -> None:
    """Until no turn runs and none is about to start on a queued entry."""
    await _wait_for(pilot, lambda: not app.busy and not host.queue.ready, "an idle app")
    await _wait_idle(app, pilot, WAIT_SECONDS)


async def _start(pilot: Any, text: str, ready: asyncio.Event) -> None:
    await pilot.press(*text, "enter")
    await asyncio.wait_for(ready.wait(), WAIT_SECONDS)
    await pilot.pause()


def _queued(host: Any) -> list[str]:
    return [entry.text for entry in host.queue.entries]


def _user_rows(app: Any) -> list[str]:
    return [row.text for row in app.store.rows if isinstance(row, UserRow)]


def _head(app: Any) -> str:
    return str(app.session_view.queue_panel.query_one(".queue-head").render())


def _waiting(app: Any) -> list[str]:
    return [
        str(row.render())
        for row in app.session_view.transcript.query(".waiting-messages")
    ]


def _meta(app: Any) -> str:
    return str(app.active_prompt.query_one(".prompt-meta").render())


def _said(host: Any) -> list[str]:
    return [m.content for m in host.conversation_history if m.role == "user"]


class DeliveryTest(unittest.TestCase):
    def test_a_message_sent_during_a_tool_call_is_read_in_the_same_turn(self):
        async def body(app, host, pilot):
            tool = _scan_tool(host)
            model = _Model(host, _calls("scan"), "Done.")
            await _start(pilot, "go", tool.started)
            await pilot.press(*"also port 80", "enter")
            await pilot.pause()

            self.assertEqual(app.active_prompt.text, "")
            self.assertEqual(_queued(host), ["also port 80"])
            self.assertTrue(app.session_view.queue_panel.display)
            self.assertFalse(app.session_view.queue_panel.list.display)
            self.assertEqual(_waiting(app), ["also port 80  Waiting"])
            self.assertNotIn("send now", _head(app))
            self.assertFalse(host.queue.send_now_requested.is_set())
            self.assertEqual(_said(host), ["go"])
            self.assertEqual(_user_rows(app), ["go"])
            tool.release.set()
            await _wait_drained(app, host, pilot)

            self.assertEqual(len(model.requests), 2)
            self.assertEqual(model.asked(1), ["go", "also port 80"])
            self.assertEqual(_user_rows(app), ["go", "also port 80"])
            self.assertEqual(_waiting(app), [])
            self.assertFalse(app.session_view.queue_panel.display)

        _run([], body)

    def test_a_message_sent_during_the_final_reply_is_answered_without_a_keypress(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Second.")
            await _start(pilot, "one", model.waiting)
            await pilot.press(*"two", "enter")
            model.release.set()
            await _wait_drained(app, host, pilot)

            self.assertEqual(len(model.requests), 2)
            self.assertEqual(_said(host), ["one", "two"])
            self.assertEqual(_user_rows(app), ["one", "two"])
            self.assertEqual(host.conversation_history[-1].content, "Second.")

        _run([], body)

    def test_a_queued_message_and_a_finished_agent_start_one_turn(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Both read.")
            session = _create_mock_session(host)
            await _start(pilot, "one", model.waiting)
            await pilot.press(*"two", "enter")
            session.report = _report()
            session.set_state(AgentState.DONE)
            model.release.set()
            await _wait_drained(app, host, pilot)

            self.assertEqual(len(model.requests), 2)
            one, report, two = _said(host)
            self.assertEqual((one, two), ("one", "two"))
            self.assertTrue(report.startswith("Agent "))
            reports = [row for row in app.store.rows if isinstance(row, ReportRow)]
            self.assertEqual(len(reports), 1)

        _run([], body)

    def test_a_report_that_wins_the_next_turn_carries_the_queued_message(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Both read.")
            session = _create_mock_session(host)
            await _start(pilot, "one", model.waiting)
            await pilot.press(*"two", "enter")
            # The turn has ended but the app has not yet looked at the queue.
            start_next = host.start_next

            def report_first():
                if session.report is None:
                    session.report = _report()
                    session.set_state(AgentState.DONE)
                start_next()

            with patch.object(host, "start_next", report_first):
                model.release.set()
                await _wait_drained(app, host, pilot)

            self.assertEqual(len(model.requests), 2)
            self.assertEqual(Counter(_said(host))["two"], 1)
            self.assertTrue(session.report_delivered)

        _run([], body)

    def test_a_finished_agent_does_not_start_a_turn_ahead_of_a_queued_clear(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Fresh.", "Unwanted.")
            session = _create_mock_session(host)
            await _start(pilot, "one", model.waiting)
            await pilot.press(*"/clear", "enter", *"fresh", "enter")
            start_next = host.start_next

            def report_first():
                if session.report is None:
                    session.report = _report()
                    session.set_state(AgentState.DONE)
                start_next()

            with patch.object(host, "start_next", report_first):
                model.release.set()
                await _wait_drained(app, host, pilot)

            self.assertEqual(len(model.requests), 2)
            self.assertEqual(model.asked(1), ["fresh"])
            self.assertEqual(_said(host), ["fresh"])

        _run([], body)

    def test_a_reply_cut_off_by_the_output_limit_holds_the_queue(self):
        async def body(app, host, pilot):
            cut_off = LLMResponse(content="Half", model="m", output_limit_reached=True)
            model = _Model(host, "wait", cut_off, "Unwanted.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"held", "enter")
            model.release.set()
            await _wait_drained(app, host, pilot)
            self.assertEqual(len(model.requests), 1)
            self.assertEqual(_queued(host), ["held"])
            self.assertIn("on hold", _head(app))
            self.assertEqual(_waiting(app), ["held  On hold"])
            self.assertEqual(_said(host), ["go"])

        _run([], body)


class EntryActionTest(unittest.TestCase):
    def test_entries_are_moved_edited_and_removed_from_the_list(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Rest.")
            await _start(pilot, "go", model.waiting)
            for text in ("alpha", "beta", "gamma"):
                await pilot.press(*text, "enter")
            self.assertEqual(
                _waiting(app), ["alpha  Waiting\n\nbeta  Waiting\n\ngamma  Waiting"]
            )
            await pilot.press("up")
            self.assertTrue(app.session_view.queue_panel.list.has_focus)
            self.assertEqual(_waiting(app), [])
            await pilot.press("t")
            self.assertEqual(_queued(host), ["gamma", "alpha", "beta"])

            # The selection follows its entry to the top.
            await pilot.press("down", "x")
            self.assertEqual(_queued(host), ["gamma", "beta"])
            await pilot.press("e")
            await pilot.pause()
            self.assertEqual(_queued(host), ["gamma"])
            self.assertEqual(_waiting(app), ["gamma  Waiting"])
            self.assertEqual(app.active_prompt.text, "beta")
            self.assertIs(app.focused, app.active_prompt.input)
            model.release.set()
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "gamma"])
            self.assertEqual(app.active_prompt.text, "beta")

        _run([], body)

    def test_editing_keeps_the_draft(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"queued", "enter", *"draft", "up", "enter")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "queued\ndraft")
            self.assertEqual(_queued(host), [])
            model.release.set()
            await _wait_drained(app, host, pilot)

        _run([], body)

    def test_the_list_returns_focus_to_the_prompt(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Second.")
            await _start(pilot, "go", model.waiting)
            prompt = app.active_prompt.input
            await pilot.press("up")
            self.assertIs(app.focused, prompt)
            await pilot.press(*"queued", "enter", "up")
            self.assertIsNot(app.focused, prompt)
            await pilot.press("escape")
            self.assertIs(app.focused, prompt)
            self.assertFalse(app.status.interrupt_armed)
            await pilot.press("up", "down")
            self.assertIs(app.focused, prompt)
            # Delivering the last entry cannot strand the focus either.
            await pilot.press("up")
            model.release.set()
            await _wait_drained(app, host, pilot)
            self.assertIs(app.focused, prompt)

        _run([], body)

    def test_acting_on_a_delivered_entry_says_so_and_changes_nothing(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"sent", "enter", *"waiting", "enter", "up", "up")
            # Delivered, with the keypress already on its way to the old list.
            with patch.object(app, "queue_changed"):
                host.queue.take_next()
            for key in ("t", "s", "x", "e"):
                with patch.object(app, "notify") as notify:
                    await pilot.press(key)
                    notify.assert_called_once()
                    self.assertIn("already sent", notify.call_args.args[0])
            self.assertEqual(_queued(host), ["waiting"])
            self.assertEqual(app.active_prompt.text, "")
            self.assertFalse(host.queue.send_now_requested.is_set())
            host.discard_queue()
            model.release.set()
            await _wait_drained(app, host, pilot)

        _run([], body)

    def test_an_entry_delivered_after_it_was_chosen_does_not_edit_the_next(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"alpha", "enter", *"/clear", "enter", *"draft")
            await pilot.press("up", "up")
            with patch.object(app, "notify") as notify:
                # Delivered before Textual dispatches the selection.
                app.session_view.queue_panel.list.action_select()
                self.assertEqual(host.queue.take_message().text, "alpha")
                await pilot.pause()
                notify.assert_called_once()
                self.assertIn("already sent", notify.call_args.args[0])
            self.assertEqual(_queued(host), ["/clear"])
            self.assertEqual(app.active_prompt.text, "draft")
            host.discard_queue()
            model.release.set()
            await _wait_drained(app, host, pilot)

        _run([], body)


class SendNowTest(unittest.TestCase):
    def _assert_answered_once(self, host, model, text: str) -> None:
        self.assertEqual(_said(host).count(text), 1)
        self.assertEqual(host.conversation_history[-1].content, "Answered.")
        self.assertIn(text, model.asked(-1))
        self.assertFalse(host.input_manager.interrupt_requested.is_set())
        calls = [m.call_id for m in host.conversation_history if m.role == "tool"]
        self.assertEqual(len(calls), len(set(calls)))

    def test_during_a_model_reply(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"urgent")
            self.assertIn("ctrl+x s send now (stops the reply)", _meta(app))
            await pilot.press("ctrl+x", "s")
            await _wait_drained(app, host, pilot)
            self.assertEqual(app.active_prompt.text, "")
            self._assert_answered_once(host, model, "urgent")

        _run([], body)

    def test_during_a_tool_call_after_naming_the_tool_it_stops(self):
        async def body(app, host, pilot):
            tool = _scan_tool(host)
            model = _Model(host, _calls("scan", "scan"), "Answered.")
            await _start(pilot, "go", tool.started)
            await pilot.press(*"urgent")
            self.assertIn("send now (stops scan)", _meta(app))
            await pilot.press("ctrl+enter")
            await _wait_drained(app, host, pilot)

            self._assert_answered_once(host, model, "urgent")
            results = [m for m in host.conversation_history if m.role == "tool"]
            self.assertEqual([m.call_id for m in results], ["call-0", "call-1"])
            row = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(row.state, ToolState.INTERRUPTED)

        _run([], body)

    def test_a_pending_approval_is_withdrawn_and_the_call_does_not_run(self):
        for keys in (("ctrl+x", "s"), ("ctrl+enter",)):
            with self.subTest(keys=keys):
                self._assert_withdraws_the_approval(keys)

    def _assert_withdraws_the_approval(self, keys):
        ran = []

        async def body(app, host, pilot):
            echo = next(tool for tool in host.tools if tool.name == "echo")

            async def record(params):
                ran.append(params)
                return ToolResult(success=True, output="")

            echo.run = record
            model = _Model(host, "wait", _calls("echo"), "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"urgent", "enter")
            model.release.set()
            await _wait_for_approval(app, pilot)
            self.assertEqual(_queued(host), ["urgent"])
            self.assertIn("ctrl+x s send now (withdraws echo)", _head(app))
            await pilot.press(*keys)
            await _wait_drained(app, host, pilot)

            self.assertIsNone(app.store.pending_approval)
            self.assertTrue(app.active_prompt.display)
            self._assert_answered_once(host, model, "urgent")

        _run([], body)
        self.assertEqual(ran, [])

    def test_a_draft_hidden_by_an_approval_shows_what_sending_it_withdraws(self):
        for keys in (("ctrl+x", "s"), ("ctrl+enter",)):
            with self.subTest(keys=keys):
                self._assert_sends_the_hidden_draft(keys)

    def _assert_sends_the_hidden_draft(self, keys):
        async def body(app, host, pilot):
            model = _Model(host, "wait", _calls("echo"), "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"urgent")
            model.release.set()
            await _wait_for_approval(app, pilot)
            self.assertTrue(app.session_view.queue_panel.display)
            self.assertEqual(_head(app), "draft: ctrl+x s send now (withdraws echo)")
            await pilot.press(*keys)
            await _wait_drained(app, host, pilot)
            self.assertFalse(app.session_view.queue_panel.display)
            self._assert_answered_once(host, model, "urgent")

        _run([], body)

    def test_the_selected_entry_goes_before_the_ones_ahead_of_it(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"first", "enter", *"second", "enter", "up")
            self.assertIn("s send now (stops the reply)", _head(app))
            await pilot.press("s")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "second", "first"])
            self.assertEqual(len(model.requests), 2)

        _run([], body)

    def test_it_waits_for_a_compliance_run(self):
        async def body(app, host, pilot):
            model = _Model(host, "Answered.")
            finish = asyncio.Event()

            async def run(_message, _cli):
                await finish.wait()

            with patch.object(WorkflowMessage, "execute", run):
                await pilot.press(*"/workflow compliance runs", "enter")
                await pilot.pause()
                await pilot.press(*"later", "enter", *"urgent")
                self.assertNotIn("send now", _meta(app))
                await pilot.press("ctrl+x", "s")
                await pilot.pause()
                self.assertEqual(app.active_prompt.text, "urgent")
                self.assertEqual(_queued(host), ["later"])
                self.assertEqual(model.requests, [])
                finish.set()
                await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["later"])

        _run([], body)

    def test_an_unusable_compliance_reply_holds_the_queue(self):
        replies = {
            "empty": LLMResponse(content="", model="m"),
            "cut off": LLMResponse(
                content="Partial", model="m", output_limit_reached=True
            ),
        }
        for name, reply in replies.items():
            with self.subTest(name):

                async def body(app, host, pilot):
                    model = _Model(host, "wait", reply, "Unwanted.")

                    async def run(_message, cli):
                        await cli.run_workflow_turn(
                            "plan",
                            approval=cli.interactive_approval(),
                            output=cli.output_sink,
                            overlay="overlay",
                        )

                    with patch.object(WorkflowMessage, "execute", run):
                        await _start(pilot, "/workflow compliance run", model.waiting)
                        await pilot.press(*"later", "enter")
                        model.release.set()
                        await _wait_drained(app, host, pilot)

                    self.assertEqual(len(model.requests), 1)
                    self.assertEqual(_queued(host), ["later"])
                    self.assertTrue(host.queue.held)
                    self.assertEqual(_said(host), ["plan"])

                _run([], body)

    def test_an_idle_draft_is_sent_ahead_of_a_held_queue(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"held", "enter", "ctrl+c")
            await _wait_drained(app, host, pilot)
            await pilot.press(*"urgent", "ctrl+x", "s")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "urgent", "held"])

        _run([], body)

    def test_a_draft_sent_from_home_leaves_both_prompts_empty(self):
        for keys in (("ctrl+x", "s"), ("ctrl+enter",), ("enter",)):
            with self.subTest(keys=keys):

                async def body(app, host, pilot):
                    model = _Model(host, "Answered.", "Unwanted.")
                    self.assertEqual(app.current_view, "home")
                    await pilot.press(*"draft", *keys)
                    await _wait_drained(app, host, pilot)
                    self.assertEqual(app.current_view, "session")
                    self.assertEqual(app.active_prompt.text, "")
                    await pilot.press("enter")
                    await _wait_drained(app, host, pilot)
                    self.assertEqual(len(model.requests), 1)
                    self.assertEqual(_said(host), ["draft"])

                _run([], body)

    def test_enter_on_home_behind_a_held_queue_leaves_no_draft(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.", "Unwanted.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"held", "enter", "ctrl+c")
            await _wait_drained(app, host, pilot)
            app.show_view("home")
            await pilot.pause()
            await pilot.press(*"more", "enter")
            await _wait_drained(app, host, pilot)
            self.assertEqual(app.current_view, "session")
            self.assertEqual(app.active_prompt.text, "")
            self.assertEqual(_said(host), ["go", "held", "more"])
            self.assertEqual(len(model.requests), 2)

        _run([], body)


class InterruptTest(unittest.TestCase):
    def test_double_escape_sends_the_next_entry(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"next", "enter", "escape", "escape")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "next"])
            self.assertEqual(host.conversation_history[-1].content, "Answered.")

        _run([], body)

    def test_a_report_waiting_at_an_interrupt_goes_out_with_the_next_entry(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.", "Unwanted.")
            session = _create_mock_session(host)
            await _start(pilot, "go", model.waiting)
            session.report = _report()
            session.set_state(AgentState.DONE)
            await pilot.press(*"next", "enter", "escape", "escape")
            await _wait_drained(app, host, pilot)
            self.assertEqual(len(model.requests), 2)
            self.assertTrue(session.report_delivered)
            self.assertEqual(_said(host)[-1], "next")
            # It asks for a message, and one was already on its way.
            notices = [str(r.body) for r in app.store.rows if isinstance(r, NoticeRow)]
            self.assertFalse([text for text in notices if "are waiting" in text])

        _run([], body)

    def test_ctrl_c_holds_the_queue_until_the_operator_sends_again(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"held", "enter", "ctrl+c")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_queued(host), ["held"])
            self.assertIn("on hold", _head(app))
            self.assertEqual(len(model.requests), 1)

            await pilot.press(*"continue", "enter")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "held", "continue"])
            self.assertEqual(len(model.requests), 2)

        _run([], body)

    def test_a_failed_turn_holds_the_queue_and_a_command_can_go_first(self):
        async def body(app, host, pilot):
            failure = ProviderAPIError("unavailable")
            model = _Model(host, "wait", failure, "Answered.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"held", "enter")
            model.release.set()
            await _wait_drained(app, host, pilot)
            self.assertEqual(_queued(host), ["held"])
            self.assertEqual(len(model.requests), 1)

            await pilot.press(*"/effort high", "enter")
            await _wait_drained(app, host, pilot)
            self.assertEqual(app.status.reasoning_effort, "high")
            self.assertEqual(_queued(host), ["held"])

            await pilot.press("ctrl+x", "s")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["go", "held"])

        _run([], body)

    def test_quitting_discards_the_queue(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"never", "enter")
            await app.action_quit()

        host = _run([], body)
        self.assertEqual(_said(host), ["go"])
        self.assertEqual(_queued(host), [])


class CommandTest(unittest.TestCase):
    def test_commands_wait_for_the_turn_and_hold_back_what_follows(self):
        seen: list[Optional[str]] = []

        async def body(app, host, pilot):
            tool = _scan_tool(host)
            model = _Model(host, _calls("scan"), "First.", "Second.")
            complete = model.complete

            async def record_effort(*args, **kwargs):
                effort = kwargs.get("reasoning_effort")
                seen.append(effort.value if effort else None)
                return await complete(*args, **kwargs)

            host.provder_manager.provider.complete = record_effort
            await _start(pilot, "go", tool.started)
            await pilot.press(*"/effort high", "enter", *"then this", "enter")
            tool.release.set()
            await _wait_drained(app, host, pilot)

            # The running turn read neither; the second began after the command.
            self.assertEqual(model.asked(1), ["go"])
            self.assertEqual(_said(host), ["go", "then this"])

        _run([], body)
        self.assertEqual(seen, ["medium", "medium", "high"])

    def test_what_follows_a_queued_clear_goes_to_the_new_conversation(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.", "Fresh.")
            await _start(pilot, "old", model.waiting)
            old_id = host.engagement_store.engagement_id
            await pilot.press(*"/clear", "enter", *"new", "enter")
            self.assertEqual(
                _waiting(app), ["/clear  Waiting · command\n\nnew  Waiting"]
            )
            model.release.set()
            await _wait_drained(app, host, pilot)

            self.assertNotEqual(host.engagement_store.engagement_id, old_id)
            self.assertEqual(_said(host), ["new"])
            self.assertEqual(model.asked(1), ["new"])
            self.assertEqual(_waiting(app), [])
            self.assertEqual(app.current_view, "session")

        _run([], body)

    def test_a_held_message_does_not_follow_a_direct_clear(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "Fresh.")
            await _start(pilot, "old", model.waiting)
            await pilot.press(*"held", "enter", "ctrl+c")
            await _wait_drained(app, host, pilot)
            await pilot.press(*"/clear", "enter")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_queued(host), [])
            await pilot.press(*"new", "enter")
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), ["new"])

        _run([], body)

    def test_a_queued_resume_that_fails_holds_what_was_meant_for_it(self):
        async def body(app, host, pilot):
            model = _Model(host, "wait", "First.")
            await _start(pilot, "go", model.waiting)
            await pilot.press(*"/resume missing", "enter", *"for the other", "enter")
            model.release.set()
            await _wait_drained(app, host, pilot)
            self.assertEqual(_queued(host), ["for the other"])
            self.assertTrue(host.queue.held)
            self.assertEqual(_said(host), ["go"])

        _run([], body)

    def test_a_direct_switch_leaves_new_input_in_the_prompt(self):
        cases = (
            ("/resume missing", "restore_engagement", ["go"]),
            ("/clear", "settle_agents_for_conversation_switch", []),
        )
        for command, step, said in cases:
            for key in ("enter", "ctrl+enter"):
                with self.subTest(command=command, key=key):

                    async def body(app, host, pilot):
                        model = _Model(host, "First.", "Unwanted.")
                        await pilot.press(*"go", "enter")
                        await _wait_drained(app, host, pilot)
                        started, release = asyncio.Event(), asyncio.Event()

                        async def blocked(*args, **kwargs):
                            started.set()
                            await release.wait()

                        with patch.object(host, step, blocked):
                            await _start(pilot, command, started)
                            await pilot.press(*"for other")
                            self.assertNotIn("queue", _meta(app))
                            await pilot.press(key)
                            await pilot.pause()
                            self.assertEqual(_queued(host), [])
                            self.assertEqual(app.active_prompt.text, "for other")
                            release.set()
                            await _wait_drained(app, host, pilot)

                        self.assertEqual(len(model.requests), 1)
                        self.assertEqual(_said(host), said)
                        self.assertEqual(app.active_prompt.text, "for other")
                        # The conversation is settled, so the draft can go now.
                        await pilot.press("enter")
                        await _wait_drained(app, host, pilot)
                        self.assertEqual(_said(host), [*said, "for other"])

                    _run([], body)

    def test_a_held_entry_cannot_be_sent_during_a_direct_switch(self):
        for keys in (("ctrl+x", "s"), ("ctrl+enter",), ("up", "s")):
            with self.subTest(keys=keys):

                async def body(app, host, pilot):
                    model = _Model(host, "wait", "First.", "Unwanted.")
                    await _start(pilot, "go", model.waiting)
                    await pilot.press(*"/resume missing", "enter")
                    await pilot.press(*"for other", "enter")
                    model.release.set()
                    await _wait_drained(app, host, pilot)
                    self.assertTrue(host.queue.held)
                    started, release = asyncio.Event(), asyncio.Event()

                    async def blocked(*args, **kwargs):
                        started.set()
                        await release.wait()

                    with patch.object(host, "restore_engagement", blocked):
                        await _start(pilot, "/resume missing", started)
                        await pilot.press(*keys)
                        await pilot.pause()
                        self.assertTrue(host.queue.held)
                        release.set()
                        await _wait_drained(app, host, pilot)

                    self.assertEqual(_queued(host), ["for other"])
                    self.assertTrue(host.queue.held)
                    self.assertEqual(len(model.requests), 1)
                    self.assertEqual(_said(host), ["go"])

                _run([], body)

    def test_input_right_behind_a_direct_switch_is_not_queued(self):
        async def body(app, host, pilot):
            model = _Model(host, "First.")
            await pilot.press(*"go", "enter")
            await _wait_drained(app, host, pilot)
            # Both arrive before the worker for the first has begun to run.
            self.assertTrue(app.submit_text("/clear"))
            self.assertFalse(app.submit_text("for other"))
            await _wait_drained(app, host, pilot)
            self.assertEqual(_said(host), [])
            self.assertEqual(len(model.requests), 1)

        _run([], body)


if __name__ == "__main__":
    unittest.main()
