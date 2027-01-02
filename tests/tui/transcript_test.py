"""The windowed transcript, tool renderers and the prompt status line."""

import asyncio
import unittest
from pathlib import Path

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.pilot import Pilot
from textual.widgets import Static

from kerkov.core.conversation_engine import INTERRUPTED_NOTICE
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.features.prompt_status import (
    fit_start,
    short_path,
    status_left,
    status_right,
)
from kerkov.tui.runtime.input import plain_text
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ToolRow,
    ToolState,
    TranscriptStore,
    UserRow,
)
from kerkov.tui.status import StatusState
from kerkov.tui.themes import DEFAULT_THEME, KERKOV_THEMES
from kerkov.tui.widgets.tools.card import ToolCard
from kerkov.tui.widgets.tools.generic import GenericToolCard
from kerkov.tui.widgets.tools.line import ToolLine, call_summary
from kerkov.tui.widgets.tools.registry import default_tool_renderers
from kerkov.tui.widgets.transcript import LOAD_BATCH, REBUILD_ROWS, Transcript


class _TranscriptApp(App[None]):
    def __init__(self, store: TranscriptStore, window: int = 300) -> None:
        super().__init__()
        self.store = store
        self.window = window

    def compose(self) -> ComposeResult:
        yield Transcript(self.store, window=self.window)

    def on_mount(self) -> None:
        for theme in KERKOV_THEMES:
            self.register_theme(theme)
        self.theme = DEFAULT_THEME

    def get_css_variables(self) -> dict[str, str]:
        return {**super().get_css_variables(), "mode-accent": "#a875e6"}


def _run(app: _TranscriptApp, body, height: int = 30) -> None:
    async def scenario() -> None:
        async with app.run_test(size=(100, height)) as pilot:
            await pilot.pause()
            await body(app, pilot)

    asyncio.run(scenario())


async def _settle_scroll(transcript: Transcript, pilot: Pilot[None]) -> None:
    # Scroll callbacks run after layout. Their new row positions paint the next frame.
    refreshed = asyncio.Event()
    transcript.call_after_refresh(refreshed.set)
    await asyncio.wait_for(refreshed.wait(), 5)
    await pilot.pause()


