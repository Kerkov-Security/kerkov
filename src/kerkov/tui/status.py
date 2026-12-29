"""The session facts the TUI's status lines and sidebar show."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Optional

from kerkov.core.session.modes import ModeType
from kerkov.tui.runtime.summary import EngagementSummary


@dataclass(frozen=True)
class StatusState:
    """An immutable snapshot; the app swaps in a new one so watchers fire."""

    mode: ModeType = ModeType.PURPLE
    approval_mode: str = "normal"
    provider: Optional[str] = None
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    engagement_id: Optional[str] = None
    workspace: Optional[str] = None
    busy: bool = False
    interrupt_armed: bool = False
    # False while a conversation switch decides where new input belongs.
    can_queue: bool = True
    # What send now would do, naming what it stops; empty while unavailable.
    send_now: str = ""
    context_tokens: int = 0
    context_limit: Optional[int] = None
    session_tokens: int = 0
    usage_complete: bool = True
    agents_running: int = 0
    processes_running: int = 0
    summary: EngagementSummary = EngagementSummary()

    def with_changes(self, **changes: Any) -> "StatusState":
        """A copy with `changes` applied."""
        return replace(self, **changes)

    @property
    def mode_label(self) -> str:
        return self.mode.name

    @property
    def context_pct(self) -> Optional[int]:
        if not self.context_limit:
            return None
        return round(100 * self.context_tokens / self.context_limit)

    @property
    def model_label(self) -> str:
        """Provider, model and effort for one-line display."""
        if not self.provider:
            return "no provider"
        if not self.model:
            return self.provider
        return f"{self.provider} {self.model_with_effort}"

    @property
    def model_with_effort(self) -> str:
        if not self.model or not self.reasoning_effort:
            return self.model or ""
        return f"{self.model} ({self.reasoning_effort})"
