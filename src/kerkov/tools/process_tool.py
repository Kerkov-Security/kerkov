"""
Unified process management tool — manage running/backgrounded exec sessions.

Provides run, list, poll, log, write, send_keys, paste, submit, and kill actions
for interacting with backgrounded sessions started by the exec tool.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Type, Union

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

_INPUT_PARAMS = ("text", "data", "literal", "keys", "hex_bytes")
# The actions `run` performs, with the parameters each takes from it.
_RUN_STEPS = {
    "paste": {"session_id", "text", "bracketed"},
    "submit": {"session_id"},
    "poll": {"session_id", "timeout"},
}
# C-c and Enter: the keys that leave no typed text at any prompt.
_LINE_CLEARING_KEYS = "\x03\r"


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
        """Widen to the action; `kill` and `log` are not the same grant.

        Typed input can be a password, and nothing in the call marks it as one,
        so no rule that would pin it is offered.
        """
        types_input = any(params.get(name) for name in _INPUT_PARAMS)
        return ApprovalScope.keeping(
            params, ("action",), volatile=("timeout",), offers_exact=not types_input
        )

    def implied_calls(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """`run` pastes, submits and polls, so denying any of them must stop it."""
        if params.get("action") != "run":
            return []
        return [
            {"action": action, **{k: v for k, v in params.items() if k in names}}
            for action, names in _RUN_STEPS.items()
        ]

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
            return await self._handle_write(params, runningSession)
        elif params.action == "send_keys":
            return await self._handle_send_keys(params, runningSession)
        elif params.action == "paste":
            return await self._handle_paste(params, runningSession)
        elif params.action == "submit":
            return await self._handle_submit(params, runningSession)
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

        payload = _paste_payload(params, session)
        if not payload:
            return ToolResult(success=False, output="", error="No paste text provided.")

        sent_at_chars = session.total_output_chars
        # One send, so nobody else's input lands between the text and Enter.
        rejected = await self._type(session, payload, "\r")
        if rejected is not None:
            return rejected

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
                text = (
                    strip_ansi(finishedSession.tail)
                    if finishedSession.tail
                    else "(no output recorded)"
                )
                return _exit_result(text, finishedSession.status, finishedSession)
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

        finished = self.registry.get_finished_session(session.id)
        if finished is not None:
            return _exit_result(output, finished.status, session)
        exited_cleanly = session.exit_code == 0 and session.exit_signal is None
        status = "completed" if exited_cleanly else "failed"
        self.registry.mark_exited(
            session,
            session.exit_code,
            session.exit_signal,
            status,
            output_incomplete=session.output_incomplete,
        )
        return _exit_result(output, status, session)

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

        session = runningSession or finishedSession

        return ToolResult(
            success=True,
            output=_with_incomplete_note(text + tail_note, session.output_incomplete),
            metadata={
                "status": "running" if runningSession else finishedSession.status,
                "session_id": sid,
                "total_lines": total_lines,
                "truncated": session.truncated,
                "output_incomplete": session.output_incomplete,
            },
        )

    async def _type(
        self,
        session: ProcessSession,
        *parts: str,
        clears_line: bool = False,
        eof: bool = False,
    ) -> Optional[ToolResult]:
        """Send input in order; return an error if the session did not accept it all."""
        stdin = session.stdin
        assert stdin is not None
        if await stdin.send(*parts, clears_line=clears_line, eof=eof):
            return None
        if stdin.holds_unsent_text:
            error = (
                f"An interrupted call left unsent text at session {session.id}'s "
                "prompt, and this would be joined to it. Clear it with send_keys C-c "
                "on its own, or send it with submit, then retry."
            )
        else:
            error = (
                f"Session {session.id} stopped accepting input before everything "
                "was sent. Use poll or log to check its state."
            )
        return ToolResult(success=False, output="", error=error)

    async def _handle_write(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        assert session is not None
        data = params.data or ""
        rejected = await self._type(session, data, eof=params.eof)
        if rejected is not None:
            return rejected

        return ToolResult(
            success=True,
            output=(
                f"Wrote {len(data)} bytes to session {params.session_id}"
                + (" (stdin closed)" if params.eof else "")
            ),
            metadata={"status": "running", "session_id": params.session_id},
        )

    async def _handle_send_keys(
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

        assert session is not None
        clears_line = not encoding.data.strip(_LINE_CLEARING_KEYS)
        rejected = await self._type(session, encoding.data, clears_line=clears_line)
        if rejected is not None:
            return rejected

        text = f"Sent {len(encoding.data)} bytes to session {params.session_id}."
        if encoding.warnings:
            text += "\nWarnings:\n- " + "\n- ".join(encoding.warnings)

        return ToolResult(
            success=True,
            output=text,
            metadata={"status": "running", "session_id": params.session_id},
        )

    async def _handle_paste(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        assert session is not None
        payload = _paste_payload(params, session)
        if not payload:
            return ToolResult(success=False, output="", error="No paste text provided.")

        rejected = await self._type(session, payload)
        if rejected is not None:
            return rejected

        return ToolResult(
            success=True,
            output=f"Pasted {len(params.text or '')} chars to session {params.session_id}.",
            metadata={"status": "running", "session_id": params.session_id},
        )

    async def _handle_submit(
        self,
        params: ProcessToolParams,
        session: Optional[ProcessSession],
    ) -> ToolResult:
        result = _resolve_writable_stdin(session, params.session_id)
        if result is not None:
            return result

        assert session is not None
        rejected = await self._type(session, "\r", clears_line=True)
        if rejected is not None:
            return rejected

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


def _paste_payload(params: ProcessToolParams, session: ProcessSession) -> str:
    """The text as the terminal should receive it; empty when there is none."""
    if not params.text:
        return ""
    bracketed = params.bracketed
    if bracketed is None:
        bracketed = (
            isinstance(session.stdin, PtyAdapterStdin)
            and session.stdin.bracketed_paste_enabled
        )
    return encode_paste(params.text, bracketed)


def _exit_result(
    text: str, status: str, session: Union[ProcessSession, FinishedSession]
) -> ToolResult:
    """Report an ended session; a missing exit code stays unknown."""
    if session.exit_signal is not None:
        ending = f"Process exited with signal {session.exit_signal}."
    elif session.exit_code is not None:
        ending = f"Process exited with code {session.exit_code}."
    elif status == "killed":
        ending = "Process was killed."
    else:
        ending = "Process exited with an unknown status."
    return ToolResult(
        success=True,
        output=_with_incomplete_note(f"{text}\n\n{ending}", session.output_incomplete),
        metadata={
            "status": status,
            "session_id": session.id,
            "exit_code": session.exit_code,
            "output_incomplete": session.output_incomplete,
        },
    )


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
