"""Reply Markdown: line breaks kept, and long streams split across widgets."""

import asyncio
import unittest
from unittest.mock import MagicMock

from kerkov.tui.app import KerkovTui
from kerkov.tui.status import StatusState
from kerkov.tui.widgets.rows import AssistantMessageRow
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
