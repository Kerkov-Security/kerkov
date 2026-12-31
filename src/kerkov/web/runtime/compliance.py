"""Adapt the core compliance workflow to this browser session's events."""

from __future__ import annotations

import asyncio
import os
import shlex
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from kerkov.core.automation.ansible import ansible_binary, ssh_inventory_host
from kerkov.core.automation.profiles import local_file
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.openscap import inspect_datastream
from kerkov.core.compliance.recommendation import (
    OS_RELEASE_PROBE,
    AssessmentGoal,
    recommend_profile,
)
from kerkov.core.compliance.review import (
    ControlQuery,
    ReviewEvidence,
    browse_controls,
    export_report,
    plan_fixes,
    review_control,
)
from kerkov.core.compliance.workflows import WorkflowRequest, WorkflowStore
from kerkov.core.docker_command import SubprocessCommandRunner
from kerkov.core.knowledge_base.models import RESOURCE_SECTIONS
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.workflows.compliance import (
    ComplianceRun,
    controller_blockers,
    merge_history,
)
from kerkov.core.workflows.compliance import read_evidence as read_artifact
from kerkov.core.workflows.compliance_chat import assessment_question
from kerkov.core.workflows.context import WorkflowContext, WorkflowObserver
from kerkov.core.workflows.registry import COMPLIANCE_WORKFLOW, mode_mismatch_notice
from kerkov.models.basic_models import ToolCall
from kerkov.tools.ansible_tool import AnsibleTool
from kerkov.tools.base_tool import BaseTool, ToolResult
from kerkov.tools.compliance_scan_tool import ComplianceScanParams, ComplianceScanTool
from kerkov.web.runtime.events import WebEventBus, WorkflowEventBus
from kerkov.web.runtime.output import WebOutputSink

if TYPE_CHECKING:
    from kerkov.web.runtime.session import WebKerkovSession

# Daphne allows 1 MiB per message. One code point can take 12 bytes in
# the JSON envelope when encoded as a pair of escaped UTF-16 surrogates.
_EXPORT_CHUNK_CHARS = 64 * 1024


def _console_result(projection: dict[str, Any]) -> dict[str, Any]:
    """Derive the draft at display time, including for runs saved before blocker codes."""
    run = projection.copy()
    run.pop("assessment_question", None)
    if (
        run.get("status") == "failed"
        and run["request"]["action"] == "assess"
        and not run["request"]["scan"].get("openscap")
        and not run.get("readiness_blocker")
    ):
        for prefix, code in (
            (
                "Docker is installed, but its daemon is not running or is unreachable.",
                "docker_daemon",
            ),
            (
                "Docker is installed, but this user cannot access the daemon.",
                "docker_permission",
            ),
            ("Install Docker and put its CLI on the controller PATH", "docker_cli"),
            ("Could not run the Docker CLI.", "docker_cli"),
        ):
            if run["detail"].startswith(prefix):
                run["readiness_blocker"] = code
                break
    question = assessment_question(run)
    if question:
        run["assessment_question"] = question
    return run


class WebWorkflowObserver(WorkflowObserver):
    """Publish run projections to the browser's compliance panel."""

    def __init__(self, bus: WebEventBus, context_id: Any, message_id: str) -> None:
        self.bus = bus
        self.context_id = context_id
        self.message_id = message_id

    def updated(self, projection: dict[str, Any]) -> None:
        self.bus.emit(
            "compliance.updated",
            {
                "context_id": self.context_id,
                "message_id": self.message_id,
                "run": _console_result(projection),
            },
        )


def compliance_readiness(session: WebKerkovSession) -> dict[str, Any]:
    """What the compliance view shows before a run; `prepare()` still enforces it."""
    return {
        "blockers": controller_blockers(session.config),
        "mode_notice": mode_mismatch_notice(
            COMPLIANCE_WORKFLOW, session.mode_manager.current_mode.mode_type
        ),
    }


def build_run(
    session: WebKerkovSession, request: dict[str, Any], message_id: str
) -> ComplianceRun:
    """Build a gated compliance run bound to this session's live state."""

    panel = WorkflowEventBus(session.bus, message_id)
    context = WorkflowContext(
        config=session.config,
        workspace=lambda: session.workspace_path,
        context_id=lambda: session.inventory.context_id,
        ledger=lambda: session.findings_ledger,
        approval=lambda: session.approval_strategy,
        closed=lambda: session._closed,
        sink=WebOutputSink(panel, stream=False),
        observer=WebWorkflowObserver(
            session.bus, session.inventory.context_id, message_id
        ),
        remember=session._append_message,
    )
    return ComplianceRun(context, WorkflowRequest.model_validate(request))


