"""Resolve a limited set of catalog artifacts without running downloaded manifests."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import shutil
import struct
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import IO

import httpx
import yaml  # type: ignore[import-untyped]
from bs4 import BeautifulSoup

from kerkov.core.lab_catalog import fetch_catalog
from kerkov.core.lab_power import LabPowerError
from kerkov.core.vulhub.catalog import LAB_PATH, Lab
from kerkov.core.vulnhub.catalog import ENTRY, ORIGIN, Machine, _machine

Progress = Callable[[str], None]
MAX_DOWNLOAD = 4 * 1024**3
MAX_DISK = 16 * 1024**3
CHUNK = 1024**2
INVALID_PACKAGE = "Kerkov could not read this OVA or ZIP safely. Try another release or add an existing VM."
UNSUPPORTED_DISK = (
    "Kerkov could not verify a standalone VDI or sparse VMDK disk. "
    "Split disks, parent images and external devices require manual setup."
)
UNSUPPORTED_LAB = (
    "Automatic setup supports a single prebuilt Vulhub image without mounts, "
    "builds or custom settings. You can still add an existing lab."
)


def catalog_tag(entry: Machine | Lab) -> str:
    if isinstance(entry, Machine) and ENTRY.fullmatch(entry.path):
        return "vulnhub:" + entry.path.split(",")[1][:-1]
    if (
        isinstance(entry, Lab)
        and len(entry.path) <= 57
        and LAB_PATH.fullmatch(entry.path)
    ):
        return "vulhub:" + entry.path
    raise LabPowerError("Choose a lab from the catalog.")


def _image(data: bytes) -> str:
    # Compose has host interpolation, hooks, builds and arbitrary mounts. Only
    # a Docker Hub image reference crosses this boundary. Never run Compose.
    if len(data) > 64 * 1024:
        raise LabPowerError(UNSUPPORTED_LAB)
    try:
        if any(
            isinstance(
                t,
                (yaml.tokens.AliasToken, yaml.tokens.AnchorToken, yaml.tokens.TagToken),
            )
            for t in yaml.scan(data)
        ):
            raise LabPowerError(UNSUPPORTED_LAB)
        manifest = yaml.safe_load(data)
    except (yaml.YAMLError, RecursionError, ValueError):
        raise LabPowerError(UNSUPPORTED_LAB) from None
    if not isinstance(manifest, dict) or set(manifest) - {"version", "services"}:
        raise LabPowerError(UNSUPPORTED_LAB)
    services = manifest.get("services")
    if not isinstance(services, dict) or len(services) != 1:
        raise LabPowerError(UNSUPPORTED_LAB)
    service = next(iter(services.values()))
    if not isinstance(service, dict) or set(service) - {
        "image",
        "ports",
        "expose",
        "restart",
    }:
        raise LabPowerError(UNSUPPORTED_LAB)
    image = service.get("image")
    if not isinstance(image, str) or not re.fullmatch(
        r"vulhub/[a-z0-9][a-z0-9._-]{0,100}(?::[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}|@sha256:[0-9a-f]{64})",
        image,
    ):
        raise LabPowerError(UNSUPPORTED_LAB)
    return "docker.io/" + image


async def docker_image(entry: Lab) -> str:
    catalog_tag(entry)
    base = "https://raw.githubusercontent.com/vulhub/vulhub/master/"
    try:
        data = await fetch_catalog(base + entry.path + "/docker-compose.yml")
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise LabPowerError(
            "Could not load the Vulhub image details. Retry later."
        ) from None
    return await asyncio.to_thread(_image, data)


def _mirror(entry: Machine, data: bytes) -> tuple[str, str, str]:
    # Match the exact release that was on screen. A changed artifact needs
    # a fresh selection, including its published transfer checksum.
    current = _machine(entry.path, data)
    if current.files != entry.files or current.name != entry.name:
        raise LabPowerError("The release changed. Reopen the catalog and try again.")
    links = BeautifulSoup(data, "lxml").select("a[href]")
    choices = set()
    for file in current.files:
        name = file.get("Filename", "")
        if not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,159}\.(?:ova|zip)", name, re.I
        ):
            continue
        algorithm = "SHA256" if file.get("SHA256") else "SHA1"
        digest = file.get(algorithm, "").lower()
        if len(digest) != (64 if algorithm == "SHA256" else 40) or not re.fullmatch(
            r"[a-f0-9]+", digest
        ):
            continue
        for link in links:
            url = str(link["href"])
            if re.fullmatch(
                r"https://download\.vulnhub\.com/(?:[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,127}/){1,4}"
                + re.escape(name),
                url,
            ):
                choices.add((url, algorithm.lower(), digest))
    if not choices:
        raise LabPowerError(
            "This release has no matching VulnHub OVA or ZIP mirror with a "
            "published SHA-1 or SHA-256 checksum. Try another release."
        )
    if len(choices) > 1:
        raise LabPowerError(
            "This release has multiple matching downloads. Choose a single-image "
            "release or add an existing VM."
        )
    return choices.pop()


async def _download(
    url: str, algorithm: str, expected: str, target: Path, report: Progress
) -> None:
    checksum = hashlib.new(algorithm, usedforsecurity=False)
    size = 0
    async with httpx.AsyncClient(
        follow_redirects=False, timeout=30, headers={"Accept-Encoding": "identity"}
    ) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            total = int(response.headers.get("content-length", "0"))
            limit = min(
                MAX_DOWNLOAD, shutil.disk_usage(target.parent).free - 512 * CHUNK
            )
            if total > limit or limit <= 0:
                raise LabPowerError(
                    "The VM exceeds available disk space or the 4 GiB download limit."
                )
            with target.open("xb") as output:
                async for chunk in response.aiter_raw(CHUNK):
                    size += len(chunk)
                    if size > limit:
                        raise LabPowerError(
                            "The VM download is too large for automatic setup."
                        )
                    checksum.update(chunk)
                    await asyncio.to_thread(output.write, chunk)
                    if size % (32 * CHUNK) == 0:
                        report(f"Downloading VM · {size // CHUNK} MiB received")
    if not size or not hmac.compare_digest(checksum.hexdigest(), expected):
        raise LabPowerError("VM checksum mismatch. Nothing was imported.")


def _disk_header(path: Path) -> None:
    """Only standalone normal VDI and single-extent sparse VMDK files are eligible."""
    with path.open("rb") as stream:
        header = stream.read(512)
        if len(header) == 512 and path.suffix == ".vdi":
            magic, version, _, kind = struct.unpack_from("<IIII", header, 64)
            if (
                (magic, version) == (0xBEDA107F, 0x00010001)
                and kind in (1, 2)
                and not any(header[424:456])
            ):
                return
        if len(header) != 512 or header[:4] != b"KDMV" or path.suffix != ".vmdk":
            raise LabPowerError(UNSUPPORTED_DISK)
        capacity, _, offset, sectors = struct.unpack_from("<QQQQ", header, 12)
        if (
            not 0 < offset <= 128
            or not 0 < sectors <= 128
            or not 0 < capacity <= 256 * 1024**2
        ):
            raise LabPowerError(UNSUPPORTED_DISK)
        stream.seek(offset * 512)
        raw = stream.read(sectors * 512)
        if len(raw) != sectors * 512:
            raise LabPowerError(UNSUPPORTED_DISK)
        try:
            descriptor = raw.split(b"\0", 1)[0].decode("ascii")
        except UnicodeDecodeError:
            raise LabPowerError(UNSUPPORTED_DISK) from None
        # Exclude raw devices, split extents, backing chains and external paths.
        lines = [
            line.strip()
            for line in descriptor.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        extents = [line for line in lines if "=" not in line]
        fields: dict[str, str] = {}
        for line in lines:
            if "=" not in line:
                continue
            key, value = (part.strip() for part in line.split("=", 1))
            if key in fields or not re.fullmatch(
                r"version|encoding|CID|parentCID|createType|ddb\.[\w.]+", key
            ):
                raise LabPowerError(UNSUPPORTED_DISK)
            fields[key] = value
        # VirtualBox exports stream-optimized disks with an RDONLY extent.
        # We only read that extent to clone it into a new writable VDI.
        kind = fields.get("createType")
        access = "(?:RW|RDONLY)" if kind == '"streamOptimized"' else "RW"
        if (
            kind not in ('"streamOptimized"', '"monolithicSparse"')
            or fields.get("parentCID", "").lower() != "ffffffff"
            or len(extents) != 1
            or not re.fullmatch(
                rf'{access} +{capacity} +SPARSE +"[a-zA-Z0-9_. -]+\.vmdk"',
                extents[0],
                re.I,
            )
        ):
            raise LabPowerError(UNSUPPORTED_DISK)


def _copy(stream: IO[bytes], size: int, path: Path) -> None:
    if (
        not 0 < size <= MAX_DISK
        or size > shutil.disk_usage(path.parent).free - 512 * CHUNK
    ):
        raise LabPowerError("Not enough free space or the extracted VM exceeds 16 GiB.")
    with path.open("xb") as output:
        while size:
            data = stream.read(min(size, CHUNK))
            if not data:
                raise LabPowerError(INVALID_PACKAGE)
            output.write(data)
            size -= len(data)


def _check_zip_directory(archive: Path) -> None:
    """Bound the ZIP directory before ZipFile allocates its members."""
    size = archive.stat().st_size
    with archive.open("rb") as stream:
        stream.seek(max(0, size - 65557))
        tail = stream.read()
    index = tail.rfind(b"PK\x05\x06")
    if index < 0 or index + 22 > len(tail):
        raise LabPowerError(INVALID_PACKAGE)
    disk, start, on_disk, count, length, offset, comment = struct.unpack_from(
        "<HHHHIIH", tail, index + 4
    )
    if (
        disk
        or start
        or on_disk != count
        or not 1 <= count <= 128
        or length > CHUNK
        or offset + length + 22 + comment != size
        or index + 22 + comment != len(tail)
        or tail[max(0, index - 20) : index].startswith(b"PK\x06\x07")
    ):
        raise LabPowerError(INVALID_PACKAGE)


def _appliance_disk(archive: Path) -> Path:
    """Copy one disk to a fixed filename. Never import the guest's host settings."""
    directory = archive.parent
    if archive.suffix == ".zip":
        _check_zip_directory(archive)
        with zipfile.ZipFile(archive) as package:
            members = package.infolist()
            files = [
                m
                for m in members
                if m.filename.lower().endswith((".vdi", ".vmdk", ".ova"))
            ]
            if len(files) != 1:
                raise LabPowerError(
                    "This ZIP must contain exactly one OVA, VDI or VMDK."
                )
            if (
                len(members) > 128
                or files[0].flag_bits & 1
                or files[0].compress_type
                not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            ):
                raise LabPowerError(INVALID_PACKAGE)
            disk = directory / ("disk" + Path(files[0].filename).suffix.lower())
            with package.open(files[0]) as source:
                _copy(source, files[0].file_size, disk)
            if disk.suffix != ".ova":
                _disk_header(disk)
                return disk
            archive = disk
    # An OVA is an uncompressed tar. Do not extract paths, links, extensions,
    # shared folders or VM configuration from the appliance.
    found = None
    with archive.open("rb") as stream:
        for _ in range(128):
            header = stream.read(512)
            if not header or header == bytes(512):
                break
            member = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
            if (
                member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                or member.size < 0
            ):
                raise LabPowerError(INVALID_PACKAGE)
            suffix = Path(member.name).suffix.lower()
            if suffix in (".vdi", ".vmdk"):
                if found:
                    raise LabPowerError(
                        "This OVA contains multiple disks. Add an existing VM."
                    )
                found = directory / ("disk" + suffix)
                _copy(stream, member.size, found)
            elif suffix in (".ovf", ".mf", ".cert") and member.size < 4 * CHUNK:
                stream.seek(member.size, 1)
            else:
                raise LabPowerError(INVALID_PACKAGE)
            stream.seek(-member.size % 512, 1)
        else:
            raise LabPowerError(INVALID_PACKAGE)
    if found is None:
        raise LabPowerError("This OVA contains no VDI or VMDK disk.")
    _disk_header(found)
    return found


