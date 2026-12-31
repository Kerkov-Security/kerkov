"""AgentRunner — runs ONE agent's isolated conversation loop.

Builds a fresh history (profile system prompt + task instruction), a
`LoopSession` wired to a `QuietSink` and an approval strategy (whitelist
auto-approval unless the caller supplies one that can escalate), and
hands it to the shared `ConversationEngine`. The `terminate_after_tool`
hook captures the structured report when the agent calls `report` and
stops the loop.

The runner owns its own `EngagementStore` so the agent's transcript is
persisted to a separate JSONL file linked to the parent's engagement.

When the supervisor hands it an `AgentSession`, the runner writes through to
it: the session's sink narrates the run, the session's list is the live
history an attached view renders, and the agent's engagement id lands there as
soon as the transcript exists.
"""

import asyncio
import time
import uuid
from pathlib import Path
from typing import List, Optional

from kerkov.agents.agent_session import AgentSession
from kerkov.agents.models import AgentProfile, AgentRunReport, ReportStatus
from kerkov.agents.report_tool import REPORT_TOOL_NAME, ReportTool
from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.conversation_engine import (
    OUTPUT_LIMIT_NOTICE,
    ApprovalStrategy,
    ConversationEngine,
    LoopSession,
    OutputSink,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.credentials import refuse_credential_prompts
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.mcp import elicitation as mcp_elicitation
from kerkov.core.run_workspace import (
    RunWorkspaceManager,
    ensure_workspace_dirs,
    reset_current_workspace,
    set_current_workspace,
)
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    describe_provider_failure,
    provider_name,
)
from kerkov.tools.base_tool import BaseTool, ToolResult

logger = get_logger("AgentRunner")

MISSING_REPORT_PROMPT = (
    "[Automatic reminder from Kerkov] You stopped without calling `report`. If the "
    "task is not finished and your tools can take the next step, take it now. "
    "Otherwise call `report` with the status, everything you found and any next "
    "steps: text outside `report` is not a finished result."
)

__all__ = ["AgentRunner", "AgentRunReport", "ReportStatus"]


def _truncate(text: str, limit: int = 80) -> str:
    text = text.replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _closing_text(history: List[Message]) -> str:
    """Everything the agent wrote after its last tool result, oldest first.

    The reply to the reminder may only say "done", so keep what came before it.
    """
    closing: List[str] = []
    for message in reversed(history):
        if message.role == "tool":
            break
        if message.role == "assistant" and message.content:
            closing.append(message.content)
    return "\n\n".join(reversed(closing))


