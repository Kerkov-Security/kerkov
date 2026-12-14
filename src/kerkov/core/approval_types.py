"""Front-end-neutral tool-approval types shared by the engine and both adapters."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterator, Optional

from pydantic import BaseModel

# What the model reads when a deny rule refused a call without asking anyone.
RULE_DENIAL_MESSAGE = (
    "Blocked by a deny rule in the operator's approval rules; the operator was "
    "not asked. Do not retry the call or rephrase it to get past the rule. If "
    "you need it, say so: the operator can change the rule."
)


class ToolApprovalResult(BaseModel):
    approved: bool
    user_message: Optional[str] = None
    # A deny rule refused the call; the operator never saw it.
    denied_by_rule: bool = False


# Says whether the live policy allows a call, given its params, without asking.
FollowupAuthorizer = Callable[[Dict[str, Any]], bool]

_followup_authorizer: ContextVar[Optional[FollowupAuthorizer]] = ContextVar(
    "followup_authorizer", default=None
)


@contextmanager
def authorizing_followups(authorizer: FollowupAuthorizer) -> Iterator[None]:
    """Let the running tool check the further calls its own call leads to."""
    token = _followup_authorizer.set(authorizer)
    try:
        yield
    finally:
        _followup_authorizer.reset(token)


def followup_permitted(params: Dict[str, Any]) -> bool:
    """Whether the running tool may make this call too; False when unknown."""
    authorizer = _followup_authorizer.get()
    return authorizer is not None and authorizer(params)
