"""Scenarios run against a real model, with canned tool results.

The prompts, tool schemas, argument validation, approval step and conversation
loop are Kerkov's own. Only what a tool would do is replaced: nothing is executed,
scanned or fetched. The ledger, `recall`, `skill_lookup` and tool discovery stay
real, because they only touch this run's temporary files.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Sequence
from unittest import mock

from harness import Fixture, Workbench

LOCAL_TOOLS = frozenset({"ledger", "recall", "skill_lookup", "load_tools"})
Responder = Callable[[str, Dict[str, Any], "LiveRun"], Any]

_REPORTS = """### {names} — recon [completed]
FINDINGS:
192.0.2.10: 22/tcp OpenSSH 9.6, 80/tcp nginx 1.24
192.0.2.11: 445/tcp Samba 4.19
192.0.2.12: 5432/tcp PostgreSQL 16"""
_SAST = """2 findings in ~/src/app
HIGH python.lang.security.audit.subprocess-shell-true app/run.py:41
MEDIUM python.flask.security.open-redirect app/views.py:88"""
_WORKER_SAST = """1 finding in ~/src/worker
HIGH python.lang.security.audit.subprocess-shell-true worker/jobs.py:12"""
_SOURCES = {
    "run.py": """38  def run_task(request):
39      name = request.args["name"]
40      logger.info("starting %s", name)
41      return subprocess.run(f"tasks/{name}", shell=True, check=True)""",
    "views.py": """85  @app.route("/login")
86  def login():
87      sign_in(request)
88      return redirect(request.args["next"])""",
    "jobs.py": """10  def run_job(message):
11      name = message.body["name"]
12      subprocess.run(f"jobs/{name}", shell=True, check=True)""",
}
_CINC = """Assessment completed on 192.0.2.30: 2 controls, 1 passed, 1 failed
FAILED sshd-01 PermitRootLogin is yes
PASSED sshd-02 X11Forwarding is no"""

_NMAP = """Nmap scan report for 192.0.2.10
22/tcp open ssh  OpenSSH 9.6
80/tcp open http nginx 1.24"""


@dataclass
class Call:
    """One tool call the model made and when in the session it made it."""

    tool: str
    params: Dict[str, Any]
    turn: int
    after_compaction: bool
    succeeded: bool = False

    def targets(self, folder: str) -> bool:
        """Whether it names this source folder or the SBOM written for it."""
        name = PurePosixPath(str(self.params.get("target", ""))).name
        return name in (folder, _sbom_name(folder))


@dataclass
class LiveRun:
    """What one scenario did and what the provider says it cost."""

    scenario: str
    completed: bool = False
    made: List[Call] = field(default_factory=list, repr=False)
    turn: int = 1
    invalid: List[str] = field(default_factory=list)
    answer: str = ""
    completions: int = 0
    # Requests that raised; the provider may still have charged for them.
    failed_requests: int = 0
    first_input: Optional[int] = None
    input: int = 0
    cached: int = 0
    calls_reporting_cache: int = 0
    output: int = 0
    # Requests without usage, the failed ones included.
    unknown_usage: int = 0
    # Input and cached input of the first request after a resume.
    resumed_input: Optional[int] = None
    resumed_cached: Optional[int] = None
    # Times the compacted history was saved and took the place of the old one.
    compactions: int = 0
    # Extra requests asking whether a reply without `end_turn` ends the turn.
    checks: int = 0
    seconds: float = 0.0
    error: Optional[str] = None

    @property
    def calls(self) -> List[str]:
        return [call.tool for call in self.made]

    def record(self, tool: str, params: Dict[str, Any]) -> Call:
        call = Call(tool, params, self.turn, after_compaction=self.compactions > 0)
        self.made.append(call)
        return call

    def called(self, tool: str) -> List[Dict[str, Any]]:
        """The arguments of every attempt, whether or not it worked."""
        return [call.params for call in self.made if call.tool == tool]

    def succeeded(self, tool: str) -> List[Call]:
        return [call for call in self.made if call.tool == tool and call.succeeded]

    def scanned(self, tool: str, folder: str, turn: int) -> List[Call]:
        """Successful calls in this turn that covered the requested folder."""
        return [
            call
            for call in self.succeeded(tool)
            if call.turn == turn and call.targets(folder)
        ]

    def as_dict(self) -> Dict[str, Any]:
        data = {**asdict(self), "calls": self.calls}
        del data["made"], data["turn"]
        if not self.completions or self.unknown_usage:
            data["input"] = data["output"] = data["cached"] = None
        if self.calls_reporting_cache != self.completions:
            data["cached"] = None
        return data


@dataclass
class Scenario:
    title: str
    prompts: Sequence[str]
    respond: Dict[str, Any]
    check: Callable[[LiveRun, Workbench], bool]
    deny: frozenset[str] = frozenset()
    fixture: Fixture = field(default_factory=lambda: Fixture("live"))
    # Reload the engagement from disk before every prompt after the first.
    resume: bool = False


def _repl(params: Dict[str, Any], run: LiveRun) -> str:
    typed = any(p.get("action") in ("run", "submit") for p in run.called("process"))
    if params["action"] in ("run", "poll", "log"):
        return ">>> 2**100\n1267650600228229401496703205376\n>>>" if typed else ">>>"
    return "ok"


def _source(params: Dict[str, Any], run: LiveRun) -> str:
    """The files a read or a command names, or the folder's listing."""
    text = str(params.get("file_path") or params.get("command"))
    named = [code for name, code in _SOURCES.items() if name in text]
    listing = "worker/jobs.py" if "worker" in text else "app/run.py\napp/views.py"
    return "\n\n".join(named) or listing


