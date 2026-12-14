"""Read local lab settings through mocked command responses only."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from kerkov.core import docker_command, lab_power
from kerkov.core.docker_command import MAX_COMMAND_OUTPUT_CHARS, CommandResult
from kerkov.core.lab_power import LabNetwork, LabPower, LabPowerError

VM = "12345678-abcd-1234-abcd-1234567890ab"
WEB = "a" * 64
NETWORK = "b" * 64
PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"
SOCKET = "unix:///var/run/docker.sock"
BRIDGE = f"{NETWORK} bridge true"
INTERNAL = 'nic1="intnet"\ncableconnected1="on"\nintnet1="private name"\n'


@pytest.fixture(autouse=True)
def local_environment(monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)


def _create_mock_runner(*outputs):
    runner = AsyncMock()
    runner.run.side_effect = [
        CommandResult(0, stdout=item) if isinstance(item, str) else item
        for item in outputs
    ]
    return runner


def _vm(adapters=INTERNAL, state="running", ident=VM):
    return f'UUID="{ident}"\nVMState="{state}"\n' + adapters


def _container(binding="none", mode="private-network"):
    return f"{WEB} {mode} 1 {NETWORK} {binding}"


def _inspect(runner, provider="docker", ident=WEB):
    return asyncio.run(LabPower(runner).inspect_network(provider, ident))


@pytest.mark.parametrize("state", ["saved", "poweroff", "running"])
def test_vbox_internal_only_and_saved_state_are_independent(state):
    runner = _create_mock_runner(_vm(INTERNAL + 'nic2="none"\n', state, VM.upper()))
    result = _inspect(runner, "virtualbox", VM)
    assert result.network == "isolated" and result.reachability == "unreachable"
    assert result.saved == (state == "saved")
    assert "private name" not in result.network_detail
    runner.run.assert_awaited_once_with(
        ["VBoxManage", "showvminfo", VM, "--machinereadable"], timeout_seconds=8
    )


@pytest.mark.parametrize(
    "adapters,network,reachability",
    [
        ('nic1="none"', "disconnected", "unreachable"),
        ('nic1="bridged"\ncableconnected1="off"', "disconnected", "unreachable"),
        (INTERNAL + 'nic2="nat"\ncableconnected2="on"', "connected", "unknown"),
        ('nic1="hostonly"\ncableconnected1="on"', "connected", "unknown"),
        ('nic1="intnet"', "unknown", "unknown"),
        ('nic1="custom"\ncableconnected1="on"', "unknown", "unknown"),
        ("", "unknown", "unknown"),
    ],
)
def test_vbox_only_reports_what_adapter_metadata_supports(
    adapters, network, reachability
):
    runner = _create_mock_runner(_vm(adapters, "saved"))
    result = _inspect(runner, "virtualbox", VM)
    assert (result.network, result.reachability, result.saved) == (
        network,
        reachability,
        True,
    )


@pytest.mark.parametrize(
    "data",
    [
        _vm(ident=VM.replace("1", "2")),
        _vm() + 'nic1="bridged"',
        _vm() + 'VMState="saved"',
        pytest.param(_vm() + "X" * 65536, id="oversize"),
        'VMState="saved"\n' + INTERNAL,
        CommandResult(1, stderr="private path"),
        CommandResult(None, timed_out=True),
    ],
)
def test_vbox_incomplete_or_untrusted_metadata_is_unknown(data):
    assert _inspect(_create_mock_runner(data), "virtualbox", VM) == LabNetwork()


def test_only_machine_readable_vm_settings_use_a_larger_bounded_stdout(monkeypatch):
    payload = _vm(state="saved") + 'description="' + "x" * 9000 + '"'
    process = AsyncMock()
    process.returncode = 0
    process.communicate.return_value = payload.encode(), b"s" * 9000
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    monkeypatch.setattr(docker_command, "sanitized_subprocess_environment", lambda: {})
    monkeypatch.setattr(lab_power, "_windows_executable", lambda name: name)
    runtime = LabPower()
    result = asyncio.run(runtime.inspect_network("virtualbox", VM))
    assert result.network == "isolated" and result.saved
    assert len(result.network_detail) < 150
    with pytest.raises(LabPowerError, match="too large"):
        asyncio.run(runtime._run("VBoxManage", "list", "vms"))
    direct = asyncio.run(runtime._runner.run(["mock"], timeout_seconds=1))
    assert len(direct.stderr) == len(direct.stdout) == MAX_COMMAND_OUTPUT_CHARS
    process.communicate.return_value = b"x" * 65536 + payload.encode(), b""
    assert asyncio.run(runtime.inspect_network("virtualbox", VM)) == LabNetwork()


@pytest.mark.parametrize(
    "endpoint,extra,expected",
    [
        (PIPE, [], "unreachable"),
        ("npipe:////./pipe/docker_engine", ["true"], "unreachable"),
        ("npipe:////./pipe/docker_engine", ["false"], "unknown"),
        (SOCKET, [], "unknown"),
    ],
)
def test_private_docker_bridge_is_only_inaccessible_from_a_confirmed_desktop_host(
    endpoint, extra, expected
):
    runner = _create_mock_runner(endpoint, _container(), BRIDGE, *extra)
    result = _inspect(runner)
    assert (result.network, result.reachability) == ("isolated", expected)
    assert not result.saved and "private-network" not in result.network_detail
    context, container, network, *others = [
        call.args[0] for call in runner.run.await_args_list
    ]
    assert context[:3] == ["docker", "context", "inspect"]
    for cmd in (container, network, *others):
        assert cmd[:3] == ["docker", "--host", endpoint]
    assert (
        container[3:6] == ["container", "inspect", "--format"] and container[-1] == WEB
    )
    assert network[3:6] == ["network", "inspect", "--format"] and network[-1] == NETWORK
    assert ".Config.Env" not in container[-2]
    assert ".NetworkSettings.Ports" in container[-2]
    assert ".HostConfig.PortBindings" in container[-2]


@pytest.mark.parametrize(
    "output,extra,network,reachability",
    [
        (_container("bound"), [BRIDGE], "isolated", "unknown"),
        (_container("none bound"), [BRIDGE], "isolated", "unknown"),
        (_container(), [f"{NETWORK} bridge false"], "connected", "unknown"),
        (_container(), [f"{WEB} bridge true"], "unknown", "unknown"),
        (_container(), [f"{NETWORK} custom true"], "unknown", "unknown"),
        (_container(mode="none"), [], "disconnected", "unreachable"),
        (_container(mode="host"), [], "connected", "unknown"),
        (f"{WEB} custom 2 {NETWORK} {WEB} none", [], "unknown", "unknown"),
        (_container().replace(NETWORK, "--help"), [], "unknown", "unknown"),
        (_container().replace(WEB, NETWORK), [], "unknown", "unknown"),
        (CommandResult(1, stderr="private"), [], "unknown", "unknown"),
    ],
)
def test_docker_checks_binding_and_network_identity(
    output, extra, network, reachability
):
    runner = _create_mock_runner(PIPE, output, *extra)
    result = _inspect(runner)
    assert (result.network, result.reachability) == (network, reachability)
    assert "private" not in result.network_detail


def test_remote_or_invalid_diagnostics_never_reach_the_runner(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "ssh://elsewhere")
    runner = _create_mock_runner()
    for provider, ident in [
        ("docker", WEB),
        ("docker", "--help"),
        ("virtualbox", "name"),
        ("other", VM),
    ]:
        assert _inspect(runner, provider, ident) == LabNetwork()
    runner.run.assert_not_awaited()


def test_inspection_does_not_swallow_cancellation():
    with pytest.raises(asyncio.CancelledError):
        _inspect(_create_mock_runner(asyncio.CancelledError()))
