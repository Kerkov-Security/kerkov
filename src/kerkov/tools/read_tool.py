import asyncio
import os
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.knowledge_base.file_reads import FileRead
from kerkov.core.run_workspace import resolve_file_path
from kerkov.core.tool_call_context import current_tool_call
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.text_pages import (
    file_read_budget,
    markdown_sections,
    page_text,
    split_lines,
)


class ReadToolParams(ToolParams):
    file_path: str = Field(description="File to read")
    max_size: Optional[int] = Field(
        default=None, description="File size limit in bytes (default: 10MB)"
    )
    start_line: Optional[int] = Field(default=None)
    end_line: Optional[int] = Field(default=None)
    char_offset: Optional[int] = Field(
        default=None,
        description="Continue inside a very long line, as the last part said",
    )


class ReadTool(BaseTool):
    """Read content from files."""

    # Max file size to read (10 MB)
    MAX_FILE_SIZE = 10 * 1024 * 1024

    def __init__(self, config: Optional[ConfigManager] = None):
        self._config = config
        super().__init__(
            name="read",
            description=(
                "Read a text file with line numbers. Relative paths resolve in the "
                "engagement workspace; absolute paths are used as given. A long file "
                "comes in parts marked PARTIAL."
            ),
        )

    def get_params_class(self):
        return ReadToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the directory holding the file."""
        return ApprovalScope.parent_directory(
            params,
            "file_path",
            volatile=("max_size", "start_line", "end_line", "char_offset"),
        )

    def validate_params(self, toolParams: ReadToolParams) -> Optional[str]:
        """
        Validate read tool parameters.

        Args:
            toolParams: Parameters to validate

        Returns:
            None if parameters are valid, an error message otherwise
        """
        if not toolParams.file_path.strip():
            return "File path must not be empty"

        if toolParams.max_size is not None and toolParams.max_size <= 0:
            return "Max file size must be greater than 0"

        start, end = toolParams.start_line, toolParams.end_line
        if start is not None and start < 1:
            return "start_line must be 1 or greater"
        if end is not None and end < (start or 1):
            return "end_line must not come before start_line"
        if toolParams.char_offset is not None:
            if toolParams.char_offset < 0:
                return "char_offset must be 0 or greater"
            if start is not None or end is not None:
                return "Use char_offset or start_line and end_line, not both"

        return None

    async def run(self, toolParams: ReadToolParams) -> ToolResult:
        return await asyncio.to_thread(self._read, toolParams)

    def _read(self, toolParams: ReadToolParams) -> ToolResult:
        try:
            path = self._resolve_read_path(toolParams.file_path)

            if not path.exists():
                return ToolResult(
                    success=False,
                    output="",
                    error=f"File not found: {toolParams.file_path}",
                    metadata={"file_path": str(path)},
                )

            if not path.is_file():
                return ToolResult(
                    success=False,
                    output="",
                    error=f"Not a file: {toolParams.file_path}",
                    metadata={"file_path": str(path)},
                )

            stat = path.stat()
            file_size = stat.st_size

            size_limit = (
                toolParams.max_size
                if toolParams.max_size is not None
                else self.MAX_FILE_SIZE
            )
            if file_size > size_limit:
                return ToolResult(
                    success=False,
                    output="",
                    error=f"File too large: {file_size} bytes (max: {size_limit} bytes)",
                    metadata={"file_path": str(path), "file_size": file_size},
                )

            with open(path, "r", encoding="utf-8") as f:
                content = f.read()

            metadata = {
                "file_path": str(path),
                "file_size": file_size,
                "encoding": "utf-8",
            }
            return self._page(path, content, toolParams, metadata, stat)

        except UnicodeDecodeError:
            try:
                path = self._resolve_read_path(toolParams.file_path)
                with open(path, "rb") as f:
                    content = f.read()
                return ToolResult(
                    success=True,
                    output=f"[Binary file - {len(content)} bytes]\n{content[:500].hex()}...",
                    error=None,
                    metadata={
                        "file_path": str(path),
                        "file_size": len(content),
                        "encoding": "binary",
                    },
                )
            except Exception as e:
                return ToolResult(
                    success=False,
                    output="",
                    error=f"Error reading binary file: {str(e)}",
                    metadata={"file_path": toolParams.file_path},
                )
        except PermissionError:
            return ToolResult(
                success=False,
                output="",
                error=f"Permission denied: Cannot read {toolParams.file_path}",
                metadata={"file_path": toolParams.file_path},
            )
        except OSError as e:
            return ToolResult(
                success=False,
                output="",
                error=f"OS error: {str(e)}",
                metadata={"file_path": toolParams.file_path},
            )
        except Exception as e:
            return ToolResult(
                success=False,
                output="",
                error=f"Read error: {str(e)}",
                metadata={"file_path": toolParams.file_path},
            )

    def _page(
        self,
        path: Path,
        content: str,
        params: ReadToolParams,
        metadata: Dict[str, Any],
        stat: os.stat_result,
    ) -> ToolResult:
        """The lines asked for, numbered; history keeps all of them."""
        start, total = params.start_line or 1, len(split_lines(content))
        problem = None
        if start > total:
            problem = f"start_line {start} is past the end of the file ({total} lines)"
        elif params.char_offset and params.char_offset >= len(content):
            problem = (
                f"char_offset {params.char_offset} is past the end of the file "
                f"({len(content)} characters)"
            )
        if problem is not None:
            return ToolResult(
                success=False,
                output="",
                error=problem,
                metadata={**metadata, "total_lines": total},
            )
        page = page_text(
            content,
            max_bytes=file_read_budget(self._config or get_config()),
            start_line=start,
            end_line=params.end_line,
            char_offset=params.char_offset,
            sections=markdown_sections(content) if path.suffix == ".md" else [],
        )
        current_tool_call().file_reads.append(
            FileRead(
                path=str(path),
                start=page.start,
                end=page.end,
                total=len(content),
                first_line=page.first_line,
                last_line=page.last_line,
                total_lines=page.total_lines,
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
            )
        )
        if not content:
            return ToolResult(success=True, output="", metadata=metadata)
        return ToolResult(
            success=True,
            output=page.output,
            metadata={
                **metadata,
                "first_line": page.first_line,
                "last_line": page.last_line,
                "total_lines": page.total_lines,
            },
        )

    def _resolve_read_path(self, file_path: str) -> Path:
        return resolve_file_path(file_path)
