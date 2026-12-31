"""AgentSupervisor — session-scoped owner of every detached agent run.

`delegate` used to own its agents: it built them, awaited them inside one
tool call, and threw the handles away. The supervisor takes that ownership so
the master can return to the prompt while agents keep running — it holds the
`asyncio.Task`s, the `AgentSession` handles, the shared run workspace, and the
report-delivery bookkeeping that guarantees a finished report reaches the
master exactly once.

`AgentRegistry` stays the budget *policy* (depth and lifetime totals); this is
the *instance* registry. Concurrency is the one cap that needs live instances,
so it is enforced here, raising a `BudgetExceeded` subclass so callers keep one
error path while still being able to tell a full pool from a spent budget.
"""

import asyncio
import time
import uuid
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from kerkov.agents.agent_registry import AgentRegistry, ConcurrencyExceeded
from kerkov.agents.agent_runner import AgentRunner
from kerkov.agents.agent_session import (
    AgentSession,
    AgentState,
    is_reserved_agent_name,
    slugify_agent_name,
    truncate_task,
)
from kerkov.agents.models import AgentRunReport
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.engagement_kb import resolve_root_engagement_id
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.run_workspace import RunWorkspaceManager, ensure_workspace_dirs
from kerkov.providers.base_provider import ProviderAPIError, describe_provider_failure

logger = get_logger("AgentSupervisor")

# How long a cancelled agent gets to unwind and report what it found before
# its task is cancelled outright. Shared across a `cancel_all`, not per agent,
# so quitting never waits longer than one window.
CANCEL_GRACE_SECONDS = 2.0

# How long `stop_all` waits, grace included, before it names what is still up.
STOP_CONFIRM_SECONDS = 10.0

RunnerFactory = Callable[[AgentSession, Optional[Path]], AgentRunner]
EventCallback = Callable[[AgentSession, str], None]


@dataclass
class AgentSpawnSpec:
    """One agent to launch: its labels plus how to build its runner.

    The caller supplies `build_runner` because resolving a profile into a tool
    set (and reconstructing the nested `delegate` at the child's depth) is the
    spawn tool's job — the supervisor only owns lifecycle.
    """

    profile: str
    task: str
    build_runner: RunnerFactory
    name: str = ""


@dataclass
class WaitOutcome:
    """What `wait()` could collect: delivered reports, plus what is left."""

    reports: List[Tuple[AgentSession, AgentRunReport]]
    pending: List[AgentSession]
    unknown: List[str]


@dataclass
class StopOutcome:
    """What `stop_all()` ended, and what outlived its deadline."""

    stopped: List[AgentSession]
    still_running: List[AgentSession]


