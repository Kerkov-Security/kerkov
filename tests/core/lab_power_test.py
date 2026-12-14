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
        "--filter",
        "label=org.kerkov.lab",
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
        asyncio.run(LabPower(runner).discover("docker"))
    runner.run.assert_not_awaited()
    monkeypatch.setenv("DOCKER_HOST", SOCKET)
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    runner = _create_mock_runner(host)
    with pytest.raises(LabPowerError, match="local Docker"):
        asyncio.run(LabPower(runner).discover("docker"))
    assert runner.run.await_count == 1


def test_vm_discovery_ignores_unrelated_machines():
    name = f"kerkov-lab-{VM}"
    managed = f'"{name}" {{{VM.upper()}}}\r\n'
    other = '"My VM" {87654321-abcd-1234-abcd-1234567890ab}\r\n'
    runner = _create_mock_runner(other + managed, managed)
    assert asyncio.run(LabPower(runner).discover("virtualbox")) == [
        Machine(VM, name, "running")
    ]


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


@pytest.mark.parametrize(
    "name,location",
    [
        ("VBoxManage", "apps/Oracle/VirtualBox/VBoxManage.exe"),
        ("docker", "apps/Docker/Docker/resources/bin/docker.exe"),
        ("docker", "local/Programs/DockerDesktop/resources/bin/docker.exe"),
    ],
)
def test_windows_uses_the_installed_executable_not_the_working_directory(
    tmp_path, monkeypatch, name, location
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "apps"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    (tmp_path / f"{name}.exe").touch()
    with pytest.raises(LabPowerError, match="Install"):
        _windows_executable(name)
    installed = tmp_path / location
    installed.parent.mkdir(parents=True)
    installed.touch()
    assert _windows_executable(name) == str(installed)
