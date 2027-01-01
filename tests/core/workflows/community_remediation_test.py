"""Saved Cinc evidence, role pinning and approval boundaries for community fixes."""

import asyncio
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.cinc_runtime import snapshot_profile
from kerkov.core.compliance.community_fixes import CommunityFixStore
from kerkov.core.compliance.profile_sources import ProfileSource
from kerkov.core.compliance.reports import import_report, new_directory
from kerkov.core.workflows.compliance import ComplianceRun
from kerkov.tools.ansible_tool import AnsibleParams
from kerkov.tools.base_tool import ToolResult
from tests.core.compliance.community_fixes_test import _import_role
from tests.core.workflows.compliance_run_test import (
    _create_mock_front_end,
    _create_mock_request,
    _prepare,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)
_ANSIBLE = SimpleNamespace(name="ansible")


async def _assess(run: ComplianceRun, status: str = "failed") -> None:
    params = dict(run.scan)
    if run.assessment_count:
        params["profile"] = run.record["before"]["artifact_directory"] + "/profile"
    assert (await run.approve(SimpleNamespace(name="compliance_scan"), params)).approved
    run.result("compliance_scan", _create_mock_result(run, params, status))


def _create_mock_result(
    run: ComplianceRun, params: dict, status: str = "failed"
) -> ToolResult:
    directory = new_directory(run.workspace, "scan-")
    shutil.copytree(params["profile"], directory / "profile")
    report = directory / "source.json"
    profile = {
        "name": "linux-baseline",
        "controls": [{"id": "check", "results": [{"status": status}]}],
    }
    report.write_text(
        json.dumps(
            {"version": "7", "platform": {"name": "redhat"}, "profiles": [profile]}
        )
    )
    data = import_report(
        run.workspace,
        str(report),
        directory=directory,
        expected_profile=profile["name"],
        evidence_status="scanned",
        max_controls=200,
    )
    data.update(
        status="completed",
        engine="cinc",
        profile_name=profile["name"],
        profile_sha256=run.record["plan"]["files"]["profile_sha256"],
        artifact_directory=str(directory),
        target={key: run.scan[key] for key in ("host", "user", "port")},
        sudo=run.scan["sudo"],
    )
    return ToolResult(success=True, output=json.dumps(data), metadata=data)


def _create_mock_profile(cache: Path, fix_id: str = "os_hardening") -> Path:
    url = _import_role(CommunityFixStore(cache), fix_id)
    item = cache / ProfileSource.parse(url).key
    generation = "a" * 32
    profile = item / "versions" / generation / "profile"
    profile.mkdir(parents=True)
    origin = {"url": url, "commit": "c" * 40}
    (profile / "inspec.yml").write_text("name: linux-baseline\n")
    (profile / ".kerkov-source.json").write_text(json.dumps(origin))
    digest = snapshot_profile(profile, None, cache.parent, set())
    (item / "ready.json").write_text(
        json.dumps(dict(origin, generation=generation, profile_sha256=digest))
    )
    return profile


@pytest.fixture
def assessment(tmp_path):
    return _create_mock_assessment(tmp_path, "os_hardening")


def _create_mock_assessment(tmp_path: Path, fix_id: str) -> ComplianceRun:
    front = _create_mock_front_end(tmp_path)
    profile = _create_mock_profile(tmp_path / "cache", fix_id)
    request = _create_mock_request(tmp_path, "assess", baseline_id=None)
    request.scan.profile = str(profile)
    request.scan.user = "operator"
    source = ComplianceRun(front.context, request)

    async def save():
        await _prepare(source)
        await _assess(source)
        await source.finish(EventInterrupt())

    asyncio.run(save())
    assert source.record["status"] == "attention"
    return source


@pytest.fixture(autouse=True)
def collections():
    with (
        patch(
            "kerkov.core.workflows.compliance.prepare_role_collections",
            new=AsyncMock(return_value={"module": "pin"}),
        ) as prepare,
        patch("kerkov.core.workflows.compliance.verify_role_collections") as verify,
    ):
        yield prepare, verify


def _create_mock_preview(assessment, **updates):
    settings = {
        "action": "preview",
        "community_fix_id": "os_hardening",
        "community_fixes_of": assessment.record["id"],
        **updates,
    }
    return ComplianceRun(
        assessment.context, assessment.request.model_copy(update=settings, deep=True)
    )


async def _remediate(run: ComplianceRun, **metadata) -> None:
    assert (await run.approve(_ANSIBLE, run.remediation)).approved
    run.result(
        "ansible",
        ToolResult(
            success=True,
            output="",
            metadata={
                "check": run.remediation["check"],
                "playbook_sha256": run.record["plan"]["files"]["playbook"],
                **metadata,
            },
        ),
    )


