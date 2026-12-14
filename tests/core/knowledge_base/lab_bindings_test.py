"""Local machine links are private to a particular saved lab and engagement."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
    LabInstallation,
)
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.lab_setup import Instance

TARGETS = LedgerSection.TARGETS
LAB = {
    "kind": "ip",
    "value": "192.0.2.1",
    "tags": ["vulhub", "vulhub:example/demo", "ctf:planned"],
}
IDS = ["a" * 64, "b" * 64]
VM = Instance("12cf889a-fc22-4bc8-93a8-60b8533f1ff6")
VM_RESOURCE = {"kind": "ip", "value": VM.address, "tags": ["vulnhub", "vulnhub:7"]}


@pytest.fixture
def kb(tmp_path: Path):
    store = EngagementKnowledgeBase("root", tmp_path)
    try:
        yield store
    finally:
        store.close()


def test_links_survive_resume_and_metadata_edits_without_entering_the_ledger(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, LAB)
        [before] = await ledger.list()
        await kb.set_lab_binding(ident, before.updated_at, "docker", IDS)
        assert await ledger.list() == [before]
        assert IDS[0] not in await ledger.serialize()
        kb.close()
        await ledger.save_resource(
            TARGETS,
            {
                **LAB,
                "name": "Example",
                "notes": "Keep",
                "tags": ["vulhub:example/demo", "other", "vulhub", "ctf:completed"],
            },
            entry_id=ident,
        )
        assert await kb.lab_bindings() == {ident: ("docker", IDS)}
        with pytest.raises(ValueError, match="Resource changed"):
            await kb.set_lab_binding(ident, before.updated_at, "docker", [])
        [current] = await ledger.list()
        await kb.set_lab_binding(ident, current.updated_at, "docker", IDS[:1])
        assert await kb.lab_bindings() == {ident: ("docker", IDS[:1])}
        await kb.set_lab_binding(ident, current.updated_at, "docker", [])
        assert not await kb.lab_bindings()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "change",
    [
        {"value": "192.0.2.2"},
        {"tags": ["other"]},
        {"tags": ["vulnhub"]},
        {"tags": ["vulhub"]},
        {"tags": ["vulhub", "vulhub:example/other"]},
    ],
)
def test_address_or_source_change_permanently_unlinks(kb, change):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, LAB)
        [row] = await ledger.list()
        await kb.set_lab_binding(ident, row.updated_at, "docker", IDS)
        await ledger.save_resource(TARGETS, {**LAB, **change}, entry_id=ident)
        await ledger.save_resource(TARGETS, LAB, entry_id=ident)
        assert not await kb.lab_bindings()

    asyncio.run(scenario())


def test_agent_updates_cannot_convert_an_ordinary_row_into_a_linked_lab(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, LAB)
        [row] = await ledger.list()
        await kb.set_lab_binding(ident, row.updated_at, "docker", IDS)
        for tags in (["vulhub", "vulnhub"], ["other"], ["vulhub"]):
            await ledger.add(TARGETS, {**LAB, "tags": tags}, engagement_id="agent")
            assert not await kb.lab_bindings()
            [row] = await ledger.list()
            with pytest.raises(ValueError):
                await kb.set_lab_binding(ident, row.updated_at, "virtualbox", ["vm"])

    asyncio.run(scenario())


def test_merge_and_removal_never_transfer_links(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        other = {**LAB, "value": "192.0.2.2"}
        a = await ledger.save_resource(TARGETS, LAB)
        b = await ledger.save_resource(TARGETS, other)
        for row in await ledger.list():
            await kb.set_lab_binding(row.id, row.updated_at, "docker", [str(row.id)])
        assert await ledger.save_resource(TARGETS, other, entry_id=a) == b
        assert await kb.lab_bindings() == {b: ("docker", [str(b)])}
        await ledger.remove(b)
        await ledger.save_resource(TARGETS, other)
        assert not await kb.lab_bindings()
        assert (
            kb._connect().execute("SELECT COUNT(*) FROM lab_bindings").fetchone()[0]
            == 0
        )

    asyncio.run(scenario())


def test_v4_database_keeps_resources_and_adds_private_links(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(
            LedgerSection.ASSETS, {**LAB, "tags": ["vulnhub"]}
        )
        [row] = await ledger.list()
        kb.close()
        db = sqlite3.connect(kb.path)
        try:
            db.executescript("""
                DROP TRIGGER lab_bindings_ad;
                DROP TABLE lab_bindings;
                PRAGMA user_version=4;
            """)
        finally:
            db.close()
        await kb.set_lab_binding(ident, row.updated_at, "virtualbox", ["vm"])
        assert await kb.lab_bindings() == {ident: ("virtualbox", ["vm"])}
        assert await ledger.list() == [row]

    asyncio.run(scenario())


def test_v5_upgrade_preserves_manual_links_and_does_not_grant_ownership(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, LAB)
        [row] = await ledger.list()
        await kb.set_lab_binding(ident, row.updated_at, "docker", IDS)
        kb.close()
        with sqlite3.connect(kb.path) as db:
            db.executescript("""
                DROP TRIGGER lab_installations_bd;
                DROP TABLE lab_installations;
                PRAGMA user_version=5;
            """)
        db.close()
        assert await kb.lab_bindings() == {ident: ("docker", IDS)}
        assert await kb.lab_installations() == {}
        assert not await kb.remove_ledger_entry(ident, installation_token="wrong")
        assert await ledger.list() == [row]

    asyncio.run(scenario())


def test_v6_upgrade_and_interrupted_vm_removal_survive_resume(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        tag = "vulnhub:7"
        ident = await ledger.save_resource(
            TARGETS,
            {**LAB, "tags": ["vulnhub", tag]},
            create_only=True,
            managed_lab=(tag, "owner", "owner"),
        )
        [row] = await ledger.list()
        kb.close()
        with sqlite3.connect(kb.path) as db:
            db.executescript("""
                ALTER TABLE lab_installations DROP COLUMN vm_removal;
                PRAGMA user_version=6;
            """)
        db.close()
        assert await kb.lab_installations() == {ident: LabInstallation(tag, "owner")}
        assert not await kb.begin_vm_removal(ident, "other", row.updated_at, "fake")
        assert not await kb.begin_vm_removal(ident, "owner", "stale", "fake")
        assert await kb.begin_vm_removal(ident, "owner", row.updated_at, "private")
        assert not await kb.begin_vm_removal(ident, "owner", row.updated_at, "changed")
        kb.close()
        assert await kb.lab_installations() == {
            ident: LabInstallation(tag, "owner", "private")
        }
        assert "private" not in await ledger.serialize()
        assert await ledger.list() == [row]
        assert await kb.remove_ledger_entry(ident, installation_token="owner")
        assert not await kb.lab_installations()

    asyncio.run(scenario())


def test_managed_identity_cannot_be_replaced_or_reused_by_a_second_setup(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        tag = "vulhub:example/demo"
        ident = await ledger.save_resource(
            TARGETS, LAB, create_only=True, managed_lab=(tag, "owner", IDS[0])
        )
        [first] = await ledger.list()
        kb.close()
        with pytest.raises(ValueError, match="managed lab"):
            await ledger.save_resource(
                TARGETS, {**LAB, "value": "192.0.2.2"}, entry_id=ident
            )
        with pytest.raises(ValueError, match="managed lab"):
            await ledger.remove(ident)
        with pytest.raises(sqlite3.IntegrityError):
            await ledger.save_resource(
                TARGETS,
                {**LAB, "value": "192.0.2.3"},
                create_only=True,
                managed_lab=(tag, "second", IDS[1]),
            )
        assert await ledger.list() == [first]
        assert await kb.lab_installations() == {ident: LabInstallation(tag, "owner")}
        assert not await kb.begin_vm_removal(ident, "owner", first.updated_at, "fake")
        assert not await kb.remove_ledger_entry(ident, installation_token="second")
        assert await kb.lab_bindings() == {ident: ("docker", [IDS[0]])}
        assert await kb.remove_ledger_entry(ident, installation_token="owner")
        assert not await kb.lab_bindings() and not await kb.lab_installations()

    asyncio.run(scenario())


def test_reused_vm_link_survives_resume_but_never_owns_the_installation(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(
            TARGETS, VM_RESOURCE, create_only=True, linked_vm=VM.token
        )
        kb.close()
        assert not await kb.lab_installations()
        assert await kb.reused_vms() == {ident: VM.token}
        assert await kb.lab_bindings() == {ident: ("virtualbox", [VM.token])}
        assert VM.token not in await ledger.serialize()
        assert not await kb.remove_ledger_entry(ident, installation_token=VM.token)
        await ledger.save_resource(
            TARGETS, {**VM_RESOURCE, "name": "New name"}, entry_id=ident
        )
        assert await kb.reused_vms() == {ident: VM.token}
        [row] = await ledger.list()
        await kb.set_lab_binding(ident, row.updated_at, "virtualbox", [])
        assert not await kb.reused_vms() and not await kb.lab_bindings()

    asyncio.run(scenario())


def test_reused_vm_requires_a_fresh_matching_ip_target_and_rolls_back_on_failure(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        params = {"create_only": True, "linked_vm": VM.token}
        for extra in (
            {"create_only": False},
            {"linked_vm": "bad"},
            {"managed_lab": ("vulnhub:7", VM.token, VM.token)},
        ):
            with pytest.raises(ValueError):
                await ledger.save_resource(TARGETS, VM_RESOURCE, **{**params, **extra})
        for section, resource in (
            (LedgerSection.ASSETS, VM_RESOURCE),
            (TARGETS, LAB),
            (TARGETS, {**VM_RESOURCE, "value": "192.0.2.1"}),
            (TARGETS, {**VM_RESOURCE, "tags": ["vulnhub"]}),
            (TARGETS, {**VM_RESOURCE, "tags": ["vulnhub", "vulnhub:7", "vulhub"]}),
        ):
            with pytest.raises(ValueError):
                await ledger.save_resource(section, resource, **params)
        assert not await ledger.list()
        asset = await ledger.save_resource(LedgerSection.ASSETS, VM_RESOURCE)
        with pytest.raises(ValueError, match="already in use"):
            await ledger.save_resource(TARGETS, VM_RESOURCE, **params)
        await ledger.remove(asset)
        kb._connect().execute(
            "CREATE TRIGGER fail BEFORE INSERT ON lab_bindings "
            "BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            await ledger.save_resource(TARGETS, VM_RESOURCE, **params)
        assert not await ledger.list() and not await kb.reused_vms()

    asyncio.run(scenario())


def test_v7_upgrade_does_not_change_manual_vm_links(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, VM_RESOURCE)
        [row] = await ledger.list()
        await kb.set_lab_binding(ident, row.updated_at, "virtualbox", [VM.token])
        kb.close()
        db = sqlite3.connect(kb.path)
        try:
            db.executescript("""
                ALTER TABLE lab_bindings DROP COLUMN linked_vm;
                PRAGMA user_version=7;
            """)
        finally:
            db.close()
        assert not await kb.reused_vms() and not await kb.lab_installations()
        assert await kb.lab_bindings() == {ident: ("virtualbox", [VM.token])}
        assert await ledger.list() == [row]

    asyncio.run(scenario())
