"""Browse public machine metadata without submitting a conversation turn."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect

from .inventory_panel_browser_test import emit, last_request, resource, sent, snapshot

PATH = "/entry/test-lab,123/"


def browse(page):
    page.locator("#proving-ground-tab").click()
    assert sent(page, "vulnhub.search") == []
    page.locator("#vh-open").click()
    request = last_request(page, "vulnhub.search")
    assert request["page"] == 1 and request["query"] == ""
    emit(
        page,
        "vulnhub.results",
        {
            "request_id": request["request_id"],
            "has_next": True,
            "entries": [
                {
                    "name": "Test Lab",
                    "author": "<b>Ada</b>",
                    "released": "2020",
                    "path": PATH,
                }
            ],
        },
    )


def show_machine(page):
    browse(page)
    page.locator("#vh-results button").click()
    request = last_request(page, "vulnhub.details")
    assert request["path"] == PATH
    emit(
        page,
        "vulnhub.machine",
        {
            "request_id": request["request_id"],
            "path": PATH,
            "name": "Test Lab",
            "os": "Linux",
            "format": "OVA",
            "dhcp": "Enabled",
            "files": [{"Filename": "lab.ova", "File size": "2 GB", "SHA1": "a" * 40}],
        },
    )


@pytest.mark.parametrize("width", [320, 1440])
def test_detail_navigation_and_plain_text(dashboard, width):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    page.locator("#message-input").fill("Draft")
    show_machine(page)
    expect(page.locator("#vh-fields")).to_contain_text("a" * 40)
    expect(page.locator("#vh-source")).to_have_attribute(
        "href", "https://www.vulnhub.com" + PATH
    )
    assert page.locator("#vh-browser").evaluate("e => e.scrollWidth <= e.clientWidth")
    page.locator("#vh-back").click()
    row = page.locator("#vh-results button")
    expect(row).to_be_focused()
    expect(row).to_contain_text("<b>Ada</b>")
    expect(row.locator("b")).to_have_count(0)
    page.locator("#proving-ground-conversation").click()
    expect(page.locator("#message-input")).to_have_value("Draft")
    assert sent(page, "user.message") == []
    assert sent(page, "inventory.save") == []


def test_pagination_retry_and_stale_results(dashboard):
    page = dashboard
    browse(page)
    page.locator("#vh-next").click()
    request = last_request(page, "vulnhub.search")
    assert request["page"] == 2
    emit(
        page,
        "vulnhub.error",
        {"request_id": request["request_id"], "detail": "Offline"},
    )
    expect(page.locator("#vh-status")).to_have_text("Offline")
    expect(page.locator("#vh-next")).to_be_focused()
    page.locator("#vh-query").fill("Ada")
    page.locator("#vh-query").press("Enter")
    retry = last_request(page, "vulnhub.search")
    assert retry["page"] == 1 and retry["query"] == "Ada"
    emit(page, "vulnhub.error", {"request_id": request["request_id"], "detail": "Late"})
    expect(page.locator("#vh-search button")).to_be_disabled()
    emit(
        page,
        "vulnhub.results",
        {"request_id": retry["request_id"], "entries": [], "has_next": False},
    )
    expect(page.locator("#vh-status")).to_contain_text("No machines found")
    expect(page.locator("#vh-pages")).to_be_hidden()


def test_failed_detail_and_page_changes_keep_keyboard_focus(dashboard):
    page = dashboard
    browse(page)
    row = page.locator("#vh-results button")
    row.click()
    request = last_request(page, "vulnhub.details")
    emit(
        page,
        "vulnhub.error",
        {"request_id": request["request_id"], "detail": "Offline"},
    )
    expect(row).to_be_focused()
    for more in (True, False):
        page.locator("#vh-next").click()
        emit(
            page,
            "vulnhub.results",
            {
                "request_id": last_request(page, "vulnhub.search")["request_id"],
                "has_next": more,
                "entries": [{"name": "Next VM", "path": PATH}],
            },
        )
        expect(page.locator("#vh-next" if more else "#vh-prev")).to_be_focused()


def test_back_during_search_keeps_loading_state_and_focus(dashboard):
    page = dashboard
    show_machine(page)
    query = page.locator("#vh-query")
    query.fill("replacement")
    query.press("Enter")
    page.locator("#vh-back").click()
    expect(page.locator("#vh-status")).to_contain_text("Loading")
    expect(page.locator("#vh-results button")).to_be_disabled()
    expect(query).to_be_focused()
    emit(
        page,
        "vulnhub.results",
        {
            "request_id": last_request(page, "vulnhub.search")["request_id"],
            "entries": [],
            "has_next": False,
        },
    )
    expect(page.locator("#vh-status")).to_contain_text("No machines")
    expect(query).to_be_focused()


def test_duplicate_vm_keeps_form_open_without_overwriting_target(dashboard):
    page = dashboard
    snapshot(page, [resource(entry={"kind": "ip", "value": "192.0.2.1"})])
    show_machine(page)
    page.locator("#vh-register").click()
    page.locator("#inventory-value").fill("192.0.2.1")
    page.locator("#inventory-save").click()
    expect(page.locator("#inventory-form-error")).to_contain_text("already exists")
    expect(page.locator("#inventory-name")).to_have_value("Test Lab")
    assert not sent(page, "inventory.save")


def test_registration_uses_inventory_and_preserves_the_machine_on_edit(dashboard):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    page.locator("#vh-register").click()
    expect(page.locator("#inventory-value")).to_have_value("")
    expect(page.locator("#inventory-name")).to_have_value("Test Lab")
    expect(page.locator("#vh-progress")).to_have_value("ctf:planned")
    assert sent(page, "inventory.save") == []
    page.locator("#inventory-value").fill("192.0.2.1")
    page.locator("#vh-progress").select_option("ctf:in-progress")
    page.locator("#inventory-notes").fill("Snapshot taken")
    page.locator("#inventory-save").click()
    request = last_request(page, "inventory.save")
    assert request["create_only"] is True
    assert request["context_id"] == "context-1"
    assert request["section"] == "targets"
    assert request["resource"] == {
        "name": "Test Lab",
        "kind": "ip",
        "value": "192.0.2.1",
        "environment": "Lab",
        "tags": ["vulnhub", "vulnhub:123", "ctf:in-progress"],
        "notes": "Snapshot taken",
    }
    emit(
        page,
        "inventory.saved",
        {"request_id": request["request_id"], "entry_id": 8, "context_id": "context-1"},
    )
    stored = resource(8, entry=request["resource"])
    snapshot(page, [stored], request_id=request["request_id"])
    expect(page.locator("#proving-ground-tab")).to_be_focused()
    expect(page.locator("#proving-ground-view")).to_be_visible()
    expect(page.locator("#ctf-view")).to_be_hidden()
    machine = page.locator("#vh-machines .lab-entry")
    expect(machine).to_contain_text("In progress")
    machine.click()
    expect(page.locator("#inventory-notes")).to_have_value("Snapshot taken")
    page.locator("#vh-progress").select_option("ctf:completed")
    page.locator("#inventory-save").click()
    edit = last_request(page, "inventory.save")
    assert "create_only" not in edit
    assert edit["entry_id"] == 8
    assert edit["expected_updated_at"] == stored["updated_at"]
    assert edit["resource"]["tags"] == ["vulnhub", "vulnhub:123", "ctf:completed"]
    assert sent(page, "user.message") == []


def test_manual_registration_needs_no_lookup_and_preserves_open_edits(dashboard):
    page = dashboard
    page.locator("#proving-ground-tab").click()
    expect(page.locator("#vh-add")).to_be_disabled()
    snapshot(page, [])
    page.locator("#vh-add").click()
    expect(page.locator("#inventory-kind")).to_have_value("ip")
    expect(page.locator("#inventory-tags")).to_have_value("vulnhub, ctf:planned")
    page.locator("#inventory-name").fill("My lab")
    page.locator("#proving-ground-tab").click()
    expect(page.locator("#vh-add")).to_be_disabled()
    page.locator("#proving-ground-targets").click()
    expect(page.locator("#inventory-name")).to_have_value("My lab")
    page.locator("#inventory-cancel").click()
    page.locator("#inventory-add").click()
    expect(page.locator("#vh-progress")).to_be_hidden()
    assert sent(page, "vulnhub.search") == []
    assert sent(page, "inventory.save") == []


def test_machine_list_tracks_the_current_inventory_only(dashboard):
    page = dashboard
    page.locator("#proving-ground-tab").click()
    saved = resource(
        2,
        entry={
            "value": "192.0.2.2",
            "kind": "ip",
            "tags": ["vulnhub", "ctf:completed"],
        },
    )
    snapshot(page, [resource(), saved])
    expect(page.locator("#vh-machines .lab-entry")).to_have_count(1)
    expect(page.locator("#vh-machines")).to_contain_text("Completed")
    button = page.locator("#vh-machines .lab-entry")
    button.focus()
    saved["entry"]["name"] = "Updated VM"
    snapshot(page, [resource(), saved])
    expect(button).to_be_focused()
    expect(button).to_contain_text("Updated VM")
    button.press("Enter")
    expect(page.locator("#inventory-name")).to_have_value("Updated VM")
    snapshot(page, [], context_id="next")
    snapshot(page, [saved])
    expect(page.locator("#vh-saved")).to_be_hidden()
    expect(page.locator("#vh-machines .lab-entry")).to_have_count(0)
