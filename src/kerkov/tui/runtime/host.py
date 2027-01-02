"""TuiHost: the CLI's session, engine and cleanup, presented by the TUI.

`KerkovCLI` already owns everything a conversation needs: the engine and
`LoopSession`, the agent supervisor, MCP, the knowledge base and ledger, the
workspace, and the quit/switch cleanup paths. The host extends it and swaps in
the TUI's console, output sink, input adapter, approval prompt and editor
handoff, so slash command handlers written for the CLI keep working unchanged.
"""

from __future__ import annotations

import asyncio
import signal
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Callable, Iterator, Optional, Tuple

from rich.console import RenderableType
from rich.markup import escape
from rich.text import Text
from textual.app import SuspendNotSupported

from kerkov.agents.agent_session import AgentSession
from kerkov.agents.models import AgentRunReport
from kerkov.cli.agent_transcript import show_agent_run_if_agent
from kerkov.cli.external_prompt_delegate import EditorUnavailableError
from kerkov.cli.input_parser import GeneralMessage, InputParser
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.messages.agents_message import AgentReportWakeMessage
from kerkov.cli.messages.clear_message import ClearMessage
from kerkov.cli.messages.engagements_message import EngagementsMessage
from kerkov.cli.messages.resume_message import ResumeMessage
from kerkov.cli.messages.user_message import UserMessage
from kerkov.cli.messages.workflow_message import WorkflowMessage
from kerkov.core.config_manager import ConfigManager
from kerkov.core.engagement.engagement_restore import EngagementRestoreError
from kerkov.core.engagement.engagement_store import Engangement
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.process.session_registry import get_session_registry
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import (
    ApprovalRulesEngine,
    escape_display_controls,
)
from kerkov.core.session.message_queue import MessageQueue, QueuedMessage
from kerkov.core.session.modes import ModeType
from kerkov.core.update_check import start_update_check
from kerkov.models.basic_models import LLMResponse
from kerkov.providers.labels import active_provider_label
from kerkov.tui.dialogs.info import WaitDialog
from kerkov.tui.keymap import key_hint
from kerkov.tui.runtime.agents import TuiAgentAttach
from kerkov.tui.runtime.approval import (
    TuiApprovalHelper,
    enables_yolo,
    next_approval_mode,
)
from kerkov.tui.runtime.console import TuiConsole
from kerkov.tui.runtime.history import rows_from_history
from kerkov.tui.runtime.input import TuiInputManager
from kerkov.tui.runtime.native import run_native
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import (
    NoticeRow,
    StoreEvent,
    ToolState,
    TranscriptStore,
)
from kerkov.tui.runtime.summary import (
    EngagementSummary,
    engagement_cost,
    ledger_counts,
    service_states,
)
from kerkov.tui.status import StatusState
from kerkov.tui.workers import deferred

if TYPE_CHECKING:
    from kerkov.tui.app import KerkovTui

logger = get_logger("TuiHost")

_CONVERSATION_SWITCHES = (ClearMessage, ResumeMessage, EngagementsMessage)


def _ignore_sigint(signum: int, frame: Optional[FrameType]) -> None:
    """Swallow a Ctrl+C meant for the editor."""


@contextmanager
def _sigint_left_to_the_editor() -> Iterator[None]:
    """Keep Kerkov running when Ctrl+C interrupts the editor it handed off to.

    The suspended terminal delivers SIGINT to the whole foreground process
    group, Kerkov included. A Python handler, unlike `SIG_IGN`, is reset to the
    default when the editor starts, so the editor itself stays interruptible.
    """
    previous = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or previous is None:
        yield
        return
    signal.signal(signal.SIGINT, _ignore_sigint)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


