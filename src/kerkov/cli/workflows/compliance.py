"""Terminal front end for the compliance workflow."""

import asyncio
import copy
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from pydantic import ValidationError
from rich.markup import escape
from rich.text import Text

from kerkov.cli.workflows.render import run_view, runs_table, scan_endpoint
from kerkov.core.cancellable_task import InterruptedByUser, run_interruptible
from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.community_fixes import (
    CommunityFixStore,
    community_fix_catalog,
)
from kerkov.core.compliance.profile_sources import COMMIT_PATTERN, profile_catalog
from kerkov.core.compliance.projects import ProfileProjects
from kerkov.core.compliance.recommendation import BENCHMARKS, profile_goal
from kerkov.core.compliance.scap_catalog import scap_catalog, scap_preset
from kerkov.core.compliance.workflows import WorkflowRequest, WorkflowStore
from kerkov.core.conversation_engine import OutputSink
from kerkov.core.knowledge_base.models import (
    RESOURCE_SECTIONS,
    LedgerEntry,
    LedgerSection,
)
from kerkov.core.knowledge_base.ssh_access import project_ssh_access
from kerkov.core.logging.logger_factory import get_logger
from kerkov.core.process.ansi_strip import strip_ansi
from kerkov.core.run_workspace import get_current_workspace
from kerkov.core.workflows.compliance import ComplianceRun, merge_history
from kerkov.core.workflows.compliance_plan import is_community_plan, run_community_plan
from kerkov.core.workflows.context import WorkflowContext, WorkflowObserver
from kerkov.core.workflows.registry import WorkflowDefinition, mode_mismatch_notice

if TYPE_CHECKING:
    from kerkov.cli.kerkov_cli import KerkovCLI

logger = get_logger(__name__)
USAGE = (
    "Use /assess, /assess fix, /assess review, /assess restart or "
    "/workflow compliance runs, preview, apply or reassess. "
    "Pick a host from the list or supply its address and port."
)
MIN_PREFIX = 6
CUSTOM = "custom"
MANUAL = "manual"
_NO_HOST = (
    "No IP or domain asset is recorded. Use /asset add ip <address> "
    "or /asset add domain <name>, then /assess."
)


class SetupCancelled(Exception):
    """The operator backed out of a setup prompt."""


class TerminalObserver(WorkflowObserver):
    """Narrate each stage change through the CLI's output sink."""

    def __init__(self, sink: OutputSink) -> None:
        self.sink = sink
        self.stage: Optional[str] = None

    def updated(self, projection: Dict[str, Any]) -> None:
        stage = projection.get("stage")
        # The finished record is rendered in full once the run returns.
        if stage != self.stage and stage != "finished":
            self.sink.info(
                escape(f"Compliance {stage}: {projection.get('detail', '')}")
            )
        self.stage = stage


def engagement_workspace() -> Path:
    workspace = get_current_workspace()
    if workspace is None:
        raise ValueError(
            "Start or resume an engagement first; compliance runs are saved in "
            "its workspace."
        )
    return workspace


def load_run(workspace: Path, token: str) -> Dict[str, Any]:
    """Load one run by its full ID or a unique prefix of a recent run's ID."""
    store = WorkflowStore(workspace)
    token = token.strip().lower()
    if re.fullmatch(r"[a-f0-9]{32}", token):
        return store.load(token)
    if not re.fullmatch(rf"[a-f0-9]{{{MIN_PREFIX},31}}", token):
        raise ValueError(
            f"Give a run ID, or at least {MIN_PREFIX} characters of one, from "
            "/workflow compliance runs."
        )
    matches = [record for record in store.list() if record["id"].startswith(token)]
    if not matches:
        raise ValueError(f"No recent compliance run starts with {token}.")
    if len(matches) > 1:
        raise ValueError(f"{token} matches several runs; give more characters.")
    return matches[0]


def validated(data: Dict[str, Any]) -> WorkflowRequest:
    try:
        return WorkflowRequest.model_validate(data)
    except ValidationError as exc:
        error = exc.errors(include_url=False)[0]
        field = ".".join(str(part) for part in error["loc"])
        raise ValueError(f"Invalid compliance settings ({field}): {error['msg']}")


def apply_request(record: Dict[str, Any]) -> WorkflowRequest:
    """The previewed run's own request, re-issued as an apply of that preview."""
    if record.get("status") != "previewed":
        raise ValueError(
            "Only a completed preview can be applied; this run is "
            f"{record.get('status')}. Preview again first."
        )
    data = copy.deepcopy(record["request"])
    if data.get("scap_fixes_of") and not _reviewed_selection(record):
        raise ValueError(
            "Select individual checks and preview them first with "
            f"/workflow compliance preview {scan_endpoint(record['request'], include_default=True)}."
        )
    data.update(action="apply", preview_id=record["id"], assessment_of=None)
    if data.get("remediation"):
        data["remediation"]["check"] = False
    return validated(data)


