"""Shared original VulnHub archives, separate from VM staging and live disks."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import os
import re
import stat
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from kerkov.core.browser.persistent_profile import ProfileLease
from kerkov.core.lab_power import LabPowerError
from kerkov.core.private_files import prepare_private_parent, write_private_json
from kerkov.core.vulnhub.catalog import ENTRY, Machine

MAX_DOWNLOAD = 4 * 1024**3
_ARCHIVES = ("archive.ova", "archive.zip")
_METADATA = "metadata.json"
_PARTIAL = ".download.part"
_CACHE_ERROR = "Could not access the VulnHub cache. Check its location and permissions."
_T = TypeVar("_T")


async def disk_work(function: Callable[..., _T], *args: Any) -> _T:
    """Keep leases and temporary files alive until their worker has finished."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def release_files(entry: Machine) -> Iterator[tuple[str, str, str]]:
    """Use the same strongest published checksum for display, reuse and setup."""
    for file in entry.files:
        name = file.get("Filename", "")
        if not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}\.(?:ova|zip)", name, re.I
        ):
            continue
        algorithm = "SHA256" if file.get("SHA256") else "SHA1"
        digest = file.get(algorithm, "").lower()
        if len(digest) == (64 if algorithm == "SHA256" else 40) and re.fullmatch(
            r"[a-f0-9]+", digest
        ):
            yield name, algorithm.lower(), digest


def _key(entry: Machine) -> str:
    if not ENTRY.fullmatch(entry.path):
        raise LabPowerError("Choose a release from the VulnHub catalog.")
    return entry.path.split(",")[1][:-1]


def _check(path: Path, *, directory: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (sys.platform != "win32" and info.st_uid != os.geteuid())
        or (directory and not stat.S_ISDIR(info.st_mode))
        or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))
    ):
        raise LabPowerError(_CACHE_ERROR)
    return info


def _directory(key: str | None = None, *, create: bool = False) -> Path | None:
    path = Path.home().resolve()
    for name in (".kerkov", "cache", "vulnhub", key):
        if name is None:
            break
        path = path / name
        exists = _check(path, directory=True)
        if create:
            prepare_private_parent(path, managed_parent=path)
        elif not exists:
            return None
    return path


def _releases() -> Iterator[Path]:
    root = _directory()
    if root:
        for folder in root.iterdir():
            if re.fullmatch(r"[1-9][0-9]{0,8}", folder.name) and _check(
                folder, directory=True
            ):
                yield folder


def _check_folder(folder: Path) -> None:
    # A wait for another client or a large download can outlast a folder change.
    if _directory(folder.name) != folder:
        raise LabPowerError(_CACHE_ERROR)


def _lease(folder: Path, stack: ExitStack) -> bool:
    _check_folder(folder)
    _check(folder / ".kerkov.lock")
    try:
        lease = ProfileLease(folder)
    except OSError as exc:
        if exc.filename is None and exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    stack.callback(lease.close)
    return True


def _record(
    entry: Machine, filename: str, algorithm: str, digest: str, size: int
) -> dict[str, str | int]:
    return {
        "release": entry.path,
        "filename": filename,
        "algorithm": algorithm,
        "digest": digest,
        "bytes": size,
    }


def _matches(folder: Path, expected: dict[str, str | int]) -> bool:
    path = folder / _METADATA
    info = _check(path)
    if not info or info.st_size > 4096:
        return False
    try:
        return bool(json.loads(path.read_bytes()) == expected)
    except (FileNotFoundError, ValueError, RecursionError):
        return False


def _info(entry: Machine | None) -> dict[str, int]:
    selected = _key(entry) if entry is not None else None
    total = count = cached = 0
    for folder in _releases():
        for name in _ARCHIVES:
            info = _check(folder / name)
            if not info:
                continue
            total += info.st_size
            count += 1
            if entry and folder.name == selected and 0 < info.st_size <= MAX_DOWNLOAD:
                for file, algorithm, digest in release_files(entry):
                    if name == "archive" + Path(file).suffix.lower() and _matches(
                        folder, _record(entry, file, algorithm, digest, info.st_size)
                    ):
                        cached = info.st_size
    return {"bytes": total, "count": count, "cached_bytes": cached}


