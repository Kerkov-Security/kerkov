"""Best-effort daily release notices for installed interactive sessions."""

import asyncio
import json
import re
import sys
import time
from contextlib import closing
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
from kerkov.core.tls import shared_tls_context

_RELEASE_URL = "https://api.github.com/repos/Kerkov-Security/kerkov/releases/latest"
_INSTALL_URL = "https://raw.githubusercontent.com/Kerkov-Security/kerkov/main/install"
_DAY = 24 * 60 * 60


def _version(value: str) -> tuple[int, ...]:
    parts = value.split(".")
    if len(parts) != 3 or not all(
        re.fullmatch(r"0|[1-9][0-9]*", part) for part in parts
    ):
        raise ValueError("Expected a stable X.Y.Z release")
    return tuple(map(int, parts))


def _upgrade_command(latest: str) -> str:
    distribution = metadata.distribution("kerkov")
    installer = (distribution.read_text("INSTALLER") or "").strip()
    if installer == "uv":
        source = json.loads(distribution.read_text("direct_url.json") or "{}")
        if source.get("vcs_info", {}).get("vcs") == "git":
            return "uv tool upgrade kerkov"
    web = web_dependencies_available()
    if installer == "pip":
        package = "kerkov[web]" if web else "kerkov"
        wheel = (
            f"https://github.com/Kerkov-Security/kerkov/releases/download/v{latest}/"
            f"kerkov-{latest}-py3-none-any.whl"
        )
        return f'python -m pip install --upgrade "{package} @ {wheel}"'
    if sys.platform == "win32":
        command = f"irm {_INSTALL_URL}.ps1"
        return (
            f"& ([scriptblock]::Create(({command}))) --web"
            if web
            else f"{command} | iex"
        )
    return f"curl -fsSL {_INSTALL_URL}.sh | bash" + (" -s -- --web" if web else "")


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
        saved = load_json_file(cache)
        checked_at = saved.get("checked_at")
        if isinstance(checked_at, (float, int)) and abs(now - checked_at) < _DAY:
            latest = saved.get("latest")
            return latest if isinstance(latest, str) else ""
        # Reserve the interval before any network I/O, including failed requests.
        _save(cache, now, "")
        return None


async def _latest_release() -> str:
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
        current = _version(await asyncio.to_thread(metadata.version, "kerkov"))
        cache = Path.home() / ".kerkov" / "cache" / "update-check.json"
        now = time.time()
        latest = await asyncio.to_thread(_cached_release, cache, now)
        if latest is None:
            latest = await _latest_release()
            if latest:
                _version(latest)
                await asyncio.to_thread(_save, cache, now, latest)
        if latest and _version(latest) > current:
            command = await asyncio.to_thread(_upgrade_command, latest)
            show(f"Kerkov {latest} is available. Upgrade with {command}")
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
