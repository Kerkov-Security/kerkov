"""Vulhub container labs share inventory with VMs but keep catalog queries local."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .inventory_panel_browser_test import emit, last_request, resource, sent, snapshot

LAB = {
    "path": "example/lab",
    "name": "Example Lab",
    "app": "example",
    "cve": ["CVE-2025-12345"],
    "tags": ["Example category"],
}


def results(page: Page, *, more: bool = False, **changes: object) -> None:
    request = last_request(page, "vulhub.search")
    emit(
        page,
        "vulhub.results",
        {
            "request_id": request["request_id"],
            "page": request["page"],
            "total": 13 if more or request["page"] > 1 else 1,
            "has_next": more,
            "entries": [{**LAB, **changes}],
        },
    )


@pytest.mark.parametrize("width", [320, 1440])
def test_local_details_paging_and_source_isolation(dashboard: Page, width: int) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    page.locator("#proving-ground-tab").click()
    expect(page.locator("#vulnhub")).to_be_visible()
    expect(page.locator("#vulhub")).to_be_visible()
    expect(page.locator("#vulhub")).to_contain_text("from GitHub")
    expect(page.locator("#vulhub")).to_contain_text(
        "Searches stay on the Kerkov server"
    )
    page.locator("#vl-open").click()
    results(page, more=True)
    page.locator("#vl-results button").click()
    fields = page.locator("#vl-fields")
    expect(fields).to_contain_text("CVE-2025-12345")
    expect(fields).to_contain_text("Example category")
    link = page.locator("#vl-source")
    expect(link).to_have_attribute(
        "href", "https://github.com/vulhub/vulhub/tree/master/example/lab"
    )
    expect(link).to_have_attribute("rel", "noopener noreferrer")
    assert page.locator("#vl-browser").evaluate("e => e.scrollWidth <= e.clientWidth")
    assert len(sent(page, "vulhub.search")) == 1
    assert not sent(page, "vulhub.details") and not sent(page, "vulnhub.details")
    page.locator("#vl-back").click()
    page.locator("#vl-next").click()
    assert last_request(page, "vulhub.search")["page"] == 2
    results(page, name="<b>Other lab</b>", path="example/other", cve=[], tags=[])
    expect(page.locator("#vl-prev")).to_be_focused()
    row = page.locator("#vl-results button")
    expect(row).to_contain_text("<b>Other lab</b>")
    expect(row.locator("b")).to_have_count(0)
    row.click()
    expect(link).to_have_attribute(
        "href", "https://github.com/vulhub/vulhub/tree/master/example/other"
    )
    expect(fields).not_to_contain_text("CVE-2025-12345")
    page.locator("#vl-back").click()
    page.locator("#vl-query").fill("private filter")
    page.locator("#vl-query").press("Enter")
    request = last_request(page, "vulhub.search")
    assert request["query"] == "private filter" and request["page"] == 1
    assert not sent(page, "vulnhub.search")
    page.locator("#vh-open").click()
    expect(page.locator("#vl-browser")).to_be_hidden()
    assert last_request(page, "vulnhub.search")["query"] == ""
    emit(
        page, "vulhub.error", {"request_id": request["request_id"], "detail": "Offline"}
    )
    expect(page.locator("#vh-status")).not_to_contain_text("Offline")
    expect(page.locator("#vh-search button")).to_be_disabled()
    assert not sent(page, "inventory.save") and not sent(page, "user.message")


def test_manual_lab_needs_no_catalog(dashboard: Page) -> None:
    page = dashboard
    page.locator("#proving-ground-tab").click()
    expect(page.locator("#vl-add")).to_be_disabled()
    snapshot(page, [])
    page.locator("#vl-add").click()
    expect(page.locator("#inventory-kind")).to_have_value("url")
    expect(page.locator("#inventory-tags")).to_have_value("vulhub, ctf:planned")
    expect(page.locator("#vh-progress")).to_be_visible()
    assert not sent(page, "vulhub.search") and not sent(page, "vulnhub.search")


def test_second_lab_at_same_address_keeps_the_original(dashboard: Page) -> None:
    page = dashboard
    address = "http://localhost:8080/"
    saved = resource(
        entry={
            "kind": "url",
            "value": address,
            "name": "First lab",
            "tags": ["vulhub", "vulhub:example/first", "ctf:completed"],
            "notes": "Keep these notes",
        }
    )
    snapshot(page, [saved])
    page.locator("#proving-ground-tab").click()
    page.locator("#vl-open").click()
    results(page)
    page.locator("#vl-results button").click()
    page.locator("#vl-register").click()
    page.locator("#inventory-value").fill(address)
    page.locator("#inventory-save").click()
    expect(page.locator("#inventory-form-error")).to_contain_text("already exists")
    assert not sent(page, "inventory.save")
    page.locator("#inventory-cancel").click()
    page.locator("#proving-ground-tab").click()
    row = page.locator("#vh-machines .lab-entry")
    expect(row).to_contain_text("First lab")
    expect(row).to_contain_text("Completed")
    expect(row).to_contain_text("Keep these notes")


def test_container_registration_and_mixed_lab_resume(dashboard: Page) -> None:
    page = dashboard
    snapshot(page, [])
    page.locator("#proving-ground-tab").click()
    page.locator("#vl-open").click()
    results(page)
    page.locator("#vl-results button").click()
    page.locator("#vl-register").click()
    expect(page.locator("#inventory-value")).to_have_value("")
    expect(page.locator("#vh-progress")).to_have_value("ctf:planned")
    page.locator("#inventory-value").fill("http://localhost:8080/")
    page.locator("#vh-progress").select_option("ctf:completed")
    page.locator("#inventory-notes").fill("Saved my notes")
    page.locator("#inventory-save").click()
    save = last_request(page, "inventory.save")
    assert save["create_only"] is True
    assert save["resource"] == {
        "value": "http://localhost:8080/",
        "name": LAB["name"],
        "kind": "url",
        "tags": ["vulhub", "vulhub:example/lab", "ctf:completed"],
        "environment": "Lab",
        "notes": "Saved my notes",
    }
    ident = {"request_id": save["request_id"], "context_id": save["context_id"]}
    emit(page, "inventory.saved", {**ident, "entry_id": 2})
    lab = resource(2, entry=save["resource"])
    snapshot(page, [lab], **ident)
    expect(page.locator("#proving-ground-view")).to_be_visible()
    rows = page.locator("#vh-machines .lab-entry")
    snapshot(page, [], context_id="other")
    expect(rows).to_have_count(0)
    vm = resource(3, entry={"kind": "ip", "value": "192.0.2.10", "tags": ["vulnhub"]})
    snapshot(page, [resource(), vm, lab], context_id="resumed")
    expect(rows).to_have_count(2)
    expect(rows.filter(has_text="192.0.2.10")).to_contain_text("VulnHub")
    saved = rows.filter(has_text=LAB["name"])
    for label in ("Vulhub", "Completed", "Saved my notes"):
        expect(saved).to_contain_text(label)
    assert rows.locator(".lab-identity").evaluate_all(
        "cells => new Set(cells.map(cell => cell.getBoundingClientRect().left)).size === 1"
    )
    page.set_viewport_size({"width": 320, "height": 900})
    assert page.locator("#vh-machines").evaluate("e => e.scrollWidth <= e.clientWidth")
    saved.click()
    expect(page.locator("#inventory-notes")).to_have_value("Saved my notes")
    expect(page.locator("#vh-progress")).to_have_value("ctf:completed")
    assert not sent(page, "user.message")
