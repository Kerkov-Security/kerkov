"""Main turns, agents and summaries each send, show and record their own effort."""

import asyncio
from types import SimpleNamespace

import pytest

from kerkov.agents.agent_manager import AgentManager
from kerkov.agents.agent_registry import AgentRegistry
from kerkov.agents.agent_supervisor import AgentSupervisor
from kerkov.agents.agent_tool import AgentTaskSpec, SpawnAgentParams, SpawnAgentTool
from kerkov.agents.report_format import build_report_result
from kerkov.cli.agent_display import agent_choice_label
from kerkov.core.conversation_engine import (
    ConversationEngine,
    LoopSession,
    QuietSink,
    WhitelistAutoApproval,
)
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.reasoning_effort_manager import ReasoningEffortManager
from kerkov.models.basic_models import LLMResponse, Message, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.routing.measurement import format_summary, summarize_engagement
from kerkov.routing.policy import RoutingPolicy

LOW, MEDIUM, HIGH, XHIGH, MAX = ReasoningEffort
GENERAL = AgentTaskSpec(agent_type="analysis", instruction="Analyze the evidence.")
EXTRACT = AgentTaskSpec(
    agent_type="analysis",
    instruction="Extract the hostnames from the supplied CSV.",
    success_criteria="Return every hostname exactly once.",
    task_kind="extract",
    allowed_tools=["recall"],
)
ANALYZE = AgentTaskSpec(
    agent_type="analysis",
    instruction="Compare breadth-first and depth-first graph traversal.",
    success_criteria="Describe their memory tradeoffs.",
    task_kind="analyze",
    allowed_tools=["recall"],
)


class _Provider(BaseLLMProvider):
    """Resolves effort like a real provider and logs what each call asked for."""

    def __init__(self, supported=tuple(ReasoningEffort), rejects=False):
        super().__init__("test", "main-model")
        self.supported = supported
        self.rejects = rejects
        self.log = SimpleNamespace(calls=[], handler=None)

    async def _supported_reasoning_efforts(self):
        return self.supported

    async def complete(self, messages, reasoning_effort=None, tools=None, **kwargs):
        self.log.calls.append((self.model, reasoning_effort))
        await self.resolve_reasoning_effort(reasoning_effort)
        if self.rejects:
            self._remember_effort_rejection()
        if self.log.handler is not None:
            await self.log.handler(self, tools)
        report = ToolCall(
            tool_name="report",
            parameters={"status": "completed", "findings": "ok"},
            call_id="report",
        )
        names = [tool.name for tool in tools or []]
        return LLMResponse(
            content="ok",
            model=self.model,
            tool_calls=[report] if "report" in names else None,
        )

    def validate_connection(self):
        return True

    def list_models(self):
        return []

    async def get_max_context_tokens(self):
        return 32000

    async def get_max_output_tokens(self):
        return 2048


class _Harness:
    def __init__(self, tmp_path, *, main=HIGH, agents=None, policy=None):
        self.store = EngagementStore(store_dir=tmp_path)
        self.root = self.store.start_engagement("red", "main-model", "s", "normal")
        self.provider = _Provider()
        self.efforts = ReasoningEffortManager(main, agent_override=agents)
        registry = AgentRegistry(max_depth=2, max_total=10)
        self.supervisor = AgentSupervisor(registry, engagement_store=self.store)
        recall = SimpleNamespace(name="recall", prompts_every_call=False)
        self.tool = SpawnAgentTool(
            AgentManager(agents_dir=str(tmp_path)),
            [recall],
            lambda: self.provider,
            registry,
            self.supervisor,
            master_engagement_store=self.store,
            routing_getter=lambda: policy,
            effort_getter=lambda: self.efforts.for_agents,
        )

    async def delegate(self, *tasks):
        result = await self.tool.run(SpawnAgentParams(tasks=list(tasks)))
        assert result.success, result.error
        return result, await self.supervisor.wait()

    def usage(self):
        return summarize_engagement(self.store.store_dir, self.root)


