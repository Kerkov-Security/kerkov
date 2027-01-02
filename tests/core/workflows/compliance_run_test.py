"""Durable compliance plans, gated execution and before/after comparisons."""

import json
import shlex
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.automation.profiles import ProfileStore
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.workflows import WorkflowRequest, WorkflowStore
from kerkov.core.docker_command import CommandResult
from kerkov.core.knowledge_base.models import LedgerEntry
from kerkov.core.workflows.compliance import (
    PERSISTENCE_FAILURE,
    ComplianceRun,
    read_evidence,
)
from kerkov.core.workflows.context import WorkflowContext, WorkflowObserver
from kerkov.tools.ansible_tool import AnsibleParams
from kerkov.tools.base_tool import ToolResult
from tests.core.compliance.profile_bundle_test import _create_mock_bundle
from tests.core.workflows.recording import RecordingSink

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)


class _RecordingObserver(WorkflowObserver):
    def __init__(self):
        self.projections = []

    def updated(self, projection):
        self.projections.append(projection)


def _create_mock_front_end(tmp_path):
    """A stand-in front end plus the `WorkflowContext` reading live from it."""

    row = LedgerEntry(
        id=1,
        engagement_id="root",
        section="assets",
        entry={"kind": "ip", "value": "192.0.2.1"},
    )
    front = SimpleNamespace(
        workspace_path=tmp_path,
        context_id="context",
        config=SimpleNamespace(
            execution_enabled=True,
            cinc_docker_image="fixture/cinc:7",
            compliance_projects_dir=str(tmp_path / "cache"),
        ),
        findings_ledger=SimpleNamespace(list=AsyncMock(return_value=[row])),
        approval_strategy=SimpleNamespace(
            approve=AsyncMock(return_value=ToolApprovalResult(approved=True))
        ),
        closed=False,
        sink=RecordingSink(),
        observer=_RecordingObserver(),
        notes=[],
    )
    front.context = WorkflowContext(
        config=front.config,
        workspace=lambda: front.workspace_path,
        context_id=lambda: front.context_id,
        ledger=lambda: front.findings_ledger,
        approval=lambda: front.approval_strategy,
        closed=lambda: front.closed,
        sink=front.sink,
        observer=front.observer,
        remember=front.notes.append,
    )
    return front


def _create_mock_request(tmp_path, action="preview", **updates):
    key = tmp_path / "key"
    key.write_text("fixture-key")
    key.chmod(0o600)
    known = tmp_path / "known_hosts"
    known.write_text("trusted fixture")
    baseline = builtin_baselines()[0]
    return WorkflowRequest.model_validate(
        {
            "action": action,
            "resource_id": 1,
            "baseline_id": baseline["id"],
            "scan": {
                "host": "192.0.2.1",
                "user": "root",
                "profile": baseline["profile"],
                "private_key_file": str(key),
                "known_hosts_file": str(known),
                "sudo": True,
            },
            **updates,
        }
    )


async def _prepare(run):
    with (
        patch(
            "kerkov.core.workflows.compliance.shutil.which", return_value="/bin/docker"
        ),
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch(
            "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
            new=AsyncMock(return_value=CommandResult(exit_code=0)),
        ),
    ):
        await run.prepare()


def _create_mock_assessment(run, status="failed"):
    controls = [
        {
            "profile": run.baseline["profile_name"],
            "control_id": name,
            "title": name,
            "impact": 0.7,
            "status": status,
        }
        for name in run.baseline["controls"]
    ]
    counts = dict.fromkeys(
        ["passed", "failed", "error", "skipped", "waived", "no_tests"], 0
    )
    counts[status] = len(controls)
    data = {
        "status": "completed",
        "evidence_status": "scanned",
        "profile_sha256": run.record["plan"]["files"]["profile_sha256"],
        "profile_name": run.baseline["profile_name"],
        "profile_error_count": 0,
        "artifact_directory": str(run.workspace / "artifacts/compliance/scan-fixture"),
        "target": {key: run.scan[key] for key in ["host", "user", "port"]},
        "sudo": True,
        "control_count": len(controls),
        "counts": counts,
        "controls": controls,
        "has_inconclusive_results": status
        in {"error", "skipped", "waived", "no_tests"},
    }
    return ToolResult(success=True, output=json.dumps(data), metadata=data)


async def _assess(run, status="failed"):
    params = dict(run.scan)
    if run.assessment_count:
        params["profile"] = run.record["before"]["artifact_directory"] + "/profile"
    assert (await run.approve(SimpleNamespace(name="compliance_scan"), params)).approved
    result = _create_mock_assessment(run, status)
    snapshot = Path(result.metadata["artifact_directory"]) / "profile"
    if not snapshot.exists():
        shutil.copytree(run.scan["profile"], snapshot)
    run.result("compliance_scan", result)


