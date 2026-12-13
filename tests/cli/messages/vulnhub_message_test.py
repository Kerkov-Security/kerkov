"""Exercise VulnHub commands through the shared terminal parser."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from kerkov.cli.messages.vulnhub_message import USAGE
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.vulnhub import catalog
from tests.cli.messages.resource_message_test import entries, execute, make_cli, output

PATH = "/entry/test-lab,123/"


def test_help_shows_list_and_pagination_in_the_terminal(make_cli):
    cli = make_cli()
    execute(cli, "/help vulnhub")
    assert "/vulnhub list" in output(cli)
    assert "/vulnhub browse [<page>]" in output(cli)


def test_catalog_reads_do_not_create_an_engagement(make_cli, monkeypatch):
    cli = make_cli()
    search = AsyncMock(
        return_value=catalog.Results(
            [catalog.Listing(PATH, "[red]Test[/red]", "Ada", "2020")], True
        )
    )
    details = AsyncMock(
        return_value=catalog.Machine(
            PATH, "Test", "Linux", "OVA", "Enabled", [{"SHA1": "abc"}]
        )
    )
    monkeypatch.setattr(catalog, "search", search)
    monkeypatch.setattr(catalog, "details", details)
    execute(cli, "/vulnhub browse 2")
    search.assert_awaited_once_with("", 2)
    assert "VulnHub · page 2" in output(cli)
    execute(cli, "/vulnhub search Test Lab --page 3")
    search.assert_awaited_with("Test Lab", 3)
    execute(cli, r"/vulnhub search what's  up\here --page 4")
    search.assert_awaited_with(r"what's  up\here", 4)
    execute(cli, '/vulnhub search "Test Lab" --page 2')
    search.assert_awaited_with("Test Lab", 2)
    execute(cli, '/vulnhub search "Test --page 2"')
    search.assert_awaited_with("Test --page 2", 1)
    execute(cli, "/vulnhub show test-lab,123")
    details.assert_awaited_once_with(PATH)
    assert "[red]Test[/red]" in output(cli)
    assert catalog.ORIGIN + PATH in output(cli)
    assert "SHA1: abc" in output(cli)
    assert not cli.conversation_history
    assert cli.engagement_store.engagement_id is None


def test_last_page_does_not_claim_the_requested_number(make_cli, monkeypatch):
    cli = make_cli()
    result = catalog.Results([catalog.Listing(PATH, "Test", "", "")], False)
    search = AsyncMock(return_value=result)
    monkeypatch.setattr(catalog, "search", search)
    execute(cli, "/vulnhub browse 999")
    search.assert_awaited_once_with("", 999)
    assert "Test" in output(cli)
    assert "999" not in output(cli)
    assert "Next page" not in output(cli)


def test_register_update_resume_and_preserve_unrelated_tags(make_cli, monkeypatch):
    cli = make_cli()
    execute(cli, '/vulnhub add 192.0.2.1 "Local lab" --entry test-lab,123')
    [saved] = entries(cli, LedgerSection.TARGETS)
    assert saved.entry["tags"] == ["vulnhub", "ctf:planned", "vulnhub:123"]
    execute(cli, f"/vulnhub progress {saved.id} in-progress")
    execute(cli, f'/vulnhub notes {saved.id} "Created snapshot"')
    execute(cli, "/vulnhub add 192.0.2.1 Other --entry other,456")
    assert "already exists" in output(cli)
    restored = make_cli()
    assert asyncio.run(restored.restore_engagement(cli.engagement_store.engagement_id))
    execute(restored, "/vulnhub")
    assert "Local lab" in output(restored)
    assert "In progress" in output(restored)
    assert "Created snapshot" in output(restored)
    assert "/vulnhub show 123" in output(restored)
    details = AsyncMock(return_value=catalog.Machine(PATH, "Test", "", "", "", []))
    monkeypatch.setattr(catalog, "details", details)
    execute(restored, "/vulnhub show 123")
    details.assert_awaited_once_with("/entry/x,123/")
    execute(restored, f"/vulnhub progress {saved.id} completed")
    [updated] = entries(restored, LedgerSection.TARGETS)
    assert updated.entry["tags"] == ["vulnhub", "vulnhub:123", "ctf:completed"]
    assert updated.entry["notes"] == "Created snapshot"
    assert updated.entry["environment"] == "Lab"


def test_add_tracks_existing_target_without_replacing_its_context(make_cli):
    cli = make_cli()
    ledger = cli.get_resource_ledger(create=True)
    target = {
        "kind": "ip",
        "value": "192.0.2.10",
        "name": "Existing",
        "environment": "Sandbox",
        "tags": ["other", "ctf:completed"],
        "notes": "Keep this",
    }
    ident = asyncio.run(ledger.save_resource(LedgerSection.TARGETS, target))
    source = asyncio.run(
        ledger.save_resource(
            LedgerSection.ASSETS, {"kind": "domain", "value": "vm.example"}
        )
    )
    asyncio.run(
        ledger.add_connection(
            {
                "source_id": source,
                "target_id": ident,
                "relation": "resolves_to",
                "provenance": "declared",
                "note": "Local lab record",
            }
        )
    )
    [connection] = entries(cli, LedgerSection.CONNECTIONS)
    execute(cli, "/vulnhub add 192.0.2.10 Other --entry test-lab,123")
    [saved] = entries(cli, LedgerSection.TARGETS)
    assert saved.id == ident
    assert saved.entry == {
        **target,
        "tags": ["other", "ctf:completed", "vulnhub", "vulnhub:123"],
    }
    assert entries(cli, LedgerSection.CONNECTIONS) == [connection]


def test_add_after_target_and_literal_notes(make_cli):
    cli = make_cli()
    execute(cli, "/target add ip 2001:db8:a:b::10")
    [target] = entries(cli, LedgerSection.TARGETS)
    execute(cli, '/vulnhub add 2001:db8:a:b:0:0:0:10 "Local lab"')
    note = r"don't reboot  C:\vms\dc1 DOM\admin :bug:"
    execute(cli, f"/vulnhub notes {target.id} {note}")
    [saved] = entries(cli, LedgerSection.TARGETS)
    assert saved.id == target.id
    assert saved.entry["notes"] == note
    assert saved.entry["tags"] == ["vulnhub", "ctf:planned"]
    assert saved.entry["name"] == "Local lab"
    execute(cli, "/vulnhub list")
    assert "2001:db8:a:b::10" in output(cli)
    assert note in output(cli)
    execute(cli, f'/vulnhub notes {target.id} ""')
    assert "notes" not in entries(cli, LedgerSection.TARGETS)[0].entry


def test_add_cannot_overwrite_a_concurrently_inserted_target(make_cli, monkeypatch):
    cli = make_cli()
    execute(cli, '/target add ip 192.0.2.1 "Saved concurrently"')
    [target] = entries(cli, LedgerSection.TARGETS)
    with monkeypatch.context() as patch:
        patch.setattr(cli.get_resource_ledger(), "list", AsyncMock(return_value=[]))
        execute(cli, "/vulnhub add 192.0.2.1 Other")
    assert "already exists" in output(cli)
    assert entries(cli, LedgerSection.TARGETS) == [target]


def test_add_cannot_overwrite_a_concurrently_edited_target(make_cli, monkeypatch):
    cli = make_cli()
    execute(cli, "/target add ip 192.0.2.1")
    [original] = entries(cli, LedgerSection.TARGETS)
    ledger = cli.get_resource_ledger()
    asyncio.run(
        ledger.save_resource(
            original.section,
            {**original.entry, "notes": "Saved concurrently"},
            entry_id=original.id,
        )
    )
    [updated] = entries(cli, LedgerSection.TARGETS)
    with monkeypatch.context() as patch:
        patch.setattr(ledger, "list", AsyncMock(return_value=[original]))
        execute(cli, "/vulnhub add 192.0.2.1 Other")
    assert "Resource changed" in output(cli)
    assert entries(cli, LedgerSection.TARGETS) == [updated]


@pytest.mark.parametrize(
    "args",
    ["browse two", "search lab --page two", "progress two planned", "notes two text"],
)
def test_non_numeric_arguments_show_usage(make_cli, args):
    cli = make_cli()
    execute(cli, "/vulnhub " + args)
    assert output(cli).strip() == USAGE


def test_does_not_edit_ordinary_inventory(make_cli):
    cli = make_cli()
    execute(cli, "/target add ip 192.0.2.10")
    [target] = entries(cli, LedgerSection.TARGETS)
    execute(cli, f"/vulnhub notes {target.id} lab")
    execute(cli, "/vulnhub list")
    assert "No VulnHub machines" in output(cli)
    assert entries(cli, LedgerSection.TARGETS) == [target]


def test_invalid_input_and_offline_catalog_leave_inventory_idle(make_cli, monkeypatch):
    cli = make_cli()
    fetch = AsyncMock(side_effect=httpx.ReadTimeout("private text"))
    monkeypatch.setattr(catalog, "_fetch", fetch)
    for args in (
        "list",
        "show //other.example",
        "browse 0",
        "add bad",
        "search --page 1",
        "add 192.0.2.2 --entry bad",
        "progress 1 done",
        'notes 2 "unfinished',
    ):
        execute(cli, "/vulnhub " + args)
    fetch.assert_not_awaited()
    execute(cli, "/vulnhub browse")
    assert "Could not load VulnHub" in output(cli)
    assert "private text" not in output(cli)
    assert cli.engagement_store.engagement_id is None
