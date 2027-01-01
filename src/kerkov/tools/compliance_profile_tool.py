"""Discover compliance profiles and prepare upstream projects through shared approvals."""

from __future__ import annotations

import asyncio
import json
import sys
import tarfile
from pathlib import Path
from typing import Any, Literal, Type

from pydantic import ConfigDict, Field

from kerkov.core.approval_scope import ApprovalScope
from kerkov.core.compliance.community_fixes import (
    CommunityFixStore,
    community_fix_catalog,
)
from kerkov.core.compliance.profile_sources import (
    COMMIT_PATTERN,
    ProfileSource,
    profile_catalog,
)
from kerkov.core.compliance.projects import ProfileProjects
from kerkov.core.compliance.scap_catalog import scap_presets
from kerkov.core.config_manager import ConfigManager, get_config
from kerkov.core.run_workspace import get_current_workspace
from kerkov.tools.base_tool import BaseTool, ToolParams, ToolResult


def _openscap_choices(*, compact: bool) -> dict[str, Any]:
    """Keep every workflow choice together in the model's bounded list preview."""
    platforms: dict[str, list[str]] = {}
    for preset in scap_presets():
        platforms.setdefault(preset.benchmark.title, []).append(preset.platform)
    if compact:
        return {
            "workflow": "Automatic fixes for eligible failures, including partial mappings.",
            "web": "Scan host, then Automatic fixes.",
            "cli_tui": "/assess (host, benchmark), then /assess fix.",
            "automatic_fixes": platforms,
        }
    return {
        "workflow": (
            "All profiles here, including partial mappings, support Automatic fixes. "
            "No whole role, prepare or import_fix needed. Use Ansible on the controller "
            "and Python 3 and OpenSCAP on the host. With root or noninteractive sudo, "
            "one action previews, applies and verifies eligible failures with approvals."
        ),
        "web": "In Compliance, select <benchmark> · <platform>, Scan host, then Automatic fixes.",
        "cli_tui": (
            "CLI and TUI use /assess to choose a host, benchmark and profile, "
            "then /assess fix to select the scan."
        ),
        "automatic_fixes": platforms,
    }


class ComplianceProfileParams(ToolParams):
    model_config = ConfigDict(extra="forbid")

    action: Literal["benchmarks", "list", "validate", "prepare", "import_fix"] = Field(
        description="Use benchmarks for automatic fixes by OS. Use list for the full catalog and cached projects."
    )
    url: str | None = Field(
        default=None,
        max_length=2048,
        description="Public https://github.com/owner/repository URL, optionally /tree/branch-or-tag. Required for validate/prepare.",
    )
    fix_id: str | None = Field(
        default=None, max_length=128, description="Catalog ID for import_fix."
    )
    expected_commit: str | None = Field(
        default=None,
        description="Commit returned by validate after reviewing the dependency list. Required when downloading or refreshing a project.",
    )
    refresh: bool = Field(
        default=False,
        description="Explicitly fetch and prepare the current upstream source. Otherwise reuse the existing ready copy without network requests.",
    )
    timeout_seconds: int = Field(
        default=600,
        ge=30,
        le=1800,
        description="Preparation deadline including dependency downloads and offline Cinc profile validation.",
    )


class ComplianceProfileTool(BaseTool):
    def __init__(
        self,
        *,
        config: ConfigManager | None = None,
        projects: ProfileProjects | None = None,
    ) -> None:
        super().__init__(
            name="compliance_profile",
            description=(
                "Use benchmarks for OpenSCAP profiles with individual automatic fixes. "
                "List adds InSpec projects and community_fix_catalog IDs for whole roles "
                "or profile-wide imports. For InSpec, validate public GitHub "
                "URLs and review dependencies before prepare or refresh. Preparation "
                "downloads source and may execute trusted Ruby during offline Cinc "
                "validation. It reuses a ready copy unless refresh=true and keeps it "
                "on failure. Use the returned profile path with compliance_scan. "
                "import_fix caches pinned community source for review without running "
                "it. Normal approvals apply. This tool never assesses or remediates a target."
            ),
        )
        self.config = config or get_config()
        self.projects = projects or ProfileProjects(
            Path(self.config.compliance_projects_dir),
            image=self.config.cinc_docker_image,
        )

    def get_params_class(self) -> Type[ToolParams]:
        return ComplianceProfileParams

    def validate_params(self, toolParams: ToolParams) -> str | None:
        if not isinstance(toolParams, ComplianceProfileParams):
            return "Invalid compliance profile parameters"
        if toolParams.action == "import_fix":
            if not toolParams.fix_id or toolParams.url is not None:
                return "Select a catalog fix ID without a project URL"
        elif toolParams.fix_id is not None:
            return "fix_id is only available for import_fix"
        if toolParams.action in {"validate", "prepare"}:
            try:
                ProfileSource.parse(toolParams.url)
            except ValueError as exc:
                return str(exc)
        if toolParams.expected_commit is not None:
            if toolParams.action != "prepare":
                return "expected_commit is only available for prepare"
            if not COMMIT_PATTERN.fullmatch(toolParams.expected_commit):
                return "expected_commit must be a full Git commit"
        if toolParams.refresh and toolParams.action != "prepare":
            return "refresh is only available for prepare"
        return None

    def approval_scope(self, params: dict[str, Any]) -> ApprovalScope:
        if params.get("action") in {"benchmarks", "list", "validate"}:
            return ApprovalScope.keeping(
                params, ("action",), volatile=("timeout_seconds",)
            )
        return ApprovalScope(
            saveable=False, volatile_params=frozenset({"timeout_seconds"})
        )

    async def run(self, toolParams: ToolParams) -> ToolResult:
        params = ComplianceProfileParams.model_validate(toolParams.model_dump())
        try:
            if params.action in {"benchmarks", "list"}:
                result: dict[str, Any] = {
                    "openscap": _openscap_choices(compact=params.action == "list")
                }
                if params.action == "list":
                    result.update(
                        catalog=profile_catalog(),
                        community_fix_catalog=community_fix_catalog(),
                        projects=await asyncio.to_thread(self.projects.list),
                    )
            elif params.action == "validate":
                result = await self.projects.remote.validate(params.url or "")
            else:
                if not self.config.execution_enabled:
                    raise ValueError(
                        "Enable EXECUTION_ENABLED before preparing profiles or importing fixes"
                    )
                if sys.platform == "win32":
                    raise ValueError(
                        "Use Linux, macOS or WSL to prepare profile projects or import fixes"
                    )
                workspace = get_current_workspace()
                if workspace is None:
                    raise ValueError(
                        "Open an engagement before preparing a profile project or importing a fix"
                    )
                if params.action == "import_fix":
                    fixes = CommunityFixStore(Path(self.config.compliance_projects_dir))
                    async with asyncio.timeout(params.timeout_seconds):
                        available = await fixes.import_fix(params.fix_id)
                    result = {
                        "available": available,
                        "fix": await asyncio.to_thread(fixes.review, params.fix_id),
                    }
                else:
                    result = await self.projects.prepare(
                        params.url or "",
                        workspace.resolve(),
                        refresh=params.refresh,
                        expected_commit=params.expected_commit,
                        timeout_seconds=params.timeout_seconds,
                    )
            return ToolResult(
                success=True,
                output=(
                    json.dumps(result, separators=(",", ":"))
                    if params.action == "list"
                    else json.dumps(result, indent=2)
                ),
                metadata=result,
            )
        except (
            OSError,
            ValueError,
            RuntimeError,
            tarfile.TarError,
            EOFError,
            TimeoutError,
        ) as exc:
            return ToolResult(success=False, output="", error=str(exc))
