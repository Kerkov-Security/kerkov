"""Approval helpers: the mode cycle, yolo detection and the offered options."""

import asyncio
import unittest
from unittest.mock import MagicMock, patch

from kerkov.cli.messages.switch_approval_message import SwitchApprovalMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.cli.messages.yolo_message import YoloMessage
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.approval_rules import (
    ApprovalRule,
    ApprovalRulesEngine,
    render_call_string,
)
from kerkov.tui.runtime.approval import (
    ALLOW,
    DENY,
    DENY_WITH_MESSAGE,
    RULE_LABEL_LIMIT,
    TuiApprovalHelper,
    approval_options,
    enables_yolo,
    next_approval_mode,
    rule_label,
)
from kerkov.tui.runtime.store import (
    RULE_DENIAL_LABEL,
    ApprovalOption,
    ApprovalRequest,
    ToolState,
    TranscriptStore,
)
from kerkov.tui.widgets.approval import _option_label, call_text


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
    def test_only_choices_with_shortcuts_show_numbers(self) -> None:
        option = ApprovalOption(DENY, "Deny", "details")
        self.assertEqual(_option_label(option, 1).plain, "1. Deny   (details)")
        self.assertEqual(_option_label(option, 9).plain, "9. Deny   (details)")
        self.assertEqual(_option_label(option, 10).plain, "   Deny   (details)")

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

    def test_rule_labels_unescape_brackets_but_not_wildcards(self):
        self.assertEqual(
            rule_label("delegate(tasks='[[]{x}[]]')"), "delegate(tasks='[{x}]')"
        )
        self.assertEqual(rule_label("exec(command='ls [*]')"), "exec(command='ls [*]')")

    def test_long_rule_labels_are_bounded(self):
        label = rule_label("exec(command='" + "a" * 500 + "')")
        self.assertEqual(len(label), RULE_LABEL_LIMIT)
        self.assertTrue(label.endswith("…"))


def _create_mock_request(tool_name: str, params: dict) -> ApprovalRequest:
    return ApprovalRequest(
        tool_name=tool_name,
        call=render_call_string(tool_name, params),
        options=[],
        future=MagicMock(),
        params=params,
    )


class CallTextTest(unittest.TestCase):
    def test_arguments_read_one_per_line(self):
        text = call_text(
            _create_mock_request("exec", {"command": "whoami", "mode": "one_shot"})
        ).plain
        self.assertEqual(text, 'exec\ncommand  "whoami"\nmode     "one_shot"')

    def test_strings_are_quoted_so_their_type_shows(self):
        params = {"flag": "true", "count": "3", "empty": "null"}
        quoted = call_text(_create_mock_request("mcp__srv__tool", params)).plain
        typed = call_text(
            _create_mock_request(
                "mcp__srv__tool", {"flag": True, "count": 3, "empty": None}
            )
        ).plain
        self.assertEqual(
            quoted, 'mcp__srv__tool\ncount  "3"\nempty  "null"\nflag   "true"'
        )
        self.assertEqual(typed, "mcp__srv__tool\ncount  3\nempty  null\nflag   true")

    def test_nested_arguments_are_indented_json(self):
        text = call_text(
            _create_mock_request("delegate", {"tasks": [{"agent_type": "recon"}]})
        ).plain
        self.assertIn('"agent_type": "recon"', text)
        self.assertNotIn("{'", text)

    def test_control_characters_in_a_string_stay_escaped_on_one_line(self):
        text = call_text(_create_mock_request("exec", {"command": "ls\nrm -rf /"}))
        self.assertIn("ls\\nrm -rf /", text.plain)

    def test_a_literal_backslash_n_reads_differently_from_a_newline(self):
        newline = call_text(_create_mock_request("exec", {"command": "a\nb"})).plain
        literal = call_text(_create_mock_request("exec", {"command": "a\\nb"})).plain
        self.assertNotEqual(newline, literal)
        self.assertEqual(newline, 'exec\ncommand  "a\\nb"')
        self.assertEqual(literal, 'exec\ncommand  "a\\\\nb"')

    def test_nested_strings_keep_newlines_and_backslashes_apart(self):
        newline = call_text(_create_mock_request("http", {"headers": {"X": "a\nb"}}))
        literal = call_text(_create_mock_request("http", {"headers": {"X": "a\\nb"}}))
        self.assertNotEqual(newline.plain, literal.plain)

    def test_write_keeps_its_summary_without_the_payload(self):
        params = {"file_path": "notes.md", "content": "secret body"}
        text = call_text(_create_mock_request("write", params)).plain
        self.assertNotIn("secret body", text)
        self.assertIn("notes.md", text)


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
