"""KerkovTui: the full-screen terminal interface (experimental)."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import (
    TYPE_CHECKING,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Sequence,
    Union,
)

from textual import events
from textual.actions import ActionParseResult
from textual.app import App, ComposeResult, SystemCommand
from textual.binding import Binding, BindingsMap
from textual.dom import DOMNode
from textual.errors import NoWidget
from textual.reactive import reactive
from textual.screen import Screen
from textual.timer import Timer
from textual.widget import Widget
from textual.widgets import ContentSwitcher, Input, TextArea
from textual.worker import Worker, WorkerState

from kerkov.core.config_manager import save_user_setting
from kerkov.core.knowledge_base.models import LedgerEntry
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.session.message_queue import QueuedMessage
from kerkov.models.reasoning_effort import REASONING_EFFORT_DESCRIPTIONS
from kerkov.tui.clipboard import (
    copy_text,
    paste_text,
    terminal_pastes_right_click,
)
from kerkov.tui.dialogs import SelectDialog, SelectOption
from kerkov.tui.dialogs.confirm import ConfirmDialog
from kerkov.tui.dialogs.help import HelpDialog, help_table
from kerkov.tui.dialogs.leader import LeaderDialog
from kerkov.tui.dialogs.stack import DialogStack
from kerkov.tui.features import register_builtin_features
from kerkov.tui.keymap import (
    LEADER_COMMAND_ID,
    CommandRegistry,
    LeaderMap,
    agent_commands,
    approval_commands,
    builtin_commands,
    conversation_commands,
    direct_key_labels,
    key_hint,
    panel_commands,
    parse_key_overrides,
)
from kerkov.tui.runtime.commands import SlashCommand, slash_commands
from kerkov.tui.runtime.store import AssistantRow, StoreEvent, ToolRow, TranscriptStore
from kerkov.tui.slots import SlotRegistry
from kerkov.tui.status import StatusState
from kerkov.tui.themes import (
    DEFAULT_THEME,
    KERKOV_THEMES,
    THEME_CHOICES,
    THEME_SETTING,
    mode_accent,
)
from kerkov.tui.views.agent import AgentView
from kerkov.tui.views.home import HomeView
from kerkov.tui.views.session import SessionView
from kerkov.tui.widgets.prompt import PromptBox
from kerkov.tui.widgets.queue import ALREADY_SENT
from kerkov.tui.widgets.sidebar import sidebar_visible
from kerkov.tui.widgets.tools.group import ToolGroupHeader
from kerkov.tui.widgets.tools.registry import ToolWidget
from kerkov.tui.workers import deferred

if TYPE_CHECKING:
    from kerkov.cli.messages.user_message import UserMessage
    from kerkov.tui.runtime.host import TuiHost

logger = get_logger("KerkovTui")

SIDEBAR_SETTING = "TUI_SIDEBAR"
SIDEBAR_PREFERENCES = ("auto", "show", "hide")
LAUNCH_NOTICE = (
    "The terminal interface is experimental. "
    "Start with --interface cli to use the classic CLI."
)

# The first esc of a turn arms the interrupt; a second within this window fires.
INTERRUPT_ARM_SECONDS = 2.0
# How long quitting waits for an interrupted turn to record its partial reply.
QUIT_SETTLE_SECONDS = 3.0
QUIT_SETTLE_POLL_SECONDS = 0.05
STATUS_POLL_SECONDS = 1.0
HIDE_CURSOR = "\x1b[?25l"
# Textual keeps 64 parsed style sources and re-reads them all in order whenever a
# new widget class appears. Kerkov has more than that, so every lookup missed and
# each dialog's first opening parsed the whole stylesheet again.
CSS_PARSE_CACHE_SIZE = 512
YOLO_NOTICE = "YOLO mode: tool approvals are bypassed for this run."
RIGHT_BUTTON = 3
SEND_NOW_ALIAS = "ctrl+enter"
SWITCH_PENDING = "Send this once the conversation change finishes."

SubmitHandler = Callable[[str], Awaitable[None]]
SettingSaver = Callable[[str, str], object]
TextField = Union[Input, TextArea]


class KerkovTui(App[int]):
    """Views, overlays and global bindings; the host runs the conversation."""

    TITLE = "Kerkov"

    # No `Screen` rule here: app CSS outranks every dialog's DEFAULT_CSS, and a
    # type selector would also match each `ModalScreen`, making them opaque.
    CSS = """
    #views {
        height: 1fr;
    }
    """

    status: reactive[StatusState] = reactive(StatusState)

    def __init__(
        self,
        status: Optional[StatusState] = None,
        *,
        commands: Optional[CommandRegistry] = None,
        slots: Optional[SlotRegistry] = None,
        key_overrides: Optional[str] = None,
        sidebar_preference: Optional[str] = None,
        theme: Optional[str] = None,
        save_setting: SettingSaver = save_user_setting,
        submit_handler: Optional[SubmitHandler] = None,
        show_launch_notice: bool = True,
        splash: bool = False,
        host: Optional["TuiHost"] = None,
    ) -> None:
        self.host = host
        self.store = host.store if host is not None else TranscriptStore()
        self.commands = commands or CommandRegistry(
            [
                *builtin_commands(),
                *conversation_commands(),
                *approval_commands(),
                *agent_commands(),
                *panel_commands(),
            ]
        )
        self.slots = slots or SlotRegistry()
        if commands is None and slots is None:
            register_builtin_features(self.slots, self.commands)
        super().__init__()
        self.stylesheet._parse_cache.maxsize = CSS_PARSE_CACHE_SIZE
        # Registry commands are added per instance so features can contribute
        # commands; Textual's keymap then applies user overrides by binding id.
        bindings = self.commands.bindings()
        # Not the command's own key: hints would name it, and many terminals
        # send plain enter for it.
        alias = Binding(SEND_NOW_ALIAS, "send_now", show=False)
        self._bindings = BindingsMap.merge(
            [self._bindings, BindingsMap([alias, *bindings])]
        )
        overrides = parse_key_overrides(key_overrides, self.commands)
        if overrides.direct:
            self.set_keymap(overrides.direct)
        self.direct_keys = direct_key_labels(bindings, self._keymap)
        # Textual handles priority bindings before forwarding keys to a modal.
        effective = self._bindings.copy()
        effective.apply_keymap(self._keymap)
        self.leader_map = LeaderMap(
            self.commands,
            overrides.leader,
            priority_keys={key for key, binding in effective if binding.priority},
        )
        self._key_override_errors = overrides.errors + self.leader_map.errors
        self.leader_key = key_hint(self, LEADER_COMMAND_ID)
        self.dialogs = DialogStack(self)
        # Bumped whenever the engagement changes; a ledger read started before
        # then must not open the panel on the retired engagement's entries.
        self._panel_generation = 0
        for kerkov_theme in KERKOV_THEMES:
            self.register_theme(kerkov_theme)
        self.theme = theme if theme in self.available_themes else DEFAULT_THEME
        self.set_reactive(KerkovTui.status, status or StatusState())
        self.sidebar_preference = (
            sidebar_preference if sidebar_preference in SIDEBAR_PREFERENCES else "auto"
        )
        self._save_setting = save_setting
        self._submit_handler = submit_handler or (host.submit if host else None)
        self._show_launch_notice = show_launch_notice
        self._splash = splash
        # Set by the ctrl+c that interrupts a turn; another one then quits.
        self._ctrl_c_interrupted = False
        self._disarm_timer: Optional[Timer] = None

    # Layout ---------------------------------------------------------------

    def compose(self) -> ComposeResult:
        with ContentSwitcher(initial="home", id="views"):
            yield HomeView(splash=self._splash, id="home")
            yield SessionView(self.store, id="session")
            yield AgentView(self.store, id="agent")

    def on_mount(self) -> None:
        if self.host is not None:
            self.host.attach(self)
            self.run_worker(
                deferred(self.host.start), group="host", exit_on_error=False
            )
            # Agents and processes change outside any turn; poll their counts.
            self.set_interval(STATUS_POLL_SECONDS, self.host.refresh_status)
            self.set_interval(STATUS_POLL_SECONDS, self._poll_ledger)
            self.store.subscribe(self._on_store_event)
            if self.status.approval_mode == "yolo":
                self.notify(YOLO_NOTICE, severity="error", timeout=10)
        if self._show_launch_notice and not self._splash:
            self.notify(LAUNCH_NOTICE, title="Experimental", timeout=8)
        for error in self._key_override_errors:
            self.notify(
                error,
                title="Key bindings",
                severity="warning",
                timeout=10,
                markup=False,
            )
        self._apply_sidebar()
        self.active_prompt.focus_input()

    def on_resize(self, event: events.Resize) -> None:
        # `self.size` still holds the old size while this event is handled.
        self._apply_sidebar(event.size.width)
        # The classic Windows console shows its own cursor again when resized,
        # and Textual hides it only once, at startup.
        if self._driver is not None:
            self._driver.write(HIDE_CURSOR)

    def splash_finished(self) -> None:
        """The loading screen closed: show what it would have covered."""
        if self._show_launch_notice:
            self.notify(LAUNCH_NOTICE, title="Experimental", timeout=8)

    def get_css_variables(self) -> dict[str, str]:
        return {
            **super().get_css_variables(),
            "mode-accent": mode_accent(self.status.mode),
        }

    def watch_status(self, old: StatusState, new: StatusState) -> None:
        if old.mode != new.mode:
            self.refresh_css()
        if old.busy and not new.busy:
            self._ctrl_c_interrupted = False

    @property
    def current_view(self) -> str:
        return self.query_one("#views", ContentSwitcher).current or "home"

    @property
    def session_view(self) -> SessionView:
        return self.query_one(SessionView)

    @property
    def active_prompt(self) -> PromptBox:
        """The master's prompt for the current view (the session's in an agent view)."""
        if self.current_view == "home":
            return self.query_one(HomeView).prompt
        return self.session_view.prompt

    @property
    def agent_view(self) -> AgentView:
        return self.query_one(AgentView)

    def show_agent_view(self, agent_id: str) -> None:
        """Attach: focus moves to the agent and its view opens."""
        if not self.agent_view.show(agent_id):
            self.notify("That agent is no longer available.", severity="warning")
            return
        if self.host is not None:
            self.host.agent_focus.focus_agent(agent_id)
        self.show_view("agent")

    def show_view(self, name: str) -> None:
        """Switch views without disturbing the operator's draft or selection."""
        if name == self.current_view:
            return
        detaching = self.host if self.current_view == "agent" else None
        if detaching is not None:
            # Leaving the agent view detaches: review stops applying.
            detaching.agent_focus.focus_master()
        previous = self.active_prompt
        if self.current_view == "home":
            # The loading screen covers home only; a resume moves past it.
            self.query_one(HomeView).dismiss_splash()
        self.query_one("#views", ContentSwitcher).current = name
        prompt = self.active_prompt
        # The agent and session share a prompt. Reloading it clears undo history.
        if prompt is not previous:
            prompt.text = previous.text
            prompt.input.selection = previous.input.selection
        self.focus_input_area()
        self._apply_sidebar()
        if detaching is not None:
            # A report that landed while attached was held back; the CLI's idle
            # prompt delivers it on return, and the TUI has no prompt loop.
            detaching.deliver_waiting_reports()

    def focus_input_area(self) -> None:
        """Focus a waiting approval if there is one, else the prompt."""
        if self.current_view == "agent":
            self.agent_view.focus_input_area()
        elif self.current_view == "session" and self.store.pending_approval:
            self.session_view.approval.options.focus()
        else:
            self.active_prompt.focus_input()

    def _apply_sidebar(self, width: Optional[int] = None) -> None:
        if not self.screen_stack:
            return
        session = self.default_screen.query_one_optional(SessionView)
        if session is None or not session.is_mounted:
            return
        # At most one right-hand pane: an open panel takes the sidebar's place.
        visible = sidebar_visible(
            self.sidebar_preference, self.size.width if width is None else width
        )
        session.show_sidebar(visible and not session.panel.is_open)

    def refresh_panes(self) -> None:
        self._apply_sidebar()

    # Prompt ---------------------------------------------------------------

    def clear_prompt_history(self) -> None:
        """Forget old edits in both views without replacing the visible draft."""
        for prompt in (self.query_one(HomeView).prompt, self.session_view.prompt):
            prompt.input.history.clear()

    def _on_store_event(self, event: StoreEvent) -> None:
        # An approval is answered where the operator is looking: the agent view
        # (reviewing that agent) or else the session view.
        if event.name == "approval.requested":
            if self.current_view != "agent":
                self.show_view("session")
            self.session_view.drawer.hide()
            self.call_after_refresh(self.focus_input_area)

    # Panels, copying and themes -------------------------------------------

    def action_toggle_ledger(self) -> None:
        panel = self.session_view.panel
        if panel.current == "panel-ledger":
            panel.action_close()
            return
        self.run_worker(deferred(self._open_ledger), group="panel", exit_on_error=False)

    async def _open_ledger(self) -> None:
        host = self.host
        ledger = host._findings_ledger if host is not None else None
        if host is None or ledger is None:
            self.notify(
                "The ledger opens with the engagement (needs KB_ENABLED).",
                severity="warning",
            )
            return
        generation = self._panel_generation
        engagement_id = host.engagement_store.engagement_id
        entries = await ledger.list()
        if (
            generation != self._panel_generation
            or engagement_id != host.engagement_store.engagement_id
        ):
            return
        self.show_view("session")
        self.session_view.panel.show_ledger(entries)
        # A write during the read above may already count as shown.
        host.show_ledger_again()

    def _poll_ledger(self) -> None:
        if self.host is not None:
            self.run_worker(
                deferred(self.host.refresh_ledger), group="ledger", exit_on_error=False
            )

    def show_ledger_entries(self, entries: Sequence[LedgerEntry]) -> None:
        """Update the sidebar's counts, and the ledger browser if it is open."""
        summary = self.status.summary.with_ledger(entries)
        self.status = self.status.with_changes(summary=summary)
        self.session_view.panel.update_ledger(entries)

    def close_panel(self) -> None:
        """Close and empty the right-hand panel; drop ledger reads in flight."""
        self._panel_generation += 1
        self.workers.cancel_group(self, "panel")
        self.session_view.panel.reset()

    def open_output_panel(self, row: ToolRow) -> None:
        self.show_view("session")
        self.session_view.panel.show_output(row)

    def _focused_or_latest_tool(self) -> Optional[ToolRow]:
        focused = self.focused
        if isinstance(focused, (ToolWidget, ToolGroupHeader)):
            return focused.row
        for row in reversed(self.store.rows):
            if isinstance(row, ToolRow) and (row.output or row.error):
                return row
        return None

    def action_open_output(self) -> None:
        row = self._focused_or_latest_tool()
        if row is None:
            self.notify("No tool output yet.", timeout=3)
            return
        self.open_output_panel(row)

    def action_copy_last_response(self) -> None:
        for row in reversed(self.store.rows):
            if isinstance(row, AssistantRow) and row.text.strip():
                self._copy(row.text, "response")
                return
        self.notify("No response to copy yet.", timeout=3)

    def action_copy_tool_output(self) -> None:
        row = self._focused_or_latest_tool()
        if row is None:
            self.notify("No tool output to copy yet.", timeout=3)
            return
        self._copy(row.output or row.error or "", f"{row.name} output")

    def _copy(self, text: str, what: str) -> None:
        copy_text(self, text)
        self.notify(f"Copied {what} ({len(text):,} characters).", timeout=3)

    def action_pick_effort(self) -> None:
        self.run_worker(
            deferred(self._pick_effort), group="effort", exit_on_error=False
        )

    async def _pick_effort(self) -> None:
        options = [
            SelectOption(effort.value, effort.value, description)
            for effort, description in REASONING_EFFORT_DESCRIPTIONS.items()
        ]
        chosen = await self.dialogs.open(
            SelectDialog(
                "Reasoning effort", options, default=self.status.reasoning_effort
            )
        )
        if chosen is not None:
            self.submit_text(f"/effort {chosen}")

    def action_pick_theme(self) -> None:
        self.run_worker(deferred(self._pick_theme), group="theme", exit_on_error=False)

    async def _pick_theme(self) -> None:
        options = [SelectOption(name, name) for name in THEME_CHOICES]
        chosen = await self.dialogs.open(
            SelectDialog("Theme", options, default=self.theme)
        )
        if chosen is None:
            return
        self.theme = chosen
        await self._remember_preference(THEME_SETTING, chosen, "theme")

    async def _remember_preference(self, setting: str, value: str, label: str) -> None:
        try:
            await asyncio.to_thread(self._save_setting, setting, value)
        except (OSError, ValueError) as exc:
            logger.warning(f"Could not save the {label}: {exc}")
            self.notify(
                f"Could not save the {label}. This change applies to this session only.",
                severity="warning",
            )

    def action_toggle_activity(self) -> None:
        drawer = self.session_view.drawer
        if self.store.pending_approval and not drawer.is_open:
            self.notify("Answer the pending approval first.", timeout=3)
            return
        if self.current_view != "session":
            self.show_view("session")
        drawer.toggle()

    def action_cycle_approval(self) -> None:
        if len(self.screen_stack) > 1:
            # In a dialog, shift+tab keeps its usual meaning.
            self.screen.focus_previous()
            return
        if self.host is None:
            return
        try:
            mode = self.host.cycle_approval_mode()
        except ValueError as exc:
            self.notify(str(exc), severity="error", markup=False)
            return
        self.notify(f"Approval mode: {mode.value}", timeout=3)

    async def confirm_yolo(self) -> bool:
        confirmed = await self.dialogs.open(
            ConfirmDialog(
                "Turn off tool approvals?",
                "YOLO runs every tool call without asking, including commands "
                "against targets, for the rest of this session.",
                confirm_label="Enable YOLO",
                danger=True,
            )
        )
        return bool(confirmed)

    @property
    def starting(self) -> bool:
        """Whether the host is still connecting the provider and MCP servers."""
        return self.host is not None and not self.host.ready

    @property
    def busy(self) -> bool:
        if self.host is not None and (self.host.running or not self.host.ready):
            return True
        # Textual registers the worker synchronously, before the host coroutine
        # can set running. Two reports can arrive in that same event-loop tick.
        return any(
            worker.node is self and worker.group == "turn" and not worker.is_finished
            for worker in self.workers
        )

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if self.host is None or event.worker.group != "turn":
            return
        if event.state is WorkerState.SUCCESS:
            self.host.start_next()
        elif event.state is WorkerState.ERROR:
            self.host.queue.hold()

    def on_prompt_box_submitted(self, event: PromptBox.Submitted) -> None:
        # A queued Enter must never clear a newer draft or submit it twice.
        if event.prompt.text != event.text:
            return
        self.submit_text(event.text, prompt=event.prompt)

    def submit_text(
        self,
        text: str,
        *,
        prompt: Optional[PromptBox] = None,
        show_session: bool = True,
        can_queue: bool = True,
    ) -> bool:
        """Run operator input, or queue it while a turn runs; False if refused.

        Accepted text is cleared from `prompt` before the view can change, which
        copies the draft to the next view's prompt.
        """
        host = self.host
        if self.busy and (
            self.starting or host is None or host.switch_pending or not can_queue
        ):
            if self.starting:
                message = "Kerkov is still starting. Send this once it is ready."
            elif host is not None and host.switch_pending:
                message = SWITCH_PENDING
            else:
                message = "A turn is running."
                if key := key_hint(self, "turn.interrupt"):
                    message += f" Press {key} twice to interrupt it."
            self.notify(message, severity="warning", timeout=4, markup=False)
            return False
        if self._submit_handler is None:
            self.notify("No conversation host is attached.", severity="warning")
            return False
        if prompt is not None:
            prompt.clear()
        if host is not None and (self.busy or host.waits_behind_queue(text)):
            host.enqueue(text)
            host.start_next()
        else:
            if host is not None:
                # The worker has not run yet when the next keypress is handled.
                host.switch_pending = host.is_conversation_switch(text)
            self.run_worker(
                deferred(self._submit_handler, text), group="turn", exit_on_error=False
            )
        if show_session:
            # Leaving an agent view can itself wake the master.
            self.show_view("session")
        return True

    def run_queued(self, entry: QueuedMessage) -> None:
        """Run an entry the host has just taken from the queue."""
        if self.host is None:
            return
        self.run_worker(
            deferred(self.host.submit, entry.text, queued=True),
            group="turn",
            exit_on_error=False,
        )
        if self.current_view == "home":
            self.show_view("session")

    def queue_changed(self) -> None:
        if session := self.default_screen.query_one_optional(SessionView):
            session.queue_panel.refresh_entries()

    def action_send_now(self) -> None:
        """Send the draft, or the first queued entry, ahead of the running turn."""
        host = self.host
        if host is None or len(self.screen_stack) > 1 or self.current_view == "agent":
            return
        prompt = self.active_prompt
        text = prompt.text
        if not text.strip():
            if host.queue.entries:
                self.send_queued_now(host.queue.entries[0].id)
            else:
                self.notify("Type a message to send.", timeout=3)
            return
        waits = self.starting or (self.busy and host.switch_pending)
        if waits or (not self.busy and host.is_command(text)):
            self.submit_text(text, prompt=prompt)
        elif not self._send_now_blocked():
            prompt.clear()
            self.send_queued_now(host.enqueue(text).id)
            self.show_view("session")

    def send_queued_now(self, entry_id: str) -> None:
        host = self.host
        if host is None or self._send_now_blocked():
            return
        if not host.queue.send_now(entry_id):
            self.notify(ALREADY_SENT, timeout=3)
            return
        host.start_next()

    def _send_now_blocked(self) -> bool:
        if self.host is None:
            return False
        if self.busy and self.host.switch_pending:
            # Sending would release a held entry into whichever conversation wins.
            self.notify(SWITCH_PENDING, severity="warning", timeout=4)
            return True
        if not self.host.running_workflow:
            return False
        self.notify(
            "Send now is unavailable during a compliance run. "
            "Queued messages go out when it ends.",
            severity="warning",
            timeout=4,
        )
        return True

    def run_host_message(self, message: "UserMessage") -> None:
        """Run a host message (such as a report wake-up) as a turn."""
        if self.host is None or self.busy:
            return
        self.run_worker(
            deferred(self.host.run_message, message), group="turn", exit_on_error=False
        )
        self.show_view("session")

    def action_interrupt(self) -> None:
        if self.dismiss_top_screen():
            return
        if self.current_view == "home" and self.query_one(HomeView).dismiss_splash():
            return
        if self.host is None or not self.status.busy:
            return
        if self.status.interrupt_armed:
            self.host.request_interrupt()
            self.status = self.status.with_changes(interrupt_armed=False)
            return
        if self._disarm_timer is not None:
            # Left from an earlier press, it would cut this one's window short.
            self._disarm_timer.stop()
        self.status = self.status.with_changes(interrupt_armed=True)
        self._disarm_timer = self.set_timer(
            INTERRUPT_ARM_SECONDS, self._disarm_interrupt
        )

    def _disarm_interrupt(self) -> None:
        if self.status.interrupt_armed:
            self.status = self.status.with_changes(interrupt_armed=False)

    def action_resume_picker(self) -> None:
        self.resume_engagement(None)

    def resume_engagement(self, engagement_id: Optional[str]) -> bool:
        """Run `/resume` for one engagement, or open the picker for None."""
        if self.host is None:
            return False
        if self.busy:
            self.notify(
                (
                    "Kerkov is still starting. Try again once it is ready."
                    if self.starting
                    else "Wait for the turn to finish first."
                ),
                severity="warning",
            )
            return False
        from kerkov.cli.messages.resume_message import ResumeMessage

        self.host.switch_pending = True
        self.run_worker(
            deferred(self.host.run_message, ResumeMessage(engagement_id)),
            group="turn",
            exit_on_error=False,
        )
        return True

    def action_new_conversation(self) -> None:
        if self.host is None:
            return
        if self.busy:
            self.notify("Wait for the turn to finish first.", severity="warning")
            return
        from kerkov.cli.messages.clear_message import ClearMessage

        self.host.switch_pending = True
        self.run_worker(
            deferred(self.host.run_message, ClearMessage()),
            group="turn",
            exit_on_error=False,
        )

    async def on_event(self, event: events.Event) -> None:
        # Only the physical End key doubles as an editor command. The palette,
        # mouse and other keys bound to the same action always scroll.
        if (
            isinstance(event, events.Key)
            and event.key == "end"
            and not event.is_forwarded
            and "end" in self.direct_keys.get("transcript.latest", ())
            and self._end_in_editor()
        ):
            return
        if (
            isinstance(event, (events.MouseDown, events.MouseUp))
            and event.button == RIGHT_BUTTON
            and not event.is_forwarded
        ):
            # Kept from the widgets: a right-click there would move focus off
            # the prompt or activate what is under it, such as an approval.
            if isinstance(event, events.MouseDown):
                self._paste_on_right_click(event)
            return
        if isinstance(event, events.Paste) and not event.is_forwarded:
            # Textual sends a paste to the focused widget, which drops it when
            # the operator last clicked the transcript.
            if (field := self._paste_target()) is None:
                return
            self.screen.set_focus(field)
        await super().on_event(event)

    async def run_action(
        self,
        action: Union[str, ActionParseResult],
        default_namespace: Optional[DOMNode] = None,
        namespaces: Optional[Mapping[str, DOMNode]] = None,
    ) -> bool:
        if action == "paste" and isinstance(default_namespace, (Input, TextArea)):
            # The fields bind ctrl+v themselves, which would outlive a rebound
            # `prompt.paste` and skip the rules in `_paste_target`.
            return False
        return await super().run_action(action, default_namespace, namespaces)

    def _end_in_editor(self) -> bool:
        focused = self.focused
        in_dialog = len(self.screen_stack) > 1
        if isinstance(focused, Input) and (focused.value or in_dialog):
            focused.action_end()
            return True
        if isinstance(focused, TextArea) and (focused.text or in_dialog):
            focused.action_cursor_line_end()
            return True
        return False

    def action_paste(self) -> None:
        self._paste_into(self._paste_target())

    def _paste_on_right_click(self, event: events.MouseDown) -> None:
        if terminal_pastes_right_click():
            return
        try:
            clicked, _ = self.get_widget_at(event.screen_x, event.screen_y)
        except NoWidget:
            clicked = None
        self._paste_into(self._paste_target(clicked))

    def _paste_into(self, field: Optional[TextField]) -> None:
        if field is None:
            return
        if text := paste_text(self):
            self.screen.set_focus(field)
            field.post_message(events.Paste(text))

    def _paste_target(self, clicked: Optional[Widget] = None) -> Optional[TextField]:
        """The clicked or focused text field, else the one that takes input here.

        While an approval waits, only its open denial message takes a paste.
        """
        in_dialog = len(self.screen_stack) > 1
        if self.store.pending_approval is not None and not in_dialog:
            view = (
                self.agent_view if self.current_view == "agent" else self.session_view
            )
            return view.approval.message_input
        for field in (clicked, self.focused):
            if isinstance(field, (Input, TextArea)):
                return field
        if in_dialog:
            return next((f for f in self.screen.query(Input) if f.focusable), None)
        if self.current_view == "agent":
            agent = self.agent_view
            return agent.input if agent.accepts_messages else None
        return self.active_prompt.input

    def action_jump_to_latest(self) -> None:
        if len(self.screen_stack) > 1:
            return
        self.show_view("session")
        self.session_view.transcript.jump_to_latest()

    def action_page_transcript(self, direction: int) -> None:
        transcript = self.session_view.transcript
        if direction < 0:
            transcript.action_page_up()
        else:
            transcript.action_page_down()

    # Commands -------------------------------------------------------------

    def get_system_commands(self, screen: Screen) -> Iterable[SystemCommand]:
        for command in self.commands.palette_commands(self):
            yield SystemCommand(
                command.title,
                command.help,
                partial(self.run_action, command.action),
            )
        if self.host is None:
            return
        for slash in slash_commands():
            yield SystemCommand(
                slash.name,
                slash.summary,
                partial(self.offer_slash_command, slash),
                discover=False,
            )

    def offer_slash_command(self, command: SlashCommand) -> None:
        """Run a complete bare command, or put it in the prompt to finish."""
        if command.runs_bare and not self.busy:
            self.submit_text(command.name)
            return
        prompt = self.active_prompt
        prompt.replace_draft(f"{command.name} ")
        prompt.focus_input()

    def action_leader(self) -> None:
        if isinstance(self.screen, LeaderDialog):
            # A second chord closes the first rather than stacking another.
            self.screen.action_cancel()
            return
        self.run_worker(deferred(self._leader), group="leader", exclusive=True)

    async def _leader(self) -> None:
        command_id = await self.dialogs.open(
            LeaderDialog(self.leader_map, self.leader_key)
        )
        command = self.commands.get(command_id) if command_id else None
        if command is not None and command.is_enabled(self):
            await self.run_action(command.action)

    def action_show_help(self) -> None:
        table = help_table(
            self.commands, self.leader_map, self.leader_key, self.direct_keys
        )
        self.push_screen(HelpDialog(table))

    async def action_toggle_sidebar(self) -> None:
        session = self.session_view
        if session.panel.is_open:
            visible = sidebar_visible(self.sidebar_preference, self.size.width)
        else:
            # Flip what is on screen, whatever the preference computes to.
            visible = bool(session.sidebar.display)
        self.sidebar_preference = "hide" if visible else "show"
        self._apply_sidebar()
        await self._remember_preference(
            SIDEBAR_SETTING, self.sidebar_preference, "sidebar preference"
        )

    async def action_clear_or_quit(self) -> None:
        """ctrl+c: copy, close, clear, interrupt; quit only when idle or asked twice."""
        if self.copy_selection():
            return
        if self.dismiss_top_screen():
            return
        prompt = self.active_prompt
        if prompt.text:
            prompt.clear()
            return
        host = self.host
        if host is not None and host.running and not self._ctrl_c_interrupted:
            # The reflex to stop a turn must not end the session.
            self._ctrl_c_interrupted = True
            host.request_interrupt()
            host.queue.hold()
            message = "Interrupting the turn."
            if host.queue.held:
                message += " Queued messages are on hold."
            if key := key_hint(self, "prompt.clear_or_quit"):
                message += f" Press {key} again to quit."
            self.notify(message, timeout=4, markup=False)
            return
        await self.action_quit()

    def copy_selection(self) -> bool:
        """Copy selected transcript or prompt text; True when there was some."""
        focused = self.focused
        if isinstance(focused, TextArea) and focused.selected_text:
            self._copy(focused.selected_text, "selection")
            return True
        selected = self.screen.get_selected_text()
        if not selected:
            return False
        self._copy(selected, "selection")
        self.screen.clear_selection()
        return True

    def dismiss_top_screen(self) -> bool:
        """Close a dialog or the palette, if one is open; True when one was."""
        dialog = self.dialogs.top
        if dialog is not None:
            dialog.action_cancel()
            return True
        if len(self.screen_stack) > 1:
            self.pop_screen()
            return True
        return False

    async def action_quit(self) -> None:
        if self.host is not None:
            await self._settle_turn()
            try:
                await self.host.shutdown()
            except Exception as exc:
                logger.error(f"TUI shutdown failed: {exc}")
        self.exit(0)

    async def _settle_turn(self) -> None:
        """Interrupt a running turn and give it a moment to save what it has.

        A turn left running into teardown would write to unmounted widgets,
        and its interrupted reply would never reach the transcript file.
        """
        host = self.host
        if host is None:
            return
        host.discard_queue()
        if host.running:
            host.request_interrupt()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + QUIT_SETTLE_SECONDS
            while host.running and loop.time() < deadline:
                await asyncio.sleep(QUIT_SETTLE_POLL_SECONDS)
        self.workers.cancel_group(self, "turn")
