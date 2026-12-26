"""Tests for VerbosityManager."""

import asyncio
import unittest
from io import StringIO
from types import SimpleNamespace

from rich.console import Console

from kerkov.cli.messages.verbosity_info_message import VerbosityInfoMessage
from kerkov.core.session.verbosity_manager import Verbosity, VerbosityManager
from kerkov.core.session.verbosity_prompts import VERBOSITY_PROMPTS


class VerbosityTest(unittest.TestCase):
    def test_every_level_has_a_description_and_prompt(self):
        self.assertEqual(set(VerbosityManager().list_levels()), set(Verbosity))
        self.assertEqual(set(VERBOSITY_PROMPTS), set(Verbosity))

    def test_defaults_to_normal_and_can_be_set(self):
        manager = VerbosityManager()
        self.assertIs(manager.current, Verbosity.NORMAL)
        self.assertIs(manager.set(Verbosity.QUIET), Verbosity.QUIET)
        self.assertIs(manager.current, Verbosity.QUIET)

    def test_info_shows_the_literal_choices(self) -> None:
        output = StringIO()
        cli = SimpleNamespace(
            console=Console(file=output), verbosity_manager=VerbosityManager()
        )
        asyncio.run(VerbosityInfoMessage().execute(cli))
        self.assertIn("/verbosity [quiet|normal|detailed]", output.getvalue())

    def test_former_names_still_load(self):
        """Saved settings and transcripts keep the names they were written with."""
        for former, current in {
            "guided": Verbosity.DETAILED,
            "standard": Verbosity.NORMAL,
            "aggressive": Verbosity.QUIET,
            "silent": Verbosity.QUIET,
        }.items():
            with self.subTest(former=former):
                self.assertIs(Verbosity(former), current)
                self.assertIs(VerbosityManager.parse(former.upper()), current)

    def test_unknown_names_are_refused(self):
        for value in ("autonomous", "invalid", ""):
            self.assertIsNone(VerbosityManager.parse(value))
        with self.assertRaises(ValueError):
            Verbosity("invalid")


if __name__ == "__main__":
    unittest.main()
