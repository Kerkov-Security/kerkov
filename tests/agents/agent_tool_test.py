"""Tests for SpawnAgentTool — validation, caps, and the detached spawn contract."""

import asyncio
import tempfile
import unittest
from copy import copy
from pathlib import Path
from typing import List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

from kerkov.agents.agent_approval import SupervisedAgentApproval
from kerkov.agents.agent_manager import AgentManager
from kerkov.agents.agent_registry import AgentRegistry
from kerkov.agents.agent_session import AgentSession, AgentState
from kerkov.agents.agent_supervisor import AgentSupervisor
from kerkov.agents.agent_tool import (
    SPAWN_TOOL_NAME,
    AgentTaskSpec,
    SpawnAgentParams,
    SpawnAgentTool,
)
from kerkov.agents.models import tool_grant_matches
from kerkov.agents.report_tool import REPORT_TOOL_NAME
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager
from kerkov.core.credentials import CredentialManager, MemorySecretStore
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    kb_path_for,
)
from kerkov.core.knowledge_base.models import ArtifactKind
from kerkov.models.basic_models import LLMResponse, ToolCall
from kerkov.tools.base_tool import (
    BaseTool,
    ToolParams,
    ToolResult,
)
from kerkov.tools.recall_tool import RecallTool
from kerkov.tools.skill_tool import SkillTool, SkillToolParams
from kerkov.tools.web_search_tool import WebSearchTool


def _run(coro):
    return asyncio.run(coro)


class _NoopParams(ToolParams):
    pass


class _NoopTool(BaseTool):
    def __init__(self, name: str) -> None:
        super().__init__(name, "noop")

    def get_params_class(self):
        return _NoopParams

    async def run(self, toolParams) -> ToolResult:
        return ToolResult(success=True, output="ok")

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams):
        return None


def _report_response(status: str = "completed", findings: str = "done") -> LLMResponse:
    return LLMResponse(
        content="",
        model="test",
        tool_calls=[
            ToolCall(
                tool_name=REPORT_TOOL_NAME,
                parameters={"status": status, "findings": findings, "next_steps": ""},
                call_id="r",
            )
        ],
    )


def _provider_per_call(responses_per_call: List[LLMResponse]) -> MagicMock:
    """Provider that returns the same response sequence to every agent."""
    p = MagicMock()
    p.model = "test-model"

    # Each agent run consumes responses in order, but we want every concurrent
    # agent to land at the same `report` call quickly. Use a side_effect that
    # cycles per agent invocation.
    p.complete = AsyncMock(side_effect=responses_per_call)
    p.get_max_output_tokens = AsyncMock(return_value=2048)
    p.get_max_context_tokens = AsyncMock(return_value=100_000)
    return p


def _agent_manager() -> AgentManager:
    with tempfile.TemporaryDirectory() as d:
        return AgentManager(agents_dir=d)


def _make_tool(
    *,
    master_tools: Optional[List[BaseTool]] = None,
    provider=None,
    registry: Optional[AgentRegistry] = None,
    parent_depth: int = 0,
    detached: bool = True,
    max_batch: int = 5,
    max_iterations: Optional[int] = None,
    master_engagement_store: Optional[EngagementStore] = None,
    knowledge_base_getter=None,
    max_concurrent: int = 5,
    supervisor: Optional[AgentSupervisor] = None,
    review_gate=None,
    deny_rules=None,
) -> Tuple[SpawnAgentTool, AgentSupervisor]:
    if isinstance(provider, MagicMock):
        # Match the real provider contract while sharing mocked completions so
        # existing assertions still observe all agents' calls.
        def fork(model=None):
            snapshot = copy(provider)
            snapshot.model = provider.model if model is None else model
            return snapshot

        provider.fork.side_effect = fork
    registry = registry or AgentRegistry(max_depth=2, max_total=10)
    supervisor = supervisor or AgentSupervisor(
        registry,
        engagement_store=master_engagement_store,
        max_concurrent=max_concurrent,
    )
    tool = SpawnAgentTool(
        agent_manager=_agent_manager(),
        master_tools=master_tools if master_tools is not None else [],
        provider_getter=lambda: provider,
        registry=registry,
        supervisor=supervisor,
        parent_depth=parent_depth,
        detached=detached,
        max_batch=max_batch,
        max_iterations=max_iterations,
        master_engagement_store=master_engagement_store,
        knowledge_base_getter=knowledge_base_getter,
        review_gate=review_gate,
        deny_rules=deny_rules,
    )
    return tool, supervisor


def _params(*instructions: str, agent_type: str = "recon") -> SpawnAgentParams:
    return SpawnAgentParams(
        tasks=[
            {"agent_type": agent_type, "instruction": i, "success_criteria": ""}
            for i in instructions
        ]
    )


async def _spawn_and_collect(
    tool: SpawnAgentTool,
    supervisor: AgentSupervisor,
    params: SpawnAgentParams,
    *,
    call_id: Optional[str] = None,
) -> Tuple[ToolResult, ToolResult]:
    """Run the detached spawn, then collect every report the way `agent_wait` does."""
    from kerkov.agents.report_format import build_report_result

    if call_id is None:
        spawn_result = await tool.run(params)
    else:
        spawn_result = await tool.execute(params.model_dump(), call_id=call_id)
    outcome = await supervisor.wait()
    return spawn_result, build_report_result(
        outcome.reports, still_running=outcome.pending, unknown=outcome.unknown
    )