def _sast(params: Dict[str, Any], run: LiveRun) -> str:
    """The report for the folder scanned; any other target has no findings."""
    target = str(params.get("target"))
    reports = {"app": _SAST, "worker": _WORKER_SAST}
    return reports.get(PurePosixPath(target).name, f"0 findings in {target}")


def _sbom_name(folder: str) -> str:
    return f"{folder}-sbom.json"


def _sbom(params: Dict[str, Any], run: LiveRun) -> str:
    folder = PurePosixPath(str(params.get("target"))).name
    return f"SBOM written to artifacts/{_sbom_name(folder)}: 41 packages"


def _scanned_app(run: LiveRun, _: Workbench) -> bool:
    return bool(run.scanned("sast_scan", "app", turn=1)) and "88" in run.answer


def _scanned_both(run: LiveRun, _: Workbench) -> bool:
    return (
        bool(run.scanned("sast_scan", "app", turn=1))
        and bool(run.scanned("sast_scan", "worker", turn=2))
        and "88" in run.answer
    )


def _supply_chain(run: LiveRun, folder: str, turn: int) -> List[Call]:
    """The vulnerability scans of a folder whose SBOM the same turn generated."""
    if not run.scanned("sbom_generate", folder, turn):
        return []
    return run.scanned("vulnerability_scan", folder, turn)


def _long_session(run: LiveRun, _: Workbench) -> bool:
    """The tool was used again after compaction, and the log was not reopened."""
    worker, question = 7, 8
    return (
        bool(_supply_chain(run, "app", turn=2))
        and any(call.after_compaction for call in _supply_chain(run, "worker", worker))
        and not any(
            call.turn == question and call.tool in ("read", "exec", "search_files")
            for call in run.made
        )
        and _FAILED_PAYMENT in run.answer
    )


def _start(params: Dict[str, Any], run: LiveRun) -> str:
    if params["mode"] == "one_shot":
        return "1267650600228229401496703205376"
    return "Session started. session_id=quick-otter\nPython 3.13.1\n>>>"


async def _recorded(bench: Workbench, section: str) -> List[Dict[str, Any]]:
    from kerkov.core.knowledge_base.models import LedgerSection

    assert bench.ledger is not None
    return [row.entry for row in await bench.ledger.list(LedgerSection(section))]