class TuiHost(KerkovCLI):
    console: TuiConsole
    input_manager: TuiInputManager  # type: ignore[assignment]

    AGENTS_VIEW_HINT = "/agents to view"
    INTERRUPT_ENDS_TURN = True

    def __init__(self, mode: Optional[ModeType] = None) -> None:
        self.store = TranscriptStore()
        self.queue = self.message_queue = MessageQueue(self._on_queue_changed)
        super().__init__(mode=mode)
        self.app: Optional["KerkovTui"] = None
        self.running = False
        # Whether the operator interrupted the current or latest message.
        self.interrupted = False
        # Set when an interrupted turn leaves reports waiting: only the next
        # message or a later completion may deliver them, not a local command
        # or a return from an agent view.
        self.reports_held = False
        # False until `start()` has connected the provider and registered MCP
        # tools; a turn sent earlier would run without them.
        self.ready = False
        # What `start()` is doing, for the loading screen.
        self.startup_phase = "starting"
        # Bumped by every summary read and every engagement switch, so a read
        # that finishes late cannot replace a newer engagement's summary.
        self._summary_generation = 0
        # The ledger read last shown, as its store and revision.
        self._shown_ledger: Optional[tuple[object, str]] = None
        self._reading_ledger = False
        self._closed = False
        self._exit_notices_from: Optional[int] = None
        self._message_start: Optional[int] = None
        self._running_message: Optional[UserMessage] = None
        # Entries that a running command would leave behind if it changes the
        # conversation, and whether it has.
        self._unsent_before: frozenset[str] = frozenset()
        self._conversation_opened = False
        # A `/clear` or `/resume` the operator ran directly has not settled, so
        # which conversation new input belongs to is not known yet.
        self.switch_pending = False
        self._workspace_path: Optional[tuple[str, Path]] = None
        # Notice rows printed while starting, until the first message drops them.
        self._startup_notices: set[int] = set()
        self._update_check: asyncio.Task[None] | None = None
        # Set by the launcher for --resume / --continue; restored in start().
        self.startup_engagement_id: Optional[str] = None
        self.store.subscribe(self._on_store_event)
        self.agent_attach = TuiAgentAttach(  # type: ignore[assignment]
            self.agent_focus, lambda: self.app
        )

    # Front-end hooks ------------------------------------------------------

    def _create_console(self) -> TuiConsole:
        return TuiConsole(self.store)

    def _create_output_sink(self) -> TuiOutputSink:
        return TuiOutputSink(
            self.store,
            stream=self.config.stream_output,
            model_getter=self.model_identity,
        )

    def _create_input_manager(self) -> TuiInputManager:  # type: ignore[override]
        return TuiInputManager()

    def _create_approval_helper(
        self, rules_engine: ApprovalRulesEngine
    ) -> TuiApprovalHelper:
        return TuiApprovalHelper(self.input_manager, self.store, rules_engine)

    async def run_external_editor(self, command: list[str]) -> None:
        if self.app is None:
            await super().run_external_editor(command)
            return
        failure: Optional[Exception] = None
        try:
            with self.app.suspend(), _sigint_left_to_the_editor():
                # Blocking the loop on purpose: nothing may draw while the editor
                # owns the terminal, so running agents pause until it exits.
                try:
                    subprocess.run(command, check=True)
                except Exception as exc:
                    # Textual resumes the driver only when the suspend body exits
                    # normally; raising here would leave the TUI without input.
                    failure = exc
        except SuspendNotSupported:
            raise EditorUnavailableError(
                "This terminal cannot hand control to an editor; "
                "use /prompt <path> instead."
            ) from None
        if failure is not None:
            raise failure

    def show_composed_message(self, text: str) -> None:
        self._drop_startup_notices()
        self.store.add_user(text)

    def _announce_mcp_connected(self, servers: int, tools: int) -> None:
        # The home briefing and the sidebar show connected servers; a notice
        # would only crowd the home view before anything has been typed.
        return None

    # Lifecycle ------------------------------------------------------------

    def attach(self, app: "KerkovTui") -> None:
        self.app = app
        self.input_manager.attach(app, wake=self._wake_for_reports)
        self.refresh_status()

    async def start(self) -> None:
        """Connect the provider and MCP servers once the app is on screen."""
        try:
            await self._start()
        finally:
            self._startup_notices = {
                row.id for row in self.store.rows if isinstance(row, NoticeRow)
            }
            self.ready = True
            self.refresh_status()

    async def _start(self) -> None:
        self.warn_ignored_env_settings()
        try:
            if self.provder_manager.provider is None:
                self.startup_phase = "connecting the provider"
                await self._initialize_provider()
        except SystemExit:
            # The CLI exits on an unrecoverable provider error; so does the TUI.
            if self.app is not None:
                self.app.exit(1)
            return
        if self.startup_engagement_id is not None:
            self.startup_phase = "restoring the engagement"
            await self.resume_at_start(self.startup_engagement_id)
        self.startup_phase = "starting MCP servers"
        await self.start_mcp()
        self.startup_phase = "asking for MCP server keys"
        await self.prompt_missing_mcp_keys()
        if self.provder_manager.provider is None:
            self.startup_phase = "setting up a provider"
            await self._offer_provider_setup()
        self.startup_phase = "reading the engagement summary"
        await self.refresh_summary()
        self._update_check = start_update_check(
            self.config.update_check, self._show_update
        )

    def _show_update(self, message: str) -> None:
        row = self.store.add_notice(Text(message), level="info")
        self._startup_notices.add(row.id)

    async def _offer_provider_setup(self) -> None:
        try:
            selected = await self._select_startup_provider()
            activated = (
                await self.activate_provider_interactive(
                    selected, validate_existing=True
                )
                if selected is not None
                else False
            )
        except (KeyboardInterrupt, EOFError):
            activated = False
        if not activated:
            self._display_provider_setup_guidance()

    async def shutdown(self) -> None:
        """Cancel agents, stop processes and close MCP; safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        if self._update_check is not None:
            self._update_check.cancel()
        self._exit_notices_from = len(self.store.rows)
        await self.shutdown_agents()
        try:
            await self.shutdown_processes()
        finally:
            await self.shutdown_mcp()

    def exit_notices(self) -> list[RenderableType]:
        """What shutdown printed, to repeat on the terminal after the app exits."""
        if self._exit_notices_from is None:
            return []
        return [
            row.body
            for row in self.store.rows[self._exit_notices_from :]
            if isinstance(row, NoticeRow)
        ]

    def quit(self) -> None:
        # `/q` must leave through the app so cleanup runs on its loop.
        if self.app is not None:
            self.app.call_later(self.app.action_quit)

    def print_resume_command(self) -> None:
        # Printed on the real terminal once the app has exited (see launch.py).
        return None

    def _announce_workspace(self, workspace_path: Path) -> None:
        # The sidebar and the status line show it; a row would repeat it.
        return None

    def _announce_turn_end(self, last_response: Optional[LLMResponse]) -> None:
        running = len(self.agent_supervisor.active())
        if not running or self.app is None:
            super()._announce_turn_end(last_response)
            return
        # A transcript row would outlast the agents it counts; the status line
        # keeps the live count, and the report itself lands in the transcript.
        message = f"{running} agent{'' if running == 1 else 's'} still running."
        if key := key_hint(self.app, "activity.toggle"):
            message += f" Press {key} to view."
        self.app.notify(
            f"{message} Reports arrive automatically.", timeout=6, markup=False
        )

    def _announce_report(
        self, session: AgentSession, report: AgentRunReport, content: str
    ) -> None:
        self.store.add_report(session.label(), report.status, content)

    def clear_history(self) -> None:
        super().clear_history()
        self._leave_conversation()
        self._summary_generation += 1
        kept = self._running_message_notices()
        self.store.clear()
        for notice in kept:
            self.store.add_notice(notice.body, notice.level)
        if self.app is not None:
            self.app.clear_prompt_history()
            self.app.close_panel()
            self.app.show_view("home")
            self.app.notify("New conversation.", timeout=3)

    def _running_message_notices(self) -> list[NoticeRow]:
        """What the running command printed, such as `/clear`'s notices."""
        if self._message_start is None:
            return []
        return [
            row
            for row in self.store.rows[self._message_start :]
            if isinstance(row, NoticeRow)
        ]

    async def restore_engagement(
        self,
        engagement_id: str,
        *,
        clear_session_rules: bool = False,
        one_shot: bool = False,
        approval_override: Optional[ApprovalMode] = None,
    ) -> Optional[Engangement]:
        previous_id = self.engagement_store.engagement_id
        engagement = await super().restore_engagement(
            engagement_id,
            clear_session_rules=clear_session_rules,
            one_shot=one_shot,
            approval_override=approval_override,
        )
        if engagement is not None:
            self._conversation_opened = True
            if engagement.metadata.id != previous_id:
                self._leave_conversation()
            self._summary_generation += 1
            self.store.replace_rows(
                rows_from_history(self.store, self.conversation_history)
            )
            if self.app is not None:
                if engagement.metadata.id != previous_id:
                    self.app.clear_prompt_history()
                self.app.close_panel()
                self.app.show_view("session")
            self.refresh_status()
        return engagement

    async def resume_at_start(self, engagement_id: str) -> bool:
        """Restore `--resume`/`--continue` once the app is up; False on failure."""
        if show_agent_run_if_agent(self.console, self.engagement_store, engagement_id):
            if self.app is not None:
                self.app.show_view("session")
            return False
        try:
            engagement = await self.restore_engagement(
                engagement_id, approval_override=self.startup_approval_mode
            )
        except EngagementRestoreError as exc:
            self.console.print(f"[red]Could not resume:[/red] {escape(str(exc))}")
            return False
        if engagement is None:
            self.console.print(
                f"[red]Engagement '{escape(engagement_id)}' not found.[/red]"
            )
            return False
        self.announce_startup_resume(engagement_id, engagement)
        return True

    # Input ----------------------------------------------------------------

    def is_command(self, text: str) -> bool:
        return not isinstance(InputParser.parse_for_message_type(text), GeneralMessage)

    def is_conversation_switch(self, text: str) -> bool:
        return isinstance(
            InputParser.parse_for_message_type(text), _CONVERSATION_SWITCHES
        )

    def enqueue(self, text: str) -> QueuedMessage:
        return self.queue.add(text.strip(), is_command=self.is_command(text))

    def waits_behind_queue(self, text: str) -> bool:
        """Whether idle input must follow what is queued.

        A command runs past a held queue: the operator may need it, such as
        `/provider`, before sending the rest.
        """
        return bool(self.queue.entries) and (
            self.queue.ready or not self.is_command(text)
        )

    def start_next(self) -> None:
        """Start the next turn if idle: on a queued entry, else on waiting reports.

        A turn started on an entry delivers the reports too, so a finished agent
        and a queued message never start one each.
        """
        if self.app is None or self.app.busy or self._closed:
            return
        entry = self.queue.take_next()
        if entry is not None:
            self.app.run_queued(entry)
        else:
            self.deliver_waiting_reports()

    def discard_queue(self) -> None:
        self.queue.discard({entry.id for entry in self.queue.entries})

    def _leave_conversation(self) -> None:
        """Drop what was queued for the conversation being left."""
        self._conversation_opened = True
        self.queue.discard(self._unsent_before)

    def _on_queue_changed(self) -> None:
        if self.app is not None:
            self.app.queue_changed()
            self.refresh_status()

    async def submit(self, text: str, *, queued: bool = False) -> None:
        """Run one line of operator input: a chat message or a slash command."""
        message = InputParser.parse_for_message_type(text)
        if isinstance(message, GeneralMessage):
            self._drop_startup_notices()
            self.store.add_user(text)
        elif self.app is not None and enables_yolo(
            message, self.approval_mode_manager.current
        ):
            if not await self.app.confirm_yolo():
                self.store.add_notice(
                    "[dim]YOLO not enabled; approvals unchanged.[/dim]", level="info"
                )
                return
        await self.run_message(message, queued=queued)

    def _drop_startup_notices(self) -> None:
        """Home showed what startup printed; a new conversation starts without it."""
        startup, self._startup_notices = self._startup_notices, set()
        if startup and not self.conversation_history:
            self.store.remove_rows(startup)

    def cycle_approval_mode(self) -> ApprovalMode:
        """strict → normal → permissive; yolo is never a keypress away."""
        mode = self.approval_mode_manager.set_for_engagement(
            next_approval_mode(self.approval_mode_manager.current),
            self.engagement_store,
        )
        self.refresh_status()
        return mode

    def engagement_workspace_path(self) -> Optional[Path]:
        """The live conversation's run workspace; None before its first turn."""
        engagement_id = self.engagement_store.recorded_id
        if engagement_id is None or not self.conversation_history:
            return None
        cached = self._workspace_path
        if cached is None or cached[0] != engagement_id:
            path = self.workspace_manager.path_for_engagement(engagement_id)
            cached = self._workspace_path = (engagement_id, path)
        return cached[1]

    async def run_message(self, message: UserMessage, *, queued: bool = False) -> None:
        self.running = True
        self.interrupted = False
        self._running_message = message
        self._conversation_opened = False
        self.switch_pending = not queued and isinstance(message, _CONVERSATION_SWITCHES)
        # What follows a queued command was queued for where the command leads.
        self._unsent_before = (
            frozenset()
            if queued
            else frozenset(entry.id for entry in self.queue.entries)
        )
        self._message_start = len(self.store.rows)
        # Each message runs in its own worker task, and the workspace is a
        # context variable: what an earlier message activated is not visible
        # here, so tools would fall back to the process's working directory.
        workspace = set_current_workspace(self.engagement_workspace_path())
        self.refresh_status()
        try:
            if not await self._run_native_safely(message):
                await self._execute_user_message_safely(message)
        except (KeyboardInterrupt, EOFError):
            self.store.add_notice("[dim]Cancelled.[/dim]", level="info")
        finally:
            reset_current_workspace(workspace)
            if (
                queued
                and isinstance(message, _CONVERSATION_SWITCHES)
                and not self._conversation_opened
            ):
                # What follows was written for a conversation that did not open.
                self.queue.hold()
            self.running = False
            self.switch_pending = False
            self._running_message = None
            self._message_start = None
            self.input_manager.reset_interrupt()
            self.refresh_status()
        if self.interrupted and self.agent_supervisor.has_undelivered_reports():
            # Delivering now would start a new turn right after the stop.
            self.reports_held = True
            if not self.queue.has_message:
                self.store.add_notice(
                    "[dim]Agent reports are waiting. "
                    "Your next message delivers them.[/dim]",
                    level="info",
                )
        # Sidebar reads can outlast a turn and must not block the next one.
        if self.app is not None:
            self.app.run_worker(
                deferred(self.refresh_summary), group="summary", exit_on_error=False
            )

    async def _run_native_safely(self, message: UserMessage) -> bool:
        """A TUI-native command; a failure is reported like a handler's."""
        try:
            return await run_native(self, message)
        except Exception as exc:
            logger.error(f"TUI command failed: {type(exc).__name__}: {exc}")
            self._hold_queued_messages()
            self.store.add_notice(
                f"[bold red]Command failed ({type(exc).__name__}).[/bold red]",
                level="error",
            )
            return True

    async def _run_codex_login(
        self,
        login: Callable[[ConfigManager], Tuple[bool, str]],
        action: str,
        name: str,
    ) -> bool:
        """Browser sign-in, with a wait dialog over the app while it runs."""
        app = self.app
        dialog: Optional[WaitDialog] = None
        if app is not None:
            dialog = WaitDialog(
                action,
                "Complete sign-in in the browser window Kerkov opened, then "
                "return here. Codex activates automatically.",
            )
            await app.push_screen(dialog)
        try:
            return await super()._run_codex_login(login, action, name)
        finally:
            if dialog is not None:
                # Help may be open above it; then it closes when uncovered.
                dialog.finish()

    def deliver_waiting_reports(self) -> None:
        """Wake the idle master if a finished agent's report is still undelivered."""
        if (
            not self.reports_held
            and self.agent_focus.is_master
            and self.agent_supervisor.has_undelivered_reports()
        ):
            self._wake_for_reports()

    def _wake_on_finished_report(self, session: AgentSession, event: str) -> None:
        if event == "state" and session in self.agent_supervisor.undelivered():
            # Released even while attached, so the return delivers this report.
            self.reports_held = False
        super()._wake_on_finished_report(session, event)

    def _wake_for_reports(self) -> None:
        """Deliver a finished agent's report now if the master is idle."""
        if self.app is None or self.running or self._closed:
            return
        if self.queue.ready:
            # Its turn delivers the report, unless it is a command that leaves
            # this conversation; then no turn may start here first.
            self.start_next()
            return
        self.app.run_host_message(AgentReportWakeMessage())

    def request_interrupt(self) -> None:
        self.interrupted = True
        self.input_manager.request_interrupt()

    # Status ---------------------------------------------------------------

    @property
    def running_workflow(self) -> bool:
        return isinstance(self._running_message, WorkflowMessage)

    def send_now_label(self) -> str:
        """What send now would do, naming what it stops; empty if unavailable."""
        if self.running_workflow or self.switch_pending:
            return ""
        if not self.running:
            return "send now"
        if not self.store.busy:
            return "send when the command ends"
        tool = self.store.current_tool()
        if tool is None:
            return "send now (stops the reply)"
        name = escape_display_controls(tool.name)
        if tool.state is ToolState.AWAITING_APPROVAL:
            return f"send now (withdraws {name})"
        return f"send now (stops {name})"

    def model_identity(self) -> tuple[Optional[str], Optional[str]]:
        provider = self.provder_manager.provider
        if provider is None:
            return None, None
        return active_provider_label(provider), str(provider.model)

    def status_snapshot(self, previous: StatusState) -> StatusState:
        provider, model = self.model_identity()
        workspace = self.engagement_workspace_path()
        compactor = self.compactor
        usage = self.token_tracker.snapshot()
        try:
            processes = len(get_session_registry().list_running_sessions())
        except Exception:
            processes = 0
        return previous.with_changes(
            mode=self.mode_manager.current_mode_type,
            approval_mode=self.approval_mode_manager.current.value,
            provider=provider,
            model=model,
            reasoning_effort=self.reasoning_effort_manager.current.value,
            engagement_id=self.engagement_store.engagement_id,
            workspace=str(workspace) if workspace else None,
            busy=self.running or self.store.busy,
            can_queue=not self.switch_pending,
            send_now=self.send_now_label(),
            context_tokens=usage.context_tokens or 0,
            session_tokens=usage.session_tokens,
            usage_complete=usage.complete,
            context_limit=compactor.max_tokens if compactor is not None else None,
            agents_running=len(self.agent_supervisor.active()),
            processes_running=processes,
        )

    async def refresh_summary(self) -> None:
        """Recompute the sidebar's ledger counts, cost and services."""
        self._summary_generation += 1
        generation = self._summary_generation
        engagement_id = self.engagement_store.engagement_id
        available, counts, severities = await ledger_counts(self._findings_ledger)
        cost = await engagement_cost(
            self.config, self.engagement_store.store_dir, engagement_id
        )
        if (
            generation != self._summary_generation
            or engagement_id != self.engagement_store.engagement_id
        ):
            return
        summary = EngagementSummary(
            ledger_available=available,
            ledger_counts=counts,
            finding_severities=severities,
            cost=cost,
            services=service_states(self.config, self.mcp),
        )
        if self.app is not None:
            self.app.status = self.app.status.with_changes(summary=summary)
            self.refresh_status()
            # The cost can take longer to read than a ledger write.
            self.show_ledger_again()

    def show_ledger_again(self) -> None:
        """Have the next `refresh_ledger` read the ledger even if it is unchanged."""
        self._shown_ledger = None

    async def refresh_ledger(self) -> None:
        """Show ledger writes as they land, in the sidebar and the open browser.

        The main model, agents and operator commands all write to the ledger, so
        this compares its stored revision instead of following any one of them.
        """
        store, ledger = self._knowledge_base, self._findings_ledger
        if store is None or ledger is None or self._reading_ledger or self._closed:
            return
        self._reading_ledger = True
        try:
            shown = (store, await store.ledger_revision())
            if shown == self._shown_ledger:
                return
            entries = await ledger.list()
        except Exception as exc:
            logger.debug(f"Could not check the ledger for changes: {exc}")
            return
        finally:
            self._reading_ledger = False
            if store is not self._knowledge_base:
                # Closed during the read, which may have reopened its file.
                store.close()
        if self.app is None or store is not self._knowledge_base:
            return
        self._shown_ledger = shown
        self.app.show_ledger_entries(entries)

    def _on_store_event(self, event: StoreEvent) -> None:
        # Deltas change nothing the status shows; skip the per-token work.
        if event.name != "assistant.stream.delta":
            self.refresh_status()

    def refresh_status(self) -> None:
        app = self.app
        if app is None:
            return
        try:
            snapshot = self.status_snapshot(app.status)
        except Exception as exc:
            logger.warning(f"TUI status refresh failed: {exc}")
            return
        if not snapshot.busy and snapshot.interrupt_armed:
            snapshot = snapshot.with_changes(interrupt_armed=False)
        app.status = snapshot
