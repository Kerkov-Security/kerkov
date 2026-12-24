"""The session kernel: business logic shared by every front end.

Right now it owns one thing — assembling a turn's `LoopSession` from the shared
`SessionState` plus the front end's ports (output, approval, interrupt) and
runtime state (history, tools, KB, ledger, compactor). Both the CLI and the web
console built this ~20-field object identically; the kernel builds it once.
Later stages add lifecycle intents (clear, switch_mode, restore, ...) here.
"""

from __future__ import annotations

from typing import Callable, List, Optional, Sequence

from kerkov.context.context_compactor import ContextCompactor
from kerkov.core.cancellable_task import InterruptHandle
from kerkov.core.conversation_engine import ApprovalStrategy, LoopSession, OutputSink
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.session.continuation import Continuation
from kerkov.core.session.state import SessionState
from kerkov.core.workflows.registry import engagement_workflow_prompts
from kerkov.models.basic_models import Message
from kerkov.tools.base_tool import BaseTool
from kerkov.tools.end_turn_tool import EndTurnTool

MAX_TURN_ITERATIONS = 100


class SessionKernel:
    """Turns front-end requests into engine work against a `SessionState`."""

    def __init__(self, state: SessionState) -> None:
        self.state = state

    def build_loop_session(
        self,
        *,
        history: List[Message],
        tools: List[BaseTool],
        approval: ApprovalStrategy,
        output: OutputSink,
        interrupt: Optional[InterruptHandle] = None,
        knowledge_base: Optional[EngagementKnowledgeBase] = None,
        ledger: Optional[FindingsLedger] = None,
        compactor: Optional[ContextCompactor] = None,
        interrupt_ends_turn: bool = False,
        transient_prompts: Sequence[str] = (),
        one_shot: bool = False,
        awaiting_agents: Optional[Callable[[], bool]] = None,
        compaction_warning_shown: bool = False,
        context_only: bool = False,
    ) -> LoopSession:
        """Assemble a turn's `LoopSession`, filling config/provider from state.

        The engagement's active workflow (e.g. CTF) prepends its objective
        overlay to `transient_prompts`, so every main turn carries it. A
        `one_shot` turn has no later turn to stop for, so it always continues.
        """
        state = self.state
        config = state.config
        provider = state.provider_manager.provider
        # Callers guard that a provider is initialized before starting a turn.
        assert provider is not None, "no provider initialized for this turn"
        continuation = (
            Continuation.AUTO if one_shot else state.continuation_manager.current
        )
        if continuation is Continuation.AUTO:
            tools = [*tools, EndTurnTool()]
        return LoopSession(
            provider=provider,
            history=history,
            tools=tools,
            approval=approval,
            output=output,
            max_iterations=MAX_TURN_ITERATIONS,
            temperature=config.agent_temperature,
            reasoning_effort=state.reasoning_effort_manager.current,
            max_response_tokens=config.max_response_tokens,
            engagement_store=state.engagement_store,
            knowledge_base=knowledge_base,
            ledger=ledger,
            kb_clip_threshold_bytes=config.kb_clip_threshold_bytes,
            tool_output_max_chars=config.tool_output_max_chars,
            tool_output_head_chars=config.tool_output_head_chars,
            tool_output_tail_chars=config.tool_output_tail_chars,
            compactor=compactor,
            token_tracker=state.token_tracker,
            interrupt=interrupt,
            interrupt_ends_turn=interrupt_ends_turn,
            transient_prompts=[
                *engagement_workflow_prompts(state.engagement_store.workflow),
                *transient_prompts,
            ],
            continuation=continuation,
            check_completion=not context_only,
            awaiting_agents=awaiting_agents,
            compaction_warning_shown=compaction_warning_shown,
            context_only=context_only,
        )
