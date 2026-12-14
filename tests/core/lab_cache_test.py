"""Exercise the shared download cache with local OVA and ZIP fixtures."""

import asyncio
import hashlib
import io
import os
import stat
import struct
import tarfile
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from kerkov.core import lab_cache, lab_images
from kerkov.core.lab_power import LabPowerError
from kerkov.core.vulnhub.catalog import Machine


def _package(extension="ova", marker=0):
    disk = bytearray(512)
    disk[0] = marker
    struct.pack_into("<IIII", disk, 64, 0xBEDA107F, 0x00010001, 0, 1)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as package:
        info = tarfile.TarInfo("machine.vdi")
        info.size = len(disk)
        package.addfile(info, io.BytesIO(disk))
    if extension == "ova":
        return buffer.getvalue()
    wrapped = io.BytesIO()
    with zipfile.ZipFile(wrapped, "w") as package:
        package.writestr("source.ova", buffer.getvalue())
    return wrapped.getvalue()


def _release(body, extension="ova", algorithm="sha256", key=7):
    filename = "vm." + extension
    digest = hashlib.new(algorithm, body, usedforsecurity=False).hexdigest()
    entry = Machine(
        f"/entry/example,{key}/",
        "Demo",
        "Linux",
        extension,
        "Enabled",
        [{"Filename": filename, algorithm.upper(): digest.upper()}],
    )
    url = "https://download.vulnhub.com/test/" + filename
    return entry, (url, algorithm, digest)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path / ".kerkov" / "cache" / "vulnhub"


@pytest.fixture
def serve(monkeypatch):
    client = httpx.AsyncClient
    responses = []
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(responses.pop(0)))

    monkeypatch.setattr(
        lab_images.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handle), **kw),
    )
    return responses, requests


async def _prepare(release, folder):
    folder.mkdir()
    return await lab_images.vm_disk(*release, folder, lambda message: None)


@pytest.mark.parametrize("extension,algorithm", [("ova", "sha1"), ("zip", "sha256")])
def test_shared_verified_original_is_reused_outside_staging(
    cache, tmp_path, serve, extension, algorithm
):
    responses, requests = serve
    body = _package(extension)
    responses.append(body)
    release = _release(body, extension, algorithm)
    assert asyncio.run(lab_cache.cache_info()) == {
        "count": 0,
        "bytes": 0,
        "cached_bytes": 0,
    }
    assert not cache.exists()
    first = asyncio.run(_prepare(release, tmp_path / "a"))
    second = asyncio.run(_prepare(release, tmp_path / "b"))
    assert first != second and first.read_bytes() == second.read_bytes()
    assert len(requests) == 1
    directory = cache / "7"
    archive = directory / ("archive." + extension)
    assert archive.read_bytes() == body
    assert not list(directory.glob("disk.*"))
    if os.name != "nt":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        for path in directory.iterdir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert asyncio.run(lab_cache.cache_info(release[0])) == {
        "count": 1,
        "bytes": len(body),
        "cached_bytes": len(body),
    }
    assert (
        asyncio.run(lab_cache.cache_info(_release(body, key=8)[0]))["cached_bytes"] == 0
    )
    (directory / "unknown.txt").write_text("keep")
    other = cache.parent / "intel"
    other.mkdir()
    vm = cache.parents[1] / "labs" / "running" / "lab.vdi"
    vm.parent.mkdir(parents=True)
    vm.write_bytes(b"live")
    asyncio.run(lab_cache.clear_cache())
    assert not archive.exists() and not (directory / "metadata.json").exists()
    assert (directory / "unknown.txt").read_text() == "keep"
    assert other.is_dir() and vm.read_bytes() == b"live"
    assert first.is_file() and second.is_file()
    assert asyncio.run(lab_cache.cache_info(release[0]))["bytes"] == 0


def test_rehashes_on_use_and_refreshes_changed_checksum(cache, tmp_path, serve):
    responses, requests = serve
    original, updated = _package(), _package(marker=1)
    responses.extend((original, original, updated))
    release = _release(original)
    asyncio.run(_prepare(release, tmp_path / "a"))
    archive = cache / "7" / "archive.ova"
    archive.write_bytes(updated)
    # Catalog display uses metadata only. Setup must catch same-size tampering.
    assert asyncio.run(lab_cache.cache_info(release[0]))["cached_bytes"] == len(
        original
    )
    recovered = asyncio.run(_prepare(release, tmp_path / "b"))
    assert recovered.read_bytes()[0] == 0
    new = _release(updated)
    assert asyncio.run(lab_cache.cache_info(new[0]))["cached_bytes"] == 0
    refreshed = asyncio.run(_prepare(new, tmp_path / "c"))
    assert refreshed.read_bytes()[0] == 1 and archive.read_bytes() == updated
    assert len(requests) == 3


