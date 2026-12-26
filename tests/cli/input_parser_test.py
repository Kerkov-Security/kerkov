"""Tests for InputParser dispatching to the verbosity/approval message classes."""

import unittest

from kerkov.cli.input_parser import InputParser, find_command
from kerkov.cli.messages.approval_info_message import ApprovalInfoMessage
from kerkov.cli.messages.autonomy_info_message import AutonomyInfoMessage
from kerkov.cli.messages.continuation_message import ContinuationMessage
from kerkov.cli.messages.credentials_message import CredentialsMessage
from kerkov.cli.messages.general_message import GeneralMessage
from kerkov.cli.messages.logout_message import LogoutMessage
from kerkov.cli.messages.model_info_message import ModelInfoMessage
from kerkov.cli.messages.provider_info_message import ProviderInfoMessage
from kerkov.cli.messages.quit_message import QuitMessage
from kerkov.cli.messages.switch_approval_message import SwitchApprovalMessage
from kerkov.cli.messages.switch_autonomy_message import SwitchAutonomyMessage
from kerkov.cli.messages.switch_model_message import SwitchModelMessage
from kerkov.cli.messages.switch_provider_message import SwitchProviderMessage
from kerkov.cli.messages.switch_verbosity_message import SwitchVerbosityMessage
from kerkov.cli.messages.unknown_command_message import UnknownCommandMessage
from kerkov.cli.messages.usage_message import UsageMessage
from kerkov.cli.messages.verbosity_info_message import VerbosityInfoMessage
from kerkov.cli.messages.yolo_message import YoloMessage
from kerkov.cli.messages.zap_message import ZapMessage


class InputParserUnknownCommandTest(unittest.TestCase):

    def test_mistyped_command_is_rejected_with_a_suggestion(self):
        result = InputParser.parse_for_message_type("/aproval strict")
        self.assertIsInstance(result, UnknownCommandMessage)
        self.assertEqual(result.command, "/aproval")
        self.assertIn("Did you mean /approval?", result.detail)

    def test_text_starting_with_a_path_is_still_chat(self):
        result = InputParser.parse_for_message_type("/etc/hosts has a stale entry")
        self.assertIsInstance(result, GeneralMessage)


class InputParserQuitTest(unittest.TestCase):

    def test_standalone_aliases_quit(self):
        for text in ("/q", "quit", "exit"):
            with self.subTest(text=text):
                result = InputParser.parse_for_message_type(text)
                self.assertIsInstance(result, QuitMessage)

    def test_question_starting_with_exit_is_sent_as_chat(self):
        text = "Exit code 137: what does it mean?"
        result = InputParser.parse_for_message_type(text)
        self.assertIsInstance(result, GeneralMessage)
        self.assertEqual(result.user_input, text)


class InputParserVerbosityTest(unittest.TestCase):

    def test_bare_verbosity_returns_info(self):
        result = InputParser.parse_for_message_type("/verbosity")
        self.assertIsInstance(result, VerbosityInfoMessage)

    def test_verbosity_with_arg_returns_switch(self):
        result = InputParser.parse_for_message_type("/verbosity silent")
        self.assertIsInstance(result, SwitchVerbosityMessage)
        self.assertEqual(result.verbosity_str, "silent")

    def test_continuation_command(self):
        result = InputParser.parse_for_message_type("/continuation step")
        self.assertIsInstance(result, ContinuationMessage)
        self.assertEqual(result.argument, "step")


class InputParserApprovalTest(unittest.TestCase):

    def test_bare_approval_returns_info(self):
        result = InputParser.parse_for_message_type("/approval")
        self.assertIsInstance(result, ApprovalInfoMessage)

    def test_approval_with_arg_returns_switch(self):
        result = InputParser.parse_for_message_type("/approval permissive")
        self.assertIsInstance(result, SwitchApprovalMessage)
        self.assertEqual(result.mode_str, "permissive")


class InputParserAutonomyTest(unittest.TestCase):

    def test_bare_autonomy_returns_info(self):
        result = InputParser.parse_for_message_type("/autonomy")
        self.assertIsInstance(result, AutonomyInfoMessage)

    def test_autonomy_with_arg_returns_switch(self):
        result = InputParser.parse_for_message_type("/autonomy 3")
        self.assertIsInstance(result, SwitchAutonomyMessage)


class InputParserYoloTest(unittest.TestCase):

    def test_bare_yolo(self):
        result = InputParser.parse_for_message_type("/yolo")
        self.assertIsInstance(result, YoloMessage)
        self.assertEqual(result.arg, "")

    def test_yolo_on(self):
        result = InputParser.parse_for_message_type("/yolo on")
        self.assertIsInstance(result, YoloMessage)
        self.assertEqual(result.arg, "on")