def is_community_plan(run: ComplianceRun) -> bool:
    """Match prepared catalog scans, selected SCAP fixes and verified community roles."""
    request = run.request
    if run.scap_preset is not None:
        return request.action in {"assess", "apply"}
    if request.community_fix_id:
        return True
    bundle = run.record["plan"].get("profile_bundle") or {}
    source = bundle.get("source") or {}
    return (
        request.action == "assess"
        and not request.baseline_id
        and not request.custom_profile
        and not request.scan.openscap
        and not request.remediation
        and source.get("verification") == "cache-verified"
    )


async def run_community_plan(
    session: WebKerkovSession, run: ComplianceRun, interrupt: EventInterrupt
) -> None:
    """Execute just the requested stage through the normal workflow and tool approvals."""

    async def call(kind: type[BaseTool], params: dict[str, Any], phase: str) -> None:
        if run.blocked or interrupt.interrupt_requested.is_set():
            return
        tool = next((t for t in session.tools if isinstance(t, kind)), None)
        if tool is None:
            raise ValueError(f"The required tool for {phase} is unavailable.")
        run.output.tool_start(tool.name, params)
        decision, result = await session.engine.execute_tool_call(
            tool,
            ToolCall(
                tool_name=tool.name,
                parameters=params,
                call_id=f"{run.record['id']}-{phase}",
            ),
            approval=run,
            output=run.output,
            interrupt=interrupt,
            stop_sensitive=True,
        )
        if result is None:
            reason = decision.user_message or "The requested operation was declined."
            if not run.blocked:
                run.blocked = True
                run.record["detail"] = reason
            result = ToolResult(success=False, output="", error=reason)
        if result.success:
            run.output.tool_succeeded(tool.name, result)
        else:
            run.output.tool_failed(tool.name, result)
        await run.flush()

    token = set_current_workspace(run.workspace)
    try:
        await call(ComplianceScanTool, dict(run.scan), "assessment")
        before = run.record["before"]
        if (
            run.failed
            or run.blocked
            or run.request.action == "assess"
            or not before
            or not before["counts"]["failed"]
            or not run.remediation
        ):
            return
        verification = (
            run.verification_scan() if run.request.action == "apply" else None
        )
        await call(AnsibleTool, dict(run.remediation), run.request.action)
        # An unsuccessful apply can still make changes. Verify once, never reapply.
        if verification and run.remediation_attempted:
            await call(ComplianceScanTool, verification, "verification")
    finally:
        reset_current_workspace(token)


class RecommendationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["recommend"]
    resource_id: int = Field(gt=0, strict=True)
    goal: AssessmentGoal
    scan: ComplianceScanParams


