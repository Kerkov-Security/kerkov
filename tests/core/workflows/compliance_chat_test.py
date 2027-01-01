"""Only known assessment diagnostics can appear in the conversation."""

import json
from typing import Any

import pytest

from kerkov.core.workflows.compliance_chat import assessment_question, compliance_note


def _create_mock_record(**fields: Any) -> dict[str, Any]:
    return {
        "id": "a" * 32,
        "request": {"action": "assess", "scan": {"host": "example.org", "port": 2226}},
        "label": "RHEL 9 STIG",
        "status": "failed",
        "stage": "finished",
        "detail": "private diagnostic",
        **fields,
    }


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("ssh_refused", "was refused"),
        ("ssh_unreachable", "could not reach"),
        ("ssh_dns", "could not resolve"),
        ("ssh_trust", "host key"),
        ("ssh_auth", "authentication failed"),
        ("ssh", "start an SSH session"),
        ("sudo", "noninteractive sudo"),
        ("scanner", "verified result"),
    ],
)
def test_known_scan_failure_reaches_the_next_turn(code: str, reason: str) -> None:
    record = _create_mock_record(scan_failure=code)
    note = compliance_note(record)
    facts = json.loads(note.content.split("\n", 1)[1])
    assert reason in facts["scan_failure"]
    assert "readiness" not in facts
    assert note.context_only and "private" not in note.content


@pytest.mark.parametrize(
    "fields",
    [
        {"scan_failure": "private diagnostic"},
        {"readiness_blocker": {}, "scan_failure": ["private diagnostic"]},
        {"scan_failure": "ssh_refused", "status": "passed"},
        {"scan_failure": "ssh_refused", "readiness_blocker": "docker_daemon"},
        {"scan_failure": "ssh_refused", "readiness": [{"status": "blocked"}]},
    ],
)
def test_unknown_or_superseded_failure_does_not_guess_a_cause(
    fields: dict[str, Any],
) -> None:
    note = compliance_note(_create_mock_record(**fields))
    assert "private" not in note.content and "scan_failure" not in note.content


def test_cinc_failure_cannot_describe_an_openscap_run() -> None:
    record = _create_mock_record(scan_failure="ssh_refused")
    record["request"]["scan"]["openscap"] = {"profile": "example"}
    assert "scan_failure" not in compliance_note(record).content


@pytest.mark.parametrize(
    "fields",
    [
        {"stage": "assessment"},
        {"status": "running"},
        {"status": "unrecognized"},
        {"persistence_error": "Could not save"},
        {"id": "invalid"},
        {"request": {"action": "preview"}},
        {"request": {"action": "apply"}},
    ],
)
def test_only_finished_saved_assessments_offer_a_draft(fields: dict[str, Any]) -> None:
    assert assessment_question(_create_mock_record(**fields)) is None


def test_draft_separates_excluded_checks_without_copying_raw_labels():
    record = _create_mock_record(
        status="attention",
        before={
            "control_count": 782,
            "counts": dict(
                passed=10, failed=18, error=0, skipped=749, waived=0, no_tests=5
            ),
            "xccdf_counts": {"notapplicable": 58, "notselected": 691, "private": 7},
        },
    )
    record["request"]["scan"]["openscap"] = {"profile": "example"}
    draft = assessment_question(record)
    assert (
        draft and "58 not applicable" in draft and "691 outside this profile" in draft
    )
    assert "5 without tests" in draft
    assert "749 skipped" not in draft and "private" not in draft


def test_draft_uses_only_fresh_counts_and_selected_fields() -> None:
    counts = dict(passed=1, failed=2, error=0, skipped=3, waived=4, no_tests=0)
    record = _create_mock_record(
        status="attention",
        before={"counts": counts, "control_count": 10},
        readiness=[None],
        plan="private",
        label="private\ntext",
    )
    record["request"]["scan"].update(host="::1", user="private")
    draft = assessment_question(record)
    assert draft and "[::1]:2226" in draft and "private" not in draft
    assert "1 passed" in draft and "2 failed" in draft
    assert "3 skipped" in draft and "4 waived" in draft
    record["request"]["assessment_of"] = "b" * 32
    record.update(status="failed", scan_failure="ssh_refused")
    retry = assessment_question(record)
    assert retry and "refused" in retry and "2 failed" not in retry
    assert "No new verified assessment" in retry
