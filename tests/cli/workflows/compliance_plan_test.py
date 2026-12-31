"""Terminal catalog runs use the shared engine's approval and interrupt path."""

import asyncio
import hashlib
import json
import os
import signal
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from kerkov.cli.input_manager import InputManager
from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.cli.workflows.compliance import start_run
from kerkov.core.approval_types import ToolApprovalResult
from kerkov.core.compliance.openscap_runtime import OpenScapSettings
from kerkov.core.compliance.scap_catalog import ScapPreset
from kerkov.core.compliance.workflows import WorkflowStore
from kerkov.core.conversation_engine import ConversationEngine
from kerkov.core.run_workspace import get_current_workspace
from kerkov.core.workflows import compliance
from kerkov.core.workflows.registry import COMPLIANCE_WORKFLOW
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.compliance_scan_tool import ComplianceScanTool
from kerkov.tui.runtime.input import TuiInputManager
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import ToolRow, ToolState, TranscriptStore
from tests.cli.workflows.compliance_test import _create_mock_cli
from tests.core.workflows.compliance_run_test import _create_mock_request

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Compliance controller requires POSIX"
)


def _create_mock_catalog_run(tmp_path, monkeypatch):
    cli = KerkovCLI.__new__(KerkovCLI)
    vars(cli).update(vars(_create_mock_cli()))
    cli._switcher_task = cli._switcher_handoff = None
    cli.input_manager = TuiInputManager()
    cli.config.compliance_projects_dir = str(tmp_path / "cache")
    cli.engine = ConversationEngine()
    cli.tools = [ComplianceScanTool(config=cli.config)]
    fixture = (
        Path(__file__).parents[2] / "core/compliance/fixtures/openscap-datastream.xml"
    )
    raw = fixture.read_bytes().replace(
        b"xccdf_example_profile_server", ScapPreset(9, "").profile_id.encode()
    )
    preset = ScapPreset(9, hashlib.sha256(raw).hexdigest())
    source = tmp_path / preset.filename
    source.write_bytes(raw)
    monkeypatch.setattr(compliance, "scap_preset", lambda _: preset)
    monkeypatch.setattr(compliance, "ansible_binary", lambda: "/bin/ansible-playbook")
    monkeypatch.setattr(
        compliance, "prepare_scap_preset", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(
        "kerkov.cli.workflows.compliance.get_current_workspace", lambda: tmp_path
    )
    request = _create_mock_request(
        tmp_path, "assess", baseline_id=None, scap_preset_id=preset.id
    )
    request.scan.profile = preset.filename
    request.scan.openscap = OpenScapSettings(**preset.settings())
    return cli, request


@pytest.mark.parametrize("approve", [True, False])
def test_catalog_scan_goes_through_terminal_approval_without_a_model(
    tmp_path, monkeypatch, approve
):
    cli, request = _create_mock_catalog_run(tmp_path, monkeypatch)
    approval = AsyncMock(return_value=ToolApprovalResult(approved=approve))
    cli.interactive_approval.return_value.approve = approval
    assessment = {
        "engine": "openscap",
        "evidence_status": "scanned",
        "profile_name": request.scan.openscap.profile_id,
        "profile_sha256": request.scan.openscap.sha256,
        "target": {"host": "192.0.2.1", "user": "root", "port": 22},
        "sudo": request.scan.sudo,
        "control_count": 1,
        "counts": {
            "passed": 1,
            "failed": 0,
            "error": 0,
            "skipped": 0,
            "waived": 0,
            "no_tests": 0,
        },
        "xccdf_counts": {"pass": 1},
    }
    result = ToolResult(
        success=True, output=json.dumps(assessment), metadata={"status": "completed"}
    )
    scanner = cli.tools[0]
    scanner.run = AsyncMock(return_value=result)
    asyncio.run(start_run(cli, COMPLIANCE_WORKFLOW, request))
    (record,) = WorkflowStore(tmp_path).list()
    cli.run_workflow_turn.assert_not_awaited()
    approval.assert_awaited_once_with(scanner, record["plan"]["scan"])
    if approve:
        scanner.run.assert_awaited_once()
        assert record["status"] == "passed" and record["before"] == assessment
        assert cli.output_sink.results == [("compliance_scan", True)]
    else:
        scanner.run.assert_not_awaited()
        assert (
            record["status"] == "blocked"
            and record["block_reason"] == "approval_denied"
        )
        cli._hold_queued_messages.assert_called_once()
    cli._append_message_to_conversation.assert_called_once()


@pytest.mark.parametrize("during", ["approval", "scan"])
@pytest.mark.parametrize("interface", ["cli", "tui"])
def test_terminal_interrupt_cancels_the_pending_step(
    tmp_path, monkeypatch, during, interface
):
    cli, request = _create_mock_catalog_run(tmp_path, monkeypatch)
    store = TranscriptStore()
    if interface == "tui":
        cli.input_manager = TuiInputManager()
        cli.output_sink = TuiOutputSink(store)
    else:
        with (
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            cli.input_manager = InputManager(MagicMock())
    cancelled = asyncio.Event()

    async def stop(*args):
        assert get_current_workspace() == tmp_path
        if interface == "tui":
            cli.input_manager.request_interrupt()
        else:
            assert cli.input_manager.is_watching_for_interrupt
            install.call_args.args[1](signal.SIGINT, None)
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    approval = AsyncMock(return_value=ToolApprovalResult(approved=True))
    if during == "approval":
        approval.side_effect = stop
    cli.interactive_approval.return_value.approve = approval
    scanner = cli.tools[0]
    scanner.run = AsyncMock(side_effect=stop)
    with (
        patch("kerkov.cli.input_manager.sys.stdin.isatty", return_value=False),
        patch("kerkov.cli.input_manager.signal.signal") as install,
        patch("kerkov.cli.input_manager.signal.getsignal", return_value=signal.SIG_DFL),
    ):
        asyncio.run(
            asyncio.wait_for(start_run(cli, COMPLIANCE_WORKFLOW, request), timeout=5)
        )
    assert cancelled.is_set()
    assert not cli.input_manager.interrupt_requested.is_set()
    assert not cli.input_manager.is_watching_for_interrupt
    assert scanner.run.await_count == (during == "scan")
    assert WorkflowStore(tmp_path).list()[0]["status"] == "interrupted"
    cli.run_workflow_turn.assert_not_awaited()
    if interface == "tui":
        assert not store.busy and store.current_tool() is None
        (tool,) = [row for row in store.rows if isinstance(row, ToolRow)]
        assert tool.state is ToolState.INTERRUPTED


def test_ctrl_o_during_a_catalog_scan_hands_escape_back_to_the_watcher(
    tmp_path, monkeypatch
):
    cli, request = _create_mock_catalog_run(tmp_path, monkeypatch)
    cli.output_sink = MagicMock()
    cli.interactive_approval.return_value.approve = AsyncMock(
        return_value=ToolApprovalResult(approved=True)
    )
    opened = asyncio.Event()
    cancelled = asyncio.Event()

    async def picker(_message):
        assert cli.input_manager.is_switcher_active
        opened.set()

    async def scan(*args):
        try:
            os.write(master, b"\x0f")
            await opened.wait()
            await cli.input_manager.wait_for_terminal()
            os.write(master, b"\x1b")
            await asyncio.Future()
        finally:
            cancelled.set()

    cli._execute_user_message_safely = picker
    cli.tools[0].run = AsyncMock(side_effect=scan)
    master, slave = os.openpty()
    with os.fdopen(master, "wb"), os.fdopen(slave, "r") as stdin:
        if sys.platform == "darwin":
            import termios

            # macOS consumes Ctrl+O as VDISCARD before the watcher can read it.
            attributes = termios.tcgetattr(slave)
            attributes[6][termios.VDISCARD] = os.fpathconf(slave, "PC_VDISABLE")
            termios.tcsetattr(slave, termios.TCSANOW, attributes)
        monkeypatch.setattr(sys, "stdin", stdin)
        cli.input_manager = InputManager(MagicMock())
        # The simulated operator can type before the watcher thread starts.
        monkeypatch.setattr(cli.input_manager, "_drain_stdin", lambda fd: None)
        asyncio.run(
            asyncio.wait_for(start_run(cli, COMPLIANCE_WORKFLOW, request), timeout=5)
        )
    assert opened.is_set() and cancelled.is_set()
    assert WorkflowStore(tmp_path).list()[0]["status"] == "interrupted"
    assert cli._switcher_task is None and cli._switcher_handoff is None
    assert not cli.input_manager.is_watching_for_interrupt
