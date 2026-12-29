"""Main-run Stop stays correlated through cleanup, failures and later turns."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .agent_panel_browser_test import agent_snapshot, emit
from .browser_support import change_role


def requests(page: Page, event: str) -> list[dict[str, Any]]:
    return page.evaluate(
        "type => window.sentEvents.filter(event => event.type === type)", event
    )


def submit(
    page: Page, message: str = "Review the local repository", *, stoppable: bool = True
) -> str:
    page.get_by_label("Message", exact=True).fill(message)
    page.get_by_label("Message", exact=True).press("Enter")
    request = requests(page, "user.message")[-1]
    emit(
        page,
        "user.message.accepted",
        {"message_id": request["message_id"], "stoppable": stoppable},
    )
    return request["message_id"]


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_stop_replaces_send_in_place_until_the_turn_finishes(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    send = page.locator("#composer #send-button")
    stop = page.locator("#composer #stop-button")
    expect(send).to_be_visible()
    position = send.bounding_box()
    message_id = submit(page)
    expect(send).to_be_hidden()
    expect(stop).to_be_enabled()
    assert stop.bounding_box() == position
    page.locator("#inventory-tab").click()
    expect(page.locator(".site-header #stop-button")).to_be_visible()
    page.locator("#conversation-tab").click()
    expect(stop).to_be_visible()
    assert stop.bounding_box() == position
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": False})
    expect(stop).to_be_hidden()
    expect(send).to_be_enabled()
    assert send.bounding_box() == position


@pytest.mark.parametrize("width", [320, 1280])
def test_stop_waits_for_cleanup_then_allows_another_message(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    stop = page.get_by_role("button", name="Stop main run", exact=True)
    expect(stop).to_be_hidden()
    message_id = submit(page)
    emit(page, "turn.start", {})
    emit(page, "status.start", {"label": "Thinking"})
    emit(page, "assistant.message", {"message": "Checking authentication."})
    expect(stop).to_be_enabled()
    stop.focus()
    stop.press("Enter")
    assert requests(page, "user.message.stop") == [
        {"type": "user.message.stop", "message_id": message_id}
    ]
    expect(page.locator("#stop-button")).to_have_text("Stopping…")
    expect(page.locator("#stop-button")).to_be_disabled()
    expect(page.locator("#stop-button span")).to_be_hidden()
    expect(page.locator("#composer-stopping")).to_be_visible()
    expect(page.locator("#send-button")).to_be_hidden()
    expect(page.locator("#message-input")).to_be_enabled()
    emit(page, "user.message.stopping", {"message_id": message_id})
    emit(page, "status.end", {})
    emit(page, "turn.end", {})
    emit(page, "status.start", {"label": "Finishing tool cleanup"})
    expect(page.locator("#engine-state")).to_have_text("Stopping…")
    page.locator("#stop-button").evaluate("button => button.click()")
    assert len(requests(page, "user.message.stop")) == 1
    page.locator("#message-input").fill("Keep this draft")
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#send-button")).to_be_visible()
    expect(page.locator("#composer-stopping")).to_be_visible()
    expect(page.locator("#composer-stopping")).to_be_in_viewport()
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": True})
    expect(page.locator("#composer-stopping")).to_be_hidden()
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#send-button")).to_be_visible()
    expect(page.locator("#message-input")).to_be_enabled()
    expect(page.locator("#message-input")).to_be_focused()
    expect(page.locator("#message-input")).to_have_value("Keep this draft")
    expect(page.locator("#message-stream")).to_contain_text("Run stopped")
    expect(page.locator("#message-stream")).to_contain_text("Checking authentication.")
    expect(page.locator(".message.user")).to_have_text("YouReview the local repository")
    submit(page, "Check just the authentication module")
    assert len(requests(page, "user.message")) == 2
    expect(stop).to_be_enabled()


def test_a_turn_started_by_an_agent_report_can_be_stopped(dashboard: Page) -> None:
    page = dashboard
    composer = page.get_by_label("Message", exact=True)
    composer.fill("Half-written")
    emit(page, "agent.turn", {"message_id": "server-1", "agents": ["recon-web"]})
    expect(composer).to_be_enabled()
    expect(page.locator("#message-stream")).to_contain_text("recon-web")
    expect(page.locator(".message.user")).to_have_count(0)
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#send-button")).to_be_visible()
    page.locator("#inventory-tab").click()
    page.get_by_role("button", name="Stop main run", exact=True).click()
    assert requests(page, "user.message.stop") == [
        {"type": "user.message.stop", "message_id": "server-1"}
    ]
    emit(page, "user.message.complete", {"message_id": "server-1", "stopped": True})
    page.locator("#conversation-tab").click()
    expect(composer).to_be_enabled()
    expect(composer).to_have_value("Half-written")


def test_a_message_that_loses_to_an_agent_turn_keeps_its_text(dashboard: Page) -> None:
    page = dashboard
    composer = page.get_by_label("Message", exact=True)
    composer.fill("Check the login form")
    composer.press("Enter")
    [sent] = requests(page, "user.message")
    emit(page, "agent.turn", {"message_id": "server-1", "agents": ["recon-web"]})
    emit(
        page,
        "user.message.rejected",
        {"message_id": sent["message_id"], "detail": "The queue is full."},
    )
    expect(page.locator("#send-button")).to_be_enabled()
    emit(page, "user.message.complete", {"message_id": "server-1", "stopped": False})
    expect(composer).to_have_value("Check the login form")


def test_a_message_accepted_after_an_agent_turn_is_shown_and_stoppable(
    dashboard: Page,
) -> None:
    page = dashboard
    composer = page.get_by_label("Message", exact=True)
    stop = page.get_by_role("button", name="Stop main run", exact=True)
    composer.fill("Check the login form")
    composer.press("Enter")
    [sent] = requests(page, "user.message")
    message_id = sent["message_id"]
    emit(page, "agent.turn", {"message_id": "server-1", "agents": ["recon-web"]})
    emit(page, "user.message.complete", {"message_id": "server-1", "stopped": False})
    # Still unanswered, so the next draft has to wait.
    composer.fill("And the signup form")
    expect(page.locator("#send-button")).to_be_disabled()
    composer.press("Enter")
    assert len(requests(page, "user.message")) == 1
    expect(stop).to_be_hidden()
    emit(page, "user.message.accepted", {"message_id": message_id, "stoppable": True})
    expect(page.locator(".message.user")).to_have_text("YouCheck the login form")
    expect(composer).to_have_value("And the signup form")
    expect(stop).to_be_hidden()
    expect(page.locator("#send-button")).to_be_enabled()
    composer.clear()
    stop.click()
    assert requests(page, "user.message.stop") == [
        {"type": "user.message.stop", "message_id": message_id}
    ]
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": True})
    expect(composer).to_be_enabled()


def test_a_message_rejected_after_an_agent_turn_unlocks_the_composer(
    dashboard: Page,
) -> None:
    page = dashboard
    composer = page.get_by_label("Message", exact=True)
    composer.fill("Check the login form")
    composer.press("Enter")
    [sent] = requests(page, "user.message")
    emit(page, "agent.turn", {"message_id": "server-1", "agents": ["recon-web"]})
    emit(page, "user.message.complete", {"message_id": "server-1", "stopped": False})
    emit(
        page,
        "user.message.rejected",
        {"message_id": sent["message_id"], "detail": "Kerkov is already working."},
    )
    expect(composer).to_be_enabled()
    expect(composer).to_have_value("Check the login form")


def test_stale_stop_events_cannot_change_a_new_turn(dashboard: Page) -> None:
    page = dashboard
    old_id = submit(page)
    emit(page, "user.message.complete", {"message_id": old_id, "stopped": False})
    current_id = submit(page, "Continue the review")
    emit(page, "user.message.stopping", {"message_id": old_id})
    expect(page.locator("#stop-button")).to_have_text("Stop")
    page.get_by_role("button", name="Stop main run", exact=True).click()
    emit(
        page,
        "user.message.stop_rejected",
        {"message_id": old_id, "detail": "Old error"},
    )
    emit(page, "user.message.complete", {"message_id": old_id, "stopped": True})
    expect(page.locator("#stop-button")).to_have_text("Stopping…")
    expect(page.locator("#message-stream")).not_to_contain_text("Old error")
    expect(page.locator("#message-stream")).not_to_contain_text("Run stopped")
    emit(page, "user.message.complete", {"message_id": current_id, "stopped": False})
    emit(page, "user.message.stopping", {"message_id": current_id})
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#message-input")).to_be_enabled()


def test_stop_rejection_can_be_retried(
    dashboard: Page,
) -> None:
    page = dashboard
    message_id = submit(page)
    stop = page.get_by_role("button", name="Stop main run", exact=True)
    stop.click()
    hostile = '<img src=x onerror="window.stopInjected=true">'
    emit(
        page,
        "user.message.stop_rejected",
        {"message_id": message_id, "detail": hostile},
    )
    expect(stop).to_be_enabled()
    expect(page.locator("#message-stream")).to_contain_text(hostile)
    expect(page.locator(".activity-detail img")).to_have_count(0)
    assert page.evaluate("window.stopInjected === undefined")
    stop.click()
    assert len(requests(page, "user.message.stop")) == 2
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": True})
    expect(page.locator("#message-input")).to_be_enabled()


def test_stop_removes_only_cancelled_approvals_and_preserves_agents(
    dashboard: Page,
) -> None:
    page = dashboard
    agent = agent_snapshot(id="a1", agent_run_id="012345abcdef", cancel_requested=False)
    emit(page, "agent.updated", {"agent": agent})
    page.get_by_role("button", name="config-review Tool:").click()
    page.get_by_role("button", name="Inspect config-review", exact=True).click()
    instructions = page.get_by_label("Send instructions", exact=True)
    instructions.fill("Keep reviewing cookie flags")
    message_id = submit(page)
    for approval_id in ("main-approval", "other-approval"):
        emit(
            page,
            "approval.request",
            {"approval_id": approval_id, "tool": "read_file", "params": {}},
        )
    page.get_by_role("button", name="Stop main run", exact=True).click()
    emit(
        page,
        "approval.cancelled",
        {"approval_id": "main-approval", "detail": "Run stopped"},
    )
    expect(page.locator('[data-approval-id="main-approval"]')).to_have_count(0)
    expect(page.locator('[data-approval-id="other-approval"]')).to_be_visible()
    expect(page.locator("#approval-state")).to_have_text("Awaiting decision")
    emit(page, "approval.cancelled", {"approval_id": "other-approval"})
    expect(page.locator("#approval-tray")).to_be_hidden()
    expect(page.locator("#conversation-approval-indicator")).to_be_hidden()
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": True})
    expect(instructions).to_have_value("Keep reviewing cookie flags")
    expect(instructions).to_be_enabled()
    expect(page.get_by_role("button", name="Stop agent", exact=True)).to_be_enabled()
    expect(page.locator("#agent-count")).to_have_text("1")
    assert requests(page, "agent.stop") == []


def test_failed_stop_send_recovers_and_disconnect_preserves_content(
    dashboard: Page,
) -> None:
    page = dashboard
    message_id = submit(page)
    emit(page, "assistant.message", {"message": "Found the authentication module."})
    page.locator("#message-input").fill("Follow up on cookies")
    page.locator("#inventory-tab").click()
    page.evaluate(
        "() => { window.testSocket.send = () => { throw new Error('Connection lost'); }; }"
    )
    stop = page.get_by_role("button", name="Stop main run", exact=True)
    stop.click()
    expect(stop).to_be_enabled()
    expect(page.locator("#message-stream")).to_contain_text(
        "Unable to send WebSocket message"
    )
    page.evaluate("() => { window.testSocket.send = () => {}; }")
    stop.click()
    expect(page.locator("#stop-button")).to_have_text("Stopping…")
    page.evaluate("window.testSocket.close()")
    page.locator("#conversation-tab").click()
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#message-input")).to_be_disabled()
    expect(page.locator("#message-input")).to_have_value("Follow up on cookies")
    expect(page.locator("#message-stream")).to_contain_text(
        "Found the authentication module."
    )
    expect(page.locator("#engine-state")).to_have_text("Offline")
    emit(page, "user.message.stopping", {"message_id": message_id})
    expect(page.locator("#stop-button")).to_be_hidden()


def test_session_commands_do_not_offer_stop(dashboard: Page) -> None:
    # Which commands are stoppable is decided server-side (stop_transport_test);
    # the page only honours the flag it is sent.
    page = dashboard
    message_id = submit(page, "/clear", stoppable=False)
    expect(page.locator("#stop-button")).to_be_hidden()
    expect(page.locator("#send-button")).to_be_visible()
    expect(page.locator("#message-input")).to_be_enabled()
    emit(page, "user.message.complete", {"message_id": message_id})
    change_role(page, "blue")
    expect(page.locator("#stop-button")).to_be_hidden()
    assert requests(page, "user.message.stop") == []


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(
    "viewport", [{"width": 320, "height": 844}, {"width": 1000, "height": 650}]
)
def test_stop_header_fits_and_is_available_on_other_tabs(
    dashboard: Page, theme: str, viewport: dict[str, int]
) -> None:
    page = dashboard
    page.set_viewport_size(viewport)
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    submit(page)
    page.get_by_role("tab", name="Assets & targets").click()
    page.get_by_role("button", name="Stop main run", exact=True).click()
    expect(page.locator("#stop-button")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_stop_waits_for_server_capability_and_ignores_stale_acceptance(dashboard):
    page = dashboard
    page.get_by_label("Message", exact=True).fill("A future local command")
    page.get_by_label("Message", exact=True).press("Enter")
    request = requests(page, "user.message")[-1]
    expect(page.locator("#stop-button")).to_be_hidden()
    emit(page, "user.message.accepted", {"message_id": "stale", "stoppable": True})
    expect(page.locator("#stop-button")).to_be_hidden()
    emit(
        page,
        "user.message.accepted",
        {"message_id": request["message_id"], "stoppable": False},
    )
    expect(page.locator("#stop-button")).to_be_hidden()
