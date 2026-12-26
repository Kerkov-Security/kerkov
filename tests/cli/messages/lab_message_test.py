"""Run Proving Ground commands against an isolated CLI and mocked lab runtimes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from kerkov.cli.input_parser import InputParser
from kerkov.core.browser.local_browser import LocalBrowser
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.lab_diagnostics import LabNetwork
from kerkov.core.lab_power import LabPowerError, Machine
from kerkov.core.vulhub import catalog as containers
from kerkov.core.vulnhub import catalog as vms
from tests.cli.messages.resource_message_test import execute, make_cli, output


@pytest.fixture
def cli(make_cli):
    cli = make_cli()
    cli.config.execution_enabled = True
    cli.agent_supervisor = MagicMock()
    cli.agent_supervisor.active.return_value = []
    cli.input_manager = EventInterrupt()
    cli.labs.setup = AsyncMock(return_value=7)
    cli.labs.change = AsyncMock()
    cli.labs.status = AsyncMock(
        return_value=[
            {
                "entry_id": 7,
                "name": "[red]Demo\x1b\nLab[/red]",
                "ids": ["private-id"],
                "provider": "docker",
                "address": "10.45.67.3",
                "state": "running",
                "detail": "",
                "bridge": {
                    "kind": "loopback",
                    "address": "127.0.0.1",
                    "ports": [{"target": 80, "port": 51234}],
                    "detail": "Local TCP forward",
                },
            }
        ]
    )
    return cli


def test_help_and_list_leave_inventory_idle(cli):
    execute(cli, "/help lab")
    execute(cli, "/lab")
    assert "/lab start vm" in output(cli)
    assert "/lab start container" in output(cli)
    assert "No managed labs" in output(cli)
    assert cli.engagement_store.engagement_id is None
    cli.labs.status.assert_not_awaited()


def test_start_container_requires_an_exact_catalog_match_and_shows_local_ports(
    cli, monkeypatch
):
    lab = containers.Lab("test/demo", "Demo", "", [], [])
    other = containers.Lab("test/demo2", "Another", "", [], [])
    search = AsyncMock(
        side_effect=[
            containers.Results([other], 1, 1, False),
            containers.Results([other], 1, 2, True),
            containers.Results([lab], 2, 2, False),
        ]
    )
    monkeypatch.setattr(containers.Catalog, "search", search)
    execute(cli, "/lab start container test/demo")
    cli.labs.setup.assert_not_awaited()
    assert cli.engagement_store.engagement_id is None
    execute(cli, "/lab start container test/demo")
    search.assert_awaited_with("test/demo", 2)
    kb, ledger, selected, report = cli.labs.setup.await_args.args
    assert kb is cli._knowledge_base and ledger is cli.get_resource_ledger()
    assert selected == lab
    report("Published\x1b\nmessage")
    assert "Saved lab #7" in output(cli)
    assert "TCP 80 via 127.0.0.1:51234" in output(cli)
    assert "[red]Demo  Lab[/red]" in output(cli)
    assert "Published  message" in output(cli)
    assert "private-id" not in output(cli) and "\x1b" not in output(cli)
    assert all(m.role == "system" for m in cli.conversation_history)


def test_start_vm_resolves_release_id_and_reports_private_route(cli, monkeypatch):
    vm = vms.Machine("/entry/x,123/", "VM", "", "", "", [])
    details = AsyncMock(return_value=vm)
    monkeypatch.setattr(vms, "details", details)
    cli.labs.status.return_value[0].update(
        provider="virtualbox",
        name="VM",
        address="192.168.56.3",
        bridge={"kind": "direct", "ports": [], "detail": "Host-only adapter"},
    )
    execute(cli, "/lab start vm 123")
    details.assert_awaited_once_with(vm.path)
    assert cli.labs.setup.await_args.args[2] == vm
    assert "192.168.56.3" in output(cli) and "Host-only adapter" in output(cli)


@pytest.mark.parametrize(
    "args",
    [
        "start 7",
        "stop 7",
        "connect 7",
        "connect 7 80",
        "disconnect 7",
        "remove 7 --confirm",
    ],
)
def test_saved_actions_use_the_current_inventory(cli, args):
    cli.get_resource_ledger(create=True)
    execute(cli, "/lab " + args)
    cli.labs.change.assert_awaited_once_with(
        cli._knowledge_base,
        args.split()[0],
        7,
        port=80 if args.endswith(" 80") else None,
    )
    if args.startswith("remove"):
        assert "Removed lab #7" in output(cli)
        cli.labs.status.assert_not_awaited()


def test_invalid_and_unconfirmed_commands_never_touch_runtime_or_catalog(
    cli, monkeypatch
):
    search = AsyncMock()
    monkeypatch.setattr(containers.Catalog, "search", search)
    for args in (
        "start vm https://other.invalid",
        "start container ../private",
        "start container arbitrary/image:latest",
        "start -1",
        "stop 1 extra",
        "connect 7 0",
        "connect 7 65536",
        "remove 7",
        "remove 7 --discard",
    ):
        execute(cli, "/lab " + args)
    assert "/lab remove 7 --confirm" in output(cli)
    assert cli.engagement_store.engagement_id is None
    search.assert_not_awaited()
    cli.labs.change.assert_not_awaited()
    cli.labs.setup.assert_not_awaited()


def test_gates_before_network_or_inventory(cli, monkeypatch):
    details = AsyncMock()
    monkeypatch.setattr(vms, "details", details)
    command = "/lab start vm 123"
    for flag in ("kb_enabled", "execution_enabled"):
        setattr(cli.config, flag, False)
        execute(cli, command)
        setattr(cli.config, flag, True)
    cli.agent_supervisor.active.return_value = [object()]
    execute(cli, command)
    assert "KB_ENABLED" in output(cli) and "EXECUTION_ENABLED" in output(cli)
    assert "running agents" in output(cli)
    details.assert_not_awaited()
    assert cli.engagement_store.engagement_id is None


def test_one_shot_inputs_share_the_lab_and_warn_about_temporary_forwards(
    cli, monkeypatch
):
    lab = containers.Lab("test/demo", "Demo", "", [], [])
    monkeypatch.setattr(
        containers.Catalog,
        "search",
        AsyncMock(return_value=containers.Results([lab], 1, 1, False)),
    )
    cli._transient_system_prompts = []
    cli._deliver_agent_reports = MagicMock()
    asyncio.run(
        cli.run_non_interactive(["/lab start container test/demo", "/lab list"])
    )
    cli.labs.setup.assert_awaited_once()
    assert cli.labs.status.await_count == 2
    assert "close when Kerkov exits" in output(cli)


def test_list_after_resume_uses_only_the_restored_inventory(cli, make_cli):
    ledger = cli.get_resource_ledger(create=True)
    tag = "vulhub:demo/test"
    ident = "a" * 64
    asyncio.run(
        ledger.save_resource(
            LedgerSection.TARGETS,
            {
                "kind": "ip",
                "value": "10.32.1.3",
                "name": "Saved demo",
                "tags": ["vulhub", tag],
            },
            create_only=True,
            managed_lab=(tag, "owner", ident),
        )
    )
    restored = make_cli()
    restored.config.execution_enabled = True
    restored.agent_supervisor = cli.agent_supervisor
    restored.input_manager = EventInterrupt()
    assert asyncio.run(restored.restore_engagement(cli.engagement_store.engagement_id))
    restored.labs.power.discover = AsyncMock(
        return_value=[Machine(ident, "private", "stopped")]
    )
    restored.labs.power.inspect_network = AsyncMock(return_value=LabNetwork())
    execute(restored, "/lab list")
    assert "Saved demo" in output(restored) and "stopped" in output(restored)
    assert ident not in output(restored)


def test_interrupt_settles_setup_and_resets_for_the_next_turn(cli, monkeypatch):
    vm = vms.Machine("/entry/x,123/", "VM", "", "", "", [])
    monkeypatch.setattr(vms, "details", AsyncMock(return_value=vm))
    cleaned = asyncio.Event()

    async def setup(*args):
        cli.input_manager.interrupt_requested.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    cli.labs.setup.side_effect = setup
    execute(cli, "/lab start vm 123")
    assert cleaned.is_set() and not cli.input_manager.interrupt_requested.is_set()
    assert "Interrupted" in output(cli)


def test_only_safe_errors_reach_the_terminal(cli):
    cli.get_resource_ledger(create=True)
    error_detail = "internal-os-error-detail"
    cli.labs.change.side_effect = [
        LabPowerError("Stop the lab first."),
        OSError(error_detail),
    ]
    execute(cli, "/lab remove 7 --confirm")
    execute(cli, "/lab connect 7")
    assert "Stop the lab first" in output(cli)
    assert "Could not confirm lab state" in output(cli)
    assert error_detail not in output(cli)


def test_conversation_switch_and_exit_close_session_forwards(cli, monkeypatch):
    cli.agent_attach = MagicMock()
    cli.mcp = None
    cli.local_browser = LocalBrowser()
    cli.shutdown_agents = AsyncMock()
    cli.tools = []
    cli.agent_supervisor.discard_pending_reports.return_value = 0
    cli.labs.connections.close = AsyncMock()
    supervisor = MagicMock()
    supervisor.shutdown = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "kerkov.cli.kerkov_cli.get_process_supervisor", lambda: supervisor
    )
    asyncio.run(InputParser.parse_for_message_type("/clear").execute(cli))
    cli.labs.connections.close.assert_awaited_once()
    asyncio.run(cli.shutdown_processes())
    assert cli.labs.connections.close.await_count == 2
