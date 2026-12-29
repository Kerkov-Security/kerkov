"""Agent: one delegated agent's output, read-only, keyed on its id.

Opening this view is what attaching means in the TUI: focus moves to the
agent, so its tool calls can be reviewed (`ctrl+r`) and typed text is queued
for it; slash commands still run as commands. `esc` returns to the main
conversation, detaching.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, cast

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, RichLog, Static

from kerkov.agents.agent_session import AgentSession
from kerkov.core.commands.intents import Intent
from kerkov.core.commands.parser import parse
from kerkov.tui.runtime.agents import send_to_agent
from kerkov.tui.runtime.store import StoreEvent, TranscriptStore
from kerkov.tui.widgets.approval import ApprovalPrompt

if TYPE_CHECKING:
    from kerkov.agents.agent_supervisor import AgentSupervisor
    from kerkov.tui.app import KerkovTui

REPLAY_LINES = 2000
LIVE_HINT = "esc back to the main conversation · ctrl+r review its tool calls"
FINISHED_HINT = "esc back to the main conversation · this agent has finished"


def agent_header(session: AgentSession) -> Text:
    """Show the selected agent's progress and cumulative usage."""
    header = Text()
    header.append(session.label(), style="bold")
    header.append(f" · {session.state.value}")
    if session.iteration:
        limit = f"/{session.max_iterations}" if session.max_iterations else ""
        header.append(f" · iter {session.iteration}{limit}")
    header.append(f" · Session total {session.formatted_tokens()}")
    header.append(f" · {session.elapsed():.0f}s")
    if session.current_tool:
        header.append(f" · {session.current_tool}", style="italic")
    if session.review_tools:
        header.append("  reviewing tool calls", style="bold yellow")
    return header


