#!/usr/bin/env python3
"""
Kerkov - Security-focused conversational AI CLI
Interactive CLI for Kerkov
"""

import asyncio
import re
import shlex
import sys
import traceback
from contextlib import asynccontextmanager
from functools import cached_property
from html import escape as escape_html
from pathlib import Path
from typing import AsyncIterator, List, Optional, Sequence

from prompt_toolkit.formatted_text import AnyFormattedText
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.text import Text

from kerkov.agents.agent_approval import AgentDenyRules
from kerkov.agents.agent_session import AgentSession
from kerkov.agents.agent_supervisor import AgentSupervisor
from kerkov.agents.agent_tool import SpawnAgentTool
from kerkov.agents.agent_wait_tool import AgentWaitTool
from kerkov.agents.models import AgentRunReport
from kerkov.agents.report_format import format_report_for_injection
from kerkov.cli.agent_attach import AgentAttachView
from kerkov.cli.agent_display import agent_prompt_label, agent_strip
from kerkov.cli.agent_focus_manager import AgentFocusManager
from kerkov.cli.agent_review import AttachedAgentReview
from kerkov.cli.buffering_sink import BufferingSink
from kerkov.cli.external_prompt_delegate import run_editor_in_thread
from kerkov.cli.input_manager import (
    SWITCHER_SENTINEL,
    WAKE_SENTINEL,
    InputManager,
)
from kerkov.cli.input_parser import GeneralMessage, InputParser
from kerkov.cli.mcp_elicitation import CliElicitor
from kerkov.cli.messages.agents_message import AgentReportWakeMessage, AgentsMessage
from kerkov.cli.messages.mcp_message import connect_with_missing_keys
from kerkov.cli.messages.user_message import UserMessage
from kerkov.cli.provider_setup_extension import (
    DEFAULT_OLLAMA_BASE_URL,
    SETUP_LATER_PROVIDER,
    ProviderSetupExtension,
    _normalize_ollama_base_url,
)
from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.history_fit import measure_history_fit, saved_history_fits
from kerkov.context.skills.models import SkillReload
from kerkov.core.browser.local_browser import LocalBrowser
from kerkov.core.browser.local_browser_command import BROWSER_DISCONNECTED, BROWSER_LOST
from kerkov.core.config_manager import get_config
from kerkov.core.conversation_engine import (
    ApprovalStrategy,
    ConsoleSink,
    ConversationEngine,
    InteractiveApproval,
    OutputSink,
)
from kerkov.core.credentials import CredentialManager, get_credential_manager
from kerkov.core.engagement.engagement_restore import (
    EngagementRestoreError,
    read_saved_snapshot,
    restored_setting,
    restored_workflow,
)
from kerkov.core.engagement.engagement_store import Engangement
from kerkov.core.knowledge_base.embeddings import resolve_embedding_backend
from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    open_knowledge_base,
    resolve_root_engagement_id,
)
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.labs import ManagedLabs
from kerkov.core.logging.logger_factory import get_logger, session_log_path
from kerkov.core.mcp.config import resolve_config_path
from kerkov.core.mcp.elicitation import answered_by
from kerkov.core.mcp.manager import McpManager
from kerkov.core.process.supervisor import get_process_supervisor
from kerkov.core.run_workspace import get_current_workspace
from kerkov.core.session import SessionKernel, build_session_state
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import (
    ApprovalRulesEngine,
    default_approvals_source,
)
from kerkov.core.session.continuation import Continuation
from kerkov.core.session.message_queue import MessageQueue
from kerkov.core.session.modes import Mode, ModeType
from kerkov.core.session.system_prompt import (
    build_system_prompt,
    mode_switch_message,
    mode_switch_note_failure,
    mode_switch_refusal,
    mode_switch_save_failure,
    record_mode_switch,
    sync_mode_prompt,
    sync_skill_catalog,
)
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.core.session.verbosity_prompts import (
    apply_verbosity_to_system_prompt,
)
from kerkov.models.basic_models import LLMResponse, Message
from kerkov.providers.base_provider import (
    BaseLLMProvider,
    ContextOverflowError,
    FailureReason,
    IncompleteStreamError,
    ProviderAPIError,
    describe_provider_failure,
)
from kerkov.providers.codex.provider import (
    CodexModelNotAvailableError,
    CodexResponseError,
)
from kerkov.routing.measurement import load_token_snapshot
from kerkov.tools import tool_groups as groups
from kerkov.tools.base_tool import BaseTool
from kerkov.tools.browser.local_browser_tool import without_local_browser_tools
from kerkov.tools.http_profile_loader import load_http_profiles
from kerkov.tools.ledger_tool import LedgerTool
from kerkov.tools.load_tools_tool import LoadToolsTool
from kerkov.tools.mcp.mcp_tool import McpServerTool
from kerkov.tools.recall_tool import RecallTool
from kerkov.tools.skill_tool import SkillTool, use_catalog
from kerkov.tools.tool_suite import ToolSuite, disabled_tools, unoffered_tools

console = Console()

logger = get_logger("KerkovCLI")

# One-shot exit statuses; argparse already uses 2 for invalid arguments.
EXIT_FAILURE = 1
EXIT_POLICY_REFUSAL = 3

# Failures the provider reported: their message says what went wrong, and a
# traceback into Kerkov would only bury it.
_PROVIDER_FAILURES = (
    ProviderAPIError,
    ContextOverflowError,
    IncompleteStreamError,
    CodexResponseError,
    CodexModelNotAvailableError,
)

NON_INTERACTIVE_EXECUTION_PROMPT = """
NON-INTERACTIVE EXECUTION MODE:
- This invocation is one-shot and may not have a follow-up turn.
- If the user's request can be satisfied with available tools, execute the needed tool calls in this same response.
- Do not stop after only describing a plan or saying you will do something later.
- Prefer action over narration for direct requests like "run", "scan", "check", "execute", "do it", or "proceed".
- If a task is genuinely unsafe or requires clarification, say so briefly instead of pretending work was done.
""".strip()


