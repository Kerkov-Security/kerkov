"""The `/continuation` command, shared by the terminal and web front ends."""

from dataclasses import dataclass
from typing import Optional

from kerkov.core.saved_setting import override_notice, save_choice
from kerkov.core.session.continuation import (
    CONTINUATION_DESCRIPTIONS,
    Continuation,
    ContinuationManager,
)

CONTINUATION_SETTING = "CONTINUATION"


@dataclass(frozen=True)
class ContinuationReply:
    title: str
    detail: str
    changed: bool


def run_continuation_command(
    manager: ContinuationManager, argument: Optional[str], *, one_shot: bool = False
) -> ContinuationReply:
    """Report or change the setting, raising `ValueError` with a displayable cause.

    A `one_shot` run reports what it does, then the preference it does not use.
    """
    default = Continuation.AUTO.value
    if argument is None:
        notice = override_notice(CONTINUATION_SETTING, default=default)
    else:
        parsed = ContinuationManager.parse(argument)
        if parsed is None:
            raise ValueError(f"Invalid continuation '{argument}'. Use auto or step.")
        manager.set(parsed)
        notice = save_choice(CONTINUATION_SETTING, parsed.value, default=default)
    current = manager.effective(one_shot)
    title = f"Continuation: {current.value}"
    parts = [f"{CONTINUATION_DESCRIPTIONS[current]}."]
    if current is not manager.current:
        title += " for this run"
        parts.append(
            "Nobody can answer a run without an operator, so it does not wait. "
            f"Interactive sessions use {manager.current.value}."
        )
    parts.append(notice)
    return ContinuationReply(
        title=title,
        detail=" ".join(part for part in parts if part),
        changed=argument is not None,
    )
