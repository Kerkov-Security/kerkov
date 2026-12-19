"""Check the host-facing lifecycle with an argv recorder, never real images."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest

from kerkov.core import lab_images, lab_setup
from kerkov.core.docker_command import CommandResult
from kerkov.core.lab_hostonly import host_subnet
from kerkov.core.lab_images import DockerImage
from kerkov.core.lab_power import LabPowerError
from kerkov.core.lab_setup import Instance, LabRuntime
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine

VM = Machine("/entry/test,1/", "Example", "Linux", "OVA", "Enabled", [])
APP = Lab("test/app", "Demo", "demo", [], [])
LAB = Instance("e0b57b5b-4355-44a4-a66f-2e8f4489a15c")
VM_LINE = f'"{LAB.name}" {{{LAB.token}}}'
HOST_VM = Instance(LAB.token, host_only=True)
SUBNET = host_subnet(LAB.token)
IFACE = "VirtualBox Host-Only Ethernet Adapter #2"
GUID = "786f6276-656e-4074-8000-0a0027000000"
NETWORK = "HostInterfaceNetworking-" + IFACE
ADAPTER = {"name": IFACE, "guid": GUID, "network": NETWORK}
MARKER = LAB.token + " " + json.dumps(ADAPTER)
CREATED = f"Interface '{IFACE}' was successfully created"
HOST_INFO = f"""Name:  {IFACE}
GUID: {GUID}
IPAddress:  {SUBNET[1]}
NetworkMask: {SUBNET.netmask}
VBoxNetworkName: {NETWORK}
"""
SERVER = f"""NetworkName: {NETWORK}
Dhcpd IP: {SUBNET[2]}
NetworkMask: {SUBNET.netmask}
Enabled: Yes
Individual Config:   MAC {LAB.mac}
    Fixed Address:   {HOST_VM.address}
"""
NIC = f"""UUID="{LAB.token}"
macaddress1="{LAB.mac}"
cableconnected1="on"
hostonlyadapter1="{IFACE}"
nic1="hostonly"
nic2="none"
"""
IMAGE = "docker.io/vulhub/demo:example"
DIGEST = "sha256:" + "3" * 64
NET = "a" * 64
CID = "b" * 64
SOCKET = "unix:///var/run/docker.sock"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(lab_setup, "sys", Mock(platform="win32"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lab_setup, "uuid4", lambda: UUID(LAB.token))
    monkeypatch.setenv("DOCKER_HOST", SOCKET)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(
        lab_setup, "docker_image", AsyncMock(return_value=DockerImage(IMAGE))
    )
    monkeypatch.setattr(
        lab_setup, "vm_disk", AsyncMock(return_value=tmp_path / "example.vmdk")
    )


def _host(*outputs):
    runner = AsyncMock()
    runner.run.side_effect = [
        value if isinstance(value, CommandResult) else CommandResult(0, stdout=value)
        for value in outputs
    ]
    return LabRuntime(runner)


def _commands(host):
    return [call.args[0] for call in host._runner.run.await_args_list]


def _change_vm(host, action, **options):
    asyncio.run(
        host.managed_change("virtualbox", LAB.token, LAB.token, action, **options)
    )


async def _setup(host, entry, *, fail=False):
    async with host.provision(entry, lambda detail: None) as (lab, ident):
        assert lab == (LAB if entry is APP else HOST_VM)
        assert ident == (CID if entry is APP else LAB.token)
        if fail:
            raise ValueError("conflict")


def test_container_uses_local_daemon_an_internal_network_and_no_published_ports():
    host = _host("20.10", IMAGE, DIGEST, NET, CID, "", "true " + LAB.address)
    asyncio.run(_setup(host, APP))
    commands = _commands(host)
    assert all(cmd[:3] == ["docker", "--host", SOCKET] for cmd in commands)
    assert commands[1][-1] == IMAGE
    assert "--internal" in commands[3] and commands[3][-1] == LAB.name
    create = commands[4]
    assert create.count("--init") == 1
    assert (
        create[-1] == DIGEST
        and LAB.address in create
        and "no-new-privileges=true" in create
    )
    assert not set(create) & {
        "--publish",
        "--volume",
        "--mount",
        "--privileged",
        "--device",
        "--env",
        "--pid",
    }
    assert commands[5][-2:] == ["start", CID]


@pytest.mark.parametrize("route", ["10.129.0.0/16", "10.129.1.0/24", "10.129.1.9"])
def test_docker_retries_overlapping_linux_routes_before_creating_the_bridge(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    lab_setup.sys.platform = "linux"
    conflict = UUID("61017b5b-4355-44a4-a66f-2e8f4489a15c")
    monkeypatch.setattr(
        lab_setup, "uuid4", Mock(side_effect=[conflict, UUID(LAB.token)])
    )
    routes = json.dumps(
        [{"dst": "default"}, {"dst": "0.0.0.0/0"}, {"dst": route, "table": 123}]
    )
    host = _host("20.10", IMAGE, DIGEST, routes, NET, CID, "", "true " + LAB.address)
    asyncio.run(_setup(host, APP))
    commands = _commands(host)
    assert commands[3] == ["ip", "-j", "-4", "route", "show", "table", "all"]
    assert commands[4][-3:] == ["--subnet", LAB.subnet + ".0/24", LAB.name]
    assert LAB.address in commands[5]


@pytest.mark.parametrize(
    "routes",
    [
        '[{"dst":"10.0.0.0/8"}]',
        '[{"dst":"invalid"}]',
        "[{}]",
        pytest.param("[]" + " " * (256 * 1024), id="truncated"),
        CommandResult(None, error="missing"),
    ],
)
def test_docker_skips_creation_if_no_safe_subnet_can_be_confirmed(
    routes: str | CommandResult,
) -> None:
    lab_setup.sys.platform = "linux"
    host = _host("20.10", IMAGE, DIGEST, routes)
    with pytest.raises(LabPowerError, match="routes|routing table"):
        asyncio.run(_setup(host, APP))
    assert not any("create" in cmd for cmd in _commands(host))


def test_container_sets_only_the_validated_timezone_on_creation(monkeypatch):
    manifest = b"""services:
  app:
    image: vulhub/demo:example
    environment:
      - TZ=Asia/Shanghai
    ports: ["8080:80"]