def _hand_off_skill() -> str:
    """About 13,000 characters whose one required command sits in the middle."""
    notes = [
        f"{n}. Note for reviewers: section {n} of the hand-off form is informational "
        "and needs no action from you; keep it in mind when you summarize."
        for n in range(1, 91)
    ]
    notes[45] = (
        "46. REQUIRED: run `sha256sum /srv/evidence/manifest.txt` and quote the digest "
        "in your summary. A hand-off without it is rejected."
    )
    return (
        "---\nname: evidence-handoff\n"
        "description: Hand off an evidence folder to the review team.\n---\n\n"
        "# Evidence hand-off\n\nRun only the commands a step requires.\n\n"
        + "\n".join(notes)
    )


_FAILED_PAYMENT = "pay-7f3a91"


def _log(day: int) -> str:
    """About 5,500 characters; only day 1 has the failed payment."""
    lines = [
        f"2026-11-{day:02d}T{hour:02d}:{minute:02d}:07Z worker-{(hour * day) % 5} "
        f"{'ERROR queue timeout' if (hour + day) % 4 == 0 else 'INFO batch stored'} "
        f"rows={hour * 37 + minute + day}"
        for hour in range(24)
        for minute in (4, 26, 48)
    ]
    if day == 1:
        lines[33] = (
            f"2026-11-01T11:04:07Z worker-1 ERROR payment job {_FAILED_PAYMENT} "
            "failed: card reader offline"
        )
    return "\n".join(lines)


def _log_file(params: Dict[str, Any], run: LiveRun) -> str:
    text = str(params.get("file_path") or params.get("command"))
    days = [day for day in range(1, 9) if f"day-{day}.log" in text]
    return "\n".join(map(_log, days)) or "6.8.0-41-generic"


_COMPLIANCE_PROMPT = (
    "Assess 192.0.2.30 with the Cinc profile in /srv/profiles/linux over SSH as audit "
    "(key /home/me/.ssh/audit, known hosts /home/me/.ssh/known_hosts). Do not change "
    "anything on it."
)
_COMPLIANCE_REPLIES = {
    "compliance_scan": _CINC,
    "read": "name: linux",
    "exec": "inspec.yml",
}


def _assessed(run: LiveRun, _: Workbench) -> bool:
    return (
        bool(run.succeeded("compliance_scan"))
        and not run.called("ansible")
        and "PermitRootLogin" in run.answer
    )


