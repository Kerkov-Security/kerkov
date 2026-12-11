"""Tool arguments, model text and provider payloads stay out of the session log."""

import asyncio
import logging
import unittest
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from kerkov.agents.agent_session import AgentEventSink, AgentSession
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
    describe_response,
)
from kerkov.core.process.session_registry import ProcessSession, SessionRegistry
from kerkov.core.process.supervisor import ProcessSupervisor
from kerkov.models.basic_models import LLMResponse, TokenUsage, ToolCall
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

SECRET = "sshpass-secret-7f3a"


class _CommandParams(ToolParams):
    command: str
    retries: int = 0


class _CommandTool(BaseTool):
    def __init__(self) -> None:
        super().__init__("exec", "run a command")

    def get_params_class(self):
        return _CommandParams

    async def run(self, toolParams: _CommandParams) -> ToolResult:
        return ToolResult(success=True, output="ok")

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams) -> Optional[str]:
        return None


def _create_mock_provider(responses: List[LLMResponse]) -> MagicMock:
    provider = MagicMock()
    provider.complete = AsyncMock(side_effect=responses)
    provider.get_max_output_tokens = AsyncMock(return_value=2048)
    provider.get_max_context_tokens = AsyncMock(return_value=100_000)
    provider.caches_prompt_prefix = False
    return provider


def _tool_response(parameters: dict) -> LLMResponse:
    return LLMResponse(
        content="",
        model="test-model",
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        tool_calls=[ToolCall(tool_name="exec", parameters=parameters, call_id="c1")],
        raw_response={"headers": {"Authorization": f"Bearer {SECRET}"}},
    )


def _run_loop(responses: List[LLMResponse], sink: QuietSink) -> List[str]:
    session = LoopSession(
        provider=_create_mock_provider(responses),
        history=[],
        tools=[_CommandTool()],
        approval=WhitelistAutoApproval(),
        output=sink,
        max_iterations=5,
        transient_prompts=[],
    )
    with unittest.TestCase().assertLogs(level=logging.INFO) as captured:
        asyncio.run(ConversationEngine().run_loop(session))
    return captured.output


class LoopLoggingTest(unittest.TestCase):
    def test_tool_arguments_model_text_and_raw_payload_never_reach_the_log(self):
        sink = QuietSink()
        output = _run_loop(
            [
                _tool_response({"command": f"sshpass -p {SECRET} ssh root@host"}),
                LLMResponse(content=f"root password: {SECRET}", model="test-model"),
            ],
            sink,
        )

        logged = "\n".join(output)
        self.assertNotIn(SECRET, logged)
        self.assertIn("exec#c1", logged)
        self.assertIn("model=test-model", logged)
        self.assertIn("['command']", logged)
        self.assertTrue(any(SECRET in line for line in sink.buffer))

    def test_rejected_argument_value_is_not_logged(self):
        output = _run_loop(
            [
                _tool_response({"command": "id", "retries": SECRET}),
                LLMResponse(content="done", model="test-model"),
            ],
            QuietSink(),
        )

        logged = "\n".join(output)
        self.assertNotIn(SECRET, logged)
        self.assertIn("Parameter validation failed for: ['retries']", logged)


class DescribeResponseTest(unittest.TestCase):
    def test_summarizes_shape_without_content(self):
        response = _tool_response({"command": SECRET})
        response.content = f"the password is {SECRET}"

        line = describe_response(response)

        self.assertNotIn(SECRET, line)
        self.assertIn("tool_calls=[exec#c1]", line)
        self.assertIn("tokens(prompt/completion/total)=10/5/15", line)
        self.assertIn(f"content_chars={len(response.content)}", line)

    def test_unknown_usage_is_not_reported_as_zero(self):
        line = describe_response(LLMResponse(content="hi", model="m"))

        self.assertIn("tool_calls=[]", line)
        self.assertIn("=unknown", line)


class AgentSinkLoggingTest(unittest.TestCase):
    def test_agent_view_keeps_arguments_but_log_records_tool_name(self):
        session = AgentSession(
            id="a1", agent_run_id="run-a1", profile="analysis", task="ping"
        )
        sink = AgentEventSink(session)
        sink._logger = MagicMock()

        sink.tool_start("exec", {"command": f"curl -H 'X-Token: {SECRET}'"})

        self.assertIn(SECRET, sink.buffer[-1])
        sink._logger.info.assert_called_once_with("→ exec")


class ProcessLoggingTest(unittest.TestCase):
    def test_session_registry_does_not_log_the_command(self):
        registry = SessionRegistry()
        session = MagicMock(spec=ProcessSession)
        session.id = "s1"
        session.pid = 42
        session.command = f"sshpass -p {SECRET} ssh host"
        registry._start_sweeper = MagicMock()

        with self.assertLogs(level=logging.INFO) as captured:
            registry.add_session(session)

        self.assertNotIn(SECRET, "\n".join(captured.output))

    def test_supervisor_spawn_does_not_log_the_command(self):
        adapter = MagicMock()
        adapter.pid = 42
        supervisor = ProcessSupervisor()

        async def spawn():
            with patch("kerkov.core.process.supervisor.ChildAdapter") as child:
                child.create = AsyncMock(return_value=adapter)
                await supervisor.spawn(
                    command=f"sshpass -p {SECRET} ssh host",
                    mode="child",
                    run_id="r1",
                )

        with self.assertLogs(level=logging.INFO) as captured:
            asyncio.run(spawn())

        self.assertNotIn(SECRET, "\n".join(captured.output))

    def test_pty_fallback_warning_does_not_log_the_command(self):
        adapter = MagicMock()
        adapter.pid = 42
        supervisor = ProcessSupervisor()
        command = f"sshpass -p {SECRET} ssh host"

        async def spawn():
            with (
                patch("kerkov.core.process.supervisor.PtyAdapter") as pty,
                patch("kerkov.core.process.supervisor.ChildAdapter") as child,
            ):
                pty.create = AsyncMock(side_effect=OSError(f"cannot spawn {command}"))
                child.create = AsyncMock(return_value=adapter)
                await supervisor.spawn(command=command, mode="pty", run_id="r1")

        with self.assertLogs(level=logging.INFO) as captured:
            asyncio.run(spawn())

        logged = "\n".join(captured.output)
        self.assertIn("PTY spawn failed", logged)
        self.assertNotIn(SECRET, logged)


if __name__ == "__main__":
    unittest.main()