class ValidationTest(unittest.TestCase):
    def test_unknown_profile_rejected(self):
        tool, _ = _make_tool(provider=MagicMock())
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "nonexistent",
                    "instruction": "do",
                    "success_criteria": "",
                }
            ]
        )
        err = tool.validate_params(params)
        self.assertIsNotNone(err)
        self.assertIn("nonexistent", err)

    def test_batch_too_large_rejected(self):
        tool, _ = _make_tool(provider=MagicMock(), max_batch=2)
        err = tool.validate_params(_params("task 0", "task 1", "task 2"))
        self.assertIsNotNone(err)
        self.assertIn("Batch size", err)

    def test_unpermitted_requested_tool_rejected(self):
        tool, _ = _make_tool(provider=MagicMock())
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "analysis",
                    "instruction": "read only",
                    "success_criteria": "",
                    "allowed_tools": ["exec"],
                }
            ]
        )
        err = tool.validate_params(params)
        self.assertIsNotNone(err)
        self.assertIn("not permitted", err)
        self.assertIn("exec", err)

    def test_web_search_follows_the_live_pool(self):
        """Search can be set up mid-session, after the delegate was built."""
        research = ["web_search", "read_url", "cve_lookup"]
        pool = [_NoopTool("read_url"), _NoopTool("cve_lookup")]
        tool, _ = _make_tool(provider=MagicMock(), master_tools=pool)
        task = AgentTaskSpec(
            agent_type="general", instruction="research", allowed_tools=research
        )
        profile = tool._agent_manager.get_profile("general")

        self.assertIsNone(tool.validate_params(SpawnAgentParams(tasks=[task])))
        self.assertIn("web_search", tool._disabled_notice([task]))
        unasked = AgentTaskSpec(agent_type="general", instruction="research")
        self.assertEqual(tool._disabled_notice([unasked]), "")

        pool.append(_NoopTool("web_search"))

        self.assertEqual(tool._disabled_notice([task]), "")
        self.assertEqual(
            {t.name for t in tool._granted_tools(profile, task)}, set(research)
        )

    def test_report_may_be_named_in_allowed_tools(self):
        """It is the tool an agent must call to finish, and no profile lists it."""
        tool, _ = _make_tool(provider=MagicMock(), master_tools=[_NoopTool("read")])
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "analysis",
                    "instruction": "read only",
                    "success_criteria": "",
                    "allowed_tools": ["read", REPORT_TOOL_NAME],
                }
            ]
        )
        self.assertIsNone(tool.validate_params(params))

    def test_report_alone_still_leaves_no_usable_tools(self):
        tool, _ = _make_tool(provider=MagicMock())
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "analysis",
                    "instruction": "read only",
                    "success_criteria": "",
                    "allowed_tools": [REPORT_TOOL_NAME],
                }
            ]
        )
        err = tool.validate_params(params)
        self.assertIsNotNone(err)
        self.assertIn("no usable tools", err)

    def test_empty_effective_tool_set_rejected(self):
        tool, _ = _make_tool(provider=MagicMock())
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "recon",
                    "instruction": "do",
                    "success_criteria": "",
                    "allowed_tools": [],
                }
            ]
        )
        err = tool.validate_params(params)
        self.assertIsNotNone(err)
        self.assertIn("no usable tools", err)


class BudgetTest(unittest.TestCase):
    def test_depth_cap_returns_failure(self):
        tool, _ = _make_tool(
            provider=MagicMock(),
            registry=AgentRegistry(max_depth=1, max_total=10),
            parent_depth=1,  # at the cap already
        )
        result = _run(tool.run(_params("do")))
        self.assertFalse(result.success)
        self.assertIn("Depth cap", result.error)

    def test_total_cap_returns_failure(self):
        registry = AgentRegistry(max_depth=2, max_total=2)
        registry.record(2)
        tool, _ = _make_tool(provider=MagicMock(), registry=registry)
        result = _run(tool.run(_params("do")))
        self.assertFalse(result.success)
        self.assertIn("Total agent budget", result.error)

    def test_concurrency_cap_returns_failure(self):
        provider = _provider_per_call([_report_response()] * 4)
        tool, supervisor = _make_tool(provider=provider, max_concurrent=2)

        async def scenario():
            first = await tool.run(_params("a", "b"))
            second = await tool.run(_params("c"))
            await supervisor.wait()
            return first, second

        first, second = _run(scenario())
        self.assertTrue(first.success)
        self.assertFalse(second.success)
        self.assertIn("AGENT_MAX_CONCURRENT", second.error)
        self.assertIn("agent_wait", second.error)

    def test_a_full_pool_tells_a_sub_agent_to_do_the_work_itself(self):
        """`agent_wait` is a master tool — a blocked sub-agent cannot drain a pool."""
        provider = _provider_per_call([_report_response()] * 4)
        registry = AgentRegistry(max_depth=2, max_total=10)
        supervisor = AgentSupervisor(registry, max_concurrent=2)
        master, _ = _make_tool(
            provider=provider, registry=registry, supervisor=supervisor
        )
        nested, _ = _make_tool(
            provider=provider,
            registry=registry,
            supervisor=supervisor,
            parent_depth=1,
            detached=False,
        )

        async def scenario():
            await master.run(_params("a", "b"))
            denied = await nested.run(_params("c"))
            await supervisor.wait()
            return denied

        denied = _run(scenario())
        self.assertFalse(denied.success)
        self.assertIn("AGENT_MAX_CONCURRENT", denied.error)
        self.assertNotIn("agent_wait", denied.error)
        self.assertIn("yourself", denied.error)

    def test_lifetime_caps_do_not_suggest_waiting_for_the_pool(self):
        """A spent budget never clears, so "wait for your siblings" is wrong there."""
        registry = AgentRegistry(max_depth=2, max_total=2)
        registry.record(2)
        tool, _ = _make_tool(provider=MagicMock(), registry=registry)
        result = _run(tool.run(_params("do")))
        self.assertNotIn("agent_wait", result.error)


