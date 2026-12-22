"""Plan and start an operator-requested update of an installed Kerkov build."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import NoReturn

from kerkov.core.credentials import sanitized_subprocess_environment
from kerkov.core.install_support import web_dependencies_available

_COMMANDS = ("kerkov", "kerkov-web")

# Windows locks running executables and loaded extension modules, so replacing
# them under a live session would leave a half-updated installation.
_WINDOWS_SCRIPT = """
$Host.UI.RawUI.WindowTitle = 'Kerkov update'
$launchers = @({launchers})
$told = $false
while ($true) {{
    $running = @(Get-Process | Where-Object {{
        $_.Id -eq {pid} -or ($_.Path -and $launchers -contains $_.Path)
    }})
    if (-not $running) {{ break }}
    if (-not $told -and -not ($running | Where-Object {{ $_.Id -eq {pid} }})) {{
        Write-Host 'Close your other Kerkov sessions to continue the update...'
        $told = $true
    }}
    Start-Sleep -Milliseconds 500
}}
Write-Host 'Updating Kerkov...'
& {command}
if ($LASTEXITCODE -eq 0) {{
    Write-Host 'Update finished. Start Kerkov again to use it.' -ForegroundColor Green
}} else {{
    Write-Host 'Update failed. See the error above.' -ForegroundColor Red
}}
Read-Host 'Press Enter to close this window'
"""


@dataclass(frozen=True)
class UpdatePlan:
    """A command that updates this installation in place."""

    argv: list[str]
    launchers: list[Path]
    environment: dict[str, str] = field(default_factory=dict)


def wheel_url(version: str) -> str:
    return (
        f"https://github.com/Kerkov-Security/kerkov/releases/download/v{version}/"
        f"kerkov-{version}-py3-none-any.whl"
    )


def update_source() -> str:
    """Identify the update source independently of whether we can run the update."""
    distribution = metadata.distribution("kerkov")
    installer = (distribution.read_text("INSTALLER") or "").strip()
    if installer == "uv":
        source = json.loads(distribution.read_text("direct_url.json") or "{}")
        if source.get("vcs_info", {}).get("vcs") == "git":
            return "uv-git"
    return installer


def plan_update(version: str | None) -> UpdatePlan | None:
    """Return how to update this installation, or None if Kerkov cannot do it."""
    source = update_source()
    if source == "uv-git":
        return _uv_tool_plan(None)
    if version is None:
        return None
    if source == "uv":
        return _uv_tool_plan(version)
    if source == "pip":
        return _pip_plan(version)
    return None


def _uv_tool_plan(version: str | None) -> UpdatePlan | None:
    environment = Path(sys.prefix)
    try:
        receipt = tomllib.loads(
            (environment / "uv-receipt.toml").read_text(encoding="utf-8")
        )["tool"]
        requirements = receipt["requirements"]
        # Only a wheel reinstall would drop packages added with --with.
        if not requirements or (version is not None and len(requirements) != 1):
            return None
        launchers = [
            Path(entry["install-path"])
            for entry in receipt["entrypoints"]
            if entry["name"] in _COMMANDS
        ]
        bin_dir = launchers[0].parent
    except (OSError, ValueError, KeyError, IndexError):
        return None
    uv = _find_uv(bin_dir)
    if uv is None:
        return None
    if version is None:
        action = ["upgrade", "--no-config", "kerkov"]
    else:
        extras = ",".join(requirements[0].get("extras", []))
        package = f"kerkov[{extras}]" if extras else "kerkov"
        action = [
            "install",
            "--no-config",
            "--python",
            "3.13",
            f"{package} @ {wheel_url(version)}",
        ]
    return UpdatePlan(
        argv=[uv, "tool", *action],
        launchers=launchers,
        environment={
            "UV_TOOL_DIR": str(environment.parent),
            "UV_TOOL_BIN_DIR": str(bin_dir),
        },
    )


def _find_uv(bin_dir: Path) -> str | None:
    """Prefer the installer's own uv, and never run one from the working directory."""
    found = shutil.which("uv", path=str(bin_dir)) or shutil.which("uv")
    if found is None or Path(found).resolve().parent == Path.cwd():
        return None
    return str(Path(found).absolute())


def _pip_plan(version: str) -> UpdatePlan:
    package = "kerkov[web]" if web_dependencies_available() else "kerkov"
    scripts = Path(sys.argv[0]).absolute().parent
    return UpdatePlan(
        # -P keeps a pip.py in the working directory from being imported.
        argv=[
            sys.executable,
            "-P",
            "-m",
            "pip",
            "install",
            "--upgrade",
            f"{package} @ {wheel_url(version)}",
        ],
        launchers=[scripts / f"{name}.exe" for name in _COMMANDS],
    )


def start_update(plan: UpdatePlan) -> None:
    """Run the update; on POSIX this replaces the current process."""
    environment = {**sanitized_subprocess_environment(), **plan.environment}
    if sys.platform == "win32":
        _start_windows_update(plan, environment)
    else:
        _replace_process(plan, environment)


def _replace_process(plan: UpdatePlan, environment: dict[str, str]) -> NoReturn:
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(plan.argv[0], plan.argv, environment)


def _start_windows_update(plan: UpdatePlan, environment: dict[str, str]) -> None:
    script = _WINDOWS_SCRIPT.format(
        launchers=", ".join(_powershell_literal(str(path)) for path in plan.launchers),
        pid=os.getpid(),
        command=" ".join(_powershell_literal(value) for value in plan.argv),
    )
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.Popen(
        [str(powershell), "-NoProfile", "-Command", script],
        env=environment,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def _powershell_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"
