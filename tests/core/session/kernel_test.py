"""SessionKernel.build_loop_session assembles a turn from shared state + ports."""

import tempfile
import unittest
from pathlib import Path
from typing import Callable, List, Optional

from kerkov.core.config_manager import ConfigManager
from kerkov.core.conversation_engine import ApprovalStrategy, OutputSink, QuietSink
from kerkov.core.credentials import get_credential_manager
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session import SessionKernel, build_session_state
from kerkov.core.session.continuation import Continuation
from kerkov.core.session.message_queue import MessageQueue
from kerkov.core.workflows.registry import CTF_WORKFLOW
from kerkov.models.basic_models import LLMResponse, Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.tools.base_tool import BaseTool


class _FakeProvider(BaseLLMProvider):
    def __init__(self) -> None:
        super().__init__(api_key="test", model="fake-model")

    async def complete(
        self,
        messages: List[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[BaseTool]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        return LLMResponse(content="", model="fake-model")

    def validate_connection(self) -> bool:
        return True

    def list_models(self) -> List[str]:
        return [self.model]

    async def get_max_context_tokens(self) -> Optional[int]:
        return 100_000

    async def get_max_output_tokens(self) -> Optional[int]:
        return 2048


class _NullApproval(ApprovalStrategy):
    async def approve(self, tool, params):  # type: ignore[override]
        raise NotImplementedError


def _kernel() -> SessionKernel:
    config = ConfigManager(
        GOOGLE_API_KEY="test",
        AGENT_TEMPERATURE=0.3,
        TOOL_OUTPUT_MAX_CHARS=4321,
    )
    state = build_session_state(config, get_credential_manager())
    state.provider_manager.set_provider(_FakeProvider())
    return SessionKernel(state)


class BuildLoopSessionTest(unittest.TestCase):

    def test_fills_provider_config_and_token_tracker_from_state(self):
        kernel = _kernel()
        output: OutputSink = QuietSink()
        session = kernel.build_loop_session(
            history=[],
            tools=[],
            approval=_NullApproval(),
            output=output,
        )
        self.assertIs(session.provider, kernel.state.provider_manager.provider)
        self.assertIs(session.token_tracker, kernel.state.token_tracker)
        self.assertIs(session.engagement_store, kernel.state.engagement_store)
        self.assertEqual(session.temperature, 0.3)
        self.assertEqual(session.tool_output_max_chars, 4321)
        self.assertEqual(session.max_iterations, 100)

    def test_turn_uses_the_live_reasoning_effort(self):
        kernel = _kernel()

        def effort():
            return kernel.build_loop_session(
                history=[], tools=[], approval=_NullApproval(), output=QuietSink()
            ).reasoning_effort

        self.assertIs(effort(), ReasoningEffort.MEDIUM)
        kernel.state.reasoning_effort_manager.set(ReasoningEffort.HIGH)
        self.assertIs(effort(), ReasoningEffort.HIGH)

    def test_passes_ports_and_defaults_through(self):
        kernel = _kernel()
        approval = _NullApproval()
        output = QuietSink()
        history: list = []
        session = kernel.build_loop_session(
            history=history,
            tools=[],
            approval=approval,
            output=output,
            interrupt_ends_turn=True,
        )
        self.assertIs(session.history, history)
        self.assertIs(session.approval, approval)
        self.assertIs(session.output, output)
        self.assertTrue(session.interrupt_ends_turn)
        # Defaults preserve the previous per-call behavior.
        self.assertEqual(session.transient_prompts, [])
        self.assertFalse(session.compaction_warning_shown)

    def _turn(self, continuation, **kwargs):
        kernel = _kernel()
        kernel.state.continuation_manager.set(continuation)
        return kernel.build_loop_session(
            history=[],
            tools=[],
            approval=_NullApproval(),
            output=QuietSink(),
            **kwargs,
        )

    def test_continuation_decides_whether_end_turn_is_offered(self):
        auto = self._turn(Continuation.AUTO)
        self.assertEqual([t.name for t in auto.tools], ["end_turn"])
        self.assertTrue(auto.check_completion)
        self.assertEqual(self._turn(Continuation.STEP).tools, [])

    def test_a_one_shot_never_waits_for_an_operator(self):
        turn = self._turn(Continuation.STEP, one_shot=True)
        self.assertIs(turn.continuation, Continuation.AUTO)

    def test_a_compliance_turn_keeps_its_tools_but_is_not_questioned(self):
        turn = self._turn(Continuation.AUTO, context_only=True)
        self.assertEqual([t.name for t in turn.tools], ["end_turn"])
        self.assertFalse(turn.check_completion)

    def test_queued_messages_wait_for_a_compliance_turn_to_end(self):
        queue = MessageQueue()
        turn = self._turn(Continuation.AUTO, message_queue=queue)
        self.assertIs(turn.message_queue, queue)
        workflow = self._turn(Continuation.AUTO, message_queue=queue, context_only=True)
        self.assertIsNone(workflow.message_queue)

    def test_an_active_engagement_workflow_rides_every_turn(self):
        kernel = _kernel()
        with tempfile.TemporaryDirectory() as tmp:
            store = EngagementStore(store_dir=Path(tmp))
            kernel.state.engagement_store = store
            store.start_engagement(
                mode="Red", model="m", verbosity="standard", approval_mode="normal"
            )

            def prompts() -> list:
                return kernel.build_loop_session(
                    history=[],
                    tools=[],
                    approval=_NullApproval(),
                    output=QuietSink(),
                    transient_prompts=["NUDGE"],
                ).transient_prompts

            self.assertEqual(prompts(), ["NUDGE"])
            store.update_workflow("ctf")
            # The objective comes first; per-call prompts follow it.
            self.assertEqual(prompts(), [CTF_WORKFLOW.overlay, "NUDGE"])
            store.update_workflow(None)
            self.assertEqual(prompts(), ["NUDGE"])

    def test_requires_an_initialized_provider(self):
        config = ConfigManager(GOOGLE_API_KEY="test")
        state = build_session_state(config, get_credential_manager())
        kernel = SessionKernel(state)
        with self.assertRaises(AssertionError):
            kernel.build_loop_session(
                history=[], tools=[], approval=_NullApproval(), output=QuietSink()
            )


if __name__ == "__main__":
    unittest.main()
