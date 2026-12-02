"""Agent: one delegated agent's output, read-only, keyed on its id.

Opening this view is what attaching means in the TUI: focus moves to the
agent, so its tool calls can be reviewed (`ctrl+r`) and typed text is queued
for it; slash commands still run as commands. `esc` returns to the main
conversation, detaching.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, Log, Static

from kerkov.agents.agent_session import AgentSession
from kerkov.core.commands.intents import Intent
from kerkov.core.commands.parser import parse
from kerkov.tui.runtime.agents import send_to_agent
from kerkov.tui.runtime.store import StoreEvent, TranscriptStore
from kerkov.tui.widgets.approval import ApprovalPrompt
from kerkov.tui.widgets.rows import compact_count

if TYPE_CHECKING:
    from kerkov.agents.agent_supervisor import AgentSupervisor

REPLAY_LINES = 2000


def agent_header(session: AgentSession) -> Text:
    """`recon-web (a1, recon) · running · iter 3/30 · 12.3k tokens · 41s`."""
    header = Text()
    header.append(session.label(), style="bold")
    header.append(f" · {session.state.value}")
    if session.iteration:
        limit = f"/{session.max_iterations}" if session.max_iterations else ""
        header.append(f" · iter {session.iteration}{limit}")
    tokens = session.tokens_used()
    if tokens:
        header.append(f" · {compact_count(tokens)} tokens")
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
    AgentView Log {
        height: 1fr;
        background: transparent;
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
        yield Log(max_lines=REPLAY_LINES, auto_scroll=True)
        yield ApprovalPrompt(self._store)
        yield Input(
            placeholder="message this agent (read at its next loop boundary)",
            id="agent-input",
        )
        yield Static(
            "esc back to the main conversation · ctrl+r review its tool calls",
            classes="agent-hint",
            markup=False,
        )

    def on_mount(self) -> None:
        self._unsubscribe_store = self._store.subscribe(self._on_store_event)
        self.set_interval(1.0, self._refresh_header)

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
    def log_widget(self) -> Log:
        return self.query_one(Log)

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
        if lines:
            self.log_widget.write_lines(lines)

    def _on_agent_event(self, session: AgentSession, event: str) -> None:
        if session.id != self.agent_id:
            return
        if event == "output":
            self._drain()
        self._refresh_header()

    def _refresh_header(self) -> None:
        session = self.session
        if session is None:
            return
        self.query_one(".agent-header", Static).update(agent_header(session))

    # Approvals asked while attached (review) are answered here.

    def _on_store_event(self, event: StoreEvent) -> None:
        if event.name in ("approval.requested", "approval.resolved"):
            self._sync_approval()

    def _sync_approval(self) -> None:
        request = self._store.pending_approval
        approval = self.query_one(ApprovalPrompt)
        if request is not None:
            approval.show(request)
            self.input.display = False
        else:
            had_focus = approval.has_focus_within
            approval.hide()
            self.input.display = True
            if had_focus:
                self.input.focus()

    def focus_input_area(self) -> None:
        if self._store.pending_approval is not None:
            self.query_one(ApprovalPrompt).options.focus()
        else:
            self.input.focus()

    # Actions --------------------------------------------------------------

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "agent-input":
            return
        event.stop()
        if parse(event.value).intent is not Intent.CHAT:
            # Commands run as at the main prompt, so `/back` keeps working while
            # attached; they change the view themselves when they need to.
            if self.app.submit_text(event.value, show_session=False):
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
        self.app.show_view("session")

    def action_toggle_review(self) -> None:
        session = self.session
        if session is None or session.is_finished:
            return
        session.review_tools = not session.review_tools
        state = "on" if session.review_tools else "off"
        self.app.notify(f"Reviewing {session.display_name()}'s tool calls: {state}")
        self._refresh_header()
