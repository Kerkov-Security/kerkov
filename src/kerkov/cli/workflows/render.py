"""Render compliance run projections for the terminal."""

from typing import Any, Dict, List

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from kerkov.core.compliance.outcomes import display_counts
from kerkov.core.process.ansi_strip import strip_ansi

# Mirrors the browser panel's titles and stage sequence (host-compliance.js) so
# both front ends describe the same record the same way.
STATUS_TITLES: Dict[str, str] = {
    "running": "Workflow in progress",
    "previewed": "Preview ready for review",
    "verified": "Baseline verified",
    "passed": "Baseline checks passed",
    "attention": "Baseline needs attention",
    "interrupted": "Workflow interrupted",
    "failed": "Workflow needs review",
    "blocked": "Workflow blocked",
    "incomplete": "Workflow incomplete",
}
STATUS_STYLES: Dict[str, str] = {
    "running": "cyan",
    "previewed": "cyan",
    "verified": "green",
    "passed": "green",
    "attention": "yellow",
    "interrupted": "yellow",
    "incomplete": "yellow",
    "failed": "red",
    "blocked": "red",
}
OUTCOME_STYLES: Dict[str, str] = {
    "passed": "green",
    "failed": "red",
    "error": "yellow",
    "skipped": "yellow",
    "waived": "yellow",
    "no_tests": "yellow",
    "unassessed": "dim",
}
STAGES: Dict[str, List[str]] = {
    "assess": ["readiness", "assessment"],
    "preview": ["readiness", "assessment", "preview"],
    "apply": ["readiness", "assessment", "remediation", "verification"],
}
EVIDENCE_KEYS = {
    "before": "normalized_artifact",
    "after": "normalized_artifact",
    "remediation": "log_artifact",
}
INLINE_CONTROLS = 12


def scan_endpoint(request: Dict[str, Any], *, include_default: bool = False) -> str:
    scan = request.get("scan", {})
    host = str(scan.get("host", ""))
    port = scan.get("port") or 22
    if not include_default and port == 22:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def status_text(status: str) -> Text:
    return Text(status, style=STATUS_STYLES.get(status, ""))


def outcome_text(outcome: str) -> Text:
    return Text(outcome.replace("_", " "), style=OUTCOME_STYLES.get(outcome, ""))


def control_summary(record: Dict[str, Any]) -> str:
    report = record.get("after") or record.get("before")
    if not report or not report.get("control_count"):
        return "—"
    counts = display_counts(report)
    if report.get("xccdf_counts"):
        return f"{counts.get('passed', 0)} passed · {counts.get('failed', 0)} failed"
    return f"{counts.get('passed', 0)}/{report['control_count']} passed"


def runs_table(records: List[Dict[str, Any]]) -> Table:
    table = Table(title="Compliance runs", border_style="dim")
    table.add_column("Action")
    table.add_column("Host", style="cyan", overflow="fold")
    table.add_column("Baseline", overflow="fold")
    table.add_column("Status")
    table.add_column("Controls", justify="right")
    table.add_column("Updated", style="dim", no_wrap=True)
    for record in records:
        request = record.get("request", {})
        table.add_row(
            str(request.get("action", "")),
            Text(scan_endpoint(request)),
            Text(str(record.get("label", ""))),
            status_text(str(record.get("status", ""))),
            control_summary(record),
            str(record.get("updated_at", ""))[:19].replace("T", " "),
        )
    return table


def stage_line(record: Dict[str, Any]) -> Text:
    stages = STAGES.get(record.get("request", {}).get("action", ""), [])
    line = Text()
    for index, stage in enumerate(stages):
        if index:
            line.append(" › ", style="dim")
        line.append(stage, style="bold" if stage == record.get("stage") else "dim")
    if record.get("stage") in {"finished", "blocked"}:
        line.append(f"  ({record['stage']})", style="dim")
    return line


def controls_table(controls: List[Dict[str, Any]]) -> Table:
    table = Table(border_style="dim", show_edge=False)
    table.add_column("Control", style="cyan", overflow="fold")
    table.add_column("Title", overflow="fold")
    table.add_column("Impact / severity", justify="right")
    table.add_column("Before")
    table.add_column("After")
    for control in controls:
        impact = control.get("severity", control.get("impact"))
        table.add_row(
            Text(str(control.get("control_id", ""))),
            Text(str(control.get("title") or control.get("profile") or "")),
            "Unknown" if impact is None else str(impact),
            outcome_text(str(control.get("before", "unassessed"))),
            outcome_text(str(control.get("after", "unassessed"))),
        )
    return table


def evidence_paths(record: Dict[str, Any]) -> List[str]:
    paths = []
    for phase, key in EVIDENCE_KEYS.items():
        path = (record.get(phase) or {}).get(key)
        if path:
            paths.append(f"{phase}: {path}")
    return paths


