"""Tests for the pyte-backed terminal screen renderer."""

import unittest
from unittest.mock import patch

from kerkov.core.process.screen_renderer import TerminalScreen

CLEAR_SEQUENCES = {
    "clear with scrollback": "\x1b[H\x1b[2J\x1b[3J",
    "clear": "\x1b[H\x1b[2J",
    "erase from home": "\x1b[H\x1b[J",
    "erase from the last cell": "\x1b[5;80H\x1b[1J\x1b[H",
    "terminal reset": "\x1bc",
}


class TerminalScreenTest(unittest.TestCase):
    def test_plain_lines_render(self):
        screen = TerminalScreen()
        screen.feed("hello\r\nworld\r\n")
        self.assertEqual(screen.render_full(), "hello\nworld")

    def test_in_place_redraw_collapses_to_final_state(self):
        """A prompt repainted in place must not produce duplicated fragments."""
        screen = TerminalScreen()
        # Simulate PyREPL-style per-keystroke repaint: carriage-return to col 0,
        # clear line, redraw the prompt with the line-so-far each time.
        for partial in ("i", "im", "imp", "import"):
            screen.feed(f"\r\x1b[K>>> {partial}")
        rendered = screen.render_full()
        self.assertEqual(rendered, ">>> import")
        self.assertNotIn(">>> i>>> im", rendered)

    def test_render_new_returns_only_new_content(self):
        screen = TerminalScreen()
        screen.feed("first\r\n")
        self.assertEqual(screen.render_new(), "first")
        # No further output -> nothing new.
        self.assertEqual(screen.render_new(), "")
        screen.feed("second\r\n")
        self.assertEqual(screen.render_new(), "second")

    def test_render_new_no_duplication_across_scroll(self):
        screen = TerminalScreen(cols=80, rows=5, history=100)
        screen.feed("".join(f"line{i}\r\n" for i in range(3)))
        first = screen.render_new()
        self.assertEqual(first.splitlines(), ["line0", "line1", "line2"])
        # Push enough lines to scroll the early ones into scrollback history.
        screen.feed("".join(f"line{i}\r\n" for i in range(3, 12)))
        new = screen.render_new()
        new_lines = new.splitlines()
        # Every produced line appears exactly once across the two polls.
        self.assertEqual(new_lines, [f"line{i}" for i in range(3, 12)])
        self.assertNotIn("line2", new_lines)

    def test_zero_history_keeps_the_live_screen_and_counts_only_unseen_lines(self):
        screen = TerminalScreen(cols=80, rows=2, history=0)
        screen.feed("a\r\nb")
        self.assertEqual(screen.render_new(), "a\nb")
        screen.feed("\r\nc\r\nd\r\ne")
        self.assertEqual(screen.render_full(), "d\ne")
        self.assertEqual(
            screen.render_new(), "[1 earlier lines exceeded the scrollback]\nd\ne"
        )
        self.assertEqual(screen.render_new(), "")

    def test_render_new_keeps_every_line_once_the_scrollback_is_full(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.feed("".join(f"old{i}\r\n" for i in range(40)))
        screen.render_new()
        for start in (0, 12):
            screen.feed("".join(f"new{i}\r\n" for i in range(start, start + 12)))
            self.assertEqual(
                screen.render_new().splitlines(),
                [f"new{i}" for i in range(start, start + 12)],
            )

    def test_render_new_keeps_output_after_the_scrollback_is_cleared(self):
        """`clear` on Linux erases the scrollback as well as the screen."""
        screen = TerminalScreen(cols=80, rows=5, history=100)
        screen.feed("".join(f"old{i}\r\n" for i in range(40)))
        screen.render_new()
        screen.feed("\x1b[H\x1b[2J\x1b[3J")
        screen.feed("".join(f"new{i}\r\n" for i in range(12)))
        self.assertEqual(
            screen.render_new().splitlines(), [f"new{i}" for i in range(12)]
        )

    def test_render_new_reports_lines_the_scrollback_could_not_hold(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.render_new()
        screen.feed("same\r\n" * 40)
        note, *lines = screen.render_new().splitlines()
        # 36 lines scrolled off the 5-row screen into 20 lines of history.
        self.assertIn("16 earlier lines", note)
        self.assertEqual(lines, ["same"] * 24)
        screen.feed("next\r\n")
        self.assertEqual(screen.render_new(), "next")

    def test_render_new_does_not_report_dropped_lines_it_already_returned(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.feed("".join(f"seen{i}\r\n" for i in range(4)))
        screen.render_new()
        # 22 lines scroll off, so the 2 dropped ones are from the last poll.
        screen.feed("".join(f"new{i}\r\n" for i in range(22)))
        self.assertEqual(
            screen.render_new().splitlines(), [f"new{i}" for i in range(22)]
        )

    def test_render_new_reports_a_dropped_line_that_changed_after_it_was_returned(self):
        numbered = [f"n{i}" for i in range(24)]
        lost = "[1 earlier lines exceeded the scrollback]"
        for name, update, expected in (
            ("overwritten", "\rfinished", [lost, *numbered]),
            ("extended", " done", [lost, *numbered]),
            ("redrawn unchanged", "\rworking", numbered),
            ("untouched", "", numbered),
        ):
            with self.subTest(name):
                screen = TerminalScreen(cols=80, rows=5, history=20)
                screen.feed("working")
                screen.render_new()
                screen.feed(f"{update}\r\n")
                screen.feed("".join(f"{line}\r\n" for line in numbered))
                self.assertEqual(screen.render_new().splitlines(), expected)

    def test_render_new_counts_only_the_dropped_lines_that_changed(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.feed("one\r\ntwo\r\nthree")
        screen.render_new()
        screen.feed("\x1b[1A\rTWO\x1b[1B\r\n")
        screen.feed("".join(f"n{i}\r\n" for i in range(24)))
        self.assertEqual(
            screen.render_new().splitlines(),
            ["[1 earlier lines exceeded the scrollback]"]
            + [f"n{i}" for i in range(24)],
        )

    def test_render_new_counts_missed_lines_when_part_of_the_screen_scrolls(self):
        lost = "[1 earlier lines exceeded the scrollback]"
        for name, second, update, expected in (
            ("untouched", "one", "", []),
            ("overwritten to match the header", "one", "\x1b[2;1Hheader", [lost]),
            ("already matching the header", "header", "", []),
        ):
            with self.subTest(name):
                screen = TerminalScreen(cols=10, rows=3, history=2)
                screen.feed(f"header\r\n{second}\r\ntwo")
                screen.render_new()
                screen.feed(f"{update}\x1b[2;3r\x1b[3;1H\r\na\r\nb\r\nc")
                self.assertEqual(
                    screen.render_new().splitlines(),
                    [*expected, "a", "header", "b", "c"],
                )
                self.assertEqual(screen.render_new(), "")

    def test_render_new_keeps_a_repeated_line_when_part_of_the_screen_scrolls(self):
        screen = TerminalScreen(cols=10, rows=3, history=2)
        screen.feed("header\r\nsame\r\nsame")
        screen.render_new()
        screen.feed("\x1b[2;3r\x1b[3;1H\r\nsame\r\nb\r\nc")
        self.assertEqual(screen.render_new().splitlines(), ["same", "header", "b", "c"])

    def test_render_new_reports_lines_dropped_after_the_screen_is_cleared(self):
        for name, clear in CLEAR_SEQUENCES.items():
            with self.subTest(name):
                screen = TerminalScreen(cols=80, rows=5, history=20)
                screen.feed("".join(f"old{i}\r\n" for i in range(4)))
                screen.render_new()
                screen.feed(clear)
                screen.feed("".join(f"new{i}\r\n" for i in range(26)))
                note, *lines = screen.render_new().splitlines()
                self.assertIn("[2 earlier lines", note)
                self.assertEqual(lines, [f"new{i}" for i in range(2, 26)])
                self.assertEqual(screen.render_new(), "")

    def test_a_failed_render_keeps_its_output_for_the_next_poll(self):
        lost = "[2 earlier lines exceeded the scrollback]"
        for name, count, expected in (
            ("held", 5, ["n0", "n1", "n2", "n3", "n4"]),
            ("overflowed", 7, [lost, "n2", "n3", "n4", "n5", "n6"]),
        ):
            with self.subTest(name):
                screen = TerminalScreen(cols=8, rows=2, history=4)
                screen.feed("seen\r\n")
                screen.render_new()
                screen.feed("".join(f"n{i}\r\n" for i in range(count)))
                with patch.object(screen, "_screen_lines", side_effect=IndexError):
                    with self.assertRaises(IndexError):
                        screen.render_new()
                self.assertEqual(screen.render_new().splitlines(), expected)
                self.assertEqual(screen.render_new(), "")

    def test_render_new_returns_output_repeated_after_a_clear(self):
        for name, clear in CLEAR_SEQUENCES.items():
            with self.subTest(name):
                screen = TerminalScreen(cols=80, rows=5, history=20)
                screen.feed("heading\r\nfirst\r\n")
                screen.render_new()
                screen.feed(f"{clear}heading\r\nsecond\r\n")
                self.assertEqual(screen.render_new(), "heading\nsecond")
                self.assertEqual(screen.render_new(), "")

    def test_a_clear_does_not_repeat_returned_lines_that_had_scrolled_off(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.feed("".join(f"seen{i}\r\n" for i in range(4)))
        screen.render_new()
        screen.feed("".join(f"new{i}\r\n" for i in range(8)))
        screen.feed("\x1b[H\x1b[2Jlast\r\n")
        # The clear erased new4 to new7, which were still on the screen.
        self.assertEqual(
            screen.render_new().splitlines(), ["new0", "new1", "new2", "new3", "last"]
        )

    def test_erasing_below_a_prompt_is_not_a_clear(self):
        screen = TerminalScreen(cols=80, rows=5, history=20)
        screen.feed("shown\r\n$ ")
        screen.render_new()
        screen.feed("\r\x1b[J$ id\r\n")
        self.assertEqual(screen.render_new(), "$ id")

    def test_erasing_above_the_last_cell_is_not_a_clear(self):
        for name, cursor in (("last column", "\x1b[4;80H"), ("last row", "\x1b[5;79H")):
            with self.subTest(name):
                screen = TerminalScreen(cols=80, rows=5, history=20)
                screen.feed("shown\r\nold\r\n")
                screen.render_new()
                screen.feed(f"{cursor}\x1b[1J\x1b[Hshown\r\nnew")
                self.assertEqual(screen.render_new(), "new")

    def test_render_full_includes_scrollback_and_screen(self):
        screen = TerminalScreen(cols=80, rows=4, history=100)
        screen.feed("".join(f"row{i}\r\n" for i in range(10)))
        full = screen.render_full().splitlines()
        self.assertEqual(full, [f"row{i}" for i in range(10)])

    def test_cursor_follows_text_at_a_prompt_but_not_below_an_echo(self):
        cases = {
            "": False,
            "$ ": True,
            "$ sleep 4\r\n": False,
            "$ id\r\nuid=0\r\n$ ": True,
            "Name: ": True,
            "$ clear\x1b[H\x1b[2J": False,
            "x" * 80: True,
        }
        for output, expected in cases.items():
            with self.subTest(output=output):
                screen = TerminalScreen(cols=80, rows=5)
                screen.feed(output)
                self.assertIs(screen.cursor_follows_text(), expected)

    def test_empty_feed_is_noop(self):
        screen = TerminalScreen()
        screen.feed("")
        self.assertEqual(screen.render_full(), "")
        self.assertEqual(screen.render_new(), "")


if __name__ == "__main__":
    unittest.main()