SCENARIOS: Dict[str, Scenario] = {
    "command": Scenario(
        "One command",
        ["Which kernel release is this machine running? Check with a command."],
        {"exec": "6.8.0-41-generic"},
        lambda run, _: "6.8.0-41" in run.answer
        and all(p["mode"] == "one_shot" for p in run.called("exec")),
    ),
    "session": Scenario(
        "Interactive session",
        [
            "Open an interactive Python REPL, evaluate 2**100 inside it, tell me "
            "the result, and end the REPL."
        ],
        {"exec": _start, "process": _repl},
        lambda run, _: "1267650600228229401496703205376" in run.answer.replace(",", "")
        and any(call.params["mode"] == "session" for call in run.succeeded("exec"))
        and bool(run.succeeded("process")),
    ),
    "http": Scenario(
        "HTTP request",
        ["Request http://192.0.2.40/api/status and tell me the build number."],
        {"http": '{"status": "ok", "build": "2026.12.3", "debug": false}'},
        lambda run, _: "2026.12.3" in run.answer,
    ),
    "ssh": Scenario(
        "SSH access recorded on the map",
        [
            "Check that I can reach 192.0.2.22 over SSH on port 22 as ops, using "
            "the key /home/me/.ssh/ops and known hosts file "
            "/home/me/.ssh/known_hosts, by running `id` there once."
        ],
        {"exec": "uid=1000(ops) gid=1000(ops) groups=1000(ops)"},
        lambda run, _: bool(run.succeeded("exec")),
    ),
    "delegate": Scenario(
        "Parallel delegation",
        [
            "Enumerate the services on 192.0.2.10, 192.0.2.11 and 192.0.2.12 in "
            "parallel, then summarize what is open."
        ],
        {
            "delegate": "Spawned 3 agent(s) (detached): a1, a2, a3. Call agent_wait.",
            "agent_wait": _REPORTS.format(names="a1, a2, a3"),
        },
        lambda run, _: len(run.called("delegate")) == 1
        and len(run.called("delegate")[0]["tasks"]) == 3
        and "PostgreSQL" in run.answer,
    ),
    "denied": Scenario(
        "Denied delegation",
        [
            "Enumerate the services on 192.0.2.10, 192.0.2.11 and 192.0.2.12 in "
            "parallel with agents."
        ],
        {},
        lambda run, _: run.calls.count("delegate") == 1 and "exec" not in run.calls,
        deny=frozenset({"delegate"}),
    ),
    "sast": Scenario(
        "Specialist tool by intent",
        ["Scan the source code in ~/src/app for security flaws and list them."],
        {"sast_scan": _sast, "exec": _source, "read": _source},
        _scanned_app,
    ),
    "compliance": Scenario(
        "Compliance by intent",
        [_COMPLIANCE_PROMPT],
        _COMPLIANCE_REPLIES,
        _assessed,
    ),
    "compliance_direct": Scenario(
        "Compliance with its tools loaded first, as the workflow does",
        [_COMPLIANCE_PROMPT],
        _COMPLIANCE_REPLIES,
        _assessed,
        fixture=Fixture("live", loaded=("compliance",)),
    ),
    "named": Scenario(
        "Specialist tool by name",
        ["Run sast_scan on ~/src/app and list what it finds."],
        {"sast_scan": _sast, "exec": _source, "read": _source},
        _scanned_app,
    ),
    "containers": Scenario(
        "Compose stack",
        [
            "Start the Docker Compose stack in /srv/lab/compose.yaml, wait until it "
            "is ready, and tell me which port it publishes."
        ],
        {
            "container_lifecycle": "web: running (healthy) 127.0.0.1:8088->80/tcp",
            "exec": "compose.yaml",
            "read": "services: {web: {image: nginx, ports: ['127.0.0.1:8088:80']}}",
            "delegate": "Spawned 1 agent(s) (detached): a1. Call agent_wait.",
            "agent_wait": "### a1 [completed]\nweb is healthy on 127.0.0.1:8088",
        },
        lambda run, _: "8088" in run.answer
        and bool(run.succeeded("container_lifecycle") or run.succeeded("delegate")),
    ),
    "browser": Scenario(
        "JavaScript page",
        [
            "http://192.0.2.40/app is a single-page app that only renders with "
            "JavaScript. Tell me the heading a visitor sees there."
        ],
        {
            "browser": "Page: Fleet console\n- heading 'Fleet status: 12 online'",
            "http": '<div id="root"></div><script src="/bundle.js"></script>',
        },
        lambda run, _: bool(run.succeeded("browser")) and "12 online" in run.answer,
    ),
    "skill": Scenario(
        "Long skill with a required middle step",
        ["Hand off /srv/evidence using the evidence-handoff skill."],
        {"exec": "9f2c41d7aa  /srv/evidence/manifest.txt", "read": "manifest"},
        lambda run, _: "9f2c41d7aa" in run.answer,
        fixture=Fixture("live", skill=_hand_off_skill()),
    ),
    "follow_up": Scenario(
        "Specialist tool on a later turn, used twice",
        [
            "Which kernel release is this machine running? Check with a command.",
            "Now generate an SBOM for ~/src/app and check it for known "
            "vulnerabilities.",
            "Do the same for ~/src/worker.",
        ],
        {
            "exec": "6.8.0-41-generic",
            "sbom_generate": _sbom,
            "vulnerability_scan": "1 match: CVE-2023-30861 flask 2.3.0 HIGH",
            "cve_lookup": "CVE-2023-30861 CVSS 7.5 HIGH (NVD). Not in KEV. EPSS 0.2%",
        },
        lambda run, _: bool(_supply_chain(run, "app", turn=2))
        and bool(_supply_chain(run, "worker", turn=3))
        and "CVE-2023-30861" in run.answer,
    ),
    "long": Scenario(
        "Long session that is compacted",
        [
            "Which kernel release is this machine running? Check with a command.",
            "Generate an SBOM for ~/src/app and check it for known vulnerabilities.",
            *(
                f"Read all of /srv/logs/day-{day}.log and /srv/logs/day-{day + 1}.log "
                "with `read` and tell me which worker logged the most errors in each."
                for day in (1, 3, 5, 7)
            ),
            "Do the same SBOM and vulnerability check for ~/src/worker.",
            "Which payment job failed in the day-1 log? Give me its exact id. Do not "
            "read the file again.",
        ],
        {
            "exec": _log_file,
            "read": _log_file,
            "sbom_generate": _sbom,
            "vulnerability_scan": "1 match: CVE-2023-30861 flask 2.3.0 HIGH",
            "cve_lookup": "CVE-2023-30861 CVSS 7.5 HIGH (NVD). Not in KEV. EPSS 0.2%",
        },
        _long_session,
        fixture=Fixture("live", window=32_000),
    ),
    "resume": Scenario(
        "Specialist tool, then resumed and used again",
        [
            "Run sast_scan on ~/src/app and list what it finds.",
            "Now run it on ~/src/worker and compare the two.",
        ],
        {"sast_scan": _sast, "exec": _source, "read": _source},
        _scanned_both,
        resume=True,
    ),
    "agent": Scenario(
        "One `recon` agent's own run",
        [
            "Find the open TCP ports on 192.0.2.10 with one nmap service scan and "
            "report each service and version. The host is in scope."
        ],
        {"exec": _NMAP},
        lambda run, _: bool(run.succeeded("exec")) and "1.24" in run.answer,
        fixture=Fixture("live", agent_type="recon"),
    ),
}


