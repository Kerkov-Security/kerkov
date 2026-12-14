"""Power controls for existing local Docker containers and VirtualBox VMs."""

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
_MISSING = "The linked machine is no longer available. Check the link in My Labs."
_VM_INFO_LIMIT = 64 * 1024


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    state: str
    exit_code: int | None = None


class LabPowerError(ValueError):
    """A lab control failure safe to show in the console."""


class MissingRuntime(LabPowerError):
    """An executable is absent from the Windows host."""


class DesktopStopped(LabPowerError):
    """The local Docker Desktop pipe is absent."""


def _windows_docker_dirs() -> list[Path]:
    roots = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker"
    ]
    if local := os.environ.get("LOCALAPPDATA"):
        roots.append(Path(local) / "Programs" / "DockerDesktop")
    return [root for root in roots if root.is_absolute()]


def _windows_executable(name: str) -> str:
    # Windows can search the launch directory before PATH for a bare executable.
    directories = [Path(folder) for folder in os.get_exec_path()]
    if name == "VBoxManage":
        directories.append(
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "Oracle"
            / "VirtualBox"
        )
    elif name == "docker":
        directories.extend(
            root / "resources" / "bin" for root in _windows_docker_dirs()
        )
    for directory in directories:
        executable = directory / f"{name}.exe"
        if executable.is_absolute() and executable.is_file():
            return str(executable)
    label = "Docker Desktop" if name == "docker" else "VirtualBox"
    raise MissingRuntime(
        f"Windows could not find {label}. Start can install it with WinGet."
    )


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
        # Machine-readable VM settings can exceed the standard command limit.
        # Both diagnostics and the pre-start adapter check need complete output.
        vm_info = (
            len(args) == 4
            and args[:2] == ("VBoxManage", "showvminfo")
            and args[-1] == "--machinereadable"
        )
        limit = _VM_INFO_LIMIT if vm_info else MAX_COMMAND_OUTPUT_CHARS
        if vm_info and isinstance(self._runner, SubprocessCommandRunner):
            result = await self._runner.run(
                command, timeout_seconds=timeout, max_stdout_chars=limit
            )
        else:
            result = await self._runner.run(command, timeout_seconds=timeout)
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
                # Only these read-only probes on known local Desktop pipes can
                # signal a recoverable startup. Never retry a mutating command.
                if (
                    os.name == "nt"
                    and len(args) >= 4
                    and args[1] == "--host"
                    and args[2]
                    in (
                        "npipe:////./pipe/docker_engine",
                        "npipe:////./pipe/dockerDesktopLinuxEngine",
                    )
                    and (args[3] == "version" or args[3:5] == ("container", "ls"))
                    and "the system cannot find the file specified"
                    in result.stderr.lower()
                ):
                    raise DesktopStopped(
                        "Docker Desktop is stopped. Choose Start to open it."
                    )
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

    async def _docker(self) -> tuple[list[str], list[Machine]]:
        prefix = [*await self.local_docker(), "container"]
        ids = (
            await self._run(*prefix, "ls", "--all", "--quiet", "--no-trunc")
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
        return prefix, machines

    async def _vms(self, kind: str) -> dict[str, str]:
        output = await self._run("VBoxManage", "list", kind)
        machines = {}
        for line in output.splitlines():
            match = re.fullmatch(r'"(.+)" \{([^}]+)\}', line)
            if not match or not _VM_ID.fullmatch(match[2]):
                raise LabPowerError(_UNREADABLE)
            machines[match[2].lower()] = match[1]
        return machines

    async def _snapshot(self, provider: str) -> tuple[list[str], list[Machine]]:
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
                    if name == "<inaccessible>":
                        state = "unavailable"
                    machines.append(Machine(key, name, state))
                return ["VBoxManage"], machines
        except TimeoutError:
            raise LabPowerError(
                "Machine discovery timed out. Refresh to try again."
            ) from None

    async def discover(self, provider: str) -> list[Machine]:
        _, machines = await self._snapshot(provider)
        return machines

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

    async def change(self, provider: str, ids: list[str], action: str) -> None:
        pattern = _DOCKER_ID if provider == "docker" else _VM_ID
        if (
            provider not in ("docker", "virtualbox")
            or action not in ("start", "stop")
            or not isinstance(ids, list)
            or not 1 <= len(ids) <= (16 if provider == "docker" else 1)
            or not all(isinstance(key, str) and pattern.fullmatch(key) for key in ids)
            or len(set(ids)) != len(ids)
        ):
            raise LabPowerError("Invalid lab power request.")
        prefix, machines = await self._snapshot(provider)
        states = {machine.id: machine.state for machine in machines}
        if any(states.get(key) not in ("running", "stopped") for key in ids):
            raise LabPowerError(_MISSING)
        desired = "running" if action == "start" else "stopped"
        pending = [key for key in ids if states[key] != desired]
        if not pending:
            return
        if provider == "docker":
            # Limit how long the CLI waits without asking the daemon to force-kill.
            options = ["-t", "-1"] if action == "stop" else []
            await self._run(*prefix, action, *options, *pending, timeout=20)
        elif action == "start":
            await self._run(
                *prefix, "startvm", pending[0], "--type", "headless", timeout=20
            )
        else:
            await self._run(
                *prefix, "controlvm", pending[0], "acpipowerbutton", timeout=20
            )
