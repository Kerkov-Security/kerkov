"""Browser-session adapters over the shared compliance workflow."""

import asyncio
import hashlib
import json
import shlex
import sys
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.cancellable_task import EventInterrupt, InterruptedByUser
from kerkov.core.compliance.baselines import builtin_baselines
from kerkov.core.compliance.custom_profiles import CustomProfile, CustomProfileStore
from kerkov.core.compliance.recommendation import OS_RELEASE_PROBE
from kerkov.core.compliance.scap_catalog import ScapPreset, scap_preset
from kerkov.core.compliance.scap_modules import SCAP_MODULES, ScapModule
from kerkov.core.compliance.scap_releases import ScapRelease
from kerkov.core.compliance.workflows import WorkflowRequest, WorkflowStore
from kerkov.core.docker_command import CommandResult
from kerkov.core.knowledge_base.models import LedgerEntry
from kerkov.core.session.modes import ModeType
from kerkov.core.workflows.compliance import ComplianceRun
from kerkov.core.workflows.compliance_plan import is_community_plan
from kerkov.providers.base_provider import ContextOverflowError
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.compliance_scan_tool import ComplianceScanParams, ComplianceScanTool
from kerkov.web.runtime.compliance import (
    build_run,
    list_runs,
    read_evidence,
    recommend_for_host,
)
from kerkov.web.runtime.events import WebEventBus, WorkflowEventBus

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)


def _create_mock_session(tmp_path):
    row = LedgerEntry(
        id=1,
        engagement_id="root",
        section="assets",
        entry={"kind": "ip", "value": "192.0.2.1"},
    )
    return SimpleNamespace(
        workspace_path=tmp_path,
        inventory=SimpleNamespace(context_id="context"),
        config=SimpleNamespace(
            execution_enabled=True,
            cinc_docker_image="fixture/cinc:7",
            compliance_projects_dir=str(tmp_path / "cache"),
        ),
        findings_ledger=SimpleNamespace(list=AsyncMock(return_value=[row])),
        bus=WebEventBus(),
        approval_strategy=SimpleNamespace(
            approve=AsyncMock(return_value=ToolApprovalResult(approved=True))
        ),
        _closed=False,
        _append_message=lambda message: None,
        compliance_run=None,
    )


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


@pytest.mark.asyncio
async def test_assessment_prompt_omits_unset_arguments_and_matches_plan(tmp_path):
    run = build_run(
        _create_mock_session(tmp_path),
        _create_mock_request(tmp_path, action="assess").model_dump(),
        "assess",
    )
    with (
        patch(
            "kerkov.core.workflows.compliance.shutil.which", return_value="/bin/docker"
        ),
        patch(
            "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
            new=AsyncMock(return_value=CommandResult(exit_code=0)),
        ),
    ):
        await run.prepare()
    line = next(
        line
        for line in run.plan_message().splitlines()
        if line.startswith("Assessment arguments: ")
    )
    params = json.loads(line.removeprefix("Assessment arguments: "))
    assert "openscap" not in params
    assert "inputs_file" not in params
    decision = await run.approve(SimpleNamespace(name="compliance_scan"), params)
    assert decision.approved
    await run.flush()


@pytest.mark.asyncio
async def test_scap_plan_requires_only_ansible_and_rejects_changed_content(tmp_path):
    session = _create_mock_session(tmp_path)
    original = _create_mock_request(tmp_path, action="assess").model_dump()
    profile = "xccdf_example_profile_server"
    fixture = (
        Path(__file__).resolve().parents[1]
        / "core/compliance/fixtures/openscap-datastream.xml"
    )
    raw = fixture.read_bytes()
    datastream = tmp_path / "datastream.xml"
    datastream.write_bytes(raw)
    original["baseline_id"] = None
    original["scan"].update(
        profile=str(datastream),
        openscap={
            "distribution": "Ubuntu",
            "version": "24.04",
            "profile_id": profile,
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
    )
    request = WorkflowRequest.model_validate(original)
    with pytest.raises(ValueError, match="assessment only"):
        build_run(
            session,
            request.model_copy(update={"action": "apply"}).model_dump(),
            "apply",
        )
    run = build_run(session, request.model_dump(), "assess")
    with (
        patch(
            "kerkov.core.workflows.compliance.shutil.which", side_effect=AssertionError
        ),
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
    ):
        await run.prepare()
    snapshot = Path(run.scan["profile"])
    assert snapshot != datastream and snapshot.read_bytes() == raw
    assert run.record["plan"]["engine"] == "openscap"
    assert not is_community_plan(run)
    assert "compliance_scan" in run.plan_message()
    snapshot.write_bytes(b"changed")
    result = await run.approve(ComplianceScanTool(config=session.config), run.scan)
    assert not result.approved
    session.approval_strategy.approve.assert_not_awaited()
    from kerkov.core.compliance.openscap import assessment_controls, parse_report

    parsed = parse_report(
        (
            Path(__file__).parents[1] / "core/compliance/fixtures/results.xml"
        ).read_bytes()
    )
    summary, _ = assessment_controls(parsed)
    assert "profile_error_count" not in summary
    data = {
        **summary,
        "engine": "openscap",
        "status": "completed",
        "evidence_status": "scanned",
        "profile_name": profile,
        "profile_sha256": original["scan"]["openscap"]["sha256"],
        "artifact_directory": str(tmp_path / "artifacts/compliance/fixture"),
        "target": {key: run.scan[key] for key in ("host", "user", "port")},
        "sudo": run.scan["sudo"],
    }
    run.pending = "compliance_scan"
    run.result(
        "compliance_scan",
        ToolResult(
            success=True, output=json.dumps(data), metadata={"status": "completed"}
        ),
    )
    assert run.assessment_count == 1
    assert not run.failed


@pytest.mark.asyncio
async def test_custom_profile_run_pins_saved_checks_and_reassesses_snapshot(tmp_path):
    session = _create_mock_session(tmp_path)
    store = CustomProfileStore(Path(session.config.compliance_projects_dir))
    draft = CustomProfile.model_validate(
        {
            "name": "Account check",
            "checks": [
                {"kind": "file_mode", "target": "/etc/passwd", "expected": "0644"}
            ],
        }
    )
    saved = store.save(draft, None)
    request = _create_mock_request(
        tmp_path, action="assess", baseline_id=None
    ).model_dump()
    request["custom_profile"] = {"id": saved["id"], "revision": saved["revision"]}
    request["scan"]["profile"] = saved["id"]
    with (
        patch(
            "kerkov.core.workflows.compliance.shutil.which", return_value="/bin/docker"
        ),
        patch(
            "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
            new=AsyncMock(return_value=CommandResult(exit_code=0)),
        ),
    ):
        with pytest.raises(ValueError, match="assessment only"):
            build_run(session, {**request, "action": "preview"}, "preview")
        run = build_run(session, request, "scan")
        await run.prepare()
        await run.flush()
        assert run.record["label"] == "Account check"
        original = (Path(run.scan["profile"]) / "controls/checks.rb").read_bytes()
        assert b"cmp '0644'" in original
        store.save(
            draft.model_copy(update={"name": "New title"}), run.request.custom_profile
        )
        with pytest.raises(ValueError, match="profile changed"):
            await build_run(session, request, "stale").prepare()
        retry = build_run(
            session, {**request, "assessment_of": run.record["id"]}, "retry"
        )
        await retry.prepare()
        await retry.flush()
        assert retry.record["label"] == "Account check"
        assert (
            Path(retry.scan["profile"]) / "controls/checks.rb"
        ).read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("goal", "command_output", "profile_id"),
    [
        (
            "stig",
            "KERKOV_OS_RELEASE=Linux\nID=ubuntu\nVERSION_ID=24.04",
            "mitre-ubuntu-2404-stig",
        ),
        (
            "pci",
            "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
            "KERKOV_OS_RELEASE=Linux\nID=rhel\nVERSION_ID=9.9",
            "pci-dss-rhel9-ssg-latest",
        ),
    ],
)
async def test_auto_detection_uses_shared_tool_approval_on_bound_endpoint(
    tmp_path, goal, command_output, profile_id
):
    session = _create_mock_session(tmp_path)
    request = _create_mock_request(tmp_path, action="assess").model_dump()["scan"]
    request.update(port=2222, profile="auto")
    session.tools = [SimpleNamespace(name="exec")]
    session.engine = SimpleNamespace(
        execute_tool_call=AsyncMock(
            return_value=(
                ToolApprovalResult(approved=True),
                ToolResult(
                    success=True,
                    output=command_output,
                    metadata={"exit_code": 0},
                ),
            )
        )
    )
    bus = WorkflowEventBus(session.bus, "detect")
    content = {"action": "recommend", "resource_id": 1, "goal": goal, "scan": request}
    await recommend_for_host(session, content, bus, EventInterrupt(), "detect")
    call = session.engine.execute_tool_call.await_args
    assert call.kwargs["approval"] is session.approval_strategy
    assert call.kwargs["stop_sensitive"] is True
    argv = shlex.split(call.args[1].parameters["command"])
    assert argv[0] == "ssh" and "StrictHostKeyChecking=yes" in argv
    assert argv[-5:] == [
        "-p",
        "2222",
        "--",
        "192.0.2.1",
        OS_RELEASE_PROBE,
    ]
    started, finished, event = session.bus.drain_nowait()
    assert started["payload"]["event_type"] == "tool.start"
    assert finished["payload"]["event_type"] == "tool.result"
    assert finished["payload"]["payload"]["success"]
    assert event["payload"]["event_type"] == "compliance.recommended"
    assert event["payload"]["payload"]["id"] == profile_id
    with pytest.raises(ValueError, match="host changed"):
        await recommend_for_host(
            session, {**content, "resource_id": 9}, bus, EventInterrupt(), "detect"
        )
    assert session.engine.execute_tool_call.await_count == 1


