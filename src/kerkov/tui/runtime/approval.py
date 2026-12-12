"""Tool approval for the TUI: the shared rules, asked in place of the prompt.

Rule tiers and the strict/normal/permissive/yolo modes are the CLI helper's.
Only the question changes: `_ask` puts an `ApprovalRequest` in the store and
waits; the approval prompt that replaces the input resolves it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, Optional

from kerkov.cli.messages.switch_approval_message import SwitchApprovalMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.cli.messages.user_message import UserMessage
from kerkov.cli.messages.yolo_message import YoloMessage
from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.session.approval_mode_manager import ApprovalMode, ApprovalModeManager
from kerkov.core.session.approval_rules import (
    AllowRuleChoice,
    ApprovalRulesEngine,
    allow_rule_choices,
    render_call_string,
)
from kerkov.core.session.autonomy_manager import AutonomyManager, preset_for
from kerkov.tools.base_tool import BaseTool
from kerkov.tui.runtime.store import (
    RULE_DENIAL_LABEL,
    ApprovalAnswer,
    ApprovalOption,
    ApprovalRequest,
    ToolState,
    TranscriptStore,
)

if TYPE_CHECKING:
    from kerkov.tui.runtime.input import TuiInputManager

ALLOW = "allow"
DENY = "deny"
DENY_WITH_MESSAGE = "deny_message"
SAVE_PREFIX = "save:"

RULE_LABEL_LIMIT = 100

# shift+tab cycles these; yolo is never one keypress away.
APPROVAL_CYCLE = (ApprovalMode.STRICT, ApprovalMode.NORMAL, ApprovalMode.PERMISSIVE)


def next_approval_mode(current: ApprovalMode) -> ApprovalMode:
    if current not in APPROVAL_CYCLE:
        return APPROVAL_CYCLE[0]
    return APPROVAL_CYCLE[(APPROVAL_CYCLE.index(current) + 1) % len(APPROVAL_CYCLE)]


def enables_yolo(message: UserMessage, current: ApprovalMode) -> bool:
    """Whether running `message` would turn approvals off."""
    if isinstance(message, SwitchApprovalMessage):
        return ApprovalModeManager.parse(message.mode_str) is ApprovalMode.YOLO
    if isinstance(message, YoloMessage):
        if message.arg in {"on", "true", "1", "yes"}:
            return True
        return message.arg == "" and current is not ApprovalMode.YOLO
    if isinstance(message, SwitchAutonomyMessage):
        level = AutonomyManager.parse_level(message.level_str)
        return level is not None and preset_for(level)[1] is ApprovalMode.YOLO
    return False


def rule_label(rule_string: str, limit: int = RULE_LABEL_LIMIT) -> str:
    """A saved rule as the option shows it: bounded, brackets unescaped.

    Saved values escape glob metacharacters (`[[]` for `[`); brackets read
    back plainly, while `[*]` and `[?]` stay escaped so a literal is still
    told apart from a wildcard.
    """
    label = rule_string.replace("[[]", "[").replace("[]]", "]")
    if len(label) > limit:
        label = label[: limit - 1] + "…"
    return label


def approval_options(
    tool: BaseTool, choices: list[AllowRuleChoice], scope: str
) -> list[ApprovalOption]:
    """Allow once, one save option per scoped rule, deny, deny with message.

    Saving is offered only for rules the tool's `approval_scope` allows, and
    never for a tool asked about on every call, where a rule could not apply.
    """
    options = [ApprovalOption(ALLOW, "Allow once")]
    if not tool.prompts_every_call:
        for index, choice in enumerate(choices):
            options.append(
                ApprovalOption(
                    f"{SAVE_PREFIX}{index}",
                    f"Allow {choice.label}, save rule",
                    f"{scope} · {rule_label(choice.rule_string)}",
                )
            )
    options += [
        ApprovalOption(DENY, "Deny"),
        ApprovalOption(DENY_WITH_MESSAGE, "Deny with message…"),
    ]
    return options


class TuiApprovalHelper(ToolApprovalCliHelper):
    def __init__(
        self,
        input_manager: "TuiInputManager",
        store: TranscriptStore,
        rules_engine: Optional[ApprovalRulesEngine] = None,
    ) -> None:
        super().__init__(input_manager, rules_engine)  # type: ignore[arg-type]
        self._store = store

    async def get_tool_usage_approval(
        self,
        tool: BaseTool,
        parameters: Dict[str, Any],
        approval_mode: ApprovalMode,
        *,
        requester: Optional[str] = None,
    ) -> ToolApprovalResult:
        result = await super().get_tool_usage_approval(
            tool, parameters, approval_mode, requester=requester
        )
        if not result.approved and requester is None:
            row = self._store.current_tool()
            if row is not None:
                changes = {"error": RULE_DENIAL_LABEL} if result.denied_by_rule else {}
                self._store.set_tool_state(row, ToolState.DENIED, **changes)
        return result

    def _show_rule_denial(self, requester: Optional[str]) -> None:
        """Nothing to print: the row shows it, and printing would corrupt the screen."""

    @property
    def save_scope(self) -> str:
        return "workspace" if self._workspace_approvals_path is not None else "session"

    async def _ask(
        self,
        tool: BaseTool,
        parameters: Dict[str, Any],
        requester: Optional[str],
    ) -> ToolApprovalResult:
        choices = allow_rule_choices(tool, parameters)
        request = ApprovalRequest(
            tool_name=tool.name,
            call=render_call_string(tool.name, parameters),
            options=approval_options(tool, choices, self.save_scope),
            future=asyncio.get_running_loop().create_future(),
            requester=requester,
            params=dict(parameters),
        )
        self._store.request_approval(request)
        try:
            answer = await request.future
        finally:
            # Cancelled (quit, interrupt) or answered: the prompt goes away.
            self._store.withdraw_approval(request)
        return self._result(answer, choices)

    def _result(
        self, answer: ApprovalAnswer, choices: list[AllowRuleChoice]
    ) -> ToolApprovalResult:
        if answer.key == ALLOW:
            return ToolApprovalResult(approved=True)
        if answer.key.startswith(SAVE_PREFIX):
            self._save_allow_rule(choices[int(answer.key[len(SAVE_PREFIX) :])])
            return ToolApprovalResult(approved=True)
        return ToolApprovalResult(approved=False, user_message=answer.message or None)
