"""Short terminals keep dialog content visible and scrollable."""

import asyncio

from textual.app import App
from textual.containers import VerticalScroll
from textual.widgets import OptionList

from kerkov.tui.dialogs.info import InfoDialog
from kerkov.tui.dialogs.select import SelectDialog, SelectOption


def test_output_scrolls_to_the_last_row_on_a_short_screen() -> None:
    async def scenario() -> None:
        app = App()
        async with app.run_test(size=(32, 8)) as pilot:
            dialog = InfoDialog("Usage", [f"Row {i}" for i in range(50)])
            await app.push_screen(dialog)
            await pilot.pause()
            frame = dialog.query_one(".dialog-frame").content_region
            body = dialog.query_one(VerticalScroll)
            assert body.region in frame
            assert dialog.query_one(".dialog-hint").region in frame
            assert body.size.height > 0
            assert body.max_scroll_y > 0
            body.scroll_end(animate=False)
            await pilot.pause()
            assert body.scroll_y == body.max_scroll_y

    asyncio.run(scenario())


def test_highlighted_choice_stays_visible_after_shrinking() -> None:
    async def scenario() -> None:
        app = App()
        async with app.run_test(size=(80, 24)) as pilot:
            options = [SelectOption(str(i), f"Choice {i}") for i in range(25)]
            dialog = SelectDialog("Pick", options)
            await app.push_screen(dialog)
            await pilot.press("pagedown", "pagedown", "pagedown")
            await pilot.resize_terminal(32, 8)
            await pilot.pause()
            frame = dialog.query_one(".dialog-frame").content_region
            rows = dialog.query_one(OptionList)
            assert rows.region in frame
            assert dialog.query_one(".dialog-hint").region in frame
            assert rows.size.height > 0
            assert rows.highlighted == len(options) - 1
            assert rows.scroll_y == rows.max_scroll_y > 0

    asyncio.run(scenario())
