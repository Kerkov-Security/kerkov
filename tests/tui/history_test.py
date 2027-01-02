"""Rebuilding transcript rows from saved conversation messages."""

import unittest

from kerkov.core.approval_types import RULE_DENIAL_MESSAGE
from kerkov.core.conversation_engine import format_tool_result
from kerkov.models.basic_models import Message
from kerkov.providers.replay import restore_missing_tool_results
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.runtime.grouping import block_label, plan_blocks
from kerkov.tui.runtime.history import rows_from_history
from kerkov.tui.runtime.store import (
    RULE_DENIAL_LABEL,
    AssistantRow,
    NoticeRow,
    ToolRow,
    ToolState,
    TranscriptStore,
    UserRow,
)


def _calls(*calls: tuple[str, str, str]) -> list[dict]:
    return [
        {"type": "function_call", "call_id": call_id, "name": name, "arguments": args}
        for call_id, name, args in calls
    ]


def _assistant(content: str, *calls: tuple[str, str, str], **kwargs) -> Message:
    return Message(
        role="assistant", content=content, raw_blocks=_calls(*calls) or None, **kwargs
    )


def _result(call_id: str, name: str, result: ToolResult) -> Message:
    return Message(
        role="tool", call_id=call_id, content=format_tool_result(name, result)
    )


def _rows(messages: list[Message]):
    return rows_from_history(TranscriptStore(), messages)


class RowsFromHistoryTest(unittest.TestCase):
    def test_messages_become_rows_and_hidden_ones_are_skipped(self):
        rows = _rows(
            [
                Message(role="system", content="prompt"),
                Message(role="user", content="scan it"),
                Message(role="user", content="workflow plan", context_only=True),
                _assistant("On it."),
                _assistant("Half", partial=True),
            ]
        )
        self.assertEqual([type(r) for r in rows], [UserRow, AssistantRow, AssistantRow])
        self.assertEqual(rows[0].text, "scan it")
        self.assertFalse(rows[1].partial)
        self.assertTrue(rows[2].partial)

    def test_tool_results_attach_to_their_calls(self):
        rows = _rows(
            [
                _assistant(
                    "",
                    ("c1", "exec", '{"command": "id"}'),
                    ("c2", "http", '{"url": "http://x"}'),
                ),
                _result("c1", "exec", ToolResult(success=True, output="uid=0")),
                _result(
                    "c2", "http", ToolResult(success=False, output="", error="timeout")
                ),
            ]
        )
        tools = [r for r in rows if isinstance(r, ToolRow)]
        self.assertEqual([t.name for t in tools], ["exec", "http"])
        self.assertEqual(tools[0].params, {"command": "id"})
        self.assertEqual(
            (tools[0].state, tools[0].output), (ToolState.SUCCEEDED, "uid=0")
        )
        self.assertEqual(
            (tools[1].state, tools[1].error), (ToolState.FAILED, "timeout")
        )

    def test_saved_metadata_restores_notes_but_never_an_old_agents_id(self):
        rows = _rows(
            [
                _assistant("", ("c1", "exec", "{}"), ("c2", "delegate", "{}")),
                _result(
                    "c1",
                    "exec",
                    ToolResult(success=True, output="", metadata={"exit_code": 3}),
                ),
                _result(
                    "c2",
                    "delegate",
                    ToolResult(
                        success=True, output="", metadata={"agents": [{"id": "a1"}]}
                    ),
                ),
            ]
        )
        command, delegate = [r for r in rows if isinstance(r, ToolRow)]
        self.assertEqual(command.metadata, {"exit_code": 3})
        self.assertEqual(delegate.metadata, {})
        self.assertIsNone(command.elapsed)

    def test_a_call_with_no_saved_result_is_unknown_never_failed(self):
        messages = restore_missing_tool_results(
            [_assistant("", ("c1", "exec", '{"command": "rm x"}'))]
        )
        rows = _rows(messages)
        tool = next(r for r in rows if isinstance(r, ToolRow))
        self.assertEqual(tool.state, ToolState.UNKNOWN)
        self.assertIsNone(tool.error)

    def test_result_without_a_matching_call_keeps_its_own_row(self) -> None:
        rows = _rows(
            [
                _assistant("", ("c1", "read", "{}")),
                _result("c2", "read", ToolResult(success=True, output="other")),
            ]
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].state, ToolState.UNKNOWN)
        self.assertEqual(rows[1].name, "read")
        self.assertEqual(rows[1].output, "other")

    def test_a_result_without_replay_blocks_keeps_its_tools_rules(self):
        saved = ToolResult(success=True, output="", metadata={"agent_ids": ["a1"]})
        rows = _rows([_assistant("Delegating."), _result("c1", "delegate", saved)])
        delegate = rows[1]
        self.assertEqual((delegate.name, delegate.metadata), ("delegate", {}))
        self.assertEqual([block.folded for block in plan_blocks(rows)], [False, False])

    def test_pages_of_one_file_count_once_without_replay_blocks(self):
        rows = _rows(
            [
                _result(
                    f"c{index}",
                    "read",
                    ToolResult(success=True, output="x", metadata={"file_path": path}),
                )
                for index, path in enumerate(("/work/a", "/work/a", "/work/b"))
            ]
        )
        self.assertEqual(block_label(rows), "Read 2 files")

    def test_a_result_with_unreadable_metadata_keeps_its_output(self):
        saved = _result("c1", "read", ToolResult(success=True, output="text"))
        header, marker, output = saved.content.partition("Output:")
        saved.content = f"{header}Metadata: {{[]: 1}}\n{marker}{output}"
        (row,) = _rows([saved])
        self.assertEqual(
            (row.state, row.output, row.metadata), (ToolState.SUCCEEDED, "text", {})
        )

    def test_denied_and_interrupted_notices(self):
        rows = _rows(
            [
                _assistant("", ("c1", "exec", "{}"), ("c2", "exec", "{}")),
                Message(
                    role="tool", call_id="c1", content="User denied the tool call."
                ),
                Message(
                    role="tool",
                    call_id="c2",
                    content="Tool execution interrupted by user.",
                ),
            ]
        )
        states = [r.state for r in rows if isinstance(r, ToolRow)]
        self.assertEqual(states, [ToolState.DENIED, ToolState.INTERRUPTED])

    def test_rule_denial_notice_is_denied_by_rule(self):
        rows = _rows(
            [
                _assistant("", ("c1", "exec", "{}")),
                Message(role="tool", call_id="c1", content=RULE_DENIAL_MESSAGE),
            ]
        )
        (tool,) = [r for r in rows if isinstance(r, ToolRow)]
        self.assertEqual(tool.state, ToolState.DENIED)
        self.assertEqual(tool.error, RULE_DENIAL_LABEL)

    def test_summaries_show_as_a_notice(self):
        rows = _rows([Message(role="user", content="old turns", summary_level=1)])
        self.assertIsInstance(rows[0], NoticeRow)

    def test_ids_are_unique_and_increasing(self):
        rows = _rows([Message(role="user", content=str(i)) for i in range(5)])
        ids = [r.id for r in rows]
        self.assertEqual(ids, sorted(set(ids)))


if __name__ == "__main__":
    unittest.main()
