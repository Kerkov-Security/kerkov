"""SpawnAgentTool — the master delegates a batch of self-contained tasks.

One tool call carries N task specs and detaches them: the agents run as
supervised background tasks and the call returns immediately, so the master
keeps its prompt. Reports come back either through `agent_wait` or, if the
master never asks, through the supervisor's turn-boundary delivery.

Batching still matters — the conversation engine executes a turn's tool calls
serially, so N separate spawn calls would stagger the launches — but the fan-out
itself now outlives the call.

Detachment is the master's alone (`detached=True`). The nested instance handed
to an agent blocks on its children instead: an agent has no prompt to keep
responsive and no turn boundary to deliver into, so detaching there would let it
report without its children's findings while those findings surfaced in the
master's conversation.

This tool owns *how* to build an agent (profile → tool set → nested delegate
→ engagement store); `AgentSupervisor` owns its lifecycle. The two meet at
`AgentSpawnSpec.build_runner`.
"""

import asyncio
import copy
from pathlib import Path
from typing import Any, Callable, Collection, Dict, List, Literal, Optional, Type

from pydantic import BaseModel, Field

from kerkov.agents.agent_approval import (
    AgentDenyRules,
    AgentReviewGate,
    SupervisedAgentApproval,
)
from kerkov.agents.agent_manager import AgentManager
from kerkov.agents.agent_registry import (
    AgentRegistry,
    BudgetExceeded,
    ConcurrencyExceeded,
)
from kerkov.agents.agent_runner import AgentRunner
from kerkov.agents.agent_session import AgentSession, truncate_task
from kerkov.agents.agent_supervisor import AgentSpawnSpec, AgentSupervisor
from kerkov.agents.models import AgentProfile, tool_grant_matches
from kerkov.agents.report_format import build_report_result
from kerkov.agents.report_tool import REPORT_TOOL_NAME
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
from kerkov.core.logging.logger_factory import get_logger
from kerkov.models.basic_models import Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider, provider_name
from kerkov.routing import RoutingDecision, RoutingPolicy, TaskRoutingContext
from kerkov.tools.base_tool import (
    BaseTool,
    ToolParams,
    ToolResult,
)
from kerkov.tools.tool_suite import SEARCH_TOOLS

ProviderGetter = Callable[[], Optional[BaseLLMProvider]]
KnowledgeBaseGetter = Callable[[], Optional[EngagementKnowledgeBase]]
EffortGetter = Callable[[], ReasoningEffort]
RoutingGetter = Callable[[], Optional[RoutingPolicy]]


logger = get_logger("SpawnAgentTool")


SPAWN_TOOL_NAME = "delegate"

_SHARED_DESCRIPTION = (
    "Use this when the work branches (e.g. multiple investigation paths) or "
    "when a sub-task would otherwise flood your context with noise."
)

_DETACHED_DESCRIPTION = (
    "Delegate a batch of self-contained sub-tasks to isolated agents. The "
    "agents run in the background and this call returns immediately with "
    "their ids — collect their reports with `agent_wait`, or keep working "
    "and they will be delivered to you when they finish. " + _SHARED_DESCRIPTION
)

_BLOCKING_DESCRIPTION = (
    "Delegate a batch of self-contained sub-tasks to isolated agents. The "
    "agents run concurrently and this call returns their reports once they "
    "have all finished. " + _SHARED_DESCRIPTION + " Start the task yourself "
    "first; delegate only when the remaining work genuinely splits into "
    "independent pieces that each justify a separate agent, and never as your "
    "first action. Delegating has a cost: you block until every child "
    "reports, and those children draw on the same concurrency pool as your "
    "siblings, so a reflexive fan-out can stall the whole tree. "
    "Each child gets at most the tools you hold yourself."
)

_INHERITANCE_RULE = "A sub-agent's children get at most the tools it holds itself."


def _pin_model(provider: BaseLLMProvider) -> BaseLLMProvider:
    """Hold this batch's agents on the model they were spawned with.

    Every agent runs against the one shared provider instance, whose `model` is
    mutable: a `/model` or `/provider` switch mid-run moves in-flight agents onto
    another model between one call and the next. The copy is shallow on purpose
    — the HTTP client, credentials and per-model caches are shared and safe to
    share; only `model` becomes this batch's own.
    """
    return copy.copy(provider)


