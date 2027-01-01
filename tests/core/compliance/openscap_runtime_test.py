"""OpenSCAP execution policy and final controller provenance survive failures."""

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from lxml import etree

from kerkov.core.compliance.openscap_runtime import (
    _collect,
    _watch_for_stalls,
    active_scap_preset,
    scan_openscap,
)
from kerkov.core.compliance.review import build_report, export_report, review_control
from kerkov.core.compliance.scap_catalog import pinned_presets, scap_preset
from kerkov.core.compliance.workflows import WorkflowRequest, new_record
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.compliance_scan_tool import ComplianceScanParams

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="OpenSCAP controller requires POSIX"
)


def _create_mock_params():
    return ComplianceScanParams.model_validate(
        {
            "host": "192.0.2.1",
            "user": "audit",
            "profile": "datastream.xml",
            "private_key_file": "key",
            "known_hosts_file": "known_hosts",
            "openscap": {
                "distribution": "Ubuntu",
                "version": "22.04",
                "profile_id": "xccdf_example_profile_server",
                "sha256": "0" * 64,
            },
        }
    )


def test_only_pinned_debian_and_ubuntu_scans_with_time_to_retry_are_watched():
    params = _create_mock_params()
    for preset in pinned_presets():
        settings = params.openscap.model_copy(update=preset.settings())
        assert _watch_for_stalls(settings, 600) is (
            preset.os_id in {"debian", "ubuntu"}
        )
        assert not _watch_for_stalls(settings, 179)
        for field, value in (
            ("distribution", "Other"),
            ("version", "1.2"),
            ("profile_id", "xccdf_example_profile_custom"),
            ("sha256", "0" * 64),
        ):
            assert not _watch_for_stalls(
                settings.model_copy(update={field: value}), 600
            )


def test_resolved_retry_eligibility_is_scoped_to_the_current_workflow():
    preset = scap_preset("cis-level2-server-debian12-ssg-latest")
    first, second = (replace(preset, sha256=c * 64) for c in "ab")

    async def observe(current, other):
        settings = _create_mock_params().openscap
        own = settings.model_copy(update=current.settings())
        theirs = settings.model_copy(update=other.settings())
        assert not _watch_for_stalls(own, 600)
        token = active_scap_preset.set(current)
        try:
            await asyncio.sleep(0)
            assert _watch_for_stalls(own, 600)
            assert not _watch_for_stalls(own, 179)
            assert not _watch_for_stalls(theirs, 600)
        finally:
            active_scap_preset.reset(token)
        assert not _watch_for_stalls(own, 600)

    async def run():
        await asyncio.gather(observe(first, second), observe(second, first))

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["fail", "pass", "notselected", "notapplicable"])
def test_automatic_hint_uses_full_catalog_failures_before_truncation(tmp_path, outcome):
    preset = next(p for p in pinned_presets() if p.os_id == "rhel" and p.major == 10)
    params = _create_mock_params()
    settings = params.openscap.model_copy(update=preset.settings())
    params = params.model_copy(update={"openscap": settings, "max_controls": 1})
    manifest = {
        "inventory_alias": "selected_asset",
        "inventory_address": params.host,
        "distribution": "RedHat",
        "distribution_version": "10.3",
        "content_sha256": preset.sha256,
        "profile_id": preset.profile_id,
        "scanner_exit_code": 2,
    }
    controls = [
        {"control_id": "manual", "xccdf_result": "fail"},
        {
            "control_id": "xccdf_org.ssgproject.content_rule_package_aide_installed",
            "xccdf_result": outcome,
        },
    ]
    module = "kerkov.core.compliance.openscap_runtime"
    with (
        patch(f"{module}.read_document", return_value=manifest),
        patch(f"{module}.import_report", return_value={}),
        patch(
            f"{module}.assessment_controls", return_value=({"controls": controls}, {})
        ),
    ):
        report = _collect(tmp_path, params, settings, tmp_path)
    assert report["has_automatic_candidates"] is (outcome == "fail")