class DetachedSpawnTest(unittest.TestCase):
    def test_spawn_returns_ids_and_next_step_without_waiting(self):
        never_finishes = asyncio.Event()

        async def blocked_complete(**kwargs):
            await never_finishes.wait()
            return _report_response()

        provider = MagicMock()
        provider.model = "test"
        provider.complete = blocked_complete
        provider.get_max_output_tokens = AsyncMock(return_value=2048)
        provider.get_max_context_tokens = AsyncMock(return_value=100_000)

        tool, supervisor = _make_tool(provider=provider)

        async def scenario():
            result = await tool.run(_params("sweep 10.0.0.5", "parse output"))
            active = [s.id for s in supervisor.active()]
            never_finishes.set()
            await supervisor.cancel_all()
            return result, active

        result, active = _run(scenario())

        self.assertTrue(result.success)
        self.assertEqual(active, ["a1", "a2"])
        self.assertEqual(result.metadata["agent_ids"], ["a1", "a2"])
        self.assertTrue(result.metadata["detached"])
        self.assertIn("sweep-10-0-0-5 (a1, recon): sweep 10.0.0.5", result.output)
        self.assertIn("parse-output (a2, recon): parse output", result.output)
        self.assertIn("agent_wait", result.output)
        # No findings are in the spawn result — that is the whole point.
        self.assertNotIn("FINDINGS", result.output)

    def test_batch_reports_are_collected_after_the_fact(self):
        provider = _provider_per_call(
            [
                _report_response("completed", "found A"),
                _report_response("completed", "found B"),
            ]
        )
        with tempfile.TemporaryDirectory() as d:
            master_store = EngagementStore(store_dir=Path(d))
            master_store.start_engagement(
                mode="audit", model="test", verbosity="standard", approval_mode="normal"
            )
            tool, supervisor = _make_tool(
                master_tools=[_NoopTool("read"), _NoopTool("http")],
                provider=provider,
                master_engagement_store=master_store,
            )
            _, reports = _run(
                _spawn_and_collect(tool, supervisor, _params("task A", "task B"))
            )

        self.assertTrue(reports.success)
        self.assertIn("found A", reports.output)
        self.assertIn("found B", reports.output)
        self.assertEqual(reports.metadata["agent_ids"], ["a1", "a2"])
        self.assertEqual(len(reports.metadata["reports"]), 2)
        self.assertFalse(reports.metadata["any_stuck"])

    def test_agent_engagement_records_delegate_call_id(self):
        provider = _provider_per_call([_report_response("completed", "found A")])
        with tempfile.TemporaryDirectory() as d:
            master_store = EngagementStore(store_dir=Path(d))
            master_store.start_engagement(
                mode="audit", model="test", verbosity="standard", approval_mode="normal"
            )
            tool, supervisor = _make_tool(
                master_tools=[_NoopTool("read")],
                provider=provider,
                master_engagement_store=master_store,
            )
            _, reports = _run(
                _spawn_and_collect(
                    tool, supervisor, _params("task A"), call_id="delegate-call-123"
                )
            )
            engagement_id = reports.metadata["reports"][0]["engagement_id"]
            loaded = master_store.load_engagement(engagement_id)

        self.assertTrue(reports.success)
        self.assertEqual(loaded.metadata.parent_call_id, "delegate-call-123")

    def test_max_iterations_cap_passed_to_agent_runner(self):
        provider = MagicMock()
        provider.model = "test"
        provider.complete = AsyncMock(
            return_value=LLMResponse(
                content="",
                model="test",
                tool_calls=[ToolCall(tool_name="read", parameters={}, call_id="c")],
            )
        )
        provider.get_max_output_tokens = AsyncMock(return_value=2048)
        provider.get_max_context_tokens = AsyncMock(return_value=100_000)
        tool, supervisor = _make_tool(
            master_tools=[_NoopTool("read")],
            provider=provider,
            max_iterations=2,
        )

        _, reports = _run(_spawn_and_collect(tool, supervisor, _params("loop")))

        self.assertFalse(reports.success)
        self.assertEqual(provider.complete.await_count, 2)

    def test_one_stuck_agent_marks_result_failure_but_returns_all(self):
        provider = _provider_per_call(
            [
                _report_response("completed", "found A"),
                _report_response("stuck", "blocked"),
            ]
        )
        tool, supervisor = _make_tool(provider=provider)
        _, reports = _run(
            _spawn_and_collect(tool, supervisor, _params("task A", "task B"))
        )

        self.assertFalse(reports.success)
        self.assertTrue(reports.metadata["any_stuck"])
        self.assertEqual(len(reports.metadata["reports"]), 2)
        self.assertIn("found A", reports.output)
        self.assertIn("blocked", reports.output)

    def test_crashing_agent_becomes_stuck_report_without_aborting_siblings(self):
        provider = MagicMock()
        provider.model = "test"
        provider.get_max_output_tokens = AsyncMock(return_value=2048)
        provider.get_max_context_tokens = AsyncMock(return_value=100_000)

        completion_counter = {"n": 0}

        async def fake_complete(**kwargs):
            completion_counter["n"] += 1
            # First agent: raises; second agent: reports completed.
            if completion_counter["n"] == 1:
                raise RuntimeError("simulated agent crash")
            return _report_response("completed", "second agent OK")

        provider.complete = fake_complete

        tool, supervisor = _make_tool(provider=provider)
        _, reports = _run(_spawn_and_collect(tool, supervisor, _params("boom", "ok")))

        entries = reports.metadata["reports"]
        self.assertEqual(len(entries), 2)
        statuses = {r["status"] for r in entries}
        self.assertIn("stuck", statuses)
        self.assertIn("completed", statuses)


