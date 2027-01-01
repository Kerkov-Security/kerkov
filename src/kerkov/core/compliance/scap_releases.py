"""Discover published ComplianceAsCode releases and cache verified archives."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Any, TypeVar

import aiofiles
import httpx
from pydantic import BaseModel, ConfigDict, Field

from kerkov.core.compliance.openscap import ScapProfileUnavailable
from kerkov.core.private_files import (
    FileLease,
    is_lease_busy,
    prepare_private_parent,
    write_private_json,
)

_T = TypeVar("_T")

RELEASES = "https://github.com/ComplianceAsCode/content/releases"
_API = "https://api.github.com/repos/ComplianceAsCode/content/releases"
_VERSION = r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}"
_REFRESH_SECONDS = 6 * 60 * 60
_ARCHIVE_LIMIT = 320 * 1024 * 1024
_ASSET_HOSTS = {
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
}


class ScapRelease(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    version: str = Field(pattern=f"^{_VERSION}$")
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    sha512: str = Field(pattern="^[0-9a-f]{128}$")
    size: int = Field(gt=0, le=_ARCHIVE_LIMIT)

    @property
    def name(self) -> str:
        return f"scap-security-guide-{self.version}"

    @property
    def url(self) -> str:
        return f"{RELEASES}/download/v{self.version}/{self.name}.zip"


@asynccontextmanager
async def cache_lock(directory: Path) -> AsyncIterator[None]:
    prepare_private_parent(directory, managed_parent=directory)
    if os.name != "nt" and directory.stat().st_uid != os.geteuid():
        raise ValueError("SCAP cache directory must be owned by you")
    path = directory / "generations.lock"
    while True:
        if path.is_symlink():
            raise ValueError("SCAP cache lock must not be a symlink")
        try:
            lease = FileLease(path)
            break
        except OSError as exc:
            # Windows also returns EACCES for contention. Only open errors have a filename.
            if exc.filename is not None or not is_lease_busy(exc):
                raise
            await asyncio.sleep(0.25)
    with closing(lease):
        yield


def release_cache(root: Path) -> Path:
    directory = root.expanduser().resolve() / "scap" / "upstream"
    if directory.resolve() != directory:
        raise ValueError("SCAP cache directory must not use symlinks")
    return directory


def _read_receipt(path: Path) -> ScapRelease | None:
    if path.is_symlink():
        raise ValueError("SCAP release metadata must not use symlinks")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Invalid SCAP release metadata")
    with path.open("rb") as handle:
        return ScapRelease.model_validate_json(handle.read(4097))


def _profile_receipt(directory: Path, key: str) -> Path:
    if not re.fullmatch(r"[a-z0-9-]{1,128}", key):
        raise ValueError("Invalid SCAP profile cache key")
    return directory / f"profile-{key}.json"


def current_release(root: Path, key: str | None = None) -> ScapRelease | None:
    directory = release_cache(root)
    if key is None:
        return _read_receipt(directory / "current.json")
    release = _read_receipt(_profile_receipt(directory, key))
    if release and _read_receipt(directory / f"v{release.version}.json") != release:
        raise ValueError("The cached SCAP profile does not match its verified release")
    return release


def _save_receipt(path: Path, release: ScapRelease) -> None:
    write_private_json(
        path, release.model_dump(), managed_parent=path.parent, prefix=".release-"
    )


@asynccontextmanager
async def _asset(client: httpx.AsyncClient, url: str) -> AsyncIterator[httpx.Response]:
    for _ in range(4):
        async with AsyncExitStack() as stack:
            try:
                response = await stack.enter_async_context(client.stream("GET", url))
                if response.is_redirect:
                    target = response.headers.get("Location", "")
                    parsed = httpx.URL(target)
                    if (
                        parsed.scheme != "https"
                        or parsed.host not in _ASSET_HOSTS
                        or parsed.port not in (None, 443)
                        or parsed.userinfo
                    ):
                        raise ValueError("Unexpected SCAP release download redirect")
                    url = target
                    continue
            except (httpx.RemoteProtocolError, httpx.InvalidURL) as exc:
                raise ValueError("Invalid SCAP release response or redirect") from exc
            response.raise_for_status()
            yield response
            return
    raise ValueError("Too many SCAP release download redirects")


async def _bounded(response: httpx.Response, limit: int) -> bytes:
    data = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=16384):
        if len(data) + len(chunk) > limit:
            raise ValueError("SCAP release metadata is too large")
        data.extend(chunk)
    return bytes(data)


def _metadata(data: Any, requested: str | None) -> tuple[str, int, str, str]:
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
        or not isinstance(data.get("tag_name"), str)
        or not re.fullmatch("v" + _VERSION, data["tag_name"])
        or not isinstance(data.get("assets"), list)
    ):
        raise ValueError("Expected a stable ComplianceAsCode release")
    version = data["tag_name"][1:]
    if requested and version != requested:
        raise ValueError("The SCAP release does not match the saved assessment")

    def asset(suffix: str, limit: int) -> tuple[int, str]:
        name = f"scap-security-guide-{version}.zip{suffix}"
        found = [
            a for a in data["assets"] if isinstance(a, dict) and a.get("name") == name
        ]
        if len(found) != 1:
            raise ValueError(f"Missing or ambiguous release file {name}")
        item = found[0]
        size, digest = item.get("size"), item.get("digest")
        if (
            item.get("state") != "uploaded"
            or item.get("browser_download_url")
            != f"{RELEASES}/download/v{version}/{name}"
            or type(size) is not int
            or not 0 < size <= limit
            or not isinstance(digest, str)
            or not re.fullmatch("sha256:[0-9a-f]{64}", digest)
        ):
            raise ValueError(f"Invalid release metadata for {name}")
        return size, digest.removeprefix("sha256:")

    size, digest = asset("", _ARCHIVE_LIMIT)
    _, checksum_digest = asset(".sha512", 1024)
    return version, size, digest, checksum_digest


async def _discover(client: httpx.AsyncClient, version: str | None) -> ScapRelease:
    suffix = f"tags/v{version}" if version else "latest"
    async with client.stream("GET", f"{_API}/{suffix}") as response:
        response.raise_for_status()
        data = await _bounded(response, 1024 * 1024)
    tag, size, digest, checksum_digest = _metadata(json.loads(data), version)
    name = f"scap-security-guide-{tag}.zip"
    async with _asset(client, f"{RELEASES}/download/v{tag}/{name}.sha512") as response:
        checksum = await _bounded(response, 1024)
    parts = checksum.split()
    if (
        hashlib.sha256(checksum).hexdigest() != checksum_digest
        or len(parts) != 2
        or parts[1] != name.encode()
    ):
        raise ValueError("SCAP release checksum file does not match GitHub")
    return ScapRelease(
        version=tag, size=size, sha256=digest, sha512=parts[0].decode("ascii")
    )


async def _download(
    client: httpx.AsyncClient, release: ScapRelease, path: Path
) -> None:
    size = 0
    sha256, sha512 = hashlib.sha256(), hashlib.sha512()
    async with _asset(client, release.url) as response:
        async with aiofiles.open(path, "xb") as handle:
            async for chunk in response.aiter_bytes(chunk_size=512 * 1024):
                size += len(chunk)
                if size > release.size:
                    raise ValueError("SCAP archive exceeds its published size")
                sha256.update(chunk)
                sha512.update(chunk)
                await handle.write(chunk)
    if size != release.size:
        raise ValueError("SCAP release download is incomplete")
    if sha256.hexdigest() != release.sha256 or sha512.hexdigest() != release.sha512:
        raise ValueError(
            "SCAP archive does not match its SHA-256 and SHA-512 checksums"
        )


@contextmanager
def open_release(path: Path, release: ScapRelease) -> Iterator[zipfile.ZipFile]:
    """Verify the same open file used for extraction, including on offline cache hits."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size != release.size:
        raise ValueError("Missing or invalid SCAP release archive")
    sha256, sha512 = hashlib.sha256(), hashlib.sha512()
    with path.open("rb") as handle:
        remaining = release.size
        while remaining and (chunk := handle.read(min(remaining, 1024 * 1024))):
            sha256.update(chunk)
            sha512.update(chunk)
            remaining -= len(chunk)
        if (
            remaining
            or handle.read(1)
            or sha256.hexdigest() != release.sha256
            or sha512.hexdigest() != release.sha512
        ):
            raise ValueError(
                "SCAP archive checksums do not match. Clear downloaded SCAP content and retry."
            )
        handle.seek(0)
        try:
            with zipfile.ZipFile(handle) as bundle:
                yield bundle
        except (zipfile.BadZipFile, RuntimeError, EOFError) as exc:
            raise ValueError("Invalid SCAP release archive") from exc