@pytest.mark.asyncio
async def test_existing_project_plan_accepts_dependencies_without_remediation(tmp_path):
    project = tmp_path / "external"
    _create_mock_bundle(project)
    request = _create_mock_request(tmp_path, action="assess", baseline_id=None)
    request.scan.profile = str(project)
    run = ComplianceRun(_create_mock_front_end(tmp_path).context, request)
    await _prepare(run)
    assert run.record["label"] == "upstream-project"
    assert run.record["plan"]["profile_bundle"]["dependencies"][0]["name"] == "shared"
    assert run.remediation is None
    assert "Assessment only" in run.record["plan"]["changes"]
    snapshot = Path(run.scan["profile"])
    (snapshot / "vendor" / ("1" * 64) / "libraries/shared.rb").write_text("changed")
    decision = await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    assert not decision.approved
    await run.flush()


@pytest.mark.asyncio
async def test_connection_failure_is_actionable_without_inventing_evidence(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(
        front.context,
        _create_mock_request(tmp_path, "assess"),
    )
    await _prepare(run)
    assert (
        await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    ).approved
    assert "Running the assessment" in run.record["detail"]
    run.result(
        "compliance_scan",
        ToolResult(
            success=False,
            output="{}",
            error="SSH was refused.",
            metadata={"failure_code": "ssh_refused", "status": "failed"},
        ),
    )
    await run.finish(EventInterrupt())
    saved = WorkflowStore(tmp_path).load(run.record["id"])
    assert saved["status"] == "failed"
    assert saved["detail"] == "SSH was refused."
    assert saved["scan_failure"] == "ssh_refused"
    assert saved["before"] is saved["after"] is saved["remediation"] is None
    note = front.notes[-1]
    assert "connection from the Cinc container was refused" in note.content
    assert saved["detail"] not in note.content
    assert "No new verified assessment" in note.content


async def _finish_preview(front, tmp_path, *, bootstrap=False, **metadata):
    preview = ComplianceRun(
        front.context, _create_mock_request(tmp_path, bootstrap_python=bootstrap)
    )
    await _prepare(preview)
    await _assess(preview)
    assert (
        await preview.approve(SimpleNamespace(name="ansible"), preview.remediation)
    ).approved
    assert "check mode" in preview.record["detail"]
    preview.result("ansible", ToolResult(success=True, output="", metadata=metadata))
    await preview.finish(EventInterrupt())
    return preview


@pytest.mark.asyncio
async def test_preview_apply_and_verification_are_saved_and_compared(tmp_path):
    front = _create_mock_front_end(tmp_path)
    preview = await _finish_preview(front, tmp_path, check=True)
    assert WorkflowStore(tmp_path).load(preview.record["id"])["status"] == "previewed"

    apply = ComplianceRun(
        front.context,
        _create_mock_request(tmp_path, "apply", preview_id=preview.record["id"]),
    )
    await _prepare(apply)
    assert apply.remediation["check"] is False
    await _assess(apply)
    assert (
        await apply.approve(SimpleNamespace(name="ansible"), apply.remediation)
    ).approved
    assert "Applying changes" in apply.record["detail"]
    apply.result(
        "ansible", ToolResult(success=True, output="", metadata={"check": False})
    )
    await _assess(apply, "passed")
    await apply.finish(EventInterrupt())
    saved = WorkflowStore(tmp_path).load(apply.record["id"])
    assert saved["status"] == "verified"
    assert saved["remediation_attempted"] is True
    assert all(
        c["before"] == "failed" and c["after"] == "passed"
        for c in apply.projection()["controls"]
    )
    assert front.approval_strategy.approve.await_count == 5
    assert front.sink.assistant == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"check": False},
        {"check": True, "playbook_sha256": "f" * 64},
        {"check": True, "bootstrap": True},
    ],
)
async def test_unconfirmed_check_mode_never_produces_a_preview(tmp_path, metadata):
    preview = await _finish_preview(
        _create_mock_front_end(tmp_path), tmp_path, **metadata
    )
    saved = preview.store.load(preview.record["id"])
    assert saved["status"] == "incomplete"
    assert "check mode" in saved["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "action",
        "settings",
        "missing_result",
        "failed",
        "not_check_mode",
        "digest",
        "plan",
    ],
)
async def test_apply_requires_an_intact_successful_preview(tmp_path, change):
    front = _create_mock_front_end(tmp_path)
    preview = await _finish_preview(front, tmp_path, check=True)
    saved = preview.store.load(preview.record["id"])
    assert saved["status"] == "previewed"
    if change == "action":
        saved["request"]["action"] = "assess"
    elif change == "settings":
        saved["request"]["scan"]["port"] = 2222
    elif change == "missing_result":
        saved["remediation"] = None
    elif change == "failed":
        saved["remediation"]["success"] = False
    elif change == "digest":
        saved["remediation"]["playbook_sha256"] = "f" * 64
    elif change == "plan":
        saved["plan"]["files"]["playbook"] = "f" * 64
    else:
        saved["remediation"]["check"] = False
    preview.store.save(saved)

    apply = ComplianceRun(
        front.context, _create_mock_request(tmp_path, "apply", preview_id=saved["id"])
    )
    front.approval_strategy.approve.reset_mock()
    with pytest.raises(ValueError, match="preview"):
        await _prepare(apply)
    front.approval_strategy.approve.assert_not_awaited()
    assert not apply.remediation_attempted


