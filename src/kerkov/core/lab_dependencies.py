"""Interactive Windows prerequisites for an explicit local lab start."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

from kerkov.core.credentials import sanitized_subprocess_environment
from kerkov.core.lab_power import (
    LabPowerError,
    MissingRuntime,
    _windows_docker_dirs,
    _windows_executable,
)

_PACKAGES = {
    "VBoxManage": ("Oracle.VirtualBox", "VirtualBox"),
    "docker": ("Docker.DockerDesktop", "Docker Desktop"),
}


async def install_runtime(command: str, report: Callable[[str], None]) -> None:
    """Only install a fixed package for a missing CLI. Leave prompts to Windows."""
    package, name = _PACKAGES[command]
    winget = (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WindowsApps/winget.exe"
    )
    if os.name != "nt" or not winget.is_absolute() or not winget.is_file():
        raise LabPowerError(
            f"WinGet is unavailable. Install {name} on the Kerkov host, then choose Start again."
        )
    report(f"Installing {name} with WinGet. Review any prompts on the Windows desktop…")
    try:
        # A separate console lets the operator answer package and source
        # agreements. Do not accept terms, force an upgrade or request elevation.
        process = await asyncio.create_subprocess_exec(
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
            creationflags=subprocess.CREATE_NEW_CONSOLE,
            cwd=winget.parent,
            env=sanitized_subprocess_environment(),
        )
        try:
            async with asyncio.timeout(900):
                code = await process.wait()
        except (asyncio.CancelledError, TimeoutError):
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
    except (OSError, TimeoutError):
        raise LabPowerError(
            f"WinGet could not finish installing {name}. Check the Windows installer before retrying."
        ) from None
    if code:
        raise LabPowerError(
            f"WinGet did not complete {name} setup. Check Windows for prompts or a required restart, then retry."
        )
    try:
        await asyncio.to_thread(_windows_executable, command)
    except MissingRuntime:
        raise LabPowerError(
            f"Windows finished setup but Kerkov cannot find {name}. Check the installation and restart Kerkov."
        ) from None


def open_desktop() -> None:
    """Start the installed Desktop application, including versions without a CLI plugin."""
    for root in _windows_docker_dirs():
        app = root / "Docker Desktop.exe"
        if app.is_file():
            try:
                # Desktop is a user application and outlives this request.
                subprocess.Popen(
                    [str(app)],
                    cwd=root,
                    env=sanitized_subprocess_environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                raise LabPowerError(
                    "Could not open Docker Desktop. Start your local Docker engine and retry."
                ) from None
    raise MissingRuntime(
        "Docker Desktop is missing. Check the installation on Windows."
    )
