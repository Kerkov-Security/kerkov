"""The activity drawer: running agents and processes, above the prompt."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import OptionList, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option

from kerkov.agents.agent_session import AgentSession
from kerkov.core.process.session_registry import get_session_registry
from kerkov.tui.widgets.rows import compact_count

if TYPE_CHECKING:
    from kerkov.agents.agent_supervisor import AgentSupervisor

REFRESH_SECONDS = 1.0


def agent_option(session: AgentSession) -> Text:
    line = Text()
    line.append(session.display_name(), style="bold")
    line.append(f"  {session.state.value}")
    line.append(f"  {session.profile}", style="dim")
    line.append(f"  {session.elapsed():.0f}s", style="dim")
    tokens = session.tokens_used()
    if tokens:
        line.append(f"  {compact_count(tokens)} tokens", style="dim")
    return line


def process_option(session: object, now: Optional[float] = None) -> Text:
    command = " ".join(str(getattr(session, "command", "")).split())
    started = float(getattr(session, "started_at", 0) or 0)
    elapsed = (now or time.time()) - started if started else 0
    line = Text(no_wrap=True, overflow="ellipsis")
    line.append(str(getattr(session, "id", "?")), style="bold")
    line.append(f"  {elapsed:.0f}s", style="dim")
    line.append(f"  {command}")
    return line


class ActivityDrawer(Vertical):
    """`enter` on an agent opens its view; `x` stops it; `esc` closes."""

    BINDINGS = [
        Binding("escape", "close", "Close", show=False),
        Binding("x", "stop_agent", "Stop agent", show=False),
    ]

    DEFAULT_CSS = """
    ActivityDrawer {
        height: auto;
        max-height: 14;
        background: $panel;
        padding: 0 1;
        display: none;
    }
    ActivityDrawer.open {
        display: block;
    }
    ActivityDrawer OptionList {
        height: auto;
        max-height: 8;
        border: none;
        background: $panel;
    }
    ActivityDrawer .drawer-empty, ActivityDrawer .drawer-hint {
        color: $text-muted;
    }
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._agent_ids: list[str] = []

    def compose(self) -> ComposeResult:
        with TabbedContent(id="drawer-tabs"):
            with TabPane("Agents", id="drawer-agents"):
                yield OptionList(id="agent-list")
                yield Static("No agents yet.", classes="drawer-empty agents-empty")
            with TabPane("Processes", id="drawer-processes"):
                yield OptionList(id="process-list")
                yield Static(
                    "No running processes.", classes="drawer-empty processes-empty"
                )
        yield Static(
            "enter open agent · x stop agent · tab switch · esc close",
            classes="drawer-hint",
            markup=False,
        )

    def on_mount(self) -> None:
        self.set_interval(REFRESH_SECONDS, self._refresh_if_open)

    @property
    def is_open(self) -> bool:
        return self.has_class("open")

    def toggle(self) -> None:
        if self.is_open:
            self.action_close()
        else:
            self.open()

    def open(self) -> None:
        self.add_class("open")
        self.refresh_lists()
        self.query_one("#agent-list", OptionList).focus()

    def hide(self) -> None:
        """Close without handing focus back to the prompt."""
        self.remove_class("open")

    def action_close(self) -> None:
        self.hide()
        self.app.call_after_refresh(self.app.focus_input_area)  # type: ignore[attr-defined]

    def _supervisor(self) -> Optional["AgentSupervisor"]:
        host = getattr(self.app, "host", None)
        return host.agent_supervisor if host is not None else None

    def _refresh_if_open(self) -> None:
        if self.is_open:
            self.refresh_lists()

    def refresh_lists(self) -> None:
        supervisor = self._supervisor()
        sessions = supervisor.list() if supervisor is not None else []
        sessions = sorted(sessions, key=lambda s: (not s.is_active, s.id))
        agents = self.query_one("#agent-list", OptionList)
        highlighted = agents.highlighted
        # Follow the agent, not the row: a reorder must not retarget stop.
        selected = self._selected_agent()
        agents.clear_options()
        agents.add_options([Option(agent_option(s)) for s in sessions])
        self._agent_ids = [s.id for s in sessions]
        if selected in self._agent_ids:
            agents.highlighted = self._agent_ids.index(selected)
        elif sessions:
            agents.highlighted = min(highlighted or 0, len(sessions) - 1)
        agents.display = bool(sessions)
        self.query_one(".agents-empty").display = not sessions

        try:
            running = get_session_registry().list_running_sessions()
        except Exception:
            running = []
        processes = self.query_one("#process-list", OptionList)
        processes.clear_options()
        processes.add_options([Option(process_option(p)) for p in running])
        processes.display = bool(running)
        self.query_one(".processes-empty").display = not running

    def _selected_agent(self) -> Optional[str]:
        index = self.query_one("#agent-list", OptionList).highlighted
        if index is None or not 0 <= index < len(self._agent_ids):
            return None
        return self._agent_ids[index]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option_list.id != "agent-list":
            return
        if 0 <= event.option_index < len(self._agent_ids):
            agent_id = self._agent_ids[event.option_index]
            self.hide()
            self.app.show_agent_view(agent_id)  # type: ignore[attr-defined]

    def action_stop_agent(self) -> None:
        agent_id = self._selected_agent()
        supervisor = self._supervisor()
        if agent_id is None or supervisor is None:
            return
        self.app.run_worker(supervisor.cancel(agent_id), exit_on_error=False)
        self.app.notify(f"Stopping {agent_id}…", timeout=3)