class AgentSupervisor:
    """Owns the live agents for one CLI/web session."""

    def __init__(
        self,
        registry: AgentRegistry,
        *,
        workspace_manager: Optional[RunWorkspaceManager] = None,
        engagement_store: Optional[EngagementStore] = None,
        max_concurrent: int = 5,
        cancel_grace_seconds: float = CANCEL_GRACE_SECONDS,
    ):
        self._registry = registry
        self._workspace_manager = workspace_manager
        self._engagement_store = engagement_store
        self._max_concurrent = max_concurrent
        self._cancel_grace = cancel_grace_seconds
        self._sessions: Dict[str, AgentSession] = {}
        self._subscribers: List[EventCallback] = []
        self._next_id = 1
        self._workspace: Optional[Tuple[str, Path]] = None

    def spawn(
        self,
        specs: Sequence[AgentSpawnSpec],
        *,
        parent_depth: int,
    ) -> List[AgentSession]:
        """Launch every spec as a detached task; raises `BudgetExceeded` on a cap."""
        count = len(specs)
        self._registry.can_spawn(count=count, parent_depth=parent_depth)

        running = len(self.active())
        if running + count > self._max_concurrent:
            # Its own type, and no advice in the message: unlike the registry's
            # lifetime caps this one clears on its own, and what the caller
            # should do about it depends on whether it can collect reports.
            raise ConcurrencyExceeded(
                f"Concurrent agent cap reached: {running} already running + "
                f"{count} requested > AGENT_MAX_CONCURRENT={self._max_concurrent}."
            )

        self._registry.record(count)
        workspace = self._resolve_workspace()

        sessions: List[AgentSession] = []
        for spec in specs:
            session = AgentSession(
                id=self._allocate_id(),
                agent_run_id=uuid.uuid4().hex[:12],
                profile=spec.profile,
                task=truncate_task(spec.task),
                name=self._allocate_name(spec.name, spec.task, spec.profile),
                top_level=parent_depth == 0,
            )
            session.on_event = self._fan_out
            self._sessions[session.id] = session
            sessions.append(session)
            try:
                runner = spec.build_runner(session, workspace)
            except Exception as e:
                # One unbuildable spec fails as its own report; the rest of the
                # batch still launches.
                logger.error(f"Could not build agent {session.id}: {e!r}")
                session.report = self._stub_report(
                    session, f"Agent setup failed: {e!r}"
                )
                self._finish(session, AgentState.FAILED)
                continue
            session.max_iterations = runner.effective_max_iterations()
            task = asyncio.create_task(
                self._supervise(session, runner),
                name=f"kerkov-agent-{session.id}",
            )
            session.task_handle = task
            task.add_done_callback(partial(self._settle_if_unfinished, session))
            self._fan_out(session, "spawned")
        return sessions

    def list(self) -> List[AgentSession]:
        return list(self._sessions.values())

    def get(self, handle: str) -> Optional[AgentSession]:
        """Resolve an agent by its id (`a1`) or by its name (`google-pinger`).

        The model is shown both and will reach for either; names are unique
        within the session, so neither is ambiguous.
        """
        session = self._sessions.get(handle)
        if session is not None:
            return session
        return next((s for s in self._sessions.values() if s.name == handle), None)

    def active(self) -> List[AgentSession]:
        return [s for s in self._sessions.values() if s.is_active]

    def finished(self) -> List[AgentSession]:
        return [s for s in self._sessions.values() if s.is_finished]

    def total_agent_tokens(self) -> int:
        """Everything this session's agents have billed, live runs included.

        Deliberately not folded into the master's `TokenTracker`: that scalar is
        the size of the master's own context and drives its compaction, while
        this is cumulative spend across a tree the master never sees.
        """
        return sum(s.tokens_used() for s in self._sessions.values())

    def subscribe(self, callback: EventCallback) -> None:
        """Register a status/output listener (the attached view is the consumer)."""
        self._subscribers.append(callback)

    def unsubscribe(self, callback: EventCallback) -> None:
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    async def wait(
        self,
        ids: Optional[Sequence[str]] = None,
        timeout: Optional[float] = None,
    ) -> WaitOutcome:
        """Await agents (by id or name) and collect their reports.

        With no `ids`, waits on every top-level agent not yet delivered: a
        nested child reports to the parent agent blocked on it, and collecting
        it here would bypass that parent. Explicitly named agents are returned
        even if their report was already delivered at a turn boundary — the
        model asked for it by name.
        """
        unknown: List[str] = []
        if ids is None:
            targets = [
                s
                for s in self._sessions.values()
                if s.top_level and not s.report_delivered
            ]
            redeliver = False
        else:
            targets = []
            for handle in ids:
                session = self.get(handle)
                if session is None:
                    unknown.append(handle)
                elif session not in targets:
                    targets.append(session)
            redeliver = True

        handles = [
            s.task_handle
            for s in targets
            if s.task_handle is not None and not s.task_handle.done()
        ]
        if handles:
            await asyncio.wait(handles, timeout=timeout)

        reports: List[Tuple[AgentSession, AgentRunReport]] = []
        pending: List[AgentSession] = []
        for session in targets:
            if session.report is None:
                pending.append(session)
                continue
            if session.report_delivered and not redeliver:
                continue
            session.report_delivered = True
            reports.append((session, session.report))
        return WaitOutcome(reports=reports, pending=pending, unknown=unknown)

    def has_undelivered_reports(self) -> bool:
        """Whether a finished agent is still holding a report nobody has taken.

        The guard `drain_finished_reports` will act on — a woken master turn
        checks this so a report collected between the wake and the turn (by a
        parent's `agent_wait`, say) does not run the engine on unchanged history.
        """
        return bool(self.undelivered())

    def undelivered(self, *, include_stopped: bool = True) -> List[AgentSession]:
        """Finished top-level agents whose reports the master has not received.

        `include_stopped=False` leaves out agents that were asked to stop.
        """
        return [
            session
            for session in self._sessions.values()
            if self._deliverable(session)
            and (include_stopped or not session.cancel_requested)
        ]

    def drain_finished_reports(
        self, *, include_stopped: bool = True
    ) -> List[Tuple[AgentSession, AgentRunReport]]:
        """The `undelivered` reports, marked delivered."""
        drained: List[Tuple[AgentSession, AgentRunReport]] = []
        for session in self.undelivered(include_stopped=include_stopped):
            assert session.report is not None
            session.report_delivered = True
            drained.append((session, session.report))
        return drained

    @staticmethod
    def _deliverable(session: AgentSession) -> bool:
        """Whether a turn boundary should hand this session's report to the master.

        Top-level only: a nested child's report belongs to its parent agent,
        including the stub of a child whose parent was cancelled — the master
        never spawned it, and the parent's own report already says it stopped.
        """
        return (
            session.top_level
            and session.report is not None
            and not session.report_delivered
            and session.is_finished
        )

    def discard_pending_reports(self) -> int:
        """Mark every undelivered report delivered without handing it over.

        For a conversation switch: those reports are addressed to the
        engagement that spawned them, and delivering them into the next one
        files one engagement's findings under another.
        """
        discarded = 0
        for session in self._sessions.values():
            if session.report is None or session.report_delivered:
                continue
            session.report_delivered = True
            discarded += 1
        return discarded

    async def cancel(self, handle: str) -> bool:
        """Stop one agent (by id or name), letting it report what it has.

        The interrupt gets a grace window to end the loop at its next
        checkpoint — that is what turns a cancel into a `partial` report
        instead of a stub. A run that ignores it is cancelled outright.
        """
        session = self.get(handle)
        if session is None or session.task_handle is None:
            return False
        if session.task_handle.done():
            return False
        self._ask_to_stop(session)
        await self._settle([session])
        return True

    def request_cancel(self, handle: str) -> bool:
        """Cancel one agent outright, without awaiting it.

        The synchronous path, for callers with no chance to await a grace
        window (a cancelled parent tearing down its children).
        """
        session = self.get(handle)
        if session is None or session.task_handle is None:
            return False
        if session.task_handle.done():
            return False
        self._ask_to_stop(session)
        session.task_handle.cancel()
        return True

    async def cancel_all(self) -> List[str]:
        """Stop every live agent, sharing one grace window across all of them.

        One window, not one per agent: quitting must not scale its wait with
        the number of agents that happen to be running.
        """
        targets = self._unsettled()
        for session in targets:
            self._ask_to_stop(session)
        await self._settle(targets)
        return [s.id for s in targets]

    async def stop_all(self, timeout: float = STOP_CONFIRM_SECONDS) -> StopOutcome:
        """Stop every live agent, giving up on any that outlasts `timeout`.

        For a caller that must not go on while an agent runs: `cancel_all` waits
        for as long as a task takes to unwind, so it could only hang. Reports
        stay deliverable, because the conversation they belong to carries on.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        targets: Dict[str, AgentSession] = {}
        # An agent can launch a child while it unwinds, so look again each pass.
        while (running := self._unsettled()) and loop.time() < deadline:
            handles = []
            for session in running:
                targets[session.id] = session
                self._ask_to_stop(session)
                if session.task_handle is not None:
                    handles.append(session.task_handle)
            await asyncio.wait(handles, timeout=min(self._cancel_grace, timeout))
            for handle in handles:
                if not handle.done():
                    handle.cancel()
            await asyncio.wait(handles, timeout=max(0.0, deadline - loop.time()))
        return StopOutcome(
            stopped=[s for s in targets.values() if s not in running],
            still_running=running,
        )

    def _unsettled(self) -> List[AgentSession]:
        return [
            s
            for s in self._sessions.values()
            if s.task_handle is not None and not s.task_handle.done()
        ]

    def request_cancel_all(self) -> List[str]:
        """Cancel everything outright — for synchronous teardown (`close()`)."""
        cancelled = []
        for session in self._sessions.values():
            if session.task_handle is None or session.task_handle.done():
                continue
            self._ask_to_stop(session)
            session.task_handle.cancel()
            cancelled.append(session.id)
        return cancelled

    def _ask_to_stop(self, session: AgentSession) -> None:
        """Flag the session and set its interrupt; does not touch the task."""
        session.cancel_requested = True
        session.interrupt.start_watching_for_interrupt()
        session.interrupt.interrupt_requested.set()

    async def _settle(self, sessions: Sequence[AgentSession]) -> None:
        """Wait out the grace window, then hard-cancel whatever is still up."""
        handles = [
            s.task_handle
            for s in sessions
            if s.task_handle is not None and not s.task_handle.done()
        ]
        if not handles:
            return
        if self._cancel_grace > 0:
            await asyncio.wait(handles, timeout=self._cancel_grace)
        for handle in handles:
            if not handle.done():
                handle.cancel()
        await asyncio.gather(*handles, return_exceptions=True)

    async def _supervise(
        self, session: AgentSession, runner: AgentRunner
    ) -> Optional[AgentRunReport]:
        """Run one agent, recording its outcome on the session either way."""
        session.record_unstarted = None
        session.started_at = time.monotonic()
        session.set_state(AgentState.RUNNING)
        try:
            report = await runner.run()
        except asyncio.CancelledError:
            session.report = self._stub_report(
                session, "Agent was cancelled before it reported."
            )
            self._finish(session, AgentState.CANCELLED)
            raise
        except Exception as e:
            logger.error(f"Agent {session.id} ({session.profile}) raised: {e!r}")
            detail = (
                describe_provider_failure(e, quote_provider=False)
                if isinstance(e, ProviderAPIError)
                else repr(e)
            )
            session.report = self._stub_report(session, f"Agent crashed: {detail}")
            self._finish(session, AgentState.FAILED)
            return session.report

        session.report = report
        session.engagement_id = report.engagement_id or session.engagement_id
        # A run that unwound because we asked is CANCELLED even though it came
        # back through the normal path with a report in hand.
        self._finish(
            session,
            AgentState.CANCELLED if session.cancel_requested else AgentState.DONE,
        )
        return report

    def _settle_if_unfinished(
        self, session: AgentSession, task: "asyncio.Task"
    ) -> None:
        """Close out a session whose task ended without `_supervise` recording it.

        A task cancelled before its first event-loop cycle never enters the
        coroutine at all, so the in-loop `CancelledError` handler cannot run.
        Left alone the session stays QUEUED — which counts as active, so it
        holds an `AGENT_MAX_CONCURRENT` slot that nothing can ever free.
        """
        if not session.is_active:
            return
        cancelled = task.cancelled()
        if session.report is None:
            session.report = self._stub_report(
                session,
                (
                    "Agent was cancelled before it started."
                    if cancelled
                    else "Agent stopped without reporting."
                ),
            )
        self._finish(session, AgentState.CANCELLED if cancelled else AgentState.FAILED)

    def _finish(self, session: AgentSession, state: AgentState) -> None:
        if session.record_unstarted is not None:
            record = session.record_unstarted
            session.record_unstarted = None
            try:
                record(state.value)
                if session.report is not None:
                    session.report.engagement_id = session.engagement_id
            except Exception as exc:
                # Metrics must not prevent settling a failed or cancelled agent.
                logger.warning(f"Could not record unstarted agent {session.id}: {exc}")
        session.finished_at = time.monotonic()
        session.current_tool = None
        self._report_unread_inbox(session)
        session.set_state(state)

    def _report_unread_inbox(self, session: AgentSession) -> None:
        """Say so when the run ended before it read what the operator queued.

        Silently swallowing text the user typed is the worst of the options —
        the line lands in the agent's own buffer, so it shows up attached and
        in the replay.
        """
        unread = session.inbox.qsize()
        if unread:
            session.events.info(
                f"{unread} queued message(s) were never read by this agent."
            )

    def _stub_report(self, session: AgentSession, findings: str) -> AgentRunReport:
        return AgentRunReport(
            status="stuck",
            findings=findings,
            next_steps="",
            agent_type=session.profile,
            agent_run_id=session.agent_run_id,
            engagement_id=session.engagement_id,
            # A run that crashed still spent what it spent; the runner never
            # got to stamp it, so take it from the tracker they share.
            tokens_used=session.tokens_used(),
        )

    def _allocate_id(self) -> str:
        # Monotonic for the whole session: a cancelled a2 never frees its slot,
        # so an id printed in a report still resolves later.
        agent_id = f"a{self._next_id}"
        self._next_id += 1
        return agent_id

    def _allocate_name(self, requested: str, task: str, profile: str) -> str:
        """The user-facing name: what the master asked for, made unique.

        Falls back to a slug of the instruction, then to the profile — a name
        is always present, because it is the only handle the user is shown.
        """
        base = (
            slugify_agent_name(requested)
            or slugify_agent_name(task)
            or slugify_agent_name(profile)
            or "agent"
        )
        taken = {s.name for s in self._sessions.values()}
        if base not in taken and not is_reserved_agent_name(base):
            return base
        suffix = 2
        while f"{base}-{suffix}" in taken:
            suffix += 1
        return f"{base}-{suffix}"

    def _fan_out(self, session: AgentSession, event: str) -> None:
        for callback in list(self._subscribers):
            try:
                callback(session, event)
            except Exception as e:
                logger.warning(f"Agent event subscriber failed: {e}")

    def _resolve_workspace(self) -> Optional[Path]:
        """The engagement tree's shared workspace — master and agents both use it.

        Keyed on the root engagement, not the agent's own id: a private
        per-agent directory is invisible to the master and to sibling agents,
        which is the whole point of handing work off.
        """
        if self._workspace_manager is None or self._engagement_store is None:
            return None
        # Resume activates the workspace by the header ID, even for a renamed file.
        engagement_id = self._engagement_store.recorded_id
        if engagement_id is None:
            return None
        try:
            root_id = resolve_root_engagement_id(
                engagement_id, self._engagement_store.parent_engagement_id_of
            )
            if self._workspace is not None and self._workspace[0] == root_id:
                return self._workspace[1]
            path = self._workspace_manager.path_for_engagement(root_id)
            ensure_workspace_dirs(path)
            self._workspace = (root_id, path)
            return path
        except Exception as e:
            logger.warning(f"Could not resolve shared agent workspace: {e}")
            return None