class AgentRunner:
    """One isolated agent conversation, fronted by `ConversationEngine`."""

    def __init__(
        self,
        profile: AgentProfile,
        instruction: str,
        provider: BaseLLMProvider,
        tools: List[BaseTool],
        *,
        success_criteria: str = "",
        engagement_store: Optional[EngagementStore] = None,
        knowledge_base: Optional[EngagementKnowledgeBase] = None,
        parent_engagement_id: Optional[str] = None,
        parent_call_id: Optional[str] = None,
        agent_run_id: Optional[str] = None,
        depth: int = 1,
        max_iterations: Optional[int] = None,
        max_response_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
        engine: Optional[ConversationEngine] = None,
        session: Optional[AgentSession] = None,
        run_workspace: Optional[Path] = None,
        approval: Optional[ApprovalStrategy] = None,
    ):
        self.profile = profile
        self.instruction = instruction
        self.success_criteria = success_criteria
        self.provider = provider
        self.tools = tools
        self.engagement_store = engagement_store
        # The master's store, shared — not a private one keyed by this agent's
        # own engagement id, which the master could never read back.
        self.knowledge_base = knowledge_base
        # The injected ledger contains plaintext secrets. Check effective grants
        # after task narrowing and parent intersection, even with a shared KB.
        self._findings_ledger = (
            FindingsLedger(knowledge_base)
            if knowledge_base is not None and any(t.name == "ledger" for t in tools)
            else None
        )
        self.parent_engagement_id = parent_engagement_id
        self.parent_call_id = parent_call_id
        self.agent_run_id = agent_run_id or uuid.uuid4().hex[:12]
        self.depth = depth
        self.max_iterations = max_iterations
        self.max_response_tokens = max_response_tokens
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self.engine = engine or ConversationEngine()
        self.session = session
        # The agent's own context accounting. Shared with the session so the
        # `/agents` table and the supervisor's session total read the live
        # numbers rather than waiting for the run to report.
        self.token_tracker = TokenTracker()
        if session is not None:
            session.token_tracker = self.token_tracker

        self._loop_session: Optional[LoopSession] = None
        # Injected by the supervisor: the engagement *tree's* shared workspace,
        # not one derived from this agent's own id (which nothing else can see).
        self.run_workspace = run_workspace
        # Whitelist auto-approval unless the caller supplied something that can
        # escalate — an agent with nobody watching has no one to ask.
        self.approval = approval or WhitelistAutoApproval()
        self.output: OutputSink = (
            session.events if session is not None else QuietSink(agent_logger=logger)
        )
        self._provider_name = provider_name(self.provider)
        if session is not None:
            if session.provider is None:
                session.provider = self._provider_name
            if session.model is None and isinstance(self.provider.model, str):
                session.model = self.provider.model
            session.reasoning_effort = reasoning_effort

    async def run(self) -> AgentRunReport:
        """Run the agent loop to completion, return a structured report."""
        started = time.monotonic()
        status = "failed"
        report = None
        try:
            report = await self._run()
            status = (
                "cancelled"
                if self._was_stopped()
                or (self.session is not None and self.session.cancel_requested)
                else report.status
            )
            return report
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            if self.engagement_store is not None:
                self.engagement_store.record_run_outcome(
                    status=status,
                    elapsed_seconds=time.monotonic() - started,
                    iterations=(
                        self._loop_session.iterations
                        if self._loop_session is not None
                        else 0
                    ),
                    report_status=report.status if report is not None else None,
                    failure_reason=(
                        self._loop_session.failure_reason
                        if self._loop_session is not None
                        else None
                    ),
                )

    async def _run(self) -> AgentRunReport:
        # Agents run unattended: a request for input, from an MCP server or for a
        # missing search key, is refused rather than shown to an operator who may
        # be in the middle of something else.
        mcp_elicitation.unanswerable()
        refuse_credential_prompts()
        history = self._build_initial_history()
        tools = list(self.tools) + [ReportTool()]
        provider_name = (
            self.session.provider if self.session is not None else self._provider_name
        )
        routing_tier = self.session.routing_tier if self.session is not None else None
        routing_reason = (
            self.session.routing_reason if self.session is not None else None
        )
        selection = self.session.model_label() if self.session is not None else ""
        self.output.info(
            f"Model: {selection or f'{provider_name} / {self.provider.model}'}"
        )
        if routing_reason:
            self.output.info(f"Routing: {routing_reason}")

        engagement_id: Optional[str] = None
        if self.engagement_store is not None:
            engagement_id = self.engagement_store.start_engagement(
                mode="agent",
                model=self.provider.model,
                verbosity="quiet",
                approval_mode="auto",
                kind="agent",
                parent_engagement_id=self.parent_engagement_id,
                parent_call_id=self.parent_call_id,
                agent_type=self.profile.name,
                task_instruction=_truncate(self.instruction, limit=200),
                provider=provider_name,
                routing_tier=routing_tier,
                routing_reason=routing_reason,
            )
            for msg in history:
                self.engagement_store.append_message(msg)
            if self.session is not None:
                self.session.engagement_id = engagement_id

        workspace_path = self.run_workspace
        if workspace_path is None and engagement_id is not None:
            workspace_root = get_config().workspace_dir
            workspace_path = RunWorkspaceManager(workspace_root).path_for_engagement(
                engagement_id
            )
            logger.warning(
                f"No shared run workspace was supplied for agent {engagement_id}; "
                f"falling back to a private one at {workspace_path}. Files written "
                f"there are invisible to the master and to sibling agents."
            )
        workspace_token = None
        if workspace_path is not None:
            ensure_workspace_dirs(workspace_path)
            workspace_token = set_current_workspace(workspace_path)

        captured_report: dict = {}

        def capture_and_terminate(call: ToolCall, result: ToolResult) -> bool:
            if call.tool_name != REPORT_TOOL_NAME:
                return False
            # The structured fields live on the ToolCall — the LLM populated
            # them. The result's `metadata` mirrors them, but the call is the
            # authoritative source.
            captured_report.update(call.parameters)
            return True

        config = get_config()
        session = LoopSession(
            provider=self.provider,
            history=history,
            tools=tools,
            approval=self.approval,
            output=self.output,
            max_iterations=self.effective_max_iterations(),
            temperature=self.temperature,
            reasoning_effort=self.reasoning_effort,
            max_response_tokens=self.max_response_tokens,
            engagement_store=self.engagement_store,
            knowledge_base=self.knowledge_base,
            ledger=self._findings_ledger,
            kb_agent_type=self.profile.name,
            kb_clip_threshold_bytes=config.kb_clip_threshold_bytes,
            tool_output_max_chars=config.tool_output_max_chars,
            tool_output_head_chars=config.tool_output_head_chars,
            tool_output_tail_chars=config.tool_output_tail_chars,
            token_tracker=self.token_tracker,
            compactor=await self._build_compactor(config),
            interrupt=self.session.interrupt if self.session is not None else None,
            # An agent has no operator to say "keep going" — an interrupt is a
            # stop, not the master's "abandon this tool but finish the turn".
            interrupt_ends_turn=self.session is not None,
            inbox=self.session.inbox if self.session is not None else None,
            stop_exempt_tools=frozenset({REPORT_TOOL_NAME}),
            transient_prompts=[],
            missing_report_prompt=MISSING_REPORT_PROMPT,
            terminate_after_tool=capture_and_terminate,
            record_outcome=False,
        )
        self._loop_session = session

        last_response: Optional[LLMResponse] = None
        failure: Optional[Exception] = None
        try:
            last_response = await self.engine.run_loop(session)
        except Exception as exc:
            if session.unreported_reply is None:
                raise
            failure = exc
            logger.warning(f"Agent report reminder failed ({type(exc).__name__})")
        finally:
            if workspace_token is not None:
                reset_current_workspace(workspace_token)

        # A cancel racing a `report` call loses: the agent's own findings beat
        # anything reconstructed from history.
        if not captured_report and self._was_stopped():
            report = self._build_stopped_report(engagement_id, history)
        elif failure is not None and session.unreported_reply is not None:
            report = self._build_unreported_reply_report(
                session.unreported_reply, failure, engagement_id
            )
        else:
            report = self._build_report(
                captured_report, last_response, engagement_id, history
            )
        # Stamped here rather than in each builder: what the run spent is the
        # same number whichever way it ended.
        report.tokens_used = self.token_tracker.cumulative_tokens
        return report

    async def _build_compactor(self, config: ConfigManager) -> ContextCompactor:
        """The agent's own compactor, targeting the agent's own context window.

        Without one an agent has nothing but the iteration cap holding its
        context down, so a long run over many medium results grows until the
        provider refuses the request — which reaches the master as `stuck`
        rather than as the partial findings the run had already earned.
        """
        max_ctx = (
            await self.provider.get_max_context_tokens() or config.max_context_tokens
        )
        return ContextCompactor(
            token_tracker=self.token_tracker,
            max_context_tokens=max_ctx,
            threshold_pct=config.compaction_threshold_pct,
            summary_reserve_tokens=config.summary_reserve_tokens,
            # Keyed on the live ledger, not on `kb_enabled`: telling the
            # summarizer that facts are preserved elsewhere when the store
            # failed to open lets it discard the only copy.
            ledger_active=self._findings_ledger is not None,
        )

    def _was_stopped(self) -> bool:
        """True when the loop ended because the supervisor set the interrupt."""
        return (
            self.session is not None
            and self.session.interrupt.interrupt_requested.is_set()
        )

    def _build_stopped_report(
        self, engagement_id: Optional[str], history: List[Message]
    ) -> AgentRunReport:
        """What the agent had when it was stopped — `partial`, never `stuck`.

        `stuck` reads as "the agent failed"; this run was cut short by the
        operator, and whatever it already found is still worth reporting.
        """
        iterations = self.session.iteration if self.session is not None else 0
        last_text = ""
        for msg in reversed(history):
            if msg.role == "assistant" and msg.content:
                last_text = msg.content
                break
        stopped = f"Stopped by the operator after {iterations} iteration(s)."
        return AgentRunReport(
            status="partial",
            findings=f"{last_text}\n\n{stopped}".strip() if last_text else stopped,
            next_steps="",
            agent_type=self.profile.name,
            agent_run_id=self.agent_run_id,
            engagement_id=engagement_id,
        )

    def _build_unreported_reply_report(
        self, reply: str, failure: Exception, engagement_id: Optional[str]
    ) -> AgentRunReport:
        """The agent's prose, when the request for a proper report failed."""
        detail = describe_provider_failure(failure, quote_provider=False)
        return AgentRunReport(
            status="partial",
            findings=(
                f"{reply}\n\nThe agent was asked for a final report, but that "
                f"request failed: {detail or type(failure).__name__}"
            ),
            next_steps="",
            agent_type=self.profile.name,
            agent_run_id=self.agent_run_id,
            engagement_id=engagement_id,
        )

    def _build_initial_history(self) -> List[Message]:
        """Fresh history: the profile's system prompt + the task instruction.

        Filled into the session's list when there is one, so an attached view
        reads the same object the loop is appending to.
        """
        user_content = self.instruction
        if self.success_criteria:
            user_content = (
                f"{self.instruction}\n\nSuccess criteria:\n{self.success_criteria}"
            )
        history = self.session.history if self.session is not None else []
        history.extend(
            [
                Message(role="system", content=self.profile.system_prompt),
                Message(role="user", content=user_content),
            ]
        )
        return history

    def effective_max_iterations(self) -> int:
        """Apply the process-wide agent iteration cap to the profile limit."""
        if self.max_iterations is None:
            return self.profile.max_iterations
        return min(self.profile.max_iterations, self.max_iterations)

    def _build_report(
        self,
        captured: dict,
        last_response,
        engagement_id: Optional[str],
        history: List[Message],
    ) -> AgentRunReport:
        """Map the engine's exit state onto a structured `AgentRunReport`.

        Three paths:
        1. The agent called `report` → use the captured payload.
        2. A direct text reply, even after a reminder → partial: nothing says
           the task was finished.
        3. Anything else (max_iterations, no last response) → `stuck`.
        """
        if captured:
            return AgentRunReport(
                status=captured.get("status", "stuck"),
                findings=captured.get("findings", ""),
                next_steps=captured.get("next_steps", ""),
                agent_type=self.profile.name,
                agent_run_id=self.agent_run_id,
                engagement_id=engagement_id,
            )

        if (
            last_response is not None
            and last_response.content
            and not last_response.tool_calls
        ):
            return AgentRunReport(
                status="partial",
                findings=_closing_text(history) or last_response.content,
                next_steps="",
                agent_type=self.profile.name,
                agent_run_id=self.agent_run_id,
                engagement_id=engagement_id,
            )

        last_text = ""
        for msg in reversed(history):
            if msg.role == "assistant" and msg.content:
                last_text = msg.content
                break

        if last_response is not None and last_response.output_limit_reached:
            last_text = (
                f"{last_text}\n\n{OUTPUT_LIMIT_NOTICE} "
                "No tool calls from the final reply ran."
            ).strip()

        return AgentRunReport(
            status="stuck",
            findings=last_text or "Agent stopped without calling report.",
            next_steps="",
            agent_type=self.profile.name,
            agent_run_id=self.agent_run_id,
            engagement_id=engagement_id,
        )