async def recommend_for_host(
    session: WebKerkovSession,
    content: dict[str, Any],
    bus: WebEventBus,
    interrupt: EventInterrupt,
    message_id: str,
) -> None:
    """Read the selected host platform with the shared tool approval path."""

    if interrupt.interrupt_requested.is_set():
        return
    request = RecommendationRequest.model_validate(content)
    blockers = controller_blockers(session.config)
    if blockers:
        raise ValueError(blockers[0])
    workspace = session.workspace_path
    ledger = session.findings_ledger
    if workspace is None or ledger is None:
        raise ValueError("Open an engagement with host inventory first.")
    scan = request.scan
    error = ComplianceScanTool(config=session.config).validate_params(scan)
    if error:
        raise ValueError(error)
    rows = await ledger.list(sections=RESOURCE_SECTIONS)
    if not any(
        row.id == request.resource_id
        and row.entry.get("kind") in {"ip", "domain"}
        and row.entry.get("value") == scan.host
        for row in rows
    ):
        raise ValueError("Selected host changed. Refresh the inventory and retry.")

    def command() -> str:
        key = local_file(scan.private_key_file, workspace)
        known_hosts = local_file(scan.known_hosts_file, workspace)
        key_stat = key.stat()
        if key_stat.st_uid != os.getuid() or key_stat.st_mode & 0o077:
            raise ValueError(
                "SSH private key must be owned by you with owner-only permissions."
            )
        inventory = ssh_inventory_host(
            scan.host, scan.user, scan.port, str(key), str(known_hosts)
        )
        return shlex.join(
            [
                "ssh",
                "-nT",
                *shlex.split(inventory["ansible_ssh_common_args"]),
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=8",
                "-i",
                str(key),
                "-l",
                scan.user,
                "-p",
                str(scan.port),
                "--",
                scan.host,
                OS_RELEASE_PROBE,
            ]
        )

    params = {
        "command": await asyncio.to_thread(command),
        "mode": "one_shot",
        "stdio": "pipe",
        "timeout": 15,
        "no_output_timeout": 12,
    }
    tool = next(tool for tool in session.tools if tool.name == "exec")
    output = WebOutputSink(bus, stream=False)
    token = set_current_workspace(workspace)
    try:
        output.tool_start(tool.name, params)
        approval, result = await session.engine.execute_tool_call(
            tool,
            ToolCall(tool_name=tool.name, parameters=params, call_id=message_id),
            approval=session.approval_strategy,
            output=output,
            interrupt=interrupt,
            stop_sensitive=True,
        )
    finally:
        reset_current_workspace(token)
    if result is None:
        raise ValueError(approval.user_message or "Host detection was declined.")
    if not result.success or (result.metadata or {}).get("exit_code") != 0:
        detail = (result.error or result.output or "").strip()[-1000:]
        result.success = False
        result.error = detail or "Could not read the host platform over SSH."
        output.tool_failed(tool.name, result)
        raise ValueError(result.error)
    output.tool_succeeded(tool.name, result)
    bus.emit("compliance.recommended", recommend_profile(result.output, request.goal))


async def list_runs(session: WebKerkovSession, content: dict[str, Any]) -> None:
    context_id = session.inventory.context_id
    workspace = session.workspace_path
    if content.get("context_id") != context_id or workspace is None:
        return
    requested_run = session.compliance_run
    records = await asyncio.to_thread(WorkflowStore(workspace).list)
    if (
        session._closed
        or context_id != session.inventory.context_id
        or workspace != session.workspace_path
    ):
        return
    active = session.compliance_run or requested_run
    projection = (
        active.projection()
        if active is not None and active.context_id == context_id
        else None
    )
    session.bus.emit(
        "compliance.snapshot",
        {
            "context_id": context_id,
            "runs": [
                _console_result(run) for run in merge_history(records, projection)
            ],
        },
    )


async def read_evidence(session: WebKerkovSession, content: dict[str, Any]) -> None:
    context_id = session.inventory.context_id
    workspace = session.workspace_path
    if content.get("context_id") != context_id or workspace is None:
        return
    request_id = content.get("request_id")
    if request_id is not None and (
        not isinstance(request_id, str) or not 1 <= len(request_id) <= 128
    ):
        return
    try:
        body = await asyncio.to_thread(
            read_artifact,
            workspace,
            content.get("run_id", ""),
            content.get("phase", ""),
        )
        success = True
    except (OSError, ValueError, TypeError):
        success = False
        body = "Evidence could not be read. Inspect the saved artifact references and refresh the assessment history."
    if (
        not session._closed
        and context_id == session.inventory.context_id
        and workspace == session.workspace_path
    ):
        session.bus.emit(
            "compliance.evidence",
            {
                "context_id": context_id,
                "run_id": content.get("run_id"),
                "request_id": request_id,
                "phase": content.get("phase"),
                "success": success,
                "body": body,
            },
        )


@dataclass
class DockerRecheck:
    """A controller observation for the next chat turn in this engagement."""

    request_id: str
    available: bool | None = None

    def prompt(self) -> str | None:
        if self.available is None:
            return None
        outcome = (
            "Docker responded."
            if self.available
            else "The check could not confirm Docker availability."
        )
        return (
            f"Last manual Docker check on the controller. {outcome} "
            "This did not test SSH, run an assessment, change settings or grant approval."
        )