@pytest.mark.asyncio
async def test_current_catalog_release_is_bound_by_controller_and_saved_for_rescan(
    tmp_path,
):
    session = _create_mock_session(tmp_path)
    preset = scap_preset("cui-rhel10-ssg-latest")
    raw = (
        (Path(__file__).parents[1] / "core/compliance/fixtures/openscap-datastream.xml")
        .read_bytes()
        .replace(b"xccdf_example_profile_server", preset.profile_id.encode())
    )
    path = tmp_path / preset.filename
    path.write_bytes(raw)
    release = ScapRelease(version="0.1.83", sha256="a" * 64, sha512="b" * 128, size=123)
    bound = replace(
        preset,
        upstream=release,
        sha256=hashlib.sha256(raw).hexdigest(),
        upstream_playbook_sha256="c" * 64,
    )
    request = _create_mock_request(
        tmp_path, action="assess", baseline_id=None, scap_preset_id=preset.id
    ).model_dump()
    request["scan"]["profile"] = preset.filename
    with (
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch(
            "kerkov.core.workflows.compliance.resolve_scap_release",
            new=AsyncMock(return_value=(bound, False)),
        ) as resolve,
        patch(
            "kerkov.core.workflows.compliance.prepare_scap_preset",
            new=AsyncMock(return_value=path),
        ) as prepare,
    ):
        for changed in (
            {"openscap": bound.settings()},
            {"inputs_file": "vars.yml"},
            {"profile": "another.xml"},
        ):
            with pytest.raises(ValueError, match="selected catalog profile"):
                build_run(
                    session,
                    {**request, "scan": {**request["scan"], **changed}},
                    "changed",
                )
        with pytest.raises(ValueError, match="assessment only"):
            build_run(session, {**request, "action": "preview"}, "invalid")
        run = build_run(session, request, "new")
        await run.prepare()
        await run.flush()
        assert resolve.await_args.args[1:] == (preset, None)
        assert (
            run.request.scan.openscap.model_dump()
            == run.scan["openscap"]
            == bound.settings()
        )
        assert run.record["request"] == run.request.model_dump()
        assert run.record["signature"] == run.request.signature()
        assert run.record["plan"]["scap_source"] == bound.source()
        recheck = {**run.record["request"], "assessment_of": run.record["id"]}
        retry = build_run(session, recheck, "retry")
        await retry.prepare()
        await retry.flush()
        assert resolve.await_args.args[1:] == (preset, bound.source())
        assert retry.record["plan"]["scap_source"] == bound.source()
        assert Path(retry.scan["profile"]).read_bytes() == raw
        prepare.assert_awaited_once()
        resolve.return_value = (replace(bound, sha256="d" * 64), False)
        with pytest.raises(ValueError, match="saved assessment"):
            await build_run(session, recheck, "substitution").prepare()
        run.record["plan"].pop("scap_source")
        run.store.save(run.record)
        with pytest.raises(ValueError, match="Missing release"):
            await build_run(session, recheck, "missing").prepare()


@pytest.mark.asyncio
async def test_pci_catalog_plan_matches_pin_and_reuses_saved_snapshot(tmp_path):
    session = _create_mock_session(tmp_path)
    preset = ScapPreset(9, "0" * 64)
    source = tmp_path / preset.filename
    raw = (
        Path(__file__).parents[1] / "core/compliance/fixtures/openscap-datastream.xml"
    ).read_bytes()
    raw = raw.replace(
        b"xccdf_example_profile_server", preset.settings()["profile_id"].encode()
    )
    source.write_bytes(raw)
    preset = ScapPreset(9, hashlib.sha256(raw).hexdigest())
    request = _create_mock_request(
        tmp_path, action="assess", baseline_id=None
    ).model_dump()
    request["scap_preset_id"] = preset.id
    request["scan"].update(profile=preset.filename, openscap=preset.settings())

    with (
        patch("kerkov.core.workflows.compliance.scap_preset", return_value=preset),
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch(
            "kerkov.core.workflows.compliance.prepare_scap_preset",
            new=AsyncMock(return_value=source),
        ) as prepare,
    ):
        changed = {
            **request["scan"],
            "openscap": {**preset.settings(), "version": "10.*"},
        }
        with pytest.raises(ValueError, match="selected catalog profile"):
            build_run(session, {**request, "scan": changed}, "changed")
        with pytest.raises(ValueError, match="assessment only"):
            build_run(session, {**request, "action": "apply"}, "apply")
        run = build_run(session, request, "scan")
        await run.prepare()
        assert run.record["plan"]["scap_source"] == preset.source()
        assert run.record["label"] == preset.name
        snapshot = Path(run.scan["profile"])
        assert snapshot != source and snapshot.read_bytes() == raw
        await run.flush()
        source.unlink()
        retry = build_run(
            session, {**request, "assessment_of": run.record["id"]}, "retry"
        )
        await retry.prepare()
        assert Path(retry.scan["profile"]).read_bytes() == raw
        prepare.assert_awaited_once()
        await retry.flush()


