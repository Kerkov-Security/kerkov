"""Exercise VulnHub commands through the shared terminal parser."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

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
    execute(cli, "/vulnhub search Test Lab --page 3")
    search.assert_awaited_with("Test Lab", 3)
    execute(cli, "/vulnhub show test-lab,123")
    details.assert_awaited_once_with(PATH)
    assert "[red]Test[/red]" in output(cli)
    assert catalog.ORIGIN + PATH in output(cli)
    assert "SHA1: abc" in output(cli)
    assert not cli.conversation_history
    assert cli.engagement_store.engagement_id is None


def test_register_update_resume_and_preserve_unrelated_tags(make_cli):
    cli = make_cli()
    execute(cli, '/vulnhub add 192.0.2.1 "Local lab" --entry test-lab,123')
    [saved] = entries(cli, LedgerSection.TARGETS)
    assert saved.entry["tags"] == ["vulnhub", "ctf:planned", "vulnhub:123"]
    execute(cli, f"/vulnhub progress {saved.id} in-progress")
    execute(cli, f'/vulnhub notes {saved.id} "Created snapshot"')
    execute(cli, "/vulnhub add 192.0.2.1")
    assert "already exists" in output(cli)
    restored = make_cli()
    assert asyncio.run(restored.restore_engagement(cli.engagement_store.engagement_id))
    execute(restored, "/vulnhub")
    assert "Local lab" in output(restored)
    assert "In progress" in output(restored)
    assert "Created snapshot" in output(restored)
    execute(restored, f"/vulnhub progress {saved.id} completed")
    [updated] = entries(restored, LedgerSection.TARGETS)
    assert updated.entry["tags"] == ["vulnhub", "vulnhub:123", "ctf:completed"]
    assert updated.entry["notes"] == "Created snapshot"
    assert updated.entry["environment"] == "Lab"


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
