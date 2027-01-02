"""Which rows fold into groups, and the groups in a mounted transcript."""

import asyncio
import unittest
from unittest.mock import patch

from rich.text import Text
from textual.pilot import Pilot
from textual.widget import Widget

from kerkov.core.conversation_engine import format_tool_result
from kerkov.models.basic_models import Message
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.runtime.grouping import KEEP_OPEN_CALLS, block_label, plan_blocks
from kerkov.tui.runtime.history import rows_from_history
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    Row,
    ToolRow,
    ToolState,
    TranscriptStore,
)
from kerkov.tui.widgets.tools.group import ToolGroup, ToolGroupHeader
from kerkov.tui.widgets.transcript import LOAD_BATCH, REBUILD_ROWS, Transcript
from tests.tui.transcript_test import _run, _settle_scroll, _TranscriptApp


def _tool(row_id: int, name: str = "exec", **fields) -> ToolRow:
    fields.setdefault("state", ToolState.SUCCEEDED)
    return ToolRow(row_id, name=name, **fields)


async def _wait_until_in_view(
    widget: Widget, transcript: Transcript, pilot: Pilot[None]
) -> None:
    """Wait out the frame that paints a group's rows before scrolling to them."""
    async with asyncio.timeout(30):
        while not (
            widget.region.height and transcript.region.contains_region(widget.region)
        ):
            await _settle_scroll(transcript, pilot)


def _shape(rows: list[Row], **options) -> list:
    """Groups as lists of row ids, and lone rows as bare ids."""
    return [
        [row.id for row in block.rows] if block.folded else block.rows[0].id
        for block in plan_blocks(rows, **options)
    ]


class PlanTest(unittest.TestCase):
    def test_narration_splits_and_a_blank_reply_does_not(self):
        rows = [
            _tool(1),
            AssistantRow(2, text=" \n"),
            _tool(3),
            AssistantRow(4, text="Port 80 is open."),
            _tool(5),
            AssistantRow(6),
        ]
        self.assertEqual(_shape(rows), [[1, 2, 3], 4, [5], 6])

    def test_an_interrupted_blank_reply_is_shown_so_it_splits(self):
        rows = [_tool(1), AssistantRow(2, partial=True), _tool(3)]
        self.assertEqual(_shape(rows), [[1], 2, [3]])

    def test_calls_that_never_fold_split_the_run_around_them(self):
        for state in ToolState:
            if state is ToolState.SUCCEEDED:
                continue
            with self.subTest(state=state):
                rows = [_tool(1), _tool(2, state=state), _tool(3)]
                self.assertEqual(_shape(rows), [[1], 2, [3]])
        for name in ("sast_scan", "compliance_scan", "ansible", "delegate"):
            with self.subTest(name=name):
                rows = [_tool(1), _tool(2, name), _tool(3)]
                self.assertEqual(_shape(rows), [[1], 2, [3]])

    def test_plain_notices_fold_between_calls_and_warnings_stay(self):
        def rows(level: str) -> list[Row]:
            notices = [NoticeRow(n, body="x", level=level) for n in (1, 3, 5)]
            return [notices[0], _tool(2), notices[1], _tool(4), notices[2]]

        self.assertEqual(_shape(rows("info")), [1, [2, 3, 4], 5])
        for level in ("warning", "error", "output"):
            with self.subTest(level=level):
                self.assertEqual(_shape(rows(level)), [1, [2], 3, [4], 5])
        _, group, _ = plan_blocks(rows("info"))
        self.assertEqual(block_label(group.rows), "Ran 2 commands · 1 notice")

    def test_a_live_turn_keeps_its_latest_calls_open(self):
        rows: list[Row] = [_tool(1), AssistantRow(2, text="Next.")]
        rows += [_tool(n) for n in range(3, 8)]
        rows.append(_tool(8, state=ToolState.RUNNING))
        self.assertEqual(KEEP_OPEN_CALLS, 3)
        self.assertEqual(_shape(rows, live=True), [[1], 2, [3, 4], 5, 6, 7, 8])
        self.assertEqual(_shape(rows), [[1], 2, [3, 4, 5, 6, 7], 8])
        # A call already folded does not spring open again.
        self.assertEqual(
            _shape(rows, live=True, folded={3, 4, 5}), [[1], 2, [3, 4, 5], 6, 7, 8]
        )

    def test_a_held_call_stays_open_and_splits_the_group(self):
        rows = [_tool(n) for n in range(1, 6)]
        self.assertEqual(_shape(rows, held={3}), [[1, 2], 3, [4, 5]])

    def test_label_leaves_out_a_time_that_resume_cannot_know(self):
        timed = _tool(1, started_at=1.0, finished_at=13.0)
        self.assertEqual(block_label([timed, timed]), "Ran 2 commands · 24s")
        self.assertEqual(block_label([timed, _tool(2)]), "Ran 2 commands")


