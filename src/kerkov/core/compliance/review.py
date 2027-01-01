"""Build local control reviews and portable reports from saved assessment evidence."""

from __future__ import annotations

import hashlib
import json
from html import escape
from pathlib import Path
from typing import Any, Literal, Mapping, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from kerkov.core.compliance.cinc_report import (
    MAX_REPORT_BYTES,
    assertion_status,
    decode_report,
    summarize_report,
)
from kerkov.core.compliance.openscap import (
    CONTROL_STATUSES,
    MAX_ARF_BYTES,
    assessment_controls,
)
from kerkov.core.compliance.openscap import parse_report as parse_openscap_report
from kerkov.core.compliance.workflows import control_comparison

MAX_EXPORT_BYTES = 16 * 1024 * 1024
MAX_CONTROL_TESTS = 20
MAX_DETAIL_CHARS = 2000
NOTICE = (
    "These are selected baseline observations, not overall compliance certification. "
    "Skipped, waived, errored and empty checks are not passes. "
    "Remediation success alone does not verify a control. "
    "Assertion messages can contain sensitive target configuration."
)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value[:MAX_DETAIL_CHARS] + (
        "\n[Text truncated]" if len(value) > MAX_DETAIL_CHARS else ""
    )


_ControlEvidence = dict[str, Any] | list[dict[str, Any]]
_ReportSource = tuple[dict[str, Any], Mapping[tuple[str, str], _ControlEvidence]]


class ReviewEvidence:
    """Reuse parsed evidence for two assessment phases after checking each digest."""

    def __init__(self) -> None:
        self._reports: dict[tuple[Path, str, str | None, str | None], _ReportSource] = (
            {}
        )

    def load(self, workspace: Path, assessment: dict[str, Any]) -> _ReportSource:
        path, raw, digest = _read_source(workspace, assessment)
        expected_profile = assessment.get("profile_name")
        engine = assessment.get("engine")
        key = (path, digest, expected_profile, engine)
        cached = self._reports.get(key)
        if cached is not None:
            return cached
        if len(self._reports) == 2:
            del self._reports[next(iter(self._reports))]
        result: _ReportSource
        if engine == "openscap":
            report = parse_openscap_report(raw, expected_profile=expected_profile)
            result = assessment_controls(report)
        else:
            result = _parse_source(raw, expected_profile)
        self._reports[key] = result
        return result


def _read_source(
    workspace: Path, assessment: dict[str, Any]
) -> tuple[Path, bytes, str]:
    reference = assessment.get("report_artifact")
    if not isinstance(reference, str) or not reference:
        raise ValueError("Original assessment evidence is unavailable")
    path = Path(reference).resolve()
    root = (workspace / "artifacts/compliance").resolve()
    if not root.is_relative_to(workspace.resolve()) or not path.is_relative_to(root):
        raise ValueError("Evidence must belong to this engagement workspace")
    if not path.is_file():
        raise ValueError("Original assessment evidence is unavailable")
    limit = (
        MAX_ARF_BYTES if assessment.get("engine") == "openscap" else MAX_REPORT_BYTES
    )
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(
            f"Assessment evidence exceeds the {limit // (1024 * 1024)} MiB processing limit"
        )
    digest = hashlib.sha256(raw).hexdigest()
    if digest != assessment.get("report_sha256"):
        raise ValueError("Assessment evidence no longer matches its saved SHA-256")
    return path, raw, digest


def _parse_source(raw: bytes, expected_profile: str | None) -> _ReportSource:
    source = decode_report(raw)
    parsed = summarize_report(source, expected_profile=expected_profile)
    entries = {}
    for profile in source["profiles"]:
        for control in profile.get("controls", []):
            key = (profile["name"], control["id"])
            if key in entries:
                raise ValueError("Assessment contains ambiguous duplicate control IDs")
            entries[key] = control
    return parsed, entries