class AgentTaskSpec(BaseModel):
    """One delegated task in a `delegate` batch."""

    agent_type: str = Field(
        description="Profile name: built-in (recon, analysis, exploit, general) "
        "or a user-defined AGENT.md."
    )
    instruction: str = Field(description="Clear, self-contained task for the agent.")
    name: str = Field(
        default="",
        description="Short kebab-case name for this task, 2-4 words, describing "
        "what the agent is doing (e.g. 'google-pinger', 'tomcat-enum'). This is "
        "what the user sees while it runs, so make it recognisable.",
    )
    success_criteria: str = Field(
        default="",
        description="How the agent knows it is done. Optional but recommended.",
    )
    allowed_tools: Optional[List[str]] = Field(
        default=None,
        description="Optional subset of the profile's tools; can only narrow, "
        "never widen, the profile's whitelist. Every agent can always call "
        "`report`, so there is no need to list it.",
    )
    task_kind: Literal["general", "extract", "format", "analyze"] = Field(
        default="general",
        description="Routing hint. Use extract or format only for routine extraction "
        "or reformatting of supplied facts (small tier), or analyze for bounded "
        "routine analysis (medium tier). In auto mode only the built-in analysis "
        "profile with tools restricted to read/recall and bounded, nonempty success criteria may "
        "use small or medium models; these agents cannot delegate. Leave general "
        "for complex, sensitive, or uncertain work (large tier).",
    )


class SpawnAgentParams(ToolParams):
    """Batch payload for `delegate`."""

    tasks: List[AgentTaskSpec] = Field(
        description="One or more tasks to delegate. All are launched "
        "concurrently and run in the background; this call returns as soon "
        "as they start.",
        min_length=1,
    )


