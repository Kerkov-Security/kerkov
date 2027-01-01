"""Distribution SCAP content stays pinned and separate from upstream releases."""

import asyncio
import hashlib
import io
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from kerkov.core.compliance import scap_catalog, scap_packages
from kerkov.core.compliance.community_fixes import community_fix_catalog


def _digest(body):
    return hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize(
    "package", scap_packages.SCAP_PACKAGES, ids=lambda p: f"{p.os_id}{p.major}"
)
def test_distribution_build_pairs_xml_and_playbooks_by_exact_platform(package):
    presets = [p for p in scap_catalog.scap_presets() if p.package == package]
    assert {p.benchmark.profile for p in presets} == set(package.playbooks)
    files = scap_catalog._release_files(package)
    assert len(files) == len(presets) + 1
    fixes = {entry["profile_id"]: entry for entry in community_fix_catalog()}
    for preset in presets:
        distro = "Rocky" if package.os_id == "rocky" else "AlmaLinux"
        product = ("rl" if package.os_id == "rocky" else "almalinux") + str(
            package.major
        )
        assert preset.filename == f"ssg-{product}-ds.xml"
        assert preset.playbook == f"{product}-playbook-{preset.benchmark.profile}.yml"
        assert files[preset.filename] == (preset.filename, package.datastream_sha256)
        assert files[preset.playbook] == (
            f"ansible/{preset.playbook}",
            preset.playbook_sha256,
        )
        assert preset.settings()["distribution"] == distro
        assert preset.settings()["version"] == f"{package.major}.*"
        assert len(preset.id) <= 64 and preset.id.endswith(package.release)
        assert fixes[preset.id]["revision"] == package.sha256
        assert fixes[preset.id]["url"] == package.url
        assert fixes[preset.id]["publisher"] == package.publisher
        assert fixes[preset.id]["id"] == preset.fix_id
        if preset.benchmark.goal == "stig":
            assert "STIG-aligned" in preset.name
        for digest in (package.sha256, preset.sha256, preset.playbook_sha256):
            assert len(bytes.fromhex(digest)) == 32


def _create_mock_preset(monkeypatch):
    xml, play = b"distribution datastream", b"distribution playbook"
    package = replace(
        scap_packages.SCAP_PACKAGES[0],
        sha256=_digest(b"reviewed package"),
        datastream_sha256=_digest(xml),
        playbooks={"stig": _digest(play)},
    )
    upstream = scap_catalog.scap_preset("pci-dss-almalinux9-ssg-0.1.82")
    preset = next(
        p
        for p in scap_catalog.scap_presets()
        if p.package == scap_packages.SCAP_PACKAGES[0]
    )
    preset = replace(preset, package=package, sha256=package.datastream_sha256)
    monkeypatch.setattr(scap_catalog, "_PRESETS", {p.id: p for p in (preset, upstream)})
    members = {
        f"./usr/share/xml/scap/ssg/content/{preset.filename}": xml,
        f"./usr/share/scap-security-guide/ansible/{preset.playbook}": play,
    }
    return upstream, preset, members


def _create_mock_rpm(bundle, members, symlink=False):
    bundle.getmember.side_effect = lambda path: SimpleNamespace(
        name=path, isdir=False, issymlink=symlink, size=len(members[path])
    )
    bundle.extractfile.side_effect = lambda entry: io.BytesIO(members[entry.name])


def test_vendor_download_publishes_matching_pair_without_replacing_upstream(
    tmp_path, monkeypatch
):
    upstream, preset, members = _create_mock_preset(monkeypatch)
    existing = scap_catalog._scap_cache(tmp_path) / upstream.filename
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"existing upstream content")
    calls = []

    async def download(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=b"reviewed package")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        scap_catalog.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(download), **kw),
    )

    async def verify():
        xml, play = await asyncio.gather(
            scap_catalog.prepare_scap_preset(tmp_path, preset),
            scap_catalog.prepare_scap_playbook(tmp_path, preset),
        )
        assert calls == [preset.package.url]
        assert xml.name == existing.name and xml.parent != existing.parent
        assert xml.read_bytes() == b"distribution datastream"
        assert scap_catalog.read_scap_playbook(play, preset) == b"distribution playbook"
        assert existing.read_bytes() == b"existing upstream content"
        play.write_bytes(b"wrong version")
        assert scap_catalog.cached_scap_playbook(tmp_path, preset, verify=True) is None
        assert await scap_catalog.prepare_scap_playbook(tmp_path, preset) == play
        assert calls == [preset.package.url] * 2
        assert {
            p.name
            for p in xml.parent.iterdir()
            if p.is_file() and p.name != "generations.lock"
        } == {xml.name, play.name}

    with patch.object(scap_packages.rpmfile, "open") as opened:
        _create_mock_rpm(opened.return_value.__enter__.return_value, members)
        asyncio.run(verify())


@pytest.mark.parametrize("issue", ["digest", "playbook", "missing", "link", "oversize"])
def test_bad_package_never_publishes_content(tmp_path, monkeypatch, issue):
    _, preset, members = _create_mock_preset(monkeypatch)
    if issue == "playbook":
        members[next(reversed(members))] = b"changed"
    if issue == "missing":
        members.popitem()
    if issue == "oversize":
        monkeypatch.setattr(scap_packages, "MAX_REPORT_BYTES", 1)

    async def download(path, package):
        path.write_bytes(b"wrong" if issue == "digest" else b"reviewed package")

    monkeypatch.setattr(scap_catalog, "_download_archive", download)
    with patch.object(scap_packages.rpmfile, "open") as opened:
        _create_mock_rpm(
            opened.return_value.__enter__.return_value, members, symlink=issue == "link"
        )
        with pytest.raises(ValueError, match="SCAP package"):
            asyncio.run(scap_catalog.prepare_scap_preset(tmp_path, preset))
        if issue == "digest":
            opened.assert_not_called()
    assert not list(tmp_path.rglob("*.xml"))
    assert not list(tmp_path.rglob("*.yml"))
    assert not list(tmp_path.rglob(".stage-*"))
