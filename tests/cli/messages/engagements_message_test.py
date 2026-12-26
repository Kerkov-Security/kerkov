"""Tests for `/engagements` and its opt-in agent sub-run listing."""

import asyncio
import json
import tempfile
import threading
import unittest
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.engagements_message import EngagementsMessage
from kerkov.cli.messages.resume_message import ResumeMessage
from kerkov.core.engagement.engagement_store import EngagementInfo, EngagementStore


def _run(coro):
    return asyncio.run(coro)


def _rendered(mock_console) -> str:
    """Everything printed, flattened — tables included."""
    parts = []
    for call in mock_console.print.call_args_list:
        if not call.args:
            continue
        value = call.args[0]
        if hasattr(value, "columns"):
            parts.append(str(value.title))
            for column in value.columns:
                parts.extend(str(cell) for cell in column.cells)
        else:
            parts.append(str(value))
    return "\n".join(parts)


class EngagementsMessageTest(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = EngagementStore(store_dir=Path(self._tmp.name))
        self.cli = SimpleNamespace(engagement_store=self.store, console=MagicMock())

    def tearDown(self):
        self._tmp.cleanup()

    def _start_conversation(self) -> str:
        return self.store.start_engagement(
            mode="audit", model="claude", verbosity="standard", approval_mode="normal"
        )

    def _start_agent_run(self, parent: str, task: str = "scan 10.0.0.5") -> str:
        return self.store.start_engagement(
            mode="agent",
            model="claude",
            verbosity="silent",
            approval_mode="auto",
            kind="agent",
            parent_engagement_id=parent,
            parent_call_id="call-1",
            agent_type="recon",
            task_instruction=task,
        )

    def test_saved_prompts_and_tasks_render_literally_in_lists_and_picker(self) -> None:
        prompt = "Explain [/code] and [red]text[/red]"
        conversation = self._start_conversation()
        self.store.update_summary(prompt)
        self._start_agent_run(conversation, task=prompt)
        output = StringIO()
        self.cli.console = Console(file=output, width=200, color_system=None)
        self.cli.input_manager = SimpleNamespace(get_line=AsyncMock(return_value="1"))
        self.cli.restore_engagement = AsyncMock(return_value=None)

        _run(EngagementsMessage().execute(self.cli))
        _run(EngagementsMessage(show_agents=True).execute(self.cli))
        _run(ResumeMessage().execute(self.cli))

        self.assertEqual(output.getvalue().count(prompt), 3)
        self.cli.restore_engagement.assert_awaited_once_with(
            conversation, clear_session_rules=True
        )

    def test_saved_metadata_renders_literally_in_lists_and_picker(self) -> None:
        self.store.start_engagement("purple", "chat[local]", "standard", "normal")
        self.store.start_engagement("purple", "chat[/old]", "standard", "normal")
        self.store.start_engagement(
            "agent",
            "chat",
            "standard",
            "normal",
            kind="agent",
            agent_type="profile[other]",
            parent_engagement_id="saved[team]",
        )
        output = StringIO()
        self.cli.console = Console(file=output, width=200, color_system=None)
        self.cli.input_manager = SimpleNamespace(get_line=AsyncMock(return_value=""))

        _run(EngagementsMessage().execute(self.cli))
        _run(EngagementsMessage(show_agents=True).execute(self.cli))
        _run(ResumeMessage().execute(self.cli))

        for value in ("chat[local]", "chat[/old]", "profile[other]", "saved[team]"):
            self.assertIn(value, output.getvalue())

    def test_list_and_picker_use_the_utc_day_of_the_update(self) -> None:
        ident = self._start_conversation()
        path = self.store.store_dir / f"{ident}.jsonl"
        header = json.loads(path.read_bytes())
        header["updated_at"] = "2026-05-01T19:30:00-05:00"
        original = (json.dumps(header) + "\n").encode()
        path.write_bytes(original)
        self.cli.input_manager = SimpleNamespace(get_line=AsyncMock(return_value=""))

        _run(EngagementsMessage().execute(self.cli))
        _run(ResumeMessage().execute(self.cli))

        self.assertEqual(_rendered(self.cli.console).count("2026-05-02 00:30:00"), 2)
        self.assertEqual(path.read_bytes(), original)

    def test_listing_and_picker_scan_off_the_event_loop(self) -> None:
        self._start_conversation()
        self.cli.input_manager = SimpleNamespace(get_line=AsyncMock(return_value=""))
        main_thread = threading.get_ident()
        reads: list[tuple[str, int]] = []

        class RecordingStore(EngagementStore):
            def list_engagements(
                self,
                limit: int | None,
                kind: str | None = None,
                *,
                query: str = "",
                offset: int = 0,
            ) -> list[EngagementInfo]:
                reads.append((kind or "all", threading.get_ident()))
                return super().list_engagements(limit, kind, query=query, offset=offset)

            def count_by_kind(self, kind: str) -> int:
                reads.append((f"count {kind}", threading.get_ident()))
                return super().count_by_kind(kind)

        self.cli.engagement_store = RecordingStore(self.store.store_dir)
        _run(EngagementsMessage().execute(self.cli))
        _run(EngagementsMessage(show_agents=True).execute(self.cli))
        _run(ResumeMessage().execute(self.cli))

        self.assertCountEqual(
            [kind for kind, _ in reads],
            ["conversation", "count agent", "agent", "conversation"],
        )
        self.assertTrue(all(thread != main_thread for _, thread in reads))
        self.cli.input_manager.get_line.assert_awaited_once()

    def test_conversations_view_hides_agent_runs(self):
        conversation = self._start_conversation()
        agent = self._start_agent_run(conversation)

        _run(EngagementsMessage().execute(self.cli))
        console = self.cli.console

        output = _rendered(console)
        self.assertIn(conversation, output)
        self.assertNotIn(agent, output)
        self.assertIn("1 agent sub-run(s) hidden", output)

    def test_agents_view_lists_sub_runs_with_parent_linkage(self):
        conversation = self._start_conversation()
        agent = self._start_agent_run(conversation)

        _run(EngagementsMessage(show_agents=True).execute(self.cli))
        console = self.cli.console

        output = _rendered(console)
        self.assertIn(agent, output)
        self.assertIn(conversation, output)
        self.assertIn("recon", output)
        self.assertIn("scan 10.0.0.5", output)

    def test_agents_view_says_so_when_there_are_none(self):
        self._start_conversation()

        _run(EngagementsMessage(show_agents=True).execute(self.cli))
        console = self.cli.console

        self.assertIn("No agent sub-runs", _rendered(console))

    def test_agent_runs_do_not_crowd_out_conversations(self):
        """The listing filters before the limit, not after."""
        conversation = self._start_conversation()
        for _ in range(15):
            self._start_agent_run(conversation)

        _run(EngagementsMessage().execute(self.cli))
        console = self.cli.console

        self.assertIn(conversation, _rendered(console))


class EngagementsParsingTest(unittest.TestCase):

    def test_bare_engagements_lists_conversations(self):
        message = InputParser.parse_for_message_type("/engagements")

        self.assertIsInstance(message, EngagementsMessage)
        self.assertFalse(message.show_agents)

    def test_agents_argument_opts_into_sub_runs(self):
        message = InputParser.parse_for_message_type("/engagements agents")

        self.assertTrue(message.show_agents)

    def test_an_unknown_argument_is_not_the_agents_view(self):
        message = InputParser.parse_for_message_type("/engagements nonsense")

        self.assertFalse(message.show_agents)


if __name__ == "__main__":
    unittest.main()
