"""Checks for the pinned OpenSCAP release cache."""

import asyncio
import errno
import hashlib
import io
import zipfile
from contextlib import closing

import httpx
import pytest

from kerkov.core.compliance import scap_catalog, scap_releases


def _create_mock_release(streams, playbooks):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for preset, raw in streams:
            bundle.writestr(f"{scap_catalog._RELEASE_NAME}/{preset.filename}", raw)
        for preset, raw in playbooks.items():
            bundle.writestr(
                f"{scap_catalog._RELEASE_NAME}/ansible/{preset.playbook}", raw
            )
    return archive.getvalue()


def test_concurrent_profiles_share_one_release_and_cache_is_reverified(
    tmp_path, monkeypatch
):
    streams = [
        (scap_catalog.ScapPreset(major, hashlib.sha256(raw).hexdigest()), raw)
        for major, raw in [(8, b"rhel8"), (9, b"rhel9"), (10, b"rhel10")]
    ]
    pci = streams[1][0]
    cis = scap_catalog.ScapPreset(9, pci.sha256, scap_catalog._CIS)
    playbooks = {preset: preset.id.encode() for preset, _ in streams}
    playbooks[cis] = cis.id.encode()
    archive = _create_mock_release(streams, playbooks)
    for preset, body in playbooks.items():
        monkeypatch.setitem(
            scap_catalog._FIX_FILES[preset.os_id, preset.major],
            preset.benchmark,
            hashlib.sha256(body).hexdigest(),
        )
    monkeypatch.setattr(
        scap_catalog, "_ARCHIVE_SHA256", hashlib.sha256(archive).hexdigest()
    )
    monkeypatch.setattr(scap_catalog, "_PRESETS", {item.id: item for item in playbooks})
    requests = []

    async def download(request):
        requests.append(str(request.url))
        await asyncio.sleep(0.03)
        return httpx.Response(200, content=archive)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        scap_catalog.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(download), **kwargs),
    )

    async def verify():
        paths = await asyncio.gather(
            *(
                scap_catalog.prepare_scap_preset(tmp_path, preset)
                for preset, _ in streams
            )
        )
        assert [path.read_bytes() for path in paths] == [raw for _, raw in streams]
        assert requests == [scap_catalog._ARCHIVE_URL]
        fix = await scap_catalog.prepare_scap_playbook(tmp_path, pci)
        assert scap_catalog.read_scap_playbook(fix, pci) == playbooks[pci]
        assert await scap_catalog.prepare_scap_preset(tmp_path, cis) == paths[1]
        cis_fix = await scap_catalog.prepare_scap_playbook(tmp_path, cis)
        assert cis_fix == scap_catalog.cached_scap_playbook(tmp_path, cis, verify=True)
        assert scap_catalog.read_scap_playbook(cis_fix, cis) == playbooks[cis]
        with pytest.raises(ValueError, match="pinned SHA-256"):
            scap_catalog.read_scap_playbook(fix, cis)
        cis_fix.write_bytes(fix.read_bytes())
        assert scap_catalog.cached_scap_playbook(tmp_path, cis, verify=True) is None
        assert requests == [scap_catalog._ARCHIVE_URL]
        paths[0].write_bytes(b"changed")
        restored = await scap_catalog.prepare_scap_preset(tmp_path, streams[0][0])
        assert restored.read_bytes() == streams[0][1]
        assert requests == [scap_catalog._ARCHIVE_URL] * 2
        assert not list(restored.parent.glob(".stage-*"))
        assert not list(restored.parent.glob("*.zip"))

    asyncio.run(verify())


def test_cancelled_cache_waiter_leaves_the_writer_and_cache_untouched(
    tmp_path, monkeypatch
):
    preset = scap_catalog.pinned_presets()[0]
    directory = scap_catalog._scap_cache(tmp_path, preset.package)
    directory.mkdir(parents=True)
    lock = directory / "generations.lock"
    contended = asyncio.Event()
    is_busy = scap_releases.is_lease_busy

    def observe_contention(exc):
        assert is_busy(exc)
        contended.set()
        return True

    monkeypatch.setattr(scap_releases, "is_lease_busy", observe_contention)

    async def verify():
        with closing(scap_releases.FileLease(lock)):
            waiter = asyncio.create_task(
                scap_catalog.prepare_scap_preset(tmp_path, preset)
            )
            await asyncio.wait_for(contended.wait(), 3)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            with pytest.raises(OSError) as busy:
                scap_releases.FileLease(lock)
            assert is_busy(busy.value)
        assert list(directory.iterdir()) == [lock]

    asyncio.run(verify())


