"""Bounded, offline XCCDF and ARF result interpretation."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from lxml import etree  # type: ignore[import-untyped]

from kerkov.core.automation.profiles import local_file
from kerkov.core.compliance.reports import (
    MAX_REPORT_BYTES,
    ReportImportError,
    new_directory,
)

MAX_ARF_BYTES = 256 * 1024 * 1024
MAX_RULE_RESULTS = 100_000
MAX_NORMALIZED_RULE_BYTES = 16 * 1024 * 1024
XCCDF_NAMESPACES = (
    "http://checklists.nist.gov/xccdf/1.2",
    "http://checklists.nist.gov/xccdf/1.1",
)
ARF_NAMESPACE = "http://scap.nist.gov/schema/asset-reporting-format/1.1"
DATASTREAM_NS = "{http://scap.nist.gov/schema/scap/source/1.2}"
DATASTREAM_TAG = DATASTREAM_NS + "data-stream-collection"
PROFILE_ID_PATTERN = r"^xccdf_[A-Za-z0-9_.:-]+$"
MAX_PROFILE_ID_CHARS = 1024
MAX_DISCOVERED_PROFILES = 512
RESULTS = (
    "pass",
    "fail",
    "error",
    "unknown",
    "notapplicable",
    "notchecked",
    "notselected",
    "informational",
    "fixed",
    "waived",
)
_RESULT_PRIORITY = {
    value: index
    for index, value in enumerate(
        (
            "error",
            "fail",
            "unknown",
            "notchecked",
            "fixed",
            "waived",
            "informational",
            "notapplicable",
            "notselected",
            "pass",
        )
    )
}
CONTROL_STATUSES = {
    "pass": "passed",
    "fail": "failed",
    "error": "error",
    "unknown": "error",
    "notapplicable": "skipped",
    "notchecked": "no_tests",
    "notselected": "skipped",
    "informational": "no_tests",
    "fixed": "no_tests",
    "waived": "waived",
}


def _text(element: Any, limit: int = 500) -> str:
    return (
        " ".join("".join(element.itertext()).split())[:limit]
        if element is not None
        else ""
    )


def _required(value: str | None, label: str) -> str:
    if not value or not value.strip() or len(value) > 1024:
        raise ValueError(f"Missing or invalid XCCDF {label}")
    return value


def _result_elements(root: Any) -> list[Any]:
    if root.tag == f"{{{ARF_NAMESPACE}}}asset-report-collection":
        contents = root.findall(
            f"{{{ARF_NAMESPACE}}}reports/{{{ARF_NAMESPACE}}}report/{{{ARF_NAMESPACE}}}content"
        )
    elif any(
        root.tag == f"{{{ns}}}{name}"
        for ns in XCCDF_NAMESPACES
        for name in ("Benchmark", "TestResult")
    ):
        contents = [root]
    else:
        raise ValueError(
            "Expected an XCCDF Benchmark/TestResult or ARF report collection"
        )
    results = [
        element
        for content in contents
        for element in content.iter()
        if element.tag in {f"{{{ns}}}TestResult" for ns in XCCDF_NAMESPACES}
    ]
    if not results or len(results) > 100:
        raise ValueError("Report must contain between 1 and 100 XCCDF TestResults")
    return results


def _single_child(parent: Any, prefix: str, name: str) -> Any:
    children = parent.iterchildren(prefix + name)
    child = next(children, None)
    if next(children, None) is not None:
        raise ValueError(f"XCCDF contains duplicate {name} elements")
    return child


def _benchmark_for_result(
    root: Any, result: Any, prefix: str, reference_id: str | None
) -> Any:
    for parent in result.iterancestors():
        if parent.tag == prefix + "Benchmark":
            if reference_id is not None and parent.get("id") not in (
                None,
                reference_id,
            ):
                raise ValueError("XCCDF benchmark reference conflicts with its parent")
            return parent
    if not reference_id:
        return None
    contents = root.findall(
        f"{{{ARF_NAMESPACE}}}report-requests/{{{ARF_NAMESPACE}}}report-request/{{{ARF_NAMESPACE}}}content"
    )
    candidates = [
        benchmark
        for content in contents
        for benchmark in content.iter(prefix + "Benchmark")
        if benchmark.get("id") == reference_id
    ]
    return candidates[0] if len(candidates) == 1 else None


def _parse_xml(raw: bytes, label: str) -> Any:
    limit = MAX_ARF_BYTES if label == "report" else MAX_REPORT_BYTES
    if len(raw) > limit:
        raise ValueError(
            f"OpenSCAP {label} exceeds the {limit // (1024 * 1024)} MiB processing limit"
        )
    try:
        parser = etree.XMLParser(
            resolve_entities=False, load_dtd=False, no_network=True, recover=False
        )
        root = etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Invalid OpenSCAP XML {label}") from exc
    if root.getroottree().docinfo.doctype:
        raise ValueError(f"OpenSCAP {label} must not contain a DTD")
    return root


def _read_datastream(path: Path) -> bytes:
    with path.open("rb") as handle:
        raw = handle.read(MAX_REPORT_BYTES + 1)
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("OpenSCAP datastream exceeds the 64 MiB processing limit")
    return raw


def _datastream_root(raw: bytes) -> Any:
    root = _parse_xml(raw, "datastream")
    if root.tag != DATASTREAM_TAG:
        raise ValueError("Choose a self-contained SCAP source datastream")
    return root


def inspect_datastream(path: Path) -> tuple[str, list[dict[str, str]]]:
    """Return the digest and selectable profiles from OpenSCAP's default checklist."""
    raw = _read_datastream(path)
    return hashlib.sha256(raw).hexdigest(), _selectable_profiles(raw)


