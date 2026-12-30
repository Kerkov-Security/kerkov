"""
Unified process management tool — manage running/backgrounded exec sessions.

Provides run, list, poll, log, write, send_keys, paste, submit, and kill actions
for interacting with backgrounded sessions started by the exec tool.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Type

from pydantic import Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.process.ansi_strip import strip_ansi
from kerkov.core.process.key_encoder import (
    KeyEncodingRequest,
    encode_key_sequence,
    encode_paste,
)
from kerkov.core.process.kill_tree import kill_process_tree
from kerkov.core.process.pty_adapter import PtyAdapterStdin
from kerkov.core.process.session_registry import (
    OUTPUT_INCOMPLETE_NOTE,
    FinishedSession,
    ProcessSession,
    SessionRegistry,
    get_session_registry,
)
from kerkov.core.process.supervisor import ProcessSupervisor, get_process_supervisor
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult

DEFAULT_LOG_TAIL_LINES = 200
MAX_POLL_WAIT_MS = 120_000
DEFAULT_RUN_WAIT_MS = 10_000
OUTPUT_QUIET_SECONDS = 0.5
_WAIT_STEP_SECONDS = 0.05

STILL_RUNNING = "Process still running."


class ProcessToolParams(ToolParams):
    action: str = Field(
        description="run, list, poll, log, paste, submit, write, send_keys or kill"
    )
    session_id: Optional[str] = Field(
        default=None, description="Required for every action except list."
    )
    data: Optional[str] = Field(
        default=None, description="write: raw stdin data for a pipe session."
    )
    keys: Optional[list[str]] = Field(
        default=None,
        description=(
            "send_keys: key tokens such as 'C-c', 'Up', 'Tab', 'S-Tab', "
            "'Escape', 'M-x' or 'F1'."
        ),
    )
    hex_bytes: Optional[list[str]] = Field(
        default=None, description="send_keys: hex bytes, e.g. ['0x04']."
    )
    literal: Optional[str] = Field(
        default=None, description="send_keys: a literal string."
    )
    text: Optional[str] = Field(
        default=None, description="run, paste: one or more lines of text."
    )
    bracketed: Optional[bool] = Field(
        default=None,
        description=(
            "run, paste: override the detected bracketed-paste mode. Retry with "
            "false if a password prompt rejects it."
        ),
    )
    eof: bool = Field(default=False, description="write: close stdin afterwards.")
    offset: Optional[int] = Field(default=None, description="log: first line.")
    limit: Optional[int] = Field(default=None, description="log: number of lines.")
    timeout: Optional[int] = Field(
        default=None,
        description=(
            "run, poll: most milliseconds to wait for output to settle. "
            f"run defaults to {DEFAULT_RUN_WAIT_MS}."
        ),
    )


class ProcessTool(BaseTool):
    """
    Manage running/backgrounded exec sessions.

    Actions: run, list, poll, log, write, send_keys, paste, submit, kill.
    """

    def __init__(
        self,
        *,
        registry: Optional[SessionRegistry] = None,
        supervisor: Optional[ProcessSupervisor] = None,
    ):
        super().__init__(
            name="process",
            description=(
                "Drive the sessions and daemons `exec` started. Actions: run "
                "(type a command, press Enter and return its output; prefer it); "
                "list; poll (new output, optionally waiting); log (full history, "
                "paged); paste (type text only); submit (press Enter); write (raw "
                "stdin, pipe sessions only); send_keys (control and special keys "
                "only, never text); kill."
            ),
        )
        self.registry = registry or get_session_registry()
        self.supervisor = supervisor or get_process_supervisor()

    def get_params_class(self) -> Type[ToolParams]:
        return ProcessToolParams

    def approval_scope(self, params: Dict[str, Any]) -> ApprovalScope:
        """Widen to the action; `kill` and `log` are not the same grant."""
        return ApprovalScope.keeping(params, ("action",), volatile=("timeout",))

    def implied_calls(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """`run` pastes and submits, so denying either must also stop it."""
        if params.get("action") != "run":
            return []
        return [{**params, "action": action} for action in ("paste", "submit")]

    def validate_params(self, params: ProcessToolParams) -> Optional[str]:
        valid_actions = {
            "run",
            "list",
            "poll",
            "log",
            "write",
            "send_keys",
            "paste",
            "submit",
            "kill",
        }
        if params.action not in valid_actions:
            return (
                f"Unknown action '{params.action}'. "
                f"Must be one of: {', '.join(sorted(valid_actions))}"
            )
        if params.action != "list" and not params.session_id:
            return "session_id is required for all actions except list"
        return None

    async def run(self, params: ProcessToolParams) -> ToolResult:
        if params.action == "list":
            return self._handle_list()

        runningSession = self.registry.get_session(params.session_id)  # type: ignore[arg-type]
        finishedSession = self.registry.get_finished_session(params.session_id)  # type: ignore[arg-type]

        if params.action == "run":
            return await self._handle_run(params, runningSession, finishedSession)
        elif params.action == "poll":
            return await self._handle_poll(params, runningSession, finishedSession)
        elif params.action == "log":
            return self._handle_log(params, runningSession, finishedSession)
        elif params.action == "write":
            return self._handle_write(params, runningSession)
        elif params.action == "send_keys":
            return self._handle_send_keys(params, runningSession)
        elif params.action == "paste":
            return self._handle_paste(params, runningSession)
        elif params.action == "submit":
            return self._handle_submit(params, runningSession)
        elif params.action == "kill":
            return self._handle_kill(params, runningSession)

        return ToolResult(
            success=False, output="", error=f"Unknown action: {params.action}"
        )

    # --- Action handlers ---

    def _handle_list(self) -> ToolResult:
        running = self.registry.list_running_sessions()
        finished = self.registry.list_finished_sessions()

        lines: list[str] = []
        for s in running:
            runtime_s = time.time() - s.started_at
            lines.append(
                f"{s.id}  running   {_format_duration(runtime_s)}  "
                f"pid={s.pid or 'n/a'}  {_truncate(s.command, 80)}"
            )
        for s in finished:
            runtime_s = s.ended_at - s.started_at
            status = s.status.ljust(9)
            lines.append(
                f"{s.id}  {status}  {_format_duration(runtime_s)}  "
                f"{_truncate(s.command, 80)}"
            )

        return ToolResult(
            success=True,
            output="\n".join(lines) if lines else "No running or recent sessions.",
            metadata={"running_count": len(running), "finished_count": len(finished)},
        )

    async def _handle_run(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
        finishedSession: Optional[FinishedSession],
    ) -> ToolResult:
        sid = params.session_id
        if session is None and finishedSession is not None:
            return ToolResult(
                success=False,
                output="",
                error=f"Session {sid} has already ended. Use poll or log to read it.",
            )
        unwritable = _resolve_writable_stdin(session, sid)
        if unwritable is not None:
            return unwritable
        assert session is not None
        if session.screen is None:
            return ToolResult(
                success=False,
                output="",
                error=(
                    f"Session {sid} is not an interactive terminal session, so "
                    "run cannot drive it. Use write for a pipe session."
                ),
            )

        sent_at_chars = session.total_output_chars
        pasted = self._handle_paste(params, session)
        if not pasted.success:
            return pasted
        self._handle_submit(params, session)

        wait_ms = (
            DEFAULT_RUN_WAIT_MS
            if params.timeout is None
            else _resolve_poll_wait_ms(params.timeout)
        )
        status_line = await self._wait_for_output(session, wait_ms, sent_at_chars)
        return self._report_new_output(session, status_line)

    async def _handle_poll(
        self,
        params: ProcessToolParams,
        runningSession: Optional[ProcessSession],
        finishedSession: Optional[FinishedSession],
    ) -> ToolResult:
        sid = params.session_id

        if runningSession is None:
            if finishedSession is not None:
                exit_label = (
                    f"signal {finishedSession.exit_signal}"
                    if finishedSession.exit_signal
                    else f"code {finishedSession.exit_code or 0}"
                )
                text = (
                    strip_ansi(finishedSession.tail)
                    if finishedSession.tail
                    else "(no output recorded)"
                )
                return ToolResult(
                    success=True,
                    output=_with_incomplete_note(
                        f"{text}\n\nProcess exited with {exit_label}.",
                        finishedSession.output_incomplete,
                    ),
                    metadata={
                        "status": finishedSession.status,
                        "session_id": sid,
                        "exit_code": finishedSession.exit_code,
                        "output_incomplete": finishedSession.output_incomplete,
                    },
                )
            return ToolResult(
                success=False, output="", error=f"No session found for {sid}"
            )

        if not runningSession.backgrounded:
            return ToolResult(
                success=False, output="", error=f"Session {sid} is not backgrounded."
            )

        status_line = await self._wait_for_output(
            runningSession,
            _resolve_poll_wait_ms(params.timeout),
            runningSession.read_output_chars,
        )
        return self._report_new_output(runningSession, status_line)

    async def _wait_for_output(
        self, session: ProcessSession, wait_ms: int, since_chars: int
    ) -> str:
        """Wait for exit or settled output; return the line describing a live process.

        Settling is a guess, so the line never says the command finished.
        """
        if wait_ms <= 0:
            return STILL_RUNNING
        deadline = time.monotonic() + wait_ms / 1000.0
        while not session.exited:
            if self.registry.output_settled(session, since_chars, OUTPUT_QUIET_SECONDS):
                return f"{STILL_RUNNING} Its output settled, probably at a prompt."
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(_WAIT_STEP_SECONDS, remaining))
        return (
            f"{STILL_RUNNING} Stopped waiting after {wait_ms} ms; poll for any "
            "further output."
        )

    def _report_new_output(
        self, session: ProcessSession, status_line: str
    ) -> ToolResult:
        """Drain the session's new output and report it with its exit or status."""
        output = self.registry.drain_display(session) or "(no new output)"
        if not session.exited:
            return ToolResult(
                success=True,
                output=f"{output}\n\n{status_line}",
                metadata={"status": "running", "session_id": session.id},
            )

        exit_code = session.exit_code if session.exit_code is not None else 0
        exit_signal = session.exit_signal
        status_str = "completed" if exit_code == 0 and exit_signal is None else "failed"
        self.registry.mark_exited(
            session, session.exit_code, session.exit_signal, status_str
        )
        exit_label = f"signal {exit_signal}" if exit_signal else f"code {exit_code}"
        return ToolResult(
            success=True,
            output=_with_incomplete_note(
                f"{output}\n\nProcess exited with {exit_label}.",
                session.output_incomplete,
            ),
            metadata={
                "status": status_str,
                "session_id": session.id,
                "exit_code": exit_code,
                "output_incomplete": session.output_incomplete,
            },
        )

    def _handle_log(
        self,
        params: ProcessToolParams,
        runningSession: Optional[ProcessSession],
        finishedSession: Optional[FinishedSession],
    ) -> ToolResult:
        sid = params.session_id

        if not (runningSession or finishedSession):
            return ToolResult(
                success=False, output="", error=f"No session found for {sid}"
            )

        if runningSession and not runningSession.backgrounded:
            return ToolResult(
                success=False,
                output="",
                error=f"Session {sid} is not backgrounded.",
            )

        if runningSession and runningSession.screen is not None:
            aggregated = runningSession.screen.render_full()
        elif runningSession:
            aggregated = runningSession.aggregated
        else:
            aggregated = finishedSession.aggregated
        lines = aggregated.split("\n") if aggregated else []
        total_lines = len(lines)

        # Apply pagination
        offset = params.offset or 0
        limit = params.limit
        using_default_tail = offset == 0 and limit is None

        if using_default_tail:
            # Default: show last N lines
            display_lines = lines[-DEFAULT_LOG_TAIL_LINES:]
        else:
            end = offset + limit if limit else len(lines)
            display_lines = lines[offset:end]

        text = "\n".join(display_lines) or "(no output yet)"

        tail_note = ""
        if using_default_tail and total_lines > DEFAULT_LOG_TAIL_LINES:
            tail_note = (
                f"\n\n[showing last {DEFAULT_LOG_TAIL_LINES} of "
                f"{total_lines} lines; pass offset/limit to page]"
            )

        is_exited = runningSession.exited if runningSession else True
        session = runningSession or finishedSession

        return ToolResult(
            success=True,
            output=_with_incomplete_note(text + tail_note, session.output_incomplete),
            metadata={
                "status": "completed" if is_exited else "running",
                "session_id": sid,
                "total_lines": total_lines,
                "truncated": session.truncated,
                "output_incomplete": session.output_incomplete,
            },
        )

    def _handle_write(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        data = params.data or ""
        session.stdin.write(data)  # type: ignore[union-attr]

        if params.eof:
            session.stdin.close()  # type: ignore[union-attr]

        return ToolResult(
            success=True,
            output=(
                f"Wrote {len(data)} bytes to session {params.session_id}"
                + (" (stdin closed)" if params.eof else "")
            ),
            metadata={"status": "running", "session_id": params.session_id},
        )

    def _handle_send_keys(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        encoding = encode_key_sequence(
            KeyEncodingRequest(
                keys=params.keys,
                hex_bytes=params.hex_bytes,
                literal=params.literal,
            )
        )
        if not encoding.data:
            return ToolResult(success=False, output="", error="No key data provided.")

        session.stdin.write(encoding.data)  # type: ignore[union-attr]

        text = f"Sent {len(encoding.data)} bytes to session {params.session_id}."
        if encoding.warnings:
            text += "\nWarnings:\n- " + "\n- ".join(encoding.warnings)

        return ToolResult(
            success=True,
            output=text,
            metadata={"status": "running", "session_id": params.session_id},
        )

    def _handle_paste(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        if not params.text:
            return ToolResult(
                success=False,
                output="",
                error="No paste text provided.",
            )

        use_bracketed = False
        if params.bracketed is not None:
            use_bracketed = params.bracketed
        elif isinstance(session.stdin, PtyAdapterStdin):
            use_bracketed = session.stdin.bracketed_paste_enabled
        else:
            use_bracketed = False
        payload = encode_paste(params.text or "", use_bracketed)
        if not payload:
            return ToolResult(success=False, output="", error="No paste text provided.")

        session.stdin.write(payload)  # type: ignore[union-attr]

        return ToolResult(
            success=True,
            output=f"Pasted {len(params.text or '')} chars to session {params.session_id}.",
            metadata={"status": "running", "session_id": params.session_id},
        )

    def _handle_submit(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        session.stdin.write("\r")  # type: ignore[union-attr]

        return ToolResult(
            success=True,
            output=f"Submitted session {params.session_id} (sent CR).",
            metadata={"status": "running", "session_id": params.session_id},
        )

    def _handle_kill(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        sid = params.session_id
        if session is None:
            return ToolResult(
                success=False, output="", error=f"No active session found for {sid}"
            )
        if not session.backgrounded:
            return ToolResult(
                success=False, output="", error=f"Session {sid} is not backgrounded."
            )

        supervisor = self.supervisor
        active_run = supervisor.get_active(sid)

        if active_run is not None:
            supervisor.cancel(sid)
            return ToolResult(
                success=True,
                output=f"Termination requested for session {sid}.",
                metadata={"status": "killed", "session_id": sid},
            )

        # Fallback: direct kill via pid
        pid = session.pid
        if pid is not None and pid > 0:
            kill_process_tree(pid)
            self.registry.mark_exited(session, None, 9, "killed")
            return ToolResult(
                success=True,
                output=f"Killed session {sid}.",
                metadata={"status": "killed", "session_id": sid},
            )

        return ToolResult(
            success=False,
            output="",
            error=f"Unable to terminate session {sid}: no active run or process ID.",
        )


# --- Helpers ---


def _resolve_writable_stdin(
    session: Optional[ProcessSession], session_id: Optional[str]
) -> Optional[ToolResult]:
    """
    Validate that the session exists, is backgrounded, and has writable stdin.
    Returns a ToolResult error if validation fails, None if all good.
    """
    if session is None:
        return ToolResult(
            success=False,
            output="",
            error=f"No active session found for {session_id}",
        )
    if not session.backgrounded:
        return ToolResult(
            success=False,
            output="",
            error=f"Session {session_id} is not backgrounded.",
        )
    if session.stdin is None:
        return ToolResult(
            success=False,
            output="",
            error=f"Session {session_id} stdin is not writable.",
        )
    return None


def _resolve_poll_wait_ms(value: Optional[int]) -> int:
    if value is None:
        return 0
    if isinstance(value, int) and 0 <= value <= MAX_POLL_WAIT_MS:
        return value
    return max(0, min(MAX_POLL_WAIT_MS, int(value)))


def _with_incomplete_note(text: str, output_incomplete: bool) -> str:
    return f"{text}\n\n{OUTPUT_INCOMPLETE_NOTE}" if output_incomplete else text


def _format_duration(seconds: float) -> str:
    """Format seconds into a compact human-readable string."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes = seconds / 60
    if minutes < 60:
        return f"{minutes:.0f}m"
    hours = minutes / 60
    return f"{hours:.1f}h"


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 1] + "…"
