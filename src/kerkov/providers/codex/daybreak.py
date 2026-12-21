"""OpenAI Daybreak: which cyber access program a Codex request asks for.

OpenAI decides who may use a program and lists it per model in the account's
catalog. Kerkov only requests a listed one, so approval for Blue or Red needs no
tier setting here.
"""

from enum import Enum
from typing import Dict, Optional, Sequence

STANDARD_PROGRAM = "standard"
# Blue first: a general model that lists both takes `daybreak_blue` even for a
# Red-approved account. The dedicated cyber models list only `daybreak_red`.
DAYBREAK_PROGRAMS = ("daybreak_blue", "daybreak_red")
PROGRAM_LABELS: Dict[str, str] = {
    "daybreak_blue": "Daybreak Blue",
    "daybreak_red": "Daybreak Red",
    STANDARD_PROGRAM: "standard safeguards",
}


class DaybreakChoice(str, Enum):
    """The operator's Daybreak setting."""

    AUTO = "auto"  # send no program; OpenAI applies its default
    ON = "on"
    OFF = "off"


DAYBREAK_DESCRIPTIONS: Dict[DaybreakChoice, str] = {
    DaybreakChoice.ON: "Request the Daybreak tier your account has for the model.",
    DaybreakChoice.OFF: "Require the model to list standard safeguards before sending.",
    DaybreakChoice.AUTO: "Leave the choice to OpenAI.",
}


def parse_daybreak_choice(value: str) -> DaybreakChoice:
    try:
        return DaybreakChoice(value.strip().lower())
    except ValueError:
        raise ValueError(
            f"Unknown Daybreak setting '{value}'. Use on, off or auto."
        ) from None


def daybreak_program(offered: Sequence[str]) -> Optional[str]:
    """The Daybreak program to request from those a model lists, if any."""
    return next((name for name in DAYBREAK_PROGRAMS if name in offered), None)


def program_label(program: str) -> str:
    return PROGRAM_LABELS.get(program, program)