def datastream_benchmark(raw: bytes) -> Any:
    """Return the one embedded benchmark referenced by the default checklist."""
    root = _datastream_root(raw)
    ref = root.find(
        f"{DATASTREAM_NS}data-stream/{DATASTREAM_NS}checklists/"
        f"{DATASTREAM_NS}component-ref"
    )
    href = ref.get("{http://www.w3.org/1999/xlink}href", "") if ref is not None else ""
    components = [
        component
        for component in root.iterchildren(DATASTREAM_NS + "component")
        if href.startswith("#") and href[1:] == component.get("id")
    ]
    if len(components) != 1:
        raise ValueError(
            "The default OpenSCAP checklist must reference one embedded component"
        )
    benchmarks = [
        benchmark
        for ns in XCCDF_NAMESPACES
        for benchmark in components[0].iterchildren(f"{{{ns}}}Benchmark")
    ]
    if len(benchmarks) != 1:
        raise ValueError(
            "The default OpenSCAP checklist must contain one XCCDF Benchmark"
        )
    return benchmarks[0]


def _selectable_profiles(raw: bytes) -> list[dict[str, str]]:
    benchmark = datastream_benchmark(raw)
    prefix = benchmark.tag.removesuffix("Benchmark")
    profiles: dict[str, str] = {}
    for item in benchmark.iterchildren(prefix + "Profile"):
        profile_id = item.get("id", "")
        if (
            item.get("abstract") in {"true", "1"}
            or len(profile_id) > MAX_PROFILE_ID_CHARS
            or not re.fullmatch(PROFILE_ID_PATTERN, profile_id)
        ):
            continue
        if profile_id in profiles:
            raise ValueError(
                "The default OpenSCAP checklist contains duplicate profile IDs"
            )
        if len(profiles) >= MAX_DISCOVERED_PROFILES:
            raise ValueError(
                "The default OpenSCAP checklist contains too many profiles"
            )
        profiles[profile_id] = _text(item.find(prefix + "title"))
    if not profiles:
        raise ValueError(
            "The default OpenSCAP checklist has no selectable XCCDF profiles"
        )
    return [
        {"id": profile_id, "title": title} for profile_id, title in profiles.items()
    ]


class ScapProfileUnavailable(ValueError):
    """Verified content no longer supports the selected profile."""


def datastream_bytes(path: Path, expected_sha256: str, profile_id: str) -> bytes:
    """Read the exact reviewed SCAP source datastream before staging it."""
    raw = _read_datastream(path)
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("OpenSCAP datastream does not match the reviewed SHA-256")
    if not any(item["id"] == profile_id for item in _selectable_profiles(raw)):
        raise ScapProfileUnavailable(
            "The selected XCCDF profile is unavailable in the default checklist"
        )
    return raw


