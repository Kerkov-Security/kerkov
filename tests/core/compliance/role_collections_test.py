"""Run-local collection pinning for the community hardening roles."""

import asyncio
import hashlib
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kerkov.core.compliance import role_collections
from kerkov.core.compliance.community_fixes import community_fix_catalog
from kerkov.core.compliance.role_collections import (
    Collection,
    prepare_role_collections,
    verify_role_collections,
)
from tests.core.compliance.community_fixes_test import _create_mock_role_archive

_MODULE = "plugins/modules/example.py"
_PIN = Collection(
    "community.general",
    "1.0",
    "a" * 40,
    hashlib.sha256(
        _MODULE.encode() + b"\0" + hashlib.sha256(b"[]\n").digest()
    ).hexdigest(),
)


@pytest.fixture
def download(monkeypatch):
    monkeypatch.setitem(role_collections._COLLECTIONS, "os_hardening", (_PIN,))
    source = AsyncMock(
        return_value=_create_mock_role_archive(_MODULE, "tests/ignored.yml")
    )
    monkeypatch.setattr(role_collections.GitHubRepositories, "download_commit", source)
    return source


def _stage(tmp_path: Path, run: str) -> Path:
    root = tmp_path / run
    result = asyncio.run(
        prepare_role_collections(tmp_path / "cache", root, "os_hardening")
    )
    assert result == {"community.general": f"1.0 ({_PIN.sha256})"}
    verify_role_collections(root, "os_hardening")
    return root / "community/collections/ansible_collections"


def test_only_curated_roles_have_pinned_dependencies():
    assert set(role_collections._COLLECTIONS) == {
        item["id"] for item in community_fix_catalog() if item["scope"] == "Whole role"
    }


def test_reuse_cache_but_stage_independent_copies(tmp_path, download):
    preview = _stage(tmp_path, "preview")
    apply = _stage(tmp_path, "apply")
    download.assert_awaited_once()
    assert download.await_args.args[1] == _PIN.commit
    assert not (_PIN.path(preview) / "tests").exists()
    (_PIN.path(preview) / _MODULE).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        verify_role_collections(tmp_path / "preview", "os_hardening")
    verify_role_collections(tmp_path / "apply", "os_hardening")
    assert (_PIN.path(apply) / _MODULE).read_bytes() == b"[]\n"
    cache = next((tmp_path / "cache").rglob("*.tar.gz"))
    cache.write_bytes(b"damaged")
    _stage(tmp_path, "another")
    assert download.await_count == 2
    cache.write_bytes(b"\x1f\x8b\x08\x00" + bytes(6) + b"\x07")
    _stage(tmp_path, "corrupt-deflate")
    assert download.await_count == 3


def test_stop_waits_for_collection_writes(tmp_path, monkeypatch, download):
    release = threading.Event()

    async def cancel_during_write():
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()

        def blocked_stage(*args):
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(5)
            return True

        monkeypatch.setattr(role_collections, "_stage", blocked_stage)
        task = asyncio.create_task(
            prepare_role_collections(tmp_path, tmp_path / "run", "os_hardening")
        )
        try:
            await asyncio.wait_for(writing.wait(), timeout=5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel_during_write())
    download.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    ["ansible/unexpected", "community/other/plugin.py", "community/general/extra.py"],
)
def test_unreviewed_files_block_execution(tmp_path, download, extra):
    destination = _stage(tmp_path, "preview") / extra
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("unexpected")
    with pytest.raises(ValueError, match="collection"):
        verify_role_collections(tmp_path / "preview", "os_hardening")


def test_changed_download_does_not_populate_cache(tmp_path, download):
    download.return_value = _create_mock_role_archive(_MODULE, "plugins/other.py")
    with pytest.raises(ValueError, match="Could not verify"):
        _stage(tmp_path, "preview")
    assert not list(tmp_path.rglob("*.tar.gz"))
    assert not list(tmp_path.rglob("example.py"))


def test_existing_namespaces_are_never_overwritten(tmp_path, download):
    root = tmp_path / "preview/community/collections/ansible_collections"
    (root / "community").mkdir(parents=True)
    with pytest.raises(ValueError, match="namespace"):
        _stage(tmp_path, "preview")
    download.assert_not_called()
