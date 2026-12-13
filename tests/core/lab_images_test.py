"""Exercise the package boundary with tiny offline fixtures."""

import asyncio
import hashlib
import io
import struct
import tarfile
import zipfile
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from kerkov.core import lab_images as images
from kerkov.core.lab_power import LabPowerError
from kerkov.core.vulhub.catalog import Lab
from kerkov.core.vulnhub.catalog import _machine

PATH = "/entry/example,1/"
LINK = "https://download.vulnhub.com/example/training.ova"


def _release(url=LINK):
    return f"""
    <div id="release"><li>Name: Training</li></div>
    <div id="fileinfo"><ul><li>Filename: training.ova</li><li>SHA1: {'a'*40}</li></ul></div>
    <a href="{url}">Mirror</a>
    """.encode()


def test_vm_mirror_matches_the_selected_release_and_checksum():
    data = _release()
    entry = _machine(PATH, data)
    assert images._mirror(entry, data) == (LINK, "sha1", "a" * 40)
    for url in (
        LINK.replace("https:", "http:"),
        LINK.replace("vulnhub.com", "vulnhub.com.invalid"),
        LINK.replace("/example/", "/../"),
        LINK + "?redirect=other",
        LINK.replace("training", "other"),
    ):
        with pytest.raises(LabPowerError):
            images._mirror(entry, _release(url))
    with pytest.raises(LabPowerError, match="changed"):
        images._mirror(replace(entry, files=[]), data)


def test_docker_uses_only_the_image_from_an_eligible_manifest():
    data = b"version: '2'\nservices:\n  app:\n    image: vulhub/demo:1.0\n    ports: ['8080:80']"
    with patch.object(images, "fetch_catalog", AsyncMock(return_value=data)) as fetch:
        entry = Lab("example/test", "Lab", "Demo", [], [])
        assert asyncio.run(images.docker_image(entry)) == "docker.io/vulhub/demo:1.0"
        fetch.assert_awaited_once_with(
            "https://raw.githubusercontent.com/vulhub/vulhub/master/example/test/docker-compose.yml"
        )
        with pytest.raises(LabPowerError):
            asyncio.run(images.docker_image(replace(entry, path="../test")))
        assert fetch.await_count == 1


@pytest.mark.parametrize(
    "manifest",
    [
        "services: {app: {image: other/image:1}}",
        "services: {app: {image: vulhub/app:1, build: .}}",
        "services: {app: {image: vulhub/app:1, volumes: [data]}}",
        "services: {app: {image: vulhub/app:1, privileged: true}}",
        "services: {app: {image: vulhub/app:1, command: anything}}",
        "services: {app: {image: vulhub/app:1, environment: [HOST]}}",
        "services: {app: {image: vulhub/app:1, network_mode: host}}",
        "services: {app: {image: vulhub/app:1}, second: {image: other/image}}",
        "services: {app: {image: 'vulhub/a:1 --other'}}",
        "services: {app: &a {image: vulhub/app:1}}",
        "services: {app: {image: !test vulhub/app:1}}",
        "services: {app: {image: '$IMAGE'}}",
        "include: setup.yml\nservices: {}",
        "null",
        pytest.param("z" * 65537, id="oversize"),
    ],
)
def test_untrusted_manifests_are_rejected(manifest):
    with pytest.raises(LabPowerError):
        images._image(manifest.encode())


def _disk(extent='RW 100 SPARSE "disk.vmdk"'):
    header = bytearray(512)
    header[:4] = b"KDMV"
    struct.pack_into("<QQQQ", header, 12, 100, 10, 1, 1)
    spec = f'createType="streamOptimized"\nparentCID=ffffffff\n{extent}\n'
    return bytes(header) + spec.encode().ljust(512, b"\0")


def _tar(*members):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as package:
        for name, content in members:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            package.addfile(info, io.BytesIO(content))
    return data.getvalue()


@pytest.mark.parametrize("wrapped", [True, False])
def test_read_only_the_disk_to_a_fixed_filename(tmp_path, wrapped):
    body = _tar(("anything.ovf", b"ignored"), ("disk.vmdk", _disk()))
    if wrapped:
        path = tmp_path / "package.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("../outside.ova", body)
            z.writestr("../other.txt", b"ignored")
    else:
        path = tmp_path / "package.ova"
        path.write_bytes(body)
    disk = images._appliance_disk(path)
    assert disk == tmp_path / "disk.vmdk" and disk.read_bytes() == _disk()
    assert not (tmp_path.parent / "other.txt").exists()