class AgentView(Vertical):
    BINDINGS = [
        Binding("escape", "back", "Back", show=False),
        Binding("ctrl+r", "toggle_review", "Review", show=False),
    ]

    DEFAULT_CSS = """
    AgentView {
        height: 1fr;
        padding: 0 1;
    }
    AgentView .agent-header {
        background: $panel;
        padding: 0 1;
        height: auto;
    }
    AgentView RichLog {
        height: 1fr;
        background: transparent;
        scrollbar-size-vertical: 1;
    }
    AgentView #agent-input {
        border: none;
        border-left: thick $secondary;
        background: $surface;
        height: 1;
        padding: 0 1;
    }
    AgentView .agent-hint {
        color: $text-muted;
        padding: 0 1;
    }
    """

    def __init__(self, store: TranscriptStore, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._store = store
        self.agent_id: Optional[str] = None
        self._cursor = 0
        self._subscribed = False
        # One input serves every agent; unsent text is kept per agent so a
        # draft for one is never sent to another.
        self._drafts: dict[str, str] = {}

    def compose(self) -> ComposeResult:
        yield Static("", classes="agent-header")
        # Wrapped: a tool call's arguments are often longer than a line.
        yield RichLog(
            max_lines=REPLAY_LINES,
            auto_scroll=True,
            wrap=True,
            markup=False,
            highlight=False,
        )
        yield ApprovalPrompt(self._store)
        yield Input(
            placeholder="message this agent (read at its next loop boundary)",
            id="agent-input",
        )
        yield Static(LIVE_HINT, classes="agent-hint", markup=False)

    def on_mount(self) -> None:
        self._unsubscribe_store = self._store.subscribe(self._on_store_event)
        self.set_interval(1.0, self._tick)

    def on_unmount(self) -> None:
        self._unsubscribe_store()
        supervisor = self._supervisor()
        if supervisor is not None and self._subscribed:
            supervisor.unsubscribe(self._on_agent_event)

    def _supervisor(self) -> Optional["AgentSupervisor"]:
        host = getattr(self.app, "host", None)
        return host.agent_supervisor if host is not None else None

    @property
    def session(self) -> Optional[AgentSession]:
        supervisor = self._supervisor()
        if supervisor is None or self.agent_id is None:
            return None
        return supervisor.get(self.agent_id)

    @property
    def input(self) -> Input:
        return self.query_one("#agent-input", Input)

    @property
    def approval(self) -> ApprovalPrompt:
        return self.query_one(ApprovalPrompt)

    @property
    def log_widget(self) -> RichLog:
        return self.query_one(RichLog)

    def show(self, agent_id: str) -> bool:
        """Point the view at one agent and replay its output; False if gone."""
        supervisor = self._supervisor()
        if supervisor is None or supervisor.get(agent_id) is None:
            return False
        if not self._subscribed:
            supervisor.subscribe(self._on_agent_event)
            self._subscribed = True
        if self.agent_id is not None and self.input.value:
            self._drafts[self.agent_id] = self.input.value
        self.input.value = self._drafts.pop(agent_id, "")
        self.agent_id = agent_id
        self._cursor = 0
        self.log_widget.clear()
        self._drain()
        self._refresh_header()
        self._sync_approval()
        return True

    def _drain(self) -> None:
        session = self.session
        if session is None:
            return
        buffer = session.events.buffer
        if self._cursor > len(buffer):
            self._cursor = 0
        lines = buffer[self._cursor :]
        self._cursor = len(buffer)
        log = self.log_widget
        for line in lines:
            log.write(Text(line))

    def _on_agent_event(self, session: AgentSession, event: str) -> None:
        # A hidden widget's update still lays out the visible view. `show`
        # replays the output and header when the operator comes back.
        if session.id != self.agent_id or not self.display:
            return
        if event == "output":
            self._drain()
        self._refresh_header()

    def _tick(self) -> None:
        if self.display:
            self._refresh_header()

    def _refresh_header(self) -> None:
        session = self.session
        if session is None:
            return
        self.query_one(".agent-header", Static).update(agent_header(session))
        self._sync_input()

    @property
    def accepts_messages(self) -> bool:
        session = self.session
        return session is not None and not session.is_finished

    def _sync_input(self) -> None:
        """A finished agent reads nothing more, so it is offered no input."""
        accepts = self.accepts_messages
        self.query_one(".agent-hint", Static).update(
            LIVE_HINT if accepts else FINISHED_HINT
        )
        if self._store.pending_approval is None:
            self.input.display = accepts

    # Approvals asked while attached (review) are answered here.

    def _on_store_event(self, event: StoreEvent) -> None:
        if event.name in ("approval.requested", "approval.resolved"):
            self._sync_approval()

    def _sync_approval(self) -> None:
        request = self._store.pending_approval
        approval = self.approval
        if request is not None:
            approval.show(request)
            self.input.display = False
        else:
            had_focus = approval.has_focus_within
            approval.hide()
            self._sync_input()
            if had_focus:
                self.focus_input_area()

    def focus_input_area(self) -> None:
        if self._store.pending_approval is not None:
            self.approval.options.focus()
        elif self.accepts_messages:
            self.input.focus()
        else:
            self.log_widget.focus()

    # Actions --------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "agent-input":
            return
        event.stop()
        if parse(event.value).intent is not Intent.CHAT:
            # Commands run as at the main prompt, so `/back` keeps working while
            # attached; they change the view themselves when they need to.
            app = cast("KerkovTui", self.app)
            # The queue is listed in the session view, so nothing is queued here.
            if app.submit_text(event.value, show_session=False, can_queue=False):
                event.input.value = ""
            return
        session = self.session
        if session is None:
            return
        if send_to_agent(session, event.value):
            event.input.value = ""
        elif session.is_finished:
            self.app.notify(
                f"{session.display_name()} has finished; input goes nowhere.",
                severity="warning",
            )

    def action_back(self) -> None:
        cast("KerkovTui", self.app).show_view("session")

    def action_toggle_review(self) -> None:
        session = self.session
        if session is None or session.is_finished:
            return
        session.review_tools = not session.review_tools
        state = "on" if session.review_tools else "off"
        self.app.notify(f"Reviewing {session.display_name()}'s tool calls: {state}")
        self._refresh_header()