def test_disabled_runtime_never_prepares_or_executes(tmp_path):
    params = _create_mock_params()
    with patch("kerkov.core.compliance.openscap_runtime._prepare") as prepare:
        result = asyncio.run(
            scan_openscap(tmp_path, params, params.openscap, execution_enabled=False)
        )
    assert not result.success
    prepare.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "observed_version,accepted", [("9.6", True), ("90.1", False), ("9", False)]
)
def test_collection_uses_arf_benchmark_metadata_for_control_reviews_and_exports(
    tmp_path, observed_version, accepted
):
    raw = (Path(__file__).parent / "fixtures/openscap-arf.xml").read_bytes()
    root = etree.fromstring(raw)
    result = next(root.iter("{http://checklists.nist.gov/xccdf/1.2}TestResult"))
    profile = result.find("{http://checklists.nist.gov/xccdf/1.2}profile").get("idref")
    params = _create_mock_params()
    settings = params.openscap.model_copy(
        update={"profile_id": profile, "distribution": "RedHat", "version": "9.*"}
    )
    params = params.model_copy(update={"openscap": settings})
    artifacts = tmp_path / "artifacts/ansible/run"
    evidence = artifacts / "openscap/selected_asset"
    evidence.mkdir(parents=True)
    (evidence / "results.xml").write_bytes(etree.tostring(result))
    (evidence / "results-arf.xml").write_bytes(raw)
    (evidence / "manifest.json").write_text(
        json.dumps(
            {
                "inventory_alias": "selected_asset",
                "inventory_address": params.host,
                "distribution": settings.distribution,
                "distribution_version": observed_version,
                "content_sha256": settings.sha256,
                "profile_id": profile,
                "scanner_exit_code": 0,
                "scanner_version": "OpenSCAP 1.2.17",
            }
        )
    )

    if not accepted:
        with pytest.raises(ValueError, match="does not match the approved assessment"):
            _collect(tmp_path, params, settings, artifacts)
        return

    with patch("kerkov.core.compliance.openscap.MAX_REPORT_BYTES", len(raw) - 1):
        summary = _collect(tmp_path, params, settings, artifacts)

    assert summary["platform"] == {"distribution": "RedHat", "version": "9.6"}
    assert summary["format"] == "arf"
    assert summary["benchmark_version"] == "0.1.82"
    assert summary["controls"][0]["title"] == "Check account configuration"
    assert Path(summary["report_artifact"]).read_bytes() == raw
    request = WorkflowRequest.model_validate(
        {"action": "assess", "resource_id": 1, "scan": params.model_dump()}
    )
    record = new_record(request, "OpenSCAP assessment")
    record.update(status="passed", before={"engine": "openscap", **summary})
    report = build_report(tmp_path, record)
    control = report["controls"][0]
    assert control["title"] == "Check account configuration"
    review = review_control(tmp_path, record, profile, control["control_id"])
    assert review["before"]["test_count"] == 1
    for format_name in ("html", "json"):
        assert (
            "Check account configuration"
            in export_report(tmp_path, record, format_name)["body"]
        )


@pytest.mark.parametrize(
    "failure",
    [ValueError("bad input"), KeyError("internal bug"), asyncio.CancelledError()],
)
def test_preparation_failures_and_cancellation_write_final_manifest(tmp_path, failure):
    params = _create_mock_params()
    with patch("kerkov.core.compliance.openscap_runtime._prepare", side_effect=failure):
        if isinstance(failure, ValueError):
            result = asyncio.run(
                scan_openscap(tmp_path, params, params.openscap, execution_enabled=True)
            )
            assert not result.success
        else:
            with pytest.raises(type(failure)):
                asyncio.run(
                    scan_openscap(
                        tmp_path, params, params.openscap, execution_enabled=True
                    )
                )
    (manifest,) = tmp_path.glob("artifacts/compliance/openscap-*/manifest.json")
    saved = json.loads(manifest.read_text())
    assert saved["status"] == (
        "cancelled"
        if isinstance(failure, asyncio.CancelledError)
        else "internal_error" if isinstance(failure, KeyError) else "failed"
    )
    assert saved["profile_sha256"] == "0" * 64


def test_cancelled_ansible_execution_keeps_controller_manifest(tmp_path):
    params = _create_mock_params()
    with (
        patch("kerkov.core.compliance.openscap_runtime._prepare", return_value={}),
        patch(
            "kerkov.tools.ansible_tool.AnsibleTool.execute",
            new=AsyncMock(side_effect=asyncio.CancelledError()),
        ),
    ):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                scan_openscap(tmp_path, params, params.openscap, execution_enabled=True)
            )
    (manifest,) = tmp_path.glob("artifacts/compliance/openscap-*/manifest.json")
    assert json.loads(manifest.read_text())["status"] == "cancelled"


@pytest.mark.parametrize("success", [True, False])
def test_execution_result_has_a_final_controller_manifest(tmp_path, success):
    params = _create_mock_params()
    ansible_result = ToolResult(
        success=success,
        output="{}",
        error=None if success else "Ansible execution timed out",
        metadata={"artifact_directory": str(tmp_path / "ansible")},
    )
    with (
        patch("kerkov.core.compliance.openscap_runtime._prepare", return_value={}),
        patch(
            "kerkov.tools.ansible_tool.AnsibleTool.execute",
            new=AsyncMock(return_value=ansible_result),
        ),
        patch(
            "kerkov.core.compliance.openscap_runtime._collect",
            return_value={"controls": [], "notice": "fixture"},
        ),
    ):
        result = asyncio.run(
            scan_openscap(tmp_path, params, params.openscap, execution_enabled=True)
        )
    saved = json.loads(Path(result.metadata["run_manifest_artifact"]).read_text())
    assert saved["status"] == ("completed" if success else "failed")
    assert saved["run_finished_at"] >= saved["run_started_at"]
    assert saved["platform"] == {"distribution": "Ubuntu", "version": "22.04"}
    if not success:
        assert saved["error"] == "Ansible execution timed out"