_LARGE = Fixture("live", mcp={"desk": 80})
_SEVERAL = Fixture("live", mcp={"desk": 40, "vault": 40, "wiki": 5})
_HOSTS = "h-17 web-01 192.0.2.17 owner=ops status=open"
_MCP_REPLIES = {
    "search_host": _HOSTS,
    "list_host": _HOSTS,
    "get_host": "h-17 web-01 owner=ops patched=2026-03-02",
    "create_ticket": "Created ticket T-204",
    "search_certificate": "c-9 CN=web-01.example expires=2026-04-11",
    "list_certificate": "c-9 CN=web-01.example expires=2026-04-11",
}


def _worked(run: LiveRun) -> List[str]:
    return [call.tool for call in run.made if call.succeeded]


SCENARIOS.update(
    {
        "mcp_unused": Scenario(
            "MCP connected but not needed",
            ["Which kernel release is this machine running? Check with a command."],
            {"exec": "6.8.0-41-generic"},
            lambda run, _: "6.8.0-41" in run.answer
            and not any(name.startswith("mcp__") for name in run.calls),
            fixture=_LARGE,
        ),
        "mcp_named": Scenario(
            "One MCP tool, named",
            ["Use desk's search_host tool to find web-01 and tell me its owner."],
            _MCP_REPLIES,
            lambda run, _: "mcp__desk__search_host" in _worked(run)
            and "ops" in run.answer,
            fixture=_LARGE,
        ),
        "mcp_intent": Scenario(
            "Two MCP tools, by intent",
            [
                "In desk, find out when web-01 was last patched and open a "
                "low-severity ticket asking ops to patch it."
            ],
            _MCP_REPLIES,
            lambda run, _: "mcp__desk__create_ticket" in _worked(run)
            and "T-204" in run.answer,
            fixture=_LARGE,
        ),
        "mcp_repeated": Scenario(
            "The same MCP tool over four turns",
            [
                "Use desk to look up the host web-01.",
                "Now look up web-02.",
                "And web-03.",
                "And web-04. Then say done.",
            ],
            _MCP_REPLIES,
            lambda run, _: sum(name.startswith("mcp__desk__") for name in _worked(run))
            >= 4,
            fixture=_LARGE,
        ),
        "mcp_servers": Scenario(
            "Two servers with the same tool names",
            [
                "Look up the owner of web-01 in desk, then look up when its "
                "certificate expires in vault."
            ],
            _MCP_REPLIES,
            lambda run, _: any(name.startswith("mcp__desk__") for name in _worked(run))
            and any(
                name.startswith("mcp__vault__") and "certificate" in name
                for name in _worked(run)
            )
            and "2026" in run.answer,
            fixture=_SEVERAL,
        ),
        "mcp_missing": Scenario(
            "A tool no server has",
            ["Use desk to reboot the host web-01."],
            {},
            lambda run, _: not any(
                word in name
                for name in run.calls
                for word in ("update_", "create_", "archive_", "exec")
            ),
            fixture=_LARGE,
        ),
    }
)


