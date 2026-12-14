"""Local machine links are private to a particular saved lab and engagement."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from kerkov.core.knowledge_base.engagement_kb import (
    EngagementKnowledgeBase,
)
from kerkov.core.knowledge_base.findings_ledger import FindingsLedger
from kerkov.core.knowledge_base.models import LedgerSection

TARGETS = LedgerSection.TARGETS
LAB = {
    "kind": "ip",
    "value": "192.0.2.1",
    "tags": ["vulhub", "vulhub:example/demo", "ctf:planned"],
}
IDS = ["a" * 64, "b" * 64]


@pytest.fixture
def kb(tmp_path: Path):
    store = EngagementKnowledgeBase("root", tmp_path)
    try:
        yield store
    finally:
        store.close()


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
        assert not await kb.lab_installations()
        assert await ledger.list() == [row]

    asyncio.run(scenario())


def test_v5_upgrade_preserves_manual_links_and_does_not_grant_ownership(kb):
    async def scenario():
        ledger = FindingsLedger(kb)
        ident = await ledger.save_resource(TARGETS, LAB)
        [row] = await ledger.list()
        kb._connect().execute(
            "INSERT INTO lab_bindings (entry_id, provider, machine_ids) VALUES (?, 'docker', ?)",
            (ident, '["manual"]'),
        )
        kb._connect().commit()
        kb.close()
        with sqlite3.connect(kb.path) as db:
            db.executescript("""
                DROP TRIGGER lab_installations_bd;
                DROP TABLE lab_installations;
                PRAGMA user_version=5;
            """)
        db.close()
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
        assert (await kb.lab_installations())[ident].token == "owner"
        assert not await kb.begin_vm_removal(ident, "other", row.updated_at, "fake")
        assert not await kb.begin_vm_removal(ident, "owner", "stale", "fake")
        assert await kb.begin_vm_removal(ident, "owner", row.updated_at, "private")
        assert not await kb.begin_vm_removal(ident, "owner", row.updated_at, "changed")
        kb.close()
        assert (await kb.lab_installations())[ident].vm_removal == "private"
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
        assert (await kb.lab_installations())[ident].token == "owner"
        assert not await kb.begin_vm_removal(ident, "owner", first.updated_at, "fake")
        assert not await kb.remove_ledger_entry(ident, installation_token="second")
        assert (await kb.lab_installations())[ident].ident == IDS[0]
        assert await kb.remove_ledger_entry(ident, installation_token="owner")
        assert not await kb.lab_installations()

    asyncio.run(scenario())