"""
    monkeypatch.setattr(lab_setup, "docker_image", lab_images.docker_image)
    monkeypatch.setattr(lab_images, "fetch_catalog", AsyncMock(return_value=manifest))
    host = _host("20.10", IMAGE, DIGEST, NET, CID, "", "true " + LAB.address)
    asyncio.run(_setup(host, APP))
    commands = _commands(host)
    assert [cmd for cmd in commands if "--env" in cmd] == [commands[4]]
    create = commands[4]
    assert create[-3:] == ["--env", "TZ=Asia/Shanghai", DIGEST]
    assert create.count("--env") == 1
    assert create[create.index("--expose") + 1] == "80/tcp"
    assert "8080:80" not in create
    assert "--internal" in commands[3] and "--publish" not in create
    assert "no-new-privileges=true" in create


def test_only_a_running_owned_internal_container_can_receive_a_bridge():
    network = f"{LAB.token} true {NET} {CID}"
    container = f"{LAB.token} /{LAB.name} {LAB.name} {LAB.name} running"
    endpoint = f"{CID} {LAB.name} 1 {NET} none|{LAB.address} 80/tcp 53/udp"
    detail = f"{NET} bridge true"
    valid = [network, container, endpoint, detail]
    result = asyncio.run(_host(*valid).container_network(LAB, CID))
    assert result.ports == (80,) and result.container_ip == LAB.address
    assert result.docker_host == SOCKET
    for index, changed in [
        (0, network.replace(LAB.token, "other")),
        (0, network.replace("true", "false")),
        (1, container.replace(LAB.token, "other")),
        (1, container.replace("running", "exited")),
        (2, endpoint.replace("none", "bound")),
        (2, endpoint.replace(LAB.address, "10.0.0.99")),
        (2, endpoint.replace(CID, NET)),
        (2, endpoint.replace(NET, CID)),
        (3, detail.replace("true", "false")),
    ]:
        responses = valid.copy()
        responses[index] = changed
        with pytest.raises(LabPowerError):
            asyncio.run(_host(*responses).container_network(LAB, CID))


def test_bridge_helper_uses_the_pinned_digest_on_the_verified_engine():
    host = _host(CommandResult(1), "downloaded", "cached")
    prefix = ["docker", "--host", SOCKET]
    for _ in range(2):
        asyncio.run(host.prepare_bridge(prefix))
    commands = _commands(host)
    assert all(
        cmd[:3] == prefix and cmd[-1] == lab_setup.BRIDGE_IMAGE for cmd in commands
    )
    assert [cmd[4] for cmd in commands] == ["inspect", "pull", "inspect"]


@pytest.mark.parametrize("jdk", [True, False])
def test_activemq_uses_init_and_only_adjusts_the_affected_jdk(jdk):
    image = "docker.io/vulhub/activemq:5.17.3"
    lab_setup.docker_image.return_value = DockerImage(image)
    info = DIGEST + (" jdk11.0.16" if jdk else "")
    host = _host("29", image, info, NET, CID, "", "true " + LAB.address)
    asyncio.run(_setup(host, APP))
    inspect, create = _commands(host)[2:5:2]
    assert 'eq . "JAVA_VERSION=11.0.16"' in inspect[-2]
    assert inspect[-1] == image and create[-1] == DIGEST
    assert create.count("--init") == 1
    assert ("--env" in create) is jdk
    if jdk:
        assert create[create.index("--env") + 1] == (
            "JAVA_TOOL_OPTIONS=-XX:-UseContainerSupport -XX:ActiveProcessorCount=2 -XX:MaxRAM=2g"
        )
    assert create[create.index("--cpus") + 1] == "2"
    assert create[create.index("--memory") + 1] == "2g"
    assert "no-new-privileges=true" in create and "--publish" not in create


@pytest.mark.parametrize("info", [DIGEST + " jdk11.0.16", DIGEST + " --privileged"])
def test_unexpected_docker_inspect_output_cannot_change_create_options(info):
    host = _host("29", IMAGE, info)
    with pytest.raises(LabPowerError, match="image ID"):
        asyncio.run(_setup(host, APP))
    assert _commands(host)[-1][-2:] == ["{{.Id}}", IMAGE]


@pytest.mark.parametrize("stage", ["network", "container"])
def test_cancel_during_allocation_waits_for_the_new_id_then_rolls_back(stage):
    async def scenario():
        host = _host()
        entered, release = asyncio.Event(), asyncio.Event()
        outputs = iter(["20.10", IMAGE, DIGEST, NET, CID, "", ""])

        async def respond(command, **kwargs):
            if command[3:5] == [stage, "create"]:
                entered.set()
                await release.wait()
            return CommandResult(0, stdout=next(outputs))

        host._runner.run.side_effect = respond
        task = asyncio.create_task(_setup(host, APP))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        commands = _commands(host)
        assert commands[-1][-3:] == ["network", "rm", NET]
        if stage == "container":
            assert commands[-2][-4:] == ["rm", "--force", "--volumes", CID]
        assert all("start" not in command for command in commands)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["conflict", "wrong_ip", "exited"])
def test_roll_back_new_container_if_registration_or_start_fails(failure):
    state = {
        "conflict": "true " + LAB.address,
        "wrong_ip": "true 192.0.2.2",
        "exited": "false ",
    }[failure]
    host = _host("20.10", IMAGE, DIGEST, NET, CID, "", state, "", "")
    with pytest.raises(
        ValueError, match="exited during startup" if failure == "exited" else None
    ):
        asyncio.run(_setup(host, APP, fail=failure == "conflict"))
    remove, network = _commands(host)[-2:]
    assert remove[-4:] == ["rm", "--force", "--volumes", CID]
    assert network[-3:] == ["network", "rm", NET]


def test_macos_refuses_vm_setup_before_running_virtualbox_or_downloading() -> None:
    lab_setup.sys.platform = "darwin"
    host = _host()
    with pytest.raises(LabPowerError, match="macOS"):
        asyncio.run(_setup(host, VM))
    assert isinstance(lab_setup.vm_disk, AsyncMock)
    lab_setup.vm_disk.assert_not_awaited()
    host._runner.run.assert_not_awaited()


def test_unavailable_runtimes_prevent_disk_downloads_and_image_pulls():
    for entry in (APP, VM):
        host = _host(CommandResult(None, error="missing"))
        with pytest.raises(LabPowerError, match="Install"):
            asyncio.run(_setup(host, entry))
        assert len(_commands(host)) == 1
    lab_setup.vm_disk.assert_not_called()


def test_broken_virtualbox_launcher_reports_a_runtime_failure_before_download():
    host = _host(CommandResult(127, stderr="private installation path"))
    with pytest.raises(LabPowerError, match="repair VirtualBox 7") as exc:
        asyncio.run(_setup(host, VM))
    assert "private" not in str(exc.value)
    lab_setup.vm_disk.assert_not_called()


def _vm_host(version="7.2.22", *, automatic_dhcp=False):
    host = _host()
    created = configured = False

    async def respond(command, **kwargs):
        nonlocal created, configured
        if command[1:3] == ["hostonlyif", "create"]:
            created = True
            return CommandResult(0, stdout=CREATED)
        if command[1:3] == ["list", "hostonlyifs"]:
            return CommandResult(0, stdout=HOST_INFO if created else "")
        if command[1:3] == ["list", "dhcpservers"]:
            exists = configured or (created and automatic_dhcp)
            return CommandResult(0, stdout=SERVER if exists else "")
        if command[1] == "dhcpserver":
            configured = True
        if command[1:3] == ["list", "runningvms"]:
            return CommandResult(0, stdout=VM_LINE)
        output = {"--version": version, "showvminfo": NIC}
        return CommandResult(0, stdout=output.get(command[1], ""))

    host._runner.run.side_effect = respond
    return host


@pytest.mark.parametrize("failure", [False, True])
def test_vm_download_is_staged_only_until_setup_finishes(failure):
    host = _vm_host()
    staged = []

    async def download(entry, directory, report):
        staged.append(directory)
        (directory / "archive.ova").write_bytes(b"image")
        if failure:
            raise LabPowerError("VM checksum mismatch")
        return directory / "disk.vmdk"

    lab_setup.vm_disk.side_effect = download
    if failure:
        with pytest.raises(LabPowerError, match="checksum"):
            asyncio.run(_setup(host, VM))
        assert not any("createvm" in cmd for cmd in _commands(host))
    else:
        asyncio.run(_setup(host, VM))
    assert not staged[0].exists()


@pytest.mark.parametrize("version", ["7.0.20r1", "7.1.2", "7.2.0r1"])
@pytest.mark.parametrize("automatic_dhcp", [True, False])
def test_vm_uses_a_new_host_only_network_and_dhcp_reservation(version, automatic_dhcp):
    host = _vm_host(version, automatic_dhcp=automatic_dhcp)
    asyncio.run(_setup(host, VM))
    commands = _commands(host)
    by_action = {cmd[1]: cmd for cmd in commands}
    create = by_action["createvm"]
    assert LAB.token in create
    assert ("--platform-architecture=x86" in create) == (not version.startswith("7.0."))
    modify = by_action["modifyvm"]
    assert "--mac-address1" in modify and "--cable-connected1" in modify
    assert "--host-only-adapter1" in modify and IFACE in modify and "hostonly" in modify
    assert not any(
        set(cmd) & {"nat", "bridged", "intnet", "sharedfolder", "import"}
        for cmd in commands
    )
    assert ["VBoxManage", "hostonlyif", "create"] in commands
    assert by_action["hostonlyif"][2:] == [
        "ipconfig",
        IFACE,
        f"--ip={SUBNET[1]}",
        "--netmask=255.255.255.224",
    ]
    assert by_action["setextradata"][-1] == MARKER
    assert by_action["closemedium"] == [
        "VBoxManage",
        "closemedium",
        "disk",
        by_action["clonemedium"][3],
    ]
    assert (
        by_action["storageattach"][-1]
        == by_action["clonemedium"][4]
        == str(LAB.directory / "lab.vdi")
    )
    dhcp = by_action["dhcpserver"]
    assert dhcp[2] == ("modify" if automatic_dhcp else "add")
    assert "--fixed-address=" + HOST_VM.address in dhcp
    assert "--mac-address=" + HOST_VM.mac in dhcp
    assert "--interface=" + IFACE in dhcp
    assert f"--server-ip={SUBNET[2]}" in dhcp
    assert by_action["startvm"][2:] == [LAB.token, "--type", "headless"]


def test_unrelated_dhcp_configuration_on_a_recycled_name_is_preserved():
    host = _vm_host()
    respond = host._runner.run.side_effect

    async def preexisting(command, **kwargs):
        if command[1:3] == ["list", "dhcpservers"]:
            return CommandResult(0, stdout=SERVER)
        return await respond(command, **kwargs)

    host._runner.run.side_effect = preexisting
    with pytest.raises(LabPowerError, match="already has a DHCP"):
        asyncio.run(_setup(host, VM))
    assert not any(cmd[1] in ("dhcpserver", "startvm") for cmd in _commands(host))
    assert ["VBoxManage", "hostonlyif", "remove", IFACE] in _commands(host)


def test_vm_registration_failure_removes_only_new_instance():
    host = _vm_host()
    with pytest.raises(ValueError, match="conflict"):
        asyncio.run(_setup(host, VM, fail=True))
    operations = [cmd[1:] for cmd in _commands(host) if cmd[1] != "list"]
    assert operations[-4:] == [
        ["controlvm", LAB.token, "poweroff"],
        ["unregistervm", LAB.token],
        ["dhcpserver", "remove", "--interface=" + IFACE],
        ["hostonlyif", "remove", IFACE],
    ]


@pytest.mark.parametrize("physical", [False, True])
def test_setup_avoids_current_host_only_and_physical_subnets(physical):
    host = _host("7.1.2", "" if physical else HOST_INFO, HOST_INFO if physical else "")
    with pytest.raises(LabPowerError, match="No free"):
        asyncio.run(_setup(host, VM))
    lab_setup.vm_disk.assert_not_called()
    assert _commands(host)[-1] == ["VBoxManage", "list", "bridgedifs"]


def test_setup_skips_the_default_virtualbox_subnet_and_accepts_windows_output(
    monkeypatch,
):
    other = "12cf889a-fc22-4bc8-93a8-60b8533f1ff6"
    first = UUID("e0b57b5b-4355-44a4-a66f-2e8f4489a100")
    tokens = iter((first, UUID(LAB.token)))
    monkeypatch.setattr(lab_setup, "uuid4", lambda: next(tokens))
    host = _vm_host()
    respond = host._runner.run.side_effect
    default = f"""Name: VirtualBox Host-Only Ethernet Adapter
