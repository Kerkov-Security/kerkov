"""Holds the session's live reasoning effort level."""

from kerkov.core.logging.logger_factory import get_logger
from kerkov.models.reasoning_effort import ReasoningEffort

logger = get_logger("ReasoningEffortManager")


class ReasoningEffortManager:
    """Manages how much the main conversation's model reasons per call."""

    def __init__(self, initial: ReasoningEffort = ReasoningEffort.MEDIUM):
        self._current = initial
        logger.info(f"ReasoningEffortManager initialized: {self._current.value}")

    @property
    def current(self) -> ReasoningEffort:
        return self._current

    def set(self, effort: ReasoningEffort) -> ReasoningEffort:
        previous = self._current
        self._current = effort
        logger.info(
            f"Reasoning effort switched: {previous.value} -> {self._current.value}"
        )
        return self._current