class SpawnAgentTool(BaseTool):
    """Delegate one or more isolated sub-tasks to agents.

    Built fresh on each construction with the caller's depth: master
    constructs at `parent_depth=0`; a nested instance handed to an agent
    is constructed at that agent's depth, so its spawned children land at
    depth+1. The registry's depth cap controls whether a nested instance
    is added to an agent's tool set at all.

    `detached` is the master's mode only — a nested instance blocks, because
    an agent has no way to collect a detached child (`agent_wait` is a master
    tool) and would otherwise report without its children's findings.
    """

    def __init__(
        self,
        agent_manager: AgentManager,
        master_tools: List[BaseTool],
        provider_getter: ProviderGetter,
        registry: AgentRegistry,
        supervisor: AgentSupervisor,
        *,
        parent_depth: int = 0,
        detached: bool = True,
        max_batch: int = 5,
        max_iterations: Optional[int] = None,
        master_engagement_store: Optional[EngagementStore] = None,
        knowledge_base_getter: Optional[KnowledgeBaseGetter] = None,
        temperature: Optional[float] = None,
        effort_getter: Optional[EffortGetter] = None,
        max_response_tokens: Optional[int] = None,
        review_gate: Optional[AgentReviewGate] = None,
        routing_getter: Optional[RoutingGetter] = None,
        deny_rules: Optional[AgentDenyRules] = None,
        disabled_tools: Collection[str] = (),
    ):
        super().__init__(
            name=SPAWN_TOOL_NAME,
            description=_DETACHED_DESCRIPTION if detached else _BLOCKING_DESCRIPTION,
        )
        self._agent_manager = agent_manager
        self._master_tools = master_tools
        self._provider_getter = provider_getter
        self._registry = registry
        self._supervisor = supervisor
        self._parent_depth = parent_depth
        self._detached = detached
        self._max_batch = max_batch
        self._max_iterations = max_iterations
        self._master_engagement_store = master_engagement_store
        # Agents write into the *master's* knowledge base rather than one of
        # their own, so their enumeration is recallable by the master (and by
        # a later batch) instead of being sealed in a per-agent file.
        self._knowledge_base_getter = knowledge_base_getter
        self._temperature = temperature
        self._effort_getter = effort_getter
        self._max_response_tokens = max_response_tokens
        # Lets an attached operator review this agent's calls; None keeps the
        # whitelist auto-approval agents run with by default.
        self._review_gate = review_gate
        self._routing_getter = routing_getter
        # The operator's deny rules bind agents as they bind the master; the
        # whitelist only stands in for the prompt on calls nothing forbids.
        self._deny_rules = deny_rules
        self._disabled_tools = frozenset(disabled_tools)

    def get_params_class(self) -> Type[ToolParams]:
        return SpawnAgentParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Offer no broad rung: each batch is a distinct grant of autonomy.

        Spawned agents auto-approve inside their whitelist, so approval of one
        batch must not carry to the next.
        """
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams: ToolParams) -> Optional[str]:
        assert isinstance(toolParams, SpawnAgentParams)
        if len(toolParams.tasks) > self._max_batch:
            return (
                f"Batch size {len(toolParams.tasks)} exceeds AGENT_MAX_BATCH="
                f"{self._max_batch}; split into smaller batches."
            )
        for i, task in enumerate(toolParams.tasks):
            profile = self._agent_manager.get_profile(task.agent_type)
            if profile is None:
                return (
                    f"Task {i}: unknown agent profile '{task.agent_type}'. "
                    "Run with a known profile (see the AGENT PROFILES index)."
                )
            if task.allowed_tools is not None:
                # `report` is granted to every agent by the runner and is not in
                # any profile's whitelist, so a model that names the tool it
                # must call to finish would otherwise fail the whole batch.
                requested = set(task.allowed_tools) - {REPORT_TOOL_NAME}
                unknown = sorted(n for n in requested if not profile.grants(n))
                if unknown:
                    return (
                        f"Task {i}: allowed_tools includes tool(s) not permitted "
                        f"for profile '{task.agent_type}': {', '.join(unknown)}"
                    )
                if not profile.effective_tools(task.allowed_tools):
                    return (
                        f"Task {i}: allowed_tools leaves profile "
                        f"'{task.agent_type}' with no usable tools."
                    )
            if profile.required_tool in self._disabled_tools:
                return (
                    f"Task {i}: profile '{task.agent_type}' is unavailable because "
                    f"'{profile.required_tool}' is disabled by configuration."
                )
            if self._parent_depth > 0:
                error = self._inheritance_error(task, profile)
                if error:
                    return f"Task {i}: {error}"
            granted = self._granted_tools(profile, task)
            if not granted:
                return f"Task {i}: {self._no_granted_tools_error(profile, task)}"
            required = profile.required_tool
            if required and all(tool.name != required for tool in granted):
                return (
                    f"Task {i}: profile '{task.agent_type}' needs '{required}', "
                    "which this agent would not receive."
                )
        return None

    def _granted_tools(
        self, profile: AgentProfile, task: AgentTaskSpec
    ) -> List[BaseTool]:
        """The pool tools this task's agent receives, before `delegate` and `report`."""
        granted = self._pool_tools(profile.effective_tools(task.allowed_tools))
        # Agents approve whitelisted calls without asking anyone, so a tool that
        # must prompt on every call (an untrusted MCP server's) never reaches one.
        return [t for t in granted if not t.prompts_every_call]

    def _no_granted_tools_error(
        self, profile: AgentProfile, task: AgentTaskSpec
    ) -> str:
        """Why none of the tools this task names would reach its agent."""
        effective = sorted(set(profile.effective_tools(task.allowed_tools)))
        disabled = [name for name in effective if name in self._disabled_tools]
        if disabled and len(disabled) == len(effective):
            return (
                "every tool it would use is disabled by configuration: "
                f"{', '.join(disabled)}."
            )
        reason = (
            f" ({', '.join(disabled)} disabled by configuration)" if disabled else ""
        )
        return (
            f"none of the tools it would use is available in this session"
            f"{reason}: {', '.join(effective) or '(none)'}. Pick tools or a profile "
            "this session has."
        )

    async def run(self, toolParams: ToolParams) -> ToolResult:
        assert isinstance(toolParams, SpawnAgentParams)
        target_depth = self._parent_depth + 1

        live_provider = self._provider_getter()
        if live_provider is None:
            return ToolResult(
                success=False,
                output="",
                error="No LLM provider is initialized; cannot spawn agents.",
            )
        provider = _pin_model(live_provider)

        # Snapshot policy once for the batch. A running parent's children keep
        # this policy even if the operator changes the main conversation later.
        try:
            routing_policy = self._routing_getter() if self._routing_getter else None
        except ValueError as exc:
            return ToolResult(success=False, output="", error=f"Model routing: {exc}")

        specs = [
            AgentSpawnSpec(
                profile=task.agent_type,
                task=task.instruction,
                name=task.name,
                build_runner=self._runner_factory(
                    task,
                    target_depth=target_depth,
                    provider=provider,
                    routing_policy=routing_policy,
                ),
            )
            for task in toolParams.tasks
        ]

        try:
            sessions = self._supervisor.spawn(specs, parent_depth=self._parent_depth)
        except ConcurrencyExceeded as e:
            return ToolResult(
                success=False, output="", error=f"{e} {self._drain_hint()}"
            )
        except BudgetExceeded as e:
            return ToolResult(success=False, output="", error=str(e))

        if self._detached:
            result = self._detached_result(sessions)
        else:
            result = await self._collect(sessions)
        notice = self._disabled_notice(toolParams.tasks)
        if notice:
            result.output = f"{result.output}\n{notice}"
        return result

    def _disabled_notice(self, tasks: List[AgentTaskSpec]) -> str:
        """Which of these tasks' tools configuration has switched off."""
        missing: set[str] = set()
        for task in tasks:
            profile = self._agent_manager.get_profile(task.agent_type)
            assert profile is not None  # validate_params already checked
            missing |= self._disabled_tools & set(
                profile.effective_tools(task.allowed_tools)
            )
            # Read from the live pool: search can be configured mid-session.
            missing |= (SEARCH_TOOLS & set(task.allowed_tools or ())) - {
                tool.name for tool in self._master_tools
            }
        if not missing:
            return ""
        return (
            "Not given to these agents, disabled by configuration: "
            f"{', '.join(sorted(missing))}."
        )

    def _drain_hint(self) -> str:
        """What to do about a full pool — which differs by who is asking.

        The master can collect and free slots. A sub-agent cannot: `agent_wait`
        is a master tool, and the agents filling the pool are its own siblings,
        each blocked in `_collect` on the same batch it belongs to. Telling it
        to wait would have it retry a cap that only clears when it stops asking.
        """
        if self._detached:
            return "Collect reports with agent_wait before delegating more."
        return (
            "You are a sub-agent: you cannot collect reports, and the agents "
            "holding these slots are running alongside you. Do this work "
            "yourself rather than delegating it."
        )

    async def _collect(self, sessions: List[AgentSession]) -> ToolResult:
        """Block until this batch reports, then hand the caller its findings.

        Scoped to the ids just spawned: an unscoped wait would let one agent
        consume its siblings' and the master's undelivered reports.
        """
        ids = [s.id for s in sessions]
        try:
            outcome = await self._supervisor.wait(ids=ids)
        except asyncio.CancelledError:
            # A cancelled parent must not leave its children running with
            # nobody left to collect them.
            for agent_id in ids:
                self._supervisor.request_cancel(agent_id)
            raise
        return build_report_result(
            outcome.reports,
            still_running=outcome.pending,
            unknown=outcome.unknown,
        )

    def _runner_factory(
        self,
        task: AgentTaskSpec,
        *,
        target_depth: int,
        provider: BaseLLMProvider,
        routing_policy: Optional[RoutingPolicy] = None,
    ) -> Callable[[AgentSession, Optional[Path]], AgentRunner]:
        """Close over one task spec; the supervisor calls this to build its runner."""
        configured_effort = self._effort_getter() if self._effort_getter else None

        def build(session: AgentSession, workspace: Optional[Path]) -> AgentRunner:
            profile = self._agent_manager.get_profile(task.agent_type)
            assert profile is not None  # validate_params already checked
            decision = (
                routing_policy.select(
                    TaskRoutingContext(
                        task_kind=task.task_kind,
                        profile=profile.name,
                        instruction=task.instruction,
                        success_criteria=task.success_criteria,
                        tools=tuple(profile.effective_tools(task.allowed_tools)),
                        trusted_profile=profile.source == "builtin",
                    )
                )
                if routing_policy is not None
                else RoutingDecision(
                    model=provider.model,
                    tier="manual",
                    reason="Using the selected conversation model.",
                )
            )
            # Provider construction stays within the supervisor's per-agent
            # failure boundary and after budget checks. Never mutate the
            # conversation provider, including when auto mode is disabled.
            session.provider = provider_name(provider)
            session.model = decision.model
            session.routing_tier = decision.tier
            session.routing_reason = decision.reason
            session.reasoning_effort = decision.reasoning_effort or configured_effort
            # Capture the parent while delegate is executing. Cancellation can
            # arrive after its execution-call context has already been reset.
            parent_store = self._master_engagement_store
            parent_id = parent_store.engagement_id if parent_store is not None else None
            store_dir = parent_store.store_dir if parent_store is not None else None
            parent_call_id = self.execution_call_id

            def record_unstarted(status: str) -> None:
                store = EngagementStore(store_dir=store_dir)
                session.engagement_id = store.start_engagement(
                    mode="agent",
                    model=decision.model,
                    verbosity="quiet",
                    approval_mode="auto",
                    kind="agent",
                    parent_engagement_id=parent_id,
                    parent_call_id=parent_call_id,
                    agent_type=profile.name,
                    task_instruction=truncate_task(task.instruction, limit=200),
                    provider=session.provider,
                    routing_tier=decision.tier,
                    routing_reason=decision.reason,
                )
                if session.report is not None:
                    store.append_message(
                        Message(role="assistant", content=session.report.findings)
                    )
                store.record_run_outcome(
                    status=status, elapsed_seconds=0.0, iterations=0
                )

            # A failed fork has no run to persist unless the caller supplied an
            # engagement tree. Do not create an orphan in the default user store.
            session.record_unstarted = (
                record_unstarted if parent_store is not None else None
            )
            selected_provider = provider.fork(
                decision.model if routing_policy is not None else None
            )
            return self._build_runner(
                task,
                target_depth=target_depth,
                provider=selected_provider,
                session=session,
                workspace=workspace,
                routing_policy=routing_policy,
                routing_decision=decision,
            )

        return build

    def _build_runner(
        self,
        task: AgentTaskSpec,
        *,
        target_depth: int,
        provider: BaseLLMProvider,
        session: AgentSession,
        workspace: Optional[Path],
        routing_policy: Optional[RoutingPolicy] = None,
        routing_decision: Optional[RoutingDecision] = None,
    ) -> AgentRunner:
        """Build the `AgentRunner` for a single task spec."""
        profile = self._agent_manager.get_profile(task.agent_type)
        assert profile is not None  # validate_params already checked

        effort = session.reasoning_effort
        granted = self._pool_tools(profile.effective_tools(task.allowed_tools))
        agent_tools = self._granted_tools(profile, task)
        withheld = sorted(t.name for t in granted if t.prompts_every_call)
        if withheld:
            logger.warning(
                "Agent profile %s names tools that prompt on every call; not "
                "giving them to the agent: %s",
                profile.name,
                ", ".join(withheld),
            )

        # Restricted small/medium tasks stay leaf agents. Large/manual tasks
        # retain nested delegation.
        restricted_task = routing_decision is not None and routing_decision.tier in {
            "small",
            "medium",
        }
        if not restricted_task and not self._registry.depth_cap_reached(target_depth):
            nested_spawn = SpawnAgentTool(
                agent_manager=self._agent_manager,
                # The agent's own tools, not the master's pool: a child is
                # bounded by its parent, so a profile's whitelist is a ceiling
                # for the whole subtree beneath it. Copied, because the
                # nested delegate itself is appended to `agent_tools` next.
                master_tools=list(agent_tools),
                provider_getter=lambda: provider,
                registry=self._registry,
                supervisor=self._supervisor,
                parent_depth=target_depth,
                detached=False,
                max_batch=self._max_batch,
                max_iterations=self._max_iterations,
                master_engagement_store=self._master_engagement_store,
                knowledge_base_getter=self._knowledge_base_getter,
                temperature=self._temperature,
                effort_getter=(lambda: effort) if effort is not None else None,
                max_response_tokens=self._max_response_tokens,
                review_gate=self._review_gate,
                routing_getter=lambda: routing_policy,
                deny_rules=self._deny_rules,
                disabled_tools=self._disabled_tools,
            )
            agent_tools.append(nested_spawn)

        parent_engagement_id: Optional[str] = None
        if self._master_engagement_store is not None:
            parent_engagement_id = self._master_engagement_store.engagement_id
            agent_store = EngagementStore(
                store_dir=self._master_engagement_store.store_dir
            )
        else:
            agent_store = EngagementStore()

        return AgentRunner(
            profile=profile,
            instruction=task.instruction,
            success_criteria=task.success_criteria,
            provider=provider,
            tools=agent_tools,
            engagement_store=agent_store,
            knowledge_base=(
                self._knowledge_base_getter()
                if self._knowledge_base_getter is not None
                else None
            ),
            parent_engagement_id=parent_engagement_id,
            parent_call_id=self.execution_call_id,
            depth=target_depth,
            max_iterations=self._max_iterations,
            temperature=self._temperature,
            reasoning_effort=effort,
            max_response_tokens=self._max_response_tokens,
            session=session,
            run_workspace=workspace,
            approval=SupervisedAgentApproval(
                session, self._review_gate, self._deny_rules
            ),
        )

    def _pool_tools(self, grants: List[str]) -> List[BaseTool]:
        """The tools in this delegate's pool that any of `grants` names."""
        return [
            t
            for t in self._master_tools
            if any(tool_grant_matches(entry, t.name) for entry in grants)
        ]

    def _inheritance_error(self, task: AgentTaskSpec, profile: AgentProfile) -> str:
        """Why a sub-agent cannot hand this task down, or "" if it can.

        A nested pool is the parent agent's own tool set, so a child profile
        that shares nothing with it, or a request naming a tool outside it,
        would yield an agent that cannot do what it was asked.
        """
        if task.allowed_tools is not None:
            held = [t.name for t in self._master_tools]
            missing = sorted(
                name
                for name in set(task.allowed_tools) - {REPORT_TOOL_NAME}
                if not any(tool_grant_matches(name, h) for h in held)
            )
            if missing:
                return (
                    "you cannot hand down tool(s) you do not hold: "
                    f"{', '.join(missing)}. {_INHERITANCE_RULE}"
                )
        if not self._pool_tools(profile.effective_tools(task.allowed_tools)):
            return (
                f"profile '{task.agent_type}' shares no tools with yours. "
                f"{_INHERITANCE_RULE} Pick a profile that overlaps, or do this "
                "work yourself."
            )
        return ""

    @staticmethod
    def _detached_result(sessions: List[AgentSession]) -> ToolResult:
        """Announce the launched agents and state the collection step explicitly.

        The next step is spelled out because the contract changed under the
        model: a batch that used to come back with reports now comes back with
        ids, and a master that does not know that will just move on.
        """
        lines = [
            f"Spawned {len(sessions)} agent(s) (detached). They run in the "
            "background while you keep working.",
        ]
        for session in sessions:
            lines.append(f"- {session.label()}: {session.task}")
            if session.model:
                lines.append(
                    f"  Model: {session.model_label()} — {session.routing_reason}"
                )
        ids = ", ".join(f'"{s.id}"' for s in sessions)
        lines.append(
            f"Call agent_wait(ids=[{ids}]) to block until they report, or "
            "continue working — finished reports are delivered to you "
            "automatically at your next turn."
        )
        return ToolResult(
            success=True,
            output="\n".join(lines),
            metadata={
                "agent_ids": [s.id for s in sessions],
                "detached": True,
                "agents": [
                    {
                        "id": s.id,
                        "name": s.display_name(),
                        "profile": s.profile,
                        "task": s.task,
                        "provider": s.provider,
                        "model": s.model,
                        "routing_tier": s.routing_tier,
                        "routing_reason": s.routing_reason,
                        "reasoning_effort": (
                            s.reasoning_effort.value if s.reasoning_effort else None
                        ),
                    }
                    for s in sessions
                ],
            },
        )