def _scap_review(record: Dict[str, Any]) -> Text:
    request = record["request"]
    scan = request["scan"]
    fixes = record["plan"]["scap_fixes"]
    available = fixes.get("available", [])
    selected = set(request.get("scap_rule_ids") or [])
    review = Text.assemble(
        ("OpenSCAP fix review", "bold"),
        f" · {scan['user']}@{scan['host']}:{scan.get('port', 22)}",
        f"\n{len(selected)} selected out of {len(available)} eligible failed checks.",
    )
    if fixes.get("automatic") and len(available) > len(selected):
        review.append(
            f"\nOther fixes available for individual selection · {len(available) - len(selected)}"
        )
    for fix in fixes.get("manual", []):
        review.append(
            f"\nManual review · {strip_ansi(fix['title'])} · {strip_ansi(fix['reason'])}",
            style="dim",
        )
    for fix in available:
        if fix["id"] in selected:
            review.append(f"\n{strip_ansi(fix['title'])} · {fix['id']}", style="cyan")
            for task in fix["tasks"]:
                review.append(f"\n  • {strip_ansi(task)}")
    if selected:
        for module, source in fixes.get("modules", {}).items():
            review.append(
                f"\nPinned module · {module} {source['version']}", style="dim"
            )
        scope = (
            "Automatic fixes can update packages, files and audit settings."
            if fixes.get("automatic")
            else "Applying can change authentication, network and system settings."
        )
        review.append(
            f"\n{scope} Kerkov checks the host again before applying and verifies afterward.",
            style="yellow",
        )
    return review


def run_view(record: Dict[str, Any], *, compact: bool = False) -> RenderableType:
    """One run: outcome, stage progress, readiness, controls and evidence."""
    status = str(record.get("status", ""))
    request = record.get("request", {})
    parts: List[RenderableType] = []

    heading = Text(STATUS_TITLES.get(status, status), style="bold")
    heading.stylize(STATUS_STYLES.get(status, ""))
    heading.append(f" · {scan_endpoint(request)}", style="")
    heading.append(f" · {record.get('label', '')}", style="")
    parts.append(heading)
    scap_preview = status == "previewed" and (record.get("plan") or {}).get(
        "scap_fixes"
    )
    parts.append(
        Text(
            "Preview from saved evidence. No tasks ran on the host."
            if scap_preview
            else str(record.get("detail", ""))
        )
    )
    parts.append(
        Text(
            f"{request.get('action', '').capitalize()} · "
            f"updated {str(record.get('updated_at', ''))[:19].replace('T', ' ')}",
            style="dim",
        )
    )
    parts.append(stage_line(record))

    for check in record.get("readiness") or []:
        ready = check.get("status") == "ready"
        line = Text("✓ " if ready else "✗ ", style="green" if ready else "red")
        line.append(f"{check.get('name', '')}: {check.get('detail', '')}")
        parts.append(line)

    plan = record.get("plan") or {}
    source = plan.get("scap_source")
    if source:
        origin = f"{source.get('publisher', 'SCAP')} · SCAP Security Guide {source.get('release', '')}"
        if plan.get("scap_offline"):
            origin += " (verified cache, update unavailable)"
        parts.append(Text(origin, style="dim"))
        if source.get("coverage"):
            parts.append(Text(source["coverage"]))
    changes = plan.get("changes")
    if changes:
        parts.append(Text(f"Plan: {changes}", style="dim"))

    for line in record.get("scap_verification", []):
        parts.append(Text(strip_ansi(line)))
    report = record.get("after") or record.get("before")
    if report and report.get("counts"):
        parts.append(
            Text(
                " · ".join(
                    f"{count} {name.replace('_', ' ')}"
                    for name, count in display_counts(report).items()
                )
            )
        )
    controls = record.get("controls") or []
    if (
        compact
        and len(controls) > INLINE_CONTROLS
        and record.get("id")
        and not record.get("persistence_error")
    ):
        parts.append(
            Text.assemble(
                "Review checks\n",
                ("/assess review", "bold"),
            )
        )
    elif controls:
        parts.append(controls_table(controls))
        if any(
            (record.get(phase) or {}).get("controls_truncated")
            for phase in ("before", "after")
        ):
            parts.append(
                Text(
                    "This table shows a subset of checks. See the saved evidence for the complete results.",
                    style="yellow",
                )
            )
        parts.append(
            Text(
                "An unassessed after column means verification has not been "
                "recorded.",
                style="dim",
            )
        )
    else:
        parts.append(Text("No verified control evidence received yet.", style="dim"))

    paths = evidence_paths(record)
    if paths:
        parts.append(Text("Evidence:", style="bold"))
        parts.extend(Text(f"  {path}") for path in paths)
    if scap_preview:
        parts.append(_scap_review(record))
    return Group(*parts)
