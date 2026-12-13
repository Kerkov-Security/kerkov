"""Local machine links are private to a particular saved lab and engagement."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from kerkov.core.knowledge_base.engagement_kb import EngagementKnowledgeBase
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
