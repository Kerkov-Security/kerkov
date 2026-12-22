"""The dialog stack and its select, confirm and text prompts."""

import asyncio
import unittest
from typing import Any, Callable, Coroutine

from textual.widgets import Input, OptionList

from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import (
    ConfirmDialog,
    SelectDialog,
    SelectOption,
    TextPromptDialog,
)
from kerkov.tui.dialogs.engagements import PAGE_SIZE, EngagementDialog
from kerkov.tui.status import StatusState

OPTIONS = [
    SelectOption("anthropic", "Anthropic", "claude models"),
    SelectOption("gemini", "Gemini"),
    SelectOption("ollama", "Ollama", "local"),
]


def _open_and_drive(
    dialog: Any,
    keys: Callable[[Any], Coroutine[Any, Any, None]],
) -> Any:
    """Open `dialog`, run `keys` against the pilot, and return its result."""
    result: dict[str, Any] = {}

    async def scenario() -> None:
        app = KerkovTui(StatusState(), show_launch_notice=False)
        async with app.run_test(size=(120, 40)) as pilot:
            task = asyncio.create_task(app.dialogs.open(dialog))
            await pilot.pause()
            await keys(pilot)
            await pilot.pause()
            result["value"] = await asyncio.wait_for(task, 5)
            result["depth"] = app.dialogs.depth

    asyncio.run(scenario())
    assert result["depth"] == 0
    return result["value"]


class SelectDialogTest(unittest.TestCase):
    def test_enter_picks_the_highlighted_option(self):
        async def keys(pilot):
            await pilot.press("down", "enter")

        self.assertEqual(
            _open_and_drive(SelectDialog("Provider", OPTIONS), keys), "gemini"
        )

    def test_typing_filters_fuzzily(self):
        async def keys(pilot):
            await pilot.press(*"olm", "enter")

        self.assertEqual(
            _open_and_drive(SelectDialog("Provider", OPTIONS), keys), "ollama"
        )

    def test_description_is_searchable(self):
        async def keys(pilot):
            await pilot.press(*"claude", "enter")

        self.assertEqual(
            _open_and_drive(SelectDialog("Provider", OPTIONS), keys), "anthropic"
        )

    def test_no_match_keeps_the_dialog_open_until_escape(self):
        async def keys(pilot):
            await pilot.press(*"zzz", "enter")
            await pilot.pause()
            self.assertIsInstance(pilot.app.screen, SelectDialog)
            await pilot.press("escape")

        self.assertIsNone(_open_and_drive(SelectDialog("Provider", OPTIONS), keys))

    def test_default_is_highlighted(self):
        async def keys(pilot):
            await pilot.press("enter")

        dialog = SelectDialog("Provider", OPTIONS, default="ollama")
        self.assertEqual(_open_and_drive(dialog, keys), "ollama")


class EngagementDialogTest(unittest.TestCase):
    def test_page_controls_stay_visible_and_select_the_first_real_result(self):
        options = [
            SelectOption(str(n), f"Conversation {n}") for n in range(PAGE_SIZE + 1)
        ]
        dialog = EngagementDialog("History", options)

        async def keys(pilot):
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            rows = dialog.query_one(OptionList)
            frame = dialog.query_one(".dialog-frame")
            self.assertIn(rows.region, frame.content_region)
            self.assertEqual(rows.option_count, PAGE_SIZE + 1)
            rows.highlighted = PAGE_SIZE - 1
            await pilot.press("pagedown", "enter")
            self.assertEqual(rows.option_count, 2)
            await pilot.press("up", "enter")
            self.assertEqual(rows.option_count, PAGE_SIZE + 1)
            rows.highlighted = PAGE_SIZE - 1
            await pilot.press("down", "enter", "enter")

        self.assertEqual(_open_and_drive(dialog, keys), str(PAGE_SIZE))

    def test_filter_resets_the_page_and_prefers_literal_matches_to_fuzzy_ones(self):
        options = [SelectOption(str(n), "Canada flyover") for n in range(PAGE_SIZE)] + [
            SelectOption("older", "CAFE")
        ]
        dialog = EngagementDialog("History", options)

        async def keys(pilot):
            await pilot.press("c")
            rows = dialog.query_one(OptionList)
            rows.highlighted = PAGE_SIZE
            await pilot.pause()
            await pilot.click(rows, offset=(3, rows.content_region.height - 1))
            self.assertEqual(rows.option_count, 2)
            await pilot.press(*"afe")
            self.assertEqual(dialog.query_one(Input).value, "cafe")
            self.assertEqual(rows.option_count, PAGE_SIZE + 1)
            await pilot.press("enter")

        self.assertEqual(_open_and_drive(dialog, keys), "older")


class ConfirmDialogTest(unittest.TestCase):
    def test_y_confirms_and_n_declines(self):
        async def yes(pilot):
            await pilot.press("y")

        async def no(pilot):
            await pilot.press("n")

        self.assertTrue(_open_and_drive(ConfirmDialog("Sure?"), yes))
        self.assertFalse(_open_and_drive(ConfirmDialog("Sure?"), no))

    def test_escape_declines_with_false(self):
        async def keys(pilot):
            await pilot.press("escape")

        self.assertIs(_open_and_drive(ConfirmDialog("Sure?"), keys), False)

    def test_danger_starts_on_cancel(self):
        async def keys(pilot):
            await pilot.press("enter")

        self.assertFalse(_open_and_drive(ConfirmDialog("Yolo?", danger=True), keys))
        self.assertTrue(_open_and_drive(ConfirmDialog("Ok?"), keys))


class TextPromptDialogTest(unittest.TestCase):
    def test_enter_returns_the_text(self):
        async def keys(pilot):
            await pilot.press(*"10.0.0.5", "enter")

        self.assertEqual(_open_and_drive(TextPromptDialog("Target"), keys), "10.0.0.5")

    def test_masked_variant_hides_the_value(self):
        async def keys(pilot):
            field = pilot.app.screen.query_one(Input)
            self.assertTrue(field.password)
            await pilot.press(*"s3cret", "enter")

        dialog = TextPromptDialog("API key", password=True)
        self.assertEqual(_open_and_drive(dialog, keys), "s3cret")

    def test_escape_returns_none(self):
        async def keys(pilot):
            await pilot.press(*"x", "escape")

        self.assertIsNone(_open_and_drive(TextPromptDialog("Target"), keys))


class DialogStackTest(unittest.TestCase):
    def test_replace_and_clear_resolve_every_waiter(self):
        async def scenario():
            app = KerkovTui(StatusState(), show_launch_notice=False)
            async with app.run_test(size=(120, 40)) as pilot:
                first = asyncio.create_task(app.dialogs.open(TextPromptDialog("one")))
                await pilot.pause()
                second = asyncio.create_task(app.dialogs.replace(ConfirmDialog("two")))
                await pilot.pause()
                self.assertIsNone(await asyncio.wait_for(first, 5))
                self.assertEqual(app.dialogs.depth, 1)
                await app.dialogs.clear()
                self.assertFalse(await asyncio.wait_for(second, 5))
                self.assertEqual(app.dialogs.depth, 0)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
