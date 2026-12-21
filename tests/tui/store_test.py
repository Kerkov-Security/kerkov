"""The transcript store, output sink and console capture, without a terminal."""

import unittest

from rich.panel import Panel
from rich.text import Text

from kerkov.models.basic_models import TokenUsage
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.runtime.console import TuiConsole, markup_text
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ToolRow,
    ToolState,
    TranscriptStore,
    TurnFooterRow,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _create_mock_sink(stream: bool = True) -> tuple[TuiOutputSink, TranscriptStore]:
    store = TranscriptStore(clock=_Clock())
    sink = TuiOutputSink(
        store, stream=stream, model_getter=lambda: ("anthropic", "model-x")
    )
    return sink, store


class StreamingTest(unittest.TestCase):
    def test_output_limit_marks_one_authoritative_row_as_partial(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                sink, store = _create_mock_sink(stream=stream)
                sink.start_turn()
                if stream:
                    sink.begin_assistant_stream()
                    sink.assistant_delta("Preview")
                    sink.end_assistant_stream()
                sink.partial_response("January and")
                sink.end_turn()
                [row] = [r for r in store.rows if isinstance(r, AssistantRow)]
                self.assertEqual(row.text, "January and")
                self.assertTrue(row.partial)
                self.assertFalse(row.streaming)
                self.assertFalse(store.reply_unfinished)
                [notice] = [r for r in store.rows if isinstance(r, NoticeRow)]
                self.assertIn("output token limit", str(notice.body))

    def test_final_text_replaces_the_streamed_preview(self):
        sink, store = _create_mock_sink()
        events = []
        store.subscribe(lambda event: events.append(event.name))
        sink.start_turn()
        sink.begin_assistant_stream()
        sink.assistant_delta("Hel")
        sink.assistant_delta("lo")
        sink.end_assistant_stream()
        sink.final("Hello.")
        sink.end_turn()

        assistants = [r for r in store.rows if isinstance(r, AssistantRow)]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0].text, "Hello.")
        self.assertFalse(assistants[0].partial)
        self.assertEqual(events.count("assistant.stream.delta"), 2)
        self.assertIsInstance(store.rows[-1], TurnFooterRow)

    def test_interrupted_stream_keeps_partial_text(self):
        sink, store = _create_mock_sink()
        sink.start_turn()
        sink.begin_assistant_stream()
        sink.assistant_delta("Half an ans")
        sink.end_turn()

        row = next(r for r in store.rows if isinstance(r, AssistantRow))
        self.assertEqual(row.text, "Half an ans")
        self.assertTrue(row.partial)
        self.assertFalse(row.streaming)

    def test_stream_closed_without_final_is_partial(self):
        sink, store = _create_mock_sink()
        sink.start_turn()
        sink.begin_assistant_stream()
        sink.assistant_delta("cut")
        sink.end_assistant_stream()
        sink.end_turn()

        self.assertTrue(
            next(r for r in store.rows if isinstance(r, AssistantRow)).partial
        )

    def test_non_streaming_text_adds_a_row(self):
        sink, store = _create_mock_sink(stream=False)
        self.assertFalse(sink.supports_streaming)
        sink.assistant_text("thinking")
        sink.final("answer")
        texts = [r.text for r in store.rows if isinstance(r, AssistantRow)]
        self.assertEqual(texts, ["thinking", "answer"])