@contextmanager
def _create_mock_scap_plan(
    tmp_path, session, monkeypatch, preset_id, *, automatic=False
):
    fixture = Path(__file__).parents[1] / "core/compliance/fixtures"
    preset = scap_preset(preset_id)
    source = tmp_path / preset.filename
    raw = (
        (fixture / "openscap-datastream.xml")
        .read_bytes()
        .replace(b"xccdf_example_profile_server", preset.profile_id.encode())
    )
    source.write_bytes(raw)
    preset = replace(preset, sha256=hashlib.sha256(raw).hexdigest())
    request = _create_mock_request(
        tmp_path, action="assess", baseline_id=None
    ).model_dump()
    request["scap_preset_id"] = preset.id
    request["scan"].update(profile=preset.filename, openscap=preset.settings())
    suffix = "journald_storage" if automatic else "accounts_users_own_home_directories"
    rule = "xccdf_org.ssgproject.content_rule_" + suffix
    module = "community.general.ini_file"
    module_bytes = b"# fixture module"
    module_sha256 = hashlib.sha256(module_bytes).hexdigest()
    monkeypatch.setitem(
        SCAP_MODULES, module, ScapModule("1.0.0", "a" * 40, module_sha256)
    )
    cache = Path(session.config.compliance_projects_dir) / "scap/remediation-modules"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{module_sha256}.py").write_bytes(module_bytes)
    signed_tasks = b"""
- name: Pinned SCAP fixture
  hosts: all
  vars: {}
  tasks:
    - name: Gather package facts before the rule
      ansible.builtin.package_facts:
        manager: auto
      tags: [always]
    - name: Fix the matching rule
      tags: [accounts_users_own_home_directories, low_complexity, low_disruption, no_reboot_needed]
      block:
        - name: Write approved setting
          community.general.ini_file:
            path: /fixture
            section: review
            option: enabled
            value: "true"
    - name: Leave unrelated rule alone
      ansible.builtin.file:
        path: /unrelated
        state: directory
      tags: [unrelated_rule]
    - name: Gather package facts after the rule
      ansible.builtin.package_facts:
        manager: auto
      tags: [always]
    - name: Gather service facts
      ansible.builtin.service_facts:
      tags: [always]
"""
    signed_tasks = signed_tasks.replace(
        b"accounts_users_own_home_directories", suffix.encode()
    )
    source_evidence = session.workspace_path / "artifacts/compliance/source.xml"
    source_evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence = (
        (fixture / "openscap-arf.xml")
        .read_bytes()
        .replace(
            b"xccdf_org.ssgproject.content_profile_standard", preset.profile_id.encode()
        )
    )
    evidence = evidence.replace(b"<result>pass", b"<result>fail").replace(
        b"accounts_users_own_home_directories", suffix.encode()
    )
    source_evidence.write_bytes(evidence)
    assessment = {
        "engine": "openscap",
        "evidence_status": "scanned",
        "profile_name": preset.profile_id,
        "profile_sha256": preset.sha256,
        "report_artifact": str(source_evidence),
        "report_sha256": hashlib.sha256(evidence).hexdigest(),
        "target": {"host": "192.0.2.1", "user": "root", "port": 22},
        "sudo": True,
        "control_count": 1,
        "counts": {
            "passed": 0,
            "failed": 1,
            "error": 0,
            "skipped": 0,
            "waived": 0,
            "no_tests": 0,
        },
        "has_inconclusive_results": False,
        "xccdf_counts": {"fail": 1},
    }
    with (
        patch("kerkov.core.workflows.compliance.scap_preset", return_value=preset),
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch(
            "kerkov.core.workflows.compliance.prepare_scap_preset",
            new=AsyncMock(return_value=source),
        ),
        patch(
            "kerkov.core.workflows.compliance.prepare_scap_playbook",
            new=AsyncMock(return_value=source),
        ) as prepare_playbook,
        patch(
            "kerkov.core.workflows.compliance.read_scap_playbook",
            return_value=signed_tasks,
        ),
    ):
        yield request, assessment, rule, prepare_playbook


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preset_id",
    [
        "pci-dss-rhel9-ssg-0.1.82",
        "cis-server-l1-rhel9-ssg-0.1.82",
        "cis-server-l1-rhel10-ssg-0.1.82",
        "stig-rhel9-ssg-0.1.82",
        "stig-rhel10-ssg-0.1.82",
    ],
)
@pytest.mark.parametrize("automatic", [False, True])
async def test_scap_saved_preview_binds_selected_tasks_and_verifies_after_apply(
    tmp_path, monkeypatch, preset_id, automatic
):
    session = _create_mock_session(tmp_path)
    with _create_mock_scap_plan(
        tmp_path, session, monkeypatch, preset_id, automatic=automatic
    ) as plan:
        request, assessment, rule, prepare_playbook = plan
        source_evidence = Path(assessment["report_artifact"])
        evidence = source_evidence.read_bytes()
        module = "community.general.ini_file"
        scan = build_run(session, request, "scan")
        await scan.prepare()
        scan.record.update(status="attention", before=assessment)
        scan.publish()
        await scan.flush()

        preview_request = {
            **request,
            "action": "preview",
            "scap_fixes_of": scan.record["id"],
            **(
                {"scap_selection": "automatic"}
                if automatic
                else {"scap_rule_ids": [rule]}
            ),
        }
        # A different profile from the same RHEL stream has the same SHA-256.
        scan.store.save(
            {
                **scan.record,
                "before": {
                    **assessment,
                    "profile_name": "xccdf_org.ssgproject.content_profile_other",
                },
            }
        )
        mismatched = build_run(session, preview_request, "mismatched")
        with pytest.raises(ValueError, match="host and profile"):
            await mismatched.prepare()
        await mismatched.flush()
        prepare_playbook.assert_not_awaited()
        scan.store.save(scan.record)
        preview = build_run(session, preview_request, "preview")
        await preview.prepare()
        assert prepare_playbook.await_args.args[1] == preview.scap_preset
        await preview.finish(EventInterrupt())
        assert preview.record["status"] == "previewed"
        assert preview.assessment_count == 0 and preview.record["remediation"] is None
        assert preview.record["plan"]["scap_fixes"]["selected"] == [rule]
        assert preview.record["plan"]["scap_fixes"]["automatic"] is automatic
        assert preview.record["request"]["scap_selection"] is None
        assert preview.record["request"]["scap_rule_ids"] == [rule]
        assert preview.record["plan"]["scap_fixes"]["modules"] == {
            module: {"version": "1.0.0", "sha256": SCAP_MODULES[module].sha256}
        }
        playbook = Path(preview.remediation["playbook"]).read_text()
        assert "hosts: selected_asset" in playbook
        assert (
            playbook.index("Gather package facts before the rule")
            < playbook.index("Fix the matching rule")
            < playbook.index("Gather package facts after the rule")
            < playbook.index("Gather service facts")
        )
        assert preview.record["plan"]["scap_fixes"]["task_count"] == 4
        assert "Leave unrelated rule alone" not in playbook
        session.approval_strategy.approve.assert_not_awaited()

        apply_request = {
            **preview.store.load(preview.record["id"])["request"],
            "action": "apply",
            "preview_id": preview.record["id"],
        }
        with pytest.raises(ValueError, match="Automatic selection requires"):
            build_run(
                session, {**apply_request, "scap_selection": "automatic"}, "mixed"
            )
        with pytest.raises(ValueError, match="Select individual OpenSCAP checks"):
            build_run(session, {**apply_request, "scap_rule_ids": None}, "different")
        changed_plan = {
            **preview.record["plan"],
            "scap_source": {"release": "different"},
        }
        preview.store.save({**preview.record, "plan": changed_plan})
        mismatch = build_run(session, apply_request, "changed-release")
        with pytest.raises(ValueError, match="preview does not match"):
            await mismatch.prepare()
        await mismatch.flush()
        preview.store.save(preview.record)
        apply = build_run(session, apply_request, "apply")
        await apply.prepare()
        assert apply.remediation["check"] is False

        scanner = SimpleNamespace(name="compliance_scan")
        ansible = SimpleNamespace(name="ansible")
        assert not (await apply.approve(ansible, apply.remediation)).approved
        params = {k: v for k, v in apply.scan.items() if v is not None}
        assert (await apply.approve(scanner, params)).approved
        apply.result(
            "compliance_scan",
            ToolResult(
                success=True,
                output=json.dumps(assessment),
                metadata={"status": "completed"},
            ),
        )
        assert (await apply.approve(ansible, apply.remediation)).approved
        apply.result("ansible", ToolResult(success=True, output=""))
        assert (await apply.approve(scanner, params)).approved
        verification = source_evidence.with_name("verified.xml")
        verification.write_bytes(evidence.replace(b"<result>fail", b"<result>pass"))
        apply.result(
            "compliance_scan",
            ToolResult(
                success=True,
                output=json.dumps(
                    {
                        **assessment,
                        "report_artifact": str(verification),
                        "report_sha256": hashlib.sha256(
                            verification.read_bytes()
                        ).hexdigest(),
                        "counts": {**assessment["counts"], "passed": 1, "failed": 0},
                        "xccdf_counts": {"pass": 1},
                    }
                ),
                metadata={"status": "completed"},
            ),
        )
        await apply.finish(EventInterrupt())
        assert apply.record["status"] == "verified"
        saved = apply.store.load(apply.record["id"])
        assert "Check account configuration · fail → pass" in saved["scap_verification"]
        assert saved["plan"]["scap_fixes"]["selected"] == [rule]

        tampered = build_run(session, apply_request, "tampered")
        await tampered.prepare()
        tampered_scan = {k: v for k, v in tampered.scan.items() if v is not None}
        assert (await tampered.approve(scanner, tampered_scan)).approved
        tampered.result(
            "compliance_scan",
            ToolResult(
                success=True,
                output=json.dumps(assessment),
                metadata={"status": "completed"},
            ),
        )
        local_module = (
            Path(tampered.remediation["playbook"]).parent
            / "collections/ansible_collections/community/general/plugins/modules/ini_file.py"
        )
        local_module.write_text("# changed module")
        assert not (await tampered.approve(ansible, tampered.remediation)).approved

        stale = build_run(session, apply_request, "stale")
        await stale.prepare()
        source_evidence.write_bytes(evidence.replace(b"<result>fail", b"<result>pass"))
        stale.record["before"] = {
            **assessment,
            "report_sha256": hashlib.sha256(source_evidence.read_bytes()).hexdigest(),
        }
        denied = await stale.approve(ansible, stale.remediation)
        assert not denied.approved
        assert "findings" in denied.user_message
        await stale.finish(EventInterrupt())
        assert stale.record["status"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["match", "missing", "different", "no after"])
