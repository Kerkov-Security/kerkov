"""What metadata reaches history beside an output that already states it."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, List, Optional
from unittest.mock import AsyncMock, MagicMock

import httpx

from kerkov.agents.agent_session import AgentSession
from kerkov.agents.agent_wait_tool import AgentWaitTool
from kerkov.agents.models import AgentRunReport
from kerkov.agents.report_format import build_report_result
from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.tool_output import (
    TOOL_OUTPUT_MARKER,
    TOOL_OUTPUT_MAX_CHARS,
    formatted_tool_name,
    split_tool_output,
)
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.tools.base_tool import BaseTool, ToolResult
from kerkov.tools.http_tool import HTTPTool
from kerkov.tools.mcp.mcp_tool import McpTool


class _RecordingSink(QuietSink):
    def __init__(self) -> None:
        super().__init__()
        self.results: List[ToolResult] = []

    def tool_succeeded(self, tool_name: str, result: ToolResult) -> None:
        self.results.append(result)

    def tool_failed(self, tool_name: str, result: ToolResult) -> None:
        self.results.append(result)


def _http_result(body: Any, status: int = 200) -> ToolResult:
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    response = httpx.Response(
        status,
        text=text,
        headers={"content-type": "application/json", "x-build": "7"},
        request=httpx.Request("GET", "http://192.0.2.1/api"),
    )
    return HTTPTool()._process_response(response, "http://192.0.2.1/api")


def _report_result(findings: str, *, stopped: bool = False) -> ToolResult:
    session = AgentSession(id="a1", agent_run_id="r1", profile="recon", task="sweep")
    session.name = "sweeper"
    session.model, session.provider = "small-model", "codex"
    session.routing_tier, session.routing_reason = "small", "bounded task"
    session.cancel_requested = stopped
    waiting = AgentSession(id="a2", agent_run_id="r2", profile="recon", task="other")
    report = AgentRunReport(
        status="partial" if stopped else "completed",
        findings=findings,
        next_steps="fingerprint it",
        agent_type="recon",
        agent_run_id="r1",
        engagement_id="eng-a1",
        tokens_used=12_345,
    )
    return build_report_result(
        [(session, report)], still_running=[waiting], unknown=["a9"]
    )


def _mcp_tool(server: str, original: str, name: Optional[str] = None) -> McpTool:
    return McpTool(
        name=name or f"mcp__{server}__{original}",
        server_key=server,
        original_name=original,
        description="d",
        input_schema={"type": "object"},
        caller=AsyncMock(),
        timeout_seconds=5,
    )


class HistoryMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.store = EngagementStore(store_dir=Path(directory.name))
        self.id = self.store.start_engagement("purple", "test", "standard", "normal")
        self.kb = EngagementKnowledgeBase(self.id, Path(directory.name))
        self.addCleanup(self.kb.close)
        self.sink = _RecordingSink()

    def _record(self, tool: BaseTool, result: ToolResult, kb: Any = "real") -> Message:
        """Run one call through the loop and return the message it saved."""
        tool.execute = AsyncMock(return_value=result)  # type: ignore[method-assign]
        call = ToolCall(tool_name=tool.name, parameters={}, call_id="c1")
        provider = MagicMock()
        provider.complete = AsyncMock(
            side_effect=[
                LLMResponse(content="", model="t", tool_calls=[call]),
                LLMResponse(content="done", model="t"),
            ]
        )
        provider.get_max_output_tokens = AsyncMock(return_value=2048)
        provider.caches_prompt_prefix = False
        session = LoopSession(
            provider=provider,
            history=[Message(role="user", content="go")],
            tools=[tool],
            approval=WhitelistAutoApproval(),
            output=self.sink,
            max_iterations=5,
            knowledge_base=self.kb if kb == "real" else kb,
            kb_clip_threshold_bytes=8000,
        )
        asyncio.run(ConversationEngine().run_loop(session))
        [message] = [m for m in session.history if m.role == "tool"]
        return message

    def _broken_kb(self) -> MagicMock:
        kb = MagicMock(root_engagement_id="root")
        kb.add_artifact = AsyncMock(side_effect=RuntimeError("disk full"))
        return kb

    def test_an_http_json_body_is_saved_once_and_shown_whole(self):
        result = _http_result({"service": "café", "ports": [22, 443]})

        message = self._record(HTTPTool(), result)
        header, body = split_tool_output(message.content)

        self.assertEqual(body, result.output)
        self.assertNotIn("café", header)
        for fact in ("'status': 200", "'x-build': '7'", "http://192.0.2.1/api"):
            self.assertIn(fact, header)
        [shown] = self.sink.results
        self.assertIs(shown, result)
        self.assertEqual(shown.metadata["parsed"]["ports"], [22, 443])

    def test_a_failed_http_call_keeps_its_status_and_error(self):
        message = self._record(HTTPTool(), _http_result({"why": "no"}, status=403))

        self.assertIn("Status: Failed", message.content)
        self.assertIn("Error: HTTP 403: Forbidden", message.content)
        self.assertEqual(message.content.count("why"), 1)

    def test_the_dropped_copy_can_be_recalled(self):
        result = _http_result({"rows": [f"row {n}" for n in range(2_000)]})

        message = self._record(HTTPTool(), result)
        artifact = asyncio.run(self.kb.get_artifact(message.artifact_ref))

        self.assertIn(f"artifact#{message.artifact_ref}", message.content)
        self.assertEqual(json.loads(artifact.body), json.loads(result.output))

    def test_nothing_is_dropped_when_the_output_was_not_stored(self):
        result = _http_result({"service": "nginx"})
        for kb in (None, self._broken_kb()):
            with self.subTest(kb=kb):
                message = self._record(HTTPTool(), result, kb=kb)
                self.assertIn("'parsed': {'service': 'nginx'}", message.content)

    def test_only_agent_text_leaves_the_report_metadata(self):
        result = _report_result("port 80 is open")

        message = self._record(AgentWaitTool(MagicMock()), result)
        header, body = split_tool_output(message.content)

        self.assertEqual(message.content.count("port 80 is open"), 1)
        self.assertEqual(message.content.count("fingerprint it"), 1)
        self.assertIn("port 80 is open", body)
        for fact in (
            "'status': 'completed'",
            "'engagement_id': 'eng-a1'",
            "'tokens_used': 12345",
            "'routing_tier': 'small'",
            "'agent_names': ['sweeper']",
            "'still_running': ['a2']",
            "'unknown': ['a9']",
        ):
            self.assertIn(fact, header)
        self.assertEqual(
            self.sink.results[0].metadata["reports"][0]["findings"], "port 80 is open"
        )

    def test_a_stopped_agent_still_reads_as_stopped(self):
        message = self._record(
            AgentWaitTool(MagicMock()), _report_result("half done", stopped=True)
        )

        self.assertIn("Run stopped by the operator.", message.content)
        self.assertIn("'status': 'partial'", message.content)

    def test_long_findings_are_never_lost(self):
        findings = "\n".join(f"192.0.2.{n % 250}: port {n} open" for n in range(400))
        self.assertGreater(len(findings), TOOL_OUTPUT_MAX_CHARS)
        result = _report_result(findings)

        stored = self._record(AgentWaitTool(MagicMock()), result)
        artifact = asyncio.run(self.kb.get_artifact(stored.artifact_ref))
        self.assertIn(findings, artifact.body)
        for kb in (None, self._broken_kb()):
            with self.subTest(kb=kb):
                message = self._record(AgentWaitTool(MagicMock()), result, kb=kb)
                self.assertIn(findings, message.content)

    def test_compaction_keeps_a_report_but_evicts_a_scan_of_the_same_size(self):
        findings = "\n".join(f"192.0.2.{n}: ssh open" for n in range(200))
        report = self._record(AgentWaitTool(MagicMock()), _report_result(findings))
        scan = self._record(HTTPTool(), _http_result({"text": findings}))

        [kept, evicted], _ = ContextCompactor(
            TokenTracker(),
            max_context_tokens=100_000,
            threshold_pct=0.8,
            summary_reserve_tokens=2_000,
        ).evict_tool_results([report, scan])

        self.assertIn(findings, kept.content)
        self.assertNotIn("192.0.2.150", evicted.content)
        self.assertIn(f"artifact#{scan.artifact_ref}", evicted.content)
        self.assertIn("'status': 200", evicted.content)

    def test_mcp_labels_go_only_when_the_tool_name_spells_them_out(self):
        metadata = {"mcp_server": "srv", "mcp_tool": "scan", "files": ["/w/a.png"]}
        cases = {
            "readable": (_mcp_tool("srv", "scan"), False),
            "sanitized": (_mcp_tool("srv", "scan.v2", "mcp__srv__scan_v2_1a2b"), True),
            "ambiguous": (_mcp_tool("srv", "a__b"), True),
        }
        for name, (tool, labelled) in cases.items():
            with self.subTest(name):
                result = ToolResult(success=True, output="ok", metadata=metadata)
                content = self._record(tool, result).content
                self.assertEqual("mcp_server" in content, labelled)
                self.assertIn("/w/a.png", content)
                self.assertIn(tool.name, content)

    def test_a_large_mcp_failure_does_not_return_through_metadata(self):
        body = "\n".join(f"trace line {n}" for n in range(2_000))
        result = ToolResult(
            success=False,
            output=body,
            error=body,
            metadata={"mcp_server": "srv", "mcp_tool": "scan"},
        )

        message = self._record(_mcp_tool("srv", "scan"), result)

        self.assertLess(len(message.content), TOOL_OUTPUT_MAX_CHARS)
        self.assertIn("Error: trace line 0…", message.content)

    def test_a_result_that_is_only_metadata_keeps_it(self):
        result = ToolResult(
            success=True, output="", metadata={"parsed": {"a": 1}, "status": 204}
        )

        message = self._record(HTTPTool(), result)

        self.assertIn("'parsed': {'a': 1}", message.content)
        self.assertTrue(message.content.endswith(TOOL_OUTPUT_MARKER))


class ResumeTest(unittest.TestCase):
    def test_results_saved_with_the_old_metadata_load_unchanged(self):
        old = (
            "Tool 'http' execution result:\nStatus: Success\n"
            "Metadata: {'status': 200, 'parsed': {'a': 1}}\nOutput:\n{\"a\": 1}"
        )
        with tempfile.TemporaryDirectory() as directory:
            store = EngagementStore(store_dir=Path(directory))
            ident = store.start_engagement("purple", "test", "standard", "normal")
            store.append_message(Message(role="user", content="go"))
            store.append_message(Message(role="tool", content=old, call_id="c1"))
            before = (Path(directory) / f"{ident}.jsonl").read_bytes()

            loaded = EngagementStore(store_dir=Path(directory)).load_engagement(ident)

            self.assertEqual(loaded.messages[-1].content, old)
            self.assertEqual((Path(directory) / f"{ident}.jsonl").read_bytes(), before)
        self.assertEqual(formatted_tool_name(old), "http")
        self.assertIsNone(formatted_tool_name("Tool output pasted by the operator"))


if __name__ == "__main__":
    unittest.main()
