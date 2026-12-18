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