async def test_automatic_followup_requires_the_exact_verified_rescan(
    tmp_path, monkeypatch, case
):
    session = _create_mock_session(tmp_path)
    with _create_mock_scap_plan(
        tmp_path, session, monkeypatch, "stig-rhel10-ssg-0.1.82", automatic=True
    ) as plan:
        request, assessment, rule, _ = plan
        scan = build_run(session, request, "scan")
        await scan.prepare()
        source = scan.record
        source["request"].update(
            action="apply",
            scap_fixes_of="a" * 32,
            preview_id="b" * 32,
            scap_rule_ids=["prior"],
        )
        source.update(
            status="attention",
            before=assessment,
            after=None if case == "no after" else assessment,
        )
        if case != "missing":
            source["scap_followup"] = ["other"] if case == "different" else [rule]
        scan.store.save(source)
        preview = build_run(
            session,
            {
                **request,
                "action": "preview",
                "scap_selection": "automatic",
                "scap_fixes_of": source["id"],
            },
            "preview",
        )
        if case != "match":
            with pytest.raises(ValueError, match="verified rescan"):
                await preview.prepare()
            return
        await preview.prepare()
        assert preview.record["before"]["report_sha256"] == assessment["report_sha256"]
        assert preview.record["request"]["scap_rule_ids"] == [rule]
        assert preview.record["request"]["preview_id"] is None
        assert preview.record["plan"]["scap_fixes"]["automatic"]
        session.approval_strategy.approve.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_preview_without_eligible_rules_is_review_only(
    tmp_path, monkeypatch
):
    session = _create_mock_session(tmp_path)
    with _create_mock_scap_plan(
        tmp_path, session, monkeypatch, "stig-rhel10-ssg-0.1.82"
    ) as plan:
        request, assessment, rule, _ = plan
        scan = build_run(session, request, "scan")
        await scan.prepare()
        scan.record.update(status="attention", before=assessment)
        scan.publish()
        await scan.flush()
        params = {
            **request,
            "action": "preview",
            "scap_selection": "automatic",
            "scap_fixes_of": scan.record["id"],
        }
        for invalid in (
            {"action": "assess"},
            {"scap_fixes_of": None},
            {"scap_rule_ids": [rule]},
        ):
            with pytest.raises(
                ValueError, match="Automatic selection requires|saved catalog fix plan"
            ):
                build_run(session, {**params, **invalid}, "invalid")
        preview = build_run(session, params, "preview")
        await preview.prepare()
        await preview.finish(EventInterrupt())
        saved = preview.store.load(preview.record["id"])
        assert saved["status"] == "previewed"
        assert "No automatic fixes" in saved["detail"]
        assert saved["request"]["scap_rule_ids"] is None
        assert saved["request"]["scap_selection"] is None
        assert saved["plan"]["scap_fixes"]["selected"] == []
        assert saved["plan"]["scap_fixes"]["available"][0]["id"] == rule
        assert saved["plan"]["remediation"] is None
        session.approval_strategy.approve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "preset_id,outcome",
    [
        ("pci-dss-rhel8-ssg-0.1.82", "verified"),
        ("pci-dss-rhel9-ssg-0.1.82", "denied"),
        ("pci-dss-rhel10-ssg-0.1.82", "failed_apply"),
        ("cis-server-l1-rhel9-ssg-0.1.82", "passed"),
        ("cis-server-l1-rhel10-ssg-0.1.82", "inconclusive"),
        ("stig-rhel10-ssg-0.1.82", "verified"),
    ],
)
async def test_catalog_scap_uses_only_approved_tools_in_web_session(
    tmp_path, monkeypatch, preset_id, outcome
):
    from kerkov.core.knowledge_base.models import LedgerSection
    from kerkov.tools.ansible_tool import AnsibleTool
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    monkeypatch.setenv("HOME", str(tmp_path))
    bus = WebEventBus()
    provider = _FakeProvider([])
    config = _config(tmp_path, execution_enabled=True).model_copy(
        update={"compliance_projects_dir": str(tmp_path / "cache")}
    )
    session = WebKerkovSession(bus, config=config, provider=provider)
    with patch("kerkov.web.runtime.session.start_update_check"):
        await session.initialize()
    session.engagement_workspace()
    provider.complete = AsyncMock(
        side_effect=AssertionError("Unexpected provider request")
    )
    approvals = []

    async def approve(tool, params):
        approvals.append(tool.name)
        return ToolApprovalResult(
            approved=not (outcome == "denied" and tool.name == "ansible")
        )

    async def submit(request):
        await session.handle_user_message(
            "Run selected compliance plan",
            workflow_id="scap-" + request["action"],
            workflow_request=request,
        )
        updates = [
            event["payload"]["run"]
            for event in bus.drain_nowait()
            if event["type"] == "compliance.updated"
        ]
        return WorkflowStore(session.workspace_path).load(updates[-1]["id"])

    async def scan(tool, params):
        run = session.compliance_run
        assert params.openscap.profile_id == assessment["profile_name"]
        data = dict(assessment)
        if run.request.action == "apply" and (
            run.remediation_attempted or outcome in {"passed", "inconclusive"}
        ):
            skipped = outcome == "inconclusive"
            data.update(
                counts={
                    **assessment["counts"],
                    "failed": 0,
                    "skipped": int(skipped),
                    "passed": int(not skipped),
                },
                xccdf_counts={"notchecked" if skipped else "pass": 1},
                has_inconclusive_results=skipped,
            )
        return ToolResult(
            success=True, output=json.dumps(data), metadata={"status": "completed"}
        )

    apply = AsyncMock(
        return_value=ToolResult(success=outcome != "failed_apply", output="")
    )
    try:
        asset = await session.findings_ledger.add(
            LedgerSection.ASSETS,
            {"kind": "ip", "value": "192.0.2.1"},
            engagement_id=session.engagement_store.engagement_id,
        )
        session.approval_strategy.approve = approve
        with (
            _create_mock_scap_plan(tmp_path, session, monkeypatch, preset_id) as plan,
            patch.object(ComplianceScanTool, "run", scan),
            patch.object(AnsibleTool, "run", apply),
        ):
            request, assessment, rule, _ = plan
            request["resource_id"] = asset
            assessed = await submit(request)
            assert assessed["status"] == "attention", assessed["detail"]
            fixes = {
                **request,
                "action": "preview",
                "scap_fixes_of": assessed["id"],
                "scap_rule_ids": [rule],
            }
            preview = await submit(fixes)
            assert preview["status"] == "previewed", preview["detail"]
            assert approvals == ["compliance_scan"]
            result = await submit(
                {**fixes, "action": "apply", "preview_id": preview["id"]}
            )
        assert approvals[:2] == ["compliance_scan", "compliance_scan"]
        if outcome in {"passed", "inconclusive", "denied"}:
            assert (
                result["status"]
                == {
                    "passed": "passed",
                    "inconclusive": "attention",
                    "denied": "blocked",
                }[outcome]
            )
            assert approvals[2:] == (["ansible"] if outcome == "denied" else [])
            apply.assert_not_awaited()
        else:
            assert result["status"] == (
                "failed" if outcome == "failed_apply" else "verified"
            ), result["detail"]
            assert approvals[2:] == ["ansible", "compliance_scan"]
            apply.assert_awaited_once()
            assert result["after"]["counts"]["passed"] == 1
            # This fixture reports a pass but retains the original failing artifact.
            assert "comparison unavailable" in result["scap_verification"][0]
    finally:
        await session.aclose()
        provider.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_skips_scap_apply_evidence_comparison(tmp_path, monkeypatch):
    session = _create_mock_session(tmp_path)
    preset = "cis-server-l1-rhel9-ssg-0.1.82"
    with _create_mock_scap_plan(tmp_path, session, monkeypatch, preset) as plan:
        request, assessment, rule, _ = plan
        request.update(
            action="apply",
            scap_fixes_of="a" * 32,
            preview_id="b" * 32,
            scap_rule_ids=[rule],
        )
        run = build_run(session, request, "stopping")
        run.remediation_attempted = True
        run.record.update(before=assessment, after=assessment)
        interrupt = EventInterrupt()
        interrupt.interrupt_requested.set()
        with patch(
            "kerkov.core.workflows.compliance.scap_verification_summary"
        ) as compare:
            await run.finish(interrupt)
            compare.assert_not_called()
        assert run.record["status"] == "interrupted"
        assert "scap_verification" not in run.record