class ReviewGateWiringTest(unittest.TestCase):
    """Every agent gets an approval strategy that can escalate to the operator."""

    def _build_runner(self, tool: SpawnAgentTool, *, depth: int = 1):
        session = AgentSession(id="a0", agent_run_id="run", profile="recon", task="t")
        return tool._build_runner(
            AgentTaskSpec(agent_type="recon", instruction="a task"),
            target_depth=depth,
            provider=MagicMock(),
            session=session,
            workspace=None,
        )

    def test_the_runner_gets_a_supervised_strategy_bound_to_its_session(self):
        gate = MagicMock()
        tool, _ = _make_tool(provider=MagicMock(), review_gate=gate)

        runner = self._build_runner(tool)

        self.assertIsInstance(runner.approval, SupervisedAgentApproval)
        self.assertIs(runner.approval._gate, gate)
        self.assertIs(runner.approval._session, runner.session)

    def test_without_a_gate_the_strategy_simply_auto_approves(self):
        tool, _ = _make_tool(provider=MagicMock())

        runner = self._build_runner(tool)

        self.assertIsNone(runner.approval._gate)

    def test_a_nested_agent_is_reviewable_too(self):
        """It is a session in the supervisor like any other, so it can be attached."""
        gate = MagicMock()
        tool, _ = _make_tool(provider=MagicMock(), review_gate=gate)

        runner = self._build_runner(tool)
        nested = [t for t in runner.tools if t.name == SPAWN_TOOL_NAME][0]

        self.assertIs(nested._review_gate, gate)

    def test_the_runner_strategy_carries_the_deny_rules(self):
        deny_rules = MagicMock()
        tool, _ = _make_tool(provider=MagicMock(), deny_rules=deny_rules)

        runner = self._build_runner(tool)

        self.assertIs(runner.approval._deny_rules, deny_rules)

    def test_a_nested_agent_is_bound_by_the_deny_rules_too(self):
        deny_rules = MagicMock()
        tool, _ = _make_tool(provider=MagicMock(), deny_rules=deny_rules)

        runner = self._build_runner(tool)
        nested = [t for t in runner.tools if t.name == SPAWN_TOOL_NAME][0]

        self.assertIs(nested._deny_rules, deny_rules)


class SkillCompatibilityTest(unittest.TestCase):
    """Skills are checked against the tools of whoever looks them up."""

    def test_an_agent_is_told_about_tools_only_the_master_has(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "web").mkdir()
            (Path(tmp) / "web" / "SKILL.md").write_text(
                "---\nname: web\ndescription: d\nallowed-tools: read http\n---\n\nBody.\n",
                encoding="utf-8",
            )
            manager = SkillManager(skills_dir=tmp)
        master_tools: List[BaseTool] = [_NoopTool("read"), _NoopTool("http")]
        master_skill = SkillTool(
            manager, tool_names=lambda: {tool.name for tool in master_tools}
        )
        master_tools.append(master_skill)
        master, _ = _make_tool(provider=MagicMock(), master_tools=master_tools)

        def build(delegate: SpawnAgentTool, profile: str, depth: int):
            return delegate._build_runner(
                AgentTaskSpec(agent_type=profile, instruction="t"),
                target_depth=depth,
                provider=MagicMock(),
                session=AgentSession(
                    id="a0", agent_run_id="run", profile=profile, task="t"
                ),
                workspace=None,
            )

        def missing(tools: List[BaseTool]) -> bool:
            (skill,) = [tool for tool in tools if isinstance(tool, SkillTool)]
            loaded = _run(skill.run(SkillToolParams(action="load", skill_id="web")))
            return "Tools Kerkov does not have: http" in loaded.output

        recon = build(master, "recon", 1)
        (nested,) = [t for t in recon.tools if isinstance(t, SpawnAgentTool)]
        self.assertFalse(missing(recon.tools))
        self.assertTrue(missing(build(master, "analysis", 1).tools))
        self.assertTrue(missing(build(nested, "analysis", 2).tools))
        self.assertFalse(missing(master_tools))