class WindowTest(unittest.TestCase):
    def test_pending_text_stays_last_across_live_output_and_rebuilds(self):
        store = TranscriptStore()
        store.add_user("first")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            draft = "[bold]keep this literal[/bold]\nsecond line"
            transcript.show_waiting(Text(draft))
            store.add_assistant("still working")
            await pilot.pause()
            self.assertEqual(str(transcript.children[-1].render()), draft)
            self.assertEqual(transcript.mounted_rows, 2)
            store.replace_rows(list(store.rows))
            await pilot.pause()
            self.assertEqual(str(transcript.children[-1].render()), draft)
            self.assertEqual(len(transcript.children), 3)
            transcript.show_waiting(Text())
            store.add_user(draft)
            await pilot.pause()
            self.assertEqual(str(transcript.children[-1].render()), draft)
            self.assertEqual(len(transcript.children), transcript.mounted_rows)

        _run(_TranscriptApp(store, window=10), body)

    def test_only_the_newest_rows_mount_and_older_load_on_demand(self):
        store = TranscriptStore()
        for index in range(25):
            store.add_user(f"message {index}")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            self.assertEqual(transcript.mounted_rows, 10)
            self.assertEqual(transcript.first_index, 15)
            loaded = transcript.load_older()
            await pilot.pause()
            self.assertEqual(loaded, 15)
            self.assertEqual(transcript.first_index, 0)
            self.assertEqual(transcript.mounted_rows, 25)
            self.assertEqual(str(transcript.children[0].render()), "message 0")

        _run(_TranscriptApp(store, window=10), body)

    def test_following_drops_the_oldest_as_rows_arrive(self):
        store = TranscriptStore()

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            for index in range(15):
                store.add_user(f"m{index}")
                await pilot.pause()
            self.assertEqual(transcript.mounted_rows, 10)
            self.assertEqual(transcript.first_index, 5)

        _run(_TranscriptApp(store, window=10), body)

    def test_updates_reach_mounted_tool_widgets(self):
        store = TranscriptStore()
        sink = TuiOutputSink(store)

        async def body(app, pilot):
            sink.start_turn()
            sink.tool_start("exec", {"command": "id"})
            await pilot.pause()
            row = store.current_tool()
            widget = app.query_one(Transcript).widget_for_row(row.id)
            self.assertIsInstance(widget, ToolCard)
            sink.tool_succeeded(
                "exec", ToolResult(success=True, output="uid=0", metadata={})
            )
            await pilot.pause()
            self.assertIn("state-succeeded", widget.classes)
            self.assertIn("uid=0", str(widget.query_one(".tool-body").render()))

        _run(_TranscriptApp(store), body)

    def test_a_spinner_frame_repaints_without_a_layout(self):
        store = TranscriptStore()
        running = [
            store.add_tool(name, {"command": "id"}, ToolState.RUNNING)
            for name in ("exec", "recall")
        ]

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            layouts = []
            app.screen.screen_layout_refresh_signal.subscribe(
                app.screen, layouts.append
            )
            for row in running:
                widget = transcript.widget_for_row(row.id)
                head = widget.query_one(".tool-head", Static)
                before = str(head.render())
                widget.tick()
                self.assertNotEqual(str(head.render()), before)
                self.assertIn(row.name, str(head.render()))
            await pilot.pause(0.3)
            self.assertEqual(layouts, [])

        _run(_TranscriptApp(store), body)

    def test_a_rebuilt_transcript_mounts_only_its_newest_rows(self):
        store = TranscriptStore()
        events: list[str] = []
        store.subscribe(lambda event: events.append(event.name))

        async def body(app, pilot):
            store.replace_rows(
                [UserRow(store.next_id(), text=f"m{n}") for n in range(500)]
            )
            await pilot.pause()
            transcript = app.query_one(Transcript)
            self.assertEqual(transcript.mounted_rows, REBUILD_ROWS)
            self.assertEqual(events.count("transcript.cleared"), 1)
            transcript.load_older()
            await pilot.pause()
            self.assertEqual(transcript.mounted_rows, REBUILD_ROWS + LOAD_BATCH)

        _run(_TranscriptApp(store), body)

    def test_page_up_moves_one_page_across_a_batch_of_older_rows(self):
        store = TranscriptStore()
        rows = [
            (
                UserRow(store.next_id(), text=f"m{n}")
                if n % 2 == 0
                else AssistantRow(
                    store.next_id(),
                    text=f"**Reply {n}**\n\nSecond paragraph.\n\nThird.",
                )
            )
            for n in range(REBUILD_ROWS + LOAD_BATCH)
        ]

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            store.replace_rows(rows)
            await pilot.pause()
            transcript.scroll_home(animate=False)
            await _settle_scroll(transcript, pilot)
            first = transcript.widget_for_row(rows[LOAD_BATCH].id)
            top = first.region.y
            page = transcript.scrollable_content_region.height
            transcript.page_up()
            # Mount the full Markdown batch before timing the scroll repaint.
            await pilot.pause()
            await _settle_scroll(transcript, pilot)
            self.assertEqual(transcript.first_index, 0)
            self.assertGreater(
                transcript.children[1].region.height,
                transcript.children[0].region.height,
            )
            self.assertEqual(first.region.y, top + page)
            transcript.scroll_page_down(animate=False)
            await _settle_scroll(transcript, pilot)
            self.assertEqual(first.region.y, top)

        _run(_TranscriptApp(store), body)

    def test_home_at_the_top_shows_the_newly_loaded_first_row(self):
        store = TranscriptStore()
        for n in range(REBUILD_ROWS + LOAD_BATCH):
            store.add_user(f"m{n}")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await pilot.pause()
            await pilot.press("home")
            await pilot.pause()
            self.assertEqual(transcript.first_index, 0)
            self.assertEqual(transcript.scroll_y, 0)
            self.assertTrue(transcript.children[0].region.overlaps(transcript.region))

        _run(_TranscriptApp(store), body)

    def test_rapid_page_up_reuses_the_anchor_until_layout_finishes(self):
        store = TranscriptStore()
        for n in range(REBUILD_ROWS + 2 * LOAD_BATCH):
            store.add_user(f"m{n}")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await pilot.pause()
            first = transcript.children[0]
            top = first.region.y
            page = transcript.scrollable_content_region.height
            transcript.page_up()
            transcript.action_page_up()
            transcript._load_older_at_top()
            await pilot.pause()
            self.assertEqual(transcript.first_index, LOAD_BATCH)
            self.assertEqual(first.region.y, top + 2 * page)

        _run(_TranscriptApp(store), body)

    def test_paging_past_a_batch_of_one_line_rows_loads_another(self) -> None:
        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await _settle_scroll(transcript, pilot)
            first = transcript.children[0]
            self.assertEqual(first.region.height, 1)
            top = first.region.y
            page = transcript.scrollable_content_region.height
            self.assertGreater(pages * page, LOAD_BATCH)
            for _ in range(pages):
                transcript.action_page_up()
            for _ in range(10):
                await _settle_scroll(transcript, pilot)
                if transcript._pending_restore is None:
                    break
            await _settle_scroll(transcript, pilot)
            self.assertEqual(first.region.y, top + pages * page)
            self.assertGreater(transcript.first_index, 0)
            for _ in range(pages):
                transcript.scroll_page_down(animate=False)
                await _settle_scroll(transcript, pilot)
            self.assertEqual(first.region.y, top)

        for height, pages in ((36, 1), (25, 2)):
            with self.subTest(height=height, pages=pages):
                store = TranscriptStore()
                # Denied calls keep a line each; finished ones would fold into one.
                store.replace_rows(
                    [
                        ToolRow(
                            store.next_id(),
                            name="read",
                            params={"file_path": f"{n}.txt"},
                            state=ToolState.DENIED,
                        )
                        for n in range(180)
                    ]
                )
                _run(_TranscriptApp(store), body, height)

    def test_hiding_the_transcript_mid_page_does_not_load_all_history(self) -> None:
        store = TranscriptStore()
        for n in range(REBUILD_ROWS + 5 * LOAD_BATCH):
            store.add_user(f"m{n}")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await _settle_scroll(transcript, pilot)
            transcript.page_up()
            transcript.display = False
            for _ in range(10):
                await pilot.pause(0.05)
            self.assertGreater(transcript.first_index, 0)

        _run(_TranscriptApp(store), body)

    def test_page_down_before_layout_returns_to_the_same_message(self):
        store = TranscriptStore()
        for n in range(REBUILD_ROWS + LOAD_BATCH):
            store.add_user(f"m{n}")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await pilot.pause()
            first = transcript.children[0]
            top = first.region.y
            transcript.page_up()
            transcript.action_page_down()
            await pilot.pause()
            self.assertEqual(first.region.y, top)

        _run(_TranscriptApp(store), body)

    def test_arrows_and_wheel_scroll_during_a_page_load(self):
        store = TranscriptStore()
        for n in range(REBUILD_ROWS + LOAD_BATCH):
            store.add_user(f"m{n}")

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            transcript.scroll_home(animate=False)
            await pilot.pause()
            first = transcript.children[0]
            top = first.region.y
            page = transcript.scrollable_content_region.height
            transcript.page_up()
            transcript.action_scroll_up()
            transcript.action_scroll_up()
            transcript.action_scroll_down()
            transcript.post_message(
                events.MouseScrollDown(transcript, 0, 0, 0, 1, 0, False, False, False)
            )
            await pilot.pause()
            self.assertEqual(first.region.y, top + page + 1 - app.scroll_sensitivity_y)

        _run(_TranscriptApp(store), body)

    def test_page_up_from_partway_down_clamps_at_the_first_message(self):
        store = TranscriptStore()

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            store.replace_rows(
                [
                    UserRow(store.next_id(), text=f"m{n}")
                    for n in range(REBUILD_ROWS + 3)
                ]
            )
            await pilot.pause()
            transcript.scroll_to(y=5, animate=False)
            await pilot.pause()
            transcript.action_page_up()
            await pilot.pause()
            self.assertEqual(transcript.first_index, 0)
            self.assertEqual(transcript.scroll_y, 0)
            transcript.jump_to_latest()
            await pilot.pause()
            self.assertTrue(transcript.is_following)

        _run(_TranscriptApp(store), body)

    def test_replacing_or_clearing_a_scrolled_conversation_follows_new_rows(
        self,
    ) -> None:
        store = TranscriptStore()
        for index in range(REBUILD_ROWS):
            store.add_user(f"old {index}")

        async def body(app: _TranscriptApp, pilot: Pilot[None]) -> None:
            transcript = app.query_one(Transcript)
            for action in ("resume", "clear"):
                with self.subTest(action=action):
                    transcript.page_up()
                    await _settle_scroll(transcript, pilot)
                    reading = transcript.scroll_y
                    store.add_user("more in the old conversation")
                    await _settle_scroll(transcript, pilot)
                    self.assertEqual(transcript.scroll_y, reading)
                    self.assertFalse(transcript.is_following)

                    if action == "resume":
                        store.replace_rows(
                            [
                                UserRow(store.next_id(), text=f"new {n}")
                                for n in range(REBUILD_ROWS)
                            ]
                        )
                    else:
                        store.clear()
                        await _settle_scroll(transcript, pilot)
                        for n in range(REBUILD_ROWS):
                            store.add_user(f"fresh {n}")
                    await _settle_scroll(transcript, pilot)
                    self.assertTrue(transcript.is_following)
                    store.add_user("latest")
                    await _settle_scroll(transcript, pilot)
                    self.assertTrue(
                        transcript.children[-1].region.overlaps(transcript.region)
                    )

        _run(_TranscriptApp(store), body)

    def test_clear_removes_every_widget(self):
        store = TranscriptStore()
        store.add_user("a")

        async def body(app, pilot):
            store.clear()
            await pilot.pause()
            self.assertEqual(app.query_one(Transcript).mounted_rows, 0)

        _run(_TranscriptApp(store), body)


