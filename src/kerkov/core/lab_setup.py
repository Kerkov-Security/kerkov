"""Prepare disposable, network-isolated local labs for the web operator."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from kerkov.core.lab_dependencies import install_runtime, open_desktop
from kerkov.core.lab_images import (
    Progress,
    catalog_tag,
    docker_image,
    vm_disk,
    vm_mirror,
)
from kerkov.core.lab_power import (
    _DOCKER_ID,
    _VM_ID,
    DesktopStopped,
    LabPower,
    LabPowerError,
    MissingRuntime,
)
from kerkov.core.private_files import prepare_private_data_dir
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import Machine as Release

OWNER = "org.kerkov.lab"
NOT_OWNED = "This machine no longer matches the original setup. Check it locally."
STOP_FIRST = "Stop the lab before removing it."
VBOX = "VBoxManage"


@dataclass(frozen=True)
class Instance:
    """Host names and reservations are derived only from a server-generated UUID."""

    token: str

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
        return self.subnet + ".3"

    @property
    def mac(self) -> str:
        return "080027" + UUID(self.token).hex[-6:].upper()

    @property
    def directory(self) -> Path:
        return Path.home() / ".kerkov" / "labs" / self.name


class LabRuntime(LabPower):
    """Keep setup rollback active until the inventory and link commit together."""

    async def _ready_vbox(self, report: Progress) -> str:
        try:
            return await self._run(VBOX, "--version")
        except MissingRuntime:
            await install_runtime(VBOX, report)
            return await self._run(VBOX, "--version")

    async def _ready_docker(self, report: Progress) -> list[str]:
        try:
            return await self._docker_engine(report)
        except MissingRuntime:
            await install_runtime("docker", report)
            return await self._docker_engine(report)

    async def _docker_engine(self, report: Progress) -> list[str]:
        prefix = await self.local_docker()
        probe = [*prefix, "version", "--format", "{{.Server.Version}}"]
        try:
            await self._run(*probe)
            return prefix
        except DesktopStopped:
            report("Opening Docker Desktop. Complete any first-run prompts on Windows…")
            await asyncio.to_thread(open_desktop)
        try:
            async with asyncio.timeout(120):
                while True:
                    await asyncio.sleep(2)
                    try:
                        await self._run(*probe)
                        return prefix
                    except LabPowerError:
                        # The pipe can exist before the engine accepts requests.
                        continue
        except TimeoutError:
            raise LabPowerError(
                "Docker Desktop is still starting. Check the Windows desktop and retry when the engine is ready."
            ) from None

    async def prepare_start(self, provider: str, report: Progress) -> None:
        """Recover host prerequisites for a validated, previously linked lab."""
        if os.name == "nt":
            if provider == "docker":
                await self._ready_docker(report)
            elif provider == "virtualbox":
                await self._ready_vbox(report)

    @asynccontextmanager
    async def _creating(self, *args: str, timeout: int = 30) -> AsyncIterator[str]:
        """Record a host allocation before honoring cancellation."""
        task = asyncio.create_task(self._run(*args, timeout=timeout))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # The daemon can finish creating a machine after the CLI exits.
            # Give the caller its ID so the outer rollback can remove it.
            yield await task
            raise
        else:
            yield result

    @asynccontextmanager
    async def provision(
        self, entry: Lab | Release, report: Progress
    ) -> AsyncIterator[tuple[Instance, str]]:
        catalog_tag(entry)
        lab = Instance(str(uuid4()))
        if isinstance(entry, Lab):
            async with self._container(entry, lab, report) as ident:
                yield lab, ident
        else:
            async with self._vm(entry, lab, report):
                yield lab, lab.token

    async def _inspect_image(
        self, prefix: list[str], image: str
    ) -> tuple[str, list[str]]:
        """Pin the image and select only built-in compatibility options."""
        fmt = "{{.Id}}"
        options = []
        activemq = image == "docker.io/vulhub/activemq:5.17.3"
        if activemq:
            # The image launches a shell that ignores SIGTERM when it is PID 1.
            options.append("--init")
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

    @asynccontextmanager
    async def _container(
        self, entry: Lab, lab: Instance, report: Progress
    ) -> AsyncIterator[str]:
        image = await docker_image(entry)
        prefix = await self._ready_docker(report)
        report("Pulling the lab image into Docker…")
        await self._run(*prefix, "image", "pull", "--quiet", image, timeout=900)
        digest, options = await self._inspect_image(prefix, image)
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
            yield ident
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
            "intnet",
            "--intnet1",
            lab.name,
            "--mac-address1",
            lab.mac,
            "--cable-connected1",
            "on",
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
        await self._run(VBOX, "setextradata", lab.token, OWNER, lab.token)

    @asynccontextmanager
    async def _vm(
        self, entry: Release, lab: Instance, report: Progress
    ) -> AsyncIterator[None]:
        if entry.dhcp.lower() in ("no", "disabled", "off"):
            raise LabPowerError(
                "This VM needs a static IP. Use Add existing VM instead."
            )
        mirror = await vm_mirror(entry)
        version = re.match(r"7\.(\d+)\.", await self._ready_vbox(report))
        if not version:
            raise LabPowerError("Automatic VM setup requires VirtualBox 7.")
        # createvm acquired a platform selector in 7.1. Version 7.0 rejects it.
        platform_args = ["--platform-architecture=x86"] if int(version[1]) >= 1 else []
        root = lab.directory.parent
        prepare_private_data_dir(root)
        if lab.directory.exists() or root.resolve() != root:
            raise LabPowerError("The local lab directory is unavailable.")
        registered = dhcp = started = False
        try:
            with TemporaryDirectory(dir=root) as staging:
                disk = await vm_disk(mirror, Path(staging), report)
                report("Creating an isolated VirtualBox VM…")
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
            async with self._creating(
                VBOX,
                "dhcpserver",
                "add",
                "--network=" + lab.name,
                "--server-ip=" + lab.subnet + ".1",
                "--netmask=255.255.255.0",
                "--lower-ip=" + lab.subnet + ".10",
                "--upper-ip=" + lab.subnet + ".20",
                "--enable",
                "--mac-address=" + lab.mac,
                "--fixed-address=" + lab.address,
            ):
                dhcp = True
            report("Starting the VM on its private network…")
            async with self._creating(
                VBOX, "startvm", lab.token, "--type", "headless", timeout=60
            ):
                started = True
            if lab.token not in await self._vms("runningvms"):
                raise LabPowerError("VirtualBox could not confirm startup.")
            yield
        except BaseException:
            if registered:
                if started and lab.token in await self._vms("runningvms"):
                    await self._run(
                        VBOX, "controlvm", lab.token, "poweroff", timeout=30
                    )
                await self._discard_vm(lab, dhcp=dhcp)
            raise

    async def _discard_vm(self, lab: Instance, *, dhcp: bool) -> None:
        # Never pass --delete to unregistervm. A user might have attached
        # additional media since setup. Only retire our own disk and settings.
        folder = lab.directory
        if folder.resolve() != folder:
            raise LabPowerError(NOT_OWNED)
        await self._run(VBOX, "unregistervm", lab.token, timeout=30)
        if dhcp:
            await self._run(VBOX, "dhcpserver", "remove", "--network=" + lab.name)
        for name in ("lab.vdi", lab.name + ".vbox", lab.name + ".vbox-prev"):
            file = folder / name
            if not file.is_symlink() and file.is_file():
                file.unlink()
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()

    async def _check_vm(self, lab: Instance, ident: str) -> None:
        if ident != lab.token or (await self._vms("vms")).get(ident) != lab.name:
            raise LabPowerError(NOT_OWNED)
        value = await self._run(VBOX, "getextradata", ident, OWNER)
        if value.strip() != "Value: " + lab.token:
            raise LabPowerError(NOT_OWNED)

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

    async def managed_change(
        self, provider: str, ident: str, token: str, action: str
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
                    *prefix, "container", "stop", "-t", "-1", ident, timeout=20
                )
            return
        if provider != "virtualbox":
            raise LabPowerError(NOT_OWNED)
        await self._check_vm(lab, ident)
        if action == "remove":
            if ident in await self._vms("runningvms"):
                raise LabPowerError(STOP_FIRST)
            await self._discard_vm(lab, dhcp=True)
        else:
            if action == "start" and ident not in await self._vms("runningvms"):
                # Refuse an externally reconfigured adapter rather than booting
                # this image on a bridged or NAT network.
                config = await self._run(VBOX, "showvminfo", ident, "--machinereadable")
                adapters = dict(
                    re.findall(r'^(nic\d+|intnet1)="([^"]+)"', config, re.M)
                )
                if (
                    adapters.pop("nic1", "") != "intnet"
                    or adapters.pop("intnet1", "") != lab.name
                    or any(mode != "none" for mode in adapters.values())
                ):
                    raise LabPowerError(NOT_OWNED)
            await self.change(provider, [ident], action)
