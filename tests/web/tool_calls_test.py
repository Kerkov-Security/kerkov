"""Tool-call payloads for live events and saved rows."""

from unittest.mock import patch

from kerkov.core.conversation_engine import format_tool_result
from kerkov.providers.replay import ReplayToolCall
from kerkov.tools.base_tool import ToolResult
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.output import WebOutputSink
from kerkov.web.runtime.tool_calls import (
    MAX_NOTE_CHARS,
    SAVED_PARAMS_CHARS,
    error_line,
    saved_call_row,
    saved_row_size,
)


def test_live_events_carry_the_label_kind_note_and_run_time() -> None:
    bus = WebEventBus()
    sink = WebOutputSink(bus)
    with patch("kerkov.web.runtime.output.time.monotonic") as clock:
        clock.return_value = 10.0
        sink.tool_start("exec", {"command": "nmap  10.0.0.5"})
        # The operator took a minute to approve; that is not run time.
        clock.return_value = 70.0
        with sink.status("Running exec..."):
            clock.return_value = 74.5
        sink.tool_succeeded(
            "exec", ToolResult(success=True, output="up", metadata={"exit_code": 1})
        )
    start, *_, result = bus.drain_nowait()
    assert start["type"] == "tool.start"
    assert start["payload"]["display"] == {
        "label": "nmap 10.0.0.5",
        "kind": "command",
        "singular": "Ran {count} command",
        "plural": "Ran {count} commands",
        "item": None,
        "folds": True,
    }
    assert result["type"] == "tool.result"
    assert result["payload"]["note"] == "exit 1"
    assert result["payload"]["nonzero_exit"] is True
    assert result["payload"]["elapsed_seconds"] == 4.5


def test_a_result_without_a_measured_run_omits_its_time() -> None:
    bus = WebEventBus()
    sink = WebOutputSink(bus)
    with sink.status("Thinking"):
        pass
    sink.tool_start("exec", {"command": "id"})
    sink.tool_failed("exec", ToolResult(success=False, output="", error=None))
    payload = bus.drain_nowait()[-1]["payload"]
    assert "elapsed_seconds" not in payload
    assert payload["error_line"] == "Tool failed."


def test_error_line_skips_output_repeated_before_the_reason() -> None:
    assert error_line("a\nb\n\nCommand timed out", "a\nb") == "Command timed out"
    assert error_line("same", "same") == "same"
    assert error_line("first\nsecond", "") == "first"
    assert len(error_line("x" * 1000, "")) == MAX_NOTE_CHARS


def test_a_saved_row_restores_the_call_and_what_its_result_said() -> None:
    call = ReplayToolCall("c1", "exec", '{"command": "id"}')
    content = format_tool_result(
        "exec", ToolResult(success=True, output="uid=0", metadata={"exit_code": 2})
    )
    row = saved_call_row(content, call)
    assert row["status"] == "succeeded"
    assert row["tool_name"] == "exec"
    assert row["display"]["label"] == "id"
    assert row["params"] == '{\n  "command": "id"\n}'
    assert row["params_truncated"] is False
    assert (row["note"], row["nonzero_exit"]) == ("exit 2", True)
    assert "elapsed_seconds" not in row


def test_a_saved_row_without_call_blocks_falls_back_to_the_tool_name() -> None:
    content = format_tool_result("read", ToolResult(success=True, output="x"))
    row = saved_call_row(content, None)
    assert row["tool_name"] == "read"
    assert row["display"]["singular"] == "Read {count} file"
    assert "params" not in row


def test_unreadable_saved_arguments_are_shown_as_saved() -> None:
    row = saved_call_row(
        "Tool 'exec' was not run: invalid JSON",
        ReplayToolCall("c1", "exec", '{"command": '),
    )
    assert row["params"] == '{"command": '
    assert row["status"] == "failed"


def test_saved_fields_are_bounded_and_counted() -> None:
    call = ReplayToolCall("c1", "n" * 10_000, {"command": "x" * 100_000})
    row = saved_call_row("e" * 10_000, call)
    assert len(row["params"]) == SAVED_PARAMS_CHARS
    assert row["params_truncated"] is True
    size = saved_row_size(row)
    assert SAVED_PARAMS_CHARS < size < 6_000
