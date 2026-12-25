"""Provider-neutral reasoning effort: how much a model thinks before answering."""

from enum import Enum
from typing import Collection, Optional


class ReasoningEffort(str, Enum):
    """Levels in ascending order; each provider translates them to its own field."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


REASONING_EFFORT_DESCRIPTIONS: dict[ReasoningEffort, str] = {
    ReasoningEffort.LOW: "Fastest and cheapest; for simple, bounded work",
    ReasoningEffort.MEDIUM: "Balances depth, speed and cost",
    ReasoningEffort.HIGH: "Deeper reasoning for planning and analysis",
    ReasoningEffort.XHIGH: "Extra depth for hard, multi-step problems",
    ReasoningEffort.MAX: "Deepest reasoning; slowest and most expensive",
}

# What to assume of a model that takes effort but does not list its levels.
COMMON_EFFORTS = (ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH)

# Condensing history needs little reasoning, which would also use up its reserve.
SUMMARY_EFFORT = ReasoningEffort.LOW

_ORDER = list(ReasoningEffort)


def parse_reasoning_effort(value: str) -> ReasoningEffort:
    try:
        return ReasoningEffort(value.strip().lower())
    except ValueError:
        levels = ", ".join(level.value for level in ReasoningEffort)
        raise ValueError(
            f"Unknown reasoning effort '{value.strip()}'. Use one of: {levels}."
        ) from None


def nearest_effort(
    requested: ReasoningEffort, supported: Collection[ReasoningEffort]
) -> Optional[ReasoningEffort]:
    """The closest supported level; a tie goes to `high`, else to the lower level."""
    if not supported:
        return None
    rank = _ORDER.index(requested)
    return min(
        supported,
        key=lambda level: (
            abs(_ORDER.index(level) - rank),
            level is not ReasoningEffort.HIGH,
            _ORDER.index(level),
        ),
    )
