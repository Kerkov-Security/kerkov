"""Agents in the TUI: attaching opens the agent view instead of the terminal.

The CLI's `AgentAttachView` points the one terminal at an agent and holds the
master's narration back. The TUI shows each agent in its own read-only view,
keyed on the agent id, so attaching is only a matter of focus and view.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional

from kerkov.agents.agent_session import AgentSession
from kerkov.cli.agent_focus_manager import AgentFocusManager

if TYPE_CHECKING:
    from kerkov.tui.app import KerkovTui


class TuiAgentAttach:
    """Same `attach`/`detach` surface the `/agents` and `/back` handlers use."""

    def __init__(
        self,
        focus: AgentFocusManager,
        app_getter: Callable[[], Optional["KerkovTui"]],
    ) -> None:
        self._focus = focus
        self._app_getter = app_getter

    def attach(self, session: AgentSession) -> None:
        self._focus.focus_agent(session.id)
        app = self._app_getter()
        if app is not None:
            app.show_agent_view(session.id)

    def detach(self) -> Optional[str]:
        """Return focus to the master; returns the id it was attached to."""
        agent_id = self._focus.agent_id
        self._focus.focus_master()
        app = self._app_getter()
        if app is not None and app.current_view == "agent":
            app.show_view("session")
        return agent_id


def send_to_agent(session: AgentSession, text: str) -> bool:
    """Queue operator text for a running agent; False once it has finished.

    The agent reads it at its next loop boundary, as in the CLI.
    """
    if session.is_finished or not text.strip():
        return False
    session.inbox.put_nowait(text)
    session.events.info(f"> {text}")
    return True
