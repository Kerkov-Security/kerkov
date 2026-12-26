"""Whether the assistant carries on by itself or checks in between steps.

Separate from approval gating (`approval_mode_manager.py`), which decides which
calls need a yes, and from verbosity, which only shapes the narration.
"""

from enum import Enum
from typing import Optional

from kerkov.core.logging.logger_factory import get_logger

logger = get_logger("ContinuationManager")


class Continuation(str, Enum):
    """When the assistant hands the turn back."""

    AUTO = "auto"
    STEP = "step"


CONTINUATION_DESCRIPTIONS: dict[Continuation, str] = {
    Continuation.AUTO: "Keep working until the task is done, blocked or needs you",
    Continuation.STEP: "Stop after each step, say what is next and wait",
}

CONTINUATION_PROMPTS: dict[Continuation, str] = {
    Continuation.AUTO: """TURN COMPLETION:
- Keep working until the request is finished. End your turn only when it is done, when you are blocked and have tried the reasonable alternatives, or when you need a decision only the operator can make.
- If you can name the next step and your tools can do it, do it now instead of describing it. Put progress notes in the same response as a tool call: a response without one hands the turn back.
- To end a turn in which you used tools, write your reply to the operator and call `end_turn` in the same response. A plain answer that needed no tools does not need `end_turn`.
- Kerkov asks the operator to approve calls that need it, so make the call instead of asking permission in prose. Ask first only when an action could disrupt or damage something the operator has not already agreed to, when it would leave the agreed scope, or when the request is ambiguous in a way that changes the result.
- A denied call is a decision. Do not work around it.
- Finishing the request is not extra work, but going beyond it is: stop once what was asked is done.""",
    Continuation.STEP: """TURN COMPLETION:
- The operator wants to steer between steps. After each meaningful step, stop, say what you found and what you would do next, and wait for a go-ahead.
- A step is one line of investigation or one change, not one tool call.""",
}


class ContinuationManager:
    """Manages whether the assistant carries on without being told to."""

    def __init__(self, initial: Continuation = Continuation.AUTO):
        self._current = initial
        logger.info(f"ContinuationManager initialized: {self._current.value}")

    @property
    def current(self) -> Continuation:
        return self._current

    def effective(self, one_shot: bool) -> Continuation:
        """What turns use; a run with no later turn never stops to wait for one."""
        return Continuation.AUTO if one_shot else self._current

    def set(self, continuation: Continuation) -> Continuation:
        previous = self._current
        self._current = continuation
        logger.info(f"Continuation switched: {previous.value} -> {continuation.value}")
        return self._current

    @staticmethod
    def parse(value: str) -> Optional[Continuation]:
        try:
            return Continuation(value.strip().lower())
        except ValueError:
            return None
