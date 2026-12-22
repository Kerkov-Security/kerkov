"""The explicit `kerkov update` command."""

import asyncio
import sys
from importlib import metadata

import httpx
from rich.console import Console

from kerkov.core.install_support import is_installed_build
from kerkov.core.self_update import plan_update, start_update
from kerkov.core.update_check import (
    latest_release,
    manual_upgrade_command,
    parse_version,
)


def run_update(console: Console) -> int:
    """Update an installed build to the latest stable release."""
    if not is_installed_build():
        console.print(
            "This is a source checkout. Update it with git pull, then uv sync.",
            markup=False,
        )
        return 1

    current = metadata.version("kerkov")
    try:
        latest = asyncio.run(latest_release())
        newer = parse_version(latest) > parse_version(current)
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        console.print(
            f"Could not check for a new release: {exc or type(exc).__name__}",
            style="red",
            markup=False,
        )
        return 1

    plan = plan_update(latest)
    # A git install follows its branch, which can move without a new release.
    if not newer and not (plan and plan.tracks_git):
        console.print(f"Kerkov {current} is up to date.", markup=False)
        return 0
    if plan is None:
        console.print(
            "Kerkov cannot update this installation itself. Run:\n"
            f"  {manual_upgrade_command(latest)}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        return 1

    target = "from its git source" if plan.tracks_git else f"from {current} to {latest}"
    console.print(f"Updating Kerkov {target}", markup=False, highlight=False)
    if sys.platform == "win32":
        console.print("The update continues in a new window.")
    try:
        start_update(plan)
    except OSError as exc:
        console.print(f"Could not start the update: {exc}", style="red", markup=False)
        return 1
    return 0