def _assertions(control: _ControlEvidence) -> dict[str, Any]:
    if isinstance(control, list):
        return {
            "description": _text(control[0].get("description")),
            "rationale": _text(control[0].get("rationale")),
            "tests": [
                {
                    "status": CONTROL_STATUSES[rule["result"]],
                    "code_desc": f"XCCDF outcome: {rule['result']}",
                    "message": _text(
                        ", ".join(
                            rule["instances"]
                            + [
                                f"Override: {json.dumps(override)}"
                                for override in rule.get("overrides", [])
                            ]
                        )
                    ),
                }
                for rule in control[:MAX_CONTROL_TESTS]
            ],
            "test_count": len(control),
            "tests_truncated": len(control) > MAX_CONTROL_TESTS,
        }
    results = control.get("results", [])
    return {
        "description": _text(control.get("desc")),
        "tests": [
            {
                "status": assertion_status(result),
                **{
                    key: _text(result.get(key))
                    for key in ("code_desc", "message", "skip_message", "exception")
                },
            }
            for result in results[:MAX_CONTROL_TESTS]
        ],
        "test_count": len(results),
        "tests_truncated": len(results) > MAX_CONTROL_TESTS,
    }


def _remediation(record: dict[str, Any], profile: str, control_id: str) -> str:
    baseline = record.get("plan", {}).get("baseline") or {}
    if profile == baseline.get("profile_name"):
        fix = (baseline.get("remediation") or {}).get(control_id)
        if isinstance(fix, str) and fix:
            return fix
    return "Manual review required: no saved control-to-fix mapping is available."


class ControlQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    search: str = Field(default="", max_length=256)
    outcome: Literal[
        "all",
        "unresolved",
        "passed",
        "failed",
        "new_failure",
        "error",
        "skipped",
        "waived",
        "no_tests",
        "unassessed",
        "outside_profile",
    ] = "all"
    impact: Literal["all", "high", "medium", "low", "info", "none", "unknown"] = "all"
    sort: Literal["priority", "impact_desc", "impact_asc", "title", "control_id"] = (
        "priority"
    )
    page: int = Field(default=1, ge=1, le=100_000)
    page_size: Literal[25, 50, 100] = 50


def _control_priority(control: dict[str, Any]) -> float | None:
    severity = control.get("severity")
    if severity is not None:
        return {"info": 0, "low": 1, "medium": 2, "high": 3}.get(severity)
    return control.get("impact")


def _comparable_apply(record: dict[str, Any]) -> bool:
    before, after = record.get("before") or {}, record.get("after") or {}
    return (
        record["request"]["action"] == "apply"
        and bool(before.get("profile_sha256"))
        and before["profile_sha256"] == after.get("profile_sha256")
        and before.get("profile_name") == after.get("profile_name")
        and bool(before.get("target"))
        and before["target"] == after.get("target")
        and before.get("sudo") == after.get("sudo")
        and before.get("engine") == after.get("engine")
    )