async def _check_docker(session: WebKerkovSession) -> dict[str, Any]:
    blockers = controller_blockers(session.config)
    if blockers:
        return {"detail": blockers[0]}
    try:
        result = await SubprocessCommandRunner().docker_info()
    except (OSError, RuntimeError):
        return {
            "docker_available": False,
            "detail": "Could not check Docker on the controller. Try again.",
        }
    if result.success:
        return {"docker_available": True}
    if result.timed_out:
        return {
            "docker_available": False,
            "detail": "Docker did not respond within 10 seconds. Check again when it has started.",
        }
    if result.exit_code is None:
        return {
            "docker_available": False,
            "detail": "The controller could not start the Docker CLI. Check its installation and PATH.",
        }
    return {
        "docker_available": False,
        "detail": "Docker is still unavailable. Check Docker access from the same terminal that runs Kerkov.",
    }


async def read_compliance_details(
    session: WebKerkovSession,
    content: dict[str, Any],
    evidence: ReviewEvidence | None = None,
) -> None:
    """Serve local inspection and review requests for the active engagement."""
    context_id = session.inventory.context_id
    workspace = session.workspace_path
    if session._closed or content.get("context_id") != context_id or workspace is None:
        return
    request_id = content.get("request_id")
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        return
    event_type = content["type"]

    def read() -> dict[str, Any]:
        if event_type == "compliance.ansible.check":
            return {
                "ansible_available": ansible_binary() is not None,
                "ansible_supported": sys.platform != "win32",
            }
        if event_type == "compliance.datastream.inspect":
            path = content.get("path")
            if (
                not isinstance(path, str)
                or not 1 <= len(path) <= 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
            ):
                raise ValueError("Enter a local datastream path")
            sha256, profiles = inspect_datastream(local_file(path, workspace))
            return {
                "sha256": sha256,
                "profiles": profiles,
                "ansible_available": ansible_binary() is not None,
                "ansible_supported": sys.platform != "win32",
            }
        record = WorkflowStore(workspace).load(content.get("run_id", ""))
        if event_type == "compliance.fix.plan":
            return plan_fixes(workspace, record, evidence=evidence)
        if event_type == "compliance.controls":
            return browse_controls(
                workspace,
                record,
                ControlQuery.model_validate(content.get("query", {})),
                evidence=evidence,
            )
        if event_type == "compliance.export":
            return export_report(
                workspace, record, content.get("format", ""), evidence=evidence
            )
        profile, control_id = content.get("profile"), content.get("control_id")
        if (
            not isinstance(profile, str)
            or not isinstance(control_id, str)
            or not 1 <= len(profile) <= 1024
            or not 1 <= len(control_id) <= 1024
        ):
            raise ValueError("Select a control and its profile")
        return {
            "control": review_control(
                workspace, record, profile, control_id, evidence=evidence
            )
        }

    recheck = None
    try:
        if event_type == "compliance.docker.check":
            recheck = session.docker_recheck
            result = await _check_docker(session)
        else:
            result = await asyncio.to_thread(read)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        subject = {
            "compliance.ansible.check": "check Ansible on the controller",
            "compliance.datastream.inspect": "inspect the datastream",
        }.get(event_type, "load the saved assessment")
        result = {"detail": f"Could not {subject}: {exc}"}
    if (
        not session._closed
        and context_id == session.inventory.context_id
        and workspace == session.workspace_path
    ):
        if recheck is not None and recheck.request_id == request_id:
            recheck.available = result.get("docker_available")
        address = {
            "context_id": context_id,
            "run_id": content.get("run_id"),
            "request_id": request_id,
        }
        if (
            event_type == "compliance.export"
            and len(result.get("body", "")) > _EXPORT_CHUNK_CHARS
        ):
            if content.get("chunked") is not True:
                session.bus.emit(
                    event_type,
                    {
                        **address,
                        "detail": "Refresh the console and retry this large download. "
                        "Your saved assessment is unchanged.",
                    },
                )
                return
            body = result["body"]
            offsets = range(0, len(body), _EXPORT_CHUNK_CHARS)
            for index, offset in enumerate(offsets):
                session.bus.emit(
                    "compliance.export.chunk",
                    {
                        **address,
                        "index": index,
                        "body": body[offset : offset + _EXPORT_CHUNK_CHARS],
                    },
                )
            result = {
                "mime": result["mime"],
                "filename": result["filename"],
                "chunk_count": len(offsets),
            }
        session.bus.emit(event_type, {**address, **result})