class KerkovCLI(ProviderSetupExtension):
    """Interactive CLI for Kerkov."""

    # A `--message` one-shot has no follow-up turn, so it never stops to check in.
    _non_interactive: bool = False
    _one_shot_status: int = 0
    # How the operator opens the agent list; front ends name their own key.
    AGENTS_VIEW_HINT = "Ctrl-O to view"
    # Set by front ends that accept input while a turn runs.
    message_queue: Optional[MessageQueue] = None
    # Escape stops the running tool and keeps the turn; the TUI ends the turn.
    INTERRUPT_ENDS_TURN = False

    def __init__(self, mode: Optional[ModeType] = None):
        """
        Initialize the CLI.

        Args:
            mode: Initial operational mode (defaults to PURPLE)
        """
        self.config = get_config()
        self.credentials: CredentialManager = get_credential_manager()
        self.conversation_history: List[Message] = []
        # Shared manager assembly — identical to the web console's (see
        # core.session.build_session_state). Keep the legacy attribute names
        # (including the `provder_manager` typo) so the rest of this file and
        # its message handlers are untouched.
        self.state = build_session_state(self.config, self.credentials, mode=mode)
        self.kernel = SessionKernel(self.state)
        self.provder_manager = self.state.provider_manager
        self.mode_manager = self.state.mode_manager
        self.verbosity_manager = self.state.verbosity_manager
        self.approval_mode_manager = self.state.approval_mode_manager
        self.startup_approval_mode: Optional[ApprovalMode] = None
        self.continuation_manager = self.state.continuation_manager
        self.reasoning_effort_manager = self.state.reasoning_effort_manager
        self.console = self._create_console()
        self.output_sink = self._create_output_sink()
        self.input_manager = self._create_input_manager()
        user_approvals_path = Path(self.config.user_approvals_path).expanduser()
        project_approvals_source = default_approvals_source(
            start_dir=Path(__file__).resolve().parent
        )
        rules_engine = ApprovalRulesEngine.from_files(
            user_approvals_path, project_approvals_source
        )
        self.tool_approval_helper = self._create_approval_helper(rules_engine)
        self.workspace_manager = self.state.workspace_manager
        self.skill_manager = self.state.skill_manager
        self.agent_manager = self.state.agent_manager
        self.agent_registry = self.state.agent_registry
        http_profiles = load_http_profiles(
            self.config.http_profiles_path,
            allow_unresolved=True,
        )
        self.tools: List[BaseTool] = ToolSuite.get_tools(
            http_profiles,
            ledger_getter=lambda: self._findings_ledger,
            config=self.config,
            credentials=self.credentials,
            credential_prompt=self.prompt_for_credential,
        )
        self.tools.append(
            SkillTool(
                self.skill_manager,
                credentials=self.credentials,
                credential_prompt=self.prompt_for_credential,
                tool_names=lambda: {tool.name for tool in self.tools},
            )
        )
        self.engagement_store = self.state.engagement_store
        self._knowledge_base: Optional[EngagementKnowledgeBase] = None
        self._findings_ledger: Optional[FindingsLedger] = None
        if self.config.kb_enabled:
            self.tools.append(RecallTool(lambda: self._knowledge_base))
            self.tools.append(
                LedgerTool(
                    ledger_getter=lambda: self._findings_ledger,
                    engagement_id_getter=lambda: self.engagement_store.engagement_id,
                )
            )
        # Shared master tool pool — top-level agents draw their tool set from
        # here, and nested agents from their parent's share of it. The spawn
        # tool itself is appended afterward and intentionally not in the pool;
        # agents receive a SpawnAgentTool reconstructed at their depth (see
        # `agent_tool.py`). Keep this list so reloads also update the tools
        # available to future agents.
        self._master_tools = list(self.tools)
        self.agent_focus = AgentFocusManager()
        self.agent_review = AttachedAgentReview(
            self.agent_focus,
            self.input_manager,
            self.tool_approval_helper,
            self.approval_mode_manager,
            self.output_sink,
        )
        self.agent_supervisor = AgentSupervisor(
            self.agent_registry,
            workspace_manager=self.workspace_manager,
            engagement_store=self.engagement_store,
            max_concurrent=self.config.agent_max_concurrent,
        )
        self.tools.append(
            SpawnAgentTool(
                disabled_tools=disabled_tools(self.tools),
                agent_manager=self.agent_manager,
                master_tools=self._master_tools,
                provider_getter=lambda: self.provder_manager.provider,
                routing_getter=self.provder_manager.get_agent_routing_policy,
                registry=self.agent_registry,
                supervisor=self.agent_supervisor,
                parent_depth=0,
                max_batch=self.config.agent_max_batch,
                max_iterations=self.config.agent_max_iterations,
                master_engagement_store=self.engagement_store,
                knowledge_base_getter=lambda: self._knowledge_base,
                temperature=self.config.agent_temperature,
                effort_getter=lambda: self.reasoning_effort_manager.for_agents,
                max_response_tokens=self.config.max_response_tokens,
                review_gate=self.agent_review,
                deny_rules=AgentDenyRules(rules_engine, self.approval_mode_manager),
            )
        )
        self.tools.append(AgentWaitTool(self.agent_supervisor))
        # Main model only: agents get their profile's tools without loading.
        self.tools.append(
            LoadToolsTool(
                lambda: self.tools,
                lambda: self.engagement_store,
                mcp_schema_limit=self.config.mcp_defer_schema_bytes,
            )
        )
        self.mcp: Optional[McpManager] = None
        if self.config.mcp_enabled:
            self.mcp = McpManager(
                resolve_config_path(self.config.mcp_config_path),
                credentials=self.credentials,
                untrusted_names=self.config.untrusted_env_names,
                on_warning=self._print_mcp_warning,
            )
        self._mcp_elicitor = CliElicitor(self)
        self.local_browser = LocalBrowser()
        self.agent_attach = AgentAttachView(
            self.console, self.agent_supervisor, self.agent_focus, self.output_sink
        )
        self.input_manager.set_status_provider(self._agent_status_strip)
        self.agent_supervisor.subscribe(self._wake_on_finished_report)
        self.token_tracker = self.state.token_tracker
        self.compactor: Optional[ContextCompactor] = None
        self._compaction_warning_shown = False
        self._transient_system_prompts: List[str] = []
        self._switcher_task: Optional["asyncio.Task[None]"] = None
        self._switcher_handoff: Optional["asyncio.Task[None]"] = None
        self.engine = ConversationEngine()

    # Front-end hooks: the terminal CLI's defaults; the TUI host overrides them.

    def _create_console(self) -> Console:
        return console

    def _create_output_sink(self) -> OutputSink:
        return BufferingSink(
            ConsoleSink(self.console, stream=self.config.stream_output)
        )

    def _create_input_manager(self) -> InputManager:
        return InputManager(self.console)

    def _create_approval_helper(
        self, rules_engine: ApprovalRulesEngine
    ) -> ToolApprovalCliHelper:
        return ToolApprovalCliHelper(self.input_manager, rules_engine)

    async def run_external_editor(self, command: list[str]) -> None:
        """Run `/prompt`'s editor; the terminal CLI is idle while it waits."""
        await run_editor_in_thread(command)

    def show_composed_message(self, text: str) -> None:
        """Show a message sent from outside the prompt; the CLI does not echo it."""

    def _print_mcp_warning(self, text: str) -> None:
        self.console.print(f"[yellow]MCP: {escape(text)}[/yellow]")

    def reload_tools(self) -> None:
        """Refresh search registration without resetting stateful session tools."""
        search_tools = ToolSuite.get_search_tools(
            config=get_config(reload=True),
            credentials=self.credentials,
            credential_prompt=self.prompt_for_credential,
        )
        # Mutate the shared lists so existing delegates see the updated pool
        # when building new agents. Running agents keep their current tools.
        for tools in (self.tools, self._master_tools):
            tools[:] = [
                tool for tool in tools if tool.name != "web_search"
            ] + search_tools

    async def reload_skills(self) -> SkillReload:
        """Rescan the skill directories for this conversation and future agents."""
        self.skill_manager, report = await asyncio.to_thread(
            self.skill_manager.reloaded
        )
        self.state.skill_manager = self.skill_manager
        for tools in (self.tools, self._master_tools):
            use_catalog(tools, self.skill_manager)
        report.prompt_updated = sync_skill_catalog(
            self.conversation_history,
            self.mode_manager.current_mode,
            {tool.name for tool in self.tools},
            self.skill_manager.get_catalog_summary(),
            self.agent_manager.get_index_summary(unoffered_tools(self.tools)),
            self.verbosity_manager.current,
        )
        return report

    def warn_ignored_env_settings(self) -> None:
        """Name the settings a working-directory `.env` was not allowed to set."""
        warning = self.config.ignored_env_warning()
        if warning:
            self.console.print(f"[yellow]{escape(warning)}[/yellow]")

    async def start_mcp(self) -> None:
        """Connect the configured MCP servers and register their tools."""
        if self.mcp is None:
            return
        reserved = {
            tool.name for tool in self.tools if not isinstance(tool, McpServerTool)
        }
        await self.mcp.start(reserved)
        for warning in self.mcp.warnings():
            self.console.print(f"[yellow]mcp.json: {escape(warning)}[/yellow]")
        if self.mcp.load_error:
            self.console.print(
                f"[red]MCP disabled:[/red] {escape(self.mcp.load_error)}"
            )
            return
        self.register_mcp_tools()
        rows = self.mcp.status()
        connected = [row for row in rows if row.state == "connected"]
        failed = [row for row in rows if row.state.startswith(("failed", "invalid"))]
        if connected:
            self._announce_mcp_connected(len(connected), len(self.mcp.tools()))
        for row in failed:
            self.console.print(
                f"[yellow]MCP server {escape(row.key)}: {escape(row.state)}[/yellow]"
            )

    async def prompt_missing_mcp_keys(self) -> None:
        """Ask for the keys that kept servers from starting, then connect them."""
        if self.mcp is None:
            return
        keys = [row.key for row in self.mcp.status()]
        results = await connect_with_missing_keys(self, keys)
        if not results:
            return
        self.register_mcp_tools()
        for key, error in results.items():
            if error:
                self.console.print(f"[red]{escape(key)}: {escape(error)}[/red]")
            else:
                self.console.print(f"[green]✓[/green] Connected {escape(key)}")

    def _announce_mcp_connected(self, servers: int, tools: int) -> None:
        self.console.print(
            f"[dim]MCP: {servers} server(s) connected, {tools} tool(s).[/dim]"
        )

    def register_mcp_tools(self) -> None:
        """Swap the MCP and local browser tools; changes the cached prefix once."""
        mcp_tools = self.mcp.tools() if self.mcp is not None else []
        # Mutate the shared lists so future agents and nested delegates see the
        # same pool. Agents only receive a tool their profile names explicitly.
        for tools in (self.tools, self._master_tools):
            tools[:] = [
                t for t in tools if not isinstance(t, McpServerTool)
            ] + mcp_tools
        # Main assistant only: agents draw from `_master_tools`, and their
        # whitelisted calls bypass approval.
        self.tools.extend(self.local_browser.tools())

    async def disconnect_local_browser(self) -> bool:
        """Withdraw the local browser and its tools; the operator's tabs stay open."""
        try:
            disconnected = await self.local_browser.disconnect()
        except BaseException:
            # A failed shutdown has already dropped the connection and its tools.
            self.register_mcp_tools()
            raise
        if not disconnected:
            return False
        self.register_mcp_tools()
        self.console.print(f"[dim]{BROWSER_DISCONNECTED}[/dim]")
        return True

    def _withdraw_lost_local_browser(self) -> None:
        """Stop offering the tools of a browser server that died since last turn."""
        if not self.local_browser.lost_tools(self.tools):
            return
        self.register_mcp_tools()
        self.console.print(f"[yellow]{BROWSER_LOST}[/yellow]")

    async def apply_mcp_tool_changes(self) -> None:
        """Re-register servers that changed their tools; only at a turn boundary."""
        if self.mcp is None:
            return
        changed = await self.mcp.apply_tool_changes()
        if not changed:
            return
        self.register_mcp_tools()
        self.console.print(
            f"[dim]MCP tools changed on {escape(', '.join(changed))}; the next "
            "request rebuilds the provider's prompt cache.[/dim]"
        )

    async def shutdown_mcp(self) -> None:
        """Close every MCP connection so no server process outlives Kerkov."""
        try:
            await self.local_browser.disconnect()
        finally:
            if self.mcp is not None:
                await self.mcp.close()

    @cached_property
    def labs(self) -> ManagedLabs:
        return ManagedLabs()

    async def shutdown_processes(self) -> None:
        """Stop exec sessions, daemons and local lab forwards before exiting."""
        try:
            stopped = await get_process_supervisor().shutdown()
        finally:
            await self.labs.connections.close()
        if stopped:
            self.console.print(
                f"[dim]Stopped {len(stopped)} running process(es).[/dim]"
            )

    async def _reconfigure_context_for_provider(self) -> None:
        """Re-sync the context window to the active provider/model.

        Called after provider or model switches so the compactor targets the
        new window. Tracked token history is preserved to avoid losing
        mid-conversation state.
        """
        await self._ensure_compactor()
        await self._warn_if_history_exceeds_window()

    async def _context_limits(
        self, provider: BaseLLMProvider
    ) -> tuple[int, Optional[int]]:
        """The provider's context window and the output it reserves per request."""
        max_context = (
            await provider.get_max_context_tokens() or self.config.max_context_tokens
        )
        max_output = self.config.max_response_tokens
        if max_output is None:
            max_output = await provider.get_max_output_tokens()
        return max_context, max_output

    async def _warn_if_history_exceeds_window(self) -> None:
        """Say so when a switch leaves the conversation larger than the new window.

        Compaction only runs after a completion succeeds, and none can while
        the history overflows the window, so the operator has to act.
        """
        provider = self.provder_manager.provider
        history = self.conversation_history
        if provider is None or not any(m.role != "system" for m in history):
            return
        max_context, max_output = await self._context_limits(provider)
        fit = await measure_history_fit(
            history,
            groups.visible_tools(self.tools, self.engagement_store.loaded_tools),
            self._findings_ledger,
            self.token_tracker,
            self.config,
            max_context,
            max_output,
            continuation=self._effective_continuation(),
            use_compaction_threshold=False,
        )
        if fit.budget > 0 and fit.fits(history):
            return
        self.console.print(
            f"[yellow]This conversation (about {fit.estimate(history):,} tokens) "
            f"does not fit {escape(provider.model)}'s {max_context:,}-token context "
            "window, so requests will fail. Switch to a larger-context model, or "
            "start a new conversation with /clear.[/yellow]"
        )

    async def _ensure_compactor(self) -> None:
        """Build (or refresh) the compactor for the current provider/model."""
        provider = self.provder_manager.provider
        if not provider:
            self.compactor = None
            return

        max_ctx = (
            await provider.get_max_context_tokens() or self.config.max_context_tokens
        )
        # Keyed on the live ledger, not on `kb_enabled`: opening the store can
        # fail, and telling the summarizer that facts are preserved elsewhere
        # when they are not lets it discard the only copy.
        ledger_active = self._findings_ledger is not None
        if self.compactor is None:
            self.compactor = ContextCompactor(
                token_tracker=self.token_tracker,
                max_context_tokens=max_ctx,
                threshold_pct=self.config.compaction_threshold_pct,
                summary_reserve_tokens=self.config.summary_reserve_tokens,
                ledger_active=ledger_active,
            )
        else:
            self.compactor.update_limits(max_ctx)
            self.compactor.ledger_active = ledger_active
        self._compaction_warning_shown = False

    def _append_message_to_conversation(self, msg: Message) -> None:
        """Append a message to history and engagement store."""
        self.conversation_history.append(msg)
        self.engagement_store.append_message(msg)

    def _deliver_agent_reports(self) -> int:
        """Hand the master any agent report it has not seen, exactly once.

        The mechanical half of the detached contract: `agent_wait` is how the
        model asks for a report, this is how it gets one it never asked for.
        Only the report crosses over — never the agent's chatter (see #147).
        """
        delivered = self.agent_supervisor.drain_finished_reports()
        for session, report in delivered:
            content = format_report_for_injection(session, report)
            self._append_message_to_conversation(Message(role="user", content=content))
            self._announce_report(session, report, content)
        return len(delivered)

    def _announce_report(
        self, session: AgentSession, report: AgentRunReport, content: str
    ) -> None:
        """Tell the operator a report reached the conversation."""
        if self._non_interactive:
            # No later prompt can show the conversation, so a one-shot caller
            # reading stdout needs the findings themselves.
            if self.console.is_terminal:
                self.console.print(Markdown(content))
            else:
                # Rendering Markdown would drop link URLs and clip table cells
                # at the console width, and emoji codes such as `:x:` would be
                # replaced, so redirected output stays literal.
                self.console.print(
                    content,
                    markup=False,
                    highlight=False,
                    emoji=False,
                    soft_wrap=True,
                )
            return
        self.output_sink.info(
            f"{escape(session.display_name())} finished "
            f"({report.status}) — report added to the conversation."
        )

    def _wake_on_finished_report(self, session: AgentSession, event: str) -> None:
        """End an idle prompt when a detached agent's report lands.

        Delivery happens at a turn boundary, and a master that has finished its
        turn has no next turn until the operator types — so a fire-and-forget
        `delegate` whose findings arrive during a quiet prompt would otherwise
        sit there unread. Only while focus is on the master: attached, the
        prompt belongs to the agent being watched, and its report still arrives
        the moment the user comes back.
        """
        if event != "state" or not session.is_finished:
            return
        if session.report is None or session.report_delivered:
            return
        if not session.top_level:
            # A nested child reports to its parent agent, which is blocked on
            # `agent_wait` for it — waking the master here produces a turn that
            # finds nothing of its own to deliver.
            return
        if not self.agent_focus.is_master:
            return
        self.input_manager.wake_chat_prompt()

    async def shutdown_agents(self) -> None:
        """Cancel every outstanding agent so nothing is orphaned on exit."""
        cancelled = await self.agent_supervisor.cancel_all()
        if not cancelled:
            return
        names = [
            escape(s.display_name())
            for s in (self.agent_supervisor.get(i) for i in cancelled)
            if s is not None
        ]
        self.console.print(
            f"[dim]Cancelled {len(cancelled)} running agent(s): "
            f"{', '.join(names)}[/dim]"
        )
        # Only the interrupted runs are worth a resume hint — a finished agent
        # already reported into the conversation being resumed anyway.
        for agent_id in cancelled:
            session = self.agent_supervisor.get(agent_id)
            if session is not None and session.engagement_id:
                self.console.print(
                    f"[dim]  {escape(session.display_name())} transcript: "
                    f"uv run kerkov --resume {session.engagement_id}[/dim]"
                )

    async def settle_agents_for_conversation_switch(self) -> None:
        """Close out outstanding agents before the conversation underneath changes.

        An agent's report is addressed to the engagement that spawned it, and
        `_deliver_agent_reports` runs at the next turn regardless of which
        conversation that now is — so a `/clear` or `/resume` mid-flight would
        file (and persist) one engagement's findings under another.
        """
        self.agent_attach.detach()
        if self.mcp is not None:
            # Connections persist across engagements; only in-flight work stops.
            self.mcp.cancel_inflight()
        try:
            # The operator shared these tabs with the engagement being left.
            await self.disconnect_local_browser()
        except Exception:
            # The conversation may already have changed; its agents must still go.
            logger.exception("Local browser did not shut down cleanly")
            self.console.print(
                "[yellow]The local browser was disconnected, but its server did "
                "not shut down cleanly. Details are in the session log.[/yellow]"
            )
        await self.labs.connections.close()
        await self.shutdown_agents()
        for tool in self.tools:
            tool.reset_engagement_state()
        discarded = self.agent_supervisor.discard_pending_reports()
        if discarded:
            self.console.print(
                f"[dim]Discarded {discarded} undelivered agent report(s) from "
                "the previous conversation.[/dim]"
            )

    async def run(self) -> None:
        """Run the interactive CLI loop."""
        self._display_welcome()
        if self.provder_manager.provider is None:
            selected_provider = await self._select_startup_provider()
            activated = (
                await self.activate_provider_interactive(
                    selected_provider,
                    validate_existing=True,
                )
                if selected_provider is not None
                else False
            )
            if not activated:
                self._display_provider_setup_guidance()

        while True:
            try:
                # A report that finished mid-turn could not wake the prompt then;
                # its wake was dropped. Deliver it now, before sitting back down
                # at a fresh idle prompt with the work still unread.
                if (
                    self.agent_focus.is_master
                    and self.agent_supervisor.has_undelivered_reports()
                ):
                    await self._execute_user_message_safely(AgentReportWakeMessage())
                    continue
                user_input = await self.input_manager.get_line(
                    self._prompt_html(), wakeable=True
                )
                if user_input == SWITCHER_SENTINEL:
                    await self._execute_user_message_safely(AgentsMessage())
                    continue
                if user_input == WAKE_SENTINEL:
                    await self._execute_user_message_safely(AgentReportWakeMessage())
                    continue

                user_message = InputParser.parse_for_message_type(user_input)

                logger.info(f"User message parsed: type:{type(user_message)}")
                if isinstance(user_message, GeneralMessage):
                    logger.info(f"User typed {len(user_message.user_input)} chars")
                    if self._route_input_to_focused_agent(user_message):
                        continue

                await self._execute_user_message_safely(user_message)
            except KeyboardInterrupt:
                self.console.print("\n[dim]Exiting due to keyboard interruption[/dim]")
                await self.shutdown_agents()
                self.print_resume_command()
                break
            except EOFError:
                self.console.print("\n[dim]Exiting due to end of file error[/dim]")
                await self.shutdown_agents()
                self.print_resume_command()
                break

    def _prompt_html(self) -> str:
        """The prompt prefix: mode-coloured on the master, agent-named when attached."""
        agent_id = self.agent_focus.agent_id
        if agent_id is not None:
            session = self.agent_supervisor.get(agent_id)
            if session is None:
                # A focus that no longer resolves would strand the prompt on an
                # agent nothing can detach from.
                self.agent_focus.focus_master()
            else:
                label = escape_html(agent_prompt_label(session))
                return f'<style fg="cyan">{label}</style> <b>›</b> '

        mode = self.mode_manager.current_mode
        return (
            f'<style fg="{mode.color}">{mode.name[0]}</style>'
            f' <b><style fg="cyan">You:</style></b> '
        )

    def _agent_status_strip(self) -> Optional[AnyFormattedText]:
        """The strip under the prompt: focus, plus what is running behind it."""
        sessions = [
            s
            for s in self.agent_supervisor.list()
            if s.is_active or not s.report_delivered
        ]
        if not any(s.is_active for s in sessions):
            return None
        sessions.sort(key=lambda s: not s.is_active)
        return agent_strip(sessions, focused=self.agent_focus.current)

    def _route_input_to_focused_agent(self, message: GeneralMessage) -> bool:
        """Queue chat typed at an attached agent; returns True when handled.

        Slash commands never reach here, so `/back` and `/q` keep working while
        attached. Sending the text to the master instead would be worse than
        dropping it: the user is looking at the agent's output and is
        addressing that.
        """
        text = message.user_input.strip()
        if self.agent_focus.is_master or not text:
            return False

        session = self.agent_supervisor.get(self.agent_focus.agent_id or "")
        if session is None:
            self.console.print(
                "[yellow]That agent is no longer available.[/yellow] "
                "[dim]Back on the main conversation.[/dim]"
            )
            self.console.print()
            self.agent_focus.focus_master()
            return True

        name = escape(session.display_name())
        if session.is_finished:
            self.console.print(
                f"[yellow]{name} has finished — input goes nowhere.[/yellow] "
                "[dim]`/back` returns to the main conversation.[/dim]"
            )
            self.console.print()
            return True

        session.inbox.put_nowait(text)
        # Through the agent's own sink, not the console: the line belongs in
        # its buffer so it shows up inline now and again on a re-attach.
        session.events.info(f"> {text}")
        self.console.print(
            f"[dim]Queued for {name} — it reads this at its next loop "
            "boundary, and may finish first.[/dim]"
        )
        self.console.print()
        return True

    async def run_non_interactive(
        self, inputs: List[str], *, show_welcome: bool = False
    ) -> int:
        """Process all inputs in order and return the run's exit status."""
        self.tool_approval_helper.non_interactive_auto_approve = True
        self._non_interactive = True
        self._one_shot_status = 0
        self._transient_system_prompts.append(NON_INTERACTIVE_EXECUTION_PROMPT)
        try:
            if show_welcome:
                self._display_welcome()
            for raw_input in inputs:
                user_message = InputParser.parse_for_message_type(raw_input)
                await self._execute_user_message_safely(user_message)
            await self._settle_agents_non_interactive()
            return self._one_shot_status
        finally:
            self.tool_approval_helper.non_interactive_auto_approve = False
            self._non_interactive = False
            if self._transient_system_prompts:
                self._transient_system_prompts.pop()

    def _record_one_shot_failure(self, reason: Optional[FailureReason] = None) -> None:
        """Fold a failure into the exit status; mixed causes exit `EXIT_FAILURE`."""
        if not self._non_interactive:
            return
        status = (
            EXIT_POLICY_REFUSAL
            if reason is FailureReason.POLICY_REFUSAL
            else EXIT_FAILURE
        )
        if self._one_shot_status not in (0, status):
            status = EXIT_FAILURE
        self._one_shot_status = status

    async def _settle_agents_non_interactive(self) -> None:
        """Let detached agents finish before a one-shot invocation exits.

        There is no next turn to deliver into, so the reports are recorded in
        the transcript (a `--continue` picks them up) and printed. A one-shot
        run that just exits would strand the work it paid for.
        """
        outstanding = self.agent_supervisor.active()
        if not outstanding:
            self._deliver_agent_reports()
            return

        self.console.print(
            f"[dim]Waiting for {len(outstanding)} background agent(s) to "
            f"finish: {', '.join(escape(s.display_name()) for s in outstanding)}[/dim]"
        )
        outcome = await self.agent_supervisor.wait()
        for session, report in outcome.reports:
            content = format_report_for_injection(session, report)
            self._append_message_to_conversation(Message(role="user", content=content))
            self._announce_report(session, report, content)
        await self.agent_supervisor.cancel_all()

    async def _execute_user_message_safely(self, user_message: UserMessage) -> None:
        """Keep an individual command failure from terminating the CLI."""

        try:
            await user_message.execute(self)
        except Exception as exc:
            self._record_one_shot_failure()
            self._hold_queued_messages()
            error_type = type(exc).__name__
            logger.error(
                "Unhandled CLI message failure (type=%s, message_type=%s)",
                error_type,
                type(user_message).__name__,
            )
            self.console.print(
                f"[bold red]Command failed ({error_type}).[/bold red] "
                "Kerkov is still running."
            )
            self.console.print(
                "[dim]Try `/help`, or choose a provider with "
                "`/provider <name>` if setup is incomplete.[/dim]"
            )
            self.console.print()

    def _hold_queued_messages(self) -> None:
        """Keep queued input from being spent on a conversation that just failed."""
        if self.message_queue is not None:
            self.message_queue.hold()

    def _effective_continuation(self, one_shot: bool = False) -> Continuation:
        """What turns will use; `one_shot` is for before such a run has begun."""
        return self.continuation_manager.effective(one_shot or self._non_interactive)

    def _display_welcome(self) -> None:
        """Display welcome message."""
        current_mode = self.mode_manager.current_mode
        welcome_text = """
# Kerkov

Security-focused conversational AI assistant for penetration testing and security analysis.

**Mode:** {mode_name} ({mode_desc})
**Approval:** {approval_mode} · **Continuation:** {continuation} · **Verbosity:** {verbosity}
**Model:** {model} · **Effort:** {effort}
**Workspace:** {workspace}

Type `/help` for commands · `/q` to exit
        """.format(
            mode_name=current_mode.name,
            mode_desc=current_mode.description,
            continuation=self._effective_continuation().value.capitalize(),
            effort=self.reasoning_effort_manager.current.value,
            verbosity=self.verbosity_manager.current.value.capitalize(),
            approval_mode=self.approval_mode_manager.current.value.capitalize(),
            workspace=(
                str(get_current_workspace())
                if get_current_workspace()
                else "created after first message"
            ),
            model=(
                self.provder_manager.provider.model
                if self.provder_manager.provider
                else "N/A"
            ),
        )

        panel_width = min(self.console.width, 88)
        self.console.print(
            Panel(
                Markdown(welcome_text),
                border_style=current_mode.color,
                width=panel_width,
            )
        )
        self.console.print()

    def clear_history(self) -> None:
        """Clear conversation history and start a fresh session."""
        self.tool_approval_helper.clear_session_rules()
        self.conversation_history = []
        self.token_tracker.reset()
        # Until the next turn starts a new engagement, nothing may still read
        # the old one's state, such as its active workflow.
        self.engagement_store.detach()
        self.close_knowledge_base()
        self.console.print("[dim]Conversation history cleared[/dim]")
        self.console.print()

    async def switch_mode(self, mode_type: ModeType) -> Optional[Mode]:
        """Change the team role, keeping the engagement; None if it was refused."""
        old = self.mode_manager.current_mode
        if mode_type == old.mode_type:
            return old
        # Agents run under the old role's instructions, so they end before the
        # new mode shows; one that will not stop keeps the old mode in place.
        if not await self._stop_agents_for_mode_switch(old):
            return None
        if not self.conversation_history:
            return self.mode_manager.switch_mode(mode_type)
        try:
            ended = record_mode_switch(
                self.engagement_store, self.mode_manager.get_mode(mode_type)
            )
        except (OSError, ValueError) as exc:
            failure = mode_switch_save_failure(old, exc)
            self.console.print(f"[bold red]{escape(failure)}[/bold red]")
            return None
        new = self.mode_manager.switch_mode(mode_type)
        self.tool_approval_helper.clear_session_rules(keep_workspace=True)
        self._sync_mode_prompt()
        if ended:
            self.console.print(f"[dim]{ended} objective stopped.[/dim]")
        if len(self.conversation_history) > 1:
            self._note_mode_switch(old, new)
        return new

    def _note_mode_switch(self, old: Mode, new: Mode) -> None:
        # The mode is already saved, so a failed note warns without undoing it.
        note = mode_switch_message(old, new)
        self.conversation_history.append(note)
        try:
            self.engagement_store.append_message(note)
        except OSError as exc:
            warning = mode_switch_note_failure(new, exc)
            self.console.print(f"[yellow]{escape(warning)}[/yellow]")

    async def _stop_agents_for_mode_switch(self, current: Mode) -> bool:
        if not self.agent_supervisor.active():
            return True
        self.agent_attach.detach()
        self.console.print("[dim]Stopping running agents…[/dim]")
        outcome = await self.agent_supervisor.stop_all()
        if outcome.stopped:
            names = ", ".join(escape(s.display_name()) for s in outcome.stopped)
            self.console.print(
                f"[dim]Stopped {names}; what they found arrives at your next turn.[/dim]"
            )
        if outcome.still_running:
            refusal = mode_switch_refusal(
                current, [s.display_name() for s in outcome.still_running]
            )
            self.console.print(f"[bold red]{escape(refusal)}[/bold red]")
            return False
        return True

    def _sync_mode_prompt(self) -> None:
        self._sync_prompt(
            self.conversation_history,
            self.mode_manager.current_mode,
            self.verbosity_manager.current,
        )

    def _sync_prompt(
        self, history: List[Message], mode: Mode, verbosity: Verbosity
    ) -> None:
        """Rebuild `history`'s system message for `mode` and `verbosity`."""
        apply_verbosity_to_system_prompt(history, verbosity)
        sync_mode_prompt(
            history,
            mode,
            {tool.name for tool in self.tools},
            self.skill_manager.get_catalog_summary(),
            self.agent_manager.get_index_summary(unoffered_tools(self.tools)),
            verbosity,
        )

    def set_startup_approval(self, value: str) -> None:
        """Keep an explicit launch flag separate from configuration defaults."""
        self.startup_approval_mode = self.approval_mode_manager.set(ApprovalMode(value))

    def announce_startup_resume(
        self, engagement_id: str, engagement: Engangement, *, one_shot: bool = False
    ) -> None:
        """Distinguish the effective terminal setting from the saved one."""
        self.console.print(
            f"[green]✓[/green] Resumed engagement [cyan]{escape(engagement_id)}[/cyan] "
            f"({len(engagement.messages)} messages)"
        )
        saved = engagement.metadata.approval_mode
        current = self.approval_mode_manager.current.value
        if one_shot:
            return
        if current != saved:
            self.console.print(
                f"[yellow]Using {current} approvals for this run. "
                f"The saved approval mode is {escape(saved)}. "
                f"Use /approval {current} to save this change.[/yellow]"
            )
        elif current == ApprovalMode.YOLO and self.startup_approval_mode is None:
            self.console.print(
                "[bold red]This conversation uses saved YOLO mode. "
                "Tool approvals are disabled.[/bold red]"
            )

    async def restore_engagement(
        self,
        engagement_id: str,
        *,
        clear_session_rules: bool = False,
        one_shot: bool = False,
        approval_override: Optional[ApprovalMode] = None,
    ) -> Optional[Engangement]:
        """Restore CLI state from a saved engagement.

        Pure state restoration — callers handle any console output. Returns the
        loaded engagement (so callers can inspect metadata), or None if the
        engagement does not exist. Raises `EngagementRestoreError` when the
        transcript cannot be read, its metadata names a mode, verbosity,
        approval mode or workflow this build no longer has, or its history does
        not fit the current model's context window; the current conversation,
        including the store it writes to, is then unchanged. Set
        clear_session_rules=True for mid-session resumes (e.g. /resume) to drop
        approval rules from the prior session. Only terminal startup supplies
        approval_override. The saved mode must still be valid.
        """
        snapshot = await asyncio.to_thread(
            read_saved_snapshot, self.engagement_store, engagement_id
        )
        if snapshot is None:
            return None

        engagement = snapshot.engagement
        metadata = engagement.metadata
        mode_type = restored_setting(
            ModeType,
            metadata.mode,
            engagement_id,
            "mode",
            by_name=True,
        )
        verbosity = restored_setting(
            Verbosity, metadata.verbosity, engagement_id, "verbosity"
        )
        approval_mode = restored_setting(
            ApprovalMode, metadata.approval_mode, engagement_id, "approval mode"
        )
        restored_workflow(metadata.workflow, engagement_id)
        # Check the prompt resuming will send, not the one the file recorded:
        # a mode switch after the transcript began leaves the old one saved.
        self._sync_prompt(
            engagement.messages, self.mode_manager.get_mode(mode_type), verbosity
        )
        await self._check_saved_history_fits(engagement, one_shot=one_shot)
        saved_usage = await asyncio.to_thread(
            load_token_snapshot, self.engagement_store.store_dir, engagement_id
        )

        try:
            self.engagement_store.select_snapshot(snapshot)
        except (OSError, ValueError) as exc:
            raise EngagementRestoreError(
                f"Engagement '{engagement_id}' changed or became unavailable while "
                "resuming. Your current conversation is unchanged. Retry /resume."
            ) from exc
        if clear_session_rules:
            self.tool_approval_helper.clear_session_rules()

        self.token_tracker.restore(saved_usage)
        self.mode_manager.switch_mode(mode_type=mode_type)

        self.verbosity_manager.set(verbosity)
        self.approval_mode_manager.set(approval_override or approval_mode)

        self.conversation_history = engagement.messages

        workspace_path = self.workspace_manager.activate(engagement.metadata.id)
        self.tool_approval_helper.set_workspace(workspace_path)
        self._open_knowledge_base(engagement.metadata.id)

        return engagement

    async def _check_saved_history_fits(
        self, engagement: Engangement, *, one_shot: bool
    ) -> None:
        """Refuse a saved history the current model cannot take.

        A resumed tracker has no usage, so compaction could never start and
        every turn would fail at the provider.
        """
        provider = self.provder_manager.provider
        if provider is None:
            # Selecting a provider later warns through the context reconfigure.
            return
        max_context, max_output = await self._context_limits(provider)
        fits = await saved_history_fits(
            engagement,
            tools=groups.visible_tools(
                without_local_browser_tools(self.tools),
                engagement.metadata.loaded_tools,
            ),
            config=self.config,
            store_dir=self.engagement_store.store_dir,
            max_context=max_context,
            max_output=max_output,
            continuation=self._effective_continuation(one_shot),
        )
        if not fits:
            raise EngagementRestoreError(
                f"Engagement '{engagement.metadata.id}' is too large for "
                f"{provider.model}'s {max_context:,}-token context window. Choose "
                "a larger-context model with /model or /provider first; the "
                "current conversation is unchanged."
            )

    async def get_response(self, user_message: Optional[str] = None) -> None:
        """
        Get response from LLM provider with tool execution loop.

        Args:
            user_message: User's input message
        """

        # Pressing Enter on an empty prompt is a UI no-op. In particular, do
        # not create a workspace/system-only history and send Codex an empty
        # Responses API input array, which the backend rejects with HTTP 400.
        if user_message is not None and not user_message.strip():
            return

        if not self.require_provider():
            return

        self._apply_system_prompt_if_possible()

        # Turn boundary: agents that finished while the user was typing report
        # in before the new message, which is the order they happened in.
        self._deliver_agent_reports()
        await self.apply_mcp_tool_changes()

        if user_message:
            self._append_message_to_conversation(Message.user_turn(user_message))

        await self._run_turn(
            approval=self.interactive_approval(),
            output=self.output_sink,
            interrupt_ends_turn=self.INTERRUPT_ENDS_TURN,
        )

    def require_provider(self) -> bool:
        """Whether a provider can take a turn, explaining how to pick one if not."""
        if self.provder_manager.provider:
            return True
        self._record_one_shot_failure()
        self._hold_queued_messages()
        self.console.print(
            "[bold yellow]No provider is currently initialized.[/bold yellow]",
        )
        self.console.print(
            "[dim]Use /provider <name> to switch. Selecting Codex starts "
            "browser sign-in when needed.[/dim]",
        )
        self.console.print()
        return False

    async def run_workflow_turn(
        self,
        plan_message: str,
        *,
        approval: ApprovalStrategy,
        output: OutputSink,
        overlay: str,
        tool_groups: Sequence[str] = (),
    ) -> None:
        """Send a workflow's plan as a context-only turn under its overlay."""
        self._deliver_agent_reports()
        if tool_groups:
            groups.load_tools(self.engagement_store, self.tools, tool_groups)
        self._append_message_to_conversation(
            Message(role="user", content=plan_message, context_only=True)
        )
        # interrupt_ends_turn leaves the interrupt set so the workflow can tell
        # a stopped run from a finished one; the caller resets it afterwards.
        await self._run_turn(
            approval=approval,
            output=output,
            transient_prompts=[overlay],
            interrupt_ends_turn=True,
            context_only=True,
        )

    def _has_running_agents(self) -> bool:
        return bool(self.agent_supervisor.active())

    def interactive_approval(self) -> InteractiveApproval:
        """The operator's approval path under the current approval mode."""
        return InteractiveApproval(
            self.tool_approval_helper, self.approval_mode_manager
        )

    async def _run_turn(
        self,
        *,
        approval: ApprovalStrategy,
        output: OutputSink,
        transient_prompts: Sequence[str] = (),
        interrupt_ends_turn: bool = False,
        context_only: bool = False,
    ) -> None:
        """Run the engine over the current history until the model stops."""
        self._withdraw_lost_local_browser()
        await self._ensure_compactor()

        session = self.kernel.build_loop_session(
            history=self.conversation_history,
            tools=self.tools,
            approval=approval,
            output=output,
            knowledge_base=self._knowledge_base,
            ledger=self._findings_ledger,
            compactor=self.compactor,
            interrupt=self.input_manager,
            interrupt_ends_turn=interrupt_ends_turn,
            transient_prompts=[
                *self._transient_system_prompts,
                *self.labs.connections.prompts(),
                *self.local_browser.prompts({tool.name for tool in self.tools}),
                *transient_prompts,
            ],
            one_shot=self._non_interactive,
            # Reports wake the prompt; a one-shot has none, so it must collect them.
            awaiting_agents=(
                None if self._non_interactive else self._has_running_agents
            ),
            compaction_warning_shown=self._compaction_warning_shown,
            context_only=context_only,
            message_queue=self.message_queue,
        )

        last_response: Optional[LLMResponse] = None
        async with self.terminal_turn():
            # A run without an operator cannot answer an MCP server's question.
            with answered_by(None if self._non_interactive else self._mcp_elicitor):
                try:
                    last_response = await self.engine.run_loop(session)
                    if context_only and session.outcome == "stuck":
                        # The engine holds only the queue it was given: none here.
                        self._hold_queued_messages()
                except Exception as e:
                    self._report_turn_error(e)
                finally:
                    self._compaction_warning_shown = session.compaction_warning_shown
                    if self._non_interactive and session.outcome != "completed":
                        self._record_one_shot_failure(session.failure_reason)

        self._announce_turn_end(last_response)

    def _report_turn_error(self, error: Exception) -> None:
        """Show why a turn failed, keeping the traceback in the session log."""
        self._hold_queued_messages()
        expected = isinstance(error, _PROVIDER_FAILURES)
        if expected:
            logger.warning(f"Provider failure in KerkovCLI turn: {error}")
        else:
            logger.exception(f"Exception in KerkovCLI turn: {error}")
        # Through the sink, not the console: a turn that fails while the user is
        # attached to an agent must not jump the buffer either.
        self.output_sink.error(f"Error: {escape(describe_provider_failure(error))}")
        log_path = session_log_path()
        if self.config.log_level == "DEBUG":
            trace = "".join(traceback.format_exception(error))
            self.output_sink.info(escape(trace))
        elif not expected and log_path:
            self.output_sink.info(
                f"The traceback is in the session log: {escape(log_path)}"
            )

    def _announce_turn_end(self, last_response: Optional[LLMResponse]) -> None:
        """Surface a turn that ended with no visible text, or left agents running."""
        running = self.agent_supervisor.active()
        no_text = (
            last_response is not None
            and not last_response.output_limit_reached
            and not (last_response.content or "").strip()
            and not last_response.tool_calls
        )
        if no_text and not running:
            self.output_sink.info("Turn complete — the model returned no text.")
        if running:
            n = len(running)
            self.output_sink.info(
                f"{n} agent{'' if n == 1 else 's'} still running — "
                f"{self.AGENTS_VIEW_HINT}; they report back automatically."
            )

    @asynccontextmanager
    async def terminal_turn(self) -> AsyncIterator[None]:
        """Keep the Ctrl-O picker and interrupt watcher coordinated through a turn."""
        self._start_switcher_watch()
        try:
            self.input_manager.hold_raw_mode()
            yield
        finally:
            try:
                await self._stop_switcher_watch()
            finally:
                self.input_manager.release_raw_mode()

    def _start_switcher_watch(self) -> None:
        """Listen for a mid-turn Ctrl-O for as long as the turn runs."""
        if self._switcher_task is not None:
            return
        self.input_manager.switcher_requested.clear()
        self._switcher_task = asyncio.create_task(self._watch_for_switcher())

    async def _stop_switcher_watch(self) -> None:
        task, handoff = self._switcher_task, self._switcher_handoff
        self._switcher_task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(f"Agent switcher watch failed: {exc}")
        if handoff is not None:
            # The picker is shielded from the watcher's cancellation: the turn
            # finishing is no reason to yank a menu out from under the user.
            try:
                await handoff
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.error(f"Agent switcher handoff failed: {exc}")
        # The handoff restores the Escape watcher when the turn was mid-await;
        # nothing stops it once the turn is over, and prompt_toolkit is next.
        self.input_manager.stop_watching_for_interrupt()

    async def _watch_for_switcher(self) -> None:
        """Open the agent picker whenever Ctrl-O lands during a turn.

        `_await_interruptible` rebuilds the cbreak watcher around every awaited
        coroutine, so the request arrives on the manager rather than from a
        thread this could join; the turn keeps running underneath the picker.
        """
        while True:
            await self.input_manager.switcher_requested.wait()
            self._switcher_handoff = asyncio.create_task(self._open_switcher())
            try:
                await asyncio.shield(self._switcher_handoff)
            finally:
                self._switcher_handoff = None

    async def _open_switcher(self) -> None:
        """Hand stdin to the picker and give it back exactly as it was."""
        with self.output_sink.suspend_status():
            # Claim inside the handoff so checking availability and taking
            # ownership are atomic with respect to approval takeovers.
            async with self.input_manager.picker_ownership():
                await self._execute_user_message_safely(AgentsMessage())

    def _apply_system_prompt_if_possible(self) -> None:
        """
        Applies system prompt if this is the first message in a conversation.
        Also starts a new persistence engagement if needed.
        """
        if len(self.conversation_history) == 0:
            system_prompt = build_system_prompt(
                self.mode_manager.current_mode,
                {tool.name for tool in self.tools},
                self.skill_manager.get_catalog_summary(),
                self.agent_manager.get_index_summary(unoffered_tools(self.tools)),
                self.verbosity_manager.current,
            )

            system_message = Message(role="system", content=system_prompt)

            model = (
                self.provder_manager.provider.model
                if self.provder_manager.provider
                else "unknown"
            )
            engagement_id = self.engagement_store.start_engagement(
                mode=self.mode_manager.current_mode.name,
                model=model,
                verbosity=self.verbosity_manager.current.value,
                approval_mode=self.approval_mode_manager.current.value,
            )
            workspace_path = self.workspace_manager.activate(engagement_id)
            self.tool_approval_helper.set_workspace(workspace_path)
            self._open_knowledge_base(engagement_id)
            self._announce_workspace(workspace_path)
            self._append_message_to_conversation(system_message)

    def _announce_workspace(self, workspace_path: Path) -> None:
        """Say where a new engagement's artifacts go."""
        self.console.print(f"[dim]Workspace: {escape(str(workspace_path))}[/dim]")

    def engagement_workspace(self) -> Optional[Path]:
        """The run workspace, starting the engagement if this is its first turn."""
        self._apply_system_prompt_if_possible()
        return get_current_workspace()

    def get_resource_ledger(self, *, create: bool = False) -> Optional[FindingsLedger]:
        """Open local inventory on first add; listing never starts a conversation."""
        if not self.config.kb_enabled:
            raise ValueError("Assets and targets require KB_ENABLED=true.")
        if create:
            self._apply_system_prompt_if_possible()
        if self._findings_ledger is None and self.conversation_history:
            raise ValueError("The engagement ledger is unavailable; try /resume.")
        return self._findings_ledger

    def close_knowledge_base(self) -> None:
        """Release the current store without clearing the conversation."""
        store, self._knowledge_base = self._knowledge_base, None
        self._findings_ledger = None
        if store is not None:
            store.close()

    def _open_knowledge_base(self, engagement_id: str) -> None:
        """Open the knowledge base for the engagement tree `engagement_id` is in.

        Resolves to the root first: resuming an agent sub-run should reattach to
        its master's store, not mint a second one.
        """
        if not self.config.kb_enabled:
            return
        try:
            root_id = resolve_root_engagement_id(
                engagement_id, self.engagement_store.parent_engagement_id_of
            )
            if (
                self._knowledge_base is not None
                and self._knowledge_base.root_engagement_id == root_id
            ):
                return
            self.close_knowledge_base()
            backend = (
                resolve_embedding_backend(self.config.kb_embedding_provider)
                if self.config.kb_embeddings
                else None
            )
            self._knowledge_base = open_knowledge_base(
                root_id,
                self.engagement_store.store_dir,
                embedding_backend=backend,
            )
            self._findings_ledger = FindingsLedger(self._knowledge_base)
            logger.info(f"Knowledge base ready: {self._knowledge_base.path}")
        except Exception as e:
            # Recall is an enhancement; a broken store must not stop the CLI.
            logger.warning(f"Could not open knowledge base for {engagement_id}: {e}")
            self._knowledge_base = None
            self._findings_ledger = None

    def get_resume_command_message(self) -> str:
        """Return the resume command for the current engagement, if one exists."""
        engagement_id = self.engagement_store.engagement_id
        if not engagement_id:
            return "No active engagement has been saved yet, so there is no resume command."
        shell = ""
        if sys.platform != "win32":
            argument = shlex.quote(engagement_id)
        elif re.fullmatch(r"[A-Za-z0-9_.-]+", engagement_id):
            argument = engagement_id
        elif re.search(r"[$`%!\u201c-\u201e]", engagement_id):
            # PowerShell also recognizes typographic quotes. Double each kind
            # of apostrophe inside the literal to preserve the original path.
            shell = " in PowerShell"
            literal = re.sub(r"(['\u2018-\u201b])", r"\1\1", engagement_id)
            argument = f"'{literal}'"
        else:
            argument = f'"{engagement_id}"'
        return f"Resume this session{shell} with: uv run kerkov --resume {argument}"

    def print_resume_command(self) -> None:
        """Print the resume command after an interactive session exits."""
        if getattr(self, "_resume_command_printed", False):
            return
        self._resume_command_printed = True
        self.console.print(
            Text(self.get_resume_command_message(), style="dim"), soft_wrap=True
        )

    def quit(self) -> None:
        self.print_resume_command()
        sys.exit(self._one_shot_status if self._non_interactive else 0)