class RendererTest(unittest.TestCase):
    def test_registry_picks_lines_cards_and_the_fallback(self):
        registry = default_tool_renderers()
        self.assertIsInstance(registry.create(ToolRow(1, name="recall")), ToolLine)
        self.assertIsInstance(registry.create(ToolRow(2, name="exec")), ToolCard)
        self.assertIsInstance(
            registry.create(ToolRow(3, name="mcp__srv__tool")), GenericToolCard
        )

    def test_exec_header_shows_the_command_and_a_nonzero_exit(self):
        row = ToolRow(
            1,
            name="exec",
            params={"command": "nmap  -sV\n10.0.0.5"},
            metadata={"exit_code": 2},
        )
        card = ToolCard(row)
        self.assertEqual(card.main_argument(), "nmap -sV 10.0.0.5")
        self.assertEqual(card.footer_note(), "exit 2")
        row.metadata = {"exit_code": 0}
        self.assertIsNone(card.footer_note())

    def test_process_header_shows_the_command_it_runs(self):
        params = {"action": "run", "session_id": "s1", "text": "id;\nuname  -a"}
        row = ToolRow(1, name="process", params=params)
        self.assertEqual(ToolCard(row).main_argument(), "run s1 id; uname -a")
        row.params = {**params, "action": "paste"}
        self.assertEqual(ToolCard(row).main_argument(), "paste s1")

    def test_line_summary_drops_the_tool_name(self):
        row = ToolRow(1, name="recall", params={"source": "nmap"})
        self.assertEqual(call_summary(row), "source='nmap'")

    def test_failed_line_expands_its_error_on_enter(self):
        store = TranscriptStore()
        sink = TuiOutputSink(store)

        async def body(app, pilot):
            sink.tool_start("recall", {"query": "x"})
            sink.tool_failed(
                "recall", ToolResult(success=False, output="", error="db locked")
            )
            await pilot.pause()
            row = next(r for r in store.rows if isinstance(r, ToolRow))
            widget = app.query_one(Transcript).widget_for_row(row.id)
            error = widget.query_one(".tool-error")
            self.assertFalse(error.display)
            widget.focus()
            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(error.display)
            self.assertIn("db locked", str(error.render()))

        _run(_TranscriptApp(store), body)

    def test_unknown_result_reads_as_unknown_not_failed(self):
        row = ToolRow(1, name="recall", state=ToolState.UNKNOWN)
        line = ToolLine(row)
        self.assertEqual(line.glyph(), "?")
        self.assertIn("result unknown", line.status_suffix().plain)