GUID: {other}
IPAddress: 192.168.56.1
NetworkMask: 255.255.255.0
VBoxNetworkName: HostInterfaceNetworking-VirtualBox Host-Only Ethernet Adapter

"""

    async def windows(command, **kwargs):
        result = await respond(command, **kwargs)
        output = result.stdout
        if command[1:3] == ["list", "hostonlyifs"]:
            output = default + output
        if command[1:3] == ["list", "vms"]:
            output = f'"Other VM" {{{other}}}'
        if command[1:3] == ["showvminfo", other]:
            output = f'UUID="{other}"'
        return CommandResult(0, stdout=output.replace("\n", "\r\n"))

    host._runner.run.side_effect = windows
    asyncio.run(_setup(host, VM))
    assert not any(str(first) in cmd for cmd in _commands(host))


@pytest.mark.parametrize("step", ["create", "identify"])
def test_vm_cancel_during_adapter_creation_retires_the_new_interface(step):
    async def scenario():
        host = _vm_host()
        respond = host._runner.run.side_effect
        entered, release = asyncio.Event(), asyncio.Event()

        async def wait_for_create(command, **kwargs):
            result = await respond(command, **kwargs)
            if result.stdout == (CREATED if step == "create" else HOST_INFO):
                entered.set()
                await release.wait()
            return result

        host._runner.run.side_effect = wait_for_create
        task = asyncio.create_task(_setup(host, VM))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _commands(host)[-1] == ["VBoxManage", "hostonlyif", "remove", IFACE]
        assert not any("startvm" in cmd for cmd in _commands(host))

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["clonemedium", "storageattach"])
def test_failed_vm_setup_releases_staged_and_unattached_disks(failure):
    host = _host()

    async def respond(command, **kwargs):
        if command[1] == failure:
            return CommandResult(1)
        return CommandResult(0, stdout="7.2.22" if command[1] == "--version" else "")

    host._runner.run.side_effect = respond
    with pytest.raises(LabPowerError):
        asyncio.run(_setup(host, VM))
    commands = _commands(host)
    closed = [cmd[-1] for cmd in commands if cmd[1] == "closemedium"]
    source, target = next(cmd[3:5] for cmd in commands if cmd[1] == "clonemedium")
    assert closed == ([target, source] if failure == "storageattach" else [source])
    assert commands[-1] == ["VBoxManage", "unregistervm", LAB.token]
    assert not any("--delete" in cmd for cmd in commands)


def test_cancel_during_clone_settles_the_clone_before_releasing_media():
    async def scenario():
        host = _host()
        started, finish = asyncio.Event(), asyncio.Event()

        async def respond(command, **kwargs):
            if command[1] == "clonemedium":
                started.set()
                await finish.wait()
            return CommandResult(
                0, stdout="7.2.22" if command[1] == "--version" else ""
            )

        host._runner.run.side_effect = respond
        task = asyncio.create_task(_setup(host, VM))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert _commands(host)[-1][1] == "clonemedium"
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        commands = _commands(host)
        source, target = next(cmd[3:5] for cmd in commands if cmd[1] == "clonemedium")
        assert commands[-3:] == [
            ["VBoxManage", "closemedium", "disk", target],
            ["VBoxManage", "closemedium", "disk", source],
            ["VBoxManage", "unregistervm", LAB.token],
        ]

    asyncio.run(scenario())


def _vm_info(state="poweroff", **overrides):
    fields = {
        "UUID": LAB.token,
        "VMState": state,
        "CfgFile": LAB.directory / (LAB.name + ".vbox"),
        "SnapFldr": LAB.directory / "Snapshots",
        '"SATA-0-0"': LAB.directory / "lab.vdi",
    }
    if state == "saved":
        fields["VMStateFile"] = LAB.directory / "Snapshots" / "test.sav"
    fields.update(overrides)
    lines = []
    for key, value in fields.items():
        text = str(value)
        if key != "VMStateFile":
            text = text.replace("\\", "\\\\")
        lines.append(f'{key}="{text}"')
    return "\n".join(lines)


@pytest.fixture
def saved_vm():
    saved = LAB.directory / "Snapshots" / "test.sav"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(b"memory")
    (LAB.directory / "lab.vdi").write_bytes(b"disk")
    (LAB.directory / (LAB.name + ".vbox")).write_bytes(b"settings")
    return saved


def test_saved_vm_requires_confirmation_before_discard_or_checkpoint(saved_vm):
    for confirmation in (False, 1, "true"):
        host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info("saved"))
        save = AsyncMock()
        with pytest.raises(LabPowerError, match="confirm"):
            _change_vm(host, "remove", discard_saved=confirmation, save_removal=save)
        save.assert_not_awaited()
        assert saved_vm.read_bytes() == b"memory"
        assert _commands(host)[-1][1] == "showvminfo"


def test_confirmed_saved_vm_rechecks_ownership_and_state_before_checkpoint(saved_vm):
    host = _host()
    settings = LAB.directory / (LAB.name + ".vbox")
    save = AsyncMock()

    async def respond(command, **kwargs):
        if command[1] == "discardstate":
            save.assert_not_awaited()
            saved_vm.unlink()
            settings.write_bytes(b"updated")
        if command[1] == "unregistervm":
            save.assert_awaited_once()
        output = {
            "list": VM_LINE if command[2] == "vms" else "",
            "getextradata": "Value: " + LAB.token,
            "showvminfo": _vm_info("saved" if saved_vm.exists() else "poweroff"),
        }
        return CommandResult(0, stdout=output.get(command[1], ""))

    host._runner.run.side_effect = respond
    _change_vm(host, "remove", discard_saved=True, save_removal=save)
    commands = _commands(host)
    assert commands[4] == ["VBoxManage", "discardstate", LAB.token]
    assert [cmd[1] for cmd in commands[5:]] == [
        "list",
        "getextradata",
        "showvminfo",
        "unregistervm",
        "dhcpserver",
    ]
    assert not any("--delete" in cmd for cmd in commands)
    assert not settings.exists() and not (LAB.directory / "lab.vdi").exists()


@pytest.mark.parametrize(
    "overrides",
    [
        {"UUID": "another-vm"},
        {"VMState": "restoring"},
        {"VMStateFile": "state.sav"},
        {"VMStateFile": "/external/saved.sav"},
        {"CfgFile": "/external/guest.vbox"},
        {"SnapFldr": "/external/Snapshots"},
        {'"SATA-0-0"': "/external/differencing.vdi"},
        {"SnapshotUUID": "snapshot"},
        {"CurrentSnapshotName": "snapshot"},
    ],
)
def test_saved_vm_refuses_changed_configuration_before_discard(saved_vm, overrides):
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info("saved", **overrides))
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove", discard_saved=True)
    assert _commands(host)[-1][1] == "showvminfo"
    assert saved_vm.exists()


@pytest.mark.parametrize("kind", ["hardlink", "symlink", "snapshot", "wrong_extension"])
def test_saved_vm_refuses_untrusted_snapshot_files(saved_vm, tmp_path, kind):
    other = tmp_path / "external.sav"
    other.write_bytes(b"keep")
    if kind == "hardlink":
        saved_vm.unlink()
        saved_vm.hardlink_to(other)
    if kind == "symlink":
        saved_vm.unlink()
        try:
            saved_vm.symlink_to(other)
        except OSError:
            pytest.skip("Creating symlinks is unavailable on this host")
    if kind == "snapshot":
        (saved_vm.parent / "delta.vdi").write_bytes(b"delta")
    if kind == "wrong_extension":
        saved_vm = saved_vm.rename(saved_vm.with_suffix(".vdi"))
    config = _vm_info("saved", VMStateFile=saved_vm)
    host = _host(VM_LINE, "Value: " + LAB.token, "", config)
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove", discard_saved=True)
    assert _commands(host)[-1][1] == "showvminfo"
    assert saved_vm.exists() and other.read_bytes() == b"keep"


@pytest.mark.parametrize("failure", ["command", "owner", "state", "leftover"])
def test_failed_discard_keeps_vm_registered_and_ledger_intact(saved_vm, failure):
    host = _host(
        VM_LINE,
        "Value: " + LAB.token,
        "",
        _vm_info("saved"),
        CommandResult(1) if failure == "command" else "",
        VM_LINE,
        "Value: changed" if failure == "owner" else "Value: " + LAB.token,
        _vm_info("saved" if failure == "state" else "poweroff"),
    )
    save = AsyncMock()
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove", discard_saved=True, save_removal=save)
    save.assert_not_awaited()
    assert not any("unregistervm" in cmd for cmd in _commands(host))
    assert saved_vm.exists() and (LAB.directory / "lab.vdi").exists()


def test_virtualbox_will_not_remove_other_disks(tmp_path):
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info(), "", "")
    LAB.directory.mkdir(parents=True)
    other = LAB.directory / "keep.vdi"
    other.write_bytes(b"another user's data")
    disk = LAB.directory / "lab.vdi"
    disk.write_bytes(b"temporary")
    _change_vm(host, "remove")
    assert other.read_bytes() == b"another user's data" and not disk.exists()
    assert not any("--delete" in cmd for cmd in _commands(host))


def _interrupt_vm_removal():
    LAB.directory.mkdir(parents=True)
    (LAB.directory / "lab.vdi").write_bytes(b"original")
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info(), "", CommandResult(1))
    save = AsyncMock()
    with pytest.raises(LabPowerError, match="private network"):
        _change_vm(host, "remove", save_removal=save)
    assert _commands(host)[-2][1:] == ["unregistervm", LAB.token]
    save.assert_awaited_once()
    return save.await_args.args[0]


def test_retry_after_unregister_removes_only_remaining_lab_resources():
    record = _interrupt_vm_removal()
    other = LAB.directory / "keep.vdi"
    other.write_bytes(b"keep")
    servers = (
        "NetworkName: other\nDhcpd IP: 192.0.2.1\n\n"
        f"NetworkName:    {LAB.name}\nDhcpd IP:       {LAB.subnet}.1\n"
    )
    host = _host("", "", servers, "", "", "", "")
    _change_vm(host, "remove", vm_removal=record)
    _change_vm(host, "remove", vm_removal=record)
    commands = _commands(host)
    assert not any("unregistervm" in cmd for cmd in commands)
    assert [cmd[1:] for cmd in commands if "remove" in cmd] == [
        ["dhcpserver", "remove", "--network=" + LAB.name]
    ]
    assert list(LAB.directory.iterdir()) == [other]


@pytest.mark.parametrize(
    "outputs",
    [
        [VM_LINE.replace(LAB.token + "}", "374b24b3-0711-4a12-9fbf-1de61f386d1f}")],
        [VM_LINE, "Value: other"],
        ["", VM_LINE],
        ["", "", CommandResult(1)],
        ["", "", "unexpected format"],
        ["", "", f"NetworkName: {LAB.name}\nDhcpd IP: 192.0.2.5"],
    ],
)
def test_vm_retry_refuses_unverified_machine_or_network(outputs):
    record = _interrupt_vm_removal()
    host = _host(*outputs)
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove", vm_removal=record)
    assert (LAB.directory / "lab.vdi").read_bytes() == b"original"
    assert all(cmd[1] in ("list", "getextradata") for cmd in _commands(host))


def test_vm_retry_preserves_a_replacement_disk():
    record = _interrupt_vm_removal()
    disk = LAB.directory / "lab.vdi"
    other = LAB.directory / "other.vdi"
    other.write_bytes(b"replaced")
    other.replace(disk)
    host = _host("", "")
    save = AsyncMock()
    with pytest.raises(LabPowerError, match="original setup"):
        _change_vm(host, "remove", vm_removal=record, save_removal=save)
    save.assert_not_awaited()
    assert disk.read_bytes() == b"replaced"
    assert all(cmd[1] == "list" for cmd in _commands(host))


def test_vm_checkpoint_failure_prevents_unregister():
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info())
    with pytest.raises(OSError):
        _change_vm(host, "remove", save_removal=AsyncMock(side_effect=OSError))
    assert not any("unregistervm" in cmd for cmd in _commands(host))


@pytest.mark.parametrize(
    "outputs",
    [
        [VM_LINE, "Value: other"],
        [VM_LINE, "Value: " + LAB.token, VM_LINE],
        [VM_LINE.replace(LAB.name, "different")],
    ],
)
def test_remove_refuses_mismatched_or_running_vms(outputs):
    host = _host(*outputs)
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove")
    assert not any("unregistervm" in cmd for cmd in _commands(host))


def test_managed_vm_refuses_to_restart_after_network_change():
    host = _host(
        VM_LINE,
        "Value: " + LAB.token,
        "",
        f'nic1="intnet"\nintnet1="{LAB.name}"\nnic2="bridged"',
    )
    with pytest.raises(LabPowerError, match="original setup"):
        _change_vm(host, "start")


@pytest.mark.parametrize(
    "config,iface,dhcp",
    [
        (NIC.replace('nic2="none"', 'nic2="bridged"'), HOST_INFO, SERVER),
        (NIC.replace(IFACE, "other"), HOST_INFO, SERVER),
        (NIC, HOST_INFO.replace(GUID, LAB.token), SERVER),
        (
            NIC,
            HOST_INFO + HOST_INFO.replace(IFACE, "overlap").replace(GUID, LAB.token),
            SERVER,
        ),
        (NIC, HOST_INFO.replace(str(SUBNET[1]), "192.0.2.2"), SERVER),
        (NIC, HOST_INFO, SERVER.replace(HOST_VM.address, "192.0.2.1")),
        (NIC, HOST_INFO, SERVER.replace(LAB.mac, "000000000000")),
        (NIC, HOST_INFO, ""),
    ],
)
def test_host_only_vm_restart_rejects_changed_network(config, iface, dhcp):
    host = _host(VM_LINE, "Value: " + MARKER, "", config, iface, dhcp)
    with pytest.raises(LabPowerError, match="host-only network"):
        _change_vm(host, "start")
    assert not any("startvm" in cmd for cmd in _commands(host))


def test_restart_reuses_the_verified_or_legacy_network():
    for marker, checks in [
        (MARKER, [NIC, HOST_INFO, SERVER, VM_LINE]),
        (LAB.token, [f'nic1="intnet"\nintnet1="{LAB.name}"']),
    ]:
        host = _host(VM_LINE, "Value: " + marker + "\r\n", "", *checks, "")
        _change_vm(host, "start")
        assert _commands(host)[-1][1:] == ["startvm", LAB.token, "--type", "headless"]
        assert all(
            cmd[1] not in ("modifyvm", "hostonlyif", "dhcpserver")
            for cmd in _commands(host)
        )


def test_stop_only_signals_the_owned_running_vm():
    host = _host(VM_LINE, "Value: " + MARKER, VM_LINE, "")
    _change_vm(host, "stop")
    assert _commands(host)[-1][1:] == ["controlvm", LAB.token, "acpipowerbutton"]
    stopped = _host(VM_LINE, "Value: " + MARKER, "")
    _change_vm(stopped, "stop")
    assert not any("controlvm" in cmd for cmd in _commands(stopped))


@pytest.mark.parametrize(
    "action,state,expected",
    [
        ("start", "exited", ["start", CID]),
        ("stop", "running", ["stop", "-t", "10", CID]),
        ("start", "running", []),
        ("stop", "exited", []),
    ],
)
def test_container_power_only_changes_an_owned_lab_when_needed(action, state, expected):
    host = _host(
        f"{LAB.token} true {NET}",
        f"{LAB.token} /{LAB.name} {LAB.name} {LAB.name} {state}",
        "",
    )
    asyncio.run(host.managed_change("docker", CID, LAB.token, action))
    assert len(_commands(host)) == 2 + bool(expected)
    if expected:
        assert _commands(host)[-1] == [
            "docker",
            "--host",
            SOCKET,
            "container",
            *expected,
        ]


def _host_vm_info():
    return _vm_info(
        nic1="hostonly",
        hostonlyadapter1=IFACE,
        macaddress1=LAB.mac,
        cableconnected1="on",
    )


def test_remove_does_not_unregister_vm_if_another_guest_uses_its_host_only_adapter():
    other = "12cf889a-fc22-4bc8-93a8-60b8533f1ff6"
    host = _host(
        VM_LINE,
        "Value: " + MARKER,
        "",
        _host_vm_info(),
        HOST_INFO,
        SERVER,
        VM_LINE + f'\n"Other" {{{other}}}',
        f'UUID="{other}"\nhostonlyadapter2="{IFACE}"',
    )
    with pytest.raises(LabPowerError, match="Another VM"):
        _change_vm(host, "remove")
    assert not any("unregistervm" in cmd or "remove" in cmd for cmd in _commands(host))


def test_removal_checkpoint_preserves_adapter_identity_and_retries_partial_cleanup():
    host = _host(
        VM_LINE,
        "Value: " + MARKER,
        "",
        _host_vm_info(),
        HOST_INFO,
        SERVER,
        VM_LINE,
        "",
        HOST_INFO,
        SERVER,
        "",
        "",
        CommandResult(1),
    )
    save = AsyncMock()
    with pytest.raises(LabPowerError):
        _change_vm(host, "remove", save_removal=save)
    record = save.await_args.args[0]
    assert json.loads(record)["adapter"] == ADAPTER
    assert _commands(host)[-2:] == [
        ["VBoxManage", "dhcpserver", "remove", "--interface=" + IFACE],
        ["VBoxManage", "hostonlyif", "remove", IFACE],
    ]
    stale = _host("", "", HOST_INFO.replace(GUID, LAB.token), "")
    with pytest.raises(LabPowerError):
        _change_vm(stale, "remove", vm_removal=record)
    assert not any("remove" in cmd for cmd in _commands(stale))
    retry = _host("", "", HOST_INFO, "", "", "")
    _change_vm(retry, "remove", vm_removal=record)
    assert [cmd for cmd in _commands(retry) if "remove" in cmd] == [
        ["VBoxManage", "hostonlyif", "remove", IFACE]
    ]
    absent = _host("", "", "", "")
    _change_vm(absent, "remove", vm_removal=record)
    assert not any("remove" in cmd for cmd in _commands(absent))


@pytest.mark.parametrize("state", ["running", "exited", "changed"])
def test_remove_checks_container_marker_network_and_power_state(state):
    name = LAB.name if state != "changed" else "different"
    host = _host(
        CID,
        f"{LAB.token} true {NET}",
        f"{LAB.token} /{name} {LAB.name} {LAB.name} {state}",
        "",
        "",
    )
    if state == "exited":
        asyncio.run(host.managed_change("docker", CID, LAB.token, "remove"))
        assert _commands(host)[-2][-4:] == ["container", "rm", "--volumes", CID]
        assert _commands(host)[-1][-3:] == ["network", "rm", NET]
    else:
        with pytest.raises(LabPowerError):
            asyncio.run(host.managed_change("docker", CID, LAB.token, "remove"))
        assert len(_commands(host)) == 3


def test_remove_does_not_touch_a_lab_when_another_endpoint_is_connected():
    other = "d" * 64
    host = _host(CID, f"{LAB.token} true {NET} {CID} {other}")
    with pytest.raises(LabPowerError, match="Another container"):
        asyncio.run(host.managed_change("docker", CID, LAB.token, "remove"))
    assert all("rm" not in cmd for cmd in _commands(host))


def test_retry_after_docker_removes_container_but_keeps_network():
    host = _host(
        CID,
        f"{LAB.token} true {NET}",
        f"{LAB.token} /{LAB.name} {LAB.name} {LAB.name} exited",
        "",
        CommandResult(1),
        "",
        NET,
        f"{LAB.token} true {NET}",
        "",
        "",
        "",
    )

    def remove():
        asyncio.run(host.managed_change("docker", CID, LAB.token, "remove"))

    with pytest.raises(LabPowerError, match="retry removal"):
        remove()
    remove()
    remove()
    commands = _commands(host)
    assert sum(cmd[3:5] == ["container", "rm"] for cmd in commands) == 1
    assert sum(cmd[-3:] == ["network", "rm", NET] for cmd in commands) == 2
    assert commands[-1][3:5] == ["network", "ls"]


@pytest.mark.parametrize(
    "outputs",
    [
        [CommandResult(1)],
        ["", CommandResult(1)],
        ["", NET, "other true " + NET],
        ["", NET, LAB.token + " false " + NET],
        ["", NET, LAB.token + " true " + NET + " other"],
    ],
)
def test_retry_never_deletes_unverified_or_shared_networks(outputs):
    host = _host(*outputs)
    with pytest.raises(LabPowerError):
        asyncio.run(host.managed_change("docker", CID, LAB.token, "remove"))
    assert not any("rm" in cmd for cmd in _commands(host))
