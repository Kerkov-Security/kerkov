"""Prepare disposable local labs on private networks for the web operator."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass
from ipaddress import IPv4Network
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, TypeVar
from uuid import UUID, uuid4

from kerkov.core.lab_bridge import BRIDGE_IMAGE
from kerkov.core.lab_diagnostics import LabNetwork, docker_network
from kerkov.core.lab_hostonly import (
    HostAdapter,
    host_subnet,
    interfaces,
    occupied_networks,
    servers,
)
from kerkov.core.lab_images import (
    Progress,
    catalog_tag,
    docker_image,
    vm_disk,
)
from kerkov.core.lab_power import (
    _DOCKER_ID,
    _VM_ID,
    OWNER,
    LabPower,
    LabPowerError,
)
from kerkov.core.private_files import prepare_private_data_dir
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine as Release

NOT_OWNED = "This machine no longer matches the original setup. Check it locally."
STOP_FIRST = "Stop the lab before removing it."
CHECK_SNAPSHOTS = (
    "Review the VM's snapshots and saved state in VirtualBox before removing it."
)
VBOX = "VBoxManage"
_Allocation = TypeVar("_Allocation")


def _private_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and not getattr(info, "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


@dataclass(frozen=True)
class Instance:
    """Host names and reservations are derived only from a server-generated UUID."""

    token: str
    host_only: bool = False

    def __post_init__(self) -> None:
        if not _VM_ID.fullmatch(self.token) or UUID(self.token).version != 4:
            raise LabPowerError(NOT_OWNED)

    @property
    def name(self) -> str:
        return "kerkov-lab-" + self.token

    @property
    def subnet(self) -> str:
        raw = UUID(self.token).bytes
        return f"10.{32 + raw[0] % 192}.{raw[1]}"

    @property
    def address(self) -> str:
        if self.host_only:
            return str(host_subnet(self.token)[3])
        return self.subnet + ".3"

    @property
    def mac(self) -> str:
        return "080027" + UUID(self.token).hex[-6:].upper()

    @property
    def directory(self) -> Path:
        return Path.home() / ".kerkov" / "labs" / self.name

    def vm_files(
        self, expected: dict[str, list[int]] | None = None
    ) -> dict[str, list[int]]:
        """Identify only the disk and settings at their original local paths."""
        folder = self.directory
        if folder.resolve() != folder:
            raise LabPowerError(NOT_OWNED)
        files = {}
        for name in ("lab.vdi", self.name + ".vbox", self.name + ".vbox-prev"):
            try:
                info = (folder / name).lstat()
            except FileNotFoundError:
                continue
            if not _private_file(info):
                raise LabPowerError(NOT_OWNED)
            stamp = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]
            if expected is not None and expected.get(name) != stamp:
                raise LabPowerError(NOT_OWNED)
            files[name] = stamp
        return files

    def check_snapshots(self, saved: Path | None) -> None:
        """Only VirtualBox may discard the single verified state file."""
        folder = self.directory / "Snapshots"
        if self.directory.resolve() != self.directory:
            raise LabPowerError(NOT_OWNED)
        try:
            info = folder.lstat()
        except FileNotFoundError:
            if saved is None:
                return
            raise LabPowerError(CHECK_SNAPSHOTS) from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or folder.resolve() != folder
            or any(child != saved for child in folder.iterdir())
        ):
            raise LabPowerError(CHECK_SNAPSHOTS)
        if saved is not None and (
            saved.parent != folder
            or not re.fullmatch(r"[A-Za-z0-9_{][A-Za-z0-9_.{}-]*\.sav", saved.name)
            or not _private_file(saved.lstat())
            or saved.resolve() != saved
            or not {"lab.vdi", self.name + ".vbox"} <= self.vm_files().keys()
        ):
            raise LabPowerError(CHECK_SNAPSHOTS)

    def remove_vm_files(self, expected: dict[str, list[int]]) -> None:
        folder = self.directory
        for name in self.vm_files(expected):
            (folder / name).unlink()
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()


@asynccontextmanager
async def _allocating(
    operation: Coroutine[Any, Any, _Allocation],
) -> AsyncIterator[_Allocation]:
    """Record the identity of a new host resource before honoring cancellation."""
    task = asyncio.create_task(operation)
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        # The daemon can finish creating a machine after the CLI exits.
        # Give the caller its ID so the outer rollback can remove it.
        yield await task
        raise
    else:
        yield result


class LabRuntime(LabPower):
    """Keep setup rollback active until the inventory and link commit together."""

    def _creating(
        self, *args: str, timeout: int = 30
    ) -> AbstractAsyncContextManager[str]:
        return _allocating(self._run(*args, timeout=timeout))

    @asynccontextmanager
    async def provision(
        self, entry: Lab | Release, report: Progress
    ) -> AsyncIterator[tuple[Instance, str]]:
        catalog_tag(entry)
        if isinstance(entry, Lab):
            async with self._container(entry, report) as container:
                yield container
        else:
            async with self._vm(entry, report) as lab:
                yield lab, lab.token

    async def _inspect_image(
        self, prefix: list[str], image: str
    ) -> tuple[str, list[str]]:
        """Pin the image and select only built-in compatibility options."""
        fmt = "{{.Id}}"
        options = []
        activemq = image == "docker.io/vulhub/activemq:5.17.3"
        if activemq:
            fmt += (
                '{{range .Config.Env}}{{if eq . "JAVA_VERSION=11.0.16"}}'
                " jdk11.0.16{{end}}{{end}}"
            )
        info = (
            await self._run(*prefix, "image", "inspect", "--format", fmt, image)
        ).strip()
        if activemq and info.endswith(" jdk11.0.16"):
            info = info.removesuffix(" jdk11.0.16")
            # JDK-8287073 crashes this JVM during cgroup v2 discovery. Match
            # the JVM's sizing to the limits still enforced by Docker below.
            options.extend(
                [
                    "--env",
                    "JAVA_TOOL_OPTIONS=-XX:-UseContainerSupport -XX:ActiveProcessorCount=2 -XX:MaxRAM=2g",
                ]
            )
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", info):
            raise LabPowerError("Docker did not return a valid image ID.")
        return info, options

    async def _docker_instance(self) -> Instance:
        """Avoid masking existing Linux routes when Docker adds a bridge route."""
        if sys.platform != "linux":
            return Instance(str(uuid4()))
        output = await self._run("ip", "-j", "-4", "route", "show", "table", "all")
        try:
            routes = json.loads(output)
            if not isinstance(routes, list):
                raise ValueError
            occupied = {
                IPv4Network(route["dst"])
                for route in routes
                if route["dst"] != "default"
            }
        except (ValueError, KeyError, TypeError):
            raise LabPowerError("Could not confirm the Linux IPv4 routes.") from None
        occupied.discard(IPv4Network("0.0.0.0/0"))
        for _ in range(256):
            lab = Instance(str(uuid4()))
            subnet = IPv4Network(lab.subnet + ".0/24")
            if not any(subnet.overlaps(net) for net in occupied):
                return lab
        raise LabPowerError("No free Docker lab subnet. Review local routes.")

    @asynccontextmanager
    async def _container(
        self, entry: Lab, report: Progress
    ) -> AsyncIterator[tuple[Instance, str]]:
        image = await docker_image(entry)
        prefix = await self.local_docker()
        await self.check_docker(prefix)
        report("Pulling the lab image into Docker…")
        await self._run(
            *prefix, "image", "pull", "--quiet", image.reference, timeout=900
        )
        digest, options = await self._inspect_image(prefix, image.reference)
        for port in image.ports:
            options.extend(["--expose", f"{port}/tcp"])
        if image.timezone is not None:
            options.extend(["--env", f"TZ={image.timezone}"])
        lab = await self._docker_instance()
        report("Creating an internal network and starting the container…")
        network = ident = ""
        try:
            async with self._creating(
                *prefix,
                "network",
                "create",
                "--internal",
                "--driver",
                "bridge",
                "--label",
                f"{OWNER}={lab.token}",
                "--subnet",
                lab.subnet + ".0/24",
                lab.name,
                timeout=30,
            ) as output:
                network = output.strip()
            if not _DOCKER_ID.fullmatch(network):
                raise LabPowerError("Docker did not return a valid network ID.")
            async with self._creating(
                *prefix,
                "container",
                "create",
                "--init",
                "--name",
                lab.name,
                "--label",
                f"{OWNER}={lab.token}",
                "--network",
                lab.name,
                "--ip",
                lab.address,
                "--security-opt",
                "no-new-privileges=true",
                "--cap-drop",
                "NET_RAW",
                "--pids-limit",
                "512",
                "--memory",
                "2g",
                "--cpus",
                "2",
                "--restart",
                "no",
                "--pull",
                "never",
                *options,
                digest,
                timeout=60,
            ) as output:
                ident = output.strip()
            if not _DOCKER_ID.fullmatch(ident):
                raise LabPowerError("Docker did not return a valid container ID.")
            await self._run(*prefix, "container", "start", ident, timeout=30)
            address = await self._run(
                *prefix,
                "container",
                "inspect",
                "--format",
                "{{.State.Running}} {{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                ident,
            )
            if address.startswith("false "):
                raise LabPowerError(
                    "The container exited during startup. Check image compatibility with the Docker host."
                )
            if address.strip() != "true " + lab.address:
                raise LabPowerError(
                    "Docker could not confirm the container's private IP address."
                )
            yield lab, ident
        except BaseException:
            # Only this fresh operation may roll back a running machine.
            try:
                if _DOCKER_ID.fullmatch(ident):
                    await self._run(
                        *prefix,
                        "container",
                        "rm",
                        "--force",
                        "--volumes",
                        ident,
                        timeout=30,
                    )
            finally:
                if _DOCKER_ID.fullmatch(network):
                    await self._run(*prefix, "network", "rm", network)
            raise

    async def _new_vm(self, lab: Instance, disk: Path) -> None:
        await self._run(
            VBOX,
            "modifyvm",
            lab.token,
            "--memory",
            "2048",
            "--cpus",
            "2",
            "--ioapic",
            "on",
            "--boot1",
            "disk",
            "--nic1",
            "none",
            "--graphicscontroller",
            "vmsvga",
        )
        await self._run(
            VBOX,
            "storagectl",
            lab.token,
            "--name",
            "SATA",
            "--add",
            "sata",
            "--controller",
            "IntelAhci",
        )
        target = lab.directory / "lab.vdi"
        if target.resolve() != target or target.exists():
            raise LabPowerError("The private disk path is unavailable.")
        # VBoxSVC registers the source by UUID. Leaving it registered when the
        # staging directory disappears blocks another setup of the same release.
        unattached = False
        try:
            async with self._creating(
                VBOX,
                "clonemedium",
                "disk",
                str(disk),
                str(target),
                "--format",
                "VDI",
                timeout=900,
            ):
                unattached = True
            async with self._creating(
                VBOX,
                "storageattach",
                lab.token,
                "--storagectl",
                "SATA",
                "--port",
                "0",
                "--device",
                "0",
                "--type",
                "hdd",
                "--medium",
                str(target),
            ):
                unattached = False
        finally:
            try:
                # Unregistering the VM releases only disks already attached.
                if unattached:
                    await self._run(VBOX, "closemedium", "disk", str(target))
            finally:
                await self._run(VBOX, "closemedium", "disk", str(disk))

    @asynccontextmanager
    async def _vm(self, entry: Release, report: Progress) -> AsyncIterator[Instance]:
        if sys.platform == "darwin":
            raise LabPowerError(
                "Automatic VM setup requires VirtualBox 7 host-only adapters on Linux or Windows. "
                "This setup is unavailable on macOS."
            )
        if entry.dhcp.lower() in ("no", "disabled", "off"):
            raise LabPowerError("Automatic setup requires a VM that supports DHCP.")
        version = re.match(r"7\.(\d+)\.", await self._run(VBOX, "--version"))
        if not version:
            raise LabPowerError("Automatic VM setup requires VirtualBox 7.")
        # createvm acquired a platform selector in 7.1. Version 7.0 rejects it.
        platform_args = ["--platform-architecture=x86"] if int(version[1]) >= 1 else []
        occupied = await occupied_networks(self, await interfaces(self))
        for _ in range(256):
            lab = Instance(str(uuid4()), host_only=True)
            if not any(host_subnet(lab.token).overlaps(net) for net in occupied):
                break
        else:
            raise LabPowerError(
                "No free VirtualBox host-only subnet. Review local networks."
            )
        root = lab.directory.parent
        prepare_private_data_dir(root)
        if lab.directory.exists() or root.resolve() != root:
            raise LabPowerError("The local lab directory is unavailable.")
        registered = started = False
        adapter = None
        try:
            with TemporaryDirectory(dir=root) as staging:
                disk = await vm_disk(entry, Path(staging), report)
                report("Creating the VirtualBox VM…")
                async with self._creating(
                    VBOX,
                    "createvm",
                    "--name",
                    lab.name,
                    *platform_args,
                    "--uuid",
                    lab.token,
                    "--ostype",
                    "Linux_64",
                    "--basefolder",
                    str(root),
                    "--register",
                ):
                    registered = True
                await self._new_vm(lab, disk)
            report("Connecting the VM to a dedicated host-only adapter…")
            async with _allocating(HostAdapter.create(self, lab)) as fresh:
                adapter = fresh
            await adapter.configure(self, lab)
            marker = lab.token + " " + json.dumps(asdict(adapter))
            await self._run(VBOX, "setextradata", lab.token, OWNER, marker)
            config = await self._run(VBOX, "showvminfo", lab.token, "--machinereadable")
            await adapter.verify(self, lab, config)
            report("Starting the VM on its host-only network…")
            async with self._creating(
                VBOX, "startvm", lab.token, "--type", "headless", timeout=60
            ):
                started = True
            if lab.token not in await self._vms("runningvms"):
                raise LabPowerError("VirtualBox could not confirm startup.")
            yield lab
        except BaseException:
            if registered:
                if started and lab.token in await self._vms("runningvms"):
                    await self._run(
                        VBOX, "controlvm", lab.token, "poweroff", timeout=30
                    )
                await self._discard_vm(lab, adapter=adapter, rollback=True)
            raise

    async def _discard_vm(
        self,
        lab: Instance,
        *,
        adapter: HostAdapter | None,
        rollback: bool = False,
        registered: bool = True,
        vm_removal: str | None = None,
        save_removal: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        # Never pass --delete to unregistervm. A user might have attached
        # additional media since setup. Only retire our own disk and settings.
        expected = None
        if vm_removal is not None:
            try:
                record = json.loads(vm_removal)
            except (ValueError, TypeError):
                raise LabPowerError(NOT_OWNED) from None
            if (
                not isinstance(record, dict)
                or record.get("token") != lab.token
                or not isinstance(record.get("files"), dict)
            ):
                raise LabPowerError(NOT_OWNED)
            saved = (
                HostAdapter.from_record(record["adapter"])
                if "adapter" in record
                else None
            )
            if registered and saved != adapter:
                raise LabPowerError(NOT_OWNED)
            adapter = saved
            expected = record["files"]
        elif not registered:
            raise LabPowerError(NOT_OWNED)
        # VirtualBox can rewrite settings after a failed unregister. Refresh the
        # checkpoint only while we can still verify the registered VM's owner.
        if registered and save_removal is not None:
            files = await asyncio.to_thread(lab.vm_files)
            checkpoint = {"token": lab.token, "files": files}
            if adapter:
                checkpoint["adapter"] = asdict(adapter)
            await save_removal(json.dumps(checkpoint))
        else:
            files = await asyncio.to_thread(lab.vm_files, expected)
        if registered:
            await self._run(VBOX, "unregistervm", lab.token, timeout=30)
        if adapter:
            await adapter.remove(self, lab, rollback=rollback)
        elif not rollback and (registered or await self._has_lab_dhcp(lab)):
            try:
                await self._run(VBOX, "dhcpserver", "remove", "--network=" + lab.name)
            except LabPowerError:
                raise LabPowerError(
                    "VirtualBox did not confirm removal of the private network. "
                    "Check its DHCP server and retry removal in My Labs."
                ) from None
        await asyncio.to_thread(lab.remove_vm_files, files)

    async def _has_lab_dhcp(self, lab: Instance) -> bool:
        block = (await servers(self)).get(lab.name)
        if block is None:
            return False
        server = re.search(r"^Dhcpd IP:\s*(\S+)", block, re.M)
        if not server or server[1] != lab.subnet + ".1":
            raise LabPowerError(NOT_OWNED)
        return True

    async def _check_vm(
        self, lab: Instance, ident: str, *, allow_absent: bool = False
    ) -> tuple[bool, HostAdapter | None]:
        if ident != lab.token:
            raise LabPowerError(NOT_OWNED)
        registered = await self._vms("vms")
        if (
            allow_absent
            and ident not in registered
            and lab.name not in registered.values()
        ):
            return False, None
        if registered.get(ident) != lab.name:
            raise LabPowerError(NOT_OWNED)
        value = await self._run(VBOX, "getextradata", ident, OWNER)
        prefix = "Value: " + lab.token
        if value.strip() == prefix:
            return True, None
        if not value.startswith(prefix + " "):
            raise LabPowerError(NOT_OWNED)
        try:
            adapter = HostAdapter.from_record(json.loads(value[len(prefix) :]))
        except ValueError:
            raise LabPowerError(NOT_OWNED) from None
        return True, adapter

    async def _vm_saved_state(self, lab: Instance, adapter: HostAdapter | None) -> bool:
        config = await self._run(VBOX, "showvminfo", lab.token, "--machinereadable")
        if adapter:
            await adapter.verify(self, lab, config)
        paths = {
            "CfgFile": lab.directory / (lab.name + ".vbox"),
            "SnapFldr": lab.directory / "Snapshots",
            "SATA-0-0": lab.directory / "lab.vdi",
        }
        fields = {}
        for line in config.splitlines():
            key, _, value = line.partition("=")
            key = key.strip('"')
            if key.startswith(("SnapshotName", "SnapshotUUID", "CurrentSnapshot")):
                raise LabPowerError(CHECK_SNAPSHOTS)
            if key not in paths and key not in ("UUID", "VMState", "VMStateFile"):
                continue
            if key in fields or not re.fullmatch(r'"[^"]+"', value):
                raise LabPowerError(NOT_OWNED)
            fields[key] = value[1:-1]
        if fields.get("UUID", "").lower() != lab.token or any(
            Path(fields.get(key, "")) != expected for key, expected in paths.items()
        ):
            raise LabPowerError(NOT_OWNED)
        state = fields.get("VMState")
        if state not in ("saved", "poweroff"):
            raise LabPowerError(STOP_FIRST)
        saved = fields.get("VMStateFile")
        if (state == "saved") != bool(saved):
            raise LabPowerError(CHECK_SNAPSHOTS)
        try:
            await asyncio.to_thread(lab.check_snapshots, Path(saved) if saved else None)
        except (OSError, RuntimeError):
            raise LabPowerError(CHECK_SNAPSHOTS) from None
        return state == "saved"

    async def _check_container(
        self, lab: Instance, ident: str, *, removing: bool = False
    ) -> tuple[list[str], str, str]:
        if not _DOCKER_ID.fullmatch(ident):
            raise LabPowerError(NOT_OWNED)
        prefix = await self.local_docker()
        if removing:
            # A failed inspect could mean an unavailable daemon. Only a
            # successful, empty list confirms that a previous removal took effect.
            seen = (
                await self._run(
                    *prefix,
                    "container",
                    "ls",
                    "--all",
                    "--quiet",
                    "--no-trunc",
                    "--filter",
                    "id=" + ident,
                )
            ).split()
            if seen and seen != [ident]:
                raise LabPowerError(NOT_OWNED)
            if not seen:
                networks = await self._run(
                    *prefix,
                    "network",
                    "ls",
                    "--quiet",
                    "--no-trunc",
                    "--filter",
                    "name=" + lab.name,
                )
                if not networks.strip():
                    return prefix, "", "absent"
        fmt = (
            '{{index .Labels "' + OWNER + '"}} {{.Internal}} {{.Id}} '
            "{{range $id, $_ := .Containers}}{{$id}} {{end}}"
        )
        info = (
            await self._run(*prefix, "network", "inspect", "--format", fmt, lab.name)
        ).split()
        if (
            len(info) < 3
            or info[:2] != [lab.token, "true"]
            or not _DOCKER_ID.fullmatch(info[2])
        ):
            raise LabPowerError(NOT_OWNED)
        if removing:
            if set(info[3:]) - {ident}:
                raise LabPowerError(
                    "Another container uses this lab network. Disconnect it in Docker before removing the lab."
                )
            if not seen:
                return prefix, info[2], "absent"
        fmt = (
            '{{index .Config.Labels "' + OWNER + '"}} {{.Name}} '
            "{{.HostConfig.NetworkMode}} {{range $name, $_ := .NetworkSettings.Networks}}"
            "{{$name}} {{end}}{{.State.Status}}"
        )
        container = (
            await self._run(*prefix, "container", "inspect", "--format", fmt, ident)
        ).split()
        if (
            len(container) != 5
            or container[:2] != [lab.token, "/" + lab.name]
            or container[2] not in (info[2], lab.name)
            or container[3] != lab.name
        ):
            raise LabPowerError(NOT_OWNED)
        return prefix, info[2], container[4]

    async def container_network(self, lab: Instance, ident: str) -> LabNetwork:
        """Only a running, still-private managed container may get a bridge."""
        prefix, network_id, state = await self._check_container(lab, ident)
        if state != "running":
            raise LabPowerError("Start the lab before connecting to it.")
        network = await docker_network(
            ident, prefix, self._run, expected_network=network_id
        )
        if network.container_ip != lab.address:
            raise LabPowerError(
                "Could not confirm the container's private bridge and address."
            )
        return network

    async def prepare_bridge(self, prefix: list[str]) -> None:
        """Use the pinned local helper offline when already cached."""
        try:
            await self._run(
                *prefix, "image", "inspect", "--format", "{{.Id}}", BRIDGE_IMAGE
            )
        except LabPowerError:
            try:
                await self._run(
                    *prefix, "image", "pull", "--quiet", BRIDGE_IMAGE, timeout=35
                )
            except LabPowerError:
                raise LabPowerError(
                    "Could not download the BusyBox bridge helper. Check Docker and retry Connect."
                ) from None

    async def managed_change(
        self,
        provider: str,
        ident: str,
        token: str,
        action: str,
        *,
        vm_removal: str | None = None,
        save_removal: Callable[[str], Awaitable[None]] | None = None,
        discard_saved: bool = False,
    ) -> None:
        lab = Instance(token)
        if action not in ("start", "stop", "remove"):
            raise LabPowerError("Invalid lab operation.")
        if provider == "docker":
            prefix, network, state = await self._check_container(
                lab, ident, removing=action == "remove"
            )
            if action == "remove":
                if state not in ("created", "exited", "absent"):
                    raise LabPowerError(STOP_FIRST)
                if state != "absent":
                    await self._run(
                        *prefix, "container", "rm", "--volumes", ident, timeout=30
                    )
                if network:
                    try:
                        await self._run(*prefix, "network", "rm", network)
                    except LabPowerError:
                        raise LabPowerError(
                            "Docker did not confirm network removal. Check the network and retry removal in My Labs."
                        ) from None
            elif action == "start" and state in ("created", "exited"):
                await self._run(*prefix, "container", "start", ident, timeout=30)
            elif action == "stop" and state == "running":
                await self._run(
                    *prefix, "container", "stop", "-t", "10", ident, timeout=20
                )
            return
        if provider != "virtualbox":
            raise LabPowerError(NOT_OWNED)
        registered, adapter = await self._check_vm(
            lab, ident, allow_absent=action == "remove" and vm_removal is not None
        )
        if action == "remove":
            if ident in await self._vms("runningvms"):
                raise LabPowerError(STOP_FIRST)
            if registered and await self._vm_saved_state(lab, adapter):
                if discard_saved is not True or vm_removal is not None:
                    raise LabPowerError(
                        "This VM has a saved state. Refresh My Labs and confirm its removal."
                    )
                await self._run(VBOX, "discardstate", ident, timeout=30)
                if await self._check_vm(lab, ident) != (True, adapter):
                    raise LabPowerError(NOT_OWNED)
                if await self._vm_saved_state(lab, adapter):
                    raise LabPowerError(CHECK_SNAPSHOTS)
            await self._discard_vm(
                lab,
                adapter=adapter,
                registered=registered,
                vm_removal=vm_removal,
                save_removal=save_removal,
            )
            return
        running = ident in await self._vms("runningvms")
        if action == "stop":
            if running:
                await self._run(VBOX, "controlvm", ident, "acpipowerbutton", timeout=20)
        elif not running:
            # Refuse an externally reconfigured adapter rather than booting
            # this image on a bridged or NAT network.
            config = await self._run(VBOX, "showvminfo", ident, "--machinereadable")
            if adapter:
                await adapter.verify(self, lab, config)
            else:
                adapters = dict(
                    re.findall(r'^(nic\d+|intnet1)="([^"]+)"', config, re.M)
                )
                if (
                    adapters.pop("nic1", "") != "intnet"
                    or adapters.pop("intnet1", "") != lab.name
                    or any(mode != "none" for mode in adapters.values())
                ):
                    raise LabPowerError(NOT_OWNED)
            await self._run(VBOX, "startvm", ident, "--type", "headless", timeout=20)