async def _preview(assessment):
    run = _create_mock_preview(assessment)
    await _prepare(run)
    assert run.record["before"] is None
    assert not (await run.approve(_ANSIBLE, run.remediation)).approved
    await _assess(run)
    assert run.remediation["check"] and not run.remediation["bootstrap_python"]
    for change in ({"playbook": "other.yml"}, {"check": False}, {"limit": "all"}):
        assert not (await run.approve(_ANSIBLE, {**run.remediation, **change})).approved
    await _remediate(run)
    await run.finish(EventInterrupt())
    assert run.record["status"] == "previewed"
    return run


def test_whole_role_requires_fresh_assessments_and_verification(
    assessment, collections
):
    async def execute():
        preview = await _preview(assessment)
        fix = preview.record["plan"]["community_fix"]
        assert fix["role"] == "devsec.hardening.os_hardening"
        wrapper = Path(preview.remediation["playbook"])
        imports = json.loads(wrapper.read_text())
        prep = wrapper.parent / imports[0]["ansible.builtin.import_playbook"]
        assert prep.name == "devsec_linux_prerequisites.yml"
        helpers = prep.read_text()
        assert "/usr/sbin/service: initscripts-service" in helpers
        assert "/usr/sbin/auditctl" in helpers and "audit-rules" in helpers
        assert imports[1] == {"ansible.builtin.import_playbook": "os_hardening.yml"}
        assert not preview.record["plan"]["prerequisites"]["only"]
        assert "beyond the failed checks" in preview.plan_message()
        inventory = json.loads(Path(preview.remediation["inventory"]).read_text())
        host = inventory["all"]["hosts"]["selected_asset"]
        assert host["ansible_user"] == "operator" and host["ansible_become"]
        assert host["ansible_private_key_file"] == assessment.scan["private_key_file"]
        assert assessment.scan["known_hosts_file"] in host["ansible_ssh_common_args"]
        apply = _create_mock_preview(
            assessment, action="apply", preview_id=preview.record["id"]
        )
        await _prepare(apply)
        assert not apply.remediation["check"]
        assert preview.remediation["playbook"] != apply.remediation["playbook"]
        assert (
            apply.record["plan"]["fingerprint"] == preview.record["plan"]["fingerprint"]
        )
        assert not (await apply.approve(_ANSIBLE, apply.remediation)).approved
        await _assess(apply)
        await _remediate(apply)
        assert not (await apply.approve(_ANSIBLE, apply.remediation)).approved
        await _assess(apply, "passed")
        await apply.finish(EventInterrupt())
        assert apply.record["status"] == "verified"
        prepare, verify = collections
        assert prepare.await_count == 2 and verify.call_count == 5

    asyncio.run(execute())


@pytest.mark.parametrize("action", ["preview", "apply"])
def test_inconclusive_recheck_does_not_imply_a_failed_role(assessment, action):
    async def execute():
        preview_id = None
        if action == "apply":
            preview_id = (await _preview(assessment)).record["id"]
        run = _create_mock_preview(assessment, action=action, preview_id=preview_id)
        await _prepare(run)
        await _assess(run, "skipped")
        await run.finish(EventInterrupt())
        assert run.record["status"] == "attention", run.record["detail"]
        assert "role did not run" in run.record["detail"]
        assert run.record["before"]["counts"]["skipped"] == 1
        assert not run.remediation_attempted and not run.record["remediation"]

    asyncio.run(execute())


@pytest.mark.parametrize("reboot", [True, False])
@pytest.mark.parametrize("fix_id", ["os_hardening", "rhel9-stig"])
def test_role_warnings_distinguish_predictions_from_deferred_reboots(
    tmp_path, reboot, fix_id
):
    assessment = _create_mock_assessment(tmp_path, fix_id)

    async def execute():
        preview = _create_mock_preview(assessment, community_fix_id=fix_id)
        await _prepare(preview)
        await _assess(preview)
        await _remediate(preview, role_warnings={"count": 1, "reboot_required": reboot})
        await preview.finish(EventInterrupt())
        assert preview.record["status"] == "previewed"
        assert "Review 1 role warning in the Ansible log" in preview.record["detail"]
        notice = preview.record["remediation"]["role_warnings"]["notice"]
        assert notice.startswith("Review 1 role warning")
        assert preview.record["detail"].endswith(notice)
        assert ("may require a reboot" in preview.record["detail"]) is reboot
        assert "deferred" not in preview.record["detail"]
        assert "systemctl --failed" not in notice
        apply = _create_mock_preview(
            assessment,
            action="apply",
            preview_id=preview.record["id"],
            community_fix_id=fix_id,
        )
        await _prepare(apply)
        await _assess(apply)
        await _remediate(apply, role_warnings={"count": 31, "reboot_required": reboot})
        await _assess(apply, "failed")
        await apply.finish(EventInterrupt())
        assert apply.record["status"] == "attention"
        assert "Review 31 role warnings in the Ansible log" in apply.record["detail"]
        assert ("deferred a required reboot" in apply.record["detail"]) is reboot
        assert "may require" not in apply.record["detail"]
        notice = apply.record["remediation"]["role_warnings"]["notice"]
        assert ("systemctl --failed" in notice) is (reboot and fix_id == "rhel9-stig")

    asyncio.run(execute())