class NestedDelegationTest(unittest.TestCase):
    """A nested `delegate` blocks — `agent_wait` is a master tool only."""

    def _nested_tool(self, master_tool: SpawnAgentTool) -> SpawnAgentTool:
        """Pull the `delegate` an agent would actually receive out of its runner."""
        session = AgentSession(id="a0", agent_run_id="run", profile="recon", task="t")
        runner = master_tool._build_runner(
            AgentTaskSpec(agent_type="recon", instruction="parent task"),
            target_depth=1,
            provider=master_tool._provider_getter(),
            session=session,
            workspace=None,
        )
        nested = [t for t in runner.tools if t.name == SPAWN_TOOL_NAME]
        self.assertEqual(len(nested), 1, "agent should receive exactly one delegate")
        return nested[0]

    def test_the_delegate_an_agent_receives_is_not_detached(self):
        master_tool, _ = _make_tool(provider=MagicMock())
        nested = self._nested_tool(master_tool)

        self.assertFalse(nested._detached)
        self.assertNotIn("agent_wait", nested.description)
        self.assertIn("once they have all finished", nested.description)

    def test_the_nested_delegate_tells_the_agent_to_work_first(self):
        """Part B: the agent's `delegate` restrains reflex fan-out."""
        master_tool, _ = _make_tool(provider=MagicMock())
        nested = self._nested_tool(master_tool)

        self.assertIn("Start the task yourself first", nested.description)
        self.assertIn("never as your first action", nested.description)
        # The master's own (detached) description must NOT carry the restraint
        # — Part A pushes the master toward delegating, Part B holds agents
        # back, and the two surfaces are tuned independently.
        self.assertNotIn("Start the task yourself first", master_tool.description)

    def test_an_agent_gets_its_children_findings_back_from_the_call(self):
        provider = _provider_per_call([_report_response("completed", "child found X")])
        master_tool, supervisor = _make_tool(provider=provider)
        nested = self._nested_tool(master_tool)

        result = _run(nested.run(_params("child task")))

        self.assertTrue(result.success)
        self.assertIn("child found X", result.output)
        self.assertIn("FINDINGS", result.output)
        self.assertNotIn("detached", result.metadata)
        # Nothing is left for the master's turn boundary to pick up.
        self.assertEqual(supervisor.drain_finished_reports(), [])

    def test_a_nested_collect_does_not_consume_the_masters_reports(self):
        """The parent's wait is scoped to its own ids, not everything pending."""
        provider = _provider_per_call(
            [
                _report_response("completed", "master agent finding"),
                _report_response("completed", "child finding"),
            ]
        )
        master_tool, supervisor = _make_tool(provider=provider)
        nested = self._nested_tool(master_tool)

        async def scenario():
            await master_tool.run(_params("master task"))
            nested_result = await nested.run(_params("child task"))
            return nested_result, supervisor.drain_finished_reports()

        nested_result, drained = _run(scenario())

        self.assertIn("child finding", nested_result.output)
        self.assertNotIn("master agent finding", nested_result.output)
        # The master's own agent is still its to collect.
        self.assertEqual([s.id for s, _ in drained], ["a1"])

    def test_a_cancelled_parent_takes_its_children_down_with_it(self) -> None:
        started = asyncio.Event()

        async def blocked_complete(**kwargs) -> LLMResponse:
            started.set()
            await asyncio.Event().wait()
            return _report_response()

        provider = MagicMock()
        provider.model = "test"
        provider.complete = blocked_complete
        provider.get_max_output_tokens = AsyncMock(return_value=2048)
        provider.get_max_context_tokens = AsyncMock(return_value=100_000)

        master_tool, supervisor = _make_tool(provider=provider)
        nested = self._nested_tool(master_tool)

        async def scenario() -> List[AgentSession]:
            parent = asyncio.create_task(nested.run(_params("child task")))
            await started.wait()
            parent.cancel()
            await asyncio.wait({parent})
            self.assertTrue(parent.cancelled())
            # Cancellation is requested, not awaited, by the collect path.
            await asyncio.gather(
                *(s.task_handle for s in supervisor.list()), return_exceptions=True
            )
            return supervisor.list()

        sessions = _run(asyncio.wait_for(scenario(), timeout=5))

        self.assertTrue(sessions)
        for session in sessions:
            self.assertEqual(session.state, AgentState.CANCELLED)


def _child_params(agent_type: str, allowed_tools=None) -> SpawnAgentParams:
    task = {"agent_type": agent_type, "instruction": "child", "success_criteria": ""}
    if allowed_tools is not None:
        task["allowed_tools"] = allowed_tools
    return SpawnAgentParams(tasks=[task])


class NestedToolInheritanceTest(unittest.TestCase):
    """A child is bounded by its parent: a whitelist caps the whole subtree."""

    POOL = ["read", "write", "http", "exec", "zap", "recall"]

    def _nested_tool(
        self,
        parent: SpawnAgentTool,
        profile: str,
        *,
        allowed_tools=None,
        depth: int = 1,
    ) -> SpawnAgentTool:
        session = AgentSession(id="a0", agent_run_id="run", profile=profile, task="t")
        runner = parent._build_runner(
            AgentTaskSpec(
                agent_type=profile, instruction="parent", allowed_tools=allowed_tools
            ),
            target_depth=depth,
            provider=MagicMock(),
            session=session,
            workspace=None,
        )
        return next(t for t in runner.tools if t.name == SPAWN_TOOL_NAME)

    def _master(self, pool=None) -> SpawnAgentTool:
        names = self.POOL if pool is None else pool
        tool, _ = _make_tool(
            provider=MagicMock(),
            master_tools=[_NoopTool(n) for n in names],
            registry=AgentRegistry(max_depth=3, max_total=10),
        )
        return tool

    def test_the_nested_pool_is_the_parents_own_tools(self):
        nested = self._nested_tool(self._master(), "recon")

        self.assertEqual(
            sorted(t.name for t in nested._master_tools),
            ["exec", "http", "read", "recall"],
        )

    def test_a_wider_child_profile_gets_only_what_the_parent_holds(self):
        """An `exploit` child of a `recon` agent gets neither `write` nor `zap`."""
        nested = self._nested_tool(self._master(), "recon")
        grandchild = self._nested_tool(nested, "exploit", depth=2)

        self.assertIsNone(nested.validate_params(_child_params("exploit")))
        self.assertEqual(
            sorted(t.name for t in grandchild._master_tools),
            ["exec", "http", "read", "recall"],
        )

    def test_a_narrowed_parent_hands_down_its_narrowed_set(self):
        nested = self._nested_tool(self._master(), "general", allowed_tools=["read"])

        self.assertEqual([t.name for t in nested._master_tools], ["read"])

    def test_a_child_cannot_be_granted_a_tool_the_parent_lacks(self):
        nested = self._nested_tool(self._master(), "recon")

        error = nested.validate_params(_child_params("exploit", ["read", "write"]))

        self.assertIn("Task 0", error)
        self.assertIn("you do not hold: write", error)

    def test_report_may_still_be_named_for_a_nested_child(self):
        nested = self._nested_tool(self._master(), "recon")

        self.assertIsNone(
            nested.validate_params(_child_params("exploit", ["read", REPORT_TOOL_NAME]))
        )

    def test_a_child_profile_sharing_no_tools_is_rejected(self):
        nested = self._nested_tool(self._master(["exec", "write"]), "analysis")

        error = nested.validate_params(_child_params("exploit"))

        self.assertIn("shares no tools with yours", error)

    def test_the_master_level_is_unchanged(self):
        """The master's pool is the operator's own; no inheritance rule applies."""
        master = self._master(["exec", "write", "read"])

        self.assertIsNone(master.validate_params(_child_params("analysis")))