class InputParserProviderTest(unittest.TestCase):

    def test_bare_provider_opens_provider_picker(self):
        result = InputParser.parse_for_message_type("/provider")
        self.assertIsInstance(result, ProviderInfoMessage)

    def test_plural_provider_alias_opens_same_picker(self):
        result = InputParser.parse_for_message_type("/providers")
        self.assertIsInstance(result, ProviderInfoMessage)

    def test_plural_alias_can_switch_directly(self):
        result = InputParser.parse_for_message_type("/providers ollama")
        self.assertIsInstance(result, SwitchProviderMessage)
        self.assertEqual(result.new_provider_name, "ollama")

    def test_codex_login_is_not_a_registered_command(self):
        self.assertIsNone(find_command("/codex-login"))


class InputParserModelTest(unittest.TestCase):

    def test_bare_model_opens_model_picker(self):
        result = InputParser.parse_for_message_type("/model")
        self.assertIsInstance(result, ModelInfoMessage)

    def test_plural_model_alias_opens_same_picker(self):
        result = InputParser.parse_for_message_type("/models")
        self.assertIsInstance(result, ModelInfoMessage)

    def test_plural_alias_can_switch_directly(self):
        result = InputParser.parse_for_message_type("/models gpt-5.6-terra")
        self.assertIsInstance(result, SwitchModelMessage)
        self.assertEqual(result.model_name, "gpt-5.6-terra")

    def test_auto_and_openrouter_auto_remain_distinct_commands(self):
        auto = InputParser.parse_for_message_type("/model auto")
        openrouter = InputParser.parse_for_message_type("/model openrouter/auto")
        self.assertIsInstance(auto, SwitchModelMessage)
        self.assertIsInstance(openrouter, SwitchModelMessage)
        self.assertEqual(auto.model_name, "auto")
        self.assertEqual(openrouter.model_name, "openrouter/auto")


class InputParserUsageTest(unittest.TestCase):

    def test_bare_usage_selects_active_engagement(self):
        result = InputParser.parse_for_message_type("/usage")
        self.assertIsInstance(result, UsageMessage)
        self.assertIsNone(result.engagement_id)
        self.assertFalse(result.invalid)

    def test_usage_accepts_one_engagement_id(self):
        result = InputParser.parse_for_message_type("/usage 2026-09-20-a1b2c3d4")
        self.assertIsInstance(result, UsageMessage)
        self.assertEqual(result.engagement_id, "2026-09-20-a1b2c3d4")

    def test_usage_rejects_extra_arguments(self):
        result = InputParser.parse_for_message_type("/usage first second")
        self.assertIsInstance(result, UsageMessage)
        self.assertTrue(result.invalid)


class InputParserCredentialsTest(unittest.TestCase):

    def test_bare_auth_returns_status(self):
        result = InputParser.parse_for_message_type("/auth")
        self.assertIsInstance(result, CredentialsMessage)
        self.assertEqual(result.action, "status")

    def test_auth_set_uses_separate_secret_prompt(self):
        result = InputParser.parse_for_message_type("/auth set gemini")
        self.assertIsInstance(result, CredentialsMessage)
        self.assertEqual(result.action, "set")
        self.assertEqual(result.target, "gemini")
        self.assertFalse(result.session_only)

    def test_auth_session_flag(self):
        result = InputParser.parse_for_message_type("/auth set openrouter --session")
        self.assertTrue(result.session_only)

    def test_auth_shorthand_targets_tavily(self):
        result = InputParser.parse_for_message_type("/auth tavily")
        self.assertEqual(result.action, "set")
        self.assertEqual(result.target, "tavily")

    def test_auth_rejects_secret_in_command_position(self):
        result = InputParser.parse_for_message_type(
            "/auth set gemini should-not-be-accepted"
        )
        self.assertEqual(result.action, "invalid")

    def test_bare_logout_opens_credential_picker(self):
        result = InputParser.parse_for_message_type("/logout")
        self.assertIsInstance(result, LogoutMessage)
        self.assertEqual(result.target, "")

    def test_logout_can_preselect_a_target(self):
        result = InputParser.parse_for_message_type("/signout codex")
        self.assertIsInstance(result, LogoutMessage)
        self.assertEqual(result.target, "codex")


class InputParserZapTest(unittest.TestCase):
    def test_bare_zap_returns_status(self):
        result = InputParser.parse_for_message_type("/zap")
        self.assertIsInstance(result, ZapMessage)
        self.assertEqual(result.action, "status")

    def test_zap_setup_is_rejected(self):
        result = InputParser.parse_for_message_type("/zap setup")
        self.assertIsInstance(result, ZapMessage)
        self.assertEqual(result.action, "invalid")

    def test_zap_stop_is_parsed(self):
        result = InputParser.parse_for_message_type("/zap stop")
        self.assertEqual(result.action, "stop")

    def test_unknown_zap_subcommand_is_rejected(self):
        result = InputParser.parse_for_message_type("/zap launch-with-secret")
        self.assertEqual(result.action, "invalid")


if __name__ == "__main__":
    unittest.main()
