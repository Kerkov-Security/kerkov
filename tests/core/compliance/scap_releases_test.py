"""Verified, moving upstream catalog and immutable follow-up releases."""

import asyncio
import hashlib
import io
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from kerkov.core.compliance import scap_catalog, scap_releases
from kerkov.core.compliance.community_fixes import CommunityFixStore
from kerkov.core.compliance.scap_releases import (
    RELEASES,
    current_release,
    release_cache,
)

_PRESET = scap_catalog.scap_preset("cui-rhel10-ssg-latest")
_OTHER = scap_catalog.scap_preset("cui-rhel9-ssg-latest")
_BOOK = b"""- name: Example benchmark
  hosts: all
  vars: {}
  tasks:
  - name: First task
    ansible.builtin.debug: {msg: example}
"""


def _create_mock_release(version="0.1.83", *, book=_BOOK, profile=None):
    name = f"scap-security-guide-{version}"
    stream = (Path(__file__).parent / "fixtures/openscap-datastream.xml").read_bytes()
    stream = stream.replace(
        b"xccdf_example_profile_server", (profile or _PRESET.profile_id).encode()
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(
            f"{name}/{_PRESET.filename}",
            stream.replace(b"Server baseline", version.encode()),
        )
        if book is not None:
            bundle.writestr(f"{name}/ansible/{_PRESET.playbook}", book)
        bundle.writestr(
            f"{name}/{_OTHER.filename}",
            stream.replace(
                (profile or _PRESET.profile_id).encode(), _OTHER.profile_id.encode()
            ),
        )
        bundle.writestr(f"{name}/ansible/{_OTHER.playbook}", _BOOK)
    archive = buffer.getvalue()
    checksum = f"{hashlib.sha512(archive).hexdigest()}  {name}.zip\n".encode()
    assets = []
    for suffix, raw in [(".zip", archive), (".zip.sha512", checksum)]:
        assets.append(
            dict(
                name=name + suffix,
                state="uploaded",
                size=len(raw),
                digest="sha256:" + hashlib.sha256(raw).hexdigest(),
                browser_download_url=f"{RELEASES}/download/v{version}/{name}{suffix}",
            )
        )
    return SimpleNamespace(
        archive=archive,
        checksum=checksum,
        data=dict(assets=assets, tag_name="v" + version, draft=False, prerelease=False),
    )


class _DroppedBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"partial"
        raise httpx.RemoteProtocolError("peer closed connection mid-body")


@pytest.fixture
def github(monkeypatch):
    state = SimpleNamespace(
        release=_create_mock_release(), fail=None, drop=None, requests=[]
    )

    async def download(request):
        url = str(request.url)
        state.requests.append(url)
        if state.fail and url.endswith(state.fail):
            raise httpx.ConnectError("offline")
        if state.drop and url.endswith(state.drop):
            return httpx.Response(200, stream=_DroppedBody())
        if url.startswith(scap_releases._API + "/"):
            return httpx.Response(200, json=state.release.data)
        if url.endswith(".sha512"):
            return httpx.Response(200, content=state.release.checksum)
        assert url.endswith(".zip")
        return httpx.Response(200, content=state.release.archive)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(download), **kwargs),
    )
    return state


def _resolve(root, saved=None, *, preset=_PRESET):
    return asyncio.run(scap_catalog.resolve_scap_release(root, preset, saved))


def _expire(root):
    os.utime(release_cache(root) / "current.json", (1, 1))


def test_concurrent_scans_refresh_once_and_saved_run_keeps_the_same_release(
    tmp_path, github
):
    async def race():
        return await asyncio.gather(
            *(scap_catalog.resolve_scap_release(tmp_path, _PRESET) for _ in range(2))
        )

    first, other = asyncio.run(race())
    old, offline = first
    assert not offline and first == other
    assert old.source()["release"] == "0.1.83" and len(github.requests) == 3
    assert old.source()["playbook_sha256"] == hashlib.sha256(_BOOK).hexdigest()
    assert old.source()["datastream_sha256"] == old.settings()["sha256"]
    github.release = _create_mock_release(
        "0.1.84", book=_BOOK.replace(b"First", b"Second")
    )
    assert _resolve(tmp_path) == first
    _expire(tmp_path)
    latest, offline = _resolve(tmp_path)
    assert latest.id == old.id and latest.sha256 != old.sha256 and not offline
    assert latest.playbook_sha256 != old.playbook_sha256
    assert _resolve(tmp_path, old.source()) == first
    assert current_release(tmp_path).version == "0.1.84" and len(github.requests) == 6
    path = asyncio.run(scap_catalog.prepare_scap_playbook(tmp_path, old))
    assert scap_catalog.read_scap_playbook(path, old) == _BOOK
    for field in ("datastream_sha256", "playbook_sha256", "archive_sha256", "url"):
        with pytest.raises(ValueError, match="saved"):
            _resolve(tmp_path, {**old.source(), field: "0" * 64})
    assert len(github.requests) == 6