class _OutputTool(BaseTool):
    """Tool with distinctive output, so ingested artifacts are identifiable."""

    def __init__(self, name: str, output: str) -> None:
        super().__init__(name, "emit fixed output")
        self._output = output

    def get_params_class(self):
        return _NoopParams

    async def run(self, toolParams) -> ToolResult:
        return ToolResult(success=True, output=self._output)

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams):
        return None


def _tool_then_report(tool_name: str) -> List[LLMResponse]:
    return [
        LLMResponse(
            content="",
            model="test",
            tool_calls=[
                ToolCall(tool_name=tool_name, parameters={}, call_id="t1"),
            ],
        ),
        _report_response("completed", "found a web server"),
    ]


class AgentKnowledgeBaseTest(unittest.TestCase):
    """An agent's raw output must be recallable by the master that spawned it."""

    def test_research_and_its_children_do_not_receive_the_shared_ledger(self):
        kb = MagicMock(spec=EngagementKnowledgeBase)
        tool, _ = _make_tool(
            master_tools=[_NoopTool(n) for n in ("skill_lookup", "recall", "ledger")],
            knowledge_base_getter=lambda: kb,
        )

        def build(spawn: SpawnAgentTool, profile: str, depth: int):
            return spawn._build_runner(
                AgentTaskSpec(agent_type=profile, instruction="check documentation"),
                target_depth=depth,
                provider=MagicMock(),
                session=AgentSession(
                    id="a1", agent_run_id="run", profile=profile, task="t"
                ),
                workspace=None,
            )

        research = build(tool, "research", 1)
        nested = next(t for t in research.tools if isinstance(t, SpawnAgentTool))
        for runner in (research, build(nested, "analysis", 2)):
            self.assertIs(runner.knowledge_base, kb)
            self.assertIsNone(runner._findings_ledger)
            self.assertTrue(
                {"ledger", "recall"}.isdisjoint(t.name for t in runner.tools)
            )
        self.assertIsNotNone(build(tool, "analysis", 1)._findings_ledger)

    def test_agent_output_is_written_to_the_masters_knowledge_base(self):
        provider = _provider_per_call(_tool_then_report("read"))
        with tempfile.TemporaryDirectory() as d:
            store_dir = Path(d)
            master_store = EngagementStore(store_dir=store_dir)
            master_id = master_store.start_engagement(
                mode="audit",
                model="test",
                verbosity="standard",
                approval_mode="normal",
            )
            kb = EngagementKnowledgeBase(master_id, store_dir)
            tool, supervisor = _make_tool(
                master_tools=[
                    _OutputTool("read", "Apache Tomcat 9.0.30 on 10.10.10.5"),
                ],
                provider=provider,
                master_engagement_store=master_store,
                knowledge_base_getter=lambda: kb,
            )
            try:
                _, reports = _run(
                    _spawn_and_collect(tool, supervisor, _params("enumerate"))
                )
                agent_id = reports.metadata["reports"][0]["engagement_id"]

                hits = _run(kb.search("9.0.30"))

                self.assertTrue(reports.success)
                self.assertEqual(len(hits), 1)
                # Stored under the agent's engagement id, inside the master's
                # file — which is what makes the drill-down possible.
                self.assertEqual(hits[0].engagement_id, agent_id)
                self.assertEqual(hits[0].agent_type, "recon")

                # The engagement id the master reads off the report is the one
                # that filters recall to that agent's work.
                self.assertIn(f"engagement: {agent_id}", reports.output)
                scoped = _run(kb.search("9.0.30", engagement_id=agent_id))
                self.assertEqual(len(scoped), 1)

                # No private per-agent database was created.
                self.assertTrue(kb_path_for(store_dir, master_id).exists())
                self.assertFalse(kb_path_for(store_dir, agent_id).exists())
            finally:
                kb.close()

    def test_a_spawned_agent_can_call_recall(self):
        # `recall` reaches an agent only if its profile whitelists the name;
        # otherwise the call comes back "tool not found" and the agent re-runs
        # work the store already holds.
        provider = _provider_per_call(
            [
                LLMResponse(
                    content="",
                    model="test",
                    tool_calls=[
                        ToolCall(
                            tool_name="recall",
                            parameters={"query": "tomcat"},
                            call_id="t1",
                        )
                    ],
                ),
                _report_response("completed", "already enumerated"),
            ]
        )
        with tempfile.TemporaryDirectory() as d:
            store_dir = Path(d)
            master_store = EngagementStore(store_dir=store_dir)
            master_id = master_store.start_engagement(
                mode="audit",
                model="test",
                verbosity="standard",
                approval_mode="normal",
            )
            kb = EngagementKnowledgeBase(master_id, store_dir)
            _run(
                kb.add_artifact(
                    engagement_id=master_id,
                    body="Apache Tomcat 9.0.30 on 10.10.10.5",
                    kind=ArtifactKind.TOOL_OUTPUT,
                    source="exec",
                    title="exec: nmap 10.10.10.5",
                )
            )
            tool, supervisor = _make_tool(
                master_tools=[RecallTool(lambda: kb)],
                provider=provider,
                master_engagement_store=master_store,
                knowledge_base_getter=lambda: kb,
            )
            try:
                _, reports = _run(
                    _spawn_and_collect(tool, supervisor, _params("check what we know"))
                )
                agent_id = reports.metadata["reports"][0]["engagement_id"]
                transcript = master_store.load_engagement(agent_id)

                self.assertTrue(reports.success)
                tool_messages = [m for m in transcript.messages if m.role == "tool"]
                self.assertTrue(
                    any("Apache Tomcat 9.0.30" in m.content for m in tool_messages),
                    f"recall did not reach the agent: {tool_messages}",
                )
            finally:
                kb.close()

    def test_agents_run_without_a_knowledge_base_when_none_is_supplied(self):
        provider = _provider_per_call(_tool_then_report("read"))
        with tempfile.TemporaryDirectory() as d:
            store_dir = Path(d)
            master_store = EngagementStore(store_dir=store_dir)
            master_store.start_engagement(
                mode="audit",
                model="test",
                verbosity="standard",
                approval_mode="normal",
            )
            tool, supervisor = _make_tool(
                master_tools=[_OutputTool("read", "output")],
                provider=provider,
                master_engagement_store=master_store,
            )
            _, reports = _run(
                _spawn_and_collect(tool, supervisor, _params("enumerate"))
            )

            self.assertTrue(reports.success)
            self.assertEqual(list(store_dir.glob("*.kb.sqlite")), [])


