import asyncio
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kerkov.core.run_workspace import (
    RunWorkspaceManager,
    reset_current_workspace,
    set_current_workspace,
)
from kerkov.tools.write_tool import WriteTool, WriteToolParams


class WriteToolWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self._reset_token = set_current_workspace(None)

    def tearDown(self):
        reset_current_workspace(self._reset_token)

    def _tool(self):
        return WriteTool(write_tool_enabled=True)

    def _write(self, target: Path, content: str, *, append: bool = False):
        return asyncio.run(
            self._tool().execute(
                {"file_path": str(target), "content": content, "append": append}
            )
        )

    def test_encoding_failure_preserves_previous_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            target.write_bytes(b"previous draft")
            result = self._write(target, "draft\ud800")
            self.assertFalse(result.success)
            self.assertEqual(target.read_bytes(), b"previous draft")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_interrupted_write_discards_partial_replacement(self) -> None:
        fdopen = os.fdopen

        def failing_stream(*args, **kwargs):
            stream = fdopen(*args, **kwargs)
            write = stream.write

            def partial(text: str) -> int:
                write(text[:2])
                raise OSError("disk full")

            stream.write = partial
            return stream

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            target.write_bytes(b"previous draft")
            with patch("os.fdopen", failing_stream):
                result = self._write(target, "replacement")
            self.assertFalse(result.success)
            self.assertIn("disk full", result.error)
            self.assertEqual(target.read_bytes(), b"previous draft")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_failed_replace_leaves_no_staging_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            target.write_bytes(b"previous draft")
            with patch("os.replace", side_effect=PermissionError):
                result = self._write(target, "replacement")
            self.assertFalse(result.success)
            self.assertIn("Permission denied", result.error)
            self.assertEqual(target.read_bytes(), b"previous draft")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_read_only_file_in_writable_directory_is_not_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            target.write_bytes(b"previous draft")
            target.chmod(0o400)
            try:
                if os.access(target, os.W_OK):
                    self.skipTest("Current user can write read-only files")
                result = self._write(target, "replacement")
                self.assertFalse(result.success)
                self.assertEqual(target.read_bytes(), b"previous draft")
            finally:
                target.chmod(0o600)

    def test_failed_creation_leaves_no_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            result = self._write(target, "draft\ud800")
            self.assertFalse(result.success)
            self.assertEqual(list(target.parent.iterdir()), [])

    @unittest.skipIf(os.name == "nt", "POSIX file ownership")
    def test_existing_owner_and_group_are_required_before_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "draft"
            target.write_bytes(b"original")
            original_stat = Path.stat
            uid, gid = os.geteuid() + 1, os.getegid() + 1

            def different_owner(path: Path, **kwargs) -> os.stat_result:
                info = original_stat(path, **kwargs)
                if path == target:
                    return os.stat_result((*info[:4], uid, gid, *info[6:]))
                return info

            with (
                patch.object(Path, "stat", different_owner),
                patch("os.fchown", side_effect=PermissionError) as chown,
            ):
                result = self._write(target, "replacement")
                self.assertFalse(result.success)
                self.assertIn("Cannot preserve owner and group", result.error)
                self.assertEqual(target.read_bytes(), b"original")
                self.assertEqual(list(target.parent.iterdir()), [target])
                chown.side_effect = None
                result = self._write(target, "replacement")
                self.assertTrue(result.success, result.error)
                self.assertEqual(chown.call_args.args[1:], (uid, gid))
                self.assertEqual(target.read_bytes(), b"replacement")

    def test_overwrite_then_append_reports_the_final_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "draft"
            target.write_bytes(b"previous draft")
            target.chmod(0o750)
            replaced = self._write(target, "café")
            self.assertTrue(replaced.success, replaced.error)
            self.assertEqual(replaced.metadata["file_size"], 5)
            self.assertEqual(replaced.metadata["mode"], "w")
            self.assertEqual(target.read_bytes(), "café".encode())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o750)
            appended = self._write(target, "!", append=True)
            self.assertTrue(appended.success, appended.error)
            self.assertEqual(appended.metadata["file_size"], 6)
            self.assertEqual(appended.metadata["mode"], "a")
            self.assertEqual(target.read_bytes(), "café!".encode())
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_disabled_setting_rejects_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "blocked.txt"
            tool = WriteTool()

            result = asyncio.run(
                tool.run(WriteToolParams(file_path=str(target), content="blocked"))
            )

            self.assertFalse(result.success)
            self.assertIn("WRITE_TOOL_ENABLED=true", result.error)
            self.assertFalse(target.exists())

    def test_relative_path_writes_under_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = RunWorkspaceManager(tmp)
            workspace = manager.activate("eng123")
            tool = self._tool()

            result = asyncio.run(
                tool.run(WriteToolParams(file_path="notes/out.txt", content="hello"))
            )

            expected = workspace / "notes" / "out.txt"
            self.assertTrue(result.success)
            self.assertEqual(expected.read_text(encoding="utf-8"), "hello")
            self.assertEqual(result.metadata["file_path"], str(expected))
            self.assertEqual(result.metadata["workspace_path"], str(workspace))

    def test_relative_path_cannot_escape_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = RunWorkspaceManager(tmp)
            manager.activate("eng123")
            tool = self._tool()

            result = asyncio.run(
                tool.run(WriteToolParams(file_path="../outside.txt", content="hello"))
            )

            self.assertFalse(result.success)
            self.assertIn("must stay under workspace", result.error)

    def test_absolute_path_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = RunWorkspaceManager(Path(tmp) / "workspaces")
            manager.activate("eng123")
            absolute = Path(tmp) / "explicit.txt"
            tool = self._tool()

            result = asyncio.run(
                tool.run(WriteToolParams(file_path=str(absolute), content="hello"))
            )

            self.assertTrue(result.success)
            self.assertEqual(absolute.read_text(encoding="utf-8"), "hello")
            self.assertEqual(result.metadata["file_path"], str(absolute.resolve()))


if __name__ == "__main__":
    unittest.main()