class _Turn:
    def __init__(self, store: TranscriptStore) -> None:
        self.store = store
        self.sink = TuiOutputSink(store)

    def call(self, command: str = "id", output: str = "line\n" * 6, **metadata) -> int:
        self.sink.tool_start("exec", {"command": command})
        with self.sink.status("Running exec"):
            pass
        row = self.store.current_tool()
        assert row is not None
        self.sink.tool_succeeded(
            "exec", ToolResult(success=True, output=output, metadata=metadata)
        )
        return row.id

    def stream(self, *deltas: str) -> None:
        self.sink.begin_assistant_stream()
        for delta in deltas:
            self.sink.assistant_delta(delta)
        self.sink.end_assistant_stream()


def _groups(transcript: Transcript) -> list[ToolGroup]:
    return [child for child in transcript.children if isinstance(child, ToolGroup)]


def _labels(transcript: Transcript) -> list[str]:
    """Group labels without the time, which a test cannot fix."""
    return [
        str(group.header.render()).removeprefix("✓ ").rpartition(" · ")[0]
        for group in _groups(transcript)
    ]


class LiveFoldingTest(unittest.TestCase):
    def test_calls_fold_when_narration_arrives_and_when_the_turn_ends(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            for _ in range(2):
                turn.stream()
                turn.call()
            await pilot.pause()
            self.assertEqual(_groups(transcript), [])
            turn.stream("\n", "Port 80", " is open.")
            turn.sink.assistant_text("Port 80 is open.")
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 2 commands"])
            self.assertEqual(_groups(transcript)[0].region.height, 1)
            turn.call()
            await pilot.pause()
            self.assertEqual(len(_groups(transcript)), 1)
            turn.sink.end_turn()
            await pilot.pause()
            self.assertEqual(
                _labels(transcript),
                ["Ran 2 commands", "Ran 1 command"],
            )

        _run(_TranscriptApp(store), body)

    def test_a_long_silent_turn_folds_all_but_its_latest_calls(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            for _ in range(8):
                turn.stream()
                turn.call()
                await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 5 commands"])
            cards = [w for w in transcript.query(".tool-row") if w.region.height]
            self.assertEqual(len(cards), KEEP_OPEN_CALLS)

        _run(_TranscriptApp(store), body)

    def test_an_open_or_focused_call_folds_only_once_it_is_let_go(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            first, second, third = turn.call(), turn.call(), turn.call()
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 3 commands"])
            turn.sink.start_turn()
            store.add_assistant("Again.")
            first, second, third = turn.call(), turn.call(), turn.call()
            await pilot.pause()
            widget = transcript.widget_for_row(second)
            widget.focus()
            await pilot.press("enter")
            turn.sink.end_turn()
            await pilot.pause()
            self.assertEqual(
                _labels(transcript),
                ["Ran 3 commands", "Ran 1 command", "Ran 1 command"],
            )
            self.assertTrue(widget.is_attached and widget.has_focus)
            await pilot.press("enter")
            app.set_focus(None)
            store.add_assistant("Done.")
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 3 commands", "Ran 3 commands"])
            self.assertIs(
                transcript.group_for_row(first), transcript.group_for_row(third)
            )

        _run(_TranscriptApp(store), body)

    def test_a_merge_leaves_the_open_and_focused_calls_as_they_were(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            calls = [turn.call("1"), turn.call("2")]
            await pilot.pause()
            transcript.widget_for_row(calls[1]).focus()
            await pilot.pause()
            calls += [turn.call(str(n)) for n in range(3, 8)]
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 1 command", "Ran 2 commands"])
            for row_id in (calls[0], calls[2]):
                transcript.group_for_row(row_id).toggle()
                await pilot.pause()
                transcript.widget_for_row(row_id).focus()
                await pilot.press("enter")
            focused = transcript.widget_for_row(calls[2])
            turn.stream("Port 80 is open.")
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 7 commands"])
            # `o` and `c` act on the focused call's row.
            self.assertIs(app.focused, focused)
            self.assertIs(transcript.widget_for_row(calls[2]), focused)
            shown = [transcript.widget_for_row(row_id) for row_id in calls]
            self.assertEqual(
                [index for index, widget in enumerate(shown) if widget.expanded], [0, 2]
            )
            self.assertTrue(shown[0].has_class("expanded"))
            tops = [widget.virtual_region.y for widget in shown]
            self.assertEqual(tops, sorted(tops))

        _run(_TranscriptApp(store), body)

    def test_text_that_arrives_for_a_folded_blank_reply_splits_the_group(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.call()
            reply = store.add_assistant("")
            turn.call()
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 2 commands"])
            reply.text = "Found it."
            store.updated(reply)
            await pilot.pause()
            self.assertEqual(_labels(transcript), ["Ran 1 command", "Ran 1 command"])
            self.assertEqual(
                [type(child).__name__ for child in transcript.children],
                ["ToolGroup", "AssistantMessageRow", "ToolGroup"],
            )

        _run(_TranscriptApp(store), body)


class GroupKeysTest(unittest.TestCase):
    def test_enter_and_click_open_a_group_whose_rows_open_by_themselves(self):
        store = TranscriptStore()
        turn = _Turn(store)
        first = turn.call("one", output="\n".join(f"n{i}" for i in range(9)))
        store.add_notice("Compacted.", level="info")
        turn.stream()
        second = turn.call("two")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            (group,) = _groups(transcript)
            self.assertIsNone(transcript.widget_for_row(first))
            group.header.focus()
            await pilot.press("enter")
            rows = [transcript.widget_for_row(row_id) for row_id in (first, second)]
            for row in rows:
                await _wait_until_in_view(row, transcript, pilot)
            self.assertEqual(len(group.query("NoticeRowWidget")), 1)
            self.assertEqual(len(group.query("AssistantMessageRow")), 0)
            self.assertNotIn("n0", str(rows[0].query_one(".tool-body").render()))
            await pilot.click(rows[0])
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            self.assertTrue(group.expanded)
            self.assertIn("n0", str(rows[0].query_one(".tool-body").render()))
            await pilot.click(group.header)
            await _settle_scroll(transcript, pilot)
            self.assertFalse(group.expanded)
            self.assertEqual(group.region.height, 1)

        _run(_TranscriptApp(store), body)

    def test_a_waiting_message_stays_below_calls_as_they_fold(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            transcript.show_waiting(Text("and port 80"))
            waiting = transcript.children[-1]
            turn.sink.start_turn()
            for _ in range(5):
                turn.call()
            await pilot.pause()
            self.assertIs(transcript.children[-1], waiting)
            turn.sink.assistant_text("Done.")
            turn.sink.end_turn()
            await pilot.pause()
            (group,) = _groups(transcript)
            self.assertEqual(len(group.rows), 5)
            self.assertIs(transcript.children[0], group)
            self.assertIs(transcript.children[-1], waiting)

        _run(_TranscriptApp(store), body)

    def test_an_open_group_takes_in_the_calls_that_join_it(self):
        store = TranscriptStore()
        turn = _Turn(store)
        first = turn.call("one")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            (group,) = _groups(transcript)
            group.toggle()
            shown = transcript.widget_for_row(first)
            await _wait_until_in_view(shown, transcript, pilot)
            second = turn.call("two")
            await _settle_scroll(transcript, pilot)
            self.assertEqual(_groups(transcript), [group])
            self.assertIs(transcript.widget_for_row(first), shown)
            joined = transcript.widget_for_row(second)
            await _wait_until_in_view(joined, transcript, pilot)
            self.assertGreater(joined.region.y, shown.region.y)

        _run(_TranscriptApp(store), body)

    def test_the_header_stands_for_the_groups_latest_call(self):
        store = TranscriptStore()
        turn = _Turn(store)
        turn.call("one")
        latest = turn.call("two")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            header = app.query_one(ToolGroupHeader)
            self.assertEqual(header.row.id, latest)

        _run(_TranscriptApp(store), body)


class ScrollTest(unittest.TestCase):
    def test_opening_a_group_keeps_its_header_and_first_call_in_view(self):
        store = TranscriptStore()
        turn = _Turn(store)
        for n in range(20):
            store.add_user(f"earlier {n}")
        first, *_ = [turn.call(str(n), output="") for n in range(4)]
        for n in range(26):
            store.add_notice(f"answer {n}", level="warning")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            await _settle_scroll(transcript, pilot)
            self.assertTrue(transcript.is_following)
            (group,) = _groups(transcript)
            top = group.header.region.y
            self.assertGreaterEqual(top, 0)
            await pilot.click(group.header)
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(group.header.region.y, top)
            shown = transcript.widget_for_row(first)
            self.assertTrue(transcript.region.contains_region(shown.region))
            self.assertFalse(transcript.is_following)
            # Closing it brings the end back into view, which follows again.
            await pilot.click(group.header)
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            for n in range(5):
                store.add_notice(f"later {n}", level="warning")
            await _settle_scroll(transcript, pilot)
            self.assertTrue(transcript.is_following)

        _run(_TranscriptApp(store), body)

    def test_calls_that_join_above_the_one_being_read_do_not_move_it(self):
        for focused in (True, False):
            with self.subTest(focused=focused):
                store = TranscriptStore()
                turn = _Turn(store)

                async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
                    transcript = app.query_one(Transcript)
                    turn.sink.start_turn()
                    calls = [turn.call(str(n)) for n in range(1, 10)]
                    await pilot.pause()
                    transcript.widget_for_row(calls[8]).focus()
                    await pilot.pause()
                    calls += [turn.call(str(n)) for n in range(10, 15)]
                    await _settle_scroll(transcript, pilot)
                    transcript.group_for_row(calls[9]).toggle()
                    await _settle_scroll(transcript, pilot)
                    reading = transcript.widget_for_row(calls[9])
                    reading.focus()
                    await pilot.press("enter")
                    await _settle_scroll(transcript, pilot)
                    if not focused:
                        app.set_focus(None)
                    transcript.scroll_to(
                        y=transcript.scroll_y + reading.region.y - 4, animate=False
                    )
                    await _settle_scroll(transcript, pilot)
                    self.assertFalse(transcript.is_following)
                    self.assertEqual(reading.region.y, 4)
                    turn.stream("Port 80 is open.")
                    await _settle_scroll(transcript, pilot)
                    await _settle_scroll(transcript, pilot)
                    self.assertEqual(_labels(transcript), ["Ran 14 commands"])
                    self.assertIs(transcript.widget_for_row(calls[9]), reading)
                    self.assertEqual(reading.region.y, 4)

                _run(_TranscriptApp(store), body)

    def test_a_merge_holds_the_call_on_screen_while_focus_is_above_it(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            calls = [turn.call(str(n)) for n in range(1, 10)]
            await pilot.pause()
            transcript.widget_for_row(calls[8]).focus()
            await pilot.pause()
            calls += [turn.call(str(n)) for n in range(10, 15)]
            await _settle_scroll(transcript, pilot)
            for row_id in (calls[9], calls[0]):
                transcript.group_for_row(row_id).toggle()
                await _settle_scroll(transcript, pilot)
                transcript.widget_for_row(row_id).focus()
                await pilot.press("enter")
                await _settle_scroll(transcript, pilot)
            focused = transcript.widget_for_row(calls[0])
            reading = transcript.widget_for_row(calls[9])
            transcript.scroll_to(
                y=transcript.scroll_y + reading.region.y - 4, animate=False
            )
            await _settle_scroll(transcript, pilot)
            self.assertFalse(transcript.is_following)
            self.assertEqual(reading.region.y, 4)
            self.assertLess(focused.region.bottom, 0)
            turn.stream("Port 80 is open.")
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(_labels(transcript), ["Ran 14 commands"])
            self.assertIs(app.focused, focused)
            self.assertIs(transcript.widget_for_row(calls[0]), focused)
            reading = transcript.widget_for_row(calls[9])
            self.assertTrue(reading.expanded)
            self.assertEqual(reading.region.y, 4)
            self.assertFalse(transcript.is_following)

        _run(_TranscriptApp(store), body)

    def test_a_group_opens_into_view_when_the_transcript_is_short(self):
        show = Transcript._show_toggled_group

        def show_after_layout(transcript: Transcript, group: ToolGroup) -> None:
            transcript.set_timer(0.1, lambda: show(transcript, group))

        store = TranscriptStore()
        turn = _Turn(store)
        calls = [turn.call("one", output="up"), turn.call("two")]
        turn.stream("Both hosts are up.")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            (group,) = _groups(transcript)
            # Late enough that no other layout is left to move the rows.
            with patch.object(Transcript, "_show_toggled_group", show_after_layout):
                group.toggle()
                for row_id in calls:
                    row = transcript.widget_for_row(row_id)
                    await _wait_until_in_view(row, transcript, pilot)
            self.assertEqual(
                transcript.query("AssistantMessageRow").last().region.bottom, 30
            )

        _run(_TranscriptApp(store), body)

    def test_opening_the_last_group_scrolls_its_calls_into_view(self):
        for calls, following in ((3, True), (12, False)):
            with self.subTest(calls=calls):
                store = TranscriptStore()
                turn = _Turn(store)
                for n in range(40):
                    store.add_user(f"earlier {n}")
                first, *_ = [turn.call(str(n)) for n in range(calls)]

                async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
                    transcript = app.query_one(Transcript)
                    await _settle_scroll(transcript, pilot)
                    (group,) = _groups(transcript)
                    await pilot.click(group.header)
                    await _settle_scroll(transcript, pilot)
                    await _settle_scroll(transcript, pilot)
                    shown = transcript.widget_for_row(first)
                    for widget in (group.header, shown):
                        self.assertTrue(
                            transcript.region.contains_region(widget.region)
                        )
                    self.assertEqual(transcript.is_following, following)
                    for n in range(3):
                        store.add_notice(f"later {n}", level="warning")
                    await _settle_scroll(transcript, pilot)
                    self.assertEqual(transcript.is_following, following)

                _run(_TranscriptApp(store), body)

    def test_a_fold_keeps_a_readers_place_and_follows_for_everyone_else(self):
        for reading in (True, False):
            with self.subTest(reading=reading):
                store = TranscriptStore()
                turn = _Turn(store)

                async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
                    transcript = app.query_one(Transcript)
                    turn.sink.start_turn()
                    for _ in range(3):
                        turn.call()
                    warning = store.add_notice("Search is offline.", level="warning")
                    for n in range(40):
                        store.add_notice(f"line {n}")
                    await _settle_scroll(transcript, pilot)
                    self.assertTrue(transcript.is_following)
                    pinned = transcript.widget_for_row(warning.id)
                    if reading:
                        transcript.scroll_to(
                            y=pinned.virtual_region.y - 2, animate=False
                        )
                        await _settle_scroll(transcript, pilot)
                    top = pinned.region.y
                    turn.sink.end_turn()
                    await _settle_scroll(transcript, pilot)
                    await _settle_scroll(transcript, pilot)
                    self.assertEqual(_labels(transcript), ["Ran 3 commands"])
                    self.assertEqual(transcript.is_following, not reading)
                    if reading:
                        self.assertEqual(pinned.region.y, max(top - 1, 1))
                        self.assertEqual(transcript.scroll_y, 0)

                _run(_TranscriptApp(store), body)

    def test_the_row_being_read_stays_put_far_down_the_transcript(self):
        store = TranscriptStore()
        turn = _Turn(store)
        for n in range(30):
            store.add_user(f"earlier {n}")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            for _ in range(3):
                turn.call()
            pinned = store.add_notice("Search is offline.", level="warning")
            for n in range(40):
                store.add_notice(f"line {n}")
            await _settle_scroll(transcript, pilot)
            widget = transcript.widget_for_row(pinned.id)
            transcript.scroll_to(y=widget.virtual_region.y - 2, animate=False)
            await _settle_scroll(transcript, pilot)
            top, scrolled = widget.region.y, transcript.scroll_y
            turn.sink.end_turn()
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(widget.region.y, top)
            self.assertLess(transcript.scroll_y, scrolled)
            self.assertFalse(transcript.is_following)

        _run(_TranscriptApp(store), body)

    def test_nothing_folds_while_hidden_and_the_place_is_kept_on_return(self):
        store = TranscriptStore()
        turn = _Turn(store)
        for n in range(30):
            store.add_user(f"earlier {n}")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            turn.sink.start_turn()
            for _ in range(3):
                turn.call()
            pinned = store.add_notice("Search is offline.", level="warning")
            for n in range(40):
                store.add_notice(f"line {n}")
            await _settle_scroll(transcript, pilot)
            widget = transcript.widget_for_row(pinned.id)
            transcript.scroll_to(y=widget.virtual_region.y - 2, animate=False)
            await _settle_scroll(transcript, pilot)
            top = widget.region.y
            transcript.display = False
            await pilot.pause()
            turn.sink.end_turn()
            await pilot.pause()
            self.assertEqual(_groups(transcript), [])
            transcript.display = True
            await pilot.pause()
            await _settle_scroll(transcript, pilot)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(_labels(transcript), ["Ran 3 commands"])
            self.assertEqual(widget.region.y, top)

        _run(_TranscriptApp(store), body)


class WindowedGroupTest(unittest.TestCase):
    def test_a_group_is_never_cut_by_the_window_or_counted_twice(self):
        store = TranscriptStore()
        turn = _Turn(store)
        store.add_user("start")
        for _ in range(LOAD_BATCH + 50):
            turn.call(output="")
        for n in range(REBUILD_ROWS - 1):
            store.add_user(f"m{n}")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            self.assertEqual(transcript.first_index, 1)
            self.assertEqual(_labels(transcript), [f"Ran {LOAD_BATCH + 50} commands"])
            self.assertEqual(transcript.load_older(), 1)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(_labels(transcript), [f"Ran {LOAD_BATCH + 50} commands"])

        _run(_TranscriptApp(store), body)

    def test_older_calls_join_the_group_at_the_top_of_the_window(self):
        store = TranscriptStore()
        turn = _Turn(store)

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            first = turn.call("one")
            held = transcript.group_for_row(first)
            self.assertIsNotNone(held)
            turn.sink.start_turn()
            store.add_assistant("Next.")
            kept = [turn.call(str(n)) for n in range(3)]
            for n in range(9):
                store.add_notice(f"line {n}")
                await pilot.pause()
            # The window dropped the open calls one by one as it followed.
            self.assertIsNone(transcript.widget_for_row(kept[0]))
            self.assertIsNotNone(transcript.widget_for_row(kept[2]))
            turn.sink.end_turn()
            await _settle_scroll(transcript, pilot)
            transcript.load_older()
            await _settle_scroll(transcript, pilot)
            self.assertEqual(transcript.first_index, 0)
            self.assertEqual(_labels(transcript), ["Ran 1 command", "Ran 3 commands"])

        _run(_TranscriptApp(store, window=10), body)

    def test_a_resumed_conversation_groups_like_the_live_one(self):
        live = TranscriptStore()
        turn = _Turn(live)
        messages = []
        for n, narration in enumerate(("Checking.", "", "Port 80 is open.", "")):
            if narration:
                turn.sink.assistant_text(narration)
            turn.call(str(n), exit_code=n % 2)
            call = {
                "type": "function_call",
                "call_id": str(n),
                "name": "exec",
                "arguments": {"command": str(n)},
            }
            result = ToolResult(success=True, output="", metadata={"exit_code": n % 2})
            messages += [
                Message(role="assistant", content=narration, raw_blocks=[call]),
                Message(
                    role="tool",
                    call_id=str(n),
                    content=format_tool_result("exec", result),
                ),
            ]
        resumed = TranscriptStore()
        resumed.replace_rows(rows_from_history(resumed, messages))

        def shape(store: TranscriptStore) -> list[str]:
            return [
                (
                    block_label(
                        [
                            ToolRow(0, name=row.name, metadata=row.metadata)
                            for row in block.rows
                            if isinstance(row, ToolRow)
                        ]
                    )
                    if block.folded
                    else type(block.rows[0]).__name__
                )
                for block in plan_blocks(store.rows)
            ]

        self.assertEqual(shape(live), shape(resumed))
        self.assertEqual(
            shape(resumed),
            ["AssistantRow", "Ran 2 commands · 1 nonzero exit"] * 2,
        )

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            self.assertEqual(len(_groups(app.query_one(Transcript))), 2)

        _run(_TranscriptApp(resumed), body)


if __name__ == "__main__":
    unittest.main()