def test_rejects_wrong_checksum_and_cleans_partial_file(cache, tmp_path, serve):
    responses, _ = serve
    responses.append(b"wrong")
    with pytest.raises(LabPowerError, match="checksum"):
        asyncio.run(_prepare(_release(_package()), tmp_path / "a"))
    assert not any(
        path for path in (cache / "7").iterdir() if path.name != ".kerkov.lock"
    )


def test_failed_redownload_does_not_advertise_a_corrupt_archive(cache, tmp_path, serve):
    responses, _ = serve
    body = _package()
    release = _release(body)
    responses.extend((body, b"wrong"))
    asyncio.run(_prepare(release, tmp_path / "a"))
    (cache / "7" / "archive.ova").write_bytes(_package(marker=1))
    with pytest.raises(LabPowerError, match="checksum"):
        asyncio.run(_prepare(release, tmp_path / "b"))
    assert asyncio.run(lab_cache.cache_info(release[0]))["cached_bytes"] == 0
    assert not (cache / "7" / "archive.ova").exists()


def test_bad_metadata_forces_download_and_failed_publication_cleans_up(
    cache, tmp_path, serve, monkeypatch
):
    responses, requests = serve
    body = _package()
    release = _release(body)
    responses.extend((body, body))
    asyncio.run(_prepare(release, tmp_path / "a"))
    (cache / "7" / "metadata.json").write_text("{")
    assert asyncio.run(lab_cache.cache_info(release[0]))["cached_bytes"] == 0

    def failed_write(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr(lab_cache, "write_private_json", failed_write)
    with pytest.raises(LabPowerError) as exc:
        asyncio.run(_prepare(release, tmp_path / "b"))
    assert "private path" not in str(exc.value)
    assert len(requests) == 2
    assert not (cache / "7" / ".download.part").exists()
    assert asyncio.run(lab_cache.cache_info())["count"] == 0


def test_concurrent_clients_share_one_download_and_block_clear(
    cache, tmp_path, monkeypatch
):
    async def scenario():
        body = _package()
        release = _release(body)
        started = asyncio.Event()
        finish = asyncio.Event()

        async def download(url, algorithm, digest, target, report):
            target.write_bytes(body)
            started.set()
            await finish.wait()

        mocked = AsyncMock(side_effect=download)
        monkeypatch.setattr(lab_images, "_download", mocked)
        first = asyncio.create_task(_prepare(release, tmp_path / "a"))
        await asyncio.wait_for(started.wait(), 3)
        second = asyncio.create_task(_prepare(release, tmp_path / "b"))
        try:
            assert (await lab_cache.cache_info())["count"] == 0
            with pytest.raises(LabPowerError, match="in use"):
                await lab_cache.clear_cache()
            assert not second.done()
        finally:
            finish.set()
        a, b = await asyncio.wait_for(asyncio.gather(first, second), 4)
        assert a != b and a.read_bytes() == b.read_bytes()
        mocked.assert_awaited_once()

    asyncio.run(scenario())


def test_cancellation_removes_partial_and_releases_lock(cache, tmp_path, monkeypatch):
    async def scenario():
        started = asyncio.Event()

        async def download(url, algorithm, digest, target, report):
            target.write_bytes(b"partial")
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(lab_images, "_download", download)
        task = asyncio.create_task(_prepare(_release(_package()), tmp_path / "a"))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (cache / "7" / ".download.part").exists()
        await lab_cache.clear_cache()

    asyncio.run(scenario())


def test_refuses_invalid_release_key_and_mismatched_checksum(cache, tmp_path):
    entry, mirror = _release(_package())
    with pytest.raises(LabPowerError):
        asyncio.run(lab_cache.cache_info(replace(entry, path="/entry/other,../")))
    with pytest.raises(LabPowerError, match="changed"):
        asyncio.run(_prepare((entry, (*mirror[:2], "b" * 64)), tmp_path / "a"))
    assert not cache.exists()


@pytest.mark.parametrize(
    "name", ["archive.ova", "metadata.json", ".kerkov.lock", ".download.part"]
)
def test_clear_never_follows_a_link_to_an_unrelated_file(cache, tmp_path, name):
    folder = cache / "7"
    folder.mkdir(parents=True)
    outside = tmp_path / "private"
    outside.write_bytes(b"outside")
    (folder / name).hardlink_to(outside)
    with pytest.raises(LabPowerError, match="cache"):
        asyncio.run(lab_cache.clear_cache())
    assert outside.read_bytes() == b"outside"


def test_refuses_redirected_release_directory(cache, tmp_path):
    cache.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "archive.ova").write_bytes(b"outside")
    try:
        (cache / "7").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating a directory symlink requires permission on this host")
    with pytest.raises(LabPowerError, match="cache"):
        asyncio.run(lab_cache.cache_info())
    with pytest.raises(LabPowerError, match="cache"):
        asyncio.run(lab_cache.clear_cache())
    with pytest.raises(LabPowerError, match="cache"):
        asyncio.run(_prepare(_release(_package()), tmp_path / "staging"))
    assert (outside / "archive.ova").read_bytes() == b"outside"