def reassess_request(record: Dict[str, Any]) -> WorkflowRequest:
    """A recovery assessment of a saved run, with its original asset and settings."""
    if not (record.get("plan") or {}).get("profile"):
        raise ValueError(
            "This run has no prepared profile to reassess. Start a new "
            "assessment with /assess."
        )
    data = copy.deepcopy(record["request"])
    data.update(
        action="assess",
        assessment_of=record["id"],
        preview_id=None,
        remediation=None,
        bootstrap_python=False,
        community_fixes_of=None,
        community_fix_id=None,
        scap_fixes_of=None,
        scap_rule_ids=None,
        scap_selection=None,
    )
    return validated(data)


async def _choose(
    cli: "KerkovCLI",
    message: str,
    options: List[tuple],
    default: Optional[str] = None,
    *,
    filter_hint: Optional[str] = None,
    initial_count: Optional[int] = None,
) -> str:
    selected = await cli.input_manager.choose(
        message,
        options,
        default=default,
        filter_hint=filter_hint,
        initial_count=initial_count,
    )
    if selected is None:
        raise SetupCancelled()
    return selected


def _has_snapshot(record: Dict[str, Any]) -> bool:
    plan = record.get("plan")
    return bool(
        not record.get("persistence_error")
        and isinstance(plan, dict)
        and plan.get("profile")
        and plan.get("files")
    )


def _restartable(record: Dict[str, Any]) -> bool:
    return record["request"]["action"] == "assess" and _has_snapshot(record)


def _automatic_source(record: Dict[str, Any]) -> bool:
    if record["status"] != "attention" or record.get("persistence_error"):
        return False
    if _restartable(record):
        report = record.get("after") or record.get("before") or {}
        return report.get("has_automatic_candidates") is not False
    return bool(
        record["request"]["action"] == "apply"
        and record.get("after")
        and isinstance(record.get("scap_followup"), list)
        and record.get("scap_followup")
        and _can_preview_scap(record)
    )


async def restart_request(cli: "KerkovCLI", token: Optional[str]) -> WorkflowRequest:
    """Pick an assessment in this engagement and reuse only its scan settings."""
    workspace = engagement_workspace()
    if token is not None:
        record = await asyncio.to_thread(load_run, workspace, token)
        if not _restartable(record):
            raise ValueError(
                "Choose an assessment with a saved profile using /assess restart "
                "or start a new one with /assess."
            )
        return reassess_request(record)

    return reassess_request(await _pick_run(cli, workspace, "restart"))


_PICKER_TITLES = {
    "show": "Review checks and evidence",
    "restart": "Restart assessment",
    "reassess": "Recheck a host without applying fixes",
    "fix": "Automatic fixes · choose a scan to preview, apply and verify",
    "preview": "Choose results to preview fixes",
    "apply": "Choose a saved preview to review before applying",
}


async def _supports_action(
    cli: "KerkovCLI", action: str, record: Dict[str, Any]
) -> bool:
    if action == "show":
        return True
    if not _has_snapshot(record):
        return False
    if action == "restart":
        return _restartable(record)
    if action == "reassess":
        return True
    if action == "apply":
        request = record["request"]
        if record["status"] != "previewed" or request["action"] != "preview":
            return False
        if request.get("scap_fixes_of"):
            return _reviewed_selection(record)
        return bool(
            record["plan"].get("remediation")
            and (not request.get("community_fix_id") or _reviewed_role(record))
        )
    if action == "fix":
        if not _automatic_source(record):
            return False
    elif action == "preview" and _after_prerequisites(record):
        return True
    return bool(_can_preview_scap(record) or await _assessment_role(cli, record))


def _run_option(record: Dict[str, Any], *, automatic: bool = False) -> str:
    request = record["request"]
    endpoint = scan_endpoint(request, include_default=True)
    stamp = record["created_at"][:19].replace("T", " ")
    status = "interrupted" if record["status"] == "running" else record["status"]
    action = {"assess": "Scan", "preview": "Preview", "apply": "Apply"}[
        request["action"]
    ]
    selection = request.get("scap_rule_ids") or []
    if automatic and request["action"] == "apply":
        count = len(record["scap_followup"])
        noun = "fix" if count == 1 else "fixes"
        action = f"Rescan ({count} new automatic {noun})"
    elif selection:
        action += f" ({len(selection)} selected)"
    elif request.get("community_fix_id"):
        action += " (whole role)"
    report = record.get("after") or record.get("before") or {}
    failures = report.get("counts", {}).get("failed")
    if status == "attention":
        status = f"{failures} failed" if failures else "needs review"
    elif status == "previewed":
        status = "ready"
    label = f"{endpoint} · {record['label']} · {action} · {status} · {stamp} UTC"
    return " ".join(strip_ansi(label).split())