@pytest.mark.asyncio
async def test_failure_during_apply_preparation_is_distinct_from_an_attempt(tmp_path):
    run = ComplianceRun(
        _create_mock_front_end(tmp_path).context,
        _create_mock_request(tmp_path, "apply", preview_id="a" * 32),
    )
    run.failed = True
    run.record["detail"] = "Docker is unavailable."
    await run.finish(EventInterrupt())
    saved = WorkflowStore(tmp_path).load(run.record["id"])
    assert saved["status"] == "failed"
    assert saved["remediation_attempted"] is False


def test_remediation_log_keeps_the_failure_and_recap_within_the_preview_limit(tmp_path):
    run = ComplianceRun(
        _create_mock_front_end(tmp_path).context,
        _create_mock_request(tmp_path),
    )
    log = tmp_path / "artifacts" / "ansible.log"
    log.parent.mkdir(exist_ok=True)
    run.record["remediation"] = {"log_artifact": str(log)}
    run.record["before"] = {"normalized_artifact": str(log)}
    WorkflowStore(tmp_path).save(run.record)
    run_id = run.record["id"]
    log.write_bytes(b"x" * 32000)
    assert read_evidence(tmp_path, run_id, "remediation") == "x" * 32000
    log.write_bytes(
        b"PLAY start"
        + b"x" * 33000
        + b"HIDDEN"
        + b"x" * 33000
        + b"\xffFAILED\nPLAY RECAP"
    )
    body = read_evidence(tmp_path, run_id, "remediation")
    assert body.startswith("PLAY start") and body.endswith("FAILED\nPLAY RECAP")
    assert "Middle omitted" in body and "HIDDEN" not in body
    assert len(body) < 32100
    assert "PLAY RECAP" not in read_evidence(tmp_path, run_id, "before")


@pytest.mark.asyncio
async def test_unsafe_sequence_arguments_and_preview_mismatch_are_rejected(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    tool = SimpleNamespace(name="ansible")
    assert not (await run.approve(tool, run.remediation)).approved
    assert front.approval_strategy.approve.await_count == 0
    wrong_host = {**run.scan, "host": "192.0.2.2"}
    assert not (
        await run.approve(SimpleNamespace(name="compliance_scan"), wrong_host)
    ).approved
    assert not (await run.approve(SimpleNamespace(name="exec"), {})).approved
    await run.finish(EventInterrupt())
    assert run.record["status"] == "incomplete"
    apply = ComplianceRun(
        front.context,
        _create_mock_request(tmp_path, "apply", preview_id=run.record["id"]),
    )
    with pytest.raises(ValueError, match="preview does not match"):
        await _prepare(apply)


@pytest.mark.asyncio
async def test_changed_plan_files_fail_before_execution(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    Path(run.scan["known_hosts_file"]).write_text("changed trust")
    assert not (
        await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    ).approved
    assert front.approval_strategy.approve.await_count == 0
    await run.finish(EventInterrupt())
    assert "changed" in run.record["detail"]
    assert "plan changed" in front.notes[-1].content


@pytest.mark.asyncio
async def test_older_saved_baseline_can_be_reassessed_without_remediation_mapping(
    tmp_path,
):
    front = _create_mock_front_end(tmp_path)
    original = ComplianceRun(front.context, _create_mock_request(tmp_path, "assess"))
    await _prepare(original)
    await _assess(original)
    await original.finish(EventInterrupt())
    original.record["plan"]["baseline"].pop("remediation")
    original.store.save(original.record)
    recovered = ComplianceRun(
        front.context,
        _create_mock_request(tmp_path, "assess", assessment_of=original.record["id"]),
    )
    await _prepare(recovered)
    assert recovered.record["plan"]["baseline"]["remediation"] == {}
    await recovered.flush()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "error", "skipped", "waived", "no_tests"])