def test_virtualbox_stream_export_is_verified_and_kept_read_only(tmp_path, monkeypatch):
    # Same disk layout as Matrix-Breakout 2. The embedded extent name differs
    # from both the OVA member and our fixed staging name.
    header = bytearray(512)
    header[:4] = b"KDMV"
    struct.pack_into("<IIQQQQ", header, 4, 3, 196609, 10485760, 128, 1, 2)
    descriptor = (
        b"# Disk DescriptorFile\nversion=1 \nCID=7b5ce296 \nparentCID=ffffffff \n"
        b'createType="streamOptimized" \n\n# Extent description\n'
        b'RDONLY 10485760 SPARSE "generated-stream.vmdk"\n'
        b'ddb.adapterType = "ide"\n'
    )
    disk = bytes(header) + descriptor.ljust(1024, b"\0")
    body = _tar(("vm.ovf", b"ignored"), ("vm.mf", b"ignored"), ("vm-disk1.vmdk", disk))
    checksum = hashlib.sha1(body, usedforsecurity=False).hexdigest()
    data = _release().replace(b"a" * 40, checksum.encode())
    monkeypatch.setattr(images, "fetch_catalog", AsyncMock(return_value=data))
    client = httpx.AsyncClient

    def serve(request):
        assert str(request.url) == LINK
        return httpx.Response(200, stream=httpx.ByteStream(body))

    monkeypatch.setattr(
        images.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(serve), **kw),
    )
    mirror = asyncio.run(images.vm_mirror(_machine(PATH, data)))
    progress = []
    target = asyncio.run(images.vm_disk(mirror, tmp_path, progress.append))
    assert "Checksum matched" in progress[-1]
    assert target.name == "disk.vmdk"
    assert target.read_bytes() == disk


@pytest.mark.parametrize(
    "members",
    [
        [("settings.ovf", b"only a descriptor")],
        [("one.vmdk", _disk()), ("two.vmdk", _disk())],
        [("disk.vmdk", _disk('RW 100 FLAT "device"'))],
        [("disk.vmdk", _disk('RW 100 SPARSE "../outside.vmdk"'))],
        [("disk.vmdk", _disk('RW 100 SPARSE "disk.vmdk"\nparentFileNameHint="other"'))],
        [("disk.vmdk", _disk('RDONLY 100 SPARSE "../outside.vmdk"'))],
        [("disk.vmdk", _disk('RDONLY 100 FLAT "host.vmdk"'))],
        [("disk.vmdk", _disk('RDONLY 100 SPARSE "disk.vmdk"\nparentCID=12345678'))],
        [("disk.vmdk", _disk('RDONLY 100 SPARSE "disk.vmdk"\ncreateType="other"'))],
        [("disk.vmdk", _disk('RDONLY 101 SPARSE "disk.vmdk"'))],
        [
            (
                "disk.vmdk",
                _disk('RDONLY 100 SPARSE "disk.vmdk"\nRW 100 SPARSE "other.vmdk"'),
            )
        ],
        [
            (
                "disk.vmdk",
                _disk('RDONLY 100 SPARSE "disk.vmdk"').replace(
                    b"streamOptimized", b"monolithicSparse"
                ),
            )
        ],
        [("disk.vdi", bytes(2048))],
    ],
)
def test_unsupported_and_external_disks_are_refused(tmp_path, members):
    path = tmp_path / "package.ova"
    path.write_bytes(_tar(*members))
    with pytest.raises(LabPowerError):
        images._appliance_disk(path)


def test_setup_explains_why_the_package_was_rejected(tmp_path):
    data = _release().replace(b"SHA1", b"MD5")
    with pytest.raises(LabPowerError, match="checksum"):
        images._mirror(_machine(PATH, data), data)
    archive = tmp_path / "test.ova"
    archive.write_bytes(_tar(("a.vmdk", _disk()), ("b.vmdk", _disk())))
    with pytest.raises(LabPowerError, match="multiple disks"):
        images._appliance_disk(archive)
    disk = tmp_path / "other.vmdk"
    disk.write_bytes(_disk("RDONLY 100 SPARSE")[:-1])
    with pytest.raises(LabPowerError, match="standalone"):
        images._disk_header(disk)


def test_download_enforces_hash_size_and_no_redirects(tmp_path, monkeypatch):
    client = httpx.AsyncClient
    data = b"tiny offline fixture"
    digest = hashlib.sha256(data).hexdigest()

    def download(name, expected, code=200):
        def serve(request):
            assert str(request.url) == LINK
            return httpx.Response(
                code,
                headers={"Location": "https://example.invalid/other"},
                stream=httpx.ByteStream(data),
            )

        monkeypatch.setattr(
            images.httpx,
            "AsyncClient",
            lambda **kw: client(transport=httpx.MockTransport(serve), **kw),
        )
        asyncio.run(
            images._download(
                LINK, "sha256", expected, tmp_path / name, lambda msg: None
            )
        )

    download("match", digest)
    assert (tmp_path / "match").read_bytes() == data
    with pytest.raises(LabPowerError, match="checksum"):
        download("bad", "a" * 64)
    with pytest.raises(httpx.HTTPStatusError):
        download("redirect", digest, 302)
    monkeypatch.setattr(images, "MAX_DOWNLOAD", 1)
    with pytest.raises(LabPowerError, match="large"):
        download("big", digest)