def test_rehydrates_only_saved_tag_after_cache_cleanup(tmp_path, github):
    old, _ = _resolve(tmp_path)
    empty = tmp_path / "another"
    github.requests.clear()
    assert _resolve(empty, old.source()) == (old, False)
    assert github.requests[0].endswith("/tags/v0.1.83")
    assert current_release(empty) is None
    with pytest.raises(ValueError, match="saved SCAP release"):
        _resolve(empty, {"release": "../../latest"})


def test_cancelled_download_keeps_verified_release_and_releases_lock(
    tmp_path, github, monkeypatch
):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84")
    directory = release_cache(tmp_path)

    async def interrupt():
        started = asyncio.Event()

        async def pending(client, release, path):
            path.write_bytes(b"partial")
            started.set()
            await asyncio.Future()

        with monkeypatch.context() as patch:
            patch.setattr(scap_releases, "_download", pending)
            task = asyncio.create_task(
                scap_catalog.resolve_scap_release(tmp_path, _PRESET)
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not list(directory.glob(".download-*"))
        assert current_release(tmp_path) == old.upstream
        assert not (directory / "v0.1.84.json").exists()
        return await asyncio.wait_for(
            scap_catalog.resolve_scap_release(tmp_path, _PRESET), timeout=5
        )

    latest, offline = asyncio.run(interrupt())
    assert not offline and latest.upstream.version == "0.1.84"


@pytest.mark.parametrize("failure", ["latest", ".sha512", ".zip"])
def test_unavailable_update_uses_verified_cache_and_retries(tmp_path, github, failure):
    with pytest.raises(ValueError, match="connectivity"):
        github.fail = failure
        _resolve(tmp_path)
    github.fail = None
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84")
    github.fail = failure
    assert _resolve(tmp_path) == (old, True)
    assert current_release(tmp_path) == old.upstream
    github.fail = None
    assert _resolve(tmp_path)[0].upstream.version == "0.1.84"


@pytest.mark.parametrize("suffix", [".sha512", ".zip"])
def test_interrupted_response_reuses_verified_cache_and_cleans_up(
    tmp_path, github, suffix
):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84")
    github.drop = suffix
    assert _resolve(tmp_path) == (old, True)
    assert github.requests[-1].endswith(suffix)
    assert current_release(tmp_path) == old.upstream
    directory = release_cache(tmp_path)
    assert not list(directory.glob(".download-*"))
    assert not (directory / "v0.1.84.json").exists()
    github.drop = None
    latest, offline = _resolve(tmp_path)
    assert latest.upstream.version == "0.1.84" and not offline


@pytest.mark.parametrize(
    "change",
    [
        {"book": None},
        {"profile": "xccdf_example_profile_wrong"},
        {"book": b"[]"},
        {"book": _BOOK + b"    tags: [[rule]]\n"},
        {"book": _BOOK + b"    block: [no]\n"},
        {"book": _BOOK.replace(b"vars: {}", b"vars: {ansible_connection: local}")},
    ],
)
def test_incompatible_profile_uses_its_own_verified_release(tmp_path, github, change):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84", **change)
    assert _resolve(tmp_path) == (old, True)
    assert current_release(tmp_path).version == "0.1.84"
    assert current_release(tmp_path, _PRESET.id) == old.upstream
    assert (release_cache(tmp_path) / "v0.1.84.json").is_file()
    github.requests.clear()
    with patch.object(
        scap_catalog, "_bind_upstream", wraps=scap_catalog._bind_upstream
    ) as bind:
        assert _resolve(tmp_path) == (old, True)
        assert bind.call_count == 1 and bind.call_args.args[2] == old.upstream
    assert not github.requests
    other, offline = _resolve(tmp_path, preset=_OTHER)
    assert other.upstream.version == "0.1.84" and not offline
    assert not github.requests
    assert _resolve(tmp_path) == (old, True)
    assert current_release(tmp_path) == other.upstream
    assert current_release(tmp_path, _PRESET.id) == old.upstream
    assert current_release(tmp_path, _OTHER.id) == other.upstream
    review = CommunityFixStore(tmp_path).review(_PRESET.fix_id)
    assert review["version"] == "0.1.83"
    assert _resolve(tmp_path, old.source()) == (old, False)
    with pytest.raises(ValueError):
        _resolve(tmp_path, other.source())
    assert not github.requests
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.85")
    restored, offline = _resolve(tmp_path)
    assert restored.upstream.version == "0.1.85" and not offline
    assert _resolve(tmp_path, old.source()) == (old, False)
    assert current_release(tmp_path, _PRESET.id) == restored.upstream
    assert current_release(tmp_path, _OTHER.id) == other.upstream


def test_incompatible_release_is_retried_after_refresh(tmp_path, github):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84", book=None)
    assert _resolve(tmp_path) == (old, True)
    _expire(tmp_path)
    github.requests.clear()
    with patch.object(
        scap_catalog, "_bind_upstream", wraps=scap_catalog._bind_upstream
    ) as bind:
        assert _resolve(tmp_path) == (old, True)
        assert [call.args[2].version for call in bind.call_args_list] == [
            "0.1.84",
            "0.1.83",
        ]
    assert len(github.requests) == 2 and github.requests[0].endswith("/latest")
    assert github.requests[1].endswith(".sha512")
    assert _resolve(tmp_path) == (old, True)
    assert len(github.requests) == 2


def test_missing_first_profile_shares_discovery_without_claiming_compatibility(
    tmp_path, github
):
    github.release = _create_mock_release(book=None)
    with pytest.raises(ValueError, match="Missing SCAP release file"):
        _resolve(tmp_path)
    github.requests.clear()
    with pytest.raises(ValueError, match="Missing SCAP release file"):
        _resolve(tmp_path)
    assert current_release(tmp_path, _PRESET.id) is None
    assert not github.requests
    other, offline = _resolve(tmp_path, preset=_OTHER)
    assert other.upstream.version == "0.1.83" and not offline
    assert not github.requests
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84")
    restored, offline = _resolve(tmp_path)
    assert restored.upstream.version == "0.1.84" and not offline


def test_profile_fallback_requires_compatible_and_untampered_cache(tmp_path, github):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    github.release = _create_mock_release("0.1.84", book=None)
    _resolve(tmp_path, preset=_OTHER)
    assert _resolve(tmp_path) == (old, True)
    with pytest.raises(ValueError, match="Missing SCAP release file"):
        _resolve(tmp_path / "empty")
    directory = release_cache(tmp_path)
    archive = directory / f"{old.upstream.sha256}.zip"
    archive.write_bytes(b"x" * archive.stat().st_size)
    with pytest.raises(ValueError, match="checksums"):
        _resolve(tmp_path)
    (directory / "v0.1.83.json").write_bytes((directory / "v0.1.84.json").read_bytes())
    with pytest.raises(ValueError, match="cached SCAP profile"):
        _resolve(tmp_path)


@pytest.mark.parametrize(
    "problem",
    [
        "draft",
        "prerelease",
        "ambiguous",
        "digest",
        "url",
        "tag",
        "archive",
        "checksum",
        "size",
        "invalid_yaml",
        "older",
        "retag",
    ],
)
def test_invalid_update_never_replaces_known_good_release(tmp_path, github, problem):
    old, _ = _resolve(tmp_path)
    _expire(tmp_path)
    new = _create_mock_release("0.1.84")
    data = new.data
    asset = data["assets"][0]
    if problem in ("draft", "prerelease"):
        data[problem] = True
    elif problem == "ambiguous":
        data["assets"].append(asset)
    elif problem == "digest":
        asset["digest"] = None
    elif problem == "url":
        asset["browser_download_url"] = "https://example.org/content.zip"
    elif problem == "tag":
        data["tag_name"] = "v0.1.84-rc1"
    elif problem == "archive":
        new.archive = b"x" * len(new.archive)
    elif problem == "checksum":
        new.checksum = b"0" * 128 + b"  scap-security-guide-0.1.84.zip\n"
    elif problem == "size":
        asset["size"] += 1
    elif problem == "invalid_yaml":
        new = _create_mock_release("0.1.84", book=b"[")
    elif problem == "older":
        new = _create_mock_release("0.1.82")
    elif problem == "retag":
        new = _create_mock_release(book=_BOOK + b"\n")
    github.release = new
    with pytest.raises(ValueError):
        _resolve(tmp_path)
    assert current_release(tmp_path) == old.upstream
    assert _resolve(tmp_path, old.source()) == (old, False)


def test_import_review_verifies_the_file_against_the_cached_archive(tmp_path, github):
    store = CommunityFixStore(tmp_path)
    assert _PRESET.fix_id in asyncio.run(store.import_fix(_PRESET.fix_id))
    review = store.review(_PRESET.fix_id)
    assert review["version"] == "0.1.83" and review["url"].endswith("/tag/v0.1.83")
    assert review["revision"] == hashlib.sha256(github.release.archive).hexdigest()
    path = Path(review["playbook"])
    assert scap_catalog.cached_scap_playbook(tmp_path, _PRESET, verify=True) == path
    path.write_bytes(_BOOK + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        store.review(_PRESET.fix_id)
    assert scap_catalog.cached_scap_playbook(tmp_path, _PRESET, verify=True) is None
    _resolve(tmp_path)
    assert path.read_bytes() == _BOOK
    archive = next(release_cache(tmp_path).glob("*.zip"))
    archive.write_bytes(b"x" * archive.stat().st_size)
    with pytest.raises(ValueError, match="checksums"):
        store.review(_PRESET.fix_id)
    with pytest.raises(ValueError, match="checksums"):
        _resolve(tmp_path)
    assert len(github.requests) == 3


@pytest.mark.parametrize(
    "location",
    [
        "http://github.com/a",
        "https://example.org",
        "https://github.com:8000/a",
        "https://user@github.com/a",
        "https://github.com:bad/a",
    ],
)
def test_asset_redirect_is_limited_to_github_https(location):
    seen = []

    def redirect(request):
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": location})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
            async with scap_releases._asset(client, RELEASES + "/asset"):
                pytest.fail("redirect should have failed")

    with pytest.raises(ValueError, match="redirect"):
        asyncio.run(run())
    assert seen == [RELEASES + "/asset"]
