"""Tests for the Django web runtime adapter."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import Field

from kerkov.agents.agent_tool import SpawnAgentTool
from kerkov.context.context_compactor import ContextCompactor
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager
from kerkov.core.process.session_registry import SessionRegistry
from kerkov.core.process.supervisor import ProcessSupervisor
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import ApprovalRule, ApprovalRulesEngine
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider, ProviderAPIError
from kerkov.providers.ollama_provider import OllamaProvider
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.browser import BrowserTool
from kerkov.tools.exec_tool import ExecMode, ExecStdio, ExecTool, ExecToolParams
from kerkov.tools.http_tool import HTTPTool
from kerkov.tools.process_tool import ProcessTool
from kerkov.tools.write_tool import WriteTool
from kerkov.web.runtime.approval import WebApprovalController, WebApprovalStrategy
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession

# Only a hang should reach this; a busy machine can take seconds per event.
EVENT_TIMEOUT_SECONDS = 30.0


class _FakeProvider(BaseLLMProvider):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(api_key="test", model="fake-model")
        self.responses = responses
        self.requests: list[list[Message]] = []

    async def complete(
        self,
        messages: list[Message],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[list[BaseTool]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        reasoning_effort: Optional[ReasoningEffort] = None,
    ) -> LLMResponse:
        self.requests.append(messages)
        return self.responses.pop(0)

    def validate_connection(self) -> bool:
        return True

    def list_models(self) -> list[str]:
        return [self.model]

    async def get_max_context_tokens(self) -> Optional[int]:
        return 100_000

    async def get_max_output_tokens(self) -> Optional[int]:
        return 2048


class _EchoParams(ToolParams):
    text: str = Field(default="")


class _EchoTool(BaseTool):
    def __init__(self) -> None:
        super().__init__("echo", "echo text")

    def get_params_class(self):
        return _EchoParams

    def approval_scope(self, params):
        return ApprovalScope.exact_only()

    def validate_params(self, toolParams: _EchoParams) -> Optional[str]:
        return None

    async def run(self, toolParams: _EchoParams) -> ToolResult:
        return ToolResult(success=True, output=f"echo:{toolParams.text}")


def _config(tmp_path: Path, *, execution_enabled: bool = False) -> ConfigManager:
    return ConfigManager(
        GOOGLE_API_KEY="test",
        EXECUTION_ENABLED=execution_enabled,
        WORKSPACE_DIR=str(tmp_path / "workspaces"),
        USER_APPROVALS_PATH=str(tmp_path / "approvals.yaml"),
        HTTP_PROFILES_PATH=str(tmp_path / "missing-http-profiles.yaml"),
    )


async def _collect_until(
    bus: WebEventBus,
    event_type: str,
    *,
    timeout: float = EVENT_TIMEOUT_SECONDS,
) -> list[dict]:
    events: list[dict] = []
    while True:
        event = await asyncio.wait_for(bus.next_event(), timeout=timeout)
        events.append(event)
        if event["type"] == event_type:
            return events


@pytest.mark.asyncio
async def test_update_notice_follows_ready_and_cancels_on_close(tmp_path: Path) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus, config=_config(tmp_path), provider=_FakeProvider([])
    )
    with patch("kerkov.web.runtime.session.start_update_check") as check:
        await session.initialize()
    assert any(event["type"] == "session.ready" for event in bus.drain_nowait())
    check.call_args.args[1]("Upgrade Kerkov")
    event = await bus.next_event()
    assert event["type"] == "update.available"
    assert event["payload"]["message"] == "Upgrade Kerkov"
    await session.aclose()
    check.return_value.cancel.assert_called_once_with()


@pytest.mark.asyncio
async def test_web_session_runs_real_engine_turn(tmp_path: Path) -> None:
    bus = WebEventBus()
    provider = _FakeProvider(
        [
            LLMResponse(
                content="hello from the web runtime",
                model="fake-model",
                usage=TokenUsage(prompt_tokens=5, completion_tokens=5, total_tokens=10),
            )
        ]
    )
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)

    await session.initialize()
    try:
        await session.handle_user_message("hello")
    finally:
        session.close()
    events = bus.drain_nowait()

    assert [event["type"] for event in events][0] == "session.ready"
    assert any(event["type"] == "workspace.ready" for event in events)
    assert any(
        event["type"] == "assistant.message"
        and event["payload"]["message"] == "hello from the web runtime"
        for event in events
    )
    assert [message.role for message in session.conversation_history] == [
        "system",
        "user",
        "assistant",
    ]
    assert provider.requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task,expected_model,expected_tier",
    [
        (
            {
                "agent_type": "analysis",
                "instruction": "Extract all hostnames from the supplied CSV.",
                "success_criteria": "Return each hostname once.",
                "allowed_tools": ["read"],
                "task_kind": "extract",
            },
            "fake-small",
            "small",
        ),
        (
            {
                "agent_type": "analysis",
                "instruction": "Compare the supplied monthly totals.",
                "success_criteria": "Describe the largest changes using the numbers.",
                "allowed_tools": ["read"],
                "task_kind": "analyze",
            },
            "fake-medium",
            "medium",
        ),
        (
            {"agent_type": "general", "instruction": "Review the facts"},
            "fake-large",
            "large",
        ),
    ],
)
async def test_web_delegate_uses_startup_routing_and_later_manual_selection(
    tmp_path: Path, task: dict, expected_model: str, expected_tier: str
) -> None:
    config = _config(tmp_path).model_copy(
        update={
            "agent_routing_enabled": True,
            "agent_routing_small_model": "fake-small",
            "agent_routing_medium_model": "fake-medium",
            "agent_routing_large_model": "fake-large",
        }
    )
    report = ToolCall(
        tool_name="report",
        parameters={"status": "completed", "findings": "done"},
        call_id="r1",
    )
    provider = _FakeProvider(
        [LLMResponse(content="", model="fake-model", tool_calls=[report])]
    )
    session = WebKerkovSession(WebEventBus(), config=config, provider=provider)
    await session.initialize()
    delegate = next(tool for tool in session.tools if isinstance(tool, SpawnAgentTool))
    params = {"tasks": [task]}

    try:
        assert (await delegate.execute(params)).success
        session.provider_manager.disable_agent_routing()
        assert (await delegate.execute(params)).success
        outcome = await session.agent_supervisor.wait(timeout=EVENT_TIMEOUT_SECONDS)

        assert not outcome.pending
        agents = session.agent_supervisor.list()
        assert [agent.model for agent in agents] == [expected_model, "fake-model"]
        assert [agent.routing_tier for agent in agents] == [expected_tier, "manual"]
        assert all(agent.report.status == "completed" for agent in agents)
        assert provider.model == "fake-model"
        assert provider.requests == []
    finally:
        session.close()


@pytest.mark.asyncio
async def test_web_session_waits_for_browser_tool_approval(tmp_path: Path) -> None:
    bus = WebEventBus()
    provider = _FakeProvider(
        [
            LLMResponse(
                content="",
                model="fake-model",
                tool_calls=[
                    ToolCall(
                        tool_name="echo",
                        parameters={"text": "approved"},
                        call_id="call-1",
                    )
                ],
            ),
            LLMResponse(content="done", model="fake-model"),
        ]
    )
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    session.tools = [_EchoTool()]

    await session.initialize()
    task = asyncio.create_task(session.handle_user_message("use a tool"))
    events = await _collect_until(bus, "approval.request")
    approval = events[-1]

    assert approval["payload"]["tool"] == "echo"

    assert session.resolve_approval(
        approval["payload"]["approval_id"],
        "approve",
    )
    await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)
    session.close()
    events.extend(bus.drain_nowait())

    assert any(
        event["type"] == "tool.result" and event["payload"]["success"]
        for event in events
    )
    assert any(
        event["type"] == "assistant.message" and event["payload"]["message"] == "done"
        for event in events
    )


@pytest.mark.asyncio
async def test_disconnect_denies_pending_approval_without_task_cancellation(
    tmp_path: Path,
) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=_FakeProvider([]),
    )
    task = asyncio.create_task(
        session.approval_strategy.approve(_EchoTool(), {"text": "pending"})
    )
    await _collect_until(bus, "approval.request")

    session.approvals.cancel_all()
    result = await task

    assert result.approved is False
    assert result.user_message == "Browser session disconnected before approval."


@pytest.mark.asyncio
async def test_approval_strategy_propagates_task_cancellation(tmp_path: Path) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=_FakeProvider([]),
    )
    task = asyncio.create_task(
        session.approval_strategy.approve(_EchoTool(), {"text": "pending"})
    )
    await _collect_until(bus, "approval.request")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_mode_switch_keeps_workspace_approvals_but_clears_session_grants(
    tmp_path: Path,
) -> None:
    session = WebKerkovSession(WebEventBus(), config=_config(tmp_path))
    session.provider_manager.set_provider(_FakeProvider([]))
    strategy = session.approval_strategy
    tool = _EchoTool()
    temporary = {"text": "temporary"}
    blocked = {"text": "blocked"}
    saved = {"text": "saved"}
    try:
        with patch.object(
            session.approvals, "request", return_value={"decision": "approve_save"}
        ):
            await strategy.approve(tool, temporary)
            assert strategy.permits_unprompted(tool, temporary)
            workspace = session.engagement_workspace()
            assert workspace is not None
            strategy.set_workspace(
                workspace,
                rules=[ApprovalRule(action="deny", tool="echo", params=blocked)],
            )
            await session.handle_user_message("/mode blue")
            assert strategy.denied_by_rule(tool.name, blocked)
            assert session._agent_deny_rules.denies(tool, blocked)
            assert not strategy.permits_unprompted(tool, temporary)

            await strategy.approve(tool, saved)
            rules = ApprovalRulesEngine.from_file(workspace / "approvals.yaml")
            assert rules.evaluate_call(tool, saved) == "allow"

        await session.handle_user_message("/clear")
        assert not strategy.denied_by_rule(tool.name, blocked)
        assert not strategy.permits_unprompted(tool, saved)
    finally:
        session.close()


@pytest.mark.asyncio
async def test_approve_save_survives_workspace_persistence_failure(
    tmp_path: Path,
) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=_FakeProvider([]),
    )
    session.approval_strategy.set_workspace(tmp_path)
    tool = _EchoTool()

    with patch(
        "kerkov.web.runtime.approval.append_rule_to_file",
        side_effect=OSError("disk full sentinel"),
    ):
        task = asyncio.create_task(
            session.approval_strategy.approve(tool, {"text": "approved"})
        )
        approval = (await _collect_until(bus, "approval.request"))[-1]
        assert session.resolve_approval(
            approval["payload"]["approval_id"],
            "approve_save",
        )
        result = await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)

    events = bus.drain_nowait()
    warning = next(event for event in events if event["type"] == "log.warning")

    assert result.approved is True
    assert "could not be saved" in warning["payload"]["message"]
    assert "disk full sentinel" not in warning["payload"]["message"]

    repeat = await session.approval_strategy.approve(tool, {"text": "approved"})
    assert repeat.approved is True
    assert any(event["type"] == "approval.auto" for event in bus.drain_nowait())


@pytest.mark.parametrize("decision", ["approve_save", "approve_save_broad"])
@pytest.mark.asyncio
async def test_web_save_uses_the_displayed_scope(tmp_path: Path, decision: str) -> None:
    bus = WebEventBus()
    controller = WebApprovalController(bus)
    rules = ApprovalRulesEngine()
    strategy = WebApprovalStrategy(
        bus=bus,
        controller=controller,
        rules_engine=rules,
        mode_manager=MagicMock(current=ApprovalMode.NORMAL),
    )
    strategy.set_workspace(tmp_path)
    params = {"file_path": str(tmp_path / "first.txt"), "content": "secret payload"}
    task = asyncio.create_task(strategy.approve(WriteTool(), params))
    approval = (await _collect_until(bus, "approval.request"))[-1]["payload"]
    choices = approval["allow_rule_choices"]
    assert {choice["decision"] for choice in choices} == {
        "approve_save",
        "approve_save_broad",
    }
    assert all("secret payload" not in choice["rule"] for choice in choices)
    selected = next(choice for choice in choices if choice["decision"] == decision)
    assert controller.resolve(approval["approval_id"], decision)
    assert (await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)).approved
    persisted = ApprovalRulesEngine.from_file(tmp_path / "approvals.yaml")
    assert persisted.evaluate_call(WriteTool(), params) == "allow"
    assert persisted.evaluate_call(
        WriteTool(), {**params, "file_path": str(tmp_path / "other.txt")}
    ) == ("allow" if decision == "approve_save_broad" else None)
    assert ("/*" in selected["rule"]) == (decision == "approve_save_broad")


@pytest.mark.asyncio
async def test_web_rule_denial_is_flagged_as_a_rule() -> None:
    bus = WebEventBus()
    rules = ApprovalRulesEngine(
        file_rules=[ApprovalRule(action="deny", tool="echo", params={})]
    )
    strategy = WebApprovalStrategy(
        bus=bus,
        controller=WebApprovalController(bus),
        rules_engine=rules,
        mode_manager=MagicMock(current=ApprovalMode.NORMAL),
    )

    result = await strategy.approve(_EchoTool(), {"text": "x"})

    assert result.approved is False
    assert result.denied_by_rule is True
    (event,) = bus.drain_nowait()
    assert event["payload"]["reason"] == "deny rule"


@pytest.mark.asyncio
async def test_web_rejects_save_decisions_that_were_not_offered() -> None:
    bus = WebEventBus()
    controller = WebApprovalController(bus)
    rules = ApprovalRulesEngine()
    strategy = WebApprovalStrategy(
        bus=bus,
        controller=controller,
        rules_engine=rules,
        mode_manager=MagicMock(current=ApprovalMode.NORMAL),
    )
    for tool, params, decision in (
        (_EchoTool(), {"text": "exact only"}, "approve_save_broad"),
        (HTTPTool(), {"method": "POST", "url": "https://[broken]/"}, "approve_save"),
        (
            ProcessTool(),
            {"action": "run", "session_id": "s1", "text": "id"},
            "approve_save",
        ),
    ):
        task = asyncio.create_task(strategy.approve(tool, params))
        approval = (await _collect_until(bus, "approval.request"))[-1]["payload"]
        assert decision not in {
            choice["decision"] for choice in approval["allow_rule_choices"]
        }
        assert controller.resolve(approval["approval_id"], decision)
        assert not (
            await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)
        ).approved
        assert rules.evaluate(tool.name, params) is None


def test_web_sessions_isolate_process_tools(tmp_path: Path) -> None:
    first = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=True),
        provider=_FakeProvider([]),
    )
    second = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=True),
        provider=_FakeProvider([]),
    )

    first_exec = next(tool for tool in first.tools if isinstance(tool, ExecTool))
    first_process = next(tool for tool in first.tools if isinstance(tool, ProcessTool))
    second_exec = next(tool for tool in second.tools if isinstance(tool, ExecTool))

    assert first_exec.registry is first_process.registry
    assert first_exec.supervisor is first_process.supervisor
    assert first_exec.registry is not second_exec.registry
    assert first_exec.supervisor is not second_exec.supervisor
    first_browser = next(tool for tool in first.tools if isinstance(tool, BrowserTool))
    second_browser = next(
        tool for tool in second.tools if isinstance(tool, BrowserTool)
    )
    assert first_browser is first.browser.tool
    assert first_browser.registry is not second_browser.registry


@pytest.mark.asyncio
async def test_selecting_current_mode_preserves_session_state(tmp_path: Path) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=_FakeProvider([]),
    )
    message = Message(role="user", content="keep this conversation")
    session.conversation_history = [message]
    session.token_tracker.record_usage(12, 3)
    current_mode = session.mode_manager.current_mode.mode_type.value

    await session.handle_user_message(f"/mode {current_mode}")
    events = bus.drain_nowait()

    assert session.conversation_history == [message]
    assert session.token_tracker.total_tokens == 15
    assert any(event["type"] == "mode.info" for event in events)
    assert not any(event["type"] == "mode.changed" for event in events)


@pytest.mark.asyncio
async def test_web_session_close_closes_the_knowledge_base(tmp_path: Path) -> None:
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path),
        provider=_FakeProvider([LLMResponse(content="hi", model="fake-model")]),
    )

    await session.initialize()
    await session.handle_user_message("hello")
    opened = session.knowledge_base
    session.close()

    assert opened is not None
    # The SQLite handle is released, not just dropped on the floor.
    assert opened._conn is None
    assert session.knowledge_base is None


@pytest.mark.asyncio
async def test_web_session_warns_about_settings_a_target_dotenv_could_not_set(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    config._untrusted_env_file = str(tmp_path / "target" / ".env")
    config._ignored_env_names = frozenset({"APPROVAL_MODE", "OPENROUTER_BASE_URL"})
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=config,
        provider=_FakeProvider([]),
    )

    await session.initialize()
    session.close()
    warnings = [
        event["payload"]["message"]
        for event in bus.drain_nowait()
        if event["type"] == "log.warning"
    ]

    assert warnings.count(config.ignored_env_warning()) == 1
    assert "APPROVAL_MODE, OPENROUTER_BASE_URL" in config.ignored_env_warning()


@pytest.mark.asyncio
async def test_web_session_wires_the_findings_ledger(tmp_path: Path) -> None:
    """The mode prompt tells the model to use `ledger`, so the console must have it."""
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path),
        provider=_FakeProvider([LLMResponse(content="hi", model="fake-model")]),
    )

    await session.initialize()
    await session.handle_user_message("hello")
    ledger_tool = next(t for t in session.tools if t.name == "ledger")
    result = await ledger_tool.execute(
        {"op": "add", "section": "flags", "entry": {"value": "HTB{web}"}}
    )
    session.close()

    assert result.success, result.error
    assert session.compactor is not None


@pytest.mark.asyncio
async def test_clear_closes_the_previous_engagements_knowledge_base(
    tmp_path: Path,
) -> None:
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path),
        provider=_FakeProvider(
            [
                LLMResponse(content="first", model="fake-model"),
                LLMResponse(content="second", model="fake-model"),
            ]
        ),
    )

    await session.initialize()
    await session.handle_user_message("hello")
    first = session.knowledge_base
    await session.handle_user_message("/clear")
    await session.handle_user_message("hello again")
    session.close()

    assert first is not None
    assert session.knowledge_base is not first
    assert first._conn is None


def test_web_session_close_cancels_owned_processes(tmp_path: Path) -> None:
    registry = SessionRegistry()
    supervisor = MagicMock(spec=ProcessSupervisor)
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path),
        provider=_FakeProvider([]),
        process_registry=registry,
        process_supervisor=supervisor,
    )

    session.close()

    supervisor.cancel_all.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.slow
async def test_web_session_disconnect_kills_owned_background_process(
    tmp_path: Path,
) -> None:
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=True),
        provider=_FakeProvider([]),
    )
    exec_tool = next(tool for tool in session.tools if isinstance(tool, ExecTool))
    command = f'"{sys.executable}" -c "import time; time.sleep(30)"'

    result = await exec_tool.run(
        ExecToolParams(
            command=command,
            mode=ExecMode.DAEMON,
            stdio=ExecStdio.PIPE,
        )
    )
    process_id = result.metadata["session_id"]
    assert session.process_supervisor.get_active(process_id) is not None

    session.close()
    for _ in range(100):
        if session.process_supervisor.get_active(process_id) is None:
            break
        await asyncio.sleep(0.02)

    assert session.process_supervisor.get_active(process_id) is None
    finished = session.process_registry.get_finished_session(process_id)
    assert finished is not None
    assert finished.status == "killed"


@pytest.mark.asyncio
async def test_web_session_hides_internal_exception_details(tmp_path: Path) -> None:
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=_FakeProvider([]),
    )
    session._run_engine_turn = AsyncMock(
        side_effect=RuntimeError("sentinel-secret /private/operator/path")
    )

    await session.handle_user_message("trigger failure")
    error = next(event for event in bus.drain_nowait() if event["type"] == "error")

    assert error["payload"] == {
        "detail": "The request failed. Check the server logs for details."
    }


@pytest.mark.asyncio
async def test_compliance_workflow_shares_context_without_chat_output(tmp_path):
    bus = WebEventBus()
    provider = _FakeProvider(
        [
            LLMResponse(
                content="",
                model="fake-model",
                tool_calls=[
                    ToolCall(
                        tool_name="echo",
                        parameters={"text": "host evidence"},
                        call_id="evidence-1",
                    )
                ],
            ),
            LLMResponse(
                content="Baseline checked; evidence saved.", model="fake-model"
            ),
            LLMResponse(
                content="I can use the previous assessment.", model="fake-model"
            ),
        ]
    )
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    session.tools = [_EchoTool()]
    await session.initialize()
    bus.drain_nowait()
    try:
        task = asyncio.create_task(
            session.handle_user_message(
                "Assess selected host", workflow_id="workflow-1"
            )
        )
        events = await _collect_until(bus, "approval.request")
        assert session.resolve_approval(events[-1]["payload"]["approval_id"], "approve")
        await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)
        events.extend(bus.drain_nowait())
        assert not any(
            event["type"] in {"assistant.message", "tool.start", "tool.result"}
            for event in events
        )
        workflow = [
            event["payload"] for event in events if event["type"] == "compliance.event"
        ]
        assert all(event["message_id"] == "workflow-1" for event in workflow)
        assert any(
            event["event_type"] == "tool.result" and event["payload"]["success"]
            for event in workflow
        )
        assert any(event["event_type"] == "assistant.message" for event in workflow)
        assert all(message.context_only for message in session.conversation_history[1:])
        loaded = session.engagement_store.load_engagement(
            session.engagement_store.engagement_id
        )
        assert all(message.context_only for message in loaded.messages[1:])
        await session.handle_user_message("What did that find?")
        assert any(
            "host evidence" in message.content for message in provider.requests[-1]
        )
        assert any(
            "Baseline checked" in message.content for message in provider.requests[-1]
        )
        assert not session.conversation_history[-1].context_only
        assert any(event["type"] == "assistant.message" for event in bus.drain_nowait())
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_streamed_provider_failure_is_visible_and_next_turn_can_run(tmp_path):
    from kerkov.providers.codex.provider import CodexResponseError

    provider = _FakeProvider([])
    provider.complete = AsyncMock(
        side_effect=[
            CodexResponseError(
                "Codex response failed: No tool output found for interrupted call"
            ),
            LLMResponse(content="Recovered", model="fake-model"),
        ]
    )
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        events = bus.drain_nowait()
        (error,) = [event for event in events if event["type"] == "provider.error"]
        assert error["payload"]["detail"] == (
            "The provider reported an error during the response."
        )
        assert "No tool output" not in json.dumps(events)
        await session.handle_user_message("try again")
        assert any(event["type"] == "assistant.message" for event in bus.drain_nowait())
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_provider_api_failure_shows_a_local_description_and_hint(tmp_path):
    provider = _FakeProvider([])
    provider.complete = AsyncMock(
        side_effect=ProviderAPIError(
            "Endpoint API error 401: bad key; you sent sentinel-echoed-prompt",
            status_code=401,
        )
    )
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        events = bus.drain_nowait()
        (error,) = [event for event in events if event["type"] == "provider.error"]
        detail = error["payload"]["detail"]
        assert detail.startswith("The provider returned HTTP 401 Unauthorized. ")
        assert "API key" in detail
        assert "sentinel" not in json.dumps(events)
        assert not any(event["type"] == "error" for event in events)
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_compaction_warning_omits_echoed_provider_text(tmp_path: Path) -> None:
    provider = _FakeProvider([LLMResponse(content="Complete", model="fake-model")])
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    try:
        failure = ProviderAPIError("sentinel-echoed-prompt", status_code=401)
        with (
            patch.object(ContextCompactor, "should_compact", return_value=True),
            patch.object(ContextCompactor, "compact", side_effect=failure),
        ):
            await session.handle_user_message("hello")
        events = bus.drain_nowait()
        assert any(event["type"] == "assistant.message" for event in events)
        warning = next(
            event["payload"]["message"]
            for event in events
            if event["type"] == "log.warning"
            and "Context compaction failed" in event["payload"]["message"]
        )
        assert "HTTP 401 Unauthorized" in warning
        assert "API key" in warning
        assert "sentinel" not in json.dumps(events)
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_a_provider_failure_kerkov_worded_reaches_the_browser(tmp_path):
    provider = _FakeProvider([])
    provider.complete = AsyncMock(
        side_effect=ProviderAPIError(
            "Ollama model 'm' not found. Run: ollama pull m",
            status_code=404,
            quotes_provider=False,
        )
    )
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        (error,) = [
            event for event in bus.drain_nowait() if event["type"] == "provider.error"
        ]
        assert error["payload"]["detail"] == (
            "Ollama model 'm' not found. Run: ollama pull m"
        )
    finally:
        await session.aclose()


@pytest.mark.parametrize("status_code", [403, None])
@pytest.mark.asyncio
async def test_a_codex_refusal_shows_its_next_step_without_openai_text(
    tmp_path, status_code
):
    from kerkov.providers.codex.provider import CodexAccessError

    provider = _FakeProvider([])
    provider.complete = AsyncMock(
        side_effect=CodexAccessError(
            "Codex response failed: refused sentinel-echoed-prompt",
            next_step="Run `/daybreak on` and retry.",
            status_code=status_code,
        )
    )
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        events = bus.drain_nowait()
        (error,) = [event for event in events if event["type"] == "provider.error"]
        assert error["payload"]["detail"] == (
            "OpenAI refused the request. Run `/daybreak on` and retry."
        )
        assert "sentinel" not in json.dumps(events)
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_a_kerkov_worded_codex_failure_reaches_the_browser(tmp_path):
    from kerkov.providers.codex.provider import CodexAccessError

    message = "Daybreak is not offered for m on this account. Or run `/daybreak auto`."
    provider = _FakeProvider([])
    provider.complete = AsyncMock(
        side_effect=CodexAccessError(message, quotes_provider=False)
    )
    bus = WebEventBus()
    session = WebKerkovSession(bus, config=_config(tmp_path), provider=provider)
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        (error,) = [
            event for event in bus.drain_nowait() if event["type"] == "provider.error"
        ]
        assert error["payload"]["detail"] == message
    finally:
        await session.aclose()


@pytest.mark.parametrize("status", [400, 200])
@pytest.mark.asyncio
async def test_ollama_overflow_shows_recovery_without_server_details(
    tmp_path, monkeypatch, status
):
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/show":
            return httpx.Response(
                200, json={"model_info": {"llama.context_length": 131072}}
            )
        error = "request exceeds the available context size (sentinel-detail)"
        return httpx.Response(status, text=json.dumps({"error": error}) + "\n")

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "kerkov.providers.ollama_provider.httpx.AsyncClient",
        lambda **kwargs: client_type(**kwargs, transport=httpx.MockTransport(respond)),
    )
    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path),
        provider=OllamaProvider("http://sentinel-host:11434", "m"),
    )
    await session.initialize()
    bus.drain_nowait()
    try:
        await session.handle_user_message("hello")
        events = bus.drain_nowait()
        (error,) = [event for event in events if event["type"] == "provider.error"]
        for guidance in ("32,768-token", "OLLAMA_NUM_CTX", "larger", "/clear"):
            assert guidance in error["payload"]["detail"]
        assert not any(event["type"] == "error" for event in events)
        assert "sentinel" not in json.dumps(events)
    finally:
        await session.aclose()


class _PerCallEchoTool(_EchoTool):
    prompts_every_call = True


@pytest.mark.parametrize(
    ("mode", "rules"),
    [
        (ApprovalMode.PERMISSIVE, []),
        (ApprovalMode.NORMAL, [ApprovalRule(action="allow", tool="echo", params={})]),
    ],
)
@pytest.mark.asyncio
async def test_web_per_call_tools_prompt_despite_allow_rules_and_mode(
    mode: ApprovalMode, rules: list
) -> None:
    bus = WebEventBus()
    controller = WebApprovalController(bus)
    strategy = WebApprovalStrategy(
        bus=bus,
        controller=controller,
        rules_engine=ApprovalRulesEngine(file_rules=rules),
        mode_manager=MagicMock(current=mode),
    )
    task = asyncio.create_task(strategy.approve(_PerCallEchoTool(), {"text": "x"}))
    approval = (await _collect_until(bus, "approval.request"))[-1]["payload"]
    assert controller.resolve(approval["approval_id"], "deny")
    assert not (await asyncio.wait_for(task, timeout=EVENT_TIMEOUT_SECONDS)).approved