def parse_report(
    raw: bytes, *, result_id: str | None = None, expected_profile: str | None = None
) -> dict[str, Any]:
    root = _parse_xml(raw, "report")
    if (
        root.tag != f"{{{ARF_NAMESPACE}}}asset-report-collection"
        and len(raw) > MAX_REPORT_BYTES
    ):
        raise ValueError("OpenSCAP XCCDF report exceeds the 64 MiB processing limit")
    candidates = _result_elements(root)
    available = [_required(item.get("id"), "TestResult id") for item in candidates]
    if len(set(available)) != len(available):
        raise ValueError("Report contains duplicate TestResult ids")
    if result_id is None and len(candidates) != 1:
        raise ValueError(
            "Report contains multiple TestResults; select an explicit result_id"
        )
    if result_id is not None and result_id not in available:
        raise ValueError("Requested result_id does not exist in the report")
    result = (
        candidates[available.index(result_id)]
        if result_id is not None
        else candidates[0]
    )
    ns = etree.QName(result).namespace
    prefix = f"{{{ns}}}"
    ended = _required(result.get("end-time"), "end-time")
    try:
        if "T" not in ended:
            raise ValueError("expected a date and time")
        datetime.fromisoformat(ended.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            "Invalid XCCDF end-time; completed assessment evidence is required"
        ) from exc
    profile_element = _single_child(result, prefix, "profile")
    profile = (
        _required(profile_element.get("idref"), "profile idref")
        if profile_element is not None
        else None
    )
    if expected_profile is not None and profile != expected_profile:
        raise ValueError(
            "Report profile does not match expected_profile (use the full profile id)"
        )
    reference = _single_child(result, prefix, "benchmark")
    reference_id = reference.get("id") if reference is not None else None
    benchmark = _benchmark_for_result(root, result, prefix, reference_id)
    benchmark_id = (
        benchmark.get("id", reference_id) if benchmark is not None else reference_id
    )
    if benchmark_id is not None:
        benchmark_id = _required(benchmark_id, "benchmark id")
    definitions: dict[str, Any] = {}
    if benchmark is not None:
        for rule in benchmark.iter(prefix + "Rule"):
            rule_id = _required(rule.get("id"), "Rule id")
            if rule_id in definitions:
                raise ValueError("Benchmark contains duplicate Rule ids")
            definitions[rule_id] = rule
    rule_results = result.findall(prefix + "rule-result")
    if not rule_results or len(rule_results) > MAX_RULE_RESULTS:
        raise ValueError("TestResult must contain between 1 and 100000 rule results")
    rules: list[dict[str, Any]] = []
    normalized_bytes = 0
    descriptions: dict[str, dict[str, Any]] = {}
    for item in rule_results:
        rule_id = _required(item.get("idref"), "rule-result idref")
        outcomes = item.findall(prefix + "result")
        outcome = _text(outcomes[0]) if len(outcomes) == 1 else ""
        if outcome not in RESULTS or outcome == "waived":
            raise ValueError(
                "Rule result has a missing, duplicate or unsupported outcome"
            )
        overrides = []
        override_elements = item.findall(prefix + "override")
        if len(override_elements) > 20:
            raise ValueError("Rule result exceeds the 20 override limit")
        for override in override_elements:
            old_result = _text(_single_child(override, prefix, "old-result"))
            new_result = _text(_single_child(override, prefix, "new-result"))
            if any(
                value not in RESULTS or value == "waived"
                for value in (old_result, new_result)
            ):
                raise ValueError("Override has a missing or unsupported outcome")
            overrides.append(
                {
                    "old_result": old_result,
                    "new_result": new_result,
                    "authority": (override.get("authority") or "")[:256],
                    "time": (override.get("time") or "")[:100],
                    "remark": _text(override.find(prefix + "remark")),
                }
            )
        definition = definitions.get(rule_id)
        severity = item.get("severity") or (
            definition.get("severity") if definition is not None else None
        )
        if rule_id not in descriptions:
            descriptions[rule_id] = {
                "title": (
                    _text(definition.find(prefix + "title"))
                    if definition is not None
                    else ""
                ),
                "description": (
                    _text(definition.find(prefix + "description"), 2000)
                    if definition is not None
                    else ""
                ),
                "rationale": (
                    _text(definition.find(prefix + "rationale"), 2000)
                    if definition is not None
                    else ""
                ),
                "identifiers": [
                    _text(ident, 256)
                    for ident in (
                        definition.findall(prefix + "ident")
                        if definition is not None
                        else []
                    )[:20]
                ],
            }
        details = descriptions[rule_id]
        rules.append(
            {
                **details,
                "rule_id": rule_id,
                "result": "waived" if overrides else outcome,
                "overrides": overrides,
                "severity": (
                    severity
                    if severity in {"unknown", "info", "low", "medium", "high"}
                    else "unknown"
                ),
                "identifiers": [
                    _text(ident, 256) for ident in item.findall(prefix + "ident")[:20]
                ]
                or details["identifiers"],
                "instance_count": len(item.findall(prefix + "instance")),
                "instances": [
                    _text(instance, 256)
                    for instance in item.findall(prefix + "instance")[:20]
                ],
            }
        )
        normalized_bytes += len(json.dumps(rules[-1], separators=(",", ":"))) + 1
        if normalized_bytes > MAX_NORMALIZED_RULE_BYTES:
            raise ValueError("OpenSCAP results exceed the 16 MiB normalization limit")
    counts = Counter(item["result"] for item in rules)
    rules.sort(key=lambda item: (_RESULT_PRIORITY[item["result"]], item["rule_id"]))
    return {
        "format": (
            "arf"
            if root.tag == f"{{{ARF_NAMESPACE}}}asset-report-collection"
            else "xccdf"
        ),
        "result_id": result.get("id"),
        "profile_id": profile,
        "benchmark_id": benchmark_id,
        "benchmark_version": (
            _text(benchmark.find(prefix + "version")) if benchmark is not None else ""
        ),
        "test_system": (result.get("test-system") or "")[:1024],
        "started_at": (result.get("start-time") or "")[:100],
        "ended_at": ended,
        "reported_targets": [
            _text(item, 256) for item in result.findall(prefix + "target")[:20]
        ],
        "rule_result_count": len(rules),
        "unique_rule_count": len({item["rule_id"] for item in rules}),
        "evaluated_rule_result_count": counts["pass"] + counts["fail"],
        "counts": {value: counts[value] for value in RESULTS},
        "has_failures": bool(counts["fail"]),
        "has_inconclusive_results": any(
            counts[value]
            for value in ("error", "unknown", "notchecked", "fixed", "waived")
        ),
        "rules": rules,
    }


