import asyncio
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.run_workspace import resolve_file_path
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult
from kerkov.tools.text_pages import markdown_sections, page_text


class ReadToolParams(ToolParams):
    file_path: str = Field(description="Path to the file to read")
    max_size: Optional[int] = Field(
        default=None,
        description="Maximum file size to read in bytes (optional, default: 10MB)",
    )
    offset: Optional[int] = Field(
        default=None,
        description=(
            "Read a long text file in parts, from this character. Start at 0, then "
            "use an offset the previous part gave"
        ),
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
                "Read content from a file. Relative paths are resolved from the "
                "active engagement workspace when one exists; absolute paths are "
                "honored as explicit user paths. Returns the file contents as "
                "text. Has a maximum file size limit of 10MB for safety."
            ),
        )

    def get_params_class(self):
        return ReadToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the directory holding the file."""
        return ApprovalScope.parent_directory(
            params, "file_path", volatile=("max_size", "offset")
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

        if toolParams.offset is not None and toolParams.offset < 0:
            return "Offset must be 0 or greater"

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

            file_size = path.stat().st_size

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
            if toolParams.offset is not None:
                return self._page(path, content, toolParams.offset, metadata)
            return ToolResult(
                success=True, output=content, error=None, metadata=metadata
            )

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
        self, path: Path, content: str, offset: int, metadata: Dict[str, Any]
    ) -> ToolResult:
        """One part of a file, small enough that history keeps all of it."""
        total = len(content)
        metadata = {**metadata, "total_chars": total, "next_offset": total}
        if offset and offset >= total:
            return ToolResult(
                success=False,
                output="",
                error=f"Offset {offset} is past the end of the file ({total} characters)",
                metadata={**metadata, "next_offset": None},
            )
        config = self._config or get_config()
        header = repr(metadata)
        page = page_text(
            content,
            offset,
            max_chars=config.tool_output_max_chars - len(header),
            max_bytes=config.kb_clip_threshold_bytes - len(header.encode("utf-8")),
            sections=markdown_sections(content) if path.suffix == ".md" else [],
        )
        return ToolResult(
            success=True,
            output=page.output,
            error=None,
            metadata={**metadata, "next_offset": page.next_offset},
        )

    def _resolve_read_path(self, file_path: str) -> Path:
        return resolve_file_path(file_path)