class StatusLineTest(unittest.TestCase):
    def test_left_side_tracks_the_turn(self):
        idle = StatusState(workspace=None, engagement_id=None)
        self.assertEqual(status_left(idle), "new conversation")
        busy = StatusState(busy=True)
        self.assertIn("esc interrupt", status_left(busy))
        armed = busy.with_changes(interrupt_armed=True)
        self.assertIn("esc again", status_left(armed))

    def test_right_side_counts_and_context(self):
        status = StatusState(
            agents_running=1,
            processes_running=2,
            context_tokens=24_000,
            context_limit=100_000,
        )
        self.assertEqual(
            status_right(status),
            "1 agent · 2 processes · 24% context · ctrl+p commands",
        )
        self.assertEqual(status_right(StatusState()), "ctrl+p commands")

    def test_home_is_shortened(self):
        home = Path.home()
        self.assertEqual(short_path(str(home)), "~")
        self.assertEqual(short_path(str(home / "x")), str(Path("~") / "x"))
        sibling = f"{home}-backup"
        self.assertEqual(short_path(sibling), sibling)

    def test_wide_path_keeps_its_end_within_the_available_cells(self) -> None:
        path = "~/一些很长的目录/记录/test"
        for width in (8, 9, 12):
            clipped = fit_start(path, width)
            self.assertLessEqual(cell_len(clipped), width)
            self.assertTrue(clipped.endswith("/test"))
        self.assertEqual(fit_start(path, 1), "…")
        self.assertEqual(fit_start(path, 9), "…录/test")
        self.assertEqual(fit_start("~/a b/test", 8), "… b/test")

    def test_a_long_left_side_keeps_its_end(self):
        path = "~/.kerkov/workspaces/2026-12-03-d8c8c1a0"
        self.assertEqual(fit_start(path, 20), "…2026-12-03-d8c8c1a0")
        self.assertEqual(fit_start(path, 100), path)
        self.assertEqual(fit_start(path, 0), path)