class ProviderGetterTest(unittest.TestCase):
    def test_prestart_cancellation_without_parent_store_does_not_persist(self):
        provider = _provider_per_call([])
        tool, supervisor = _make_tool(provider=provider)
        supervisor._cancel_grace = 0

        async def scenario():
            await tool.run(_params("do"))
            await supervisor.cancel_all()

        with patch("kerkov.agents.agent_tool.EngagementStore") as store:
            _run(scenario())

        store.return_value.start_engagement.assert_not_called()
        store.return_value.record_run_outcome.assert_not_called()
        session = supervisor.list()[0]
        self.assertIsNone(session.started_at)
        self.assertEqual(session.state, AgentState.CANCELLED)
        self.assertIsNone(session.engagement_id)
        self.assertIsNone(session.report.engagement_id)

    def test_fork_failure_without_parent_store_does_not_create_engagement(self):
        provider = _provider_per_call([])
        tool, supervisor = _make_tool(provider=provider)
        provider.fork.side_effect = ValueError("Unavailable model")

        with patch("kerkov.agents.agent_tool.EngagementStore") as store:
            _, reports = _run(_spawn_and_collect(tool, supervisor, _params("do")))

        store.assert_not_called()
        session = supervisor.list()[0]
        self.assertEqual(session.state, AgentState.FAILED)
        self.assertIsNone(session.engagement_id)
        self.assertIsNone(session.report.engagement_id)
        self.assertIn("Unavailable model", reports.output)

    def test_run_without_provider_returns_failure(self):
        tool, _ = _make_tool(provider=None)
        result = _run(tool.run(_params("do")))
        self.assertFalse(result.success)
        self.assertIn("No LLM provider", result.error)


class UnattendedSearchTest(unittest.TestCase):
    def test_an_agent_search_without_a_key_never_prompts_the_operator(self) -> None:
        prompt = AsyncMock(return_value=None)
        search = WebSearchTool(
            config=ConfigManager(SEARCH_PROVIDER="tavily", SEARCH_API_KEY=None),
            credentials=CredentialManager(
                environment={}, persistent_store=MemorySecretStore()
            ),
            credential_prompt=prompt,
        )
        call = ToolCall(
            tool_name="web_search", parameters={"query": "latest cve"}, call_id="s"
        )
        provider = _provider_per_call(
            [
                LLMResponse(content="", model="test", tool_calls=[call]),
                _report_response(),
            ]
        )
        tool, supervisor = _make_tool(provider=provider, master_tools=[search])
        params = SpawnAgentParams(
            tasks=[AgentTaskSpec(agent_type="research", instruction="find CVEs")]
        )

        _run(_spawn_and_collect(tool, supervisor, params))

        prompt.assert_not_awaited()
        self.assertIn("/auth set tavily", str(provider.complete.await_args))