async def _pick_run(
    cli: "KerkovCLI", workspace: Path, action: str, host: Optional[str] = None
) -> Dict[str, Any]:
    """Select saved evidence without using a host as authority to run a plan."""
    store = WorkflowStore(workspace)
    records = await asyncio.to_thread(store.list)
    superseded = {
        row["request"].get("scap_fixes_of")
        for row in records
        if action == "fix"
        and row["request"]["action"] == "apply"
        and row["status"] in {"attention", "verified"}
        and row.get("after")
    }
    choices = {}
    options = []
    for record in records:
        if record["id"] in superseded:
            continue
        request = record["request"]
        if host is not None and host.casefold() not in {
            request["scan"]["host"].casefold(),
            scan_endpoint(request, include_default=True).casefold(),
        }:
            continue
        if not await _supports_action(cli, action, record):
            continue
        choices[record["id"]] = record
        options.append((record["id"], _run_option(record, automatic=action == "fix")))
    if not options:
        if action == "apply":
            raise ValueError("No matching preview is ready. Preview fixes first.")
        if action == "fix":
            raise ValueError(
                "No matching assessment supports automatic fixes. Run /assess to "
                "scan a host or /assess review to inspect saved checks."
            )
        raise ValueError("No matching results in this engagement. Start with /assess.")
    selected = await _choose(
        cli,
        _PICKER_TITLES[action],
        options,
        filter_hint="Filter by host, port or profile",
    )
    if get_current_workspace() != workspace:
        raise ValueError("The engagement changed. Choose a host again.")
    record = choices[selected]
    if await asyncio.to_thread(store.load, selected) != record:
        raise ValueError("Saved results changed. Choose a host again.")
    return record


def _legacy_id(action: str, token: Optional[str]) -> bool:
    # Preserve previously printed commands. The new fix command only takes hosts.
    return bool(action != "fix" and token and re.fullmatch(r"[a-f0-9A-F]{6,32}", token))


async def _saved_run(
    cli: "KerkovCLI", action: str, token: Optional[str]
) -> Dict[str, Any]:
    workspace = engagement_workspace()
    if token is not None and _legacy_id(action, token):
        # A short hexadecimal DNS name can also look like a legacy run prefix.
        records = await asyncio.to_thread(WorkflowStore(workspace).list)
        if any(
            r["request"]["scan"]["host"].casefold() == token.casefold() for r in records
        ):
            raise ValueError("Include the SSH port to disambiguate this host.")
        return await asyncio.to_thread(load_run, workspace, token)
    return await _pick_run(cli, workspace, action, token)


async def _text(
    cli: "KerkovCLI", label: str, default: str = "", required: bool = True
) -> str:
    while True:
        try:
            value = await cli.input_manager.get_text(
                f"<b>{label}:</b> ", default=default
            )
        except (KeyboardInterrupt, EOFError):
            raise SetupCancelled()
        value = value.strip()
        if value or not required:
            return value
        cli.console.print(f"[yellow]{label} is required.[/yellow]")


def _host_label(row: LedgerEntry) -> str:
    entry = row.entry
    name = f" — {entry['name']}" if entry.get("name") else ""
    return f"#{row.id} {entry.get('value')}{name} ({row.section.value[:-1]})"


def _prepared_profiles(root: Path) -> Dict[str, Dict[str, Any]]:
    projects = {item["url"]: item for item in ProfileProjects(root).list()}
    return {
        entry["id"]: {**projects[entry["url"]], "name": entry["name"]}
        for entry in profile_catalog()
        if entry["url"] in projects
        and COMMIT_PATTERN.fullmatch(str(projects[entry["url"]].get("commit")))
    }


def _verified_project(root: Path, project: Dict[str, Any]) -> str:
    current = ProfileProjects(root).get(project["url"], verify=True)
    if (
        not current
        or current["profile"] != project["profile"]
        or current.get("commit") != project["commit"]
    ):
        raise ValueError("The prepared profile changed. Choose it again with /assess.")
    return str(current["profile"])


async def _choose_benchmark(cli: "KerkovCLI", profiles: list[tuple[str, str]]) -> str:
    """Offer short menus while keeping direct profile search one keystroke away."""
    menu = {**BENCHMARKS, "other": "Other profiles"}
    while True:
        choice = await _choose(
            cli,
            "Benchmark",
            [*menu.items(), *profiles],
            filter_hint="Choose below or search all profiles",
            initial_count=len(menu),
        )
        if choice not in menu:
            return choice
        matches = []
        for key, label in profiles:
            goal = profile_goal(key)
            if choice == goal or (choice == "other" and goal not in BENCHMARKS):
                matches.append((key, label))
        selected = await _choose(
            cli,
            f"{menu[choice]} · choose a profile",
            [*matches, ("back", "‹ Back to benchmarks")],
            filter_hint="Filter by OS or profile",
        )
        if selected == "back":
            continue
        if selected not in dict(matches):
            raise ValueError("The selected profile is unavailable. Run /assess again.")
        return selected