async def cache_info(entry: Machine | None = None) -> dict[str, int]:
    """Report archive sizes without hashing multi-gigabyte downloads on page load."""
    try:
        return await asyncio.to_thread(_info, entry)
    except OSError:
        raise LabPowerError(_CACHE_ERROR) from None


def _clear() -> None:
    # Check every lease before deleting anything. Keep lock files in place so
    # another process cannot acquire a second lock by recreating their paths.
    with ExitStack() as stack:
        paths = []
        for folder in _releases():
            if not any(
                _check(folder / name)
                for name in (".kerkov.lock", _METADATA, *_ARCHIVES, _PARTIAL)
            ):
                continue
            if not _lease(folder, stack):
                raise LabPowerError("The VulnHub cache is in use. Retry after setup.")
            for name in (_METADATA, *_ARCHIVES, _PARTIAL):
                if _check(folder / name):
                    paths.append(folder / name)
        for path in paths:
            _check_folder(path.parent)
            path.unlink()


async def clear_cache() -> None:
    """Remove only known cached archives and their metadata."""
    try:
        await disk_work(_clear)
    except OSError:
        raise LabPowerError(_CACHE_ERROR) from None


def _verified(
    target: Path, entry: Machine, filename: str, algorithm: str, digest: str
) -> bool:
    info = _check(target)
    if not info or not 0 < info.st_size <= MAX_DOWNLOAD:
        return False
    if not _matches(
        target.parent, _record(entry, filename, algorithm, digest, info.st_size)
    ):
        return False
    with target.open("rb") as stream:
        actual = hashlib.file_digest(
            stream, lambda: hashlib.new(algorithm, usedforsecurity=False)
        )
    if hmac.compare_digest(actual.hexdigest(), digest):
        return True
    # A failed replacement download must not leave a known bad copy advertised.
    _check_folder(target.parent)
    (target.parent / _METADATA).unlink()
    target.unlink()
    return False


def _discard_partial(folder: Path) -> None:
    _check_folder(folder)
    partial = folder / _PARTIAL
    if _check(partial):
        partial.unlink()


def _publish(
    target: Path, entry: Machine, filename: str, algorithm: str, digest: str
) -> None:
    folder = target.parent
    _check_folder(folder)
    partial = folder / _PARTIAL
    info = _check(partial)
    if not info or not 0 < info.st_size <= MAX_DOWNLOAD:
        raise LabPowerError(_CACHE_ERROR)
    metadata = folder / _METADATA
    if _check(metadata):
        metadata.unlink()
    partial.replace(target)
    try:
        write_private_json(
            metadata,
            _record(entry, filename, algorithm, digest, info.st_size),
            managed_parent=folder,
            prefix=".metadata-",
        )
    except BaseException:
        target.unlink()
        raise
    for name in _ARCHIVES:
        if name != target.name and _check(folder / name):
            (folder / name).unlink()


@asynccontextmanager
async def cached_archive(
    entry: Machine,
    mirror: tuple[str, str, str],
    report: Callable[[str], None],
    download: Callable[[Path], Awaitable[None]],
) -> AsyncIterator[Path]:
    """Hold the release lease through extraction so clearing cannot race a reader."""
    url, algorithm, digest = mirror
    filename = url.rsplit("/", 1)[-1]
    if (filename, algorithm, digest) not in release_files(entry):
        raise LabPowerError("The release changed. Reopen the catalog and try again.")
    with ExitStack() as stack:
        folder = await asyncio.to_thread(_directory, _key(entry), create=True)
        if folder is None:
            raise LabPowerError(_CACHE_ERROR)
        while not await disk_work(_lease, folder, stack):
            await asyncio.sleep(0.25)
        target = folder / ("archive" + Path(filename).suffix.lower())
        args = (target, entry, filename, algorithm, digest)
        report("Checking the VulnHub download cache…")
        if await disk_work(_verified, *args):
            report("Verified the cached VulnHub download.")
        else:
            await disk_work(_discard_partial, folder)
            report("Downloading the VM from VulnHub…")
            try:
                await download(folder / _PARTIAL)
                await disk_work(_publish, *args)
            finally:
                await disk_work(_discard_partial, folder)
        yield target
