"""The TUI host end to end: real engine turns rendered through the app."""

import asyncio
import contextlib
import signal
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Coroutine, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

from pydantic import Field

from kerkov.agents.agent_runner import AgentRunner
from kerkov.agents.agent_session import AgentSession, AgentState
from kerkov.agents.agent_supervisor import AgentSpawnSpec
from kerkov.agents.models import AgentRunReport
from kerkov.cli.input_parser import GeneralMessage
from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.run_workspace import get_current_workspace
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.modes import ModeType
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.base_provider import BaseLLMProvider
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import ConfirmDialog
from kerkov.tui.launch import TuiLaunchOptions, build_host
from kerkov.tui.runtime.host import TuiHost
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ToolRow,
    ToolState,
    TurnFooterRow,
    UserRow,
)
from kerkov.tui.widgets.approval import ApprovalPrompt
from kerkov.tui.widgets.rows import AssistantMessageRow
from kerkov.tui.widgets.tools.registry import ToolWidget


class _ScriptedProvider(BaseLLMProvider):
    """Plays back responses, streaming each one's text in two deltas."""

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
        self.requests.append(list(messages))
        response = self.responses.pop(0)
        if on_delta is not None and response.content:
            half = len(response.content) // 2
            on_delta(response.content[:half])
            on_delta(response.content[half:])
        return response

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


def _usage(out: int) -> TokenUsage:
    return TokenUsage(prompt_tokens=10, completion_tokens=out, total_tokens=10 + out)


@contextlib.contextmanager
def _isolated(tmp: Path, kb: bool = False) -> Iterator[ConfigManager]:
    config = ConfigManager(
        GOOGLE_API_KEY="test",
        MCP_ENABLED=False,
        KB_ENABLED=kb,
        KB_EMBEDDINGS=False,
        WORKSPACE_DIR=str(tmp / "workspaces"),
        USER_APPROVALS_PATH=str(tmp / "approvals.yaml"),
        HTTP_PROFILES_PATH=str(tmp / "missing-http-profiles.yaml"),
    )
    credentials = MagicMock()
    credentials.get.return_value = None
    with (
        patch("kerkov.cli.kerkov_cli.get_config", return_value=config),
        patch("kerkov.cli.kerkov_cli.get_credential_manager", return_value=credentials),
        patch(
            "kerkov.core.engagement.engagement_store.DEFAULT_STORE_DIR",
            tmp / "engagements",
        ),
    ):
        yield config


def _create_mock_host(tmp: Path, responses: list[LLMResponse]) -> TuiHost:
    host = TuiHost()
    host.provder_manager.set_provider(_ScriptedProvider(responses))
    host.tools.append(_EchoTool())
    return host


def _run_then_close_kb(host: TuiHost, scenario: Coroutine[Any, Any, None]) -> None:
    """Close the store once the app, which keeps checking it, has exited."""
    try:
        asyncio.run(scenario)
    finally:
        host.close_knowledge_base()


def _run(
    responses: list[LLMResponse],
    body: Callable[[KerkovTui, TuiHost, Any], Coroutine[Any, Any, None]],
    prepare: Optional[Callable[[TuiHost], None]] = None,
    *,
    key_overrides: Optional[str] = None,
) -> TuiHost:
    with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
        host = _create_mock_host(Path(tmp), responses)
        if prepare is not None:
            prepare(host)

        async def scenario() -> None:
            app = KerkovTui(
                host=host,
                save_setting=MagicMock(),
                show_launch_notice=False,
                key_overrides=key_overrides,
            )
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await body(app, host, pilot)

        _run_then_close_kb(host, scenario())
        return host


