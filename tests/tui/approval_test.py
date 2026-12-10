"""Approval helpers: the mode cycle, yolo detection and the offered options."""

import asyncio
import unittest
from unittest.mock import MagicMock, patch

from kerkov.cli.messages.switch_approval_message import SwitchApprovalMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.cli.messages.yolo_message import YoloMessage
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import ApprovalRule, ApprovalRulesEngine
from kerkov.tui.runtime.approval import (
    ALLOW,
    DENY,
    DENY_WITH_MESSAGE,
    TuiApprovalHelper,
    approval_options,
    enables_yolo,
    next_approval_mode,
)
from kerkov.tui.runtime.store import RULE_DENIAL_LABEL, ToolState, TranscriptStore


def _create_mock_tool(prompts_every_call: bool = False) -> MagicMock:
    tool = MagicMock()
    tool.name = "exec"
    tool.prompts_every_call = prompts_every_call
    return tool


def _create_mock_choice(pattern: str) -> MagicMock:
    choice = MagicMock()
    choice.label = "any matching exec call"
    choice.rule_string = f"exec(command='{pattern}')"
    return choice


class ApprovalCycleTest(unittest.TestCase):
    def test_cycle_order_and_yolo_exit(self):
        self.assertEqual(next_approval_mode(ApprovalMode.STRICT), ApprovalMode.NORMAL)
        self.assertEqual(
            next_approval_mode(ApprovalMode.NORMAL), ApprovalMode.PERMISSIVE
        )
        self.assertEqual(
            next_approval_mode(ApprovalMode.PERMISSIVE), ApprovalMode.STRICT
        )
        self.assertEqual(next_approval_mode(ApprovalMode.YOLO), ApprovalMode.STRICT)


class EnablesYoloTest(unittest.TestCase):
    def test_messages_that_turn_approvals_off(self):
        normal = ApprovalMode.NORMAL
        self.assertTrue(enables_yolo(SwitchApprovalMessage("yolo"), normal))
        self.assertFalse(enables_yolo(SwitchApprovalMessage("strict"), normal))
        self.assertTrue(enables_yolo(YoloMessage("on"), normal))
        self.assertTrue(enables_yolo(YoloMessage(), normal))
        self.assertFalse(enables_yolo(YoloMessage(), ApprovalMode.YOLO))
        self.assertFalse(enables_yolo(YoloMessage("off"), normal))

    def test_the_autonomous_preset_turns_approvals_off(self):
        normal = ApprovalMode.NORMAL
        self.assertTrue(enables_yolo(SwitchAutonomyMessage("4"), normal))
        self.assertTrue(enables_yolo(SwitchAutonomyMessage("autonomous"), normal))
        self.assertFalse(enables_yolo(SwitchAutonomyMessage("3"), normal))
        self.assertFalse(enables_yolo(SwitchAutonomyMessage("9"), normal))


class ApprovalOptionsTest(unittest.TestCase):
    def test_one_save_option_per_scoped_rule(self):
        options = approval_options(
            _create_mock_tool(),
            [_create_mock_choice("nmap *"), _create_mock_choice("nmap -sV x")],
            "workspace",
        )
        keys = [o.key for o in options]
        self.assertEqual(keys, [ALLOW, "save:0", "save:1", DENY, DENY_WITH_MESSAGE])
        self.assertIn("workspace", options[1].detail)
        self.assertIn("nmap *", options[1].detail)

    def test_unsaveable_calls_offer_no_save(self):
        keys = [o.key for o in approval_options(_create_mock_tool(), [], "session")]
        self.assertEqual(keys, [ALLOW, DENY, DENY_WITH_MESSAGE])

    def test_per_call_tools_offer_no_save(self):
        options = approval_options(
            _create_mock_tool(prompts_every_call=True),
            [_create_mock_choice("x")],
            "session",
        )
        self.assertNotIn("save:0", [o.key for o in options])


if __name__ == "__main__":
    unittest.main()


class RuleDenialTest(unittest.TestCase):
    def test_rule_denial_marks_the_row_without_printing(self):
        store = TranscriptStore()
        row = store.add_tool("exec", {"command": "rm -rf /"})
        engine = ApprovalRulesEngine(
            file_rules=[ApprovalRule(action="deny", tool="exec", params={})]
        )
        helper = TuiApprovalHelper(MagicMock(), store, engine)

        with patch("kerkov.cli.tool_approval_helper.console") as console:
            result = asyncio.run(
                helper.get_tool_usage_approval(
                    _create_mock_tool(), {"command": "rm -rf /"}, ApprovalMode.NORMAL
                )
            )

        self.assertTrue(result.denied_by_rule)
        console.print.assert_not_called()
        self.assertEqual(row.state, ToolState.DENIED)
        self.assertEqual(row.error, RULE_DENIAL_LABEL)