@pytest.mark.asyncio
async def test_cancel_during_scap_comparison_persists_interrupted_apply(
    tmp_path, monkeypatch
):
    session = _create_mock_session(tmp_path)
    preset = "cis-server-l1-rhel9-ssg-0.1.82"
    with _create_mock_scap_plan(tmp_path, session, monkeypatch, preset) as plan:
        request, assessment, rule, _ = plan
        request.update(
            action="apply",
            scap_fixes_of="a" * 32,
            preview_id="b" * 32,
            scap_rule_ids=[rule],
        )
        run = build_run(session, request, "disconnecting")
        run.remediation_attempted = True
        run.record.update(before=assessment, after=assessment)
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def compare(*args):
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return ["Late summary"]

        with patch(
            "kerkov.core.workflows.compliance.scap_verification_summary", compare
        ):
            task = asyncio.create_task(run.finish(EventInterrupt()))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
        saved = run.store.load(run.record["id"])
        assert saved["status"] == "interrupted"
        assert saved["stage"] == "finished"
        assert saved["remediation_attempted"]
        assert "scap_verification" not in saved


@pytest.mark.asyncio
async def test_stop_cancels_pci_catalog_preparation(tmp_path):
    session = _create_mock_session(tmp_path)
    preset = ScapPreset(9, "0" * 64)
    request = _create_mock_request(
        tmp_path, action="assess", baseline_id=None
    ).model_dump()
    request["scap_preset_id"] = preset.id
    request["scan"].update(profile=preset.filename, openscap=preset.settings())
    interrupt = EventInterrupt()

    async def stop_during_download(*args):
        interrupt.interrupt_requested.set()
        await asyncio.Future()

    with (
        patch("kerkov.core.workflows.compliance.scap_preset", return_value=preset),
        patch(
            "kerkov.core.workflows.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch(
            "kerkov.core.workflows.compliance.prepare_scap_preset",
            new=stop_during_download,
        ),
    ):
        run = build_run(session, request, "scan")
        with pytest.raises(InterruptedByUser):
            await run.prepare(interrupt)
        await run.finish(interrupt)
    assert run.record["status"] == "interrupted"
    assert run.record["plan"] == {}
    session.approval_strategy.approve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "counts,expected",
    [
        ({"pass": 1, "notselected": 499}, "passed"),
        ({"pass": 1, "notapplicable": 1, "informational": 1}, "attention"),
        ({"notselected": 500}, "attention"),
        *[
            ({"pass": 1, status: 1}, "attention")
            for status in (
                "fail",
                "error",
                "unknown",
                "notchecked",
                "fixed",
                "waived",
                "notapplicable",
                "informational",
            )
        ],
    ],
)
async def test_scap_pass_is_scoped_to_evaluated_rules(tmp_path, counts, expected):
    request = _create_mock_request(tmp_path, action="assess", baseline_id=None)
    request.scan.openscap = ComplianceScanParams.model_validate(
        {
            **request.scan.model_dump(),
            "openscap": {
                "distribution": "Ubuntu",
                "version": "22.04",
                "profile_id": "xccdf_example_profile_server",
                "sha256": "0" * 64,
            },
        }
    ).openscap
    run = build_run(_create_mock_session(tmp_path), request.model_dump(), "scap")
    run.assessment_count = 1
    run.record["before"] = {"xccdf_counts": counts}
    await run.finish(EventInterrupt())
    assert run.record["status"] == expected
    if expected == "passed":
        assert "outside the selected profile are not passes" in run.record["detail"]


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prefix", "blocker", "cause"),
    [
        (
            "Docker is installed, but its daemon is not running or is unreachable.",
            "docker_daemon",
            "could not reach the Docker daemon",
        ),
        (
            "Docker is installed, but this user cannot access the daemon.",
            "docker_permission",
            "could not access",
        ),
        (
            "Install Docker and put its CLI on the controller PATH",
            "docker_cli",
            "could not run",
        ),
        ("Could not run the Docker CLI.", "docker_cli", "could not run"),
    ],
)
async def test_older_assessment_gets_a_fresh_draft_without_modifying_history(
    tmp_path, prefix: str, blocker: str, cause: str
) -> None:
    session = _create_mock_session(tmp_path)
    request = _create_mock_request(tmp_path, "assess")
    request.scan.port = 2226
    run = build_run(session, request.model_dump(), "assess")
    run.record.update(
        status="failed",
        stage="finished",
        detail=prefix + " private diagnostics",
        assessment_question="private saved text",
    )
    store = WorkflowStore(tmp_path)
    store.save(run.record)
    original = store.load(run.record["id"])
    await list_runs(session, {"context_id": "context"})
    record = session.bus.drain_nowait()[-1]["payload"]["runs"][0]
    assert record["readiness_blocker"] == blocker
    draft = record["assessment_question"]
    assert cause in draft and "192.0.2.1:2226" in draft
    assert original["id"][:12] in draft
    assert "private" not in draft and str(tmp_path) not in draft
    assert store.load(run.record["id"]) == original


