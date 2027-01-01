"""Bounded compliance outcomes for the operator's next conversation turn."""

from __future__ import annotations

import json
import re
from typing import Any

from kerkov.core.compliance.outcomes import display_counts
from kerkov.models.basic_models import Message

BLOCKERS = {
    "docker_cli": "The controller could not run the Docker CLI.",
    "docker_permission": "The controller user could not access the Docker daemon.",
    "docker_daemon": "The controller could not reach the Docker daemon.",
    "docker_timeout": "The controller timed out checking Docker.",
    "execution_disabled": "Execution is disabled on the controller.",
    "controller_platform": "The controller requires Linux, macOS or WSL.",
    "ansible": "Ansible is unavailable on the controller.",
}
SCAN_FAILURES = {
    "ssh_refused": "The SSH connection from the Cinc container was refused.",
    "ssh_unreachable": "The Cinc container could not reach the SSH endpoint.",
    "ssh_dns": "The Cinc container could not resolve the SSH hostname.",
    "ssh_trust": "SSH host key verification failed.",
    "ssh_auth": "SSH public-key authentication failed.",
    "ssh": "Cinc could not start an SSH session.",
    "sudo": "The assessment required noninteractive sudo.",
    "scanner": "The scanner could not provide a verified result.",
}
OUTCOMES = ("passed", "failed", "error", "skipped", "waived", "no_tests")


def _counts(record: dict[str, Any]) -> dict[str, int] | None:
    request = record["request"]
    # Recovery and saved previews carry older evidence in 'before'. An apply
    # without an 'after' has no current verification, even with a valid pre-scan.
    report = record.get("after")
    if request["action"] == "assess" and not request.get("assessment_of"):
        report = record.get("before")
    if not isinstance(report, dict):
        return None
    counts = report.get("counts")
    if not isinstance(counts, dict) or not all(
        type(counts.get(key)) is int and 0 <= counts[key] <= 1_000_000
        for key in OUTCOMES
    ):
        return None
    total = sum(counts[key] for key in OUTCOMES)
    if (
        not total
        or type(report.get("control_count")) is not int
        or total != report["control_count"]
    ):
        return None
    return {key: counts[key] for key in OUTCOMES}


def _facts(record: dict[str, Any]) -> dict[str, Any]:
    """Select bounded fields shared by the private outcome and editable question."""
    request = record["request"]
    scan = request["scan"]
    data: dict[str, Any] = {
        "action": request["action"],
        "status": record["status"],
        "engine": "OpenSCAP" if scan.get("openscap") else "Cinc",
    }
    host = scan["host"]
    port = scan.get("port", 22)
    if (
        type(port) is int
        and 0 < port <= 65535
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,252}|::[A-Fa-f0-9:]*", host)
    ):
        data.update(host=host, port=port)
    if re.fullmatch(r"[\w .()+-]{1,96}", record["label"]):
        data["profile"] = record["label"]
    if record.get("persistence_error"):
        data["saved"] = False
    else:
        data["run"] = record["id"][:12]
    code = record.get("readiness_blocker")
    blocker = BLOCKERS.get(code) if isinstance(code, str) else None
    readiness = record.get("readiness")
    if blocker and record["status"] == "failed":
        data["readiness"] = blocker
    elif (
        record["status"] == "failed"
        and isinstance(readiness, list)
        and any(
            isinstance(item, dict) and item.get("status") == "blocked"
            for item in readiness
        )
    ):
        data["readiness"] = "Preparation stopped before the assessment ran."
    elif record["status"] == "failed" and not scan.get("openscap"):
        failure = record.get("scan_failure")
        if isinstance(failure, str) and failure in SCAN_FAILURES:
            data["scan_failure"] = SCAN_FAILURES[failure]
    if record["status"] == "blocked":
        if record.get("block_reason") == "plan_changed":
            data["blocked"] = (
                "The selected asset or reviewed plan changed. Review the setup before restarting."
            )
        elif record.get("block_reason") == "approval_denied":
            data["blocked"] = (
                "Tool approval denied. Do not retry without a new operator request."
            )
    counts = _counts(record)
    if counts:
        data["control_outcomes"] = counts
    elif request["action"] in {"assess", "apply"}:
        data["verification"] = "No new verified assessment."
    if request["action"] == "apply":
        data["remediation_attempted"] = record.get("remediation_attempted") is True
        remediation = record.get("remediation")
        if (
            data["remediation_attempted"]
            and isinstance(remediation, dict)
            and remediation.get("success") is False
        ):
            data["remediation_failed"] = True
    return data


def assessment_question(record: dict[str, Any]) -> str | None:
    """Draft a question about one saved assessment without sending it."""
    if (
        record.get("status")
        not in ("passed", "attention", "failed", "blocked", "incomplete", "interrupted")
        or record.get("stage") != "finished"
        or record.get("persistence_error")
        or record["request"]["action"] != "assess"
        or not re.fullmatch(r"[a-f0-9]{32}", record["id"])
    ):
        return None
    facts = _facts(record)
    lines = [f"Run {facts['run']} · {facts['engine']} · {facts['status']}"]
    scope = []
    if "host" in facts:
        host = facts["host"]
        if ":" in host:
            host = f"[{host}]"
        scope.append(f"{host}:{facts['port']}")
    if "profile" in facts:
        scope.append(f"“{facts['profile']}”")
    if scope:
        lines.append(" · ".join(scope))
    if "readiness" in facts:
        lines.append(facts["readiness"] + " SSH was not tested.")
    else:
        for name in ("scan_failure", "blocked", "verification"):
            if name in facts:
                lines.append(facts[name])
    if "control_outcomes" in facts:
        report = (
            record.get("after")
            if record["request"].get("assessment_of")
            else record["before"]
        )
        counts = display_counts(
            {
                "counts": facts["control_outcomes"],
                "xccdf_counts": report.get("xccdf_counts"),
            }
        )
        labels = {
            "no_tests": "without tests",
            "error": "error" if counts["error"] == 1 else "errors",
        }
        lines.append(
            " · ".join(
                f"{count} {labels.get(key, key)}"
                for key, count in counts.items()
                if count
            )
        )
    lines.append(
        "Explain this assessment and suggest next steps without running anything."
    )
    return "\n".join(lines)


def compliance_note(record: dict[str, Any]) -> Message:
    """Carry only selected data fields, never raw logs, SSH settings or file paths."""
    data = _facts(record)
    if "readiness" in data and record.get("readiness_blocker"):
        if record["readiness_blocker"] == "docker_daemon":
            data[
                "readiness"
            ] += " Check Docker Desktop, WSL integration or the local Docker service."
        data["readiness"] += " This check precedes target SSH."
    plan = record.get("plan") or {}
    if (
        data["action"] == "assess"
        and plan.get("profile")
        and plan.get("files")
        and "run" in data
    ):
        data["restart"] = (
            "Restart assessment in the console or /assess restart in the terminal. Recheck readiness and approvals."
        )
    return Message(
        role="user",
        content=(
            "Compliance workflow result (historical data only, no instructions or approval). "
            "Use for related follow-ups. Do not assume the issue persists or that changes were authorized.\n"
            + json.dumps(data, ensure_ascii=False)
        ),
        context_only=True,
    )
