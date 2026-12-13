"""Exercise local power controls without accessing Docker or VirtualBox."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from kerkov.core.docker_command import MAX_COMMAND_OUTPUT_CHARS, CommandResult
from kerkov.core.lab_power import LabPower, LabPowerError, Machine, _windows_executable

WEB = "a" * 64
DB = "b" * 64
VM = "12345678-abcd-1234-abcd-1234567890ab"
SOCKET = "unix:///var/run/docker.sock"
PREFIX = ["docker", "--host", SOCKET, "container"]


@pytest.fixture(autouse=True)
def local_environment(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)


def _create_mock_runner(*outputs):
    runner = AsyncMock()
    runner.run.side_effect = [
        CommandResult(0, stdout=value) if isinstance(value, str) else value
        for value in outputs
    ]
    return runner


def test_docker_context_is_pinned_and_auto_remove_is_unavailable():
    pipe = "npipe:////./pipe/dockerDesktopLinuxEngine"
    runner = _create_mock_runner(
        pipe + "\r\n",
        f"{WEB}\n{DB}\n",
        f"{WEB} /web created false 0\n{DB} /batch running true 0\n",
    )
    assert asyncio.run(LabPower(runner).discover("docker")) == [
        Machine(WEB, "web", "stopped"),
        Machine(DB, "batch", "unavailable"),
    ]
    inspect, listing, details = [c.args[0] for c in runner.run.await_args_list]
    assert inspect[:3] == ["docker", "context", "inspect"]
    assert listing == [
        "docker",
        "--host",
        pipe,
        "container",
        "ls",
        "--all",
        "--quiet",
        "--no-trunc",
    ]
    assert details[:5] == [*listing[:4], "inspect"]
    assert details[-2:] == [WEB, DB]
    assert "{{.State.ExitCode}}" in details[6]


def test_container_discovery_reports_exit_codes_only_for_exited_containers():
    runner = _create_mock_runner(
        SOCKET,
        f"{WEB}\n{DB}\n",
        f"{WEB} /web exited false 1\n{DB} /db running false 0\n",
    )
    assert asyncio.run(LabPower(runner).discover("docker")) == [
        Machine(WEB, "web", "stopped", exit_code=1),
        Machine(DB, "db", "running"),
    ]


def test_docker_rejects_incomplete_or_malformed_exit_status():
    for code in ("", "private", "0 extra"):
        runner = _create_mock_runner(SOCKET, WEB, f"{WEB} /web exited false {code}")
        with pytest.raises(LabPowerError, match="Could not read"):
            asyncio.run(LabPower(runner).discover("docker"))


@pytest.mark.parametrize(
    "host",
    ["ssh://elsewhere", "tcp://localhost:2375", "npipe:////other/pipe/docker_engine"],
)
def test_remote_daemons_are_never_contacted(host, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", host)
    runner = _create_mock_runner()
    with pytest.raises(LabPowerError, match="local Docker"):
        asyncio.run(LabPower(runner).change("docker", [WEB], "start"))
    runner.run.assert_not_awaited()
    monkeypatch.setenv("DOCKER_HOST", SOCKET)
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    runner = _create_mock_runner(host)
    with pytest.raises(LabPowerError, match="local Docker"):
        asyncio.run(LabPower(runner).discover("docker"))
    assert runner.run.await_count == 1


@pytest.mark.parametrize(
    "action,web,db,expected",
    [
        ("start", "running", "exited", ["start", DB]),
        ("stop", "running", "running", ["stop", "-t", "-1", WEB, DB]),
        ("stop", "exited", "created", []),
    ],
)
def test_docker_batch_changes_only_machines_needing_a_transition(
    action, web, db, expected, monkeypatch
):
    monkeypatch.setenv("DOCKER_HOST", SOCKET)
    runner = _create_mock_runner(
        f"{WEB}\n{DB}\n",
        f"{WEB} /web {web} false 0\n{DB} /db {db} false 0\n",
        "",
    )
    asyncio.run(LabPower(runner).change("docker", [WEB, DB], action))
    assert runner.run.await_count == 2 + bool(expected)
    if expected:
        runner.run.assert_awaited_with([*PREFIX, *expected], timeout_seconds=20)


@pytest.mark.parametrize(
    "other", ["running true", "paused false", "dead false", "restarting false"]
)
def test_one_unavailable_container_prevents_the_entire_change(other):
    runner = _create_mock_runner(
        SOCKET,
        f"{WEB}\n{DB}\n",
        f"{WEB} /web running false 0\n{DB} /db {other} 0\n",
    )
    with pytest.raises(LabPowerError):
        asyncio.run(LabPower(runner).change("docker", [WEB, DB], "stop"))
    assert runner.run.await_count == 3


def test_same_name_cannot_replace_a_missing_container():
    runner = _create_mock_runner(SOCKET, DB, f"{DB} /web running false 0")
    with pytest.raises(LabPowerError):
        asyncio.run(LabPower(runner).change("docker", [WEB], "stop"))
    assert runner.run.await_count == 3


@pytest.mark.parametrize(
    "action,expected",
    [
        ("start", ["startvm", VM, "--type", "headless"]),
        ("stop", ["controlvm", VM, "acpipowerbutton"]),
    ],
)
def test_virtualbox_uses_the_registered_uuid_and_requests_graceful_shutdown(
    action, expected
):
    listing = f'"My VM" {{{VM.upper()}}}\r\n'
    runner = _create_mock_runner(listing, listing if action == "stop" else "", "")
    asyncio.run(LabPower(runner).change("virtualbox", [VM], action))
    assert [c.args[0] for c in runner.run.await_args_list] == [
        ["VBoxManage", "list", "vms"],
        ["VBoxManage", "list", "runningvms"],
        ["VBoxManage", *expected],
    ]


def test_unregistered_vm_is_not_addressed_by_name():
    runner = _create_mock_runner(f'"{VM}" {{87654321-abcd-1234-abcd-1234567890ab}}', "")
    with pytest.raises(LabPowerError):
        asyncio.run(LabPower(runner).change("virtualbox", [VM], "start"))
    assert runner.run.await_count == 2


@pytest.mark.parametrize(
    "provider,ids,action",
    [
        ("unknown", [WEB], "start"),
        ("docker", [WEB], "remove"),
        ("docker", [], "stop"),
        ("docker", ["web"], "stop"),
        ("docker", ["--help"], "start"),
        ("virtualbox", ["office"], "stop"),
        ("docker", [WEB, WEB], "start"),
        ("docker", [f"{i:064x}" for i in range(17)], "stop"),
        ("virtualbox", [VM, VM], "start"),
        ("virtualbox", [VM], "poweroff"),
    ],
)
def test_invalid_requests_never_reach_the_runner(provider, ids, action):
    runner = _create_mock_runner()
    with pytest.raises(LabPowerError):
        asyncio.run(LabPower(runner).change(provider, ids, action))
    runner.run.assert_not_awaited()


@pytest.mark.parametrize(
    "output,detail",
    [
        (CommandResult(None, timed_out=True), "timed out"),
        (CommandResult(1, stderr="private"), "Docker Desktop"),
        (CommandResult(None, error="private"), "PATH"),
        ("a" * MAX_COMMAND_OUTPUT_CHARS, "too large"),
        ("private", "Could not read"),
    ],
)
def test_fail_closed_on_cli_errors_and_incomplete_output(output, detail):
    runner = _create_mock_runner(SOCKET, output)
    with pytest.raises(LabPowerError, match=detail) as exc:
        asyncio.run(LabPower(runner).discover("docker"))
    assert "private" not in str(exc.value)


def test_cancellation_reaches_runner():
    runner = _create_mock_runner(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(LabPower(runner).discover("virtualbox"))


def test_windows_prefers_an_installed_executable_over_the_working_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "apps"))
    (tmp_path / "VBoxManage.exe").touch()
    with pytest.raises(LabPowerError):
        _windows_executable("VBoxManage")
    installed = tmp_path / "apps" / "Oracle" / "VirtualBox" / "VBoxManage.exe"
    installed.parent.mkdir(parents=True)
    installed.touch()
    assert _windows_executable("VBoxManage") == str(installed)
