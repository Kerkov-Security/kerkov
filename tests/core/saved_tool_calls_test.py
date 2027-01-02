import unittest

from kerkov.core.approval_types import RULE_DENIAL_MESSAGE
from kerkov.core.conversation_engine import format_tool_result
from kerkov.core.saved_tool_calls import SavedStatus, read_saved_result
from kerkov.models.basic_models import Message
from kerkov.providers.replay import restore_missing_tool_results
from kerkov.tools.base_tool import ToolResult


def _read(**result):
    return read_saved_result(format_tool_result("exec", ToolResult(**result)))


class SavedResultTest(unittest.TestCase):
    def test_a_result_gives_back_its_output_and_metadata(self):
        saved = _read(
            success=True, output="a\nb", metadata={"exit_code": 1, "cwd": "/srv\nx"}
        )
        self.assertIs(saved.status, SavedStatus.SUCCEEDED)
        self.assertEqual(saved.output, "a\nb")
        self.assertEqual(saved.metadata, {"exit_code": 1, "cwd": "/srv\nx"})

    def test_a_failure_gives_its_error_but_no_metadata_it_could_forge(self):
        saved = _read(
            success=False, output="", error="boom\nMetadata: {'exit_code': 0}"
        )
        self.assertIs(saved.status, SavedStatus.FAILED)
        self.assertEqual(saved.error, "boom")
        self.assertEqual(saved.metadata, {})

    def test_unreadable_metadata_is_left_out(self):
        content = format_tool_result(
            "read", ToolResult(success=True, output="x", metadata={"value": 1})
        )
        for metadata in ("{'value': <object>}", "{[]: 1}", "{{}}", "{", "[1]"):
            with self.subTest(metadata=metadata):
                self.assertIn("{'value': 1}", content)
                saved = read_saved_result(content.replace("{'value': 1}", metadata))
                self.assertIs(saved.status, SavedStatus.SUCCEEDED)
                self.assertEqual(saved.metadata, {})
                self.assertEqual(saved.output, "x")

    def test_calls_that_never_returned_are_told_apart(self):
        call = {"type": "function_call", "call_id": "c", "name": "exec"}
        missing = restore_missing_tool_results(
            [Message(role="assistant", content="", raw_blocks=[call])]
        )[-1].content
        for content, status in (
            ("User denied the tool call. User said: stay out", SavedStatus.DENIED),
            (RULE_DENIAL_MESSAGE, SavedStatus.DENIED_BY_RULE),
            ("Tool execution interrupted by user.", SavedStatus.INTERRUPTED),
            ("Skipped due to prior tool denial.", SavedStatus.SKIPPED),
            ("Skipped — user interrupted a prior tool.", SavedStatus.SKIPPED),
            ("Tool 'nope' not found", SavedStatus.FAILED),
            (missing, SavedStatus.UNKNOWN),
        ):
            with self.subTest(content=content):
                self.assertIs(read_saved_result(content).status, status)
        self.assertEqual(
            read_saved_result("Tool 'nope' not found").error, "Tool 'nope' not found"
        )


if __name__ == "__main__":
    unittest.main()
