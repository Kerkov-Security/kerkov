"""Slash-command completion and palette entries."""

import asyncio
import unittest
from unittest.mock import MagicMock

from textual import events

from kerkov.tui.app import KerkovTui
from kerkov.tui.runtime.commands import (
    SlashCommand,
    find_command,
    slash_commands,
    suggest,
)
from kerkov.tui.status import StatusState


class SuggestTest(unittest.TestCase):
    def test_prefix_matches_come_first(self):
        names = [c.name for c in suggest("/re")]
        self.assertEqual(names[0], "/resume")

    def test_aliases_match_by_prefix(self):
        self.assertIn("/provider", [c.name for c in suggest("/providers")])

    def test_text_with_arguments_or_without_slash_suggests_nothing(self):
        for separator in (" ", "\t", "\n", "\u00a0"):
            with self.subTest(separator=separator):
                self.assertEqual(suggest(f"/verbosity{separator}quiet"), [])
        self.assertEqual(suggest("hello"), [])

    def test_bare_slash_lists_commands(self):
        self.assertTrue(suggest("/"))

    def test_a_name_no_command_resembles_suggests_nothing(self):
        # Help text is not matched: it offered /skill and /mode for this.
        self.assertEqual(suggest("/theme"), [])

    def test_transposed_letters_still_find_the_command(self):
        self.assertEqual([c.name for c in suggest("/mdoe")][:1], ["/mode"])

    def test_runs_bare_follows_the_syntax(self):
        self.assertTrue(find_command("/clear").runs_bare)
        self.assertTrue(find_command("/mode").runs_bare)
        self.assertEqual(find_command("quit").name, "/q")

    def test_editor_command_is_offered_and_runs_bare(self):
        self.assertIn("/prompt", [c.name for c in slash_commands()])
        self.assertTrue(find_command("/prompt").runs_bare)

    def test_assessment_is_guided_and_suggests_host_actions(self):
        command = suggest("/asses")[0]
        self.assertEqual(command.name, "/assess")
        self.assertTrue(command.runs_bare)
        self.assertEqual(command.usage, "/assess fix [host]")
        self.assertIn("/assess review [host]", command.syntax)
        self.assertIn("/assess restart", command.syntax)


class _RecordingApp(KerkovTui):
    def __init__(self) -> None:
        self.submitted: list[str] = []

        async def submit(text: str) -> None:
            self.submitted.append(text)

        super().__init__(
            StatusState(),
            save_setting=MagicMock(),
            submit_handler=submit,
            show_launch_notice=False,
        )


def _run(body) -> _RecordingApp:
    app = _RecordingApp()

    async def scenario() -> None:
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await body(app, pilot)

    asyncio.run(scenario())
    return app


class PromptCompletionTest(unittest.TestCase):
    def test_undo_restores_partial_command_and_suggestions(self) -> None:
        async def body(app, pilot) -> None:
            await pilot.press(*"/res", "tab")
            self.assertEqual(app.active_prompt.text, "/resume")
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "/res")
            self.assertTrue(app.active_prompt.suggestions_visible)
            self.assertEqual(app.active_prompt.suggestion_names[0], "/resume")

        self.assertEqual(_run(body).submitted, [])

    def test_palette_replacement_is_one_undoable_edit(self) -> None:
        command = SlashCommand("/note", (), "Note.", "Chat", ("/note <text>",))

        async def body(app, pilot) -> None:
            await pilot.press(*"draft", "ctrl+j", *"more", "shift+left")
            prompt = app.active_prompt
            selection = prompt.input.selection
            app.offer_slash_command(command)
            await pilot.pause()
            self.assertEqual(prompt.text, "/note ")
            self.assertEqual(prompt.input.cursor_location, (0, 6))
            await pilot.press("ctrl+z")
            self.assertEqual(prompt.text, "draft\nmore")
            self.assertEqual(prompt.input.selection, selection)

        self.assertEqual(_run(body).submitted, [])

    def test_typing_a_slash_shows_suggestions_and_tab_completes(self):
        async def body(app, pilot):
            await pilot.press(*"/res")
            prompt = app.active_prompt
            self.assertTrue(prompt.suggestions_visible)
            self.assertEqual(prompt.suggestion_names[0], "/resume")
            await pilot.press("tab")
            self.assertEqual(prompt.text, "/resume")
            self.assertFalse(prompt.suggestions_visible)

        _run(body)

    def test_enter_on_a_partial_bare_command_completes_it_first(self):
        async def body(app, pilot):
            await pilot.press(*"/cle", "enter")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "/clear")
            self.assertEqual(app.submitted, [])
            await pilot.press("enter")
            await pilot.pause()

        app = _run(body)
        self.assertEqual(app.submitted, ["/clear"])

    def test_enter_on_a_misspelled_command_does_not_run_the_fuzzy_match(self):
        async def body(app, pilot):
            await pilot.press(*"/clera", "enter")
            await pilot.pause()
            self.assertEqual(app.active_prompt.text, "/clear")

        app = _run(body)
        self.assertEqual(app.submitted, [])

    def test_mixed_case_names_and_aliases_submit_as_typed(self) -> None:
        commands = ["/ReSuMe", "/PrOvIdErS"]

        async def body(app, pilot):
            for typed in commands:
                await pilot.press(*typed)
                await pilot.pause()
                self.assertTrue(app.active_prompt.suggestions_visible)
                await pilot.press("enter")
                await pilot.pause()

        app = _run(body)
        self.assertEqual(app.submitted, commands)

    def test_enter_on_an_exact_alias_runs_it_as_typed(self):
        typed = next(
            alias
            for command in slash_commands()
            if command.runs_bare
            for alias in command.aliases
            if alias.startswith("/") and alias[1:].isalpha()
        )

        async def body(app, pilot):
            await pilot.press(*typed, "enter")
            await pilot.pause()

        app = _run(body)
        self.assertEqual(app.submitted, [typed])

    def test_a_command_needing_arguments_completes_with_a_space(self):
        command = SlashCommand("/scan", (), "Scan.", "Tools", ("/scan <target>",))

        async def body(app, pilot):
            prompt = app.active_prompt
            prompt._show_suggestions([command])
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(prompt.text, "/scan ")

        app = _run(body)
        self.assertEqual(app.submitted, [])

    def test_arrows_move_and_escape_hides(self):
        async def body(app, pilot):
            await pilot.press(*"/")
            prompt = app.active_prompt
            first = prompt.suggestion_names[0]
            await pilot.press("down", "tab")
            self.assertNotEqual(prompt.text.strip(), first)
            await pilot.press("ctrl+u", *"/m")
            self.assertTrue(prompt.suggestions_visible)
            await pilot.press("escape")
            self.assertFalse(prompt.suggestions_visible)

        _run(body)

    def test_a_typed_space_closes_suggestions(self):
        async def body(app, pilot):
            await pilot.press(*"/mode ")
            self.assertFalse(app.active_prompt.suggestions_visible)
            await pilot.press(*"red", "enter")
            await pilot.pause()

        app = _run(body)
        self.assertEqual(app.submitted, ["/mode red"])

    def test_newline_and_pasted_tab_preserve_command_arguments_on_enter(self):
        async def body(app, pilot):
            await pilot.press(*"/verbosity", "ctrl+j", *"silent", "enter")
            await pilot.pause()
            self.assertEqual(app.submitted, ["/verbosity\nsilent"])
            app.post_message(events.Paste("/verbosity\tstandard"))
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

        app = _run(body)
        self.assertEqual(app.submitted, ["/verbosity\nsilent", "/verbosity\tstandard"])


if __name__ == "__main__":
    unittest.main()