class ToolLifecycleTest(unittest.TestCase):
    def test_states_follow_the_engine_callbacks(self):
        sink, store = _create_mock_sink()
        sink.tool_start("exec", {"command": "id"})
        row = store.current_tool()
        self.assertEqual(row.state, ToolState.STARTING)
        sink.tool_pending_approval("exec", {"command": "id"})
        self.assertEqual(row.state, ToolState.AWAITING_APPROVAL)
        with sink.status("Running exec"):
            self.assertEqual(row.state, ToolState.RUNNING)
            store._clock.now += 2.5
        sink.tool_succeeded(
            "exec", ToolResult(success=True, output="uid=0", metadata={"exit_code": 0})
        )
        self.assertEqual(row.state, ToolState.SUCCEEDED)
        self.assertEqual(row.output, "uid=0")
        self.assertAlmostEqual(row.elapsed, 2.5)
        self.assertIsNone(store.current_tool())

    def test_failure_records_the_error(self):
        sink, store = _create_mock_sink()
        sink.tool_start("http", {})
        sink.tool_failed("http", ToolResult(success=False, output="", error="timeout"))
        row = next(r for r in store.rows if isinstance(r, ToolRow))
        self.assertEqual((row.state, row.error), (ToolState.FAILED, "timeout"))

    def test_error_before_running_fails_the_call_instead_of_a_notice(self):
        sink, store = _create_mock_sink()
        sink.tool_start("nope", {})
        sink.error("Tool 'nope' not found")
        row = next(r for r in store.rows if isinstance(r, ToolRow))
        self.assertEqual(row.state, ToolState.FAILED)
        self.assertEqual(row.error, "Tool 'nope' not found")
        self.assertFalse(any(isinstance(r, NoticeRow) for r in store.rows))

    def test_turn_end_marks_an_open_call_interrupted(self):
        sink, store = _create_mock_sink()
        sink.start_turn()
        sink.tool_start("exec", {})
        with sink.status("Running"):
            pass
        sink.end_turn()
        row = next(r for r in store.rows if isinstance(r, ToolRow))
        self.assertEqual(row.state, ToolState.INTERRUPTED)


class UsageTest(unittest.TestCase):
    def test_footer_sums_the_turns_output_tokens(self):
        sink, store = _create_mock_sink()
        sink.start_turn()
        sink.token_usage(
            TokenUsage(prompt_tokens=5, completion_tokens=3, total_tokens=8)
        )
        sink.token_usage(
            TokenUsage(prompt_tokens=9, completion_tokens=4, total_tokens=13)
        )
        sink.token_usage(None)
        store._clock.now += 1.5
        sink.end_turn()
        footer = store.rows[-1]
        self.assertEqual(footer.output_tokens, 7)
        self.assertEqual((footer.provider, footer.model), ("anthropic", "model-x"))
        self.assertAlmostEqual(footer.seconds, 1.5)
        self.assertEqual(store.last_usage.prompt_tokens, 9)

    def test_footer_without_usage_has_no_token_count(self):
        sink, store = _create_mock_sink()
        sink.start_turn()
        sink.end_turn()
        self.assertIsNone(store.rows[-1].output_tokens)


class NoticeTest(unittest.TestCase):
    def test_levels_and_markup(self):
        sink, store = _create_mock_sink()
        sink.info("[bold]ok[/bold]")
        sink.info("   ")
        sink.warning("careful")
        sink.error("broken")
        self.assertEqual([r.level for r in store.rows], ["info", "warning", "error"])
        self.assertEqual(store.rows[0].body.plain, "ok")

    def test_unknown_style_tags_render_as_plain_text(self):
        text = markup_text("use [strict|normal] here")
        self.assertEqual(text.spans, [])


class ConsoleCaptureTest(unittest.TestCase):
    def test_prints_become_notice_rows_and_blank_lines_are_skipped(self):
        store = TranscriptStore()
        console = TuiConsole(store)
        console.print()
        console.print("[green]✓[/green] Connected", style="dim")
        console.print(Panel("boxed"))
        console.print("a", Text("b"))
        bodies = [row.body for row in store.rows]
        self.assertEqual(len(bodies), 3)
        self.assertEqual(bodies[0].plain, "✓ Connected")
        self.assertIsInstance(bodies[1], Panel)

    def test_unknown_styles_are_dropped(self):
        store = TranscriptStore()
        TuiConsole(store).print("Use `/approval [strict|normal]` to change")
        self.assertEqual(store.rows[0].body.spans, [])


class ClearTest(unittest.TestCase):
    def test_clear_empties_rows_and_announces_it(self):
        sink, store = _create_mock_sink()
        events = []
        store.subscribe(lambda event: events.append(event.name))
        store.add_user("hi")
        store.clear()
        self.assertEqual(store.rows, [])
        self.assertEqual(events[-1], "transcript.cleared")

    def test_unsubscribe_stops_events(self):
        store = TranscriptStore()
        events = []
        unsubscribe = store.subscribe(lambda event: events.append(event))
        unsubscribe()
        store.add_user("hi")
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