async def _choose_profile(
    cli: "KerkovCLI", action: str
) -> tuple[Optional[dict], Optional[dict], Optional[str]]:
    baselines = builtin_baselines()
    profiles = [(b["id"], f"{b['name']} — {b['platform']}") for b in baselines]
    presets = {}
    prepared = {}
    root = getattr(cli.config, "compliance_projects_dir", None)
    if action == "assess":
        by_platform = sorted(
            scap_catalog(),
            key=lambda item: (
                item["openscap"]["distribution"],
                int(item["openscap"]["version"].partition(".")[0]),
                item["name"],
            ),
        )
        presets = {item["id"]: item for item in by_platform}
        profiles.extend(
            (
                key,
                f"{item['name']} — OpenSCAP · SSG {item['release'].partition('-')[0]}",
            )
            for key, item in presets.items()
        )
        if root:
            try:
                prepared = await asyncio.to_thread(_prepared_profiles, Path(root))
            except OSError:
                cli.console.print("Could not list prepared Cinc profiles.")
            profiles.extend(
                (key, f"{item['name']} — prepared Cinc · {item['commit'][:12]}")
                for key, item in prepared.items()
            )
    profiles.append((CUSTOM, "Existing profile project (enter a path)"))
    if action == "assess":
        choice = await _choose_benchmark(cli, profiles)
    else:
        choice = await _choose(
            cli, "Baseline", profiles, filter_hint="Filter by OS or benchmark"
        )
    baseline = next((b for b in baselines if b["id"] == choice), None)
    preset = presets.get(choice)
    if preset:
        cli.console.print(
            Text(
                f"{preset['platform']} · {preset['filename']} · {preset['url']}\n"
                f"{preset['openscap']['profile_id']}\n"
                f"{preset.get('coverage', preset['description'])}\n"
                "Requires Ansible on the controller and Python and OpenSCAP on "
                "the host. Fix previews require root or noninteractive sudo."
            )
        )
    project = None
    if root and choice in prepared:
        project = await asyncio.to_thread(
            _verified_project, Path(root), prepared[choice]
        )
    return baseline, preset, project


async def collect_request(cli: "KerkovCLI", action: str) -> WorkflowRequest:
    """Prompt for one assess or preview request, prefilled from the ledger."""
    ledger = cli.get_resource_ledger()
    if ledger is None:
        raise ValueError(_NO_HOST)
    rows = await ledger.list(sections=(*RESOURCE_SECTIONS, LedgerSection.CREDENTIALS))
    hosts = [
        row
        for row in rows
        if row.id is not None
        and row.section in RESOURCE_SECTIONS
        and row.entry.get("kind") in {"ip", "domain"}
    ]
    if not hosts:
        raise ValueError(_NO_HOST)
    host_id = int(
        await _choose(
            cli,
            "Host to assess",
            [(str(row.id), _host_label(row)) for row in hosts],
            filter_hint="Filter by name or address",
        )
    )
    host = next(row for row in hosts if row.id == host_id)
    baseline, preset, project = await _choose_profile(cli, action)

    prefill: Dict[str, Any] = {}
    access = project_ssh_access(rows, host_id) or {}
    candidates = access.get("candidates", [])
    if candidates:
        options = [
            (
                str(index),
                "{user}@{host}:{port} key {key}".format(
                    user=c["fields"].get("user"),
                    host=host.entry.get("value"),
                    port=c["fields"].get("port", "?"),
                    key=c["fields"].get("private_key_file", "?"),
                ),
            )
            for index, c in enumerate(candidates)
        ]
        picked = await _choose(
            cli,
            "Recorded SSH access",
            options + [(MANUAL, "Enter connection details manually")],
        )
        if picked != MANUAL:
            prefill = candidates[int(picked)]["fields"]

    scan: Dict[str, Any] = {"host": host.entry["value"]}
    scan["user"] = await _text(cli, "SSH user", str(prefill.get("user", "")))
    port = await _text(cli, "SSH port", str(prefill.get("port", 22)))
    if not port.isdigit():
        raise ValueError("The SSH port must be a number.")
    scan["port"] = int(port)
    scan["private_key_file"] = await _text(
        cli, "Private key file", str(prefill.get("private_key_file", ""))
    )
    scan["known_hosts_file"] = await _text(
        cli, "Trusted known_hosts file", str(prefill.get("known_hosts_file", ""))
    )
    scan["sudo"] = (
        await _choose(
            cli,
            "Run checks with sudo?",
            [("yes", "Yes"), ("no", "No")],
            default="no" if prefill.get("sudo") is False else "yes",
        )
        == "yes"
    )

    remediation = None
    if baseline:
        scan["profile"] = baseline["profile"]
    elif preset:
        scan["profile"] = preset["filename"]
        if "sha256" in preset["openscap"]:
            scan["openscap"] = preset["openscap"]
    else:
        scan["profile"] = project or await _text(cli, "Profile project directory")
        inputs = await _text(cli, "Inputs file (optional)", required=False)
        if inputs:
            scan["inputs_file"] = inputs

    if action == "preview":
        cli.console.print(
            "[dim]Preview checks for Python 3 without installing it. "
            "Apply can install missing Python 3 on supported hosts. "
            "Tool approvals still apply.[/dim]"
        )
        if not baseline:
            profile = await _text(cli, "Saved Ansible profile")
            playbook = await _text(cli, "Playbook")
            alias = await _text(cli, "Ansible host alias")
            if alias in {"all", "ungrouped"}:
                raise ValueError("Choose a single host alias, not an inventory group.")
            vars_file = await _text(cli, "Variables file (optional)", required=False)
            remediation = {
                "action": "run",
                "profile": profile,
                "playbook": playbook,
                "limit": alias,
                "check": True,
                "bootstrap_python": True,
                "vars_files": [vars_file] if vars_file else [],
            }

    return validated(
        {
            "action": action,
            "resource_id": host_id,
            "baseline_id": baseline["id"] if baseline else None,
            "scap_preset_id": preset["id"] if preset else None,
            "scan": scan,
            "remediation": remediation,
            "bootstrap_python": action == "preview",
        }
    )


