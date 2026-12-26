"""`/browser local` can be stopped and still answers with reply cards."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .agent_panel_browser_test import emit
from .stop_controls_browser_test import submit


def test_connecting_shows_cards_and_keeps_stop_available(dashboard: Page) -> None:
    page = dashboard
    message_id = submit(page, "/browser local")
    emit(
        page,
        "user.message.accepted",
        {"message_id": message_id, "stoppable": True, "typed_command": True},
    )
    emit(
        page,
        "local_browser.result",
        {
            "title": "Local browser not connected",
            "detail": "Line one\nLine two",
            "failed": True,
            "reply_to": message_id,
        },
    )

    stop = page.get_by_role("button", name="Stop main run", exact=True)
    expect(stop).to_be_enabled()
    card = page.locator(".command-reply")
    expect(card).to_have_attribute("data-failed", "true")
    expect(card).to_contain_text("Line two")

    for fields in ({}, {"reply_to": "older-message"}):
        emit(page, "local_browser.result", {"title": "Unrelated", **fields})
    expect(card).to_have_count(1)

    # A failure of the command itself is a card too, not an activity entry.
    emit(page, "error", {"detail": "Broken", "reply_to": message_id})
    expect(card).to_have_count(2)
    expect(page.locator(".activity-item")).to_have_count(0)