async def _wait_idle(app: KerkovTui, pilot: Any, timeout: float = 30.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    await pilot.pause()
    while app.busy or app.store.busy:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("turn did not finish")
        await pilot.pause(0.05)
    # Bounded so a stuck worker fails its own test instead of hanging the run.
    await asyncio.wait_for(app.workers.wait_for_complete(), timeout)
    await pilot.pause()


async def _wait_for_approval(app: KerkovTui, pilot: Any) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        if app.store.pending_approval is not None:
            await pilot.pause()
            return
    raise AssertionError("no approval was requested")


async def _wait_for_tool(app: KerkovTui, pilot: Any, state: ToolState) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        tool = app.store.current_tool()
        if tool is not None and tool.state is state:
            return
    raise AssertionError(f"no tool reached {state.value}")


async def _wait_for_confirm(app: KerkovTui, pilot: Any) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        if isinstance(app.screen, ConfirmDialog):
            return
    raise AssertionError("no confirmation was shown")


def _notice_texts(app: KerkovTui) -> list[str]:
    return [str(r.body) for r in app.store.rows if isinstance(r, NoticeRow)]


def _spawn_fake_agent(host: TuiHost, ignore_stop: asyncio.Event) -> AgentSession:
    """An inert agent that ends when told to, or only once `ignore_stop` is set."""

    def build_runner(session: AgentSession, _workspace: Optional[Path]) -> Any:
        async def run() -> AgentRunReport:
            await session.interrupt.interrupt_requested.wait()
            while not ignore_stop.is_set():
                try:
                    await ignore_stop.wait()
                except asyncio.CancelledError:
                    pass
            return AgentRunReport(
                status="partial",
                findings="one open port",
                agent_type=session.profile,
                agent_run_id=session.agent_run_id,
            )

        runner = MagicMock(spec=AgentRunner)
        runner.effective_max_iterations.return_value = 5
        runner.run = run
        return runner

    spec = AgentSpawnSpec(
        profile="recon", task="scan", name="host-enum", build_runner=build_runner
    )
    return host.agent_supervisor.spawn([spec], parent_depth=0)[0]


def _echo_turn(text: str = "hi", follow_up: str = "Done.") -> list[LLMResponse]:
    return [
        LLMResponse(
            content="",
            model="m",
            tool_calls=[
                ToolCall(tool_name="echo", parameters={"text": text}, call_id="c1")
            ],
        ),
        LLMResponse(
            content=follow_up,
            model="m",
            tool_calls=[
                ToolCall(
                    tool_name="end_turn", parameters={"status": "done"}, call_id="c2"
                )
            ],
        ),
    ]


class ConversationTurnTest(unittest.TestCase):
    def test_a_streamed_answer_becomes_user_assistant_and_footer_rows(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            rows = app.store.rows
            kinds = [type(row) for row in rows if not isinstance(row, NoticeRow)]
            self.assertEqual(kinds, [UserRow, AssistantRow, TurnFooterRow])
            assistant = next(r for r in rows if isinstance(r, AssistantRow))
            self.assertEqual(assistant.text, "Hi there, operator.")
            self.assertFalse(assistant.partial)
            footer = rows[-1]
            self.assertEqual(footer.output_tokens, 7)
            self.assertEqual(footer.model, "fake-model")
            widget = app.session_view.transcript.widget_for_row(assistant.id)
            self.assertIsInstance(widget, AssistantMessageRow)
            await widget.wait_idle()
            self.assertEqual(widget._shown, "Hi there, operator.")
            self.assertEqual(
                [m.role for m in host.conversation_history],
                ["system", "user", "assistant"],
            )
            self.assertEqual(app.status.model, "fake-model")
            self.assertIsNotNone(app.status.engagement_id)

        _run(
            [LLMResponse(content="Hi there, operator.", model="m", usage=_usage(7))],
            body,
        )

    def test_approved_tool_call_runs_and_renders(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            self.assertTrue(app.session_view.approval.has_class("active"))
            self.assertFalse(app.session_view.prompt.display)
            tool = app.store.current_tool()
            self.assertEqual(tool.state, ToolState.AWAITING_APPROVAL)
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            tool_row = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool_row.state, ToolState.SUCCEEDED)
            self.assertEqual(tool_row.output, "echo:hi")
            transcript = app.session_view.transcript
            transcript.group_for_row(tool_row.id).toggle()
            await pilot.pause()
            widget = transcript.widget_for_row(tool_row.id)
            self.assertIsInstance(widget, ToolWidget)
            self.assertIn("state-succeeded", widget.classes)

        _run(
            [
                LLMResponse(
                    content="",
                    model="m",
                    tool_calls=[
                        ToolCall(
                            tool_name="echo", parameters={"text": "hi"}, call_id="c1"
                        )
                    ],
                ),
                LLMResponse(content="Done.", model="m"),
            ],
            body,
        )

    def test_denied_tool_call_is_marked_denied(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            tool_row = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool_row.state, ToolState.DENIED)

        _run(
            [
                LLMResponse(
                    content="",
                    model="m",
                    tool_calls=[
                        ToolCall(
                            tool_name="echo", parameters={"text": "x"}, call_id="c1"
                        )
                    ],
                ),
                LLMResponse(content="Understood.", model="m"),
            ],
            body,
        )

    def test_vulnhub_catalog_is_a_local_command(self):
        from kerkov.core.vulnhub.catalog import Listing, Results

        async def body(app, host, pilot):
            listing = Listing("/entry/test,123/", "Test :bug: [red]", "", "")
            with patch(
                "kerkov.core.vulnhub.catalog.search",
                return_value=Results([listing], False),
            ) as search:
                await host.submit("/vulnhub search Test Lab")
                search.assert_awaited_once_with("Test Lab", 1)
            notices = [str(r.body) for r in app.store.rows if isinstance(r, NoticeRow)]
            self.assertIn(listing.name, "\n".join(notices))
            self.assertFalse(any(isinstance(r, UserRow) for r in app.store.rows))
            self.assertIsNone(host.engagement_store.engagement_id)

        _run([], body)

    def test_lab_commands_stay_local_and_forwarding_details_are_transient(self):
        async def body(app, host, pilot):
            host.config = host.config.model_copy(
                update={"kb_enabled": True, "execution_enabled": True}
            )
            host.get_resource_ledger(create=True)
            host.labs.change = AsyncMock()
            host.labs.status = AsyncMock(return_value=[])
            await host.submit("/lab connect 3 8080")
            host.labs.change.assert_awaited_once_with(
                host._knowledge_base, "connect", 3, port=8080
            )
            provider = host.provder_manager.provider
            self.assertFalse(provider.requests)
            route = "10.32.0.3:8080 via 127.0.0.1:51001"
            with patch.object(host.labs.connections, "prompts", return_value=[route]):
                await host.submit("hello")
            self.assertIn(route, str(provider.requests[0]))
            self.assertNotIn(route, str(host.conversation_history))
            await host.submit("again")
            self.assertNotIn(route, str(provider.requests[1]))

        _run([LLMResponse(content="Hi.", model="m")] * 2, body)

    def test_slash_command_output_lands_as_notice_rows(self):
        async def body(app, host, pilot):
            await pilot.press(*"/approval", "enter")
            await _wait_idle(app, pilot)
            notices = [r for r in app.store.rows if isinstance(r, NoticeRow)]
            self.assertTrue(notices)
            self.assertFalse(any(isinstance(r, UserRow) for r in app.store.rows))

        _run([], body)

    def test_submitting_before_startup_finishes_keeps_the_text(self):
        gate = asyncio.Event()

        def block_mcp(host):
            async def slow_start_mcp():
                await gate.wait()

            host.start_mcp = slow_start_mcp

        async def body(app, host, pilot):
            self.assertTrue(app.starting)
            await pilot.press(*"hello", "enter")
            await pilot.pause(0.1)
            self.assertEqual(host.provder_manager.provider.requests, [])
            self.assertEqual(app.active_prompt.text, "hello")
            gate.set()
            await _wait_idle(app, pilot)
            self.assertFalse(app.starting)
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            self.assertEqual(len(host.provder_manager.provider.requests), 1)

        _run(
            [LLMResponse(content="ready", model="m", usage=_usage(1))],
            body,
            prepare=block_mcp,
        )

    def test_startup_warns_about_ignored_dotenv_settings(self):
        def spy(host):
            host.warn_ignored_env_settings = MagicMock()

        async def body(app, host, pilot):
            await _wait_idle(app, pilot)
            host.warn_ignored_env_settings.assert_called_once_with()

        _run([], body, prepare=spy)

    def test_double_escape_interrupts_a_running_turn(self):
        async def body(app, host, pilot):
            async def hang(*args, **kwargs):
                await asyncio.Event().wait()

            host.provder_manager.provider.complete = hang
            await pilot.press(*"go", "enter")
            await pilot.pause(0.1)
            self.assertTrue(app.status.busy)
            await pilot.press("escape")
            await pilot.pause()
            self.assertTrue(app.status.interrupt_armed)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            self.assertFalse(app.status.busy)
            self.assertFalse(host.input_manager.interrupt_requested.is_set())

        _run([], body)

    def test_interrupting_a_tool_ends_the_turn(self) -> None:
        async def hang(*args: Any, **kwargs: Any) -> ToolResult:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            host.approval_mode_manager.set(ApprovalMode.YOLO)
            provider = host.provder_manager.provider
            await pilot.press(*"go", "enter")
            await _wait_for_tool(app, pilot, ToolState.RUNNING)
            await pilot.press(*keys)
            await _wait_idle(app, pilot)
            self.assertEqual(len(provider.requests), 1)
            rows = [r for r in app.store.rows if isinstance(r, ToolRow)]
            self.assertEqual([r.state for r in rows], [ToolState.INTERRUPTED])
            self.assertEqual(
                [m.call_id for m in host.conversation_history if m.role == "tool"],
                ["c1", "c2"],
            )
            await pilot.press(*"next", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(host.conversation_history[-1].content, "Done.")

        batch = LLMResponse(
            content="",
            model="m",
            tool_calls=[
                ToolCall(tool_name="echo", parameters={}, call_id=call_id)
                for call_id in ("c1", "c2")
            ],
        )
        for keys in (("escape", "escape"), ("ctrl+c",)):
            with self.subTest(keys=keys), patch.object(_EchoTool, "run", hang):
                _run([batch, LLMResponse(content="Done.", model="m")], body)

    def test_ctrl_c_during_an_approval_ends_the_turn_without_running_it(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            await pilot.press(*"go", "enter")
            await _wait_for_approval(app, pilot)
            await pilot.press("ctrl+c")
            await _wait_idle(app, pilot)
            self.assertIsNone(app.store.pending_approval)
            self.assertEqual(len(host.provder_manager.provider.requests), 1)
            run.assert_not_awaited()

        with patch.object(_EchoTool, "run", AsyncMock()) as run:
            _run(_echo_turn(), body)

    def test_each_first_escape_gets_the_whole_window(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            timers = [MagicMock(), MagicMock()]
            with (
                patch.object(host, "running", True),
                patch.object(host, "request_interrupt") as interrupt,
                patch.object(app, "set_timer", side_effect=timers),
            ):
                host.refresh_status()
                await pilot.press("escape", "escape")
                interrupt.assert_called_once()
                timers[0].stop.assert_not_called()
                await pilot.press("escape")
                timers[0].stop.assert_called_once()
                timers[1].stop.assert_not_called()
                self.assertTrue(app.status.interrupt_armed)

        _run([], body)

    def test_new_conversation_clears_rows_and_returns_home(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            await pilot.press("ctrl+x", "n")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "home")
            self.assertEqual(
                [r for r in app.store.rows if not isinstance(r, NoticeRow)], []
            )
            self.assertEqual(host.conversation_history, [])

        _run([LLMResponse(content="hi", model="m")], body)

    def test_mode_switch_stops_agents_and_keeps_their_findings(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            stops = asyncio.Event()
            stops.set()
            agent = _spawn_fake_agent(host, stops)
            await pilot.pause()

            await pilot.press(*"/mode red", "enter")
            await _wait_idle(app, pilot)

            self.assertEqual(agent.state, AgentState.CANCELLED)
            self.assertEqual(app.status.mode, ModeType.RED)
            notices = _notice_texts(app)
            self.assertTrue(any("Stopped host-enum" in text for text in notices))
            await pilot.press(*"go on", "enter")
            await _wait_idle(app, pilot)
            self.assertTrue(
                any("one open port" in m.content for m in host.conversation_history)
            )

        _run([LLMResponse(content="hi", model="m")] * 3, body)

    def test_mode_stays_when_an_agent_will_not_stop(self):
        async def body(app, host, pilot):
            release = asyncio.Event()
            agent = _spawn_fake_agent(host, release)
            before = host.mode_manager.current_mode_type
            await pilot.pause()
            stop_all = host.agent_supervisor.stop_all
            with patch.object(
                host.agent_supervisor,
                "stop_all",
                new=lambda: stop_all(timeout=0.05),
            ):
                await pilot.press(*"/mode red", "enter")
                await _wait_idle(app, pilot)

            self.assertEqual(host.mode_manager.current_mode_type, before)
            self.assertEqual(app.status.mode, before)
            notices = _notice_texts(app)
            self.assertTrue(any("Mode not switched" in text for text in notices))
            self.assertFalse(any("Mode switched" in text for text in notices))
            release.set()
            await asyncio.gather(agent.task_handle)

        _run([LLMResponse(content="hi", model="m")], body)

    def test_mode_switch_keeps_workspace_rules_and_the_save_scope(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            helper = host.tool_approval_helper
            workspace = host.engagement_workspace_path()
            (workspace / "approvals.yaml").write_text(
                'rules:\n  - deny: "echo({})"\n', encoding="utf-8"
            )
            helper.set_workspace(workspace)

            await pilot.press(*"/mode blue", "enter")
            await _wait_idle(app, pilot)
            self.assertEqual(app.status.mode, ModeType.BLUE)
            self.assertTrue(helper.denied_by_rule("echo", {}, ApprovalMode.NORMAL))
            self.assertEqual(helper.save_scope, "workspace")

        _run([LLMResponse(content="hi", model="m")], body)

    def test_mode_switch_keeps_the_conversation(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            await pilot.press(*"/mode red", "enter")
            await _wait_idle(app, pilot)
            self.assertTrue(any(isinstance(r, UserRow) for r in app.store.rows))
            self.assertTrue(any("Mode switched" in text for text in _notice_texts(app)))
            self.assertTrue(
                host.conversation_history[0].content.startswith(
                    host.mode_manager.current_mode.prompt_for(
                        {tool.name for tool in host.tools}
                    )
                )
            )
            self.assertEqual(app.status.mode, ModeType.RED)

        _run([LLMResponse(content="hi", model="m")], body)

    def test_a_mode_switch_that_cannot_be_saved_changes_nothing(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            await pilot.press(*"/mode red", "enter")
            await _wait_idle(app, pilot)
            host.engagement_store.update_workflow("ctf")
            with patch.object(
                host.engagement_store,
                "_append_record",
                side_effect=OSError("disk full"),
            ):
                await pilot.press(*"/mode blue", "enter")
                await _wait_idle(app, pilot)

            self.assertEqual(host.mode_manager.current_mode_type, ModeType.RED)
            self.assertEqual(app.status.mode, ModeType.RED)
            self.assertEqual(host.engagement_store.workflow, "ctf")
            self.assertTrue(any("disk full" in text for text in _notice_texts(app)))

            await pilot.press(*"/mode blue", "enter")
            await _wait_idle(app, pilot)

            self.assertEqual(host.mode_manager.current_mode_type, ModeType.BLUE)
            self.assertIsNone(host.engagement_store.workflow)
            self.assertTrue(
                any("CTF objective stopped" in text for text in _notice_texts(app))
            )

        _run([LLMResponse(content="hi", model="m")], body)

    def test_a_switch_note_that_cannot_be_saved_still_reports_the_switch(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            with patch.object(
                host.engagement_store,
                "append_message",
                side_effect=OSError("disk full"),
            ):
                await pilot.press(*"/mode blue", "enter")
                await _wait_idle(app, pilot)

            self.assertEqual(host.mode_manager.current_mode_type, ModeType.BLUE)
            self.assertEqual(app.status.mode, ModeType.BLUE)
            notices = _notice_texts(app)
            self.assertTrue(any("Mode switched" in text for text in notices))
            self.assertTrue(any("disk full" in text for text in notices))
            self.assertFalse(any("Command failed" in text for text in notices))
            self.assertTrue(
                any("switched the mode" in m.content for m in host.conversation_history)
            )

        _run([LLMResponse(content="hi", model="m")], body)

    def test_clear_keeps_its_confirmation(self):
        async def body(app, host, pilot):
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            await pilot.press(*"/clear", "enter")
            await _wait_idle(app, pilot)
            notices = _notice_texts(app)
            self.assertTrue(
                any("Conversation history cleared" in text for text in notices)
            )
            self.assertEqual(
                [r for r in app.store.rows if not isinstance(r, NoticeRow)], []
            )

        _run([LLMResponse(content="hi", model="m")], body)

    def test_quit_shuts_the_host_down(self):
        async def body(app, host, pilot):
            await pilot.press("ctrl+c")
            await pilot.pause()

        host = _run([], body)
        self.assertTrue(host._closed)

    def test_quit_stops_running_processes(self):
        async def body(app, host, pilot):
            await pilot.press("ctrl+c")
            await pilot.pause()

        def prepare(host):
            host.shutdown_processes = AsyncMock()

        host = _run([], body, prepare)
        host.shutdown_processes.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()


def _tool_turn() -> list[LLMResponse]:
    blocks = {
        "output": [
            {
                "type": "function_call",
                "call_id": "c1",
                "name": "echo",
                "arguments": '{"text": "hi"}',
            }
        ]
    }
    return [
        LLMResponse(
            content="Checking.",
            model="m",
            raw_response=blocks,
            tool_calls=[
                ToolCall(tool_name="echo", parameters={"text": "hi"}, call_id="c1")
            ],
        ),
        LLMResponse(content="All done.", model="m"),
    ]


class ResumeTest(unittest.TestCase):
    def _record_engagement(self, tmp: Path) -> str:
        from kerkov.core.session.approval_mode_manager import ApprovalMode

        host = _create_mock_host(tmp, _tool_turn())
        host.approval_mode_manager.set(ApprovalMode.PERMISSIVE)

        async def scenario() -> None:
            app = KerkovTui(
                host=host, save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await pilot.press(*"echo it", "enter")
                await _wait_idle(app, pilot)

        asyncio.run(scenario())
        return host.engagement_store.engagement_id

    def _visible(self, rows):
        return [r for r in rows if not isinstance(r, NoticeRow)]

    def test_startup_approval_override_only_affects_the_initial_resume(self) -> None:
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            store = _create_mock_host(Path(tmp), []).engagement_store
            saved = store.start_engagement("purple", "test", "normal", "yolo")
            store.detach()
            host = build_host(
                TuiLaunchOptions(continue_latest=True, approval_mode="strict")
            )
            self.assertEqual(host.startup_engagement_id, saved)
            self.assertTrue(asyncio.run(host.resume_at_start(saved)))
            self.assertEqual(host.approval_mode_manager.current, ApprovalMode.STRICT)
            self.assertEqual(
                store.read_snapshot(saved).engagement.metadata.approval_mode, "yolo"
            )
            asyncio.run(host.restore_engagement(saved, clear_session_rules=True))
            self.assertEqual(host.approval_mode_manager.current, ApprovalMode.YOLO)

    def test_startup_resume_rebuilds_rows_from_the_saved_conversation(self):
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            engagement_id = self._record_engagement(Path(tmp))
            host = _create_mock_host(Path(tmp), [])
            host.startup_engagement_id = engagement_id

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await _wait_idle(app, pilot)
                    rows = self._visible(app.store.rows)
                    self.assertEqual(
                        [type(r) for r in rows],
                        [UserRow, AssistantRow, ToolRow, AssistantRow],
                    )
                    tool = rows[2]
                    self.assertEqual(
                        (tool.name, tool.state), ("echo", ToolState.SUCCEEDED)
                    )
                    self.assertEqual(tool.output, "echo:hi")
                    self.assertEqual(app.current_view, "session")
                    self.assertEqual(app.status.engagement_id, engagement_id)
                    self.assertEqual(app.status.approval_mode, "permissive")
                    self.assertFalse(app.status.usage_complete)
                    transcript = app.session_view.transcript
                    self.assertEqual(transcript.mounted_rows, len(app.store.rows))

            asyncio.run(scenario())

    def test_resuming_by_path_keeps_the_recorded_workspace(self) -> None:
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            host = _create_mock_host(Path(tmp), [])
            store = host.engagement_store
            eid = store.start_engagement(
                mode="purple", model="m", verbosity="normal", approval_mode="normal"
            )
            store.append_message(Message(role="user", content="hello"))
            full_path = str(store.store_dir / eid)

            self.assertTrue(asyncio.run(host.resume_at_start(full_path)))
            self.assertEqual(store.engagement_id, full_path)
            self.assertEqual(
                host.engagement_workspace_path(),
                host.workspace_manager.path_for_engagement(eid),
            )

    def test_slash_resume_replaces_the_transcript(self):
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            engagement_id = self._record_engagement(Path(tmp))
            host = _create_mock_host(Path(tmp), [LLMResponse(content="new", model="m")])

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await pilot.pause()
                    await pilot.press(*"fresh question", "enter")
                    await _wait_idle(app, pilot)
                    app.active_prompt.text = f"/resume {engagement_id}"
                    await pilot.press("enter")
                    await _wait_idle(app, pilot)
                    texts = [r.text for r in app.store.rows if isinstance(r, UserRow)]
                    self.assertEqual(texts, ["echo it"])
                    self.assertEqual(host.engagement_store.engagement_id, engagement_id)

            asyncio.run(scenario())

    def test_clear_and_resume_restore_context_and_session_total(self):
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            host = _create_mock_host(
                Path(tmp),
                [
                    LLMResponse(content="hi", model="m", usage=_usage(7)),
                    LLMResponse(content="next", model="m", usage=_usage(3)),
                    LLMResponse(content="unknown usage", model="m"),
                ],
            )

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await _wait_idle(app, pilot)
                    await pilot.press(*"hello", "enter")
                    await _wait_idle(app, pilot)
                    engagement_id = host.engagement_store.engagement_id
                    app.active_prompt.text = "/clear"
                    await pilot.press("enter")
                    await _wait_idle(app, pilot)
                    self.assertEqual(app.status.context_tokens, 0)
                    self.assertEqual(app.status.session_tokens, 0)
                    app.active_prompt.text = f"/resume {engagement_id}"
                    await pilot.press("enter")
                    await _wait_idle(app, pilot)
                    self.assertEqual(host.token_tracker.total_tokens, 0)
                    self.assertEqual(app.status.context_tokens, 17)
                    self.assertEqual(app.status.session_tokens, 17)
                    await pilot.press(*"more", "enter")
                    await _wait_idle(app, pilot)
                    self.assertEqual(app.status.context_tokens, 13)
                    self.assertEqual(app.status.session_tokens, 30)
                    self.assertTrue(app.status.usage_complete)
                    await pilot.press(*"again", "enter")
                    await _wait_idle(app, pilot)
                    self.assertEqual(app.status.session_tokens, 30)
                    self.assertFalse(app.status.usage_complete)

            asyncio.run(scenario())

    def test_unknown_engagement_reports_and_keeps_going(self):
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            host = _create_mock_host(Path(tmp), [])
            host.startup_engagement_id = "missing-id"

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(140, 40)) as pilot:
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    self.assertTrue(app.is_running)
                    texts = [
                        str(getattr(r.body, "plain", r.body)) for r in app.store.rows
                    ]
                    self.assertTrue(any("not found" in t for t in texts))

            asyncio.run(scenario())

    def test_prompt_from_a_file_is_sent_and_shown(self):
        with TemporaryDirectory() as tmp:
            brief = Path(tmp) / "brief.md"
            brief.write_text("line one\nline two", encoding="utf-8")

            async def body(app, host, pilot):
                await host.submit(f"/prompt {brief}")
                await _wait_idle(app, pilot)
                users = [r.text for r in app.store.rows if isinstance(r, UserRow)]
                self.assertEqual(users, ["line one\nline two"])
                self.assertEqual(host.conversation_history[-1].content, "Read it.")

            _run([LLMResponse(content="Read it.", model="m")], body)

    def test_editor_runs_with_the_app_suspended(self):
        def fake_editor(command: list[str], check: bool) -> None:
            Path(command[-1]).write_text("composed\nin the editor", encoding="utf-8")

        async def body(app, host, pilot):
            with (
                patch.object(app, "suspend", side_effect=contextlib.nullcontext),
                patch(
                    "kerkov.cli.external_prompt_delegate._resolve_editor",
                    return_value=["editor"],
                ),
                patch(
                    "kerkov.tui.runtime.host.subprocess.run", side_effect=fake_editor
                ) as run,
            ):
                await host.submit("/prompt")
                await _wait_idle(app, pilot)
                app.suspend.assert_called_once_with()
            self.assertEqual(run.call_args.args[0][0], "editor")
            users = [r.text for r in app.store.rows if isinstance(r, UserRow)]
            self.assertEqual(users, ["composed\nin the editor"])

        _run([LLMResponse(content="Got it.", model="m")], body)

    def test_invalid_editor_text_leaves_the_prompt_usable(self) -> None:
        def fake_editor(command: list[str], check: bool) -> None:
            Path(command[-1]).write_bytes(b"invalid\xff")

        async def body(app, host, pilot):
            with (
                patch.object(app, "suspend", side_effect=contextlib.nullcontext),
                patch(
                    "kerkov.tui.runtime.host.subprocess.run", side_effect=fake_editor
                ),
            ):
                await host.submit("/prompt")
                await _wait_idle(app, pilot)

            self.assertTrue(any("UTF-8" in text for text in _notice_texts(app)))
            self.assertFalse(any(isinstance(r, UserRow) for r in app.store.rows))
            await host.submit("try again")
            await _wait_idle(app, pilot)
            users = [r.text for r in app.store.rows if isinstance(r, UserRow)]
            self.assertEqual(users, ["try again"])
            self.assertEqual(host.conversation_history[-1].content, "Got it.")

        _run([LLMResponse(content="Got it.", model="m")], body)

    def test_failed_editor_launch_resumes_the_terminal(self):
        failures = {
            "missing": FileNotFoundError("editor"),
            "nonzero exit": subprocess.CalledProcessError(1, ["editor"]),
        }
        for label, failure in failures.items():
            with self.subTest(label):

                async def body(app, host, pilot, failure=failure):
                    driver = app._driver
                    with (
                        patch.object(
                            type(driver),
                            "can_suspend",
                            new_callable=PropertyMock,
                            return_value=True,
                        ),
                        patch.object(driver, "suspend_application_mode") as suspend,
                        patch.object(driver, "resume_application_mode") as resume,
                        patch(
                            "kerkov.cli.external_prompt_delegate._resolve_editor",
                            return_value=["editor"],
                        ),
                        patch(
                            "kerkov.tui.runtime.host.subprocess.run",
                            side_effect=failure,
                        ),
                    ):
                        await host.submit("/prompt")
                        await _wait_idle(app, pilot)
                        suspend.assert_called_once_with()
                        resume.assert_called_once_with()
                    self.assertTrue(
                        any("Editor" in text for text in _notice_texts(app))
                    )
                    self.assertFalse(
                        any(isinstance(r, UserRow) for r in app.store.rows)
                    )

                _run([], body)

    def test_ctrl_c_in_the_editor_leaves_kerkov_running(self):
        outer_interrupts: list[int] = []

        def outer_handler(signum, frame):
            outer_interrupts.append(signum)

        def interrupted_editor(*args, **kwargs):
            signal.raise_signal(signal.SIGINT)
            raise subprocess.CalledProcessError(-signal.SIGINT, ["editor"])

        async def body(app, host, pilot):
            driver = app._driver
            previous = signal.signal(signal.SIGINT, outer_handler)
            try:
                with (
                    patch.object(
                        type(driver),
                        "can_suspend",
                        new_callable=PropertyMock,
                        return_value=True,
                    ),
                    patch.object(driver, "suspend_application_mode"),
                    patch.object(driver, "resume_application_mode") as resume,
                    patch(
                        "kerkov.cli.external_prompt_delegate._resolve_editor",
                        return_value=["editor"],
                    ),
                    patch(
                        "kerkov.tui.runtime.host.subprocess.run",
                        side_effect=interrupted_editor,
                    ),
                ):
                    await host.submit("/prompt")
                    await _wait_idle(app, pilot)
                    resume.assert_called_once_with()
                self.assertEqual([], outer_interrupts)
                self.assertIs(outer_handler, signal.getsignal(signal.SIGINT))
            finally:
                signal.signal(signal.SIGINT, previous)
            self.assertTrue(any("Editor" in text for text in _notice_texts(app)))
            self.assertTrue(app.is_running)

        _run([], body)

    def test_editor_without_terminal_handoff_reports_and_sends_nothing(self):
        async def body(app, host, pilot):
            with patch("kerkov.tui.runtime.host.subprocess.run") as run:
                await host.submit("/prompt")
                await _wait_idle(app, pilot)
            run.assert_not_called()
            self.assertTrue(
                any("/prompt <path>" in text for text in _notice_texts(app))
            )
            self.assertFalse(any(isinstance(r, UserRow) for r in app.store.rows))

        _run([], body)


class ApprovalPromptTest(unittest.TestCase):
    def test_only_displayed_ascii_digits_can_pick_an_option(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            request = app.store.pending_approval
            options = app.session_view.query_one(ApprovalPrompt).options
            await pilot.press("down")
            self.assertEqual(options.highlighted, 1)
            for key in ("0", "9", "٠", "²", "①", "１", "٢"):
                await pilot.press(key)
                self.assertIs(app.store.pending_approval, request, key)
                self.assertEqual(options.highlighted, 1, key)
                self.assertIs(app.focused, options, key)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            tool = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool.state, ToolState.DENIED)

        _run(_echo_turn(follow_up="Understood."), body)

    def test_deny_with_message_reaches_the_model(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            keys = [o.key for o in app.store.pending_approval.options]
            await pilot.press(str(keys.index("deny_message") + 1))
            await pilot.pause()
            await pilot.press(*"out of scope", "enter")
            await _wait_idle(app, pilot)
            tool = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool.state, ToolState.DENIED)
            denial = next(m for m in host.conversation_history if m.role == "tool")
            self.assertIn("out of scope", denial.content)
            self.assertTrue(app.session_view.prompt.display)

        _run(_echo_turn(), body)

    def test_escape_in_the_message_field_returns_to_the_options(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            keys = [o.key for o in app.store.pending_approval.options]
            await pilot.press(str(keys.index("deny_message") + 1))
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertIsNotNone(app.store.pending_approval)
            await pilot.press("1")
            await _wait_idle(app, pilot)
            tool = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool.state, ToolState.SUCCEEDED)

        _run(_echo_turn(), body)

    def test_saving_a_rule_skips_the_next_identical_prompt(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            options = app.store.pending_approval.options
            keys = [o.key for o in options]
            self.assertIn("save:0", keys)
            self.assertIn("echo", options[keys.index("save:0")].detail)
            await pilot.press(str(keys.index("save:0") + 1))
            await _wait_idle(app, pilot)
            await pilot.press(*"again", "enter")
            await _wait_idle(app, pilot)
            self.assertIsNone(app.store.pending_approval)
            tools = [r for r in app.store.rows if isinstance(r, ToolRow)]
            self.assertEqual(
                [t.state for t in tools], [ToolState.SUCCEEDED, ToolState.SUCCEEDED]
            )

        _run([*_echo_turn(), *_echo_turn()], body)

    def test_approval_from_home_switches_to_the_session(self):
        async def body(app, host, pilot):
            app.run_host_message(GeneralMessage("echo it"))
            app.show_view("home")
            await _wait_for_approval(app, pilot)
            self.assertEqual(app.current_view, "session")
            await pilot.press("1")
            await _wait_idle(app, pilot)

        _run(_echo_turn(), body)

    def test_long_arguments_scroll_while_the_choices_stay_visible(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            approval = app.session_view.query_one(ApprovalPrompt)
            options = approval.options
            screen_height = app.screen.size.height
            self.assertGreater(options.region.height, 0)
            self.assertLessEqual(options.region.bottom, screen_height)
            details = approval.call_details
            self.assertLessEqual(details.region.height, 8)
            self.assertGreater(details.max_scroll_y, 0)
            await pilot.press("pagedown")
            await pilot.pause()
            self.assertGreater(details.scroll_y, 0)
            self.assertIsNotNone(app.store.pending_approval)
            await pilot.press("1")
            await _wait_idle(app, pilot)

        _run(_echo_turn(text="x" * 4500), body)

    def test_approval_closes_the_activity_drawer_and_takes_focus(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await pilot.press("ctrl+x", "a")
            await _wait_for_approval(app, pilot)
            self.assertFalse(app.session_view.drawer.is_open)
            self.assertIs(app.focused, app.session_view.approval.options)
            await pilot.press("1")
            await _wait_idle(app, pilot)
            tool = next(r for r in app.store.rows if isinstance(r, ToolRow))
            self.assertEqual(tool.state, ToolState.SUCCEEDED)

        _run(_echo_turn(), body)

    def test_activity_drawer_stays_closed_while_an_approval_waits(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            await pilot.press("ctrl+x", "a")
            await pilot.pause()
            self.assertFalse(app.session_view.drawer.is_open)
            self.assertIs(app.focused, app.session_view.approval.options)
            await pilot.press("1")
            await _wait_idle(app, pilot)

        _run(_echo_turn(), body)

    def test_quit_while_waiting_withdraws_the_request(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            await pilot.press("ctrl+q")
            await pilot.pause()

        host = _run(_echo_turn(), body)
        self.assertTrue(host._closed)


class ApprovalModeTest(unittest.TestCase):
    def test_failed_shortcut_save_keeps_the_displayed_mode(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            store = host.engagement_store
            store.start_engagement("Purple", "model", "normal", "normal")
            with (
                patch.object(store, "_append_record", side_effect=PermissionError),
                patch.object(app, "notify") as notice,
            ):
                await pilot.press("shift+tab")
                await pilot.pause()
            self.assertIs(host.approval_mode_manager.current, ApprovalMode.NORMAL)
            self.assertEqual(app.status.approval_mode, "normal")
            self.assertIn("Could not save", notice.call_args.args[0])

        _run([], body)

    def test_shift_tab_cycles_and_never_reaches_yolo(self):
        async def body(app, host, pilot):
            seen = []
            for _ in range(4):
                await pilot.press("shift+tab")
                await pilot.pause()
                seen.append(app.status.approval_mode)
            self.assertEqual(seen, ["permissive", "strict", "normal", "permissive"])

        _run([], body)

    def test_yolo_asks_first_and_declining_changes_nothing(self):
        async def body(app, host, pilot):
            await pilot.press(*"/yolo", "enter")
            await _wait_for_confirm(app, pilot)
            await pilot.press("n")
            await _wait_idle(app, pilot)
            self.assertEqual(app.status.approval_mode, "normal")
            app.active_prompt.text = "/approval yolo"
            await pilot.press("enter")
            await _wait_for_confirm(app, pilot)
            await pilot.press("y")
            await _wait_idle(app, pilot)
            self.assertEqual(app.status.approval_mode, "yolo")

        _run([], body)

    def test_autonomy_preset_that_enables_yolo_asks_first(self):
        async def body(app, host, pilot):
            verbosity = host.verbosity_manager.current
            app.active_prompt.text = "/autonomy 4"
            await pilot.press("enter")
            await _wait_for_confirm(app, pilot)
            await pilot.press("n")
            await _wait_idle(app, pilot)
            self.assertEqual(app.status.approval_mode, "normal")
            self.assertEqual(host.verbosity_manager.current, verbosity)
            app.active_prompt.text = "/autonomy 4"
            await pilot.press("enter")
            await _wait_for_confirm(app, pilot)
            await pilot.press("y")
            await _wait_idle(app, pilot)
            self.assertEqual(app.status.approval_mode, "yolo")

        _run([], body)


def _create_mock_mcp(*states: str) -> MagicMock:
    mcp = MagicMock()
    mcp.start = AsyncMock()
    mcp.warnings.return_value = []
    mcp.load_error = None
    mcp.tools.return_value = []
    mcp.status.return_value = [
        MagicMock(key=f"s{index}", state=state) for index, state in enumerate(states)
    ]
    return mcp


def test_release_notice_is_visible_on_home_and_clears_with_startup_notices() -> None:
    with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
        host = _create_mock_host(Path(tmp), [])
        with patch("kerkov.tui.runtime.host.start_update_check") as check:
            asyncio.run(host.start())
        check.call_args.args[1]("Install kerkov[web]")
        assert str(host.store.rows[-1].body) == "Install kerkov[web]"
        host.show_composed_message("hello")
        assert not any(isinstance(row, NoticeRow) for row in host.store.rows)


class McpStartupNoticeTest(unittest.TestCase):
    def _notices_after_start(self, mcp: MagicMock) -> list[str]:
        with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
            host = _create_mock_host(Path(tmp), [])
            host.mcp = mcp
            asyncio.run(host.start_mcp())
            return [str(r.body) for r in host.store.rows if isinstance(r, NoticeRow)]

    def test_connected_servers_leave_the_home_view_alone(self):
        self.assertEqual(self._notices_after_start(_create_mock_mcp("connected")), [])

    def test_a_failed_server_still_warns(self):
        notices = self._notices_after_start(
            _create_mock_mcp("connected", "failed: boom")
        )
        self.assertEqual(notices, ["MCP server s1: failed: boom"])


class SidebarSummaryTest(unittest.TestCase):
    def test_cancelling_a_pending_sidebar_refresh_skips_the_read(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            with patch.object(host, "refresh_summary") as refresh:
                await host.submit("hello")
                self.assertTrue(app.workers.cancel_group(app, "summary"))
                await pilot.pause()
                refresh.assert_not_called()
            with patch.object(host, "refresh_ledger") as poll:
                app._poll_ledger()
                self.assertTrue(app.workers.cancel_group(app, "ledger"))
                poll.assert_not_called()

        _run([LLMResponse(content="hi", model="m")], body)

    def test_summary_refreshes_after_a_turn(self):
        with TemporaryDirectory() as tmp, _isolated(Path(tmp), kb=True):
            host = _create_mock_host(Path(tmp), [LLMResponse(content="hi", model="m")])

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(150, 40)) as pilot:
                    await pilot.pause()
                    self.assertFalse(app.status.summary.ledger_available)
                    await pilot.press(*"hello", "enter")
                    await _wait_idle(app, pilot)
                    summary = app.status.summary
                    self.assertTrue(summary.ledger_available)
                    self.assertIn("zap", dict(summary.services))
                    self.assertIsNone(summary.cost)

            _run_then_close_kb(host, scenario())

    def test_ledger_writes_show_during_a_turn_and_while_idle(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            async def wait_for_count(section: LedgerSection, count: int) -> None:
                for _ in range(100):
                    if app.status.summary.count(section) == count:
                        return
                    await pilot.pause(0.05)
                self.fail(f"{section.value} never reached {count}")

            await _wait_idle(app, pilot)
            host.provder_manager.provider.complete = _stalled_stream("Scanning")
            await pilot.press(*"scan", "enter")
            for _ in range(100):
                await pilot.pause(0.05)
                if host._findings_ledger is not None:
                    break
            ledger = host._findings_ledger
            await ledger.add(
                LedgerSection.TARGETS,
                {"kind": "url", "value": "https://a.example"},
                engagement_id="e",
            )
            await wait_for_count(LedgerSection.TARGETS, 1)
            self.assertTrue(app.busy)

            host.request_interrupt()
            await _wait_idle(app, pilot)
            await ledger.add(
                LedgerSection.HOSTS, {"address": "10.0.0.5"}, engagement_id="agent"
            )
            await wait_for_count(LedgerSection.HOSTS, 1)
            self.assertFalse(app.busy)

        self._run_with_kb(body)

    def test_an_unchanged_ledger_is_not_read_again(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            await host.refresh_ledger()
            with patch.object(host._findings_ledger, "list", AsyncMock()) as read:
                await host.refresh_ledger()
                read.assert_not_awaited()

        self._run_with_kb(body)

    def test_a_ledger_check_during_clear_leaves_the_old_store_closed(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            store = host._knowledge_base
            revision = store.ledger_revision

            async def cleared_first() -> str:
                host.clear_history()
                return await revision()

            host.show_ledger_again()
            before = app.status
            with patch.object(
                store, "ledger_revision", side_effect=cleared_first
            ) as read:
                await host.refresh_ledger()
                read.assert_awaited_once()
            self.assertIsNone(store._conn)
            self.assertEqual(app.status.summary, before.summary)
            # Clearing opens home, which loads the recent engagements.
            await _wait_idle(app, pilot)

        # A timer read can claim the single refresh slot after _wait_idle.
        with patch.object(KerkovTui, "_poll_ledger", return_value=None):
            self._run_with_kb(body)

    def _run_with_kb(
        self, body: Callable[[KerkovTui, TuiHost, Any], Coroutine[Any, Any, None]]
    ) -> None:
        with TemporaryDirectory() as tmp, _isolated(Path(tmp), kb=True):
            host = _create_mock_host(Path(tmp), [LLMResponse(content="hi", model="m")])

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(150, 40)) as pilot:
                    await body(app, host, pilot)

            _run_then_close_kb(host, scenario())

    def test_a_late_read_from_a_cleared_engagement_is_discarded(self):
        from kerkov.tui.runtime import host as host_module

        real_counts = host_module.ledger_counts
        stale = (True, (("hosts", 3),), ())
        gate = asyncio.Event()
        entered = asyncio.Event()
        calls = 0

        async def first_read_is_slow(ledger):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                await gate.wait()
                return stale
            return await real_counts(ledger)

        with (
            TemporaryDirectory() as tmp,
            _isolated(Path(tmp), kb=True),
            patch.object(host_module, "ledger_counts", first_read_is_slow),
        ):
            host = _create_mock_host(Path(tmp), [LLMResponse(content="hi", model="m")])

            async def scenario() -> None:
                app = KerkovTui(
                    host=host, save_setting=MagicMock(), show_launch_notice=False
                )
                async with app.run_test(size=(150, 40)) as pilot:
                    await pilot.pause()
                    while app.starting:
                        await pilot.pause(0.05)
                    await pilot.press(*"hello", "enter")
                    await asyncio.wait_for(entered.wait(), 5)
                    old_engagement = app.status.engagement_id
                    app.active_prompt.text = "/clear"
                    await pilot.press("enter")
                    for _ in range(100):
                        await pilot.pause(0.05)
                        if calls >= 3 and not host.running:
                            break
                    self.assertNotEqual(
                        host.engagement_store.engagement_id, old_engagement
                    )
                    cleared = app.status.summary
                    gate.set()
                    await _wait_idle(app, pilot)
                    self.assertEqual(app.status.summary, cleared)
                    self.assertNotIn(("hosts", 3), app.status.summary.ledger_counts)

            _run_then_close_kb(host, scenario())


def _stalled_stream(text: str) -> Callable[..., Coroutine[Any, Any, LLMResponse]]:
    """A completion that streams `text` and then never finishes."""

    async def complete(*args: Any, on_delta=None, **kwargs: Any) -> LLMResponse:
        if on_delta is not None:
            on_delta(text)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    return complete


class TurnContextTest(unittest.TestCase):
    def test_tools_run_in_the_workspace_on_every_turn(self):
        seen: list[Optional[Path]] = []

        def record_workspace(host):
            echo = host.tools[-1]

            async def run(params):
                seen.append(get_current_workspace())
                return ToolResult(success=True, output="ok")

            echo.run = run
            host.approval_mode_manager.set(ApprovalMode.YOLO)

        async def body(app, host, pilot):
            await _wait_idle(app, pilot)
            for text in ("first", "second"):
                await pilot.press(*text, "enter")
                await _wait_idle(app, pilot)
            host.refresh_status()
            expected = host.workspace_manager.path_for_engagement(
                host.engagement_store.engagement_id
            )
            self.assertEqual(seen, [expected, expected])
            self.assertEqual(app.status.workspace, str(expected))

        _run([*_echo_turn(), *_echo_turn()], body, prepare=record_workspace)

    def test_ctrl_c_interrupts_a_running_turn_instead_of_quitting(self):
        async def body(app, host, pilot):
            host.provder_manager.provider.complete = _stalled_stream("Scanning")
            await _wait_idle(app, pilot)
            await pilot.press(*"scan", "enter")
            await pilot.pause(0.2)
            self.assertTrue(app.busy)
            await pilot.press("ctrl+c")
            await _wait_idle(app, pilot)
            self.assertTrue(app.is_running)
            reply = next(r for r in app.store.rows if isinstance(r, AssistantRow))
            self.assertTrue(reply.partial)
            self.assertNotIn("Interrupted by user", " ".join(_notice_texts(app)))

        _run([], body)

    def test_quitting_mid_turn_saves_the_partial_reply(self):
        async def body(app, host, pilot):
            host.provder_manager.provider.complete = _stalled_stream("Half an ans")
            await _wait_idle(app, pilot)
            await pilot.press(*"scan", "enter")
            await pilot.pause(0.2)
            await pilot.press("ctrl+c", "ctrl+c")
            await pilot.pause(0.5)

        host = _run([], body)
        last = host.conversation_history[-1]
        self.assertEqual((last.role, last.content), ("assistant", "Half an ans"))
        self.assertTrue(last.partial)
        self.assertEqual(host.exit_notices(), [])

    def test_busy_notifications_show_the_configured_keys(self) -> None:
        async def body(app: KerkovTui, host: TuiHost, pilot: Any) -> None:
            await _wait_idle(app, pilot)
            with (
                patch.object(host, "running", True),
                patch.object(host, "request_interrupt") as interrupt,
                patch.object(app, "notify") as notify,
            ):
                self.assertFalse(app.submit_text("/back", can_queue=False))
                self.assertIn("Press f8 twice", notify.call_args.args[0])
                await pilot.press("f7")
                interrupt.assert_called_once()
                self.assertIn("Press f7 again", notify.call_args.args[0])

        _run(
            [],
            body,
            key_overrides=(
                '{"prompt.clear_or_quit":"f7, ctrl+c","turn.interrupt":"f8, f9"}'
            ),
        )

    def test_the_first_message_leaves_startup_notices_on_home(self):
        def startup_notice(host):
            host.store.add_notice("[dim]Connected to the provider[/dim]")

        async def body(app, host, pilot):
            await _wait_idle(app, pilot)
            self.assertTrue(_notice_texts(app))
            await pilot.press(*"hello", "enter")
            await _wait_idle(app, pilot)
            notices = " ".join(_notice_texts(app))
            self.assertNotIn("Connected to the provider", notices)
            self.assertNotIn("Workspace:", notices)

        _run(
            [LLMResponse(content="hi", model="m", usage=_usage(1))],
            body,
            prepare=startup_notice,
        )

    def test_a_first_message_from_prompt_leaves_startup_notices_on_home(self):
        def startup_notice(host):
            host.store.add_notice("[dim]Connected to the provider[/dim]")

        with TemporaryDirectory() as tmp:
            brief = Path(tmp) / "brief.md"
            brief.write_text("hello", encoding="utf-8")

            async def body(app, host, pilot):
                await _wait_idle(app, pilot)
                self.assertTrue(_notice_texts(app))
                await host.submit(f"/prompt {brief}")
                await _wait_idle(app, pilot)
                notices = " ".join(_notice_texts(app))
                self.assertNotIn("Connected to the provider", notices)

            _run(
                [LLMResponse(content="hi", model="m", usage=_usage(1))],
                body,
                prepare=startup_notice,
            )

    def test_typing_during_an_approval_says_why_once(self):
        async def body(app, host, pilot):
            notify = MagicMock()
            app.notify = notify  # type: ignore[method-assign]
            await pilot.press(*"echo it", "enter")
            await _wait_for_approval(app, pilot)
            await pilot.press(*"abc")
            hints = [c for c in notify.mock_calls if "waiting for approval" in str(c)]
            self.assertEqual(len(hints), 1)
            self.assertIsNotNone(app.store.pending_approval)
            await pilot.press("escape")
            await _wait_idle(app, pilot)

        _run(_echo_turn(follow_up="Understood."), body)

    def test_running_agents_are_announced_in_a_toast_not_a_row(self):
        async def body(app, host, pilot):
            await _wait_idle(app, pilot)
            notify = MagicMock()
            app.notify = notify  # type: ignore[method-assign]
            with patch.object(host.agent_supervisor, "active", return_value=[object()]):
                await pilot.press(*"hello", "enter")
                await _wait_idle(app, pilot)
            self.assertNotIn("still running", " ".join(_notice_texts(app)))
            self.assertTrue(
                any(
                    "1 agent still running" in str(c.args[0])
                    and "ctrl+g d to view" in str(c.args[0])
                    for c in notify.mock_calls
                )
            )

        _run(
            [LLMResponse(content="hi", model="m", usage=_usage(1))],
            body,
            key_overrides='{"leader":"ctrl+g, ctrl+x", "activity.toggle":"<leader> d"}',
        )
