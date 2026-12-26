"""Tests for the /help command and the command table it renders from."""

import asyncio
import io
import unittest
from unittest.mock import MagicMock

from rich.console import Console

from kerkov.cli.input_parser import COMMANDS, InputParser, find_command
from kerkov.cli.messages.general_message import GeneralMessage
from kerkov.cli.messages.help_entry import CATEGORIES
from kerkov.cli.messages.help_message import HelpMessage


def _create_mock_cli() -> MagicMock:
    cli = MagicMock()
    cli.console = MagicMock()
    cli.mode_manager.current_mode.color = "magenta"
    return cli


def _printed_text(cli: MagicMock) -> str:
    """Concatenate every positional string passed to console.print."""
    chunks = []
    for call in cli.console.print.call_args_list:
        if call.args and isinstance(call.args[0], str):
            chunks.append(call.args[0])
    return "\n".join(chunks)


class HelpMessageTest(unittest.TestCase):

    def _run(self, coro):
        return asyncio.run(coro)

    def test_overview_lists_every_category(self):
        cli = _create_mock_cli()
        self._run(HelpMessage().execute(cli))

        text = _printed_text(cli)
        for category in CATEGORIES:
            self.assertIn(category, text)

    def test_overview_lists_every_command(self):
        cli = _create_mock_cli()
        self._run(HelpMessage().execute(cli))

        text = _printed_text(cli)
        for command in COMMANDS:
            self.assertIn(command.name, text)

    def test_detail_for_known_command(self):
        cli = _create_mock_cli()
        self._run(HelpMessage("skill").execute(cli))

        text = _printed_text(cli)
        self.assertIn("/skill", text)
        self.assertIn("/skill search <query>", text)

    def test_browser_detail_keeps_both_optional_arguments(self):
        detail = self._rendered("browser")
        self.assertIn("/browser local [chrome|edge] [profile]", detail)
        self.assertIn("In normal mode, unmatched actions prompt", detail)
        self.assertIn("Permissive and yolo modes can skip prompts", detail)

    def test_help_renders_bracketed_text_literally(self):
        overview = self._rendered(None)
        for command in COMMANDS:
            entry = command.help
            self.assertIn(entry.summary, overview)
            detail = self._rendered(command.name)
            for text in (*entry.syntax, *entry.examples, entry.details):
                self.assertIn(text, detail)

    def _rendered(self, command):
        cli = _create_mock_cli()
        cli.console = Console(record=True, width=5000, file=io.StringIO())
        self._run(HelpMessage(command).execute(cli))
        return cli.console.export_text()

    def test_detail_accepts_leading_slash(self):
        cli = _create_mock_cli()
        self._run(HelpMessage("/mode").execute(cli))

        self.assertIn("/mode", _printed_text(cli))

    def test_detail_for_alias_shows_canonical_command(self):
        cli = _create_mock_cli()
        self._run(HelpMessage("quit").execute(cli))

        text = _printed_text(cli)
        self.assertIn("/q", text)
        self.assertIn("quit, exit", text)

    def test_detail_for_unknown_command_does_not_crash(self):
        cli = _create_mock_cli()
        self._run(HelpMessage("/nonsense").execute(cli))

        self.assertIn("Unknown command", _printed_text(cli))

    def test_unknown_topic_is_printed_literally(self) -> None:
        cli = _create_mock_cli()
        output = io.StringIO()
        cli.console = Console(file=output, force_terminal=False)
        self._run(HelpMessage("[/report]").execute(cli))
        self.assertIn("Unknown command: [/report]", output.getvalue())

    def test_overview_and_detail_preserve_optional_arguments(self) -> None:
        cli = _create_mock_cli()
        overview = io.StringIO()
        cli.console = Console(file=overview, width=5000, force_terminal=False)
        self._run(HelpMessage().execute(cli))
        for command in COMMANDS:
            with self.subTest(command=command.name):
                forms = command.help.syntax or [command.name]
                self.assertIn(forms[0], overview.getvalue())
                output = io.StringIO()
                cli.console = Console(file=output, width=5000, force_terminal=False)
                self._run(HelpMessage(command.name).execute(cli))
                for form in forms:
                    self.assertIn(form, output.getvalue())

    def test_zap_help_documents_automatic_start(self):
        cli = _create_mock_cli()
        self._run(HelpMessage("zap").execute(cli))

        text = _printed_text(cli)
        self.assertNotIn("/zap setup", text)
        self.assertIn("automatically starts", text)
        self.assertIn("loopback", text)


class CommandTableTest(unittest.TestCase):
    """The table is the single source of truth; these guard its invariants."""

    def test_every_command_parses_to_its_builder_output(self):
        for command in COMMANDS:
            parsed = InputParser.parse_for_message_type(command.name)
            expected = command.build([command.name], command.name)
            self.assertNotIsInstance(
                parsed,
                GeneralMessage,
                f"{command.name} is in the table but does not parse",
            )
            self.assertIs(type(parsed), type(expected))

    def test_every_command_category_is_declared(self):
        for command in COMMANDS:
            self.assertIn(command.help.category, CATEGORIES)

    def test_command_names_are_unique(self):
        seen = [name for command in COMMANDS for name in command.names]
        self.assertEqual(len(seen), len(set(seen)))

    def test_find_command_matches_names_and_aliases(self):
        self.assertIsNotNone(find_command("/help"))
        self.assertIsNotNone(find_command("help"))
        self.assertIsNotNone(find_command("exit"))
        self.assertIsNotNone(find_command("/q"))
        self.assertIsNone(find_command("/does-not-exist"))

    def test_help_command_is_registered(self):
        self.assertIsNotNone(find_command("/help"))


if __name__ == "__main__":
    unittest.main()