@pytest.mark.asyncio
async def test_reconnect_projects_unknown_run_and_evidence_stays_confined(tmp_path):
    session = _create_mock_session(tmp_path)
    run = build_run(
        session, _create_mock_request(tmp_path, "assess").model_dump(), "assess"
    )
    run.publish()
    await run.flush()
    session.bus.drain_nowait()
    await list_runs(session, {"context_id": "context"})
    record = session.bus.drain_nowait()[-1]["payload"]["runs"][0]
    assert record["status"] == "interrupted"
    assert "reassess" in record["detail"].lower()
    outside = tmp_path.parent / "outside-evidence.json"
    outside.write_text("do not expose")
    record["before"] = {"normalized_artifact": str(outside)}
    WorkflowStore(tmp_path).save(record)
    request = {"context_id": "context", "run_id": record["id"], "phase": "before"}
    await read_evidence(session, {**request, "request_id": "x" * 129})
    assert session.bus.drain_nowait() == []
    await read_evidence(session, {**request, "request_id": "evidence-1"})
    reply = session.bus.drain_nowait()[-1]["payload"]
    assert reply["request_id"] == "evidence-1"
    assert reply["success"] is False
    assert "do not expose" not in reply["body"]
    log = tmp_path / "artifacts/ansible.log"
    log.parent.mkdir(exist_ok=True)
    log.write_text("PLAY RECAP")
    record["remediation"] = {"log_artifact": str(log)}
    WorkflowStore(tmp_path).save(record)
    await read_evidence(
        session, {**request, "phase": "remediation", "request_id": "evidence-2"}
    )
    reply = session.bus.drain_nowait()[-1]["payload"]
    assert reply["success"] is True and reply["body"] == "PLAY RECAP"
    await list_runs(session, {"context_id": "old"})
    assert session.bus.drain_nowait() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason", "blocker"),
    [
        (
            CommandResult(1, stderr="daemon unreachable: private-value"),
            "could not reach",
            "docker_daemon",
        ),
        (
            CommandResult(1, stderr="permission denied: private-value"),
            "could not access",
            "docker_permission",
        ),
        (CommandResult(None, error="private-value"), "could not run", "docker_cli"),
        (CommandResult(None, timed_out=True), "timed out", "docker_timeout"),
    ],
)
async def test_docker_failure_reaches_next_chat_without_a_summary_or_raw_logs(
    tmp_path, failure, reason, blocker
):
    from kerkov.core.knowledge_base.models import LedgerSection
    from kerkov.models.basic_models import LLMResponse
    from kerkov.web.runtime.compliance import DockerRecheck
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    provider = _FakeProvider([LLMResponse(content="Check Docker.", model="fake-model")])
    session = WebKerkovSession(
        bus, config=_config(tmp_path, execution_enabled=True), provider=provider
    )
    await session.initialize()
    try:
        session._apply_system_prompt_if_needed()
        asset_id = await session.findings_ledger.add(
            LedgerSection.ASSETS,
            {"kind": "ip", "value": "192.0.2.1"},
            engagement_id=session.engagement_store.engagement_id,
        )
        request = _create_mock_request(tmp_path, "assess", resource_id=asset_id)
        request.scan.port = 2226
        session.docker_recheck = DockerRecheck("earlier-check", available=True)
        with (
            patch(
                "kerkov.core.workflows.compliance.shutil.which",
                return_value="/bin/docker",
            ),
            patch(
                "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
                return_value=failure,
            ),
        ):
            await session.handle_user_message(
                "Run selected compliance plan",
                workflow_id="workflow",
                workflow_request=request.model_dump(),
            )
        assert provider.requests == []
        events = bus.drain_nowait()
        assert not any(e["type"] == "assistant.message" for e in events)
        runs = [
            e["payload"]["run"] for e in events if e["type"] == "compliance.updated"
        ]
        assert runs[-1]["readiness_blocker"] == blocker
        draft = runs[-1]["assessment_question"]
        assert reason in draft and "192.0.2.1:2226" in draft
        assert "private-value" not in draft and str(tmp_path) not in draft
        assert "assessment_question" not in WorkflowStore(session.workspace_path).load(
            runs[-1]["id"]
        )
        store = session.engagement_store
        note = store.load_engagement(store.engagement_id).messages[-1]
        assert note.context_only and note.role == "user"
        assert reason in note.content and "precedes target SSH" in note.content
        assert "192.0.2.1" in note.content and "2226" in note.content
        assert "Restart assessment" in note.content
        assert "private-value" not in note.content and str(tmp_path) not in note.content
        assert len(note.content) < 1200
        await session.handle_user_message("Why did it fail?")
        assert len(provider.requests) == 1
        assert not any(
            m.content.startswith("Last manual Docker check")
            for m in provider.requests[0]
        )
        assert sum(m.content == note.content for m in provider.requests[0]) == 1
        assert not session.conversation_history[-1].context_only
        await session.handle_user_message("/clear")
        assert not any(note.content == m.content for m in session.conversation_history)
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
async def test_recheck_informs_one_chat_turn_without_rewriting_history(tmp_path, ready):
    from kerkov.models.basic_models import LLMResponse
    from kerkov.web.console.consumers import ConsoleConsumer
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    provider = _FakeProvider(
        [LLMResponse(content="Understood.", model="fake-model") for _ in range(3)]
    )
    session = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=True),
        provider=provider,
    )
    await session.initialize()
    try:
        session._apply_system_prompt_if_needed()
        consumer = ConsoleConsumer()
        consumer.session = session
        consumer.bus = session.bus
        consumer._compliance_review_task = None
        consumer._pending_compliance_reviews = {}
        consumer._review_evidence = None
        request = {
            "type": "compliance.docker.check",
            "context_id": session.inventory.context_id,
            "request_id": "private-recheck",
            "run_id": "private-run",
        }
        previous = list(session.conversation_history)
        result = CommandResult(
            0 if ready else 1, stdout="private-version", stderr="private-error"
        )
        with patch(
            "kerkov.web.runtime.compliance.SubprocessCommandRunner.docker_info",
            return_value=result,
        ):
            await consumer.receive_json(request)
            await consumer._compliance_review_task
        assert not provider.requests and session.conversation_history == previous
        await session.handle_user_message("What should I do now?")
        prefix = "Last manual Docker check"
        checks = [m for m in provider.requests[0] if m.content.startswith(prefix)]
        assert len(checks) == 1
        note = checks[0]
        assert note.role == "system" and "private-" not in note.content
        assert ("Docker responded" if ready else "could not confirm") in note.content
        assert "SSH" in note.content and "approval" in note.content
        assert not any(
            m.content.startswith(prefix) for m in session.conversation_history
        )
        await session.handle_user_message("Next question")
        assert not any(m.content.startswith(prefix) for m in provider.requests[-1])
        with patch(
            "kerkov.web.runtime.compliance.SubprocessCommandRunner.docker_info",
            return_value=result,
        ):
            await consumer.receive_json(request)
            await consumer._compliance_review_task
        await session.handle_user_message("/clear")
        await session.handle_user_message("New engagement")
        assert not any(m.content.startswith(prefix) for m in provider.requests[-1])
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_structured_workflow_uses_shared_engine_tools_and_history(tmp_path):
    from kerkov.core.knowledge_base.models import LedgerSection
    from kerkov.core.run_workspace import get_current_workspace
    from kerkov.core.session.approval_mode_manager import ApprovalMode
    from kerkov.models.basic_models import LLMResponse, ToolCall
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    provider = _FakeProvider([])
    session = WebKerkovSession(
        bus, config=_config(tmp_path, execution_enabled=True), provider=provider
    )
    await session.initialize()
    assert session.mode_manager.current_mode.mode_type is ModeType.PURPLE
    session._apply_system_prompt_if_needed()
    asset_id = await session.findings_ledger.add(
        LedgerSection.ASSETS,
        {"kind": "ip", "value": "192.0.2.1"},
        engagement_id=session.engagement_store.engagement_id,
    )
    session.approval_mode_manager.set(ApprovalMode.PERMISSIVE)
    request = _create_mock_request(tmp_path).model_copy(
        update={"resource_id": asset_id}
    )
    calls = []

    async def complete(messages, **kwargs):
        run = session.compliance_run
        offered = {tool.name for tool in kwargs["tools"]}
        # `end_turn` is offered on every main turn, whatever the workflow.
        assert {"compliance_scan", "ansible", "end_turn"} <= offered
        assert "sast_scan" not in offered
        if not run.assessment_count:
            name, params = "compliance_scan", run.scan
        elif run.record["remediation"] is None:
            name, params = "ansible", run.remediation
        else:
            return LLMResponse(content="Preview completed", model="fake-model")
        return LLMResponse(
            content="",
            model="fake-model",
            tool_calls=[ToolCall(tool_name=name, parameters=params, call_id=name)],
        )

    async def scan(tool, params):
        assert get_current_workspace() == session.workspace_path
        calls.append("scan")
        return _create_mock_assessment(session.compliance_run)

    async def ansible(tool, params):
        assert params.check is True
        calls.append("preview")
        return ToolResult(
            success=True,
            output="{}",
            metadata={
                "check": True,
                "bootstrap_python": params.bootstrap_python,
                "totals": {"changed": 1},
                "changed_tasks": [
                    {"host": "selected_asset", "task": "Set permissions"}
                ],
            },
        )

    try:
        provider.complete = AsyncMock(side_effect=complete)
        with (
            patch(
                "kerkov.core.workflows.compliance.shutil.which",
                return_value="/bin/docker",
            ),
            patch(
                "kerkov.core.workflows.compliance.ansible_binary",
                return_value="/bin/ansible-playbook",
            ),
            patch(
                "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
                new=AsyncMock(return_value=CommandResult(exit_code=0)),
            ),
            patch("kerkov.tools.compliance_scan_tool.ComplianceScanTool.run", new=scan),
            patch("kerkov.tools.ansible_tool.AnsibleTool.run", new=ansible),
        ):
            await session.handle_user_message(
                "Run selected compliance plan",
                workflow_id="workflow",
                workflow_request=request.model_dump(),
            )
        record = WorkflowStore(session.workspace_path).list()[0]
        assert record["status"] == "previewed"
        assert record["remediation"]["changed_tasks"] == [
            {"host": "selected_asset", "task": "Set permissions"}
        ]
        assert calls == ["scan", "preview"]
        assert any(
            m.role == "tool" and m.context_only for m in session.conversation_history
        )
        events = bus.drain_nowait()
        assert any(e["type"] == "compliance.updated" for e in events)
        assert not any(e["type"] == "assistant.message" for e in events)
        assert not any(
            event["type"] == "compliance.event"
            and event["payload"]["event_type"] == "log.warning"
            and "/mode blue" in event["payload"]["payload"].get("message", "")
            for event in events
        )
    finally:
        await session.aclose()