def test_cannot_mix_role_with_other_sources_or_unprivileged_access(assessment):
    for fields in (
        {"community_fixes_of": None},
        {"community_fix_id": None},
        {"remediation": AnsibleParams(playbook="other.yml")},
        {"bootstrap_python": True},
        {"scan": assessment.request.scan.model_copy(update={"sudo": False})},
    ):
        with pytest.raises(ValueError, match="Community fixes require"):
            _create_mock_preview(assessment, **fields)


def test_reassessment_preserves_matching_cache_origin_and_uses_latest_evidence(
    assessment,
):
    async def execute():
        request = assessment.request.model_copy(
            update={"assessment_of": assessment.record["id"]}
        )
        recovered = ComplianceRun(assessment.context, request)
        await _prepare(recovered)
        await _assess(recovered)
        await recovered.finish(EventInterrupt())
        Path(recovered.record["before"]["report_artifact"]).write_bytes(
            b"old report unavailable"
        )
        preview = _create_mock_preview(recovered, assessment_of=None)
        await _prepare(preview)
        assert (
            preview.record["plan"]["community_fix"]["source_report_sha256"]
            == recovered.record["after"]["report_sha256"]
        )

    asyncio.run(execute())


def test_only_matching_original_assessment_and_verified_evidence_allowed(assessment):
    run = _create_mock_preview(assessment, community_fix_id="ssh_hardening")
    with pytest.raises(ValueError, match="matching"):
        asyncio.run(_prepare(run))
    run = _create_mock_preview(assessment)
    run.request.scan.port = 2222
    with pytest.raises(ValueError, match="original asset"):
        asyncio.run(_prepare(run))
    origin = assessment.record["plan"]["profile_bundle"]["source"]
    origin["verification"] = "self-reported"
    assessment.store.save(assessment.record)
    with pytest.raises(ValueError, match="cache-verified"):
        asyncio.run(_prepare(_create_mock_preview(assessment)))
    origin["verification"] = "cache-verified"
    assessment.store.save(assessment.record)
    Path(assessment.record["before"]["report_artifact"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        asyncio.run(_prepare(_create_mock_preview(assessment)))


@pytest.mark.parametrize(
    "change",
    [
        "role",
        "evidence",
        "collections",
        "wrapper",
        "prerequisites",
        "skipped",
        "profile_error",
    ],
)
def test_fresh_findings_and_staged_files_rechecked_at_approval(
    assessment, collections, change
):
    async def execute():
        run = _create_mock_preview(assessment)
        await _prepare(run)
        await _assess(run, "skipped" if change == "skipped" else "failed")
        if change == "profile_error":
            run.record["before"]["profile_error_count"] = 1

        async def approve(*args):
            if change == "collections":
                collections[1].side_effect = ValueError("changed")
            elif change in {"wrapper", "prerequisites"}:
                path = Path(run.remediation["playbook"])
                if change == "prerequisites":
                    entry = json.loads(path.read_text())[0]
                    path = path.parent / entry["ansible.builtin.import_playbook"]
                path.write_bytes(b"changed")
            else:
                path = (
                    run.record["plan"]["community_fix"]["role_tasks"]
                    if change == "role"
                    else run.record["before"]["report_artifact"]
                )
                Path(path).write_bytes(b"changed")
            return ToolApprovalResult(approved=True)

        with patch.object(
            run.context.approval(), "approve", side_effect=approve
        ) as approval:
            assert not (await run.approve(_ANSIBLE, run.remediation)).approved
            assert approval.await_count == (change not in {"skipped", "profile_error"})
        await run.finish(EventInterrupt())
        assert run.record["status"] == "blocked" and not run.remediation_attempted

    asyncio.run(execute())


@pytest.mark.parametrize(
    "change", ["dependencies", "preview", "missing_check", "unsuccessful"]
)
def test_apply_refuses_changes_since_preview(assessment, collections, change):
    async def execute():
        preview = await _preview(assessment)
        if change == "dependencies":
            collections[0].return_value = {"module": "changed"}
        elif change == "preview":
            Path(preview.record["plan"]["community_fix"]["role_tasks"]).write_bytes(
                b"changed"
            )
        elif change == "missing_check":
            preview.record["remediation"].pop("check")
            preview.store.save(preview.record)
        else:
            preview.record["status"] = "failed"
            preview.store.save(preview.record)
        apply = _create_mock_preview(
            assessment, action="apply", preview_id=preview.record["id"]
        )
        with pytest.raises(ValueError, match="preview|bundle changed"):
            await _prepare(apply)
        await apply.flush()

    asyncio.run(execute())
