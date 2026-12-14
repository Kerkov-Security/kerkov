"""Only an existing, locally owned installation can be offered for VM reuse."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, call

import pytest

from kerkov.core.knowledge_base import (
    EngagementKnowledgeBase,
    FindingsLedger,
    LedgerSection,
)
from kerkov.core.lab_reuse import reusable_vms
from kerkov.core.lab_setup import OWNER, VBOX, Instance, LabRuntime

LAB = Instance("12cf889a-fc22-4bc8-93a8-60b8533f1ff6")
TAG = "vulnhub:7"
VM_LINE = f'"{LAB.name}" {{{LAB.token}}}'


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    LAB.directory.mkdir(parents=True)
    (LAB.directory / "lab.vdi").write_bytes(b"disk")
    (LAB.directory / (LAB.name + ".vbox")).write_bytes(b"settings")
    power = LabRuntime()
    monkeypatch.setattr(
        power, "_run", AsyncMock(side_effect=[VM_LINE, "Value: " + LAB.token])
    )
    return power


async def _install(kb):
    await FindingsLedger(kb).save_resource(
        LedgerSection.TARGETS,
        {
            "kind": "ip",
            "value": LAB.address,
            "name": "Private name",
            "notes": "Private notes",
            "tags": ["vulnhub", TAG, "ctf:completed"],
        },
        create_only=True,
        managed_lab=(TAG, LAB.token, LAB.token),
    )


@pytest.mark.parametrize("version", [6, 7, 8])
def test_lookup_reads_existing_stores_without_writing_or_migrating(
    host, tmp_path, version
):
    store = tmp_path / "stores #1"
    with closing(EngagementKnowledgeBase("owner", store)) as kb:
        asyncio.run(_install(kb))
    with closing(sqlite3.connect(kb.path)) as db:
        if version < 8:
            db.execute("ALTER TABLE lab_bindings DROP COLUMN linked_vm")
        if version == 6:
            db.execute("ALTER TABLE lab_installations DROP COLUMN vm_removal")
        db.execute(f"PRAGMA user_version={version}")
    (store / "broken.kb.sqlite").write_bytes(b"bad")
    (store / "empty.kb.sqlite").touch()
    original = {p.name: p.read_bytes() for p in store.iterdir()}
    assert asyncio.run(reusable_vms(host, store, "vulnhub:70")) == []
    assert asyncio.run(reusable_vms(host, store, "vulhub:7")) == []
    assert asyncio.run(reusable_vms(host, store, TAG)) == [LAB]
    assert original == {p.name: p.read_bytes() for p in store.iterdir()}
    assert host._run.await_args_list == [
        call(VBOX, "list", "vms"),
        call(VBOX, "getextradata", LAB.token, OWNER),
    ]


def test_refresh_reads_pending_removal_in_the_owners_open_wal(host, tmp_path):
    async def scenario():
        with closing(EngagementKnowledgeBase("owner", tmp_path)) as kb:
            await _install(kb)
            assert await reusable_vms(host, tmp_path, TAG) == [LAB]
            [row] = await FindingsLedger(kb).list()
            assert await kb.begin_vm_removal(row.id, LAB.token, row.updated_at, "{}")
            assert not await reusable_vms(host, tmp_path, TAG)
            assert host._run.await_count == 2

    asyncio.run(scenario())


def test_reuse_rechecks_ownership_after_virtualbox_responds(host, tmp_path):
    async def scenario():
        with closing(EngagementKnowledgeBase("owner", tmp_path)) as kb:
            await _install(kb)
            [row] = await FindingsLedger(kb).list()

            async def probe(_lab, _id):
                assert await kb.begin_vm_removal(
                    row.id, LAB.token, row.updated_at, "{}"
                )
                return True

            host._check_vm = probe
            assert not await reusable_vms(host, tmp_path, TAG)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM lab_installations",
        "UPDATE lab_bindings SET provider='docker'",
        "UPDATE lab_bindings SET machine_ids='[]'",
        "UPDATE lab_installations SET catalog_tag='vulnhub:8'",
        "UPDATE ledger_entries SET engagement_id='agent'",
        "UPDATE ledger_entries SET entry='broken'",
        "UPDATE ledger_entries SET entry=replace(entry,'vulnhub:7','vulnhub:70')",
        "UPDATE ledger_entries SET dedup_key='different'",
    ],
)
def test_lookup_ignores_untrusted_or_unrelated_rows(host, tmp_path, change):
    with closing(EngagementKnowledgeBase("owner", tmp_path)) as kb:
        asyncio.run(_install(kb))
        with kb._connect() as connection:
            connection.execute(change)
        assert not asyncio.run(reusable_vms(host, tmp_path, TAG))
        host._run.assert_not_awaited()


def test_lookup_ignores_missing_disk_and_stale_or_renamed_vm(host, tmp_path):
    with closing(EngagementKnowledgeBase("owner", tmp_path)) as kb:
        asyncio.run(_install(kb))
    host._run.side_effect = [
        "",
        VM_LINE.replace(LAB.name, "Other"),
        VM_LINE,
        "Value: wrong",
    ]
    for _ in range(3):
        assert not asyncio.run(reusable_vms(host, tmp_path, TAG))
    (LAB.directory / "lab.vdi").unlink()
    assert not asyncio.run(reusable_vms(host, tmp_path, TAG))
    assert host._run.await_count == 4


def test_lookup_never_follows_database_symlinks(host, tmp_path):
    with closing(EngagementKnowledgeBase("owner", tmp_path)) as kb:
        asyncio.run(_install(kb))
    store = tmp_path / "other"
    store.mkdir()
    try:
        (store / kb.path.name).symlink_to(kb.path)
    except OSError:
        pytest.skip("Creating symlinks is unavailable on this host")
    assert not asyncio.run(reusable_vms(host, store, TAG))
    host._run.assert_not_awaited()
