"""Holds the session's live reasoning effort level."""

from typing import Optional

from kerkov.core.logging.logger_factory import get_logger
from kerkov.models.reasoning_effort import ReasoningEffort

logger = get_logger("ReasoningEffortManager")


class ReasoningEffortManager:
    """Manages how much models reason per call; agents can have their own level."""

    def __init__(
        self,
        initial: ReasoningEffort = ReasoningEffort.MEDIUM,
        agent_override: Optional[ReasoningEffort] = None,
    ):
        self._current = initial
        self.agent_override = agent_override
        logger.info(f"ReasoningEffortManager initialized: {self._current.value}")

    @property
    def current(self) -> ReasoningEffort:
        return self._current

    @property
    def for_agents(self) -> ReasoningEffort:
        """The level for an agent spawned now: its own setting, else the main one."""
        return self.agent_override or self._current

    def set(self, effort: ReasoningEffort) -> ReasoningEffort:
        previous = self._current
        self._current = effort
        logger.info(
            f"Reasoning effort switched: {previous.value} -> {self._current.value}"
        )
        return self._current
