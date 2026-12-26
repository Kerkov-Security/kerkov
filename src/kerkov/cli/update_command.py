"""The explicit `kerkov update` command."""

import asyncio
import sys
from importlib import metadata

import httpx
from rich.console import Console

from kerkov.core.install_support import is_installed_build
from kerkov.core.self_update import (
    UNREADABLE_METADATA,
    plan_update,
    start_update,
    update_source,
)
from kerkov.core.update_check import (
    latest_release,
    manual_upgrade_instructions,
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

    latest = None
    target = "from its git source"
    source = update_source()
    if source is None:
        console.print(UNREADABLE_METADATA, style="red", markup=False)
        return 1
    if source != "uv-git":
        try:
            current = metadata.version("kerkov")
            installed = parse_version(current or "")
        except (metadata.PackageNotFoundError, OSError, ValueError):
            console.print(UNREADABLE_METADATA, style="red", markup=False)
            return 1
        try:
            latest = asyncio.run(latest_release())
            newer = parse_version(latest) > installed
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            detail = str(exc).strip()
            if not detail and isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                detail = "the request timed out"
            console.print(
                f"Could not check for a new release ({detail or type(exc).__name__}).",
                style="red",
                markup=False,
            )
            return 1
        if not newer:
            console.print(f"Kerkov {current} is up to date.", markup=False)
            return 0
        target = f"from {current} to {latest}"

    plan = plan_update(latest)
    if plan is None:
        console.print(
            "Kerkov cannot update this installation itself.\n"
            f"{manual_upgrade_instructions(latest)}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        return 1

    console.print(f"Updating Kerkov {target}", markup=False, highlight=False)
    if sys.platform == "win32":
        console.print("The update continues in a new window.")
    try:
        start_update(plan)
    except OSError as exc:
        console.print(f"Could not start the update: {exc}", style="red", markup=False)
        return 1
    return 0