def build_context(cli: "KerkovCLI") -> WorkflowContext:
    """Bind a run to the CLI's live engagement, ledger and approval path."""
    return WorkflowContext(
        config=cli.config,
        workspace=get_current_workspace,
        context_id=lambda: cli.engagement_store.engagement_id,
        ledger=lambda: cli.get_resource_ledger(),
        approval=cli.interactive_approval,
        closed=lambda: False,
        sink=cli.output_sink,
        observer=TerminalObserver(cli.output_sink),
        remember=cli._append_message_to_conversation,
    )


async def start_run(
    cli: "KerkovCLI",
    definition: WorkflowDefinition,
    request: WorkflowRequest,
    *,
    continuing: bool = False,
) -> Dict[str, Any]:
    """Prepare, execute and record one gated run, then show its outcome."""
    run = ComplianceRun(build_context(cli), request)
    try:
        run.publish()
        # The engine only watches for Escape/Ctrl-C inside its turn; without the
        # watcher here, Ctrl-C during readiness would exit the whole CLI.
        await run_interruptible(run.prepare(), cli.input_manager)
        if is_community_plan(run):
            async with cli.terminal_turn():
                # End the terminal turn even when Stop interrupts a pending tool row.
                run.output.start_turn()
                try:
                    await run_community_plan(
                        run, cli.engine, cli.tools, cli.input_manager
                    )
                finally:
                    run.output.end_turn()
        elif not run.saved_evidence_preview:
            await cli.run_workflow_turn(
                run.plan_message(),
                approval=run,
                output=run.output,
                overlay=definition.overlay,
                tool_groups=definition.tool_groups,
            )
    except InterruptedByUser:
        pass
    except Exception as exc:
        expected = isinstance(exc, (ValueError, OSError))
        if not expected:
            logger.exception(f"Compliance workflow failed: {exc}")
        run.failed = True
        run.record["detail"] = (
            str(exc)
            if expected
            else "Workflow failed. Review saved evidence and the session log."
        )
        if run.record["stage"] == "readiness":
            run.record["readiness"].append(
                {
                    "name": "Readiness",
                    "status": "blocked",
                    "detail": run.record["detail"],
                }
            )
    finally:
        await run.finish(cli.input_manager)
        cli.input_manager.reset_interrupt()
    if run.fell_short:
        cli._hold_queued_messages()
    record = run.projection()
    if continuing and record["status"] == "previewed":
        cli.console.print(run_view(record, compact=True))
    else:
        await _show_run(cli, record)
    return record


def _catalog_role(**match: object) -> Optional[dict]:
    for role in community_fix_catalog():
        if role["scope"] == "Whole role" and all(
            role[key] == value for key, value in match.items()
        ):
            return role
    return None


async def _assessment_role(cli: "KerkovCLI", record: Dict[str, Any]) -> Optional[dict]:
    if record["status"] != "attention" or not _restartable(record):
        return None
    request = WorkflowRequest.model_validate(record["request"])
    scan = request.scan
    plan = record["plan"]
    source = (plan.get("profile_bundle") or {}).get("source") or {}
    evidence = record.get("after") or record.get("before") or {}
    root = getattr(cli.config, "compliance_projects_dir", None)
    if not (
        root
        and not (request.baseline_id or plan.get("baseline") or request.custom_profile)
        and not (request.remediation or scan.openscap or request.scap_preset_id)
        and (scan.user == "root" or scan.sudo)
        and source.get("verification") == "cache-verified"
        and evidence.get("engine") == "cinc"
        and evidence.get("status") == "completed"
        and evidence.get("evidence_status") == "scanned"
        and evidence.get("profile_error_count") == 0
        and evidence.get("counts", {}).get("failed")
        and evidence.get("target")
        == {"host": scan.host, "user": scan.user, "port": scan.port}
        and evidence.get("sudo") == scan.sudo
        and request.signature() == record.get("signature")
    ):
        return None

    def resolve() -> Optional[dict]:
        role = _catalog_role(profile_url=source.get("url"))
        if not role:
            return None
        try:
            return CommunityFixStore(Path(root)).resolve_role(
                role["id"], role["profile_url"]
            )
        except (OSError, ValueError):
            return None

    return await asyncio.to_thread(resolve)