async def test_nonpassing_assessments_never_claim_baseline_passed(tmp_path, status):
    run = ComplianceRun(
        _create_mock_front_end(tmp_path).context,
        _create_mock_request(tmp_path, "assess"),
    )
    await _prepare(run)
    await _assess(run, status)
    await run.finish(EventInterrupt())
    assert run.record["status"] == "attention"


@pytest.mark.asyncio
async def test_partial_failure_can_be_reassessed_but_never_retried_or_verified(
    tmp_path,
):
    run = ComplianceRun(
        _create_mock_front_end(tmp_path).context, _create_mock_request(tmp_path)
    )
    await _prepare(run)
    await _assess(run)
    assert (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    run.result("ansible", ToolResult(success=False, output="", error="Partial changes"))
    assert not (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    await run.finish(EventInterrupt())
    assert run.record["status"] == "failed"
    assert run.record["detail"] == "Partial changes"


@pytest.mark.asyncio
async def test_execution_disabled_does_not_touch_docker_or_plan_files(tmp_path):
    front = _create_mock_front_end(tmp_path)
    front.config.execution_enabled = False
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    with patch(
        "kerkov.core.workflows.compliance.SubprocessCommandRunner.run", new=AsyncMock()
    ) as docker:
        with pytest.raises(ValueError, match="EXECUTION_ENABLED"):
            await run.prepare()
    docker.assert_not_called()
    assert not run.store.root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", ["workspace", "context", "closed"])
async def test_retired_run_does_not_write_into_another_conversation(tmp_path, retired):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path, "assess"))
    if retired == "workspace":
        front.workspace_path = tmp_path / "another"
    elif retired == "context":
        front.context_id = "another"
    else:
        front.closed = True
    await run.finish(EventInterrupt())
    assert front.notes == []


@pytest.mark.asyncio
async def test_failed_reassessment_does_not_replay_previous_counts(tmp_path):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path, "assess")
    run = ComplianceRun(front.context, request)
    await _prepare(run)
    await _assess(run)
    await run.finish(EventInterrupt())
    assert len(front.notes) == 1 and '"control_outcomes"' in front.notes[0].content
    request = request.model_copy(update={"assessment_of": run.record["id"]})
    retry = ComplianceRun(front.context, request)
    await _prepare(retry)
    assert retry.record["before"]
    retry.failed = True
    retry.record["detail"] = "/private/failure.txt"
    await retry.finish(EventInterrupt())
    note = front.notes[-1]
    assert '"control_outcomes"' not in note.content and "/private" not in note.content
    assert "No new verified assessment" in note.content


@pytest.mark.asyncio
async def test_reassessment_uses_original_profile_and_preserves_the_prior_run(
    tmp_path, monkeypatch
):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path, "assess")
    project = tmp_path / "old-cache-generation"
    shutil.copytree(request.scan.profile, project)
    request.scan.profile = str(project)
    baseline = {**builtin_baselines()[0], "profile": str(project)}
    monkeypatch.setattr(
        "kerkov.core.workflows.compliance.builtin_baselines", lambda: [baseline]
    )
    run = ComplianceRun(front.context, request)
    await _prepare(run)
    await _assess(run)
    await run.finish(EventInterrupt())
    shutil.rmtree(project)
    request = run.request.model_copy(update={"assessment_of": run.record["id"]})
    reassess = ComplianceRun(front.context, request)
    await _prepare(reassess)
    await _assess(reassess, "passed")
    await reassess.finish(EventInterrupt())
    assert reassess.record["status"] == "passed"
    assert all(
        c["before"] == "failed" and c["after"] == "passed"
        for c in reassess.projection()["controls"]
    )
    assert WorkflowStore(tmp_path).load(run.record["id"])["status"] == "attention"


@pytest.mark.asyncio
async def test_approval_wait_rechecks_asset_before_execution(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path, "assess"))
    await _prepare(run)

    async def approve(tool, params):
        front.findings_ledger.list.return_value = []
        return ToolApprovalResult(approved=True)

    front.approval_strategy.approve.side_effect = approve
    decision = await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    assert not decision.approved
    assert "changed while awaiting approval" in decision.user_message
    assert run.projection()["detail"] == decision.user_message
    assert run.pending is None
    # A later read of the evidence must not replace the reason the run stopped.
    assert (await run.approve(SimpleNamespace(name="recall"), {})).approved
    await run.finish(EventInterrupt())
    assert run.record["status"] == "blocked"
    saved = WorkflowStore(tmp_path).load(run.record["id"])
    assert saved["detail"] == decision.user_message
    assert "plan changed" in front.notes[-1].content
    assert "approval denied" not in front.notes[-1].content.lower()


