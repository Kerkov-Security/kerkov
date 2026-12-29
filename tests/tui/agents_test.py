"""Agents in the TUI: the agent view, the activity drawer and report rows."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock

from textual import events

from kerkov.agents.agent_session import AgentSession, AgentState
from kerkov.agents.models import AgentRunReport
from kerkov.cli.input_parser import InputParser
from kerkov.context.token_tracker import TokenTracker
from kerkov.models.basic_models import LLMResponse
from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import SelectDialog
from kerkov.tui.runtime.agents import send_to_agent
from kerkov.tui.runtime.history import report_header, rows_from_history
from kerkov.tui.runtime.store import NoticeRow, ReportRow, TranscriptStore
from kerkov.tui.views.agent import agent_header
from kerkov.tui.widgets.drawer import agent_option
from tests.tui.host_test import _create_mock_host, _isolated, _wait_idle


def _create_mock_session(
    host, agent_id: str = "a1", state: AgentState = AgentState.RUNNING
) -> AgentSession:
    supervisor = host.agent_supervisor
    session = AgentSession(
        id=agent_id,
        agent_run_id=f"run-{agent_id}",
        profile="recon",
        task="fingerprint 80/8080",
        name=f"recon-{agent_id}",
        state=state,
        top_level=True,
    )
    session.on_event = supervisor._fan_out
    supervisor._sessions[agent_id] = session
    return session


def _report(status: str = "completed") -> AgentRunReport:
    return AgentRunReport(
        status=status,
        findings="Port 8080 runs Jenkins 2.4.",
        agent_type="recon",
        agent_run_id="run-a1",
        tokens_used=1200,
    )


def _run(responses, body) -> Any:
    with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
        host = _create_mock_host(Path(tmp), responses)

        async def scenario() -> None:
            app = KerkovTui(
                host=host, save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await body(app, host, pilot)

        asyncio.run(scenario())
        return host


def _log_text(log) -> str:
    return "\n".join(strip.text for strip in log.lines)


class AgentViewTest(unittest.TestCase):
    def test_returning_to_the_prompt_keeps_selection_and_undo(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            _create_mock_session(host)
            app.show_view("session")
            await pilot.pause()
            await pilot.press(*"draft", "ctrl+j", *"line", "shift+left")
            prompt = app.active_prompt
            selection = prompt.input.selection
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press("escape")
            self.assertEqual(app.current_view, "session")
            self.assertIs(app.focused, prompt.input)
            self.assertEqual(prompt.input.selection, selection)
            await pilot.press("ctrl+z")
            self.assertEqual(prompt.text, "draft\n")

        _run([], body)

    def test_a_paste_goes_to_the_attached_agent_until_it_finishes(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            view = app.agent_view
            for finished, expected in ((False, "scan 8080"), (True, "")):
                with self.subTest(finished=finished):
                    if finished:
                        session.state = AgentState.DONE
                    view.input.value = ""
                    app.screen.set_focus(view.log_widget)
                    app.post_message(events.Paste("scan 8080"))
                    await pilot.pause()
                    self.assertEqual(view.input.value, expected)
                    self.assertEqual(app.session_view.prompt.text, "")

        _run([], body)

    def test_header_and_drawer_show_the_agents_own_session_total(self):
        session = AgentSession(id="a1", agent_run_id="r", profile="p", task="t")
        session.token_tracker = TokenTracker()
        session.token_tracker.record_usage(1_000, 20)
        session.token_tracker.record_usage(1_500, 10)
        for render in (agent_header, agent_option):
            self.assertIn("Session total 2,530", render(session).plain)
        session.token_tracker.record_call(None)
        for render in (agent_header, agent_option):
            self.assertIn("Session total 2,530 (partial)", render(session).plain)

    def test_view_replays_output_follows_new_lines_and_esc_detaches(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            session.events.info("tool: exec nmap")
            app.show_agent_view("a1")
            await pilot.pause()
            self.assertEqual(app.current_view, "agent")
            self.assertEqual(host.agent_focus.agent_id, "a1")
            log = app.agent_view.log_widget
            self.assertIn("tool: exec nmap", _log_text(log))
            session.events.info("found 8080")
            await pilot.pause()
            self.assertIn("found 8080", _log_text(log))
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(app.current_view, "session")
            self.assertTrue(host.agent_focus.is_master)

        _run([], body)

    def test_a_hidden_view_stays_idle_and_catches_up_when_shown_again(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            header = app.agent_view.query_one(".agent-header")
            await pilot.press("escape")
            await pilot.pause()
            layouts = []
            app.screen.screen_layout_refresh_signal.subscribe(
                app.screen, layouts.append
            )
            session.iteration = 7
            session.events.info("found 8080")
            await pilot.pause()
            self.assertEqual(layouts, [])
            self.assertNotIn("iter 7", str(header.render()))
            app.show_agent_view("a1")
            await pilot.pause()
            self.assertIn("iter 7", str(header.render()))
            self.assertIn("found 8080", _log_text(app.agent_view.log_widget))

        _run([], body)

    def test_a_finished_agent_offers_no_message_input(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            session.events.info("→ report({'status': 'completed', " + "x" * 300)
            app.show_agent_view("a1")
            await pilot.pause()
            view = app.agent_view
            self.assertTrue(view.input.display)
            session.set_state(AgentState.DONE)
            await pilot.pause()
            self.assertFalse(view.input.display)
            self.assertIn("finished", str(view.query_one(".agent-hint").render()))
            self.assertGreater(len(view.log_widget.lines), 1)

        _run([], body)

    def test_typed_text_is_queued_for_the_agent(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press(*"also check 8443", "enter")
            await pilot.pause()
            self.assertEqual(session.inbox.get_nowait(), "also check 8443")
            self.assertEqual(app.agent_view.input.value, "")

        _run([], body)

    def test_unsent_text_stays_with_the_agent_it_was_typed_for(self):
        async def body(app, host, pilot):
            first = _create_mock_session(host, "a1")
            second = _create_mock_session(host, "a2")
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press(*"draft for a1")
            await pilot.press("escape")
            await pilot.pause()
            app.show_agent_view("a2")
            await pilot.pause()
            self.assertEqual(app.agent_view.input.value, "")
            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(second.inbox.empty())
            await pilot.press("escape")
            await pilot.pause()
            app.show_agent_view("a1")
            await pilot.pause()
            self.assertEqual(app.agent_view.input.value, "draft for a1")
            self.assertTrue(first.inbox.empty())

        _run([], body)

    def test_back_command_runs_instead_of_reaching_the_agent(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press(*"/back", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "session")
            self.assertTrue(host.agent_focus.is_master)
            self.assertTrue(session.inbox.empty())
            self.assertEqual(app.agent_view.input.value, "")

        _run([], body)

    def test_back_command_after_a_leading_space_still_runs(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press("space", *"/back", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "session")
            self.assertTrue(session.inbox.empty())

        _run([], body)

    def test_text_starting_with_an_absolute_path_goes_to_the_agent(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press(*"/tmp/notes.txt has the creds", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "agent")
            self.assertFalse(session.inbox.empty())
            self.assertIn("/tmp/notes.txt", str(session.inbox.get_nowait()))

        _run([], body)

    def test_review_command_toggles_review_and_stays_attached(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press(*"/agents review a1", "enter")
            await _wait_idle(app, pilot)
            self.assertTrue(session.review_tools)
            self.assertEqual(app.current_view, "agent")
            self.assertTrue(session.inbox.empty())
            self.assertEqual(app.agent_view.input.value, "")

        _run([], body)

    def test_ctrl_r_toggles_review_only_for_this_agent(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press("ctrl+r")
            self.assertTrue(session.review_tools)
            self.assertTrue(host.agent_review.should_review(session))
            await pilot.press("escape")
            await pilot.pause()
            # Detached: nobody to ask, so the agent is not held up.
            self.assertFalse(host.agent_review.should_review(session))

        _run([], body)

    def test_review_approval_is_answered_in_the_agent_view(self):
        from kerkov.tui.runtime.store import (
            ApprovalAnswer,
            ApprovalOption,
            ApprovalRequest,
        )

        async def body(app, host, pilot):
            _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            future = asyncio.get_running_loop().create_future()
            app.store.request_approval(
                ApprovalRequest(
                    tool_name="exec",
                    call="exec(command='id')",
                    options=[ApprovalOption("allow", "Allow once")],
                    future=future,
                    requester="recon-a1 (a1, recon)",
                )
            )
            await pilot.pause()
            self.assertEqual(app.current_view, "agent")
            self.assertFalse(app.agent_view.input.display)
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(future.result(), ApprovalAnswer("allow"))
            self.assertTrue(app.agent_view.input.display)

        _run([], body)

    def test_agents_command_attaches_through_the_view(self):
        async def body(app, host, pilot):
            _create_mock_session(host)
            await host.run_message(InputParser.parse_for_message_type("/agents a1"))
            await pilot.pause()
            self.assertEqual(app.current_view, "agent")
            await host.run_message(InputParser.parse_for_message_type("/back"))
            await pilot.pause()
            self.assertEqual(app.current_view, "session")

        _run([], body)

    def test_unknown_agent_is_reported(self):
        async def body(app, host, pilot):
            app.show_agent_view("a9")
            await pilot.pause()
            self.assertNotEqual(app.current_view, "agent")

        _run([], body)

    def test_header_names_the_agent_and_its_state(self):
        session = AgentSession(
            id="a1", agent_run_id="r", profile="recon", task="t", name="recon-web"
        )
        session.iteration = 3
        session.max_iterations = 30
        session.review_tools = True
        text = agent_header(session).plain
        self.assertIn("recon-web (a1, recon) · queued · iter 3/30", text)
        self.assertIn("reviewing tool calls", text)


class DrawerTest(unittest.TestCase):
    def test_leader_a_lists_agents_and_enter_opens_one(self):
        async def body(app, host, pilot):
            _create_mock_session(host, "a1")
            _create_mock_session(host, "a2", AgentState.DONE)
            await pilot.press("ctrl+x", "a")
            await pilot.pause()
            drawer = app.session_view.drawer
            self.assertTrue(drawer.is_open)
            self.assertEqual(drawer._agent_ids, ["a1", "a2"])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app.current_view, "agent")
            self.assertEqual(app.agent_view.agent_id, "a1")
            self.assertFalse(drawer.is_open)

        _run([], body)

    def test_refresh_keeps_the_highlighted_agent_when_the_order_changes(self):
        async def body(app, host, pilot):
            first = _create_mock_session(host, "a1")
            _create_mock_session(host, "a2")
            _create_mock_session(host, "a3")
            await pilot.press("ctrl+x", "a")
            await pilot.pause()
            drawer = app.session_view.drawer
            await pilot.press("down")
            await pilot.pause()
            self.assertEqual(drawer._selected_agent(), "a2")
            first.state = AgentState.DONE
            drawer.refresh_lists()
            await pilot.pause()
            self.assertEqual(drawer._agent_ids, ["a2", "a3", "a1"])
            self.assertEqual(drawer._selected_agent(), "a2")

        _run([], body)

    def test_escape_closes_the_drawer(self):
        async def body(app, host, pilot):
            await pilot.press("ctrl+x", "a")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.session_view.drawer.is_open)
            self.assertIs(app.focused, app.active_prompt.input)

        _run([], body)


class ReportTest(unittest.TestCase):
    def test_report_arriving_during_a_turn_is_delivered_after_it(self):
        async def body(app, host, pilot):
            provider = host.provder_manager.provider
            complete = provider.complete
            session = _create_mock_session(host)

            async def finish_agent(**kwargs):
                response = await complete(**kwargs)
                if len(provider.requests) == 1:
                    session.report = _report()
                    session.set_state(AgentState.DONE)
                    self.assertFalse(session.report_delivered)
                return response

            provider.complete = finish_agent
            self.assertTrue(app.submit_text("hello"))
            await _wait_idle(app, pilot)

            self.assertTrue(session.report_delivered)
            self.assertEqual(len(provider.requests), 2)
            self.assertEqual(provider.requests[1][-2].content, "Hi")
            self.assertTrue(provider.requests[1][-1].content.startswith("Agent "))
            self.assertEqual(host.conversation_history[-1].content, "Received")

        _run(
            [LLMResponse(content=text, model="m") for text in ("Hi", "Received")],
            body,
        )

    async def _interrupt_with_a_report_waiting(
        self, app: KerkovTui, host: Any, pilot: Any
    ) -> AgentSession:
        await _wait_idle(app, pilot)
        session = _create_mock_session(host)
        provider = host.provder_manager.provider
        complete = provider.complete

        async def finish_agent_then_hang(**kwargs: Any) -> LLMResponse:
            session.report = _report()
            session.set_state(AgentState.DONE)
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        provider.complete = finish_agent_then_hang
        await pilot.press(*"go", "enter")
        await pilot.pause(0.2)
        provider.complete = complete
        await pilot.press("escape", "escape")
        await _wait_idle(app, pilot)
        self.assertFalse(session.report_delivered)
        self.assertEqual(provider.requests, [])
        return session

    def test_an_interrupt_leaves_waiting_reports_for_the_next_message(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            session = await self._interrupt_with_a_report_waiting(app, host, pilot)
            provider = host.provder_manager.provider

            await pilot.press("ctrl+x", "r")
            for _ in range(100):
                await pilot.pause(0.05)
                if isinstance(app.screen, SelectDialog):
                    break
            self.assertIsInstance(app.screen, SelectDialog)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            self.assertFalse(session.report_delivered)
            self.assertEqual(provider.requests, [])

            app.show_agent_view("a1")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertEqual(app.current_view, "session")
            await _wait_idle(app, pilot)
            self.assertFalse(session.report_delivered)
            self.assertEqual(provider.requests, [])
            notices = [str(r.body) for r in app.store.rows if isinstance(r, NoticeRow)]
            self.assertEqual(" ".join(notices).count("Agent reports are waiting"), 1)

            await pilot.press(*"next", "enter")
            await _wait_idle(app, pilot)
            self.assertTrue(session.report_delivered)
            self.assertEqual(len(provider.requests), 1)

        _run([LLMResponse(content="Received", model="m")], body)

    def test_a_later_completion_delivers_the_reports_an_interrupt_held(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            held = await self._interrupt_with_a_report_waiting(app, host, pilot)
            provider = host.provder_manager.provider
            later = _create_mock_session(host, "a2")
            if attached:
                app.show_agent_view("a2")
                await pilot.pause()
            later.report = _report()
            later.set_state(AgentState.DONE)
            if attached:
                await pilot.pause()
                self.assertEqual(provider.requests, [])
                await pilot.press("escape")
                await pilot.pause()
            await _wait_idle(app, pilot)
            self.assertTrue(held.report_delivered and later.report_delivered)
            self.assertEqual(len(provider.requests), 1)

        for attached in (False, True):
            with self.subTest(attached=attached):
                _run([LLMResponse(content="Received", model="m")], body)

    def test_simultaneous_reports_reserve_one_turn_and_keep_the_draft(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            provider = host.provder_manager.provider
            complete = provider.complete
            entered = asyncio.Event()
            release = asyncio.Event()

            async def blocked_complete(**kwargs):
                response = await complete(**kwargs)
                entered.set()
                await release.wait()
                return response

            provider.complete = blocked_complete
            try:
                for agent_id in ("a1", "a2"):
                    session = _create_mock_session(host, agent_id)
                    session.report = _report()
                    session.set_state(AgentState.DONE)
                self.assertTrue(app.busy)
                await asyncio.wait_for(entered.wait(), 5)
                await pilot.press(*"next", "enter", *"draft")
                await pilot.pause()
                self.assertTrue(app.busy)
                self.assertEqual([e.text for e in host.queue.entries], ["next"])
                self.assertEqual(len(provider.requests), 2)
            finally:
                release.set()

            while len(provider.requests) < 3:
                await pilot.pause(0.05)
            await _wait_idle(app, pilot)
            self.assertEqual(app.active_prompt.text, "draft")
            self.assertEqual(len(provider.requests), 3)
            reports = [r for r in app.store.rows if isinstance(r, ReportRow)]
            self.assertEqual(len(reports), 2)
            self.assertEqual(
                [m.content for m in host.conversation_history[-3:]],
                ["Reports received", "next", "Done"],
            )

        _run(
            [
                LLMResponse(content=text, model="m")
                for text in ("Hi", "Reports received", "Done")
            ],
            body,
        )

    def test_a_finished_report_becomes_one_report_row(self):
        async def body(app, host, pilot):
            session = _create_mock_session(host, state=AgentState.DONE)
            session.report = _report()
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            reports = [r for r in app.store.rows if isinstance(r, ReportRow)]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0].agent, "recon-a1 (a1, recon)")
            self.assertTrue(session.report_delivered)
            injected = [
                m for m in host.conversation_history if m.content.startswith("Agent ")
            ]
            self.assertEqual(len(injected), 1)
            # Delivered exactly once: a second turn adds no second row.
            await pilot.press(*"again", "enter")
            await _wait_idle(app, pilot)
            reports = [r for r in app.store.rows if isinstance(r, ReportRow)]
            self.assertEqual(len(reports), 1)

        _run(
            [
                LLMResponse(content="ok", model="m"),
                LLMResponse(content="ok", model="m"),
            ],
            body,
        )

    def test_report_held_while_attached_is_delivered_on_return(self):
        async def body(app, host, pilot):
            _create_mock_session(host, "a1")
            other = _create_mock_session(host, "a2")
            app.show_agent_view("a1")
            await pilot.pause()
            other.report = _report()
            other.set_state(AgentState.DONE)
            await pilot.pause()
            await pilot.press(*"/agents review a1", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "agent")
            self.assertFalse(other.report_delivered)
            self.assertFalse([r for r in app.store.rows if isinstance(r, ReportRow)])
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            reports = [r for r in app.store.rows if isinstance(r, ReportRow)]
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0].agent, "recon-a2 (a2, recon)")
            self.assertTrue(other.report_delivered)

        _run([LLMResponse(content="ok", model="m")], body)

    def test_clear_cancels_agents_and_leaves_the_agent_view(self):
        async def body(app, host, pilot):
            _create_mock_session(host)
            app.show_agent_view("a1")
            await pilot.pause()
            await host.run_message(InputParser.parse_for_message_type("/clear"))
            await pilot.pause()
            self.assertNotEqual(app.current_view, "agent")
            self.assertTrue(host.agent_focus.is_master)

        _run([], body)

    def test_resumed_reports_rebuild_as_report_rows(self):
        from kerkov.agents.report_format import format_report_for_injection
        from kerkov.models.basic_models import Message

        session = AgentSession(
            id="a1", agent_run_id="r", profile="recon", task="t", name="recon-web"
        )
        content = format_report_for_injection(session, _report("partial"))
        self.assertEqual(report_header(content), ("recon-web (a1, recon)", "partial"))
        rows = rows_from_history(
            TranscriptStore(), [Message(role="user", content=content)]
        )
        self.assertIsInstance(rows[0], ReportRow)
        self.assertIsNone(report_header("Agents are great"))


class SendToAgentTest(unittest.TestCase):
    def test_finished_agents_and_blank_text_are_refused(self):
        session = AgentSession(id="a1", agent_run_id="r", profile="p", task="t")
        self.assertFalse(send_to_agent(session, "   "))
        session.state = AgentState.DONE
        self.assertFalse(send_to_agent(session, "hi"))


if __name__ == "__main__":
    unittest.main()
