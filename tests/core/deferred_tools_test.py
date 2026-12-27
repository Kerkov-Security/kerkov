"""How the shared loop shows, refuses and reveals deferred tools."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.conversation_engine import (
    ApprovalStrategy,
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.load_tools_tool import LoadToolsTool


class _Params(ToolParams):
    path: str


class _FakeTool(BaseTool):
    def __init__(self, name: str) -> None:
        super().__init__(name, f"{name} description")
        self.runs: List[str] = []

    def get_params_class(self):
        return _Params

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams) -> Optional[str]:
        return None

    async def run(self, toolParams) -> ToolResult:
        self.runs.append(toolParams.path)
        return ToolResult(success=True, output=f"{self.name}: {toolParams.path}")


class _Recording(ApprovalStrategy):
    """Approve everything except the named tools, and note what was asked."""

    def __init__(self, *denied: str) -> None:
        self.denied = denied
        self.asked: List[str] = []

    async def approve(self, tool, params) -> ToolApprovalResult:
        self.asked.append(tool.name)
        return ToolApprovalResult(approved=tool.name not in self.denied)


def _call(name: str, **params) -> LLMResponse:
    return LLMResponse(
        content="",
        model="test",
        tool_calls=[ToolCall(tool_name=name, parameters=params, call_id=f"c-{name}")],
    )


def _create_mock_provider(replies) -> MagicMock:
    provider = MagicMock()
    provider.name, provider.model = "test", "test"
    provider.offered = []

    async def complete(messages, tools=None, **_):
        provider.offered.append([tool.name for tool in tools or []])
        return replies.pop(0)

    provider.complete = AsyncMock(side_effect=complete)
    provider.get_max_output_tokens = AsyncMock(return_value=2048)
    provider.caches_prompt_prefix = False
    return provider


class DeferredToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = EngagementStore(store_dir=Path(directory.name))
        self.store.start_engagement("purple", "test", "standard", "normal")
        self.sast = _FakeTool("sast_scan")
        self.tools: List[BaseTool] = [_FakeTool("exec"), self.sast]
        self.tools.append(LoadToolsTool(lambda: self.tools, lambda: self.store))
        self.history: List[Message] = [Message(role="user", content="scan it")]

    def _turn(self, *replies, approval=None, tools=None, store="own") -> MagicMock:
        provider = _create_mock_provider(
            [*replies, LLMResponse(content="done", model="test")]
        )
        session = LoopSession(
            provider=provider,
            history=self.history,
            tools=self.tools if tools is None else tools,
            approval=approval or WhitelistAutoApproval(),
            output=QuietSink(),
            max_iterations=10,
            engagement_store=self.store if store == "own" else store,
        )
        asyncio.run(ConversationEngine().run_loop(session))
        return provider

    def _tool_messages(self) -> List[str]:
        return [m.content for m in self.history if m.role == "tool"]

    def test_a_loaded_tool_is_offered_from_the_next_call_and_on_later_turns(self):
        first = self._turn(
            _call("load_tools", names=["sast_scan"]), _call("sast_scan", path="/srv")
        )
        second = self._turn(_call("sast_scan", path="/opt"))

        core = ["exec", "load_tools"]
        self.assertEqual(
            first.offered, [core, core + ["sast_scan"], core + ["sast_scan"]]
        )
        self.assertEqual(second.offered[0], core + ["sast_scan"])
        self.assertEqual(self.sast.runs, ["/srv", "/opt"])

    def test_a_hidden_tool_is_refused_before_approval_and_never_runs(self):
        approval = _Recording()

        self._turn(_call("sast_scan", path="/srv"), approval=approval)

        [refusal] = self._tool_messages()
        self.assertIn('load_tools with names=["sast_scan"]', refusal)
        self.assertEqual(self.sast.runs, [])
        self.assertEqual(approval.asked, [])
        self.assertEqual(self.store.loaded_tools, ())

    def test_an_invented_name_gets_no_loading_advice(self):
        self._turn(_call("root_shell", path="/"))

        [refusal] = self._tool_messages()
        self.assertIn("Tool 'root_shell' not found", refusal)
        self.assertNotIn("load_tools", refusal)

    def test_loading_does_not_approve_the_tool_it_reveals(self):
        approval = _Recording("sast_scan")

        self._turn(
            _call("load_tools", names=["supply_chain"]),
            _call("sast_scan", path="/srv"),
            approval=approval,
        )

        self.assertEqual(approval.asked, ["load_tools", "sast_scan"])
        self.assertEqual(self.sast.runs, [])

    def test_a_denied_load_leaves_the_tool_hidden(self):
        provider = self._turn(
            _call("load_tools", names=["sast_scan"]),
            approval=_Recording("load_tools"),
        )

        self.assertNotIn("sast_scan", provider.offered[-1])
        self.assertEqual(self.store.loaded_tools, ())

    def test_a_new_engagement_starts_without_the_previous_ones_tools(self):
        self._turn(_call("load_tools", names=["sast_scan"]))
        self.store.start_engagement("purple", "test", "standard", "normal")
        self.history = [Message(role="user", content="hello")]

        self.assertEqual(self._turn().offered, [["exec", "load_tools"]])

    def test_an_agents_pool_is_shown_whole_whatever_the_master_loaded(self):
        agent_store = EngagementStore(store_dir=self.store.store_dir)
        agent_store.start_engagement(
            "agent", "test", "standard", "normal", kind="agent"
        )

        provider = self._turn(
            _call("sast_scan", path="/srv"), tools=[self.sast], store=agent_store
        )

        self.assertEqual(provider.offered[0], ["sast_scan"])
        self.assertEqual(self.sast.runs, ["/srv"])
        self.assertEqual(self.store.loaded_tools, ())

    def test_without_a_store_grouped_tools_stay_hidden(self):
        provider = self._turn(_call("load_tools", names=["sast_scan"]), store=None)

        self.assertEqual(provider.offered[0], ["exec", "load_tools"])


class LoadedToolsPersistenceTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.store = EngagementStore(store_dir=self.dir)
        self.id = self.store.start_engagement("purple", "test", "standard", "normal")
        self.path = self.dir / f"{self.id}.jsonl"

    def _resumed(self) -> EngagementStore:
        store = EngagementStore(store_dir=self.dir)
        self.assertIsNotNone(store.load_engagement(self.id))
        return store

    def test_a_resume_restores_the_names_in_load_order(self):
        self.store.update_loaded_tools(["supply_chain"])
        self.store.update_loaded_tools(["supply_chain", "compliance"])

        self.assertEqual(self._resumed().loaded_tools, ("supply_chain", "compliance"))

    def test_compaction_keeps_them(self):
        self.store.update_loaded_tools(["proxy"])
        self.store.override_engagement_messages([Message(role="user", content="s")])

        self.assertEqual(self._resumed().loaded_tools, ("proxy",))

    def test_transcripts_from_before_deferral_load_with_nothing_loaded(self):
        text = self.path.read_text(encoding="utf-8")
        self.assertIn('"loaded_tools": []', text)
        self.path.write_text(text.replace(', "loaded_tools": []', ""), "utf-8")

        self.assertEqual(self._resumed().loaded_tools, ())

    def test_damaged_names_are_dropped_instead_of_blocking_the_resume(self):
        self.store._append_metadata_update(loaded_tools=["browser", 7, None])
        self.assertEqual(self._resumed().loaded_tools, ("browser",))
        self.store._append_metadata_update(loaded_tools="everything")
        self.assertEqual(self._resumed().loaded_tools, ())

    def test_detaching_forgets_them(self):
        self.store.update_loaded_tools(["proxy"])
        self.store.detach()

        self.assertEqual(self.store.loaded_tools, ())
        with self.assertRaises(ValueError):
            self.store.update_loaded_tools(["proxy"])

    def test_a_failed_write_changes_nothing(self):
        self.path.unlink()
        self.path.mkdir()

        with self.assertRaises(OSError):
            self.store.update_loaded_tools(["proxy"])
        self.assertEqual(self.store.loaded_tools, ())


if __name__ == "__main__":
    unittest.main()
