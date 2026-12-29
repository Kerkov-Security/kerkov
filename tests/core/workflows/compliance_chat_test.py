"""Only known assessment diagnostics can appear in the conversation."""

import json
from typing import Any

import pytest

from kerkov.core.workflows.compliance_chat import compliance_note


def _create_mock_record(**fields: Any) -> dict[str, Any]:
    return {
        "id": "a" * 32,
        "request": {"action": "assess", "scan": {"host": "example.org", "port": 2226}},
        "label": "RHEL 9 STIG",
        "status": "failed",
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
