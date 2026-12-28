"""Slow workspace file operations must let the rest of the session run."""

import asyncio
import builtins
import os
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.tools.base_tool import BaseTool
from kerkov.tools.read_tool import ReadTool
from kerkov.tools.write_tool import WriteTool


@pytest.mark.parametrize(
    "operation",
    ["text", "binary", "append", "overwrite", "cancel-overwrite", "cancel-append"],
)
def test_file_io_yields_to_the_event_loop(tmp_path: Path, operation: str) -> None:
    target = tmp_path / "notes.txt"
    target.write_bytes(b"\xff" if operation == "binary" else b"notes")
    reading = operation in {"text", "binary"}
    appending = operation.endswith("append")
    cancelling = operation.startswith("cancel-")
    params: dict[str, Any] = {"file_path": target.name}
    tool: BaseTool
    if reading:
        tool = ReadTool()
        hook = "kerkov.tools.read_tool.open"
    else:
        tool = WriteTool(write_tool_enabled=True)
        params.update(content="more", append=appending)
        hook = "kerkov.tools.write_tool.open" if appending else "os.fdopen"
    original = builtins.open if reading or appending else os.fdopen

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = threading.Event()

        def slow_open(file: Any, mode: str, **kwargs: Any) -> Any:
            if operation != "binary" or mode == "rb":
                loop.call_soon_threadsafe(entered.set)
                if not release.wait(3):
                    raise TimeoutError(
                        "The event loop could not release the file operation"
                    )
            return original(file, mode, **kwargs)

        with patch(hook, slow_open, create=True):
            token = set_current_workspace(tmp_path)
            try:
                task = asyncio.create_task(tool.execute(params))
            finally:
                reset_current_workspace(token)
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert not task.done()
                if cancelling:
                    for _ in range(2):
                        task.cancel()
                        await asyncio.sleep(0)
                        assert not task.done()
            finally:
                release.set()
            if cancelling:
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert target.read_bytes() == b"notes"
                assert list(tmp_path.iterdir()) == [target]
                return

            result = await task
            assert result.success, result.error
            assert result.metadata["file_path"] == str(target.resolve())
            if reading:
                assert result.output == (
                    "[Binary file - 1 bytes]\nff..."
                    if operation == "binary"
                    else "1\tnotes"
                )
            else:
                assert target.read_bytes() == (b"notesmore" if appending else b"more")
                assert result.metadata["workspace_path"] == str(tmp_path.resolve())

    asyncio.run(scenario())
