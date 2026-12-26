"""Reply Markdown: line breaks kept, and long streams split across widgets."""

import asyncio
import time
import unittest
from unittest.mock import MagicMock, patch

from kerkov.tui.app import KerkovTui
from kerkov.tui.runtime.store import AssistantRow
from kerkov.tui.status import StatusState
from kerkov.tui.widgets.rows import STREAM_BACKOFF, AssistantMessageRow
from kerkov.tui.widgets.rows.markdown import markdown_parser, stream_split


def _inline_types(markdown: str) -> list[str]:
    tokens = markdown_parser().parse(markdown)
    return [child.type for token in tokens for child in token.children or ()]


def _lines(count: int, start: int = 1) -> str:
    return "".join(f"line {n}\n" for n in range(start, start + count))


class ParserTest(unittest.TestCase):
    def test_single_newlines_stay_line_breaks(self):
        types = _inline_types("22/tcp open ssh\n80/tcp open http")
        self.assertIn("hardbreak", types)
        self.assertNotIn("softbreak", types)

    def test_paragraphs_and_fences_parse_as_before(self):
        tokens = markdown_parser().parse("one\n\n```\na\nb\n```\n")
        kinds = [token.type for token in tokens if token.level == 0]
        self.assertIn("fence", kinds)
        self.assertEqual(kinds.count("paragraph_open"), 1)


class StreamSplitTest(unittest.TestCase):
    def test_short_text_is_never_split(self):
        self.assertIsNone(stream_split(_lines(5) + "\nmore", 0, min_lines=10))

    def test_a_blank_line_past_the_minimum_is_a_clean_cut(self):
        text = _lines(10) + "\nnext paragraph"
        cut = stream_split(text, 0, min_lines=10)
        self.assertEqual(cut, (len(_lines(10)) + 1, True))

    def test_no_cut_inside_a_fence(self):
        text = "```\n" + _lines(10) + "\n" + _lines(3) + "```\n"
        self.assertIsNone(stream_split(text + "after", 0, min_lines=10))

    def test_only_a_matching_closer_allows_the_next_split(self):
        for opener, example in (
            ("````", "```"),
            ("~~~~", "~~~"),
            ("```", "~~~"),
            ("~~~", "```"),
            ("```", "```text"),
            ("~~~", "    ~~~"),
        ):
            with self.subTest(opener=opener, example=example):
                prefix = f"  {opener}markdown\n" + _lines(10)
                block = prefix + f"{example}\n\n# still code\n"
                self.assertIsNone(stream_split(block, len(prefix), min_lines=10))
                closed = block + f"   {opener}{opener[0]} \t\n\n"
                self.assertEqual(
                    stream_split(closed + "after", len(prefix), min_lines=10),
                    (len(closed), True),
                )

    def test_a_long_fenced_example_also_blocks_a_forced_split(self):
        text = "````\n" + _lines(18) + "```\nmore code"
        self.assertIsNone(stream_split(text, 0, min_lines=10))

    def test_non_fence_lines_do_not_prevent_splitting(self):
        for ordinary in ("    ~~~", "```a`b"):
            text = f"{ordinary}\n" + _lines(10) + "\n"
            self.assertEqual(
                stream_split(text + "after", 0, min_lines=10), (len(text), True)
            )

    def test_no_cut_before_a_table_row_or_indented_text(self):
        for following in ("| a | b |", "   continued"):
            text = _lines(10) + "\n" + following
            self.assertIsNone(stream_split(text, 0, min_lines=10), following)

    def test_without_a_blank_line_it_cuts_at_twice_the_minimum(self):
        text = _lines(20) + "line 21"
        self.assertEqual(stream_split(text, 0, min_lines=10), (len(_lines(20)), False))

    def test_text_already_on_screen_is_not_cut(self):
        text = _lines(10) + "\nnext paragraph"
        self.assertIsNone(stream_split(text, len(text) - 3, min_lines=10))


def _stream(text: str, chunk: int = 12) -> tuple[list[int], list[str], int]:
    """Stream `text` into a reply row; widget counts seen, final sources."""

    async def scenario() -> tuple[list[int], list[str], int]:
        app = KerkovTui(
            StatusState(), save_setting=MagicMock(), show_launch_notice=False
        )
        async with app.run_test(size=(120, 40)) as pilot:
            app.show_view("session")
            store = app.store
            store.start_turn()
            row = store.begin_stream()
            await pilot.pause()
            widget = app.session_view.transcript.widget_for_row(row.id)
            assert isinstance(widget, AssistantMessageRow)
            counts = []
            for start in range(0, len(text), chunk):
                store.stream_delta(text[start : start + chunk])
                await asyncio.sleep(0)
                counts.append(len(widget.markdown_widgets))
            for _ in range(100):
                await pilot.pause(0.05)
                counts.append(len(widget.markdown_widgets))
                if widget._shown == text:
                    break
            store.end_stream()
            store.assistant_message(text)
            await widget.wait_idle()
            await pilot.pause()
            sources = [md.source for md in widget.markdown_widgets]
            return counts, sources, len(widget.markdown_widgets)

    return asyncio.run(scenario())


