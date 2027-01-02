"""The dialog stack and its select, confirm and text prompts."""

import asyncio
import unittest
from typing import Any, Callable, Coroutine

from textual.containers import VerticalScroll
from textual.widgets import Input, OptionList, Static

from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import (
    ConfirmDialog,
    Dialog,
    SelectDialog,
    SelectOption,
    TextPromptDialog,
)
from kerkov.tui.dialogs.engagements import PAGE_SIZE, EngagementDialog
from kerkov.tui.dialogs.help import HelpDialog
from kerkov.tui.dialogs.info import InfoDialog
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
    def test_benchmark_menu_expands_during_search_and_resets_when_cleared(self):
        dialog = SelectDialog(
            "Benchmark",
            [
                SelectOption("cis", "CIS"),
                SelectOption("stig", "STIG"),
                SelectOption("pci", "PCI DSS"),
                SelectOption("other", "Other profiles"),
                SelectOption("rhel10", "CIS Level 1 Server · RHEL 10"),
            ],
            match_words=True,
            initial_count=4,
        )

        async def keys(pilot):
            rows = dialog.query_one(OptionList)
            search = dialog.query_one(Input)
            self.assertEqual(rows.option_count, 4)
            search.value = "cis rhel 10"
            await pilot.pause()
            self.assertEqual(rows.option_count, 1)
            search.value = ""
            await pilot.pause()
            self.assertEqual(rows.option_count, 4)
            await pilot.press("down", "down", "enter")

        self.assertEqual(_open_and_drive(dialog, keys), "pci")

    def test_compliance_filter_matches_all_words_in_any_order(self):
        dialog = SelectDialog(
            "Baseline",
            [
                SelectOption("nine", "CIS Level 1 Server · RHEL 9"),
                SelectOption("ten", "CIS Level 1 Server · RHEL 10"),
                SelectOption("level2", "CIS Level 2 Server · RHEL 10 · SSG 0.1.83"),
                SelectOption("stig", "DISA STIG · RHEL 10"),
            ],
            match_words=True,
        )

        async def keys(pilot):
            search = dialog.query_one(Input)
            search.value = "rhel 10 missing"
            await pilot.pause()
            await pilot.press("enter")
            self.assertIs(pilot.app.screen, dialog)
            hint = dialog.query_one(".dialog-hint", Static)
            self.assertIn("No matches", str(hint.content))
            search.value = " rhel  10 CIS "
            await pilot.pause()
            self.assertEqual(dialog.query_one(OptionList).option_count, 2)
            search.value = " rhel 10 CIS level  1 "
            await pilot.pause()
            self.assertEqual(dialog.query_one(OptionList).option_count, 1)
            self.assertIn("1/4", str(hint.content))
            await pilot.press("enter")

        self.assertEqual(_open_and_drive(dialog, keys), "ten")

    def test_last_choice_stays_in_view_when_the_terminal_shrinks(self) -> None:
        options = [SelectOption(str(i), f"Choice {i}") for i in range(25)]
        dialog = SelectDialog("Choose", options)

        async def keys(pilot: Any) -> None:
            await pilot.press("pagedown", "pagedown", "pagedown")
            rows = dialog.query_one(OptionList)
            for size in ((80, 24), (40, 12)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                frame = dialog.query_one(".dialog-frame").content_region
                self.assertIn(rows.region, frame)
                self.assertGreater(rows.size.height, 0)
                self.assertIn(dialog.query_one(".dialog-hint").region, frame)
                self.assertEqual(rows.highlighted, len(options) - 1)
                self.assertEqual(rows.scroll_y, rows.max_scroll_y)
            await pilot.press("enter")

        self.assertEqual(_open_and_drive(dialog, keys), "24")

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
            page_height = rows.size.height
            rows.highlighted = PAGE_SIZE - 1
            await pilot.press("pagedown", "enter")
            await pilot.pause()
            self.assertEqual(rows.option_count, 2)
            self.assertEqual(rows.size.height, page_height)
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


class ScrollableDialogTest(unittest.TestCase):
    def test_help_keeps_titles_shortcuts_and_ids_on_resize(self) -> None:
        async def scenario() -> None:
            app = KerkovTui(
                StatusState(),
                show_launch_notice=False,
                key_overrides='{"help.show":"f2, f9", "leader":"ctrl+g"}',
            )
            async with app.run_test(size=(40, 9)) as pilot:
                await pilot.press("f2")
                dialog = app.screen
                body = dialog.query_one(VerticalScroll)
                content = body.query_one(Static)
                frame = dialog.query_one(".dialog-frame")
                for width, height in ((40, 9), (120, 40), (60, 20), (32, 8), (120, 40)):
                    if (width, height) != app.size:
                        await pilot.resize_terminal(width, height)
                    await pilot.pause()
                    lines = [
                        content.render_line(y).text for y in range(content.size.height)
                    ]
                    text = " ".join(" ".join(lines).split())
                    self.assertGreater(body.size.height, 0)
                    self.assertIn(body.region, frame.content_region)
                    self.assertIn(
                        dialog.query_one(".dialog-hint").region, frame.content_region
                    )
                    self.assertEqual(body.max_scroll_x, 0)
                    self.assertIn("Agents and processes", text, width)
                    self.assertIn("f2, f9", text, width)
                    self.assertIn("ctrl+g h", text, width)
                    for command in app.commands:
                        self.assertIn(command.id, text, width)
                    if width == 120:
                        self.assertIn("Command Key Leader Id", text)
                    else:
                        for command in app.commands:
                            self.assertIn(command.title, text, width)
                await pilot.press("escape")

        asyncio.run(scenario())

    def test_help_and_command_output_scroll_inside_the_frame(self) -> None:
        async def check_body(pilot: Any) -> None:
            await pilot.pause()
            dialog = pilot.app.screen
            frame = dialog.query_one(".dialog-frame").content_region
            body = dialog.query_one(VerticalScroll)
            self.assertIn(body.region, frame)
            self.assertIn(dialog.query_one(".dialog-hint").region, frame)
            self.assertGreater(body.max_scroll_y, 0)
            body.scroll_end(animate=False)
            await pilot.pause()
            self.assertEqual(body.scroll_y, body.max_scroll_y)
            await pilot.press("escape")

        async def scenario() -> None:
            app = KerkovTui(StatusState(), show_launch_notice=False)
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("f1")
                self.assertIsInstance(app.screen, HelpDialog)
                await check_body(pilot)
                await app.push_screen(
                    InfoDialog("Usage", [f"Row {i}" for i in range(50)])
                )
                await check_body(pilot)

        asyncio.run(scenario())


class ConfirmDialogTest(unittest.TestCase):
    def test_short_screen_keeps_cancel_visible_and_focused(self) -> None:
        dialog = ConfirmDialog(
            "Change preferences?",
            "Review each change before continuing. " * 12,
            confirm_label="Apply change",
            danger=True,
        )

        async def keys(pilot: Any) -> None:
            for size in ((80, 24), (40, 12), (32, 8), (24, 10), (80, 24)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                frame = dialog.query_one(".dialog-frame").content_region
                for selector in ("#confirm", "#cancel", ".dialog-hint"):
                    self.assertIn(dialog.query_one(selector).region, frame, size)
                self.assertIs(pilot.app.focused, dialog.query_one("#cancel"))
            await pilot.resize_terminal(40, 12)
            await pilot.press("pagedown")
            body = dialog.query_one(VerticalScroll)
            self.assertGreater(body.scroll_y, 0)
            await pilot.press("pageup")
            self.assertEqual(body.scroll_y, 0)
            await pilot.press("left")
            self.assertIs(pilot.app.focused, dialog.query_one("#confirm"))
            await pilot.press("right", "enter")

        self.assertIs(_open_and_drive(dialog, keys), False)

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
    def test_masked_field_and_cancel_hint_stay_visible_on_resize(self) -> None:
        dialog = TextPromptDialog(
            "Private input", "Read this first. " * 30, password=True
        )

        async def keys(pilot: Any) -> None:
            field = dialog.query_one(Input)
            await pilot.press(*"sample")
            for size in ((40, 12), (32, 8), (24, 10), (80, 24)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                frame = dialog.query_one(".dialog-frame").content_region
                self.assertIn(field.region, frame, size)
                self.assertIn(dialog.query_one(".dialog-hint").region, frame, size)
                self.assertIs(pilot.app.focused, field)
                self.assertTrue(field.password)
                self.assertEqual(field.value, "sample")
            await pilot.resize_terminal(40, 12)
            await pilot.press("pagedown")
            self.assertGreater(dialog.query_one(VerticalScroll).scroll_y, 0)
            await pilot.press("escape")

        self.assertIsNone(_open_and_drive(dialog, keys))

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
    def test_replace_and_clear_resolve_every_waiter(self) -> None:
        async def scenario() -> None:
            app = KerkovTui(StatusState(), show_launch_notice=False)
            async with app.run_test(size=(120, 40)) as pilot:

                async def wait_for_dialog(dialog: Dialog[Any]) -> None:
                    async with asyncio.timeout(5):
                        while app.dialogs.top is not dialog or not dialog.is_mounted:
                            await pilot.pause()

                prompt = TextPromptDialog("one")
                first = asyncio.create_task(app.dialogs.open(prompt))
                await wait_for_dialog(prompt)
                replacement = ConfirmDialog("two")
                second = asyncio.create_task(app.dialogs.replace(replacement))
                self.assertIsNone(await asyncio.wait_for(first, 5))
                await wait_for_dialog(replacement)
                self.assertEqual(app.dialogs.depth, 1)
                await app.dialogs.clear()
                self.assertFalse(await asyncio.wait_for(second, 5))
                self.assertEqual(app.dialogs.depth, 0)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
