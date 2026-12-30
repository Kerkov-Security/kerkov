"""Best-effort daily release notices for installed interactive sessions."""

import asyncio
import json
import re
import sys
import time
from contextlib import closing, suppress
from importlib import metadata
from pathlib import Path
from typing import Callable

import httpx

from kerkov.core.install_support import is_installed_build, web_dependencies_available
from kerkov.core.json_state import load_json_file
from kerkov.core.private_files import (
    FileLease,
    prepare_private_data_dir,
    write_private_json,
)
from kerkov.core.self_update import (
    UNREADABLE_METADATA,
    plan_update,
    update_source,
    wheel_url,
)
from kerkov.core.tls import shared_tls_context

_RELEASE_URL = "https://api.github.com/repos/Kerkov-Security/kerkov/releases/latest"
_INSTALL_URL = "https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/install"
_DAY = 24 * 60 * 60


def parse_version(value: str) -> tuple[int, ...]:
    parts = value.split(".")
    if len(parts) != 3 or not all(
        re.fullmatch(r"0|[1-9][0-9]*", part) for part in parts
    ):
        raise ValueError("Expected a stable X.Y.Z release")
    return tuple(map(int, parts))


def manual_upgrade_instructions(latest: str | None) -> str:
    source = update_source()
    if source is None:
        return UNREADABLE_METADATA
    if source == "uv-git":
        return "Run uv tool upgrade kerkov with your original tool and bin directories."
    if source == "uv-index":
        return (
            "Repeat your original uv install command with the same options and "
            "directories, adding --upgrade and removing any version limit."
        )
    if source == "pipx":
        return "Run pipx upgrade kerkov."
    if latest is None:
        return "Repeat your original installation command."
    if source == "uv":
        return (
            "Repeat your original uv tool install command with the same options "
            "and directories, replacing the wheel URL with " + wheel_url(latest)
        )
    web = web_dependencies_available()
    if source in ("pip", "pip-index"):
        package = "kerkov[web]" if web else "kerkov"
        target = f" @ {wheel_url(latest)}" if source == "pip" else ""
        return f'Run python -m pip install --upgrade "{package}{target}"'
    if sys.platform == "win32":
        command = f"irm {_INSTALL_URL}.ps1"
        return (
            f"Run & ([scriptblock]::Create(({command}))) --web"
            if web
            else f"Run {command} | iex"
        )
    return f"Run curl -fsSL {_INSTALL_URL}.sh | bash" + (" -s -- --web" if web else "")


def _notice(latest: str, current: str) -> str:
    available = f"Kerkov {latest} is available (you have {current})."
    if plan_update(latest) is not None:
        return f"{available} Exit and run: kerkov update"
    return f"{available} {manual_upgrade_instructions(latest)}"


def _save(cache: Path, now: float, latest: str) -> None:
    write_private_json(
        cache,
        {"checked_at": now, "latest": latest},
        managed_parent=cache.parent,
        prefix=".update-check-",
    )


def _cached_release(cache: Path, now: float) -> str | None:
    """Return the cached version, an empty failure marker, or claim a new check."""
    prepare_private_data_dir(cache.parent)
    with closing(FileLease(cache.with_suffix(".lock"))):
        try:
            saved = load_json_file(cache)
        except UnicodeDecodeError:
            saved = {}
        checked_at = saved.get("checked_at")
        if isinstance(checked_at, (float, int)) and abs(now - checked_at) < _DAY:
            latest = saved.get("latest")
            return latest if isinstance(latest, str) else ""
        # Reserve the interval before any network I/O, including failed requests.
        _save(cache, now, "")
        return None


def _release_claim(cache: Path, now: float) -> None:
    """Remove only this check's pending marker, preserving any newer result."""
    with closing(FileLease(cache.with_suffix(".lock"))):
        if load_json_file(cache) == {"checked_at": now, "latest": ""}:
            cache.unlink(missing_ok=True)


async def latest_release() -> str:
    async with (
        asyncio.timeout(5),
        httpx.AsyncClient(timeout=4, verify=await shared_tls_context()) as client,
    ):
        async with client.stream("GET", _RELEASE_URL) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 1024 * 1024:
                    return ""
                body.extend(chunk)
    release = json.loads(body)
    if (
        not isinstance(release, dict)
        or release.get("draft")
        or release.get("prerelease")
    ):
        return ""
    tag = release.get("tag_name")
    return tag[1:] if isinstance(tag, str) and tag.startswith("v") else ""


async def _notify(show: Callable[[str], None]) -> None:
    try:
        if not await asyncio.to_thread(is_installed_build):
            return
        current = await asyncio.to_thread(metadata.version, "kerkov")
        installed = parse_version(current)
        cache = Path.home() / ".kerkov" / "cache" / "update-check.json"
        now = time.time()
        claim = asyncio.create_task(asyncio.to_thread(_cached_release, cache, now))
        try:
            cached = await asyncio.shield(claim)
            latest = cached if cached is not None else await latest_release()
        except asyncio.CancelledError:
            # Cancellation cannot stop the worker writing the reservation.
            with suppress(Exception):
                if await claim is None:
                    await asyncio.to_thread(_release_claim, cache, now)
            raise
        if latest and cached is None:
            parse_version(latest)
            await asyncio.to_thread(_save, cache, now, latest)
        if latest and parse_version(latest) > installed:
            show(await asyncio.to_thread(_notice, latest, current))
    except Exception:
        # Cache, network and metadata errors must never interrupt startup.
        return


def start_update_check(
    enabled: bool, show: Callable[[str], None]
) -> asyncio.Task[None] | None:
    """Schedule one cancellable notice without holding up the first prompt."""
    try:
        if not enabled or not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None
    except (AttributeError, OSError, ValueError):
        return None
    return asyncio.create_task(_notify(show))