def test_local_profile_metadata_does_not_select_community_execution(tmp_path):
    session = _create_mock_session(tmp_path)
    request = _create_mock_request(tmp_path, "assess", baseline_id=None)
    run = build_run(session, request.model_dump(), "local")
    assert not is_community_plan(run)
    run.record["plan"]["profile_bundle"] = {
        "source": {
            "url": "https://github.com/dev-sec/linux-baseline",
            "verification": "unverified",
        }
    }
    assert not is_community_plan(run)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        "verified",
        "failed_apply",
        "failed_verification",
        "failed_apply_and_verification",
        "timeout_and_failed_verification",
        "malformed_verification",
        "malformed_counts",
        "denied_apply",
        "denied_verification",
        "passed",
        "stop",
        "bad_scan",
        "missing_snapshot",
    ],
)
async def test_community_role_previews_applies_and_verifies_in_web_session(
    tmp_path, monkeypatch, outcome
):
    from kerkov.core.compliance import role_collections
    from kerkov.core.knowledge_base.models import LedgerSection
    from kerkov.core.run_workspace import get_current_workspace
    from kerkov.core.session.approval_mode_manager import ApprovalMode
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.core.compliance.community_fixes_test import _create_mock_role_archive
    from tests.core.compliance.role_collections_test import _MODULE, _PIN
    from tests.core.workflows.community_remediation_test import (
        _create_mock_profile,
        _create_mock_result,
    )
    from tests.tools.ansible_tool_test import _FakeExecutor, _recap
    from tests.web.web_runtime_test import _config, _FakeProvider

    monkeypatch.setenv("HOME", str(tmp_path))
    cache = tmp_path / "cache"
    profile = await asyncio.to_thread(_create_mock_profile, cache)
    config = _config(tmp_path, execution_enabled=True).model_copy(
        update={"compliance_projects_dir": str(cache)}
    )
    bus = WebEventBus()
    provider = _FakeProvider([])
    session = WebKerkovSession(bus, config=config, provider=provider)
    with patch("kerkov.web.runtime.session.start_update_check"):
        await session.initialize()
    session._apply_system_prompt_if_needed()
    session.approval_mode_manager.set(ApprovalMode.PERMISSIVE)
    download = AsyncMock(return_value=_create_mock_role_archive(_MODULE))
    executor = _FakeExecutor(
        summary={
            "complete": True,
            "hosts": {"selected_asset": _recap()},
            "failed_tasks": [],
        }
    )
    scans = []
    approvals = []
    interrupt = EventInterrupt()
    original_approval = session.approval_strategy.approve

    async def approve(tool, params):
        run = session.compliance_run
        approvals.append(tool.name)
        if run.request.action == "apply":
            if outcome == "denied_apply" and tool.name == "ansible":
                return ToolApprovalResult(approved=False)
            if outcome == "denied_verification" and run.remediation_attempted:
                return ToolApprovalResult(approved=False)
            if outcome == "stop" and tool.name == "ansible":
                interrupt.interrupt_requested.set()
                await asyncio.sleep(0)
        return await original_approval(tool, params)

    async def scan(tool, params):
        assert get_current_workspace() == session.workspace_path
        run = session.compliance_run
        scans.append((run.request.action, run.remediation_attempted))
        if run.request.action == "preview" and outcome == "bad_scan":
            return ToolResult(
                success=True, output="{}", metadata={"status": "completed"}
            )
        if run.remediation_attempted and outcome in {
            "failed_verification",
            "failed_apply_and_verification",
            "timeout_and_failed_verification",
        }:
            return ToolResult(
                success=False,
                output="{}",
                error="SSH connection timed out.",
                metadata={"failure_code": "ssh_unreachable"},
            )
        if run.remediation_attempted and outcome == "malformed_verification":
            return ToolResult(
                success=True, output="[]", metadata={"status": "completed"}
            )
        passed = run.remediation_attempted or (
            outcome == "passed" and run.request.action == "preview"
        )
        result = _create_mock_result(
            run,
            params.model_dump(),
            "passed" if passed else "failed",
        )
        if outcome == "missing_snapshot" and run.request.action == "apply":
            data = json.loads(result.output)
            del data["artifact_directory"]
            result.output = json.dumps(data)
        if outcome == "malformed_counts" and run.remediation_attempted:
            data = json.loads(result.output)
            data["counts"] = []
            result.output = json.dumps(data)
        return result

    async def submit(request):
        await session.handle_user_message(
            "Run selected compliance plan",
            interrupt=interrupt,
            workflow_id="community-" + request["action"],
            workflow_request=request,
        )
        updates = [
            event["payload"]["run"]
            for event in bus.drain_nowait()
            if event["type"] == "compliance.updated"
        ]
        saved = WorkflowStore(session.workspace_path).load(updates[-1]["id"])
        assert saved["status"] == updates[-1]["status"]
        return saved

    try:
        asset_id = await session.findings_ledger.add(
            LedgerSection.ASSETS,
            {"kind": "ip", "value": "192.0.2.1"},
            engagement_id=session.engagement_store.engagement_id,
        )
        request = _create_mock_request(
            tmp_path, "assess", baseline_id=None, resource_id=asset_id
        )
        request.scan.profile = str(profile)
        provider.complete = AsyncMock(
            side_effect=AssertionError("Unexpected provider request")
        )
        session.approval_strategy.approve = approve
        with (
            patch.dict(role_collections._COLLECTIONS, {"os_hardening": (_PIN,)}),
            patch.object(
                role_collections.GitHubRepositories, "download_commit", download
            ),
            patch(
                "kerkov.core.workflows.compliance.shutil.which",
                return_value="/bin/docker",
            ),
            patch(
                "kerkov.core.workflows.compliance.ansible_binary",
                return_value="/bin/ansible-playbook",
            ),
            patch(
                "kerkov.core.workflows.compliance.SubprocessCommandRunner.run",
                new=AsyncMock(return_value=CommandResult(exit_code=0)),
            ),
            patch.object(ComplianceScanTool, "run", scan),
            patch(
                "kerkov.tools.ansible_tool.ansible_binary",
                return_value="/bin/ansible-playbook",
            ),
            patch("kerkov.tools.ansible_tool.AnsibleExecutor.run", executor.run),
        ):
            assessment = await submit(request.model_dump())
            assert assessment["status"] == "attention", assessment["detail"]
            note = session.conversation_history[-1]
            assert note.context_only and assessment["id"][:12] in note.content
            assert (
                '"control_outcomes"' in note.content and '"failed": 1' in note.content
            )
            assert str(profile) not in note.content
            role = {
                **request.model_dump(),
                "action": "preview",
                "community_fixes_of": assessment["id"],
                "community_fix_id": "os_hardening",
            }
            preview = await submit(role)
            if outcome in {"passed", "bad_scan"}:
                assert preview["status"] == (
                    "passed" if outcome == "passed" else "failed"
                )
                assert not executor.calls and not preview["remediation"]
                assert approvals == ["compliance_scan", "compliance_scan"]
                return
            assert preview["status"] == "previewed", preview["detail"]
            if outcome in {"failed_apply", "failed_apply_and_verification"}:
                executor.result = CommandResult(2)
                executor.summary["hosts"]["selected_asset"] = _recap(failures=1)
            if outcome == "timeout_and_failed_verification":
                executor.result = CommandResult(-9, timed_out=True)
            applied = await submit(
                {**role, "action": "apply", "preview_id": preview["id"]}
            )
        if outcome == "missing_snapshot":
            assert applied["status"] == "failed"
            assert "verification snapshot" in applied["detail"]
            assert len(approvals) == 4 and len(executor.calls) == 1
            return
        assert approvals[:5] == [
            "compliance_scan",
            "compliance_scan",
            "ansible",
            "compliance_scan",
            "ansible",
        ]
        if outcome in {"denied_apply", "stop"}:
            assert applied["status"] == (
                "interrupted" if outcome == "stop" else "blocked"
            )
            assert len(approvals) == 5 and len(executor.calls) == 1
            assert not applied["after"] and not applied["remediation"]
            return
        assert approvals[5:] == ["compliance_scan"]
        note = session.conversation_history[-1]
        assert note.context_only and "ansible.log" not in note.content
        facts = json.loads(note.content.split("\n", 1)[1])
        assert facts["remediation_attempted"]
        if applied["remediation"]["success"]:
            assert "remediation_failed" not in facts
        else:
            assert facts["remediation_failed"] is True
        if outcome == "denied_verification":
            assert applied["status"] == "blocked" and not applied["after"]
            assert len(executor.calls) == 2 and len(scans) == 3
            return
        if outcome in {
            "failed_verification",
            "failed_apply_and_verification",
            "timeout_and_failed_verification",
            "malformed_verification",
            "malformed_counts",
        }:
            assert applied["status"] == "failed" and not applied["after"]
            assert applied["remediation_attempted"]
            assert "Follow-up verification failed" in applied["detail"]
            if outcome == "failed_apply_and_verification":
                assert "failed task" in applied["detail"]
                assert "saved log. Follow-up" in applied["detail"]
                assert not applied["remediation"]["success"]
            elif outcome == "timeout_and_failed_verification":
                assert "timed out" in applied["detail"]
                assert "ansible.log. Follow-up" in applied["detail"]
                assert not applied["remediation"]["success"]
            else:
                assert applied["remediation"]["success"]
                assert "failed task" not in applied["detail"]
            if outcome in {"malformed_verification", "malformed_counts"}:
                assert "could not be verified" in applied["detail"]
            else:
                assert "SSH connection timed out." in applied["detail"]
                assert applied["scan_failure"] == "ssh_unreachable"
                assert "could not reach the SSH endpoint" in facts["scan_failure"]
            assert len(executor.calls) == 2 and len(scans) == 4
            return
        if outcome == "failed_apply":
            assert (
                applied["status"] == "failed" and not applied["remediation"]["success"]
            )
            assert "failed task" in applied["detail"]
        else:
            assert applied["status"] == "verified", applied["detail"]
        assert applied["after"]["counts"]["passed"] == 1
        assert scans == [
            ("assess", False),
            ("preview", False),
            ("apply", False),
            ("apply", True),
        ]
        assert ["--check" in args for args, _, _ in executor.calls] == [True, False]
        assert applied["plan"]["community_fix"]["id"] == "os_hardening"
        assert (
            applied["plan"]["community_collections"]
            == preview["plan"]["community_collections"]
        )
        download.assert_awaited_once()
    finally:
        await session.aclose()
        provider.complete.assert_not_awaited()


