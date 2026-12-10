"""Front-end-neutral tool-approval types shared by the engine and both adapters."""

from typing import Optional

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