def _new_failures(
    record: dict[str, Any], controls: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not _comparable_apply(record):
        return []
    return [
        control
        for control in controls
        if control["after"] == "failed"
        and control["before"] not in {"failed", "unassessed"}
        and control.get("before_xccdf_result") != "notselected"
    ]


class ScapVerification(NamedTuple):
    lines: list[str]
    followup: list[str]


def scap_verification_summary(
    workspace: Path, record: dict[str, Any], evidence: ReviewEvidence
) -> ScapVerification:
    """Compare complete reports before limiting the examples shown in the run."""
    if not _comparable_apply(record) or record["before"].get("engine") != "openscap":
        raise ValueError("Verification requires the same host and profile")
    reports = {}
    for phase in ("before", "after"):
        saved = record[phase]
        report, _ = evidence.load(workspace, saved)
        if report["counts"] != saved["counts"]:
            raise ValueError("OpenSCAP counts do not match the saved evidence")
        reports[phase] = report
    controls = control_comparison(reports)
    selected = set(record["plan"]["scap_fixes"]["selected"])
    reviewed = [c for c in controls if c["control_id"] in selected]
    if len(reviewed) != len(selected) or any(
        c.get("before_xccdf_result") != "fail" for c in reviewed
    ):
        raise ValueError("Selected checks do not match the pre-apply assessment")
    passed = sum(c.get("after_xccdf_result") == "pass" for c in reviewed)
    failed = sum(c.get("after_xccdf_result") == "fail" for c in reviewed)
    unconfirmed = len(reviewed) - passed - failed
    new = _new_failures(record, controls)
    new_status = f"New failures · {len(new)}"
    if new:
        regressed = sum(c.get("before_xccdf_result") == "pass" for c in new)
        applicable = sum(c.get("before_xccdf_result") == "notapplicable" for c in new)
        other = len(new) - regressed - applicable
        new_status += f" ({regressed} previously passed, {applicable} newly applicable"
        if other:
            new_status += f", {other} other"
        new_status += ")"

    def examples(rows: list[dict[str, Any]]) -> list[str]:
        lines = []
        for row in rows[:3]:
            name = row.get("title") or row["control_id"].removeprefix(
                "xccdf_org.ssgproject.content_rule_"
            )
            before = row["before_xccdf_result"]
            after = row.get("after_xccdf_result", "unassessed")
            if before == "notapplicable":
                before = "not applicable"
            lines.append(f"{name[:160]} · {before} → {after}")
        if len(rows) > 3:
            lines.append(f"Plus {len(rows) - 3} more in the full results.")
        return lines

    lines = [
        f"Selected checks · {passed} passed, {failed} still failed, {unconfirmed} unconfirmed.",
        *examples(reviewed),
        new_status,
        *examples(new),
    ]
    eligible = set(record["plan"]["scap_fixes"].get("automatic_candidates", []))
    remaining = {
        c["control_id"] for c in controls if c.get("after_xccdf_result") == "fail"
    } & eligible
    newly_applicable = {
        c["control_id"] for c in new if c.get("before_xccdf_result") == "notapplicable"
    }
    if (
        selected
        and passed == len(selected)
        and not reports["after"]["counts"]["error"]
        and len(new) == len(newly_applicable)
        and remaining <= newly_applicable
    ):
        return ScapVerification(lines, sorted(remaining))
    return ScapVerification(lines, [])


def browse_controls(
    workspace: Path,
    record: dict[str, Any],
    query: ControlQuery,
    *,
    evidence: ReviewEvidence | None = None,
) -> dict[str, Any]:
    evidence = evidence or ReviewEvidence()
    phases = {}
    notice = None
    for phase in ("after", "before"):
        if not record.get(phase):
            continue
        try:
            phases[phase] = evidence.load(workspace, record[phase])[0]
        except (OSError, ValueError):
            if (
                phase != "before"
                or not record["request"].get("assessment_of")
                or not phases
            ):
                raise
            notice = (
                "Previous evidence is unavailable. Showing the verified reassessment."
            )
    controls = control_comparison(phases)
    total = len(controls)
    search = query.search.strip().casefold()
    request = record["request"]
    use_after = record.get("after") or (
        request["action"] == "assess" and request.get("assessment_of")
    )
    phase = "after" if use_after else "before"
    new_failures = _new_failures(record, controls)
    priority = {
        status: index
        for index, status in enumerate(
            (
                "error",
                "failed",
                "skipped",
                "no_tests",
                "waived",
                "unassessed",
                "passed",
                "outside_profile",
            )
        )
    }

    def latest(control: dict[str, Any]) -> str:
        if control.get(f"{phase}_xccdf_result") == "notselected":
            return "outside_profile"
        return control[phase]

    def impact_band(control: dict[str, Any]) -> str:
        if control.get("severity") is not None:
            return control["severity"]
        impact = control.get("impact")
        if impact is None:
            return "unknown"
        if impact < 0.01:
            return "none"
        return "high" if impact >= 0.7 else "medium" if impact >= 0.4 else "low"

    candidates = new_failures if query.outcome == "new_failure" else controls
    controls = [
        control
        for control in candidates
        if (
            query.outcome in {"all", "new_failure"}
            or (
                query.outcome == "unresolved"
                and latest(control) not in {"passed", "outside_profile"}
            )
            or latest(control) == query.outcome
        )
        and (query.impact == "all" or impact_band(control) == query.impact)
        and search
        in " ".join(
            str(control.get(key, "")) for key in ("profile", "control_id", "title")
        ).casefold()
    ]

    def sort_key(control: dict[str, Any]) -> tuple[Any, ...]:
        impact = _control_priority(control)
        identity = (control["profile"].casefold(), control["control_id"].casefold())
        by_impact = (impact is None, -(impact or 0))
        if query.sort == "priority":
            return (priority.get(latest(control), 99), *by_impact, *identity)
        if query.sort in {"impact_desc", "impact_asc"}:
            return (
                impact is None,
                (impact or 0) * (-1 if query.sort == "impact_desc" else 1),
                *identity,
            )
        return (
            str(control.get(query.sort) or control["control_id"]).casefold(),
            *identity,
        )

    controls.sort(key=sort_key)
    matched = len(controls)
    pages = max(1, (matched + query.page_size - 1) // query.page_size)
    page = min(query.page, pages)
    start = (page - 1) * query.page_size
    return {
        "controls": controls[start : start + query.page_size],
        "total": total,
        "new_failures": len(new_failures),
        "matched": matched,
        "notice": notice,
        "page": page,
        "pages": pages,
        "page_size": query.page_size,
    }


def plan_fixes(
    workspace: Path, record: dict[str, Any], *, evidence: ReviewEvidence | None = None
) -> dict[str, Any]:
    """Summarize confirmed failures and publisher guidance for a saved assessment."""
    assessment = record.get("after") or record.get("before")
    if record["status"] != "attention" or not assessment:
        raise ValueError("Select a completed assessment with failed checks")
    parsed, entries = (evidence or ReviewEvidence()).load(workspace, assessment)
    failures = [
        control for control in parsed["controls"] if control["status"] == "failed"
    ]

    def by_priority(control: dict[str, Any]) -> tuple[bool, float, str, str]:
        priority = _control_priority(control)
        return (
            priority is None,
            -(priority or 0),
            control["profile"],
            control["control_id"],
        )

    failures.sort(key=by_priority)
    checks = []
    for control in failures[:8]:
        entry = entries[(control["profile"], control["control_id"])]
        description = (
            entry[0].get("description")
            if isinstance(entry, list)
            else entry.get("desc")
        )
        guidance = ""
        if isinstance(entry, dict):
            descriptions = entry.get("descriptions")
            if isinstance(descriptions, list):
                guidance = next(
                    (
                        _text(item.get("data"))
                        for item in descriptions
                        if isinstance(item, dict) and item.get("label") == "fix"
                    ),
                    "",
                )
        checks.append(
            {
                "title": control.get("title") or control["control_id"],
                "control_id": control["control_id"],
                "impact": control.get("impact"),
                "severity": control.get("severity"),
                "guidance": guidance or _text(description),
                "publisher_fix": bool(guidance),
            }
        )
    return {
        "failed": len(failures),
        "errors": parsed["counts"].get("error", 0),
        "checks": checks,
    }


def review_control(
    workspace: Path,
    record: dict[str, Any],
    profile: str,
    control_id: str,
    *,
    evidence: ReviewEvidence | None = None,
) -> dict[str, Any]:
    evidence = evidence or ReviewEvidence()
    phases = {}
    for phase in ("before", "after"):
        assessment = record.get(phase)
        if not assessment:
            phases[phase] = {"status": "unassessed", "tests": []}
            continue
        try:
            parsed, entries = evidence.load(workspace, assessment)
            control = next(
                (
                    item
                    for item in parsed["controls"]
                    if (item["profile"], item["control_id"]) == (profile, control_id)
                ),
                None,
            )
            phases[phase] = (
                {
                    **control,
                    **_assertions(entries[(profile, control_id)]),
                    "report_artifact": assessment["report_artifact"],
                    "report_sha256": assessment["report_sha256"],
                }
                if control
                else {"status": "unassessed", "tests": []}
            )
        except (OSError, ValueError) as exc:
            phases[phase] = {
                "status": "unavailable",
                "tests": [],
                "detail": str(exc),
            }
    return {
        "profile": profile,
        "control_id": control_id,
        "remediation": _remediation(record, profile, control_id),
        "notice": NOTICE,
        **phases,
    }


def build_report(
    workspace: Path, record: dict[str, Any], *, evidence: ReviewEvidence | None = None
) -> dict[str, Any]:
    evidence = evidence or ReviewEvidence()
    assessments: dict[str, Any] = {}
    full = {}
    entries = {}
    for phase in ("before", "after"):
        saved = record.get(phase)
        if not saved:
            assessments[phase] = None
            continue
        parsed, entries[phase] = evidence.load(workspace, saved)
        full[phase] = parsed
        assessments[phase] = {
            key: value for key, value in parsed.items() if key != "controls"
        }
        assessments[phase].update(
            {
                key: saved.get(key, parsed.get(key))
                for key in (
                    "status",
                    "engine",
                    "scanner_version",
                    "evidence_status",
                    "target",
                    "sudo",
                    "profile_sha256",
                    "profile_bundle",
                    "image",
                    "image_id",
                    "exit_code",
                    "cleanup_error",
                    "imported_at",
                    "report_sha256",
                    "report_artifact",
                    "normalized_artifact",
                    "manifest_artifact",
                    "run_manifest_artifact",
                    "arf_artifact",
                    "html_artifact",
                )
            }
        )
    controls = control_comparison(full)
    for control in controls:
        key = (control["profile"], control["control_id"])
        control["remediation"] = _remediation(record, *key)
        for phase in ("before", "after"):
            source = entries.get(phase, {}).get(key)
            control[f"{phase}_evidence"] = _assertions(source) if source else None
    request = record["request"]
    plan = record.get("plan", {})
    remediation = record.get("remediation")
    baseline = plan.get("baseline")
    status = record["status"]
    if status == "running":
        status = "incomplete"
    return {
        "schema_version": 1,
        "notice": NOTICE,
        "run": {
            **{
                key: record.get(key)
                for key in (
                    "id",
                    "label",
                    "stage",
                    "detail",
                    "created_at",
                    "updated_at",
                )
            },
            "status": status,
            "detail": (
                "No final workflow outcome was recorded. Review evidence before retrying changes."
                if record["status"] == "running"
                else record["detail"]
            ),
            "action": request["action"],
            "preview_id": request.get("preview_id"),
            "assessment_of": request.get("assessment_of"),
        },
        "asset": {
            "resource_id": request["resource_id"],
            **{
                key: request["scan"].get(key)
                for key in ("host", "port", "user", "sudo")
            },
        },
        "baseline": (
            {
                key: baseline.get(key)
                for key in ("id", "name", "version", "platform", "profile_name")
            }
            if baseline
            else None
        ),
        "plan": {
            **{
                key: plan.get(key)
                for key in ("fingerprint", "coverage", "changes", "profile_bundle")
            },
            **({"scap_source": plan["scap_source"]} if "scap_source" in plan else {}),
        },
        "assessments": assessments,
        "remediation": (
            {
                key: remediation.get(key)
                for key in (
                    "success",
                    "check",
                    "status",
                    "exit_code",
                    "timed_out",
                    "log_artifact",
                    "totals",
                    "playbook_sha256",
                )
            }
            if remediation is not None
            else None
        ),
        "controls": controls,
    }


def _evidence_html(evidence: dict[str, Any] | None) -> str:
    if evidence is None:
        return "<p>Unassessed</p>"
    parts = [f"<p>{escape(evidence['description'])}</p>"]
    if evidence.get("rationale"):
        parts.append(f"<p>Rationale: {escape(evidence['rationale'])}</p>")
    for test in evidence["tests"]:
        body = "\n".join(
            f"{label}: {test[key]}"
            for key, label in (
                ("status", "Status"),
                ("code_desc", "Check"),
                ("message", "Observed result"),
                ("skip_message", "Skip reason"),
                ("exception", "Error"),
            )
            if test.get(key)
        )
        parts.append(f"<pre>{escape(body)}</pre>")
    if not evidence["test_count"]:
        parts.append("<p>No assertions recorded.</p>")
    if evidence["tests_truncated"]:
        parts.append(
            f"<p>Showing {MAX_CONTROL_TESTS} of {evidence['test_count']} assertions. "
            "Full results remain in the source evidence.</p>"
        )
    return "".join(parts)


def _facts_html(facts: dict[str, Any]) -> str:
    return (
        "<dl>"
        + "".join(
            f"<dt>{escape(label)}</dt><dd>{escape(str(value)) if value is not None else 'Unknown'}</dd>"
            for label, value in facts.items()
        )
        + "</dl>"
    )


def _summary_html(report: dict[str, Any]) -> str:
    run, asset = report["run"], report["asset"]
    baseline = report["baseline"] or {}
    sections = [
        _facts_html(
            {
                "Asset": asset["host"],
                "SSH endpoint": f"{asset['user']}@{asset['host']}:{asset['port']}",
                "Baseline": run["label"],
                "Baseline version": baseline.get("version"),
                "Action": run["action"],
                "Started": run["created_at"],
                "Last updated": run["updated_at"],
            }
        ),
        f"<p>{escape(str(run['detail']))}</p>",
    ]
    for phase in ("before", "after"):
        assessment = report["assessments"][phase]
        sections.append(f"<h2>{phase.capitalize()} assessment</h2>")
        if assessment is None:
            sections.append("<p>Unassessed. No evidence recorded for this phase.</p>")
            continue
        sections.append(
            _facts_html(
                {
                    "Execution": assessment.get("status"),
                    "Scanner": assessment.get("engine"),
                    "Evidence origin": assessment.get("evidence_status"),
                    "Scanner version": assessment.get("scanner_version"),
                    "Profiles": ", ".join(
                        f"{p['name']} ({p['version'] or 'version unknown'})"
                        for p in assessment["profiles"]
                    ),
                    "Outcomes": ", ".join(
                        f"{count} {status.replace('_', ' ')}"
                        for status, count in assessment["counts"].items()
                    ),
                    "Inconclusive results": assessment["has_inconclusive_results"],
                }
            )
        )
    remediation = report["remediation"]
    sections.append("<h2>Remediation execution</h2>")
    sections.append(
        _facts_html(
            {
                "Successful execution": remediation.get("success"),
                "Check mode": remediation.get("check"),
                "Exit code": remediation.get("exit_code"),
                "Timed out": remediation.get("timed_out"),
            }
        )
        if remediation is not None
        else "<p>No remediation result recorded.</p>"
    )
    return "".join(sections)


def export_report(
    workspace: Path,
    record: dict[str, Any],
    format: str,
    *,
    evidence: ReviewEvidence | None = None,
) -> dict[str, str]:
    if format not in {"html", "json"}:
        raise ValueError("Choose HTML or JSON report export")
    report = build_report(workspace, record, evidence=evidence)
    if format == "json":
        body = json.dumps(report, indent=2, ensure_ascii=True)
        mime = "application/json"
    else:
        metadata = {key: value for key, value in report.items() if key != "controls"}
        rows = []
        for control in report["controls"]:
            rows.append(
                '<tr><td data-label="Control / impact or severity">'
                + "<br>".join(
                    escape("Unknown" if control.get(key) is None else str(control[key]))
                    for key in (
                        "profile",
                        "control_id",
                        "title",
                        "severity" if control.get("severity") is not None else "impact",
                    )
                )
                + "</td>"
                + "".join(
                    f'<td data-label="{phase.capitalize()}"><strong>{escape(control[phase].replace("_", " "))}</strong>'
                    + _evidence_html(control[f"{phase}_evidence"])
                    + "</td>"
                    for phase in ("before", "after")
                )
                + f'<td data-label="Remediation mapping">{escape(control["remediation"])}</td></tr>'
            )
        body = (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" '
            "content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
            "<title>Kerkov compliance assessment</title><style>"
            "body{font:15px/1.6 system-ui,sans-serif;color:#182434;margin:2rem auto;max-width:1200px;padding:0 1rem}"
            "table{width:100%;border-collapse:collapse;table-layout:fixed}th,td{border:1px solid #ccd3db;padding:1rem;text-align:left;vertical-align:top}"
            "th:first-child{width:18%}th:nth-child(2),th:nth-child(3){width:28%}th:last-child{width:26%}td>strong{white-space:nowrap}"
            "pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}td{overflow-wrap:anywhere}"
            "dl{display:grid;grid-template-columns:minmax(120px,1fr) 3fr;gap:.4rem 1rem}dt{font-weight:600}dd{margin:0;overflow-wrap:anywhere}"
            ".controls{overflow-x:auto}th{background:#f2f5f8}h2{margin-top:2rem}"
            "@media screen and (max-width:700px){.controls table,.controls tbody,.controls tr,.controls td{display:block;width:auto}.controls thead{display:none}.controls tr{border:1px solid #ccd3db;margin:1rem 0}.controls td{border:0;border-bottom:1px solid #e4e8ed}.controls td:before{content:attr(data-label);display:block;font-weight:600;margin-bottom:.5rem}}"
            "@media print{body{margin:0;max-width:none}tr{break-inside:avoid}}"
            "</style></head><body><h1>Kerkov compliance assessment</h1>"
            f"<p>{escape(str(report['asset']['host']))} · {escape(str(report['run']['label']))}</p>"
            f"<p>Workflow outcome: <strong>{escape(report['run']['status'])}</strong></p>"
            f"<p>{escape(NOTICE)}</p>"
            + _summary_html(report)
            + "<details><summary>Full provenance and evidence references</summary>"
            f"<pre>{escape(json.dumps(metadata, indent=2, ensure_ascii=True))}</pre></details>"
            f'<h2>Control outcomes ({len(rows)})</h2><div class="controls"><table><thead><tr>'
            "<th>Control / impact or severity</th><th>Before</th><th>After</th><th>Remediation mapping</th>"
            "</tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table></div></body></html>"
        )
        mime = "text/html"
    if len(body.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise ValueError(
            "Report exceeds the 16 MiB export limit; review the local evidence artifacts"
        )
    return {
        "body": body,
        "mime": mime,
        "filename": f"kerkov-compliance-{record['id']}.{format}",
    }
