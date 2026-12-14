"""Discover managed Docker and VirtualBox labs on the local runner."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass
from pathlib import Path

from kerkov.core.docker_command import (
    MAX_COMMAND_OUTPUT_CHARS,
    CommandRunner,
    SubprocessCommandRunner,
)
from kerkov.core.lab_diagnostics import LabNetwork, docker_network, virtualbox_network

_DOCKER_ID = re.compile(r"[a-f0-9]{64}")
_VM_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
_UNREADABLE = "Could not read the local machine list. Refresh and try again."
OWNER = "org.kerkov.lab"
_VM_INFO_LIMIT = 64 * 1024


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    state: str
    exit_code: int | None = None


class LabPowerError(ValueError):
    """A lab control failure safe to show in the console."""


def _windows_executable(name: str) -> str:
    # Windows can search the launch directory before PATH for a bare executable.
    directories = [Path(folder) for folder in os.get_exec_path()]
    programs = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    if name == "VBoxManage":
        directories.append(programs / "Oracle" / "VirtualBox")
    elif name == "docker":
        directories.append(programs / "Docker/Docker/resources/bin")
        if local := os.environ.get("LOCALAPPDATA"):
            directories.append(Path(local) / "Programs/DockerDesktop/resources/bin")
    for directory in directories:
        executable = directory / f"{name}.exe"
        if executable.is_absolute() and executable.is_file():
            return str(executable)
    raise _missing_program(name)


def _missing_program(name: str) -> LabPowerError:
    package = "Docker" if name == "docker" else "VirtualBox"
    return LabPowerError(
        f"Install {package} on the Kerkov server and make sure {name} is on its PATH."
    )


class LabPower:
    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner = runner or SubprocessCommandRunner()

    async def _run(self, *args: str, timeout: int = 8) -> str:
        command = list(args)
        if os.name == "nt" and isinstance(self._runner, SubprocessCommandRunner):
            command[0] = await asyncio.to_thread(_windows_executable, args[0])
        # Each dedicated adapter adds another DHCP record. Network ownership
        # checks, like VM diagnostics, need the whole listing or must fail.
        vm_info = (
            len(args) == 4
            and args[:2] == ("VBoxManage", "showvminfo")
            and args[-1] == "--machinereadable"
        ) or (
            len(args) == 3
            and args[:2] == ("VBoxManage", "list")
            and args[-1] in ("hostonlyifs", "bridgedifs", "dhcpservers")
        )
        limit = _VM_INFO_LIMIT if vm_info else MAX_COMMAND_OUTPUT_CHARS
        if args[0] == "ip":
            limit = 256 * 1024
        if limit != MAX_COMMAND_OUTPUT_CHARS and isinstance(
            self._runner, SubprocessCommandRunner
        ):
            result = await self._runner.run(
                command, timeout_seconds=timeout, max_stdout_chars=limit
            )
        else:
            result = await self._runner.run(command, timeout_seconds=timeout)
        if args[0] == "ip" and (not result.success or len(result.stdout) >= limit):
            raise LabPowerError(
                "Could not read the Linux IPv4 routing table. Check iproute2 and retry setup."
            )
        if result.timed_out:
            raise LabPowerError(
                "Operation timed out. Refresh to check the current state."
            )
        if result.error:
            raise _missing_program(args[0])
        if not result.success:
            if args == ("VBoxManage", "--version"):
                raise LabPowerError(
                    "Could not start VBoxManage. Install or repair VirtualBox 7 on the Kerkov server."
                )
            if args[0] == "docker":
                raise LabPowerError(
                    "Docker command failed. Check Docker Desktop or the local daemon "
                    "and your permissions, then refresh."
                )
            raise LabPowerError(
                "VBoxManage command failed. Check the VM in VirtualBox and refresh."
            )
        if len(result.stdout) >= limit:
            raise LabPowerError("The local machine list is too large to read safely.")
        return result.stdout

    async def local_docker(self) -> list[str]:
        """Pin all commands in one operation to the same local daemon."""
        endpoint = os.environ.get("DOCKER_HOST")
        if not endpoint or os.environ.get("DOCKER_CONTEXT"):
            endpoint = (
                await self._run(
                    "docker",
                    "context",
                    "inspect",
                    "--format",
                    "{{.Endpoints.docker.Host}}",
                )
            ).strip()
        if not re.fullmatch(
            r"unix:///[^/\r\n][^\r\n]*|npipe:////\./pipe/[\w.-]+", endpoint
        ):
            raise LabPowerError("Select a local Docker socket or named pipe in Docker.")
        # Pin the verified endpoint even if the current Docker context changes.
        return ["docker", "--host", endpoint]

    async def check_docker(self, prefix: list[str]) -> None:
        """Check the selected local engine without starting Docker Desktop."""
        await self._run(*prefix, "version", "--format", "{{.Server.Version}}")

    async def _docker(self) -> list[Machine]:
        prefix = [*await self.local_docker(), "container"]
        ids = (
            await self._run(
                *prefix,
                "ls",
                "--all",
                "--quiet",
                "--no-trunc",
                "--filter",
                "label=" + OWNER,
            )
        ).splitlines()
        if any(not _DOCKER_ID.fullmatch(key) for key in ids):
            raise LabPowerError(_UNREADABLE)
        machines = []
        for offset in range(0, len(ids), 16):
            group = ids[offset : offset + 16]
            output = await self._run(
                *prefix,
                "inspect",
                "--format",
                "{{.ID}} {{.Name}} {{.State.Status}} {{.HostConfig.AutoRemove}} {{.State.ExitCode}}",
                *group,
            )
            lines = output.splitlines()
            if len(lines) != len(group):
                raise LabPowerError(_UNREADABLE)
            for key, line in zip(group, lines):
                fields = line.split()
                if (
                    len(fields) != 5
                    or fields[0] != key
                    or not re.fullmatch(r"-?[0-9]{1,10}", fields[4])
                ):
                    raise LabPowerError(_UNREADABLE)
                _, name, status, remove, code = fields
                state = {
                    "running": "running",
                    "exited": "stopped",
                    "created": "stopped",
                }.get(status, "busy")
                if remove != "false" or status == "dead":
                    state = "unavailable"
                exit_code = int(code) if status == "exited" else None
                machines.append(Machine(key, name.removeprefix("/"), state, exit_code))
        return machines

    async def _vms(self, kind: str) -> dict[str, str]:
        output = await self._run("VBoxManage", "list", kind)
        machines = {}
        for line in output.splitlines():
            match = re.fullmatch(r'"(.+)" \{([^}]+)\}', line)
            if not match or not _VM_ID.fullmatch(match[2]):
                raise LabPowerError(_UNREADABLE)
            machines[match[2].lower()] = match[1]
        return machines

    async def discover(self, provider: str) -> list[Machine]:
        try:
            async with asyncio.timeout(8):
                if provider == "docker":
                    return await self._docker()
                if provider != "virtualbox":
                    raise LabPowerError("Choose Docker or VirtualBox.")
                registered = await self._vms("vms")
                running = await self._vms("runningvms")
                machines = []
                for key, name in registered.items():
                    state = "running" if key in running else "stopped"
                    if name == "kerkov-lab-" + key:
                        machines.append(Machine(key, name, state))
                return machines
        except TimeoutError:
            raise LabPowerError(
                "Machine discovery timed out. Refresh to try again."
            ) from None

    async def inspect_network(self, provider: str, ident: str) -> LabNetwork:
        """Read local runtime metadata without contacting the guest."""
        try:
            async with asyncio.timeout(5):
                if (
                    provider == "virtualbox"
                    and isinstance(ident, str)
                    and _VM_ID.fullmatch(ident)
                ):
                    output = await self._run(
                        "VBoxManage", "showvminfo", ident, "--machinereadable"
                    )
                    return virtualbox_network(ident, output)
                if (
                    provider == "docker"
                    and isinstance(ident, str)
                    and _DOCKER_ID.fullmatch(ident)
                ):
                    return await docker_network(
                        ident, await self.local_docker(), self._run
                    )
        except (LabPowerError, OSError, TimeoutError):
            pass
        return LabNetwork()