def _role_notice(cli: "KerkovCLI", role: dict) -> None:
    cli.console.print(
        Text.assemble(
            (
                f"Whole role · {role['name']} · {role['publisher']} {role['version']}\n",
                "bold yellow",
            ),
            f"{role['url']} · revision {role['revision']}\n",
            "The role can change settings beyond failed checks and interrupt access. "
            "Even a check-mode preview can make changes. Tool approvals still apply.\n",
            role["note"],
        )
    )


def _reviewed_role(record: Dict[str, Any]) -> Optional[dict]:
    plan = record["plan"]
    reviewed = plan.get("community_fix") or {}
    files = plan["files"]
    result = record.get("remediation") or {}
    if not (
        reviewed.get("id") == record["request"]["community_fix_id"]
        and result.get("success") is True
        and result.get("check") is True
        and files.get("playbook")
        and result.get("playbook_sha256") == files["playbook"]
        and reviewed.get("playbook_sha256")
        == files.get("source_playbook", files["playbook"])
    ):
        return None
    return _catalog_role(
        id=reviewed["id"],
        revision=reviewed.get("revision"),
        profile_url=reviewed.get("profile_url"),
    )


def _can_preview_scap(record: Dict[str, Any]) -> bool:
    request = record["request"]
    scan = request["scan"]
    preset = scap_preset(request.get("scap_preset_id"))
    if not (
        preset
        and _has_snapshot(record)
        and scan.get("profile") == preset.filename
        and preset.matches_settings(scan.get("openscap"))
        and (
            not preset.latest
            or (record["plan"].get("scap_source") or {}).get("datastream_sha256")
            == scan["openscap"]["sha256"]
        )
        and (scan.get("user") == "root" or scan.get("sudo"))
    ):
        return False
    if record["status"] == "previewed":
        return bool(
            request["action"] == "preview"
            and request.get("scap_fixes_of")
            and (record["plan"].get("scap_fixes") or {}).get("available")
        )
    report = record.get("after") or record.get("before") or {}
    return bool(
        record["status"] == "attention"
        and request["action"] in {"assess", "apply"}
        and report.get("engine") == "openscap"
        and report.get("evidence_status") == "scanned"
        and report.get("xccdf_counts", {}).get("fail")
    )


def _reviewed_selection(record: Dict[str, Any]) -> bool:
    selected = record["request"].get("scap_rule_ids") or []
    fixes = (record.get("plan") or {}).get("scap_fixes") or {}
    return bool(
        record["status"] == "previewed"
        and selected
        and _can_preview_scap(record)
        and sorted(selected) == fixes.get("selected")
        and set(selected) <= {item["id"] for item in fixes["available"]}
        and record["plan"].get("remediation")
    )


def _after_prerequisites(record: Dict[str, Any]) -> bool:
    result = record.get("remediation") or {}
    if not (
        record["status"] == "attention"
        and record["request"]["action"] == "apply"
        and result.get("prerequisites_only")
        and result.get("success")
        and _has_snapshot(record)
        and record.get("after")
    ):
        return False
    request = WorkflowRequest.model_validate(record["request"])
    scan = request.scan
    if (
        scan.openscap
        or not request.preview_id
        or request.signature() != record.get("signature")
        or record["after"].get("target")
        != {"host": scan.host, "user": scan.user, "port": scan.port}
        or record["after"].get("sudo") != scan.sudo
    ):
        return False
    params = request.remediation
    if not params:
        return bool(
            request.baseline_id
            or (request.community_fix_id and request.community_fixes_of)
        )
    return bool(
        params.profile
        and params.playbook
        and params.playbook.isidentifier()
        and params.limit.isidentifier()
        and params.limit not in {"all", "ungrouped"}
        and not params.inventory
        and not params.template
        and params.action == "run"
    )


async def _choose_fixes(cli: "KerkovCLI", available: List[dict]) -> List[str]:
    selected: set[int] = set()
    while True:
        options = []
        if selected:
            options.append(("preview", f"Preview selected fixes ({len(selected)})"))
        for index, fix in enumerate(available):
            mark = "✓" if index in selected else "○"
            label = " ".join(strip_ansi(f"{fix['title']} · {fix['id']}").split())
            options.append((str(index), f"{mark} {label}"))
        choice = await _choose(
            cli,
            "Toggle failed checks to preview",
            options,
            filter_hint="Filter by title or rule ID",
        )
        if choice == "preview" and selected:
            return [available[i]["id"] for i in sorted(selected)]
        index = int(choice)
        if index in selected:
            selected.remove(index)
        else:
            selected.add(index)