async def vm_mirror(entry: Machine) -> tuple[str, str, str]:
    """Check the selected release before opening an installer or downloading a disk."""
    catalog_tag(entry)
    try:
        data = await fetch_catalog(ORIGIN + entry.path)
        return await asyncio.to_thread(_mirror, entry, data)
    except LabPowerError:
        raise
    except (httpx.HTTPError, TimeoutError, ValueError):
        raise LabPowerError(
            "Could not check the VulnHub release. Reopen the catalog and try again."
        ) from None


async def vm_disk(
    mirror: tuple[str, str, str], directory: Path, report: Progress
) -> Path:
    url, algorithm, digest = mirror
    try:
        target = directory / ("download" + Path(url).suffix.lower())
        report("Downloading the VM from VulnHub…")
        await _download(url, algorithm, digest, target, report)
        report("Checksum matched. Preparing the virtual disk…")
        # Join the disk writer before the private temporary directory is retired.
        task = asyncio.create_task(asyncio.to_thread(_appliance_disk, target))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise
    except LabPowerError:
        raise
    except (httpx.HTTPError, TimeoutError):
        raise LabPowerError(
            "The VulnHub download failed. Check the mirror and retry."
        ) from None
    except OSError:
        raise LabPowerError(
            "Could not read or write the VM files. Check free space and permissions in the local lab folder."
        ) from None
    except (
        ValueError,
        tarfile.TarError,
        zipfile.BadZipFile,
        NotImplementedError,
    ):
        raise LabPowerError(INVALID_PACKAGE) from None