def assessment_controls(
    report: dict[str, Any],
) -> tuple[dict[str, Any], dict[tuple[str, str], list[dict[str, Any]]]]:
    """Project XCCDF rules into the shared control view while retaining instances."""
    profile = report["profile_id"]
    instances: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rule in report["rules"]:
        instances.setdefault((profile, rule["rule_id"]), []).append(rule)
    controls = [
        {
            "profile": profile,
            "control_id": rule_id,
            "title": rules[0]["title"],
            "impact": None,
            "severity": rules[0]["severity"],
            "status": CONTROL_STATUSES[rules[0]["result"]],
            "xccdf_result": rules[0]["result"],
        }
        for (_, rule_id), rules in instances.items()
    ]
    controls.sort(key=lambda control: control["xccdf_result"] == "notselected")
    counts = dict.fromkeys(
        ("passed", "failed", "error", "skipped", "waived", "no_tests"), 0
    )
    for control in controls:
        counts[control["status"]] += 1
    return {
        "profiles": [{"name": profile, "version": report["benchmark_version"]}],
        "profile_count": 1,
        "control_count": len(controls),
        "counts": counts,
        "xccdf_counts": report["counts"],
        "has_inconclusive_results": report["has_inconclusive_results"],
        "controls": controls,
    }, instances


def import_report(
    workspace: Path,
    report: str,
    *,
    result_id: str | None,
    expected_profile: str | None,
    max_rules: int | None,
    evidence_status: Literal["imported", "scanned"] = "imported",
) -> dict[str, Any]:
    source = local_file(report, workspace)
    with source.open("rb") as handle:
        raw = handle.read(MAX_ARF_BYTES + 1)
    if len(raw) > MAX_ARF_BYTES:
        raise ValueError("OpenSCAP report exceeds the 256 MiB processing limit")
    directory = new_directory(workspace, "report-")
    evidence = directory / "source.xml"
    normalized = directory / "results.json"
    evidence.write_bytes(raw)
    provenance = {
        "report_sha256": hashlib.sha256(raw).hexdigest(),
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "source_report": str(source),
        "report_artifact": str(evidence),
        "normalized_artifact": str(normalized),
        "evidence_status": evidence_status,
    }
    try:
        parsed = parse_report(
            raw, result_id=result_id, expected_profile=expected_profile
        )
    except ValueError as exc:
        raise ReportImportError(
            str(exc),
            {
                key: value
                for key, value in provenance.items()
                if key != "normalized_artifact"
            },
        ) from exc
    normalized.write_text(
        json.dumps({**parsed, **provenance}, separators=(",", ":")), encoding="utf-8"
    )
    return {
        **parsed,
        **provenance,
        "rules": (
            parsed["rules"]
            if max_rules is None
            else [
                {
                    **{
                        key: rule[key]
                        for key in (
                            "rule_id",
                            "title",
                            "result",
                            "severity",
                            "identifiers",
                        )
                    },
                    "instance_count": rule["instance_count"],
                }
                for rule in parsed["rules"][:max_rules]
            ]
        ),
        "rules_truncated": max_rules is not None and len(parsed["rules"]) > max_rules,
        "notice": "Imported scanner observations, not an independent attestation. Correlate reported targets with the reviewed inventory; check the Ansible recap for missing hosts. Fixed results require a fresh assessment. No ledger entries were changed.",
    }