async def _preview_saved(
    cli: "KerkovCLI",
    definition: WorkflowDefinition,
    token: Optional[str],
    *,
    automatic: bool = False,
) -> Optional[WorkflowRequest]:
    record = await _saved_run(cli, "fix" if automatic else "preview", token)
    if automatic and not _automatic_source(record):
        raise ValueError(
            "Automatic fixes require a completed assessment with failed checks. Run /assess first."
        )
    if _after_prerequisites(record):
        # Reuse the operator's request, never generated inventory or playbook paths.
        data = copy.deepcopy(record["request"])
        data.update(action="preview", preview_id=None)
        if data.get("remediation"):
            data["remediation"]["check"] = True
        return validated(data)
    role = await _assessment_role(cli, record)
    if role:
        if automatic:
            _role_notice(cli, role)
            choice = await _choose(
                cli,
                "Apply the whole role after preview?",
                [
                    ("cancel", "Cancel and review checks"),
                    (
                        "fix",
                        "Automatic fixes · preview, apply the whole role and verify",
                    ),
                ],
            )
            if choice != "fix":
                raise SetupCancelled()
        request = record["request"]
        return validated(
            {
                "action": "preview",
                "resource_id": request["resource_id"],
                "scan": request["scan"],
                "community_fixes_of": record["id"],
                "community_fix_id": role["id"],
            }
        )
    if not _can_preview_scap(record):
        if (record.get("plan") or {}).get("profile_bundle") and not record["request"][
            "scan"
        ].get("openscap"):
            raise ValueError(
                "Review the Cinc findings manually. Preview requires failed checks on a "
                "cache-verified profile, root or sudo, and an imported matching role."
            )
        raise ValueError(
            "Choose a saved OpenSCAP catalog assessment with failed checks and "
            "root or sudo access, a preview with available fixes, or a verified "
            "prerequisite installation."
        )
    request = record["request"]
    settings = {
        "action": "preview",
        "resource_id": request["resource_id"],
        "scan": request["scan"],
        "scap_preset_id": request["scap_preset_id"],
        "scap_fixes_of": (
            record["id"]
            if record["status"] == "attention"
            else request["scap_fixes_of"]
        ),
    }
    if automatic:
        return validated({**settings, "scap_selection": "automatic"})
    if record["status"] == "attention":
        # Ask the shared planner which failures have eligible pinned tasks. This
        # evidence-only preview cannot be applied without a separate selection.
        record = await start_run(cli, definition, validated(settings))
        if not _can_preview_scap(record) or record["status"] != "previewed":
            return None
    available = record["plan"]["scap_fixes"]["available"]
    selected = await _choose_fixes(cli, available)
    return validated({**settings, "scap_rule_ids": selected})


async def _automatic_fixes(
    cli: "KerkovCLI", definition: WorkflowDefinition, token: Optional[str]
) -> None:
    workspace = engagement_workspace()
    request = await _preview_saved(cli, definition, token, automatic=True)
    if request is None:
        return
    cli.console.print(
        "Automatic fixes will preview, apply and verify. Tool approvals still apply."
    )
    preview = await start_run(cli, definition, request, continuing=True)
    if preview["status"] != "previewed" or not _has_snapshot(preview):
        return
    queue = cli.message_queue
    if (
        cli.input_manager.interrupt_requested.is_set()
        or get_current_workspace() != workspace
        or (queue is not None and queue.entries)
    ):
        cli.console.print(
            "Automatic fixes stopped. Review the saved preview to continue manually."
        )
        return
    if request.community_fix_id:
        if not _reviewed_role(preview):
            raise ValueError(
                "The whole-role preview could not be verified. Review the saved result."
            )
    else:
        fixes = preview["plan"].get("scap_fixes") or {}
        eligible = sorted(
            fix["id"]
            for fix in fixes.get("available", [])
            if fix.get("automatic") is True
        )
        if not eligible:
            cli.console.print("No automatic fixes are available. No changes were made.")
            if fixes.get("available"):
                cli.console.print(
                    _next_command(
                        "Choose individual fixes",
                        f"/workflow compliance preview {scan_endpoint(preview['request'], include_default=True)}",
                    )
                )
            return
        if not fixes.get("automatic") or eligible != fixes.get("selected"):
            raise ValueError(
                "Automatic selection could not be verified. Review the saved preview."
            )
    await start_run(cli, definition, apply_request(preview))


def _next_command(label: str, command: str) -> Text:
    return Text.assemble(label, "\n", (command, "bold"))