def test_cache_open_denied_is_not_retried_as_lock_contention(tmp_path, monkeypatch):
    def deny(path):
        raise PermissionError(errno.EACCES, "access denied", str(path))

    monkeypatch.setattr(scap_releases, "FileLease", deny)

    async def verify():
        with pytest.raises(PermissionError, match="access denied"):
            await asyncio.wait_for(
                scap_catalog.prepare_scap_preset(
                    tmp_path, scap_catalog.pinned_presets()[0]
                ),
                2,
            )

    asyncio.run(verify())


def test_each_catalog_preset_binds_an_exact_datastream_and_playbook():
    files = scap_catalog._release_files()
    # Eight datastreams, including the comparison-only Ubuntu 22.04 file,
    # and 16 playbooks. The five mapped profiles are built locally.
    assert len(files) == 24
    for os_id, distribution, major, profile in [
        ("debian", "Debian", 12, "cis_level1_server"),
        ("debian", "Debian", 13, "cis_level1_server"),
        ("almalinux", "AlmaLinux", 9, "cis_server_l1"),
        ("almalinux", "AlmaLinux", 9, "pci-dss"),
    ]:
        product = f"{os_id}{major}"
        preset = scap_catalog.scap_preset(
            f"{profile.replace('_', '-')}-{product}-ssg-0.1.82"
        )
        assert preset.settings()["distribution"] == distribution
        assert preset.settings()["version"] == f"{major}.*"
        assert preset.filename == f"ssg-{product}-ds.xml"
        assert preset.playbook == f"{product}-playbook-{profile}.yml"
        assert files[preset.filename] == (preset.filename, preset.sha256)
        assert files[preset.playbook] == (
            f"ansible/{preset.playbook}",
            preset.playbook_sha256,
        )
        assert preset.platform == f"{distribution} {major}"
    for major, profile in [
        (8, "pci-dss"),
        (9, "pci-dss"),
        (10, "pci-dss"),
        (9, "cis_server_l1"),
        (10, "cis_server_l1"),
        (9, "stig"),
        (10, "stig"),
    ]:
        preset = scap_catalog.scap_preset(
            f"{profile.replace('_', '-')}-rhel{major}-ssg-0.1.82"
        )
        assert (
            preset.settings()["profile_id"]
            == f"xccdf_org.ssgproject.content_profile_{profile}"
        )
        assert preset.filename == f"ssg-rhel{major}-ds.xml"
        assert preset.playbook == f"rhel{major}-playbook-{profile}.yml"
        assert files[preset.filename] == (preset.filename, preset.sha256)
        assert files[preset.playbook] == (
            f"ansible/{preset.playbook}",
            preset.playbook_sha256,
        )


@pytest.mark.parametrize("profile", ["cis_level1_server", "stig"])
def test_ubuntu_catalog_requires_exact_lts_release_and_ubuntu_playbook(profile):
    files = scap_catalog._release_files()
    preset = scap_catalog.scap_preset(
        f"{profile.replace('_', '-')}-ubuntu2404-ssg-0.1.82"
    )
    assert preset.settings() == {
        "distribution": "Ubuntu",
        "version": "24.04",
        "profile_id": f"xccdf_org.ssgproject.content_profile_{profile}",
        "sha256": "e311189ac70ff73be54121311fca324d6188f8c12ab53416090f595ff00e070c",
    }
    assert preset.matches("ubuntu", "24.04")
    assert not preset.matches("ubuntu", "24.10")
    assert not preset.matches("rhel", "24.04")
    assert preset.filename == "ssg-ubuntu2404-ds.xml"
    assert preset.playbook == f"ubuntu2404-playbook-{profile}.yml"
    assert files[preset.filename] == (preset.filename, preset.sha256)
    assert files[preset.playbook] == (
        f"ansible/{preset.playbook}",
        preset.playbook_sha256,
    )


def test_wrong_release_digest_never_publishes_a_datastream(tmp_path, monkeypatch):
    client = httpx.AsyncClient
    monkeypatch.setattr(
        scap_catalog.httpx,
        "AsyncClient",
        lambda **kwargs: client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=b"unexpected release")
            ),
            **kwargs,
        ),
    )
    preset = next(iter(scap_catalog._PRESETS.values()))
    with pytest.raises(ValueError, match="reviewed SHA-256"):
        asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset))
    assert not list(tmp_path.rglob("*.xml"))
    assert not list(tmp_path.rglob(".stage-*"))
