"""Background notices wait behind the welcome screen until the conversation starts."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kerkov.web.project.settings")

django = pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect  # noqa: E402

django.setup()

from tests.web.browser_support import emit, start_conversation  # noqa: E402


def test_release_notice_shows_the_upgrade_command_without_leaving_home(
    dashboard: Page,
) -> None:
    message = "Kerkov 1.2.3 is available. Upgrade with command --web"
    emit(dashboard, "update.available", {"message": message})
    expect(dashboard.locator("#welcome-state")).to_be_visible()
    notice = dashboard.locator("#update-notice")
    expect(notice.locator("span")).to_have_text(message)
    expect(notice).to_be_visible()
    start_conversation(dashboard, "Hello")
    expect(notice).to_be_visible()
    dashboard.get_by_role("button", name="Dismiss update notice").click()
    expect(notice).to_be_hidden()
    expect(dashboard.locator("#message-stream")).not_to_contain_text(message)


def test_a_background_notice_keeps_the_welcome_screen(dashboard: Page) -> None:
    page = dashboard
    emit(page, "log.info", {"message": "Workspace indexed."})

    expect(page.locator("#welcome-state")).to_be_visible()
    expect(page.locator("#message-stream .activity-group")).to_have_count(0)
    expect(page.locator("#welcome-notices")).to_have_text("1 notice waiting · Show")
    expect(page.locator("#welcome-notices")).to_have_attribute("data-alert", "false")


def test_warnings_are_counted_ahead_of_plain_notices(dashboard: Page) -> None:
    page = dashboard
    emit(page, "log.info", {"message": "Workspace indexed."})
    emit(page, "log.warning", {"message": "MCP server burp: failed"})
    emit(page, "log.warning", {"message": "Provider not ready"})

    notices = page.locator("#welcome-notices")
    expect(notices).to_have_text("2 warnings waiting · Show")
    expect(notices).to_have_attribute("data-alert", "true")


def test_show_opens_the_held_notices(dashboard: Page) -> None:
    page = dashboard
    emit(page, "log.info", {"message": "Workspace indexed."})
    emit(page, "log.warning", {"message": "MCP server burp: failed"})

    page.locator("#welcome-notices").click()

    expect(page.locator("#welcome-state")).to_be_hidden()
    group = page.locator("#message-stream .activity-group")
    expect(group).to_have_count(1)
    expect(group).to_have_attribute("open", "")
    expect(group.locator("summary")).to_have_text("Activity · 1 event")
    expect(group.locator(".activity-item")).to_have_text("Workspace indexed.")
    expect(page.locator("#message-stream > .activity-item")).to_have_text(
        "MCP server burp: failed"
    )


def test_held_notices_come_before_the_first_message(dashboard: Page) -> None:
    page = dashboard
    emit(page, "log.warning", {"message": "MCP server burp: failed"})

    start_conversation(page, "Map the staging network")

    children = page.locator("#message-stream > :not(#welcome-state)")
    expect(children.nth(0)).to_contain_text("MCP server burp: failed")
    expect(children.nth(1)).to_contain_text("Map the staging network")
    expect(page.locator("#welcome-notices")).to_be_hidden()


def test_activity_during_a_submission_shows_at_once(dashboard: Page) -> None:
    page = dashboard
    page.get_by_label("Message", exact=True).fill("/verbosity")
    page.get_by_label("Message", exact=True).press("Enter")

    emit(page, "log.info", {"message": "Verbosity: standard"})

    expect(page.locator("#welcome-state")).to_be_hidden()
    expect(page.locator(".activity-item")).to_have_text("Verbosity: standard")


def test_clearing_the_conversation_drops_held_notices(dashboard: Page) -> None:
    page = dashboard
    emit(page, "log.warning", {"message": "MCP server burp: failed"})

    emit(page, "session.cleared", {})
    emit(page, "log.info", {"message": "Run stopped by user"})

    expect(page.locator("#message-stream")).not_to_contain_text("burp")
    expect(page.locator(".activity-item")).to_have_text("Run stopped by user")