class DisabledToolSpawnTest(unittest.TestCase):
    def _tool(self) -> SpawnAgentTool:
        registry = AgentRegistry(max_depth=2, max_total=10)
        return SpawnAgentTool(
            agent_manager=_agent_manager(),
            master_tools=[_NoopTool("read")],
            provider_getter=lambda: None,
            registry=registry,
            supervisor=AgentSupervisor(registry),
            disabled_tools={"exec", "container_lifecycle"},
        )

    def _validate(self, **task: object) -> Optional[str]:
        return self._tool().validate_params(
            SpawnAgentParams(tasks=[AgentTaskSpec(instruction="x", **task)])
        )

    def test_profile_naming_a_disabled_tool_still_spawns(self) -> None:
        self.assertIsNone(self._validate(agent_type="recon"))
        notice = self._tool()._disabled_notice(
            [AgentTaskSpec(agent_type="recon", instruction="x")]
        )
        self.assertIn("disabled by configuration: exec.", notice)

    def test_task_with_only_disabled_tools_is_rejected(self) -> None:
        error = self._validate(agent_type="recon", allowed_tools=["exec"])
        self.assertIn("disabled by configuration: exec", error or "")

    def test_profile_that_needs_a_disabled_tool_is_rejected(self) -> None:
        error = self._validate(agent_type="container-operator")
        self.assertIn("'container_lifecycle' is disabled", error or "")

    def test_profile_whose_agent_would_lack_its_required_tool_is_rejected(
        self,
    ) -> None:
        """Narrowing it away, or a pool without it, leaves the agent pointless."""
        registry = AgentRegistry(max_depth=1, max_total=10)
        tool = SpawnAgentTool(
            agent_manager=_agent_manager(),
            master_tools=[_NoopTool("read"), _NoopTool("container_lifecycle")],
            provider_getter=lambda: MagicMock(),
            registry=registry,
            supervisor=AgentSupervisor(registry),
        )
        params = SpawnAgentParams(
            tasks=[
                AgentTaskSpec(
                    agent_type="container-operator",
                    instruction="x",
                    allowed_tools=["read"],
                )
            ]
        )

        result = _run(tool.execute(params.model_dump(), call_id="c1"))

        self.assertFalse(result.success)
        self.assertIn("needs 'container_lifecycle'", result.error)
        self.assertEqual(registry.total_spawned, 0)
        self.assertIsNone(
            tool.validate_params(
                SpawnAgentParams(
                    tasks=[
                        AgentTaskSpec(agent_type="container-operator", instruction="x")
                    ]
                )
            )
        )

    def test_task_whose_tools_the_session_lacks_spends_no_spawn(self) -> None:
        """Execution off, the knowledge base off (no `recall`) and depth 1."""
        registry = AgentRegistry(max_depth=1, max_total=10)
        tool = SpawnAgentTool(
            agent_manager=_agent_manager(),
            master_tools=[_NoopTool("read")],
            provider_getter=lambda: MagicMock(),
            registry=registry,
            supervisor=AgentSupervisor(registry),
            disabled_tools={"exec"},
        )
        params = SpawnAgentParams(
            tasks=[
                AgentTaskSpec(
                    agent_type="general",
                    instruction="x",
                    allowed_tools=["exec", "recall"],
                )
            ]
        )

        result = _run(tool.execute(params.model_dump(), call_id="c1"))

        self.assertFalse(result.success)
        self.assertIn("none of the tools it would use is available", result.error)
        self.assertIn("exec disabled by configuration", result.error)
        self.assertEqual(registry.total_spawned, 0)


if __name__ == "__main__":
    unittest.main()


class _PromptingTool(_NoopTool):
    """Stands in for an untrusted MCP server's tool."""

    prompts_every_call = True


_MCP_PROFILE = """---
name: mcp-operator
description: Uses MCP servers.
allowed_tools:
  - read
  - mcp__burp__*
  - mcp__intel__lookup
---

Use the MCP tools.
"""


class McpAccessTest(unittest.TestCase):
    """Profiles grant MCP tools by name or by server; untrusted ones never land."""

    def setUp(self):
        self.master_tools = [
            _NoopTool("read"),
            _NoopTool("exec"),
            _NoopTool("mcp__burp__scan"),
            _NoopTool("mcp__burp__crawl"),
            _NoopTool("mcp__burpsuite__scan"),
            _PromptingTool("mcp__intel__lookup"),
        ]
        self.tool, _ = _make_tool(provider=MagicMock(), master_tools=self.master_tools)
        with tempfile.TemporaryDirectory() as d:
            profile_dir = Path(d) / "mcp-operator"
            profile_dir.mkdir()
            (profile_dir / "AGENT.md").write_text(_MCP_PROFILE, encoding="utf-8")
            self.tool._agent_manager = AgentManager(agents_dir=d)

    def _tool_names(self, allowed_tools=None):
        session = AgentSession(
            id="a0", agent_run_id="run", profile="mcp-operator", task="t"
        )
        runner = self.tool._build_runner(
            AgentTaskSpec(
                agent_type="mcp-operator",
                instruction="a task",
                allowed_tools=allowed_tools,
            ),
            target_depth=2,
            provider=MagicMock(),
            session=session,
            workspace=None,
        )
        return sorted(t.name for t in runner.tools if t.name != REPORT_TOOL_NAME)

    def test_a_server_grant_covers_that_server_only_and_prompting_tools_are_withheld(
        self,
    ):
        with self.assertLogs("SpawnAgentTool", level="WARNING") as logs:
            names = self._tool_names()

        self.assertEqual(names, ["mcp__burp__crawl", "mcp__burp__scan", "read"])
        self.assertIn("mcp__intel__lookup", logs.output[0])

    def test_a_spawn_may_narrow_a_server_grant_to_one_tool(self):
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "mcp-operator",
                    "instruction": "scan",
                    "success_criteria": "",
                    "allowed_tools": ["mcp__burp__scan"],
                }
            ]
        )

        self.assertIsNone(self.tool.validate_params(params))
        self.assertEqual(self._tool_names(["mcp__burp__scan"]), ["mcp__burp__scan"])

    def test_a_spawn_cannot_widen_past_the_profile(self):
        params = SpawnAgentParams(
            tasks=[
                {
                    "agent_type": "mcp-operator",
                    "instruction": "scan",
                    "success_criteria": "",
                    "allowed_tools": ["mcp__burpsuite__scan"],
                }
            ]
        )

        error = self.tool.validate_params(params)

        self.assertIn("mcp__burpsuite__scan", error)


class ToolGrantTest(unittest.TestCase):
    def test_exact_names_and_server_wildcards(self):
        self.assertTrue(tool_grant_matches("read", "read"))
        self.assertTrue(tool_grant_matches("mcp__burp__*", "mcp__burp__scan"))
        self.assertTrue(tool_grant_matches("mcp__a_b__*", "mcp__a_b__x_1a2b3c4d"))
        self.assertFalse(tool_grant_matches("mcp__burp__*", "mcp__burpsuite__scan"))
        self.assertFalse(tool_grant_matches("mcp__*", "mcp__burp__scan"))
        self.assertFalse(tool_grant_matches("re*", "read"))