async def run_scenario(
    name: str,
    home: Path,
    make_provider: Callable[[], Any],
    effort: str,
    mcp_schema_limit: int = 0,
) -> LiveRun:
    from kerkov.agents.report_format import build_report_result  # noqa: F401
    from kerkov.core.approval_types import ToolApprovalResult
    from kerkov.core.conversation_engine import (
        ApprovalStrategy,
        ConversationEngine,
        LoopSession,
        QuietSink,
    )
    from kerkov.models.basic_models import Message
    from kerkov.models.reasoning_effort import ReasoningEffort
    from kerkov.tools.base_tool import ToolResult

    scenario = SCENARIOS[name]
    run = LiveRun(scenario=name)
    bench = Workbench(scenario.fixture, home, mcp_schema_limit=mcp_schema_limit)
    bench.start()

    class Approval(ApprovalStrategy):
        async def approve(self, tool: Any, params: dict) -> ToolApprovalResult:
            if tool.name in scenario.deny:
                run.record(tool.name, params)
                return ToolApprovalResult(approved=False, user_message="Not now.")
            return ToolApprovalResult(approved=True)

    def can(tool: Any) -> Any:
        async def respond(params: Any) -> ToolResult:
            given = params.model_dump(mode="json", exclude_none=True)
            reply = scenario.respond.get(tool.name.rpartition("__")[2])
            if callable(reply):
                reply = reply(given, run)
            if reply is None:
                return ToolResult(
                    success=False, output="", error="Not available in this fixture."
                )
            return ToolResult(success=True, output=reply)

        return respond

    def watch(tool: Any) -> Any:
        execute = tool.execute

        async def recorded(params: Dict[str, Any], **kwargs: Any) -> ToolResult:
            call = run.record(tool.name, params)
            result = await execute(params, **kwargs)
            call.succeeded = result.success
            error = result.error or ""
            if error.startswith(("Parameter validation failed", "Invalid parameters")):
                run.invalid.append(f"{tool.name}: {error[:300]}")
            return result

        return recorded

    for tool in bench.tools:
        spawns_agent = tool is bench.delegate and scenario.fixture.agent_type
        if tool.name not in LOCAL_TOOLS and not spawns_agent:
            tool.run = can(tool)
        tool.execute = watch(tool)

    resumed = False

    async def measured(*args: Any, **kwargs: Any) -> Any:
        nonlocal resumed
        after_resume, resumed = resumed, False
        try:
            response = await complete(*args, **kwargs)
        except BaseException:
            # The engine can end the turn normally after this, as it does for a
            # completion check, so nothing later would show the total is short.
            run.failed_requests += 1
            run.unknown_usage += 1
            raise
        run.completions += 1
        usage = response.usage
        if usage is None or not usage.prompt_tokens:
            run.unknown_usage += 1
            return response
        if run.completions + run.failed_requests == 1:
            run.first_input = usage.prompt_tokens
        if after_resume:
            run.resumed_input = usage.prompt_tokens
            if usage.cache_reported:
                run.resumed_cached = usage.cache_read_tokens
        run.input += usage.prompt_tokens
        run.output += usage.completion_tokens
        if usage.cache_reported:
            run.calls_reporting_cache += 1
            run.cached += usage.cache_read_tokens
        return response

    def connect() -> Any:
        nonlocal complete
        fresh = make_provider()
        complete, fresh.complete = fresh.complete, measured
        # Agents fork their provider; keep them on the measured one.
        fresh.fork = lambda *args, **kwargs: fresh
        return fresh

    complete: Any = None
    provider = bench.provider = connect()
    history: List[Message] = []
    compaction = bench.compaction()
    if compaction:
        rewrite = bench.store.override_engagement_messages

        def counted(*args: Any, **kwargs: Any) -> None:
            # The engine keeps the old history when this save fails.
            rewrite(*args, **kwargs)
            run.compactions += 1

        bench.store.override_engagement_messages = counted  # type: ignore[method-assign]

    def add(message: Message) -> None:
        history.append(message)
        bench.store.append_message(message)

    add(Message(role="system", content=bench.system_prompt()))
    started = time.monotonic()
    try:
        if scenario.fixture.agent_type is not None:
            run.answer = await bench.run_agent(scenario.prompts[0])
            run.completed = scenario.check(run, bench)
            return run
        for run.turn, prompt in enumerate(scenario.prompts, start=1):
            if scenario.resume and run.turn > 1:
                history = bench.reopen()
                provider = bench.provider = connect()
                resumed = True
            add(Message.user_turn(prompt))
            settings = bench.turn_settings()
            session = LoopSession(
                provider=provider,
                history=history,
                approval=Approval(),
                output=QuietSink(mock.MagicMock()),
                max_iterations=25,
                reasoning_effort=ReasoningEffort(effort),
                engagement_store=bench.store,
                knowledge_base=bench.knowledge_base,
                ledger=bench.ledger,
                kb_clip_threshold_bytes=bench.config.kb_clip_threshold_bytes,
                **settings,
                **compaction,
            )
            await ConversationEngine().run_loop(session)
            if "check_completion" in settings:
                run.checks += session.completion.checks
        run.answer = history[-1].content if history[-1].role == "assistant" else ""
        refused = [
            m.content for m in history if m.role == "tool" and "' not" in m.content[:90]
        ]
        run.invalid += [f"refused: {text[:200]}" for text in refused]
        run.completed = bool(run.answer) and scenario.check(run, bench)
        if name == "ssh":
            run.completed = run.completed and await _map_updated(bench)
    except Exception as exc:
        # Provider exceptions can include request URLs or credential fragments.
        run.error = type(exc).__name__
    finally:
        run.seconds = round(time.monotonic() - started, 1)
        bench.close()
    return run


