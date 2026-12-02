"""Tool approval for the TUI: the shared rules, a TUI way of asking."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional

from kerkov.cli.tool_approval_helper import ToolApprovalCliHelper
from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import (
    ApprovalRulesEngine,
    allow_rule_choices,
    render_call_string,
)
from kerkov.tools.base_tool import BaseTool
from kerkov.tui.dialogs import SelectDialog, SelectOption, TextPromptDialog
from kerkov.tui.runtime.store import ToolState, TranscriptStore

if TYPE_CHECKING:
    from kerkov.tui.runtime.input import TuiInputManager

ALLOW = "allow"
DENY = "deny"
DENY_WITH_MESSAGE = "deny_message"
SAVE_PREFIX = "save:"


class TuiApprovalHelper(ToolApprovalCliHelper):
    """Rule tiers and approval modes stay the CLI's; only the question differs."""

    def __init__(
        self,
        input_manager: "TuiInputManager",
        store: TranscriptStore,
        rules_engine: Optional[ApprovalRulesEngine] = None,
    ) -> None:
        super().__init__(input_manager, rules_engine)  # type: ignore[arg-type]
        self._store = store
        self._tui_input = input_manager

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
                self._store.set_tool_state(row, ToolState.DENIED)
        return result

    @property
    def save_scope(self) -> str:
        return "workspace" if self._workspace_approvals_path is not None else "session"

    async def _ask(
        self,
        tool: BaseTool,
        parameters: Dict[str, Any],
        requester: Optional[str],
    ) -> ToolApprovalResult:
        app = self._tui_input._require_app()
        choices = allow_rule_choices(tool, parameters)
        options = [SelectOption(ALLOW, "Allow once")]
        for index, choice in enumerate(choices):
            options.append(
                SelectOption(
                    f"{SAVE_PREFIX}{index}",
                    f"Allow and save rule ({self.save_scope})",
                    choice.rule_string,
                )
            )
        options += [
            SelectOption(DENY, "Deny"),
            SelectOption(DENY_WITH_MESSAGE, "Deny with message…"),
        ]
        title = f"Approve {render_call_string(tool.name, parameters)}"
        if requester is not None:
            title += f" · {requester}"
        answer = await app.dialogs.open(SelectDialog(title, options))
        if answer == ALLOW:
            return ToolApprovalResult(approved=True)
        if answer is not None and answer.startswith(SAVE_PREFIX):
            self._save_allow_rule(choices[int(answer[len(SAVE_PREFIX) :])])
            return ToolApprovalResult(approved=True)
        if answer == DENY_WITH_MESSAGE:
            message = await app.dialogs.open(
                TextPromptDialog("Deny with message", "Tell the model why.")
            )
            return ToolApprovalResult(approved=False, user_message=message or None)
        return ToolApprovalResult(approved=False)
