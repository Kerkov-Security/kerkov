"""Saved Cinc assessment to approved community role in the CLI and TUI."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.compliance.community_fixes import CommunityFixStore
from kerkov.core.workflows.compliance import ComplianceRun
from tests.cli.workflows.compliance_test import _assess, _create_mock_cli, _handle
from tests.core.workflows import community_remediation_test as roles
from tests.core.workflows import compliance_run_test as runs

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)


@pytest.fixture
def assessment(tmp_path):
    front = runs._create_mock_front_end(tmp_path)
    profile = roles._create_mock_profile(tmp_path / "cache", "rhel9-stig")
    request = runs._create_mock_request(tmp_path, "assess", baseline_id=None)
    request.scan.profile = str(profile)
    request.scan.user = "operator"
    source = ComplianceRun(front.context, request)

    async def save():
        await runs._prepare(source)
        await roles._assess(source)
        await source.finish(EventInterrupt())

    asyncio.run(save())
    cli = _create_mock_cli()
    cli.config = front.config
    return cli, source


def test_fix_picker_keeps_the_separate_whole_role_decision(assessment, tmp_path):
    cli, source = assessment
    cli.input_manager.choose.side_effect = [source.record["id"], "cancel"]
    start = _assess(cli, "/workflow compliance fix", tmp_path)
    start.assert_not_awaited()
    assert cli.input_manager.choose.await_count == 2
    scope = cli.input_manager.choose.await_args
    assert "whole role" in scope.args[0]
    assert scope.args[1][0][0] == "cancel"
    assert "interrupt access" in cli.console.export_text()


def test_stig_preview_uses_the_matching_imported_role_and_original_access(
    assessment, tmp_path
):
    cli, source = assessment
    run_id = source.record["id"]
    command = f"/workflow compliance preview {run_id}"
    with patch.object(CommunityFixStore, "import_fix") as importing:
        text = _handle(cli, f"show {run_id}", tmp_path)
        assert (
            "/workflow compliance preview 192.0.2.1:22" in text
            and "/workflow compliance apply" not in text
        )
        assert "Whole role" in text and "Ansible-Lockdown" in text
        assert "interrupt access" in text and "firewall zone" in text
        assert "user namespaces" in text and "irqbalance" in text
        request = _assess(cli, command, tmp_path).await_args.args[2]
        importing.assert_not_called()
    assert request.action == "preview"
    assert request.community_fix_id == "rhel9-stig"
    assert request.community_fixes_of == run_id
    assert request.resource_id == source.request.resource_id
    assert request.scan == source.request.scan
    assert request.remediation is None
    cli.input_manager.choose.assert_not_awaited()
    preview = ComplianceRun(source.context, request)

    async def review():
        await runs._prepare(preview)
        assert preview.remediation["check"] is True
        assert not (await preview.approve(roles._ANSIBLE, preview.remediation)).approved
        await roles._assess(preview)
        await roles._remediate(preview)
        await preview.finish(EventInterrupt())

    with (
        patch(
            "kerkov.core.workflows.compliance.prepare_role_collections",
            new=AsyncMock(return_value={}),
        ),
        patch("kerkov.core.workflows.compliance.verify_role_collections"),
    ):
        asyncio.run(review())
    preview_id = preview.record["id"]
    text = _handle(cli, f"show {preview_id}", tmp_path)
    assert "/workflow compliance apply 192.0.2.1:22" in text
    assert "apply the whole role and verify" in text
    apply = _assess(
        cli, f"/workflow compliance apply {preview_id}", tmp_path
    ).await_args.args[2]
    assert preview_id not in text
    assert apply.preview_id == preview_id and apply.signature() == request.signature()
    for changed in (
        patch.dict(preview.record["plan"]["community_fix"], revision="c" * 40),
        patch.dict(preview.record["remediation"], playbook_sha256="a" * 64),
        patch.dict(preview.record["remediation"], check=False),
    ):
        with changed:
            preview.store.save(preview.record)
            assert "/workflow compliance apply" not in _handle(
                cli, f"show {preview_id}", tmp_path
            )


@pytest.mark.parametrize(
    "reason",
    ["missing", "changed", "unverified", "mismatch", "sudo", "no_failures", "target"],
)
def test_unavailable_role_falls_back_to_manual_review(assessment, tmp_path, reason):
    cli, source = assessment
    record = source.record
    origin = record["plan"]["profile_bundle"]["source"]
    if reason == "missing":
        cli.config.compliance_projects_dir = str(tmp_path / "empty")
    elif reason == "changed":
        role = CommunityFixStore(tmp_path / "cache").resolve_role(
            "rhel9-stig", origin["url"]
        )
        Path(role["playbook"]).write_text("changed")
    elif reason == "unverified":
        origin["verification"] = "unverified"
    elif reason == "mismatch":
        origin["url"] = "https://github.com/example/other"
    elif reason == "sudo":
        source.request.scan.sudo = False
        record.update(
            request=source.request.model_dump(), signature=source.request.signature()
        )
        record["before"]["sudo"] = False
    elif reason == "no_failures":
        record["before"]["counts"]["failed"] = 0
    elif reason == "target":
        record["before"]["target"]["port"] = 2222
    source.store.save(record)
    with patch.object(CommunityFixStore, "import_fix") as importing:
        text = _handle(cli, f"show {record['id']}", tmp_path)
        assert "/workflow compliance preview" not in text
        assert "Review failed checks manually" in text
        with pytest.raises(ValueError, match="manually"):
            _handle(cli, f"preview {record['id']}", tmp_path)
        importing.assert_not_called()
    cli.run_workflow_turn.assert_not_awaited()