@pytest.mark.asyncio
async def test_context_overflow_fails_the_workflow_with_its_guidance(tmp_path):
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    provider = _FakeProvider([])
    provider.complete = AsyncMock(side_effect=ContextOverflowError("Raise the window"))
    session = WebKerkovSession(
        bus, config=_config(tmp_path, execution_enabled=True), provider=provider
    )
    await session.initialize()
    session._apply_system_prompt_if_needed()
    try:
        with patch.object(ComplianceRun, "prepare", new=AsyncMock()):
            await session.handle_user_message(
                "Run selected compliance plan",
                workflow_id="workflow",
                workflow_request=_create_mock_request(tmp_path).model_dump(),
            )
        record = WorkflowStore(session.workspace_path).list()[0]
        assert (record["status"], record["detail"]) == ("failed", "Raise the window")
        assert any(
            event["type"] == "compliance.event"
            and event["payload"]["event_type"] == "provider.error"
            for event in bus.drain_nowait()
        )
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "execution_disabled",
        "unknown_baseline",
        "invalid_request",
        "storage",
        "no_engagement",
    ],
)
async def test_workflow_readiness_errors_are_specific_and_cleanup_is_safe(
    tmp_path, failure
):
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    session = WebKerkovSession(
        bus, config=_config(tmp_path), provider=_FakeProvider([])
    )
    await session.initialize()
    session._apply_system_prompt_if_needed()
    if failure == "no_engagement":
        session.workspace_path = None
    request = _create_mock_request(tmp_path).model_dump()
    if failure == "unknown_baseline":
        request["baseline_id"] = "missing"
    elif failure == "invalid_request":
        request["resource_id"] = "sentinel-secret"
    with (
        patch(
            "kerkov.core.workflows.compliance.WorkflowStore.save",
            side_effect=OSError("disk full"),
        )
        if failure == "storage"
        else nullcontext()
    ):
        try:
            await session.handle_user_message(
                "Run selected compliance plan",
                workflow_id="workflow",
                workflow_request=request,
            )
            events = bus.drain_nowait()
            errors = [
                e["payload"]["payload"]["detail"]
                for e in events
                if e["type"] == "compliance.event"
                and e["payload"]["event_type"] == "error"
            ]
            assert errors
            expected = {
                "unknown_baseline": "Unknown compliance baseline",
                "invalid_request": "Invalid compliance settings",
                "execution_disabled": "EXECUTION_ENABLED",
                "storage": "EXECUTION_ENABLED",
                "no_engagement": "Open an engagement",
            }[failure]
            assert expected in errors[0]
            assert "sentinel-secret" not in errors[0]
            assert session.compliance_run is None
        finally:
            await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "approve"])
async def test_community_import_uses_workflow_approval(tmp_path, decision):
    from kerkov.core.session.approval_mode_manager import ApprovalMode
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path, execution_enabled=True),
        provider=_FakeProvider([]),
    )
    await session.initialize()
    session.approval_mode_manager.set(ApprovalMode.STRICT)
    bus.drain_nowait()
    fix_id = "fixture"
    try:
        with (
            patch(
                "kerkov.core.compliance.community_fixes.CommunityFixStore.import_fix",
                new=AsyncMock(return_value=[fix_id]),
            ) as import_fix,
            patch(
                "kerkov.core.compliance.community_fixes.CommunityFixStore.review",
                return_value={"id": fix_id},
            ),
        ):
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(
                    session.handle_project_preparation(
                        {"fix_id": fix_id}, "import-1", EventInterrupt()
                    )
                )
                async with asyncio.timeout(2):
                    while (event := await bus.next_event())[
                        "type"
                    ] != "approval.request":
                        pass
                assert event["payload"]["params"]["fix_id"] == fix_id
                assert event["payload"]["allow_rule_choices"] == []
                assert session.resolve_approval(
                    event["payload"]["approval_id"], decision
                )
            reply = next(
                event["payload"]
                for event in bus.drain_nowait()
                if event["type"] == "compliance.fix.import"
            )
            assert reply["request_id"] == "import-1"
            if decision == "approve":
                import_fix.assert_awaited_once_with(fix_id)
                assert reply["fix"] == {"id": fix_id}
            else:
                import_fix.assert_not_awaited()
                assert "denied" in reply["detail"].lower()
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_busy_session_replies_to_community_import(tmp_path):
    from kerkov.web.runtime.session import WebKerkovSession
    from tests.web.web_runtime_test import _config, _FakeProvider

    bus = WebEventBus()
    session = WebKerkovSession(
        bus,
        config=_config(tmp_path, execution_enabled=True),
        provider=_FakeProvider([]),
    )
    await session.initialize()
    try:
        async with session._lock:
            await session.handle_project_preparation(
                {"fix_id": "fixture"}, "import-busy", EventInterrupt()
            )
        reply = next(
            event["payload"]
            for event in bus.drain_nowait()
            if event["type"] == "compliance.fix.import"
        )
        assert reply["request_id"] == "import-busy"
        assert reply["context_id"] == session.inventory.context_id
        assert "already working" in reply["detail"]
    finally:
        await session.aclose()
