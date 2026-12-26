import asyncio
import os
import secrets
import stat
from contextlib import suppress
from pathlib import Path
from threading import Event
from typing import Any, Dict, Optional

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.run_workspace import get_current_workspace, resolve_file_path
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


def _overwrite(path: Path, content: str, cancelled: Event) -> int:
    """Publish the complete replacement and return its size in bytes."""
    try:
        current = path.stat()
    except FileNotFoundError:
        current = None
    if current is not None:
        if not stat.S_ISREG(current.st_mode):
            raise OSError(f"Not a regular file: {path}")
        # Replacing a directory entry alone wouldn't check write access to the file.
        os.close(os.open(path, os.O_WRONLY))

    temporary = path.with_name(f".kerkov-write-{secrets.token_hex(12)}")
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600 if current is not None else 0o666,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            stream.write(content)
            stream.flush()
            staged = os.fstat(stream.fileno())
            if current is not None and os.name != "nt":
                if (staged.st_uid, staged.st_gid) != (current.st_uid, current.st_gid):
                    try:
                        os.fchown(stream.fileno(), current.st_uid, current.st_gid)
                    except PermissionError as exc:
                        raise OSError(
                            f"Cannot preserve owner and group of {path}. "
                            "The original file is unchanged."
                        ) from exc
                os.fchmod(stream.fileno(), current.st_mode & 0o777)
        if cancelled.is_set():
            raise asyncio.CancelledError
        os.replace(temporary, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    return staged.st_size


class WriteToolParams(ToolParams):
    file_path: str = Field(description="Path to the file to write")
    content: str = Field(description="Content to write to the file")
    append: Optional[bool] = Field(
        default=None,
        description="If true, append to file instead of overwriting (optional, default false)",
    )


class WriteTool(BaseTool):
    """Write content to files with."""

    def __init__(self, *, write_tool_enabled: bool = False) -> None:
        super().__init__(
            name="write",
            description=(
                "Write content to a file. Relative paths are written under the "
                "active engagement workspace by default; absolute paths are "
                "honored as explicit user paths. Can create new files or "
                "overwrite existing ones. Use 'append' parameter to append to "
                "existing files instead of overwriting."
            ),
        )
        self.write_tool_enabled = write_tool_enabled

    def get_params_class(self):
        return WriteToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the directory holding the file; never carry the payload.

        `content` is volatile because a rule pinned to one body would never
        match again, and because writing it out would copy whatever the file
        held — a key, a token — into the rules file in cleartext.
        """
        return ApprovalScope.parent_directory(
            params, "file_path", volatile=("content",)
        )

    def validate_params(self, toolParams: WriteToolParams) -> Optional[str]:
        if not toolParams.file_path.strip():
            return "File path must not be empty"

        if not toolParams.content.strip():
            return "Content to write must not be empty"

        return None

    async def run(self, toolParams: WriteToolParams) -> ToolResult:
        if not self.write_tool_enabled:
            return ToolResult(
                success=False,
                output="",
                error=(
                    "The write tool is disabled. Set WRITE_TOOL_ENABLED=true "
                    "to enable the write tool."
                ),
            )

        cancelled = Event()
        worker = asyncio.create_task(
            asyncio.to_thread(self._write, toolParams, cancelled)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # A thread cannot be interrupted. Settle it before the caller switches
            # workspace, even if another cancellation arrives during cleanup.
            cancelled.set()
            while not worker.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(worker)
            raise

    def _write(self, toolParams: WriteToolParams, cancelled: Event) -> ToolResult:
        try:
            file_path = toolParams.file_path
            path = self._resolve_write_path(file_path)
            if cancelled.is_set():
                raise asyncio.CancelledError
            path.parent.mkdir(parents=True, exist_ok=True)

            mode = "a" if toolParams.append else "w"
            if toolParams.append:
                with open(path, "a", encoding="utf-8") as f:
                    if cancelled.is_set():
                        raise asyncio.CancelledError
                    f.write(toolParams.content)
                file_size = path.stat().st_size
            else:
                file_size = _overwrite(path, toolParams.content, cancelled)

            workspace = get_current_workspace()
            action = "appended to" if toolParams.append else "written to"
            return ToolResult(
                success=True,
                output=f"Successfully {action} {file_path} ({file_size} bytes)",
                error=None,
                metadata={
                    "file_path": str(path),
                    "workspace_path": str(workspace) if workspace else None,
                    "file_size": file_size,
                    "mode": mode,
                },
            )

        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot write to {file_path}",
                metadata={"file_path": file_path},
            )
        except OSError as e:
            return ToolResult(
                success=False,
                output="",
                error=f"OS error: {str(e)}",
                metadata={"file_path": file_path},
            )
        except Exception as e:
            return ToolResult(
                success=False,
                output="",
                error=f"Write error: {str(e)}",
                metadata={"file_path": file_path},
            )

    def _resolve_write_path(self, file_path: str) -> Path:
        return resolve_file_path(file_path)

    def _is_absolute_path_outside_workspace(self, file_path: str) -> bool:
        requested = Path(file_path).expanduser()
        if not requested.is_absolute():
            return False

        workspace = get_current_workspace()
        if workspace is None:
            return False

        try:
            requested.resolve().relative_to(workspace.resolve())
        except ValueError:
            return True
        return False
