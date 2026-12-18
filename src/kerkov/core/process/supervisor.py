"""
Process supervisor — orchestrates spawning, timeouts, and lifecycle.

Picks the appropriate adapter (PTY or child), enforces an overall
wall-clock timeout and an optional no-output idle timeout, handles
PTY→child fallback on spawn failure, answers and strips terminal queries
in PTY output, and returns ManagedRun handles.

The idle timeout is opt-in (the caller passes `no_output_timeout_ms`) so
modes that go quiet on purpose — daemons like openvpn, interactive
sessions that wait for the user — can leave it off without the supervisor
fighting them.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
import uuid
from typing import Awaitable, Callable, Optional

from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.process.adapter_interface import (
    KillMode,
    ManagedRun,
    ProcessAdapter,
    RunExit,
    TerminationReason,
    WaitResult,
)
from kerkov.core.process.child_adapter import ChildAdapter
from kerkov.core.process.kill_tree import force_kill_process_tree, process_tree_alive
from kerkov.core.process.pty_adapter import PtyAdapter
from kerkov.core.process.session_registry import (
    DEFAULT_MAX_OUTPUT_CHARS,
    _cap_pending_buffer,
)

logger = get_logger("ProcessSupervisor")

# How long `shutdown()` waits for cancelled runs to be reaped before returning.
# Shared across every run, so quitting never scales with how many are live.
SHUTDOWN_GRACE_SECONDS = 2.0
# After the grace window, how long `shutdown()` waits for force-killed trees to go.
SHUTDOWN_FORCE_KILL_SECONDS = 1.0
_SHUTDOWN_POLL_SECONDS = 0.05

# Cursor position (DSR) and primary device attributes (DA1) queries. Nothing
# downstream is a terminal, and an unanswered query stalls the child: ConPTY
# sends DA1 at startup and holds the command ~3s waiting for the reply.
TERMINAL_QUERY_PATTERN = re.compile(r"\x1b\[(?:\??6n|0?c)")
CURSOR_POSITION_REPORT = "\x1b[1;1R"
# A VT101 with no options, so the reply advertises no optional capability.
DEVICE_ATTRIBUTES_REPORT = "\x1b[?1;0c"


def answer_terminal_queries(text: str) -> tuple[str, list[str]]:
    """Strip terminal queries from PTY output; return the text and their replies."""
    replies = [
        CURSOR_POSITION_REPORT if query.endswith("n") else DEVICE_ATTRIBUTES_REPORT
        for query in TERMINAL_QUERY_PATTERN.findall(text)
    ]
    if not replies:
        return text, []
    return TERMINAL_QUERY_PATTERN.sub("", text), replies


_TERMINAL_QUERIES = ("\x1b[6n", "\x1b[?6n", "\x1b[c", "\x1b[0c")
_PARTIAL_QUERIES = frozenset(
    query[:end] for query in _TERMINAL_QUERIES for end in range(1, len(query))
)
_LONGEST_PARTIAL = max(len(partial) for partial in _PARTIAL_QUERIES)


class TerminalQueryAnswerer:
    """`answer_terminal_queries` over a stream whose reads can split a query.

    A read that ends partway through a query holds that fragment back and
    joins it to the next read, so a query cut in two is still answered (and
    stripped) instead of stalling the child. `feed` runs on the PTY reader
    thread and `flush` on the event loop, which on Windows is not ordered
    after the last read, so a flushed answerer holds nothing back.
    """

    def __init__(self) -> None:
        self._held = ""
        self._flushed = False
        self._lock = threading.Lock()

    def feed(self, chunk: str) -> tuple[str, list[str]]:
        with self._lock:
            text = self._held + chunk
            self._held = ""
            if not self._flushed:
                text, self._held = _split_partial_query(text)
        return answer_terminal_queries(text)

    def flush(self) -> str:
        """Release a held fragment and stop holding: the process has exited."""
        with self._lock:
            self._flushed = True
            held, self._held = self._held, ""
        return held


def _split_partial_query(text: str) -> tuple[str, str]:
    """Split off a trailing fragment that could still become a query."""
    for length in range(min(_LONGEST_PARTIAL, len(text)), 0, -1):
        if text[-length:] in _PARTIAL_QUERIES:
            return text[:-length], text[-length:]
    return text, ""


class _OutputTail:
    """The newest `max_chars` of one stream, for `RunExit`.

    A daemon or session can run for hours; keeping everything it printed until
    `wait()` returns would grow with total output. Callers that need the full
    stream read it from their `on_stdout`/`on_stderr` callbacks.
    """

    def __init__(self, max_chars: int):
        self._max_chars = max_chars
        self._chunks: list[str] = []
        self._chars = 0
        self.truncated = False

    def append(self, chunk: str) -> None:
        if not chunk:
            return
        self._chunks.append(chunk)
        self._chars += len(chunk)
        if self._chars > self._max_chars:
            self.truncated = True
            self._chars = _cap_pending_buffer(
                self._chunks, self._chars, self._max_chars
            )

    def text(self) -> str:
        return "".join(self._chunks)


def _is_timeout_reason(reason: TerminationReason) -> bool:
    return reason in (
        TerminationReason.OVERALL_TIMEOUT,
        TerminationReason.NO_OUTPUT_TIMEOUT,
    )


def _cleanup_adapter_after_cancelled_spawn(
    creation_task: asyncio.Future[ProcessAdapter],
) -> None:
    """Kill an adapter that finished spawning after its caller was cancelled."""

    try:
        adapter = creation_task.result()
    except (asyncio.CancelledError, Exception):
        return

    try:
        adapter.kill(KillMode.FORCE)
    except Exception as exc:
        logger.warning("Failed to kill adapter after cancelled spawn: %s", exc)
    finally:
        try:
            adapter.dispose()
        except Exception as exc:
            logger.warning("Failed to dispose adapter after cancelled spawn: %s", exc)


async def _create_adapter_cancellation_safe(
    creation: Awaitable[ProcessAdapter],
) -> ProcessAdapter:
    """Let adapter creation finish so a late-spawned process can be destroyed."""

    creation_task = asyncio.ensure_future(creation)
    try:
        return await asyncio.shield(creation_task)
    except asyncio.CancelledError:
        creation_task.add_done_callback(_cleanup_adapter_after_cancelled_spawn)
        raise


class ProcessSupervisor:
    """
    Singleton supervisor. Manages spawning processes via PTY or child
    adapters, overall + optional no-output timeout enforcement, and
    ManagedRun lifecycle.
    """

    def __init__(self):
        self._active: dict[str, ManagedRun] = {}
        self._settled: dict[str, asyncio.Future[None]] = {}

    async def spawn(
        self,
        *,
        command: str,
        mode: str = "pty",
        run_id: str = "",
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
        timeout_ms: Optional[int] = None,
        no_output_timeout_ms: Optional[int] = None,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> ManagedRun:
        """
        Spawn a process via the selected adapter.

        Args:
            command: Shell command to execute.
            mode: "pty" or "child".
            run_id: Optional custom run ID (generated if empty).
            cwd: Working directory.
            env: Environment variables.
            timeout_ms: Overall timeout in milliseconds.
            no_output_timeout_ms: Kill if no output for this many ms. Pass
                None to disable (the right call for daemons that go quiet
                after startup and interactive sessions awaiting input).
            on_stdout: Callback for stdout data.
            on_stderr: Callback for stderr data.
            max_output_chars: Per-stream cap on the output kept for
                `RunExit`; older output is dropped and `output_truncated` set.

        Returns:
            ManagedRun handle with stdin, wait(), and cancel().
        """
        if not run_id.strip():
            run_id = uuid.uuid4().hex[:8]

        logger.info(
            f"Spawning process: run_id={run_id}, requested_mode={mode}, "
            f"command_chars={len(command)}, timeout_ms={timeout_ms}, "
            f"no_output_timeout_ms={no_output_timeout_ms}"
        )

        started_at_ms = time.time() * 1000

        # Mutable state shared by closures
        forced_reason: list[Optional[TerminationReason]] = [None]
        settled = [False]
        exited = asyncio.Event()
        stdout_buf = _OutputTail(max_output_chars)
        stderr_buf = _OutputTail(max_output_chars)

        loop = asyncio.get_running_loop()
        timeout_handle: list[Optional[asyncio.TimerHandle]] = [None]
        no_output_handle: list[Optional[asyncio.TimerHandle]] = [None]

        # --- Helper closures ---

        def set_forced_reason(reason: TerminationReason) -> None:
            if forced_reason[0] is not None:
                return
            forced_reason[0] = reason

        cancel_adapter: list[Optional[Callable]] = [None]

        def request_cancel(reason: TerminationReason) -> None:
            set_forced_reason(reason)
            if cancel_adapter[0]:
                cancel_adapter[0]()

        def clear_timers() -> None:
            if timeout_handle[0] is not None:
                timeout_handle[0].cancel()
                timeout_handle[0] = None
            if no_output_handle[0] is not None:
                no_output_handle[0].cancel()
                no_output_handle[0] = None

        def _reset_no_output_timer() -> None:
            """Reset the no-output idle timer. Must run on the event loop thread."""
            if no_output_timeout_ms is None or settled[0] or exited.is_set():
                return
            if no_output_handle[0] is not None:
                no_output_handle[0].cancel()
            no_output_handle[0] = loop.call_later(
                no_output_timeout_ms / 1000.0,
                lambda: request_cancel(TerminationReason.NO_OUTPUT_TIMEOUT),
            )

        def touch_output() -> None:
            """Reset the no-output idle timer (thread-safe from adapter callbacks)."""
            if no_output_timeout_ms is None or settled[0]:
                return
            try:
                loop.call_soon_threadsafe(_reset_no_output_timer)
            except RuntimeError:
                pass

        # --- Spawn adapter ---

        using_pty = mode == "pty"
        adapter = None

        if using_pty:
            try:
                adapter = await _create_adapter_cancellation_safe(
                    PtyAdapter.create(command, cwd=cwd, env=env)
                )
            except Exception as e:
                # The exception text can quote the command line, so log its type.
                logger.warning(
                    "PTY spawn failed (%s); retrying without PTY for run_id=%s",
                    type(e).__name__,
                    run_id,
                )
                using_pty = False

        if adapter is None:
            adapter = await _create_adapter_cancellation_safe(
                ChildAdapter.create(command, cwd=cwd, env=env, stdin_mode="pipe-open")
            )
        resolved_stdio_mode = "pty" if using_pty else "pipe"

        # --- Wire output callbacks ---

        # Bound here rather than read from the ManagedRun: ConPTY's startup
        # query arrives before spawn() has built one.
        adapter_stdin = adapter.stdin
        query_answerer = TerminalQueryAnswerer()

        def on_supervisor_stdout(chunk: str) -> None:
            if using_pty:
                cleaned, replies = query_answerer.feed(chunk)
                if adapter_stdin is not None:
                    for reply in replies:
                        adapter_stdin.write(reply)
                if on_stdout and cleaned:
                    on_stdout(cleaned)
                stdout_buf.append(cleaned)
            else:
                if on_stdout:
                    on_stdout(chunk)
                stdout_buf.append(chunk)
            touch_output()

        def release_held_output() -> None:
            held = query_answerer.flush()
            if not held:
                return
            if on_stdout:
                on_stdout(held)
            stdout_buf.append(held)

        def on_supervisor_stderr(chunk: str) -> None:
            if on_stderr:
                on_stderr(chunk)
            stderr_buf.append(chunk)
            touch_output()

        adapter.on_stdout(on_supervisor_stdout)
        adapter.on_stderr(on_supervisor_stderr)

        # --- Set up cancel ---

        def do_cancel() -> None:
            if settled[0]:
                return
            adapter.kill(KillMode.FORCE)

        cancel_adapter[0] = do_cancel

        # --- Set up timers ---

        if timeout_ms is not None and timeout_ms > 0:
            timeout_handle[0] = loop.call_later(
                timeout_ms / 1000.0,
                lambda: request_cancel(TerminationReason.OVERALL_TIMEOUT),
            )

        if no_output_timeout_ms is not None and no_output_timeout_ms > 0:
            no_output_handle[0] = loop.call_later(
                no_output_timeout_ms / 1000.0,
                lambda: request_cancel(TerminationReason.NO_OUTPUT_TIMEOUT),
            )

        # --- Build wait coroutine ---

        async def wait_for_exit() -> RunExit:
            nonlocal settled
            try:
                result: WaitResult = await adapter.wait()
                # The timeouts bound the process, not the delivery of its output.
                exited.set()
                clear_timers()
                duration_ms = time.time() * 1000 - started_at_ms
                output_incomplete = not await adapter.drain()
                if output_incomplete:
                    logger.warning(
                        "Stopped reading output that kept arriving after the "
                        "process exited: run_id=%s",
                        run_id,
                    )
            except asyncio.CancelledError:
                request_cancel(TerminationReason.MANUAL_CANCEL)
                settled[0] = True
                clear_timers()
                adapter.dispose()
                self._release(run_id)
                raise
            except Exception:
                if not settled[0]:
                    settled[0] = True
                    clear_timers()
                    adapter.dispose()
                    self._release(run_id)
                raise

            release_held_output()
            if settled[0]:
                reason = forced_reason[0] or TerminationReason.EXIT
                return RunExit(
                    reason=reason,
                    exit_code=result.code,
                    exit_signal=result.signal,
                    duration_ms=duration_ms,
                    stdout=stdout_buf.text(),
                    stderr=stderr_buf.text(),
                    output_truncated=stdout_buf.truncated or stderr_buf.truncated,
                    output_incomplete=output_incomplete,
                    timed_out=_is_timeout_reason(reason),
                    no_output_timed_out=reason == TerminationReason.NO_OUTPUT_TIMEOUT,
                )

            settled[0] = True
            clear_timers()
            adapter.dispose()
            self._release(run_id)

            if forced_reason[0] is not None:
                reason = forced_reason[0]
            elif result.signal is not None:
                reason = TerminationReason.SIGNAL
            else:
                reason = TerminationReason.EXIT

            return RunExit(
                reason=reason,
                exit_code=result.code,
                exit_signal=result.signal,
                duration_ms=duration_ms,
                stdout=stdout_buf.text(),
                stderr=stderr_buf.text(),
                output_truncated=stdout_buf.truncated or stderr_buf.truncated,
                output_incomplete=output_incomplete,
                timed_out=_is_timeout_reason(reason),
                no_output_timed_out=reason == TerminationReason.NO_OUTPUT_TIMEOUT,
            )

        # --- Build ManagedRun ---

        def cancel_run(reason: Optional[TerminationReason] = None) -> None:
            request_cancel(reason or TerminationReason.MANUAL_CANCEL)

        managed_run = ManagedRun(
            run_id=run_id,
            pid=adapter.pid,
            started_at_ms=started_at_ms,
            stdio_mode=resolved_stdio_mode,
            stdin=adapter.stdin,
            wait=wait_for_exit,
            cancel=cancel_run,
            exited=exited,
        )
        self._active[run_id] = managed_run
        self._settled[run_id] = loop.create_future()

        logger.info(
            f"Process spawned: run_id={run_id}, pid={adapter.pid}, "
            f"requested_mode={mode}, resolved_stdio={resolved_stdio_mode}, "
            f"using_pty={using_pty}"
        )
        return managed_run

    def cancel(
        self,
        run_id: str,
        reason: TerminationReason = TerminationReason.MANUAL_CANCEL,
    ) -> None:
        """Cancel an active run by ID."""
        run = self._active.get(run_id)
        if run is None:
            logger.warning(f"Cancel requested for unknown run_id={run_id}")
            return
        logger.info(f"Cancelling run_id={run_id}, reason={reason.value}")
        run.cancel(reason)

    def cancel_all(
        self,
        reason: TerminationReason = TerminationReason.MANUAL_CANCEL,
    ) -> None:
        """Cancel every run owned by this supervisor instance."""

        for run_id in list(self._active):
            self.cancel(run_id, reason)

    async def shutdown(self, timeout_s: float = SHUTDOWN_GRACE_SECONDS) -> list[str]:
        """Cancel every run and wait, bounded, until each process tree is gone.

        For quitting: a `daemon` or `session` child runs in its own process
        group, so nothing else takes it down when Kerkov exits. A cancel only
        schedules the force kill on a daemon timer that dies with the
        interpreter, so whatever outlives the grace window is force-killed here.
        Returns the ids that were still live when asked to stop.
        """
        runs = list(self._active.values())
        if not runs:
            return []
        logger.info(f"Shutting down {len(runs)} process run(s)")
        # A run still reading its output has already exited, and on Windows its
        # pid may belong to another process by now; the cancel stops its reader.
        pids = [
            run.pid
            for run in runs
            if isinstance(run.pid, int) and run.pid > 0 and not run.exited.is_set()
        ]
        self.cancel_all()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(timeout_s, 0)
        # The singleton can outlive an event loop; a run spawned on another
        # one cannot be awaited here, but its process tree is still checked.
        pending = [
            settled
            for settled in (self._settled.get(run.run_id) for run in runs)
            if settled is not None and settled.get_loop() is loop
        ]
        if pending and timeout_s > 0:
            await asyncio.wait(pending, timeout=timeout_s)
        survivors = await _wait_for_trees_to_exit(pids, deadline)
        if survivors:
            logger.info(f"Force-killing {len(survivors)} process tree(s) on shutdown")
            for pid in survivors:
                force_kill_process_tree(pid)
            survivors = await _wait_for_trees_to_exit(
                survivors, loop.time() + SHUTDOWN_FORCE_KILL_SECONDS
            )
            if survivors:
                logger.warning(f"Process trees still alive after shutdown: {survivors}")
        return [run.run_id for run in runs]

    def _release(self, run_id: str) -> None:
        """Forget a settled run and wake anything waiting on its exit."""
        self._active.pop(run_id, None)
        settled = self._settled.pop(run_id, None)
        if settled is not None and not settled.done():
            settled.set_result(None)

    def get_active(self, run_id: str) -> Optional[ManagedRun]:
        return self._active.get(run_id)


async def _wait_for_trees_to_exit(pids: list[int], deadline: float) -> list[int]:
    """Poll until every tree is gone or the deadline passes; return survivors."""
    loop = asyncio.get_running_loop()
    alive = [pid for pid in pids if process_tree_alive(pid)]
    while alive and loop.time() < deadline:
        await asyncio.sleep(_SHUTDOWN_POLL_SECONDS)
        alive = [pid for pid in alive if process_tree_alive(pid)]
    return alive


# Module-level singleton
_supervisor: Optional[ProcessSupervisor] = None
_supervisor_lock = threading.Lock()


def get_process_supervisor() -> ProcessSupervisor:
    global _supervisor
    if _supervisor is None:
        with _supervisor_lock:
            if _supervisor is None:
                _supervisor = ProcessSupervisor()
    return _supervisor
