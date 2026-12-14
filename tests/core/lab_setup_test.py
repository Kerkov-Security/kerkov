"""Check the host-facing lifecycle with an argv recorder, never real images."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from kerkov.core import lab_images, lab_setup
from kerkov.core.docker_command import CommandResult
from kerkov.core.lab_images import DockerImage
from kerkov.core.lab_power import LabPowerError, MissingRuntime
from kerkov.core.lab_setup import Instance, LabRuntime
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine

VM = Machine("/entry/test,1/", "Example", "Linux", "OVA", "Enabled", [])
APP = Lab("test/app", "Demo", "demo", [], [])
LAB = Instance("e0b57b5b-4355-44a4-a66f-2e8f4489a15c")
VM_LINE = f'"{LAB.name}" {{{LAB.token}}}'
IMAGE = "docker.io/vulhub/demo:example"
DIGEST = "sha256:" + "3" * 64
NET = "a" * 64
CID = "b" * 64
SOCKET = "unix:///var/run/docker.sock"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(lab_setup, "uuid4", lambda: UUID(LAB.token))
    monkeypatch.setenv("DOCKER_HOST", SOCKET)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(
        lab_setup, "docker_image", AsyncMock(return_value=DockerImage(IMAGE))
    )
    monkeypatch.setattr(
        lab_setup, "vm_mirror", AsyncMock(return_value=("mirror", "sha1", "a" * 40))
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


async def _setup(host, entry, *, fail=False):
    async with host.provision(entry, lambda detail: None) as (lab, ident):
        assert lab == LAB and ident == (CID if entry is APP else LAB.token)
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
    assert "--internal" in commands[3] and "--publish" not in create
    assert "no-new-privileges=true" in create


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
    assert "--init" in create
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


@pytest.mark.parametrize("entry", [APP, VM])
def test_ineligible_catalog_entries_never_open_an_installer(entry):
    check = lab_setup.docker_image if entry is APP else lab_setup.vm_mirror
    check.side_effect = LabPowerError("Unsupported release")
    host = _host()
    with pytest.raises(LabPowerError, match="Unsupported release"):
        asyncio.run(_setup(host, entry))
    host._runner.run.assert_not_awaited()
    lab_setup.vm_disk.assert_not_called()


@pytest.mark.parametrize("entry,command", [(APP, "docker"), (VM, "VBoxManage")])
def test_one_setup_request_continues_through_install_and_start(
    entry, command, monkeypatch
):
    install = AsyncMock()
    monkeypatch.setattr(lab_setup, "install_runtime", install)
    if entry is APP:
        host = _host("20.10", IMAGE, DIGEST, NET, CID, "", "true " + LAB.address)
    else:
        host = _host("7.2.22", *([""] * 9), VM_LINE)
    results = host._runner.run.side_effect
    host._runner.run.side_effect = [MissingRuntime("missing"), *results]
    asyncio.run(_setup(host, entry))
    install.assert_awaited_once()
    assert install.await_args.args[0] == command
    commands = _commands(host)
    assert commands[0] == commands[1]
    if entry is APP:
        assert commands[2][-4:] == ["image", "pull", "--quiet", IMAGE]
        assert commands[-2][-2:] == ["start", CID]
    else:
        lab_setup.vm_disk.assert_awaited_once()
        assert commands[5][1] == "clonemedium"
        assert commands[-2][1] == "startvm"


@pytest.mark.parametrize("version", ["7.0.20r1", "7.1.2", "7.2.0r1"])
def test_vm_uses_a_new_machine_and_an_internal_network_with_a_dhcp_reservation(version):
    host = _host(version, *([""] * 9), VM_LINE)
    asyncio.run(_setup(host, VM))
    commands = _commands(host)
    assert commands[1][1] == "createvm" and LAB.token in commands[1]
    assert ("--platform-architecture=x86" in commands[1]) == (
        not version.startswith("7.0.")
    )
    assert "--mac-address1" in commands[2] and "--cable-connected1" in commands[2]
    assert not any("import" in cmd for cmd in commands)
    assert commands[2][1] == "modifyvm" and "intnet" in commands[2]
    assert not any(
        set(cmd) & {"nat", "bridged", "hostonly", "sharedfolder"} for cmd in commands
    )
    assert commands[6] == ["VBoxManage", "closemedium", "disk", commands[4][3]]
    assert commands[5][-1] == commands[4][4] == str(LAB.directory / "lab.vdi")
    dhcp = commands[8]
    assert dhcp[1:3] == ["dhcpserver", "add"]
    assert "--fixed-address=" + LAB.address in dhcp
    assert "--network=" + LAB.name in dhcp
    assert commands[9][1:] == ["startvm", LAB.token, "--type", "headless"]


def test_vm_registration_failure_removes_only_new_instance():
    host = _host("7.0.18", *([""] * 9), VM_LINE, VM_LINE, "", "", "")
    with pytest.raises(ValueError, match="conflict"):
        asyncio.run(_setup(host, VM, fail=True))
    power, unregister, remove = _commands(host)[-3:]
    assert power[1:] == ["controlvm", LAB.token, "poweroff"]
    assert unregister[1:] == ["unregistervm", LAB.token]
    assert remove[1:] == ["dhcpserver", "remove", "--network=" + LAB.name]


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
    source, target = commands[4][3:5]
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
        source, target = commands[4][3:5]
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
            asyncio.run(
                host.managed_change(
                    "virtualbox",
                    LAB.token,
                    LAB.token,
                    "remove",
                    discard_saved=confirmation,
                    save_removal=save,
                )
            )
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
    asyncio.run(
        host.managed_change(
            "virtualbox",
            LAB.token,
            LAB.token,
            "remove",
            discard_saved=True,
            save_removal=save,
        )
    )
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
        asyncio.run(
            host.managed_change(
                "virtualbox", LAB.token, LAB.token, "remove", discard_saved=True
            )
        )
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
        asyncio.run(
            host.managed_change(
                "virtualbox", LAB.token, LAB.token, "remove", discard_saved=True
            )
        )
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
        asyncio.run(
            host.managed_change(
                "virtualbox",
                LAB.token,
                LAB.token,
                "remove",
                discard_saved=True,
                save_removal=save,
            )
        )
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
    asyncio.run(host.managed_change("virtualbox", LAB.token, LAB.token, "remove"))
    assert other.read_bytes() == b"another user's data" and not disk.exists()
    assert not any("--delete" in cmd for cmd in _commands(host))


def _interrupt_vm_removal():
    LAB.directory.mkdir(parents=True)
    (LAB.directory / "lab.vdi").write_bytes(b"original")
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info(), "", CommandResult(1))
    save = AsyncMock()
    with pytest.raises(LabPowerError, match="private network"):
        asyncio.run(
            host.managed_change(
                "virtualbox", LAB.token, LAB.token, "remove", save_removal=save
            )
        )
    assert _commands(host)[-2][1:] == ["unregistervm", LAB.token]
    save.assert_awaited_once()
    return save.await_args.args[0]


def _retry_vm_removal(host, record):
    asyncio.run(
        host.managed_change(
            "virtualbox", LAB.token, LAB.token, "remove", vm_removal=record
        )
    )


def test_retry_after_unregister_removes_only_remaining_lab_resources():
    record = _interrupt_vm_removal()
    other = LAB.directory / "keep.vdi"
    other.write_bytes(b"keep")
    servers = (
        "NetworkName: other\nDhcpd IP: 192.0.2.1\n\n"
        f"NetworkName:    {LAB.name}\nDhcpd IP:       {LAB.subnet}.1\n"
    )
    host = _host("", "", servers, "", "", "", "")
    _retry_vm_removal(host, record)
    _retry_vm_removal(host, record)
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
        _retry_vm_removal(host, record)
    assert (LAB.directory / "lab.vdi").read_bytes() == b"original"
    assert all(cmd[1] in ("list", "getextradata") for cmd in _commands(host))


def test_vm_retry_preserves_a_replacement_disk():
    record = _interrupt_vm_removal()
    disk = LAB.directory / "lab.vdi"
    other = LAB.directory / "other.vdi"
    other.write_bytes(b"replaced")
    other.replace(disk)
    host = _host("", "")
    with pytest.raises(LabPowerError, match="original setup"):
        _retry_vm_removal(host, record)
    assert disk.read_bytes() == b"replaced"
    assert all(cmd[1] == "list" for cmd in _commands(host))


def test_vm_checkpoint_failure_prevents_unregister():
    host = _host(VM_LINE, "Value: " + LAB.token, "", _vm_info())
    with pytest.raises(OSError):
        asyncio.run(
            host.managed_change(
                "virtualbox",
                LAB.token,
                LAB.token,
                "remove",
                save_removal=AsyncMock(side_effect=OSError),
            )
        )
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
        asyncio.run(host.managed_change("virtualbox", LAB.token, LAB.token, "remove"))
    assert not any("unregistervm" in cmd for cmd in _commands(host))


def test_managed_vm_refuses_to_restart_after_network_change():
    host = _host(
        VM_LINE,
        "Value: " + LAB.token,
        "",
        f'nic1="intnet"\nintnet1="{LAB.name}"\nnic2="bridged"',
    )
    with pytest.raises(LabPowerError, match="original setup"):
        asyncio.run(host.managed_change("virtualbox", LAB.token, LAB.token, "start"))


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
