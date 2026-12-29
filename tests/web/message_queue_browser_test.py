"""The composer queues messages during a turn and lists them with actions."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("django")
pytest.importorskip("playwright.sync_api")
import django
from playwright.sync_api import Page, expect

django.setup()

from .browser_support import emit, last_request, sent


def _composer(page: Page):
    return page.get_by_label("Message", exact=True)


def _start(page: Page, message: str = "go", *, stoppable: bool = True) -> str:
    _composer(page).fill(message)
    _composer(page).press("Enter")
    message_id = last_request(page, "user.message")["message_id"]
    emit(
        page,
        "user.message.accepted",
        {
            "message_id": message_id,
            "stoppable": stoppable,
            "typed_command": not stoppable,
        },
    )
    expect(page.locator("#engine-state")).to_have_text("Working")
    return message_id


def _entries(*texts: str, held: bool = False) -> dict[str, Any]:
    return {
        "held": held,
        "entries": [
            {"id": f"id-{text}", "preview": text, "command": text.startswith("/")}
            for text in texts
        ],
    }


def _action(page: Page, label: str, entry: str):
    return page.get_by_role("button", name=f"{label}: {entry}", exact=True)


def test_a_message_sent_during_a_turn_is_queued(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    composer = _composer(page)
    expect(composer).to_be_enabled()
    expect(page.locator("#composer-hint")).to_contain_text("Enter to queue")
    composer.fill("also port 80")
    expect(page.get_by_role("button", name="Queue message")).to_be_enabled()
    composer.press("Enter")
    request = last_request(page, "user.message")
    assert request["message"] == "also port 80"
    # Unanswered, so a second Enter cannot send it twice.
    composer.press("Enter")
    assert len(sent(page, "user.message")) == 2
    composer.press_sequentially(" and 443")
    emit(page, "queue.updated", _entries("also port 80"))
    emit(
        page,
        "user.message.queued",
        {"message_id": request["message_id"], "entry_id": "id-also port 80"},
    )
    expect(composer).to_have_value(" and 443")
    expect(page.locator("#send-button")).to_be_enabled()
    expect(page.locator("#message-queue-status")).to_have_text("1 queued")
    expect(page.locator(".message.user")).to_have_count(1)
    expect(page.get_by_role("button", name="Stop main run")).to_be_enabled()


def test_delivery_shows_the_message_where_the_model_read_it(dashboard: Page) -> None:
    page = dashboard
    message_id = _start(page)
    emit(page, "queue.updated", _entries("one", "two"))
    emit(page, "assistant.message", {"message": "Scanning."})
    emit(page, "queue.updated", _entries("two"))
    emit(page, "user.message.delivered", {"entry_id": "id-one", "message": "one"})
    expect(page.locator(".message").last).to_have_text("Youone")
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": False})
    emit(page, "queue.updated", _entries())
    emit(
        page,
        "queue.turn",
        {
            "message_id": "id-two",
            "message": "two",
            "stoppable": True,
            "typed_command": False,
        },
    )
    expect(page.locator(".message").last).to_have_text("Youtwo")
    expect(page.locator("#message-queue")).to_be_hidden()
    page.get_by_role("button", name="Stop main run").click()
    assert last_request(page, "user.message.stop")["message_id"] == "id-two"
    emit(page, "user.message.complete", {"message_id": "id-two", "stopped": True})
    expect(page.locator("#engine-state")).not_to_have_text("Working")


def test_a_queued_command_answers_with_a_card(dashboard: Page) -> None:
    page = dashboard
    emit(
        page,
        "queue.turn",
        {
            "message_id": "id-1",
            "message": "/mode",
            "stoppable": False,
            "typed_command": True,
        },
    )
    emit(
        page,
        "mode.info",
        {"current": "red", "name": "Red Team", "description": "d", "reply_to": "id-1"},
    )
    expect(page.locator(".command-reply")).to_have_attribute(
        "aria-label", "Mode: Red Team"
    )
    expect(page.locator("#stop-button")).to_be_hidden()


def test_each_button_sends_its_action(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    emit(page, "queue.updated", _entries("one", "two"))
    expect(_action(page, "Move to top", "one")).to_have_count(0)
    expected = []
    for label, action in (
        ("Send now", "send_now"),
        ("Move to top", "top"),
        ("Edit", "edit"),
        ("Remove", "remove"),
    ):
        _action(page, label, "two").click()
        expected.append(
            {"type": "queue.action", "action": action, "entry_id": "id-two"}
        )
    assert sent(page, "queue.action") == expected


def test_send_now_names_what_it_interrupts(dashboard: Page) -> None:
    page = dashboard
    effect = page.locator("#message-queue-effect")
    _start(page)
    emit(page, "queue.updated", _entries("one"))
    expect(effect).to_have_text("Send now stops the reply.")
    emit(page, "tool.start", {"name": "exec", "params": {}})
    emit(page, "tool.pending_approval", {"name": "exec", "params": {}})
    emit(
        page,
        "approval.request",
        {"approval_id": "a1", "tool": "exec", "params": {}, "call": "exec()"},
    )
    expect(effect).to_have_text("Send now withdraws exec.")
    emit(page, "approval.resolved", {"approval_id": "a1", "decision": "approve_once"})
    emit(page, "status.start", {"label": "Running exec... "})
    expect(effect).to_have_text("Send now stops exec.")
    emit(page, "tool.result", {"name": "exec", "success": True, "output": ""})
    expect(effect).to_have_text("Send now stops the reply.")

    # A denied call has no result; the next request shows it is over.
    emit(page, "tool.pending_approval", {"name": "http", "params": {}})
    expect(effect).to_have_text("Send now stops http.")
    emit(page, "status.start", {"label": "Thinking... "})
    expect(effect).to_have_text("Send now stops the reply.")


def test_send_now_waits_for_a_command(dashboard: Page) -> None:
    page = dashboard
    _start(page, "/skill install x", stoppable=False)
    emit(page, "queue.updated", _entries("one"))
    expect(page.locator("#message-queue-effect")).to_have_text(
        "Send now waits for the command to end."
    )


def test_a_held_queue_says_so_and_can_still_be_sent(dashboard: Page) -> None:
    page = dashboard
    message_id = _start(page)
    emit(page, "queue.updated", _entries("one", held=True))
    emit(page, "user.message.complete", {"message_id": message_id, "stopped": True})
    expect(page.locator("#message-queue-status")).to_have_text(
        "1 queued, on hold until you send again"
    )
    expect(page.locator("#message-queue-effect")).to_have_text("")
    expect(_action(page, "Send now", "one")).to_be_enabled()
    expect(page.get_by_role("button", name="Send message")).to_be_enabled()


def test_a_message_queued_behind_a_held_one_starts_with_that_one(
    dashboard: Page,
) -> None:
    page = dashboard
    emit(page, "queue.updated", _entries("held", held=True))
    _composer(page).fill("continue")
    _composer(page).press("Enter")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "queue.updated", _entries("held", "continue"))
    emit(page, "user.message.queued", {"message_id": message_id, "entry_id": "x"})
    emit(page, "queue.updated", _entries("continue"))
    emit(
        page,
        "queue.turn",
        {
            "message_id": "id-held",
            "message": "held",
            "stoppable": True,
            "typed_command": False,
        },
    )
    expect(_composer(page)).to_have_value("")
    expect(page.locator(".message.user")).to_have_text("Youheld")
    expect(page.locator("#engine-state")).to_have_text("Working")
    emit(page, "user.message.complete", {"message_id": "id-held", "stopped": False})
    expect(page.locator("#engine-state")).not_to_have_text("Working")


def test_editing_returns_the_message_before_the_draft(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    emit(page, "queue.updated", _entries("one"))
    _composer(page).fill("draft")
    _action(page, "Edit", "one").click()
    emit(page, "queue.updated", _entries())
    emit(page, "queue.edited", {"entry_id": "id-one", "message": "one in full"})
    expect(_composer(page)).to_have_value("one in full\ndraft")
    expect(_composer(page)).to_be_focused()


def _send_unanswered(page: Page, message: str) -> str:
    _composer(page).fill(message)
    _composer(page).press("Enter")
    request = last_request(page, "user.message")
    assert request["message"] == message
    return request["message_id"]


def test_a_late_acknowledgement_leaves_the_next_draft_alone(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    message_id = _send_unanswered(page, "one")
    _composer(page).press("ControlOrMeta+a")
    _composer(page).press_sequentially("one more thing")
    emit(page, "queue.updated", _entries("one"))
    emit(page, "user.message.queued", {"message_id": message_id, "entry_id": "id-one"})
    expect(_composer(page)).to_have_value("one more thing")


def test_an_edit_answered_first_does_not_bring_back_the_sent_text(
    dashboard: Page,
) -> None:
    page = dashboard
    _start(page)
    emit(page, "queue.updated", _entries("old"))
    _action(page, "Edit", "old").click()
    message_id = _send_unanswered(page, "new")
    emit(page, "queue.updated", _entries())
    emit(page, "queue.edited", {"entry_id": "id-old", "message": "old"})
    emit(page, "queue.updated", _entries("new"))
    emit(page, "user.message.queued", {"message_id": message_id, "entry_id": "id-new"})
    expect(_composer(page)).to_have_value("old")


@pytest.mark.parametrize("busy", [True, False])
@pytest.mark.parametrize("draft", ["", "next"])
def test_a_refused_message_returns_ahead_of_the_next_draft(
    dashboard: Page, busy: bool, draft: str
) -> None:
    page = dashboard
    if busy:
        _start(page)
    message_id = _send_unanswered(page, "refused")
    expect(_composer(page)).to_have_value("")
    _composer(page).press_sequentially(draft)
    emit(
        page,
        "user.message.rejected",
        {"message_id": message_id, "detail": "The queue is full."},
    )
    expect(_composer(page)).to_have_value(f"refused\n{draft}" if draft else "refused")
    _composer(page).press_sequentially("!")
    expect(_composer(page)).to_have_value(f"refused\n{draft}!" if draft else "refused!")


@pytest.mark.parametrize("width", [320, 1280])
def test_a_draft_brings_the_queue_arrow_back_beside_stop(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    _start(page)
    stop, send = page.locator("#stop-button"), page.locator("#send-button")
    expect(stop).to_be_enabled()
    expect(send).to_be_hidden()
    place = stop.bounding_box()

    _composer(page).fill("  ")
    expect(send).to_be_hidden()
    _composer(page).fill("also port 80")
    expect(send).to_be_enabled()
    expect(send).to_have_accessible_name("Queue message")
    # Stop never moves, so a second click on the arrow cannot land on it.
    assert stop.bounding_box() == place
    arrow = send.bounding_box()
    assert arrow["x"] >= 0 and arrow["x"] + arrow["width"] <= place["x"]

    send.click()
    assert last_request(page, "user.message")["message"] == "also port 80"
    expect(_composer(page)).to_have_value("")
    expect(send).to_be_hidden()
    expect(_composer(page)).to_be_focused()
    assert stop.bounding_box() == place
    assert sent(page, "user.message.stop") == []


def test_a_short_screen_keeps_the_approval_and_the_queue_reachable(
    dashboard: Page,
) -> None:
    page = dashboard
    page.set_viewport_size({"width": 375, "height": 667})
    _start(page)
    emit(page, "queue.updated", _entries(*[f"m{n}" for n in range(5)]))
    draft = "\n".join(f"line {n}" for n in range(8))
    _composer(page).fill(draft)
    full_height = _composer(page).bounding_box()["height"]
    emit(
        page,
        "approval.request",
        {
            "approval_id": "a1",
            "tool": "exec",
            "params": {"command": "id"},
            "call": "exec(command='id')",
        },
    )
    tray = page.locator("#conversation-approval-host").bounding_box()
    queue = page.locator("#message-queue").bounding_box()
    composer = page.locator("#composer").bounding_box()
    assert tray["height"] >= 100
    assert tray["y"] + tray["height"] <= queue["y"] + 1
    assert queue["y"] + queue["height"] <= composer["y"] + 1
    # Entries scroll inside the space that is left.
    last = _action(page, "Remove", "m4")
    last.scroll_into_view_if_needed()
    last.click(trial=True)
    deny = page.get_by_role("button", name="Deny")
    button = deny.bounding_box()
    assert button["y"] + button["height"] <= tray["y"] + tray["height"]
    deny.click()
    response = last_request(page, "approval.response")
    assert (response["approval_id"], response["decision"]) == ("a1", "deny")
    expect(_composer(page)).to_have_value(draft)
    expect(page.locator("#message-queue-list li")).to_have_count(5)
    assert sent(page, "queue.action") == []
    emit(page, "approval.resolved", {"approval_id": "a1", "decision": "deny"})
    assert _composer(page).bounding_box()["height"] == full_height


@pytest.mark.parametrize("returned_by", ["rejection", "edit"])
def test_enter_keeps_a_returned_message_typed_over_with_a_command(
    dashboard: Page, returned_by: str
) -> None:
    page = dashboard
    commands = [{"name": "/clear", "summary": "Start over", "args": []}]
    emit(page, "session.ready", {"provider_ready": True, "commands": commands})
    _start(page)
    if returned_by == "edit":
        emit(page, "queue.updated", _entries("kept"))
        _action(page, "Edit", "kept").click()
    else:
        message_id = _send_unanswered(page, "kept")
    _composer(page).press_sequentially("/cl")
    expect(page.locator("#command-suggestions")).to_be_visible()
    if returned_by == "edit":
        emit(page, "queue.updated", _entries())
        emit(page, "queue.edited", {"entry_id": "id-kept", "message": "kept"})
    else:
        emit(
            page,
            "user.message.rejected",
            {"message_id": message_id, "detail": "The queue is full."},
        )
    expect(_composer(page)).to_have_value("kept\n/cl")
    expect(page.locator("#command-suggestions")).to_be_hidden()
    _composer(page).press("Enter")
    assert last_request(page, "user.message")["message"] == "kept\n/cl"


def test_a_disconnect_returns_only_the_unanswered_message(dashboard: Page) -> None:
    page = dashboard
    _start(page, "answered")
    _send_unanswered(page, "unanswered")
    page.evaluate("window.testSocket.close()")
    expect(_composer(page)).to_have_value("unanswered")


def test_an_action_on_a_sent_message_is_reported(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    emit(
        page,
        "queue.rejected",
        {"entry_id": "id-one", "detail": "That message was already sent."},
    )
    expect(page.locator("#message-stream")).to_contain_text(
        "That message was already sent."
    )


def test_focus_follows_the_entry_and_falls_back_to_the_composer(
    dashboard: Page,
) -> None:
    page = dashboard
    _start(page)
    emit(page, "queue.updated", _entries("one", "two", "three"))
    _action(page, "Edit", "three").focus()
    emit(page, "queue.updated", _entries("three", "one", "two"))
    expect(_action(page, "Edit", "three")).to_be_focused()
    emit(page, "queue.updated", _entries("one", "two"))
    expect(_composer(page)).to_be_focused()


def test_a_disconnect_says_what_was_not_sent(dashboard: Page) -> None:
    page = dashboard
    _start(page)
    emit(page, "queue.updated", _entries("one", "two"))
    page.evaluate("window.testSocket.close()")
    expect(page.locator("#message-queue")).to_be_hidden()
    expect(page.locator("#message-stream")).to_contain_text("2 not sent.")


@pytest.mark.parametrize("width", [320, 1440])
def test_long_and_hostile_entries_stay_inert_and_fit(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 800})
    _start(page)
    hostile = '<img src=x onerror="window.queueInjected=true">' + "long " * 50
    emit(page, "queue.updated", _entries(hostile, *[f"m{n}" for n in range(8)]))
    expect(page.locator(".message-queue-text").first).to_contain_text("<img src=x")
    assert page.evaluate("window.queueInjected === undefined")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.evaluate(
        "Array.from(document.querySelectorAll('#message-queue-list button'))"
        ".every(button => button.getBoundingClientRect().right <= window.innerWidth)"
    )
    expect(_composer(page)).to_be_in_viewport()
