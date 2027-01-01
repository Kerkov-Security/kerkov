"""Profile acquisition remains execution-gated and cannot save executable grants."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kerkov.core.compliance.scap_catalog import scap_catalog
from kerkov.core.config_manager import ConfigManager
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.tool_output import normalize_tool_output
from kerkov.tools.compliance_profile_tool import ComplianceProfileTool


def _create_mock_projects():
    return SimpleNamespace(
        list=Mock(return_value=[]),
        remote=SimpleNamespace(validate=AsyncMock(return_value={"name": "upstream"})),
        prepare=AsyncMock(
            return_value={"name": "upstream", "profile": "/cache/project"}
        ),
    )


def test_url_errors_precede_network_and_preparation(tmp_path):
    projects = _create_mock_projects()
    tool = ComplianceProfileTool(
        config=ConfigManager(compliance_projects_dir=str(tmp_path)), projects=projects
    )
    result = asyncio.run(
        tool.execute({"action": "validate", "url": "https://127.0.0.1/private"})
    )
    assert not result.success
    projects.remote.validate.assert_not_called()
    projects.prepare.assert_not_called()
    assert not tool.approval_scope({"action": "prepare"}).saveable


def test_preparation_requires_execution_enabled_and_active_workspace(tmp_path):
    projects = _create_mock_projects()
    tool = ComplianceProfileTool(
        config=ConfigManager(
            execution_enabled=False, compliance_projects_dir=str(tmp_path)
        ),
        projects=projects,
    )
    result = asyncio.run(
        tool.execute({"action": "prepare", "url": "https://github.com/example/project"})
    )
    assert not result.success and "EXECUTION_ENABLED" in result.error
    projects.prepare.assert_not_called()


@pytest.mark.skipif(
    os.name == "nt", reason="Profile preparation controller requires POSIX"
)
def test_shared_tool_can_prepare_and_refresh_selected_project(tmp_path):
    projects = _create_mock_projects()
    tool = ComplianceProfileTool(
        config=ConfigManager(
            execution_enabled=True, compliance_projects_dir=str(tmp_path)
        ),
        projects=projects,
    )
    token = set_current_workspace(tmp_path)
    try:
        result = asyncio.run(
            tool.execute(
                {
                    "action": "prepare",
                    "url": "https://github.com/example/project",
                    "refresh": True,
                    "expected_commit": "a" * 40,
                }
            )
        )
        assert result.success
        assert projects.prepare.call_args.kwargs["refresh"] is True
        assert projects.prepare.call_args.kwargs["expected_commit"] == "a" * 40
        assert result.metadata["profile"] == "/cache/project"
    finally:
        reset_current_workspace(token)


def test_listing_exposes_pinned_fix_ids_without_fetching(tmp_path):
    projects = _create_mock_projects()
    tool = ComplianceProfileTool(
        config=ConfigManager(
            execution_enabled=False, compliance_projects_dir=str(tmp_path)
        ),
        projects=projects,
    )
    result = asyncio.run(tool.execute({"action": "list"}))
    assert result.success
    ids = {item["id"] for item in result.metadata["community_fix_catalog"]}
    assert {"os_hardening", "pci-dss-rhel9"} <= ids
    projects.remote.validate.assert_not_called()
    projects.prepare.assert_not_called()
    assert not tool.approval_scope({"action": "import_fix"}).saveable


@pytest.mark.parametrize("action", ["benchmarks", "list"])
def test_profile_preview_includes_all_workflow_choices_without_preparation(
    tmp_path, action
):
    projects = _create_mock_projects()
    tool = ComplianceProfileTool(
        config=ConfigManager(
            execution_enabled=False, compliance_projects_dir=str(tmp_path)
        ),
        projects=projects,
    )
    result = asyncio.run(tool.execute({"action": action}))
    assert result.success
    scope = tool.approval_scope({"action": action, "timeout_seconds": 120})
    assert scope.saveable and scope.broad_params == {"action": action}
    assert "timeout_seconds" in scope.volatile_params
    listing = json.loads(result.output)
    assert listing == result.metadata
    choices = listing["openscap"]
    preview, _ = normalize_tool_output(result.output)
    if action == "list":
        assert json.dumps({"openscap": choices}, separators=(",", ":"))[:-1] in preview
    else:
        assert (
            json.dumps({"openscap": choices}, indent=2).removesuffix("\n}") in preview
        )
    assert "including partial mappings" in choices["workflow"]
    assert "Scan host" in choices["web"]
    assert "Automatic fixes" in choices["web"]
    assert "/assess " in choices["cli_tui"]
    assert "/assess fix" in choices["cli_tui"]
    platforms = choices["automatic_fixes"]
    assert "RHEL 9" in platforms["DISA STIG"]
    assert "Debian 12" in platforms["STIG mapped (partial)"]
    assert "Debian 12" in platforms["PCI DSS mapped (partial)"]
    assert "Rocky Linux 10" in platforms["STIG-aligned"]
    assert sorted(
        f"{title} · {platform}"
        for title, targets in platforms.items()
        for platform in targets
    ) == sorted(preset["name"] for preset in scap_catalog())
    if action == "benchmarks":
        assert preview == result.output
        assert set(listing) == {"openscap"}
        projects.list.assert_not_called()
    else:
        assert any(item["id"] == "mitre-rhel-9-stig" for item in listing["catalog"])
        assert not any(
            "mapped" in item["id"] for item in listing["community_fix_catalog"]
        )
        projects.list.assert_called_once_with()
    projects.remote.validate.assert_not_called()
    projects.prepare.assert_not_called()