class InterruptNoticeTest(unittest.TestCase):
    def test_partial_reply_has_a_neutral_label_live_and_after_rebuild(self):
        store = TranscriptStore()

        async def body(app, pilot):
            transcript = app.query_one(Transcript)
            sink = TuiOutputSink(store)
            sink.partial_response("January and")
            await pilot.pause()
            note = transcript.query_one(".assistant-note")
            self.assertTrue(note.display)
            self.assertEqual(str(note.render()), "incomplete")
            store.replace_rows(store.rows)
            await pilot.pause()
            note = transcript.query_one(".assistant-note")
            self.assertTrue(note.display)
            self.assertEqual(str(note.render()), "incomplete")

        _run(_TranscriptApp(store), body)

    def test_an_interrupted_stream_is_not_announced_twice(self):
        store = TranscriptStore()
        sink = TuiOutputSink(store)
        sink.begin_assistant_stream()
        sink.assistant_delta("Scanning")
        sink.end_assistant_stream()
        sink.info(INTERRUPTED_NOTICE)
        self.assertFalse(any(isinstance(r, NoticeRow) for r in store.rows))

    def test_an_interrupt_with_nothing_streamed_is_still_announced(self):
        store = TranscriptStore()
        TuiOutputSink(store).info(INTERRUPTED_NOTICE)
        self.assertTrue(any(isinstance(r, NoticeRow) for r in store.rows))


class InputAdapterTest(unittest.TestCase):
    def test_plain_text_flattens_prompt_toolkit_html(self):
        self.assertEqual(plain_text("<b>API key:</b> "), "API key: ")
        self.assertEqual(plain_text("a < b"), "a < b")


if __name__ == "__main__":
    unittest.main()