class StreamingTest(unittest.TestCase):
    def test_code_sample_stays_in_one_widget_while_streaming(self):
        text = "````markdown\n" + _lines(41) + "```\n\n# still code\n````\n"
        counts, sources, _ = _stream(text, chunk=len(text))
        self.assertEqual(max(counts), 1)
        self.assertEqual(sources, [text])

    def test_paragraphs_stream_into_several_widgets_that_add_up(self):
        text = "".join(f"Paragraph {n}.\nSecond line.\n\n" for n in range(40))
        counts, sources, _ = _stream(text)
        self.assertGreater(max(counts), 1)
        self.assertEqual("".join(sources), text)

    def test_a_long_list_is_rejoined_into_one_widget_at_the_end(self):
        text = "".join(f"{n}. item {n}\n" for n in range(1, 121))
        counts, sources, final_count = _stream(text, chunk=40)
        self.assertGreater(max(counts), 1)
        self.assertEqual(final_count, 1)
        self.assertEqual(sources, [text])


class StreamPacingTest(unittest.TestCase):
    def test_the_pause_between_appends_covers_layout_and_paint(self):
        drawing = 0.1
        appended: list[float] = []

        class SlowToDrawRow(AssistantMessageRow):
            async def _append(self, batch: str) -> None:
                appended.append(time.monotonic())
                await super()._append(batch)

            async def wait_for_refresh(self) -> bool:
                await asyncio.sleep(drawing)
                return True

        async def scenario() -> None:
            app = KerkovTui(
                StatusState(), save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(120, 40)) as pilot:
                app.show_view("session")
                row = SlowToDrawRow(AssistantRow(id=1, text="", streaming=True))
                await app.session_view.transcript.mount(row)
                row.append_delta("one ")
                while not appended:
                    await pilot.pause(0.01)
                row.append_delta("two")
                row.end_stream()
                await row.wait_idle()

        asyncio.run(scenario())
        first, second = appended
        # The draw itself, then a pause of STREAM_BACKOFF times its cost.
        self.assertGreater(second - first, drawing * (1 + STREAM_BACKOFF) * 0.9)

    def test_a_row_removed_while_it_streams_still_finishes(self):
        async def scenario() -> None:
            app = KerkovTui(
                StatusState(), save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(120, 40)) as pilot:
                app.show_view("session")
                stream = app.store.begin_stream()
                await pilot.pause()
                row = app.session_view.transcript.widget_for_row(stream.id)
                assert isinstance(row, AssistantMessageRow)
                row.append_delta("one ")
                await asyncio.sleep(0)
                app.store.clear()
                row.append_delta("two")
                row.end_stream()
                await asyncio.wait_for(row.wait_idle(), 10)

        asyncio.run(scenario())

    def test_a_reply_cleared_before_its_final_render_still_finishes(self):
        async def scenario() -> tuple[bool, bool]:
            app = KerkovTui(
                StatusState(), save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(120, 40)) as pilot:
                app.show_view("session")
                stream = app.store.begin_stream()
                await pilot.pause()
                row = app.session_view.transcript.widget_for_row(stream.id)
                assert isinstance(row, AssistantMessageRow)
                drawing = asyncio.Event()
                cleared = asyncio.Event()

                async def draw() -> None:
                    drawing.set()
                    await cleared.wait()

                with patch.object(row, "_wait_until_drawn", draw):
                    app.store.stream_delta("one")
                    app.store.end_stream()
                    app.store.assistant_message("one, completed")
                    await asyncio.wait_for(drawing.wait(), 10)
                    final_pending = row._pending_final is not None
                    app.store.clear()
                    while row.markdown_widgets:
                        await pilot.pause(0.01)
                    cleared.set()
                    await asyncio.wait_for(row.wait_idle(), 10)
                return final_pending, row.is_attached

        final_pending, attached = asyncio.run(scenario())
        self.assertTrue(final_pending)
        self.assertFalse(attached)
