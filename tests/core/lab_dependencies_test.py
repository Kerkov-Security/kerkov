"""Check Windows dependency handling without opening any real applications."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kerkov.core import lab_dependencies as deps
from kerkov.core import lab_power, lab_setup
from kerkov.core.docker_command import CommandResult
from kerkov.core.lab_power import DesktopStopped, LabPowerError, MissingRuntime
from kerkov.core.lab_setup import LabRuntime

PIPE = "npipe:////./pipe/docker_engine"
OFFLINE = CommandResult(
    1, stderr="open //./pipe/docker_engine: The system cannot find the file specified."
)


@pytest.fixture
def windows(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "apps"))
    monkeypatch.setenv("PATH", ".")
    monkeypatch.setenv("DOCKER_HOST", PIPE)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    # Keep pathlib on the test host's actual path implementation.
    win = SimpleNamespace(name="nt", environ=os.environ, get_exec_path=os.get_exec_path)
    for module in (deps, lab_setup, lab_power):
        monkeypatch.setattr(module, "os", win)
    monkeypatch.setattr(deps.subprocess, "CREATE_NEW_CONSOLE", 16, raising=False)
    process = Mock(returncode=None, wait=AsyncMock(return_value=0))
    monkeypatch.setattr(
        deps.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    monkeypatch.setattr(deps.subprocess, "Popen", Mock())
    winget = tmp_path / "local/Microsoft/WindowsApps/winget.exe"
    winget.parent.mkdir(parents=True)
    winget.touch()
    return winget, process


@pytest.mark.parametrize(
    "command,package,location",
    [
        ("VBoxManage", "Oracle.VirtualBox", "apps/Oracle/VirtualBox/VBoxManage.exe"),
        (
            "docker",
            "Docker.DockerDesktop",
            "apps/Docker/Docker/resources/bin/docker.exe",
        ),
        (
            "docker",
            "Docker.DockerDesktop",
            "local/Programs/DockerDesktop/resources/bin/docker.exe",
        ),
    ],
)
def test_installer_is_fixed_interactive_and_rechecks_the_cli(
    windows, tmp_path, monkeypatch, command, package, location
):
    winget, process = windows
    monkeypatch.chdir(tmp_path)
    (tmp_path / "winget.exe").touch()
    (tmp_path / (command + ".exe")).touch()
    installed = tmp_path / location

    def finish():
        installed.parent.mkdir(parents=True)
        installed.touch()
        return 0

    process.wait.side_effect = finish
    report = Mock()
    with pytest.raises(MissingRuntime):
        lab_power._windows_executable(command)
    asyncio.run(deps.install_runtime(command, report))
    assert lab_power._windows_executable(command) == str(installed)
    report.assert_called_once()
    call = deps.asyncio.create_subprocess_exec.await_args
    assert call.args == (
        str(winget),
        "install",
        "--id",
        package,
        "--exact",
        "--source",
        "winget",
        "--dependency-source",
        "winget",
        "--interactive",
        "--no-upgrade",
    )
    assert call.kwargs["creationflags"] == 16
    assert call.kwargs["cwd"] == winget.parent


def test_no_implicit_terms_or_success_when_an_installer_fails(windows):
    winget, process = windows
    with pytest.raises(LabPowerError, match="cannot find"):
        asyncio.run(deps.install_runtime("VBoxManage", Mock()))
    process.wait.return_value = 1
    with pytest.raises(LabPowerError, match="did not complete"):
        asyncio.run(deps.install_runtime("VBoxManage", Mock()))
    winget.unlink()
    with pytest.raises(LabPowerError, match="WinGet is unavailable"):
        asyncio.run(deps.install_runtime("VBoxManage", Mock()))
    assert deps.asyncio.create_subprocess_exec.await_count == 2


def test_cancel_reaps_winget_and_does_not_continue(windows):
    _, process = windows
    process.wait.side_effect = [asyncio.CancelledError, 1]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(deps.install_runtime("docker", Mock()))
    process.kill.assert_called_once()
    assert process.wait.await_count == 2
    deps.subprocess.Popen.assert_not_called()


@pytest.mark.parametrize(
    "provider,command", [("docker", "docker"), ("virtualbox", "VBoxManage")]
)
def test_saved_start_installs_only_a_missing_provider_and_rechecks_it(
    windows, monkeypatch, provider, command
):
    runner = AsyncMock()
    runner.run.side_effect = [
        MissingRuntime("missing"),
        CommandResult(0, stdout="7.2.22"),
    ]
    install = AsyncMock()
    monkeypatch.setattr(lab_setup, "install_runtime", install)
    report = Mock()
    asyncio.run(LabRuntime(runner).prepare_start(provider, report))
    install.assert_awaited_once_with(command, report)
    first, retry = runner.run.await_args_list
    assert first == retry and first.args[0][0] == command


def test_only_start_opens_desktop_and_waits_on_the_original_local_pipe(
    windows, tmp_path, monkeypatch
):
    app = tmp_path / "apps/Docker/Docker/Docker Desktop.exe"
    app.parent.mkdir(parents=True)
    app.touch()
    runner = AsyncMock()
    runner.run.side_effect = [
        OFFLINE,
        OFFLINE,
        CommandResult(1),
        CommandResult(0, stdout="26.0"),
    ]
    host = LabRuntime(runner)
    with pytest.raises(DesktopStopped):
        asyncio.run(host.discover("docker"))
    deps.subprocess.Popen.assert_not_called()
    monkeypatch.setattr(lab_setup.asyncio, "sleep", AsyncMock())
    report = Mock()
    asyncio.run(host.prepare_start("docker", report))
    report.assert_called_once()
    deps.subprocess.Popen.assert_called_once()
    assert deps.subprocess.Popen.call_args.args == ([str(app)],)
    assert all(
        c.args[0][:4] == ["docker", "--host", PIPE, "version"]
        for c in runner.run.await_args_list[1:]
    )
    deps.asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.parametrize(
    "endpoint,result",
    [
        (PIPE, CommandResult(1, stderr="Access is denied.")),
        ("npipe:////./pipe/custom", OFFLINE),
        ("ssh://elsewhere", OFFLINE),
        (PIPE, CommandResult(None, error="permission denied")),
    ],
)
def test_wrong_endpoint_and_permissions_do_not_install_or_open_apps(
    windows, monkeypatch, endpoint, result
):
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    runner = AsyncMock()
    runner.run.return_value = result
    with pytest.raises(LabPowerError):
        asyncio.run(LabRuntime(runner).prepare_start("docker", Mock()))
    deps.subprocess.Popen.assert_not_called()
    deps.asyncio.create_subprocess_exec.assert_not_awaited()
