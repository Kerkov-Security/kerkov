"""How the CLI runs a workflow's plan as a turn."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from kerkov.cli.kerkov_cli import KerkovCLI
from kerkov.core.browser.local_browser import LocalBrowser
from kerkov.core.config_manager import ConfigManager
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.workflows.registry import COMPLIANCE_WORKFLOW
from kerkov.tools.load_tools_tool import LoadToolsTool
from kerkov.tools.tool_groups import visible_tools
from kerkov.tools.tool_suite import ToolSuite


def _create_mock_cli() -> KerkovCLI:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli.conversation_history = []
    cli._deliver_agent_reports = MagicMock()
    cli._append_message_to_conversation = cli.conversation_history.append
    cli._run_turn = AsyncMock()
    return cli


def test_workflow_plan_is_context_only_and_the_overlay_is_transient() -> None:
    cli = _create_mock_cli()
    approval, output = MagicMock(), MagicMock()

    asyncio.run(
        cli.run_workflow_turn(
            "Compliance plan action: assess.",
            approval=approval,
            output=output,
            overlay="WORKFLOW: COMPLIANCE",
        )
    )

    cli._deliver_agent_reports.assert_called_once()
    [message] = cli.conversation_history
    assert message.role == "user" and message.context_only is True
    assert message.content == "Compliance plan action: assess."
    cli._run_turn.assert_awaited_once_with(
        approval=approval,
        output=output,
        transient_prompts=["WORKFLOW: COMPLIANCE"],
        interrupt_ends_turn=True,
        context_only=True,
    )


def test_workflow_loads_its_tools_before_the_plan_reaches_the_model(tmp_path) -> None:
    cli = _create_mock_cli()
    cli.engagement_store = EngagementStore(store_dir=tmp_path)
    cli.engagement_store.start_engagement("purple", "test", "standard", "normal")
    cli.tools = ToolSuite.get_tools(
        {}, config=ConfigManager(EXECUTION_ENABLED=True), credentials=MagicMock()
    )
    cli.tools.append(LoadToolsTool(lambda: cli.tools, lambda: cli.engagement_store))
    seen = []

    async def turn(**_) -> None:
        seen.extend(
            tool.name
            for tool in visible_tools(cli.tools, cli.engagement_store.loaded_tools)
        )

    cli._run_turn = turn
    for _ in range(2):
        asyncio.run(
            cli.run_workflow_turn(
                "plan",
                approval=MagicMock(),
                output=MagicMock(),
                overlay=COMPLIANCE_WORKFLOW.overlay,
                tool_groups=COMPLIANCE_WORKFLOW.tool_groups,
            )
        )

    assert seen.count("compliance_scan") == seen.count("ansible") == 2
    assert "sast_scan" not in seen
    assert cli.engagement_store.loaded_tools == ("compliance",)


def test_a_workflow_whose_tools_cannot_be_saved_sends_no_plan() -> None:
    cli = _create_mock_cli()
    cli.tools = [LoadToolsTool(lambda: [], MagicMock())]
    cli.tools += ToolSuite.get_tools(
        {}, config=ConfigManager(EXECUTION_ENABLED=True), credentials=MagicMock()
    )
    cli.engagement_store = MagicMock(loaded_tools=())
    cli.engagement_store.update_loaded_tools.side_effect = OSError("disk full")

    with pytest.raises(OSError):
        asyncio.run(
            cli.run_workflow_turn(
                "plan",
                approval=MagicMock(),
                output=MagicMock(),
                overlay="",
                tool_groups=("compliance",),
            )
        )

    assert cli.conversation_history == []
    cli._run_turn.assert_not_awaited()


def test_turn_appends_workflow_overlays_after_session_prompts() -> None:
    cli = KerkovCLI.__new__(KerkovCLI)
    cli._ensure_compactor = AsyncMock()
    cli._transient_system_prompts = ["NON-INTERACTIVE"]
    cli.local_browser = LocalBrowser()
    cli._non_interactive = False
    cli._mcp_elicitor = None
    cli._compaction_warning_shown = False
    cli.conversation_history = []
    cli.tools = []
    cli._knowledge_base = None
    cli._findings_ledger = None
    cli.compactor = None
    cli.input_manager = MagicMock()
    cli.kernel = MagicMock()
    cli.kernel.build_loop_session.return_value = SimpleNamespace(
        compaction_warning_shown=False, outcome="completed"
    )
    cli.engine = SimpleNamespace(run_loop=AsyncMock(return_value=None))
    cli._start_switcher_watch = MagicMock()
    cli._stop_switcher_watch = AsyncMock()
    cli._announce_turn_end = MagicMock()

    asyncio.run(
        cli._run_turn(
            approval=MagicMock(),
            output=MagicMock(),
            transient_prompts=["WORKFLOW"],
            interrupt_ends_turn=True,
            context_only=True,
        )
    )

    kwargs = cli.kernel.build_loop_session.call_args.kwargs
    assert kwargs["transient_prompts"] == ["NON-INTERACTIVE", "WORKFLOW"]
    assert kwargs["interrupt_ends_turn"] is True
    assert kwargs["context_only"] is True
    assert cli._transient_system_prompts == ["NON-INTERACTIVE"]