def _version_key(tag: str) -> tuple[int, ...]:
    return tuple(map(int, tag.split(".")))


def _fresh(path: Path) -> bool:
    return 0 <= time.time() - path.stat().st_mtime < _REFRESH_SECONDS


async def bind_release(
    root: Path,
    key: str,
    saved: dict[str, Any] | None,
    bind: Callable[[ScapRelease, Path], Awaitable[_T]],
) -> tuple[_T, bool]:
    """Share verified discovery and remember only compatible releases per profile."""
    directory = release_cache(root)
    requested = None
    if saved is not None:
        requested = saved.get("release")
        if not isinstance(requested, str) or not re.fullmatch(_VERSION, requested):
            raise ValueError("Missing or invalid saved SCAP release")
    async with cache_lock(directory):
        pointer = directory / "current.json"
        receipt = directory / f"v{requested}.json" if requested else pointer
        cached = _read_receipt(receipt)
        previous = None if requested else current_release(root, key)
        release = cached
        offline = False
        refresh = not requested and (cached is None or not _fresh(pointer))
        async with httpx.AsyncClient(
            timeout=30, trust_env=False, follow_redirects=False
        ) as client:
            try:
                if refresh or release is None:
                    release = await _discover(client, requested)
            except httpx.HTTPError as exc:
                if cached is None:
                    raise ValueError(
                        "Cannot check ComplianceAsCode releases. Check connectivity and retry."
                    ) from exc
                offline = True
            assert release is not None
            if saved is not None and (
                requested != release.version
                or saved.get("archive_sha256") != release.sha256
            ):
                raise ValueError("The saved SCAP release has changed")
            if cached and _version_key(release.version) < _version_key(cached.version):
                raise ValueError("Refusing an older ComplianceAsCode release")
            versioned = directory / f"v{release.version}.json"
            known = _read_receipt(versioned)
            if (known and known != release) or (
                cached and cached.version == release.version and cached != release
            ):
                raise ValueError(
                    "The published SCAP release changed under an existing tag"
                )
            archive = directory / f"{release.sha256}.zip"
            if archive.is_symlink():
                raise ValueError("SCAP release archive must not be a symlink")
            if not archive.is_file() or archive.stat().st_size != release.size:
                with tempfile.TemporaryDirectory(
                    prefix=".download-", dir=directory
                ) as stage:
                    candidate = Path(stage) / "release.zip"
                    try:
                        await _download(client, release, candidate)
                    except httpx.HTTPError as exc:
                        if not cached or requested or release == cached:
                            raise ValueError(
                                "Could not download the SCAP release from GitHub. Check connectivity and retry."
                            ) from exc
                        release, offline = cached, True
                        archive = directory / f"{release.sha256}.zip"
                    else:
                        candidate.replace(archive)
        if previous and _version_key(release.version) < _version_key(previous.version):
            raise ValueError("Refusing an older ComplianceAsCode release")
        unavailable = directory / f"unavailable-{key}.json"
        if (
            previous
            and previous != release
            and not refresh
            and _read_receipt(unavailable) == release
            and _fresh(unavailable)
        ):
            return await bind(previous, directory / f"{previous.sha256}.zip"), True

        def remember_release() -> None:
            if not known and not offline:
                _save_receipt(versioned, release)
            if refresh and not offline:
                _save_receipt(pointer, release)

        try:
            result = await bind(release, archive)
        except ScapProfileUnavailable:
            if requested:
                raise
            # The archive passed verification even if the first profile is absent.
            remember_release()
            if previous is None or previous == release:
                raise
            result = await bind(previous, directory / f"{previous.sha256}.zip")
            _save_receipt(unavailable, release)
            return result, True
        remember_release()
        if not requested and previous != release:
            _save_receipt(_profile_receipt(directory, key), release)
        return result, offline
