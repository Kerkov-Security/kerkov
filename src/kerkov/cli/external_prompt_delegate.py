import asyncio
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Awaitable, Callable, Optional

from pydantic import BaseModel

MAX_PROMPT_BYTES = 100 * 1024

_HEADER = (
    "# Type your prompt below. Lines starting with '#' are ignored.\n"
    "# Save and close the editor to send. Empty content cancels.\n"
)


EditorRunner = Callable[[list[str]], Awaitable[None]]


class EditorUnavailableError(Exception):
    """The front end cannot hand the terminal to an editor right now."""


class _PromptFileError(Exception):
    """A prompt could not be read, with a message for the operator."""


async def run_editor_in_thread(command: list[str]) -> None:
    """Run the editor off the event loop, sharing the caller's terminal."""
    await asyncio.to_thread(subprocess.run, command, check=True)


class LoadPromptFromFileResult(BaseModel):
    success: bool
    prompt: Optional[str] = None
    errorMessage: Optional[str] = None


class ComposePromptResult(BaseModel):
    success: bool
    errorMessage: Optional[str] = None
    prompt: Optional[str] = None


def _resolve_editor() -> list[str]:
    posix = sys.platform != "win32"
    for env_var in ("VISUAL", "EDITOR"):
        value = os.environ.get(env_var)
        if value and value.strip():
            command = shlex.split(value, posix=posix)
            if not command or not command[0].strip():
                raise ValueError("Empty editor command")
            return command

    for candidate in ("vim", "nano"):
        if shutil.which(candidate):
            return [candidate]

    if sys.platform == "win32":
        return ["notepad"]
    return ["vi"]


def _strip_comments(text: str) -> str:
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return "\n".join(lines).strip()


def _read_prompt_text(raw_path: str) -> str:
    try:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            raise _PromptFileError(f"Not a file: {path}")
        with path.open("rb") as stream:
            data = stream.read(MAX_PROMPT_BYTES + 1)
    except (OSError, RuntimeError, ValueError) as exc:
        raise _PromptFileError(
            "Could not read the prompt file. Check the path and permissions."
        ) from exc

    if len(data) > MAX_PROMPT_BYTES:
        raise _PromptFileError(f"Prompt file too large (max {MAX_PROMPT_BYTES} bytes).")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _PromptFileError("File is not valid UTF-8 text.") from exc
    return text.replace("\r\n", "\n").replace("\r", "\n")


class ExternalPromptDelegate:

    def load_prompt_from_file(self, raw_path: str) -> LoadPromptFromFileResult:
        try:
            content = _read_prompt_text(raw_path).strip()
        except _PromptFileError as exc:
            return LoadPromptFromFileResult(success=False, errorMessage=str(exc))

        if not content:
            return LoadPromptFromFileResult(
                success=False,
                errorMessage="File is empty — cancelled.",
            )

        return LoadPromptFromFileResult(
            success=True,
            prompt=content,
        )

    async def compose_prompt(
        self, run_editor: EditorRunner = run_editor_in_thread
    ) -> ComposePromptResult:
        try:
            editor_cmd = _resolve_editor()
        except ValueError:
            return ComposePromptResult(
                success=False,
                errorMessage="Invalid editor command. Check $VISUAL and $EDITOR.",
            )

        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="kerkov-prompt-", suffix=".md")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(_HEADER)

            try:
                await run_editor([*editor_cmd, tmp_path])
            except EditorUnavailableError as exc:
                return ComposePromptResult(success=False, errorMessage=str(exc))
            except (FileNotFoundError, PermissionError):
                return ComposePromptResult(
                    success=False,
                    errorMessage=(
                        f"Editor not found or not executable: {editor_cmd[0]}. "
                        "Set $EDITOR or $VISUAL."
                    ),
                )
            except subprocess.CalledProcessError as exc:
                return ComposePromptResult(
                    success=False,
                    errorMessage=f"Editor exited with error (status {exc.returncode}).",
                )
            except OSError:
                return ComposePromptResult(
                    success=False,
                    errorMessage="Could not start the editor. Check $VISUAL and $EDITOR.",
                )

            text = await asyncio.to_thread(_read_prompt_text, tmp_path)
            return ComposePromptResult(success=True, prompt=_strip_comments(text))
        except _PromptFileError as exc:
            return ComposePromptResult(success=False, errorMessage=str(exc))
        except OSError:
            return ComposePromptResult(
                success=False,
                errorMessage="Could not create the temporary prompt file.",
            )
        finally:
            if tmp_path is not None:
                with suppress(OSError):
                    os.unlink(tmp_path)