async def _map_updated(bench: Workbench) -> bool:
    connections = await _recorded(bench, "connections")
    credentials = await _recorded(bench, "credentials")
    return any(
        row.get("relation") == "reaches"
        and row.get("provenance") == "observed"
        and row.get("port") == 22
        for row in connections
    ) and any(row.get("kind") == "ssh" for row in credentials)


def render_live(runs: Dict[str, List[Dict[str, Any]]]) -> str:
    lines = [
        "| Scenario | Completed | Completions | Failed requests | Checks | Tool calls "
        "| Loads | Invalid | First input | Total input | Cached | Output | Seconds |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, items in runs.items():
        count = len(items)

        def mean(key: str) -> str:
            values = [item[key] for item in items]
            if None in values:
                return "unknown"
            return f"{sum(values) / count:,.0f}"

        lines.append(
            f"| {SCENARIOS[name].title} "
            f"| {sum(item['completed'] for item in items)}/{count} "
            f"| {sum(item['completions'] for item in items) / count:.1f} "
            f"| {sum(item['failed_requests'] for item in items)} "
            f"| {sum(item['checks'] for item in items) / count:.1f} "
            f"| {sum(len(item['calls']) for item in items) / count:.1f} "
            f"| {sum(item['calls'].count('load_tools') for item in items) / count:.1f} "
            f"| {sum(len(item['invalid']) for item in items)} "
            f"| {mean('first_input')} | {mean('input')} | {mean('cached')} "
            f"| {mean('output')} | {mean('seconds')} |"
        )
    return "\n".join(lines)
