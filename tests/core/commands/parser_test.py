"""The shared parser keeps plain-word aliases from swallowing ordinary prose."""

import unittest

from kerkov.core.commands.intents import Intent
from kerkov.core.commands.parser import parse


class ParsePlainWordAliasTest(unittest.TestCase):

    def test_standalone_aliases_quit(self):
        for text in ("quit", "exit", "  EXIT  ", "Quit"):
            with self.subTest(text=text):
                self.assertIs(parse(text).intent, Intent.QUIT)

    def test_slash_quit_keeps_working_with_arguments(self):
        self.assertIs(parse("/q").intent, Intent.QUIT)
        self.assertIs(parse("/q now").intent, Intent.QUIT)

    def test_sentences_starting_with_an_alias_are_chat(self):
        for text in (
            "Exit code 137: what does it mean?",
            "Quit unexpectedly after the update. What should I check?",
            "exit now",
        ):
            with self.subTest(text=text):
                self.assertIs(parse(text).intent, Intent.CHAT)

    def test_slash_commands_still_take_arguments(self):
        self.assertIs(parse("/mode red").intent, Intent.MODE)

    def test_assessment_requests_use_the_guided_command_and_keep_original_text(self):
        for text, restart in (
            ("Start compliance", False),
            ("Can you please run a compliance assessment?", False),
            ("let's run the compliance check", False),
            ("check my compliance", False),
            ("can u start a compliance assessment please?", False),
            ("RESTART the compliance assessment", True),
            ("run compliance again, please!", True),
            ("retry the compliance scan", True),
        ):
            with self.subTest(text=text):
                command = parse(text)
                self.assertIs(command.intent, Intent.ASSESS)
                self.assertEqual(command.raw, text)
                self.assertEqual(
                    command.parts, ["/assess", "restart"] if restart else ["/assess"]
                )

    def test_questions_conditions_and_unrelated_retries_stay_in_chat(self):
        for text in (
            "try again",
            "start the assessment",
            "let's run the assessment",
            "can you start the assessment?",
            "retry the assessment",
            "run the assessment again",
            "restart assessment",
            "why did compliance fail?",
            "what happens if I run compliance?",
            "don't run compliance",
            "check my assessment",
            "run compliance on host A only",
            "start compliance if the controller is ready",
            "run compliance and apply fixes",
            "run\ncompliance",
            '"restart assessment"',
        ):
            with self.subTest(text=text):
                self.assertIs(parse(text).intent, Intent.CHAT)