@pytest.mark.asyncio
async def test_plan_snapshot_cannot_bypass_artifact_profile_validation(tmp_path):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path, "assess")
    source = tmp_path / "artifacts/untrusted"
    source.mkdir(parents=True)
    (source / "inspec.yml").write_text("name: untrusted")
    request.baseline_id = None
    request.scan.profile = str(source)
    run = ComplianceRun(front.context, request)
    with pytest.raises(ValueError, match="artifact subtree"):
        await _prepare(run)


@pytest.mark.asyncio
async def test_generated_inventory_keeps_explicit_ssh_trust_with_quoted_paths(tmp_path):
    request = _create_mock_request(tmp_path)
    trust = tmp_path / "trusted ' host keys"
    trust.write_text("fixture trust")
    request.scan.known_hosts_file = str(trust)
    run = ComplianceRun(_create_mock_front_end(tmp_path).context, request)
    await _prepare(run)
    inventory = json.loads(Path(run.remediation["inventory"]).read_text())
    assert set(inventory["all"]["hosts"]) == {"selected_asset"}
    host = inventory["all"]["hosts"]["selected_asset"]
    args = shlex.split(host["ansible_ssh_common_args"])
    assert "StrictHostKeyChecking=yes" in args
    assert "IdentitiesOnly=yes" in args
    assert f"UserKnownHostsFile={json.dumps(str(trust))}" in args
    assert Path(run.remediation["playbook"]).is_relative_to(Path(run.scan["profile"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["imported", "changed_hash", "wrong_host", "missing_counts", "wrong_control"],
)
async def test_only_matching_scanned_evidence_can_complete_an_assessment(
    tmp_path, change
):
    run = ComplianceRun(
        _create_mock_front_end(tmp_path).context,
        _create_mock_request(tmp_path, "assess"),
    )
    await _prepare(run)
    assert (
        await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    ).approved
    data = json.loads(_create_mock_assessment(run).output)
    if change == "imported":
        data["evidence_status"] = "imported"
    elif change == "changed_hash":
        data["profile_sha256"] = "b" * 64
    elif change == "wrong_host":
        data["target"]["host"] = "192.0.2.2"
    elif change == "missing_counts":
        del data["counts"]
    else:
        data["controls"][0]["control_id"] = "unrelated-control"
    run.result(
        "compliance_scan",
        ToolResult(success=True, output=json.dumps(data), metadata=data),
    )
    await run.finish(EventInterrupt())
    assert run.record["status"] == "failed"
    assert run.record["before"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bootstrap", [True, False])
async def test_custom_remediation_keeps_selected_alias_and_groups(tmp_path, bootstrap):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path)
    request.baseline_id = None
    playbook = tmp_path / "remediate.yml"
    playbook.write_text("- hosts: webservers\n  tasks: []\n")
    request.bootstrap_python = bootstrap
    module = Path(
        "collections/ansible_collections/lab/fixture/plugins/modules/check.py"
    )
    (tmp_path / module).parent.mkdir(parents=True)
    (tmp_path / module).write_text("# fixture")
    template = tmp_path / "profile.json"
    template.write_text(
        json.dumps(
            {
                "name": "custom",
                "hosts": [
                    {
                        "resource_id": 1,
                        "alias": "web1",
                        "groups": ["webservers"],
                        "user": "root",
                        "private_key_file": request.scan.private_key_file,
                    },
                    {
                        "resource_id": 2,
                        "alias": "web2",
                        "groups": ["webservers", "other"],
                        "user": "root",
                        "private_key_file": request.scan.private_key_file,
                    },
                ],
                "playbooks": {"fix": str(playbook)},
            }
        )
    )
    rows = await front.findings_ledger.list()
    rows.append(
        LedgerEntry(
            id=2,
            engagement_id="root",
            section="assets",
            entry={"kind": "ip", "value": "192.0.2.2"},
        )
    )
    ProfileStore(tmp_path).create(template, rows)
    request.remediation = AnsibleParams(profile="custom", playbook="fix", limit="web1")
    run = ComplianceRun(front.context, request)
    await _prepare(run)
    assert 'Saved Ansible profile for inspection: "custom"' in run.plan_message()
    if bootstrap:
        staged = Path(run.remediation["playbook"]).parent / module
        assert staged != tmp_path / module and staged.read_text() == "# fixture"
        run._check_files()
        staged.write_text("# changed")
        with pytest.raises(ValueError, match="collections changed"):
            run._check_files()
        staged.write_text("# fixture")
    inspection = AnsibleParams(action="profile", profile="custom").model_dump()
    assert (await run.approve(SimpleNamespace(name="ansible"), inspection)).approved
    run.result(
        "ansible",
        ToolResult(success=True, output="profile", metadata={"action": "profile"}),
    )
    assert not run.remediation_attempted
    assert run.record["remediation"] is None
    assert not (
        await run.approve(
            SimpleNamespace(name="ansible"), {**inspection, "profile": "other"}
        )
    ).approved
    assert not run.blocked
    inventory = json.loads(Path(run.remediation["inventory"]).read_text())
    assert run.remediation["limit"] == "web1"
    assert set(inventory["all"]["hosts"]) == {"web1"}
    assert inventory["all"]["children"] == {"webservers": {"hosts": {"web1": {}}}}
    assert (
        "StrictHostKeyChecking=yes"
        in inventory["all"]["hosts"]["web1"]["ansible_ssh_common_args"]
    )
    await run.finish(EventInterrupt())


@pytest.mark.asyncio
@pytest.mark.parametrize("during_approval", [False, True])
@pytest.mark.parametrize(
    "change", ["control", "library", "removed", "symlink", "inventory"]
)
async def test_reviewed_files_rechecked_before_execution(
    tmp_path, during_approval, change
):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)

    def mutate():
        profile = Path(run.scan["profile"])
        control = next((profile / "controls").glob("*.rb"))
        if change == "control":
            control.write_text("changed control")
        elif change == "library":
            library = profile / "libraries" / "new.rb"
            library.parent.mkdir(exist_ok=True)
            library.write_text("changed library")
        elif change == "removed":
            control.unlink()
        elif change == "symlink":
            (profile / "linked").symlink_to(control)
        else:
            Path(run.remediation["inventory"]).write_text("{}")

    async def approve(tool, params):
        mutate()
        return ToolApprovalResult(approved=True)

    if during_approval:
        front.approval_strategy.approve.side_effect = approve
    else:
        mutate()
    assert not (
        await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    ).approved
    assert front.approval_strategy.approve.await_count == int(during_approval)
    await run.finish(EventInterrupt())


@pytest.mark.asyncio
async def test_verification_checks_actual_artifact_profile(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    await _assess(run)
    run.request.action = "apply"
    run.remediation_attempted = True
    profile = Path(run.record["before"]["artifact_directory"]) / "profile"
    next((profile / "controls").glob("*.rb")).write_text("changed verification")
    params = {**run.scan, "profile": str(profile)}
    assert not (
        await run.approve(SimpleNamespace(name="compliance_scan"), params)
    ).approved
    assert front.approval_strategy.approve.await_count == 1
    await run.finish(EventInterrupt())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denial", ["outside_read", "invalid_scan", "ledger", "inspection", "exec"]
)
async def test_harmless_denials_allow_planned_remediation(tmp_path, denial):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    await _assess(run)
    tool, params = {
        "outside_read": ("read", {"file_path": str(tmp_path / "other.yml")}),
        "invalid_scan": ("compliance_scan", {"host": "wrong"}),
        "ledger": ("ledger", {"op": "list"}),
        "inspection": ("ansible", {"action": "profile", "profile": "other"}),
        "exec": ("exec", {"command": "true"}),
    }[denial]
    front.approval_strategy.approve.return_value = ToolApprovalResult(approved=False)
    assert not (await run.approve(SimpleNamespace(name=tool), params)).approved
    assert not run.blocked
    front.approval_strategy.approve.return_value = ToolApprovalResult(approved=True)
    assert (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    run.result(
        "ansible", ToolResult(success=True, output="{}", metadata={"check": True})
    )
    await run.finish(EventInterrupt())
    assert run.record["status"] == "previewed"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["compliance_scan", "ansible"])
async def test_operator_execution_denial_blocks_remediation(tmp_path, tool_name):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    if tool_name == "ansible":
        await _assess(run)
    front.approval_strategy.approve.return_value = ToolApprovalResult(
        approved=False, user_message="private reason"
    )
    params = run.scan if tool_name == "compliance_scan" else run.remediation
    assert not (await run.approve(SimpleNamespace(name=tool_name), params)).approved
    assert run.blocked
    assert not (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    await run.finish(EventInterrupt())
    assert run.record["status"] == "blocked"
    assert "Tool approval denied" in run.record["detail"]
    assert "approval denied" in front.notes[-1].content
    assert "private reason" not in front.notes[-1].content


@pytest.mark.asyncio
async def test_rejected_read_after_verification_does_not_replace_verified_outcome(
    tmp_path,
):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    await _assess(run)
    run.request.action = "apply"
    run.remediation["check"] = False
    assert (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    run.result("ansible", ToolResult(success=True, output="{}"))
    await _assess(run, "passed")
    assert not (
        await run.approve(SimpleNamespace(name="read"), {"file_path": "/outside"})
    ).approved
    await run.finish(EventInterrupt())
    assert run.record["status"] == "verified"


@pytest.mark.asyncio
async def test_oversized_update_keeps_last_readable_record_and_warns(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    await run.flush()
    saved = run.store.load(run.record["id"])
    run.record["detail"] = "x" * (2 * 1024 * 1024)
    run.publish()
    await run.flush()
    assert run.blocked
    assert front.sink.warnings == [PERSISTENCE_FAILURE]
    assert run.store.load(saved["id"]) == saved


@pytest.mark.asyncio
async def test_storage_failure_keeps_tool_result_and_retries_final_record(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    assert (
        await run.approve(SimpleNamespace(name="compliance_scan"), run.scan)
    ).approved
    result = _create_mock_assessment(run)
    with patch.object(run.store, "save", side_effect=OSError("disk full")):
        run.output.tool_succeeded("compliance_scan", result)
        await run.flush()
        assert run.record["before"] is not None
        assert run.blocked
        assert ("compliance_scan", True) in front.sink.results
        assert front.sink.warnings == [PERSISTENCE_FAILURE]
        assert not (
            await run.approve(SimpleNamespace(name="ansible"), run.remediation)
        ).approved
        await run.finish(EventInterrupt())
        assert run.projection()["persistence_error"]
        assert '"saved": false' in front.notes[0].content
        assert run.record["id"][:12] not in front.notes[0].content
    await run.finish(EventInterrupt())
    assert len(front.notes) == 1
    saved = run.store.load(run.record["id"])
    assert saved["before"] == run.record["before"]
    assert saved["status"] == "blocked"
    assert "persistence_error" not in saved


@pytest.mark.asyncio
async def test_failed_conversation_write_preserves_run_and_warns(tmp_path):
    from dataclasses import replace

    def fail(_message):
        raise OSError("disk full")

    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(
        replace(front.context, remember=fail), _create_mock_request(tmp_path, "assess")
    )
    await _prepare(run)
    await _assess(run, "passed")
    await run.finish(EventInterrupt())
    assert run.store.load(run.record["id"])["status"] == "passed"
    assert "could not be saved to conversation" in front.sink.warnings[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("write_number", [1, 2])
async def test_approval_write_failure_never_returns_execution_permission(
    tmp_path, write_number
):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path))
    await _prepare(run)
    await _assess(run)
    save = run.store.save
    writes = 0

    def save_or_fail(record):
        nonlocal writes
        writes += 1
        if writes == write_number:
            raise OSError("disk full")
        save(record)

    with patch.object(run.store, "save", side_effect=save_or_fail):
        assert not (
            await run.approve(SimpleNamespace(name="ansible"), run.remediation)
        ).approved
    assert not run.remediation_attempted
    assert run.pending is None
    await run.finish(EventInterrupt())


@pytest.mark.asyncio
async def test_reassessment_without_prepared_plan_has_actionable_error(tmp_path):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path, "assess")
    original = ComplianceRun(front.context, request)
    original.failed = True
    await original.finish(EventInterrupt())
    recovery = ComplianceRun(
        front.context,
        request.model_copy(update={"assessment_of": original.record["id"]}),
    )
    with pytest.raises(ValueError, match="no prepared profile"):
        await _prepare(recovery)


@pytest.mark.asyncio
async def test_reassessment_ignores_runtime_and_display_limits(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path, "assess"))
    await _prepare(run)
    await _assess(run)
    await run.finish(EventInterrupt())
    request = run.request.model_copy(
        deep=True, update={"assessment_of": run.record["id"]}
    )
    request.scan.timeout_seconds += 1
    request.scan.max_controls += 1
    recovery = ComplianceRun(front.context, request)
    await _prepare(recovery)
    await _assess(recovery, "passed")
    await recovery.finish(EventInterrupt())
    assert recovery.record["status"] == "passed"


@pytest.mark.asyncio
async def test_assessment_cannot_hide_controls_behind_a_display_limit(tmp_path):
    front = _create_mock_front_end(tmp_path)
    run = ComplianceRun(front.context, _create_mock_request(tmp_path, "assess"))
    await _prepare(run)
    tool = SimpleNamespace(name="compliance_scan")
    decision = await run.approve(tool, {**run.scan, "max_controls": 1})
    assert not decision.approved
    assert "max_controls 200" in decision.user_message
    assert front.approval_strategy.approve.await_count == 0
    assert run.pending is None
    await _assess(run, "passed")
    await run.finish(EventInterrupt())
    assert run.record["status"] == "passed"
    assert len(run.record["before"]["controls"]) == len(run.baseline["controls"])


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_python_bootstrap_requires_explicit_matching_preview(tmp_path, enabled):
    front = _create_mock_front_end(tmp_path)
    request = _create_mock_request(tmp_path, bootstrap_python=enabled)
    run = ComplianceRun(front.context, request)
    await _prepare(run)
    assert run.remediation["bootstrap_python"] is False
    assert ("prerequisites" in run.record["plan"]) is enabled
    await _assess(run)
    assert (
        await run.approve(SimpleNamespace(name="ansible"), run.remediation)
    ).approved
    run.result(
        "ansible",
        ToolResult(
            success=True,
            output="{}",
            metadata={
                "check": True,
                "playbook_sha256": run.record["plan"]["files"]["playbook"],
            },
        ),
    )
    await run.finish(EventInterrupt())
    assert run.record["status"] == "previewed"
    apply_request = request.model_copy(
        update={
            "action": "apply",
            "preview_id": run.record["id"],
            "bootstrap_python": not enabled,
        }
    )
    apply = ComplianceRun(front.context, apply_request)
    with pytest.raises(ValueError, match="preview does not match"):
        await _prepare(apply)


async def _apply_with_python_preview(tmp_path, missing):
    front = _create_mock_front_end(tmp_path)
    preview = ComplianceRun(
        front.context, _create_mock_request(tmp_path, bootstrap_python=True)
    )
    await _prepare(preview)
    await _assess(preview)
    tool = SimpleNamespace(name="ansible")
    assert (await preview.approve(tool, preview.remediation)).approved
    files = preview.record["plan"]["files"]
    marker = {"task": "Kerkov | Preview requires Python installation first"}
    preview.result(
        "ansible",
        ToolResult(
            success=True,
            output="",
            metadata={
                "check": True,
                "playbook_sha256": files["playbook"],
                "changed_tasks": [marker] if missing else [],
            },
        ),
    )
    await preview.finish(EventInterrupt())
    assert preview.record["remediation"]["prerequisites_only"] is missing
    assert preview.record["plan"]["prerequisites"]["only"] is missing
    assert ("prerequisites only" in preview.record["plan"]["changes"]) is missing
    request = _create_mock_request(
        tmp_path, "apply", bootstrap_python=True, preview_id=preview.record["id"]
    )
    apply = ComplianceRun(front.context, request)
    await _prepare(apply)
    assert apply.record["plan"]["fingerprint"] == preview.record["plan"]["fingerprint"]
    entry = Path(apply.remediation["playbook"])
    assert entry.name == ("bootstrap_python.yml" if missing else "remediation.yml")
    assert ("remediate.yml" in entry.read_text()) is not missing
    await _assess(apply)
    assert (await apply.approve(tool, apply.remediation)).approved
    apply.result(
        "ansible", ToolResult(success=True, output="", metadata={"check": False})
    )
    await _assess(apply, "passed")
    await apply.finish(EventInterrupt())
    return preview, apply


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_matching_preview_limits_apply_to_reviewed_steps(tmp_path, missing):
    _, apply = await _apply_with_python_preview(tmp_path, missing)
    assert apply.record["status"] == ("attention" if missing else "verified")
    if missing:
        assert "Preview the fixes again" in apply.record["detail"]


@pytest.mark.asyncio
async def test_changed_prerequisites_block_execution(tmp_path):
    front = _create_mock_front_end(tmp_path)
    preview = ComplianceRun(
        front.context, _create_mock_request(tmp_path, bootstrap_python=True)
    )
    await _prepare(preview)
    await _assess(preview)
    Path(preview.remediation["playbook"]).with_name("bootstrap_python.yml").write_text(
        "[]"
    )
    decision = await preview.approve(
        SimpleNamespace(name="ansible"), preview.remediation
    )
    assert not decision.approved
    assert not preview.remediation_attempted
    await preview.finish(EventInterrupt())
