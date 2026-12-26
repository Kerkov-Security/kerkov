"""
Verbosity management for Kerkov.

Controls only one thing: how much the LLM narrates its reasoning. It never
decides when a turn ends (`continuation.py`) or which calls ask first
(`approval_mode_manager.py`).
"""

from enum import Enum
from typing import Optional

from kerkov.core.logging.logger_factory import get_logger

logger = get_logger("VerbosityManager")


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
