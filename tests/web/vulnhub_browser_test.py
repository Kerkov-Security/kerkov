"""Browse public machine metadata without submitting a conversation turn."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import expect

from .inventory_panel_browser_test import emit, last_request, sent

PATH = "/entry/test-lab,123/"


def browse(page):
    page.locator("#ctf-tab").click()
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
    page.locator("#conversation-tab").click()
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
