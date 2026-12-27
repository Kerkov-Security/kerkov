"""
Verbosity management for Kerkov.

Controls only one thing: how much the LLM narrates its reasoning. It never
decides when a turn ends (`continuation.py`) or which calls ask first
(`approval_mode_manager.py`).
"""

from enum import Enum
from typing import TYPE_CHECKING, Optional

from kerkov.core.logging.logger_factory import get_logger

if TYPE_CHECKING:
    from kerkov.core.engagement.engagement_store import EngagementStore

logger = get_logger("VerbosityManager")

VERBOSITY_SAVE_ERROR = "Could not save verbosity. The current setting is unchanged."


class Verbosity(str, Enum):
    """How much the LLM narrates its reasoning."""

    QUIET = "quiet"
    NORMAL = "normal"
    DETAILED = "detailed"

    @classmethod
    def _missing_(cls, value: object) -> Optional["Verbosity"]:
        """Read the names used before the levels were merged, e.g. on resume."""
        name = _FORMER_NAMES.get(value) if isinstance(value, str) else None
        return cls(name) if name else None


_FORMER_NAMES = {
    "guided": "detailed",
    "standard": "normal",
    "aggressive": "quiet",
    "silent": "quiet",
}

VERBOSITY_DESCRIPTIONS: dict[Verbosity, str] = {
    Verbosity.QUIET: "Results only; no narration while tools run",
    Verbosity.NORMAL: "A short note when starting a new line of work",
    Verbosity.DETAILED: "The reason for each call and what its result means",
}

VERBOSITY_COLORS: dict[Verbosity, str] = {
    Verbosity.QUIET: "yellow",
    Verbosity.NORMAL: "green",
    Verbosity.DETAILED: "blue",
}


class VerbosityManager:
    """Manages how much the LLM narrates its reasoning."""

    def __init__(self, initial: Verbosity = Verbosity.NORMAL):
        self._current = initial
        logger.info(f"VerbosityManager initialized: {self._current.value}")

    @property
    def current(self) -> Verbosity:
        return self._current

    def set(self, verbosity: Verbosity) -> Verbosity:
        previous = self._current
        self._current = verbosity
        logger.info(f"Verbosity switched: {previous.value} -> {self._current.value}")
        return self._current

    def try_set_for_engagement(
        self, verbosity: Verbosity, store: "EngagementStore"
    ) -> bool:
        """Save a change before applying it when a conversation is selected."""
        if store.engagement_id:
            try:
                if not store.update_verbosity(verbosity.value):
                    return False
            except OSError as exc:
                logger.warning("Could not save verbosity (%s)", type(exc).__name__)
                return False
        self.set(verbosity)
        return True

    def list_levels(self) -> dict[Verbosity, str]:
        return VERBOSITY_DESCRIPTIONS.copy()

    @staticmethod
    def parse(value: str) -> Optional[Verbosity]:
        """Parse a verbosity from a string name."""
        normalized = value.strip().lower()
        try:
            return Verbosity(normalized)
        except ValueError:
            return None
