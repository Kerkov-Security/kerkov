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
UNREADABLE_METADATA = (
    "Could not read the installation metadata. Check the original installation "
    "before updating."
)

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


def update_source() -> str | None:
    """Return how Kerkov was installed, or None when the record is unreadable."""
    try:
        distribution = metadata.distribution("kerkov")
        installer = (distribution.read_text("INSTALLER") or "").strip()
        direct = distribution.read_text("direct_url.json")
        if direct is None:
            return _index_source(installer)
        if installer != "uv":
            return installer
        source = json.loads(direct)
    except (metadata.PackageNotFoundError, OSError, ValueError):
        return None
    if not isinstance(source, dict):
        return None
    if "vcs_info" not in source:
        return installer
    vcs = source["vcs_info"]
    return "uv-git" if isinstance(vcs, dict) and vcs.get("vcs") == "git" else None


def _index_source(installer: str) -> str:
    """Name an install from PyPI, which records no direct URL."""
    if (Path(sys.prefix) / "pipx_metadata.json").is_file():
        return "pipx"
    return f"{installer}-index" if installer in ("uv", "pip") else installer


def plan_update(version: str | None) -> UpdatePlan | None:
    """Return how to update this installation, or None if Kerkov cannot do it."""
    source = update_source()
    if source == "uv-git":
        return _uv_tool_plan(source, None)
    if version is None:
        return None
    if source in ("uv", "uv-index"):
        return _uv_tool_plan(source, version)
    if source == "pip":
        return _pip_plan(f" @ {wheel_url(version)}")
    if source == "pip-index":
        return _pip_plan(f"=={version}")
    return None


def _uv_tool_plan(source: str, version: str | None) -> UpdatePlan | None:
    environment = Path(sys.prefix)
    try:
        receipt = tomllib.loads(
            (environment / "uv-receipt.toml").read_text(encoding="utf-8")
        )["tool"]
        requirements = receipt["requirements"]
        if not isinstance(requirements, list) or not requirements:
            return None
        if source == "uv-index" and any(
            _limits_version(requirement)
            for field in ("requirements", "constraints", "overrides")
            for requirement in receipt.get(field, [])
        ):
            return None
        # Only a wheel reinstall would drop packages added with --with.
        extras: list[str] = []
        if source == "uv":
            if len(requirements) != 1 or not isinstance(requirements[0], dict):
                return None
            extras = requirements[0].get("extras", [])
            if not isinstance(extras, list) or not all(
                isinstance(extra, str) and extra.strip() for extra in extras
            ):
                return None
        launchers = [
            Path(entry["install-path"])
            for entry in receipt["entrypoints"]
            if entry["name"] in _COMMANDS
        ]
        bin_dir = launchers[0].parent
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    uv = _find_uv(bin_dir)
    if uv is None:
        return None
    if version is None:
        action = ["upgrade", "--no-config", "kerkov"]
    elif source == "uv-index":
        # Without a target, uv exits 0 even when it upgrades nothing.
        action = ["upgrade", "--no-config", f"kerkov=={version}"]
    else:
        package = f"kerkov[{','.join(extras)}]" if extras else "kerkov"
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


def _limits_version(requirement: object) -> bool:
    """Whether the recorded requirement has more than a lower bound."""
    if not isinstance(requirement, dict) or requirement.get("name") != "kerkov":
        return False
    specifier = str(requirement.get("specifier", ""))
    return any(
        not clause.strip().startswith(">") for clause in specifier.split(",") if clause
    )


def _find_uv(bin_dir: Path) -> str | None:
    """Prefer the installer's own uv, and never run one from the working directory."""
    found = shutil.which("uv", path=str(bin_dir)) or shutil.which("uv")
    if found is None or Path(found).resolve().parent == Path.cwd():
        return None
    return str(Path(found).absolute())


def _pip_plan(target: str) -> UpdatePlan:
    """Plan a pip upgrade; `target` is the requirement after the package name."""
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
            f"{package}{target}",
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