async def _show_run(
    cli: "KerkovCLI", record: Dict[str, Any], *, details: bool = False
) -> None:
    cli.console.print(run_view(record, compact=not details))
    status = record["status"]
    request = record["request"]
    action = request["action"]
    stopped = status in {"failed", "blocked", "interrupted", "incomplete"}
    if status == "attention" and not (record.get("remediation") or {}).get(
        "prerequisites_only"
    ):
        cli.console.print(
            "Review the evidence for failed, errored or inconclusive checks."
        )
    if not _has_snapshot(record):
        if stopped and action == "assess":
            cli.console.print(_next_command("Start a new assessment", "/assess"))
        return

    endpoint = scan_endpoint(request, include_default=True)
    if role := await _assessment_role(cli, record):
        _role_notice(cli, role)
        label = "Preview the whole role after reviewing its scope"
        command = f"/workflow compliance preview {endpoint}"
    elif _after_prerequisites(record):
        label = "Prerequisites are ready. Preview the full fixes"
        command = f"/workflow compliance preview {endpoint}"
    elif _reviewed_selection(record):
        label = "After review, apply the selected fixes and verify"
        command = f"/workflow compliance apply {endpoint}"
    elif _can_preview_scap(record):
        if action == "assess" and not _automatic_source(record):
            cli.console.print("No remaining failures match the automatic fix list.")
        label = "Choose individual fixes to preview without changing the host"
        command = f"/workflow compliance preview {endpoint}"
    elif (
        status == "previewed"
        and action == "preview"
        and record["plan"].get("remediation")
        and not request.get("scap_fixes_of")
    ):
        label = "Apply only after reviewing the plan and evidence"
        if request.get("community_fix_id"):
            role = _reviewed_role(record)
            if not role:
                cli.console.print(
                    "Review the role manually. Its preview no longer matches the catalog or playbook."
                )
                return
            _role_notice(cli, role)
            label = "After review, apply the whole role and verify"
        if (record.get("remediation") or {}).get("prerequisites_only"):
            label = "Install prerequisites only, then preview the fixes again"
        command = f"/workflow compliance apply {endpoint}"
    elif stopped and action == "assess":
        label = "Restart assessment"
        command = "/assess restart"
    elif (
        status == "attention"
        and action == "apply"
        and (record.get("remediation") or {}).get("prerequisites_only")
    ):
        label = "Preview the fixes again"
        command = "/workflow compliance preview"
    elif status == "attention" or stopped:
        if (
            status == "attention"
            and action == "assess"
            and (record["plan"].get("profile_bundle") or {}).get("source")
        ):
            cli.console.print(
                "No verified role is ready for this assessment. Review failed checks manually."
            )
        label = "Recheck the host without applying fixes"
        command = f"/workflow compliance reassess {endpoint}"
    else:
        return
    if _automatic_source(record) and (role or _can_preview_scap(record)):
        message = "Automatic fixes · choose a host, preview, apply and verify"
        if action == "apply":
            count = len(record["scap_followup"])
            message = f"Automatic fixes · {count} newly applicable check" + (
                "s" if count != 1 else ""
            )
        cli.console.print(_next_command(message, "/assess fix"))
    cli.console.print(_next_command(label, command))


async def _confirm_preview(cli: "KerkovCLI", record: Dict[str, Any]) -> None:
    """Make the exact saved plan visible before applying a host-based choice."""
    workspace = engagement_workspace()
    cli.console.print(run_view(merge_history([record])[0], compact=True))
    if record["request"].get("community_fix_id"):
        role = _reviewed_role(record)
        if not role:
            raise ValueError("The role changed. Preview the fixes again.")
        _role_notice(cli, role)
    endpoint = scan_endpoint(record["request"], include_default=True)
    choice = await _choose(
        cli,
        f"Apply this preview to {endpoint} and verify?",
        [("cancel", "Cancel"), ("apply", "Apply this preview and verify")],
    )
    if choice != "apply" or get_current_workspace() != workspace:
        raise SetupCancelled()


async def handle(
    cli: "KerkovCLI", definition: WorkflowDefinition, args: List[str]
) -> None:
    action = args[0].lower() if args else "runs"
    if action == "runs" and len(args) <= 1:
        workspace = engagement_workspace()
        records = merge_history(await asyncio.to_thread(WorkflowStore(workspace).list))
        if not records:
            cli.console.print(
                _next_command("No compliance runs in this engagement.", "/assess")
            )
            return
        cli.console.print(runs_table(records))
        cli.console.print(
            _next_command("Review controls and evidence", "/assess review")
        )
        return
    token = args[1] if len(args) == 2 else None
    if (
        action not in {*_PICKER_TITLES, "assess"}
        or len(args) > 2
        or (action == "assess" and token is not None)
    ):
        raise ValueError(USAGE)
    if cli.tool_approval_helper.non_interactive_auto_approve and not (
        action == "show" and _legacy_id(action, token)
    ):
        raise ValueError(
            "Run compliance workflows from the interactive CLI. "
            "--message auto-approves tool calls and cannot answer setup prompts."
        )
    try:
        if action == "show":
            record = await _saved_run(cli, action, token)
            await _show_run(cli, merge_history([record])[0], details=True)
            return
        if not cli.require_provider():
            return
        notice = mode_mismatch_notice(
            definition, cli.mode_manager.current_mode.mode_type
        )
        if notice:
            cli.console.print(f"[yellow]{escape(notice)}[/yellow]")
        if action == "fix":
            await _automatic_fixes(cli, definition, token)
            return
        if action == "restart":
            request = await restart_request(cli, token)
        elif action in {"apply", "reassess"}:
            record = await _saved_run(cli, action, token)
            if action == "apply":
                request = apply_request(record)
                if not _legacy_id(action, token):
                    await _confirm_preview(cli, record)
            else:
                request = reassess_request(record)
        elif action == "preview" and token is not None:
            preview = await _preview_saved(cli, definition, token)
            if preview is None:
                return
            request = preview
        else:
            request = await collect_request(cli, action)
    except SetupCancelled:
        cli.console.print("[dim]Compliance setup cancelled.[/dim]")
        return
    if request.community_fix_id:
        role = _catalog_role(id=request.community_fix_id)
        if role:
            _role_notice(cli, role)
    await start_run(cli, definition, request)