@pytest.mark.parametrize(("agents", "sent"), [(None, HIGH), (LOW, LOW)])
def test_agents_inherit_the_main_level_unless_they_have_one(
    tmp_path, agents, sent
) -> None:
    harness = _Harness(tmp_path, agents=agents)
    result, outcome = asyncio.run(harness.delegate(GENERAL))
    assert harness.provider.log.calls == [("main-model", sent)]

    label = f"_Provider / main-model (manual, {sent.value} effort)"
    session, _report = outcome.reports[0]
    delivered = build_report_result(outcome.reports)
    assert label in result.output
    assert result.metadata["agents"][0]["reasoning_effort"] == sent.value
    assert f"Model: {label}" in delivered.output
    assert label in agent_choice_label(session)
    assert f"Model: {label}" in session.events.buffer


def test_automatic_routing_sets_the_level_of_small_and_medium_tasks(tmp_path) -> None:
    policy = RoutingPolicy("small-model", "medium-model", "large-model")
    harness = _Harness(tmp_path, main=MAX, agents=XHIGH, policy=policy)
    asyncio.run(harness.delegate(EXTRACT, ANALYZE, GENERAL))
    assert sorted(harness.provider.log.calls) == [
        ("large-model", XHIGH),
        ("medium-model", MEDIUM),
        ("small-model", LOW),
    ]
    rows = {row["tier"]: row["reasoning_effort"] for row in harness.usage()["by_model"]}
    assert rows == {"small": "low", "medium": "medium", "large": "xhigh"}


def test_a_running_agent_and_its_children_keep_the_level_it_started_with(
    tmp_path,
) -> None:
    harness = _Harness(tmp_path, main=LOW)

    async def scenario():
        async def delegate_after_switch(_provider, tools):
            harness.provider.log.handler = None
            harness.efforts.set(MAX)
            nested = next(tool for tool in tools if tool.name == "delegate")
            result = await nested.run(SpawnAgentParams(tasks=[GENERAL]))
            assert result.success, result.error

        harness.provider.log.handler = delegate_after_switch
        await harness.delegate(GENERAL)
        await harness.delegate(GENERAL)

    asyncio.run(scenario())
    assert [effort for _model, effort in harness.provider.log.calls] == [LOW, LOW, MAX]


def _loop(provider, store, effort=HIGH) -> LoopSession:
    return LoopSession(
        provider=provider,
        history=[Message(role="user", content="hi")],
        tools=[],
        approval=WhitelistAutoApproval(),
        output=QuietSink(),
        max_iterations=1,
        engagement_store=store,
        reasoning_effort=effort,
    )


def test_summaries_use_low_and_usage_keeps_the_levels_apart(tmp_path) -> None:
    harness = _Harness(tmp_path)
    loop = _loop(harness.provider, harness.store)
    engine = ConversationEngine()

    async def scenario():
        await engine.run_loop(loop)
        await engine._make_summarize_fn(loop)("Summarize the history")

    asyncio.run(scenario())
    assert [effort for _model, effort in harness.provider.log.calls] == [HIGH, LOW]
    summary = harness.usage()
    assert [row["reasoning_effort"] for row in summary["by_model"]] == ["high", "low"]
    assert "_Provider/main-model [unassigned, high effort]: 1 calls" in format_summary(
        summary
    )


@pytest.mark.parametrize(
    ("provider", "recorded"),
    [
        (_Provider(supported=(LOW, MEDIUM)), "medium"),
        (_Provider(supported=()), None),
        (_Provider(rejects=True), None),
    ],
)
def test_usage_records_what_was_sent_rather_than_requested(
    tmp_path, provider, recorded
) -> None:
    harness = _Harness(tmp_path)
    asyncio.run(ConversationEngine().run_loop(_loop(provider, harness.store, MAX)))
    (row,) = harness.usage()["by_model"]
    assert row["reasoning_effort"] == recorded
    if recorded is None:
        assert "main-model [unassigned]:" in format_summary(harness.usage())
