"""Run fixed catalog and community compliance plans through the common approval path."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from kerkov.core.cancellable_task import InterruptHandle
from kerkov.core.compliance.openscap_runtime import active_scap_preset
from kerkov.core.conversation_engine import ConversationEngine
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.core.workflows.compliance import ComplianceRun
from kerkov.models.basic_models import ToolCall
from kerkov.tools.ansible_tool import AnsibleTool
from kerkov.tools.base_tool import BaseTool, ToolResult
from kerkov.tools.compliance_scan_tool import ComplianceScanTool


def is_community_plan(run: ComplianceRun) -> bool:
    """Match prepared catalog scans, selected SCAP fixes and verified community roles."""
    request = run.request
    if run.scap_preset is not None:
        return request.action in {"assess", "apply"}
    if request.community_fix_id:
        return True
    bundle = run.record["plan"].get("profile_bundle") or {}
    source = bundle.get("source") or {}
    return (
        request.action == "assess"
        and not request.baseline_id
        and not request.custom_profile
        and not request.scan.openscap
        and not request.remediation
        and source.get("verification") == "cache-verified"
    )


async def run_community_plan(
    run: ComplianceRun,
    engine: ConversationEngine,
    tools: Sequence[BaseTool],
    interrupt: InterruptHandle,
) -> None:
    """Execute just the requested stage through the normal workflow and tool approvals."""

    async def call(kind: type[BaseTool], params: dict[str, Any], phase: str) -> None:
        if run.blocked or interrupt.interrupt_requested.is_set():
            return
        tool = next((t for t in tools if isinstance(t, kind)), None)
        if tool is None:
            raise ValueError(f"The required tool for {phase} is unavailable.")
        run.output.tool_start(tool.name, params)
        decision, result = await engine.execute_tool_call(
            tool,
            ToolCall(
                tool_name=tool.name,
                parameters=params,
                call_id=f"{run.record['id']}-{phase}",
            ),
            approval=run,
            output=run.output,
            interrupt=interrupt,
            stop_sensitive=True,
        )
        if result is None:
            reason = decision.user_message or "The requested operation was declined."
            if not run.blocked:
                run.blocked = True
                run.record["detail"] = reason
            result = ToolResult(success=False, output="", error=reason)
        if result.success:
            run.output.tool_succeeded(tool.name, result)
        else:
            run.output.tool_failed(tool.name, result)
        await run.flush()

    token = set_current_workspace(run.workspace)
    preset_token = active_scap_preset.set(run.scap_preset)
    try:
        await call(ComplianceScanTool, dict(run.scan), "assessment")
        before = run.record["before"]
        if (
            run.failed
            or run.blocked
            or run.request.action == "assess"
            or not before
            or not before["counts"]["failed"]
            or not run.remediation
        ):
            return
        verification = (
            run.verification_scan() if run.request.action == "apply" else None
        )
        await call(AnsibleTool, dict(run.remediation), run.request.action)
        # An unsuccessful apply can still make changes. Verify once, never reapply.
        if verification and run.remediation_attempted:
            await call(ComplianceScanTool, verification, "verification")
    finally:
        active_scap_preset.reset(preset_token)
        reset_current_workspace(token)
