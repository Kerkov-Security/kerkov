"""The retired autonomy levels, still read so older settings keep their meaning.

A level only ever set verbosity and approval together. `AUTONOMY_LEVEL`, saved
engagements and `/autonomy <level>` map onto those two settings here.
"""

from enum import IntEnum
from typing import Optional

from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.verbosity_manager import Verbosity

AUTONOMY_RETIRED = (
    "Autonomy levels are retired. Use /approval for which calls ask first, "
    "/continuation for whether Kerkov keeps going by itself, and /verbosity for "
    "how much it explains."
)


class AutonomyLevel(IntEnum):
    GUIDED = 1
    STANDARD = 2
    AGGRESSIVE = 3
    AUTONOMOUS = 4


AUTONOMY_PRESETS: dict[AutonomyLevel, tuple[Verbosity, ApprovalMode]] = {
    AutonomyLevel.GUIDED: (Verbosity.DETAILED, ApprovalMode.STRICT),
    AutonomyLevel.STANDARD: (Verbosity.NORMAL, ApprovalMode.NORMAL),
    AutonomyLevel.AGGRESSIVE: (Verbosity.QUIET, ApprovalMode.PERMISSIVE),
    AutonomyLevel.AUTONOMOUS: (Verbosity.QUIET, ApprovalMode.YOLO),
}


def preset_for(level: AutonomyLevel) -> tuple[Verbosity, ApprovalMode]:
    """Return the (verbosity, approval_mode) pair an autonomy level stood for."""
    return AUTONOMY_PRESETS[level]


def parse_autonomy_level(value: str) -> Optional[AutonomyLevel]:
    """Parse a level from "1"-"4" or a level name."""
    value = value.strip().lower()
    by_name = {level.name.lower(): level for level in AutonomyLevel}
    by_number = {str(level.value): level for level in AutonomyLevel}
    return by_name.get(value) or by_number.get(value)


def describe_applied_level(level: AutonomyLevel) -> str:
    """Say what applying a retired level changed, and what replaces it."""
    verbosity, approval = preset_for(level)
    return (
        f"Set verbosity to {verbosity.value} and approval to {approval.value}. "
        f"{AUTONOMY_RETIRED}"
    )
