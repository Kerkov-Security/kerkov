"""Exercise the operator controls against the local dashboard's fake socket."""

import pytest

django = pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.output import WebOutputSink
from tests.web.browser_support import emit, last_request, sent

django.setup()

TURN = "1" * 32


def _connected_turn(page: Page, streamed: bool = False) -> None:
    listing = last_request(page, "engagement.list")
    emit(
        page,
        "engagement.list",
        {
            "request_id": listing["request_id"],
            "query": "",
            "offset": 0,
            "context_id": "active",
            "active_id": "example",
            "next_offset": None,
            "engagements": [],
        },
    )
    final = {"final": True, "message": "The total is four.", "turn_id": TURN}
    if streamed:
        emit(page, "assistant.stream.start", {"stream_id": "stream"})
        emit(
            page, "assistant.stream.delta", {"stream_id": "stream", "text": "The total"}
        )
        expect(page.locator(".turn-feedback")).to_have_count(0)
        final["stream_id"] = "stream"
    emit(page, "assistant.message", final)
    expect(page.locator(".turn-feedback")).to_have_count(1)


def _reply(page: Page, action: str, **fields) -> dict:
    request = last_request(page, "engagement.training")
    assert request["context_id"] == "active" and request["action"] == action
    emit(
        page,
        "engagement.training",
        {
            "request_id": request["request_id"],
            "context_id": "active",
            "previews": [],
            "page": 1,
            "pages": 1,
            "approved_count": 0,
            "message": "Saved locally.",
            **fields,
        },
    )
    return request


@pytest.mark.parametrize("stream", [False, True])
def test_partial_reply_shows_the_output_limit_once_without_feedback(dashboard, stream):
    bus = WebEventBus()
    sink = WebOutputSink(bus, stream=stream)
    sink.feedback_turn_id = TURN
    sink.start_turn()
    if stream:
        sink.begin_assistant_stream()
        sink.assistant_delta("Preview")
        sink.end_assistant_stream()
    sink.partial_response("January and")
    sink.end_turn()
    for event in bus.drain_nowait():
        emit(dashboard, event["type"], event["payload"])
    card = dashboard.locator(".message.assistant")
    expect(card).to_have_count(1)
    expect(card).to_contain_text("January and")
    expect(card).not_to_contain_text("Preview")
    expect(card.locator(".message-note")).to_contain_text("output token limit")
    expect(card.locator(".turn-feedback")).to_have_count(0)


def test_ratings_reference_only_a_final_reply(dashboard):
    page = dashboard
    _connected_turn(page, streamed=True)
    for label, action in [
        ("Mark answer helpful", "good"),
        ("Mark answer incorrect", "bad"),
        ("Clear feedback for this answer", "skip"),
    ]:
        button = page.get_by_role("button", name=label)
        if action in {"good", "bad"}:
            icon = button.locator('svg[aria-hidden="true"]')
            expect(icon.locator('use[href="#icon-thumb"]')).to_be_visible()
            rotated = icon.evaluate(
                "node => getComputedStyle(node).transform !== 'none'"
            )
            assert rotated == (action == "bad")
        button.click()
        expect(button).to_be_disabled()
        req = _reply(page, action)
        assert req["turn_id"] == TURN and req["value"] == ""
        expect(button).to_be_enabled()
    assert not sent(page, "user.message")
    emit(
        page,
        "assistant.message",
        {"final": False, "turn_id": TURN, "message": "intermediate"},
    )
    emit(page, "assistant.message", {"final": True, "message": "no persisted ID"})
    expect(page.locator(".turn-feedback")).to_have_count(1)


@pytest.mark.parametrize("width", [390, 1280])
def test_correction_preview_approval_and_export_are_local(dashboard, width):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 820})
    _connected_turn(page)
    page.get_by_role("button", name="Write correction").click()
    dialog = page.get_by_role("dialog", name="Correct this answer")
    answer = "Five <b>boxes</b>"
    dialog.get_by_label("Corrected answer").fill(answer)
    dialog.get_by_role("button", name="Save for review").click()
    assert _reply(page, "correct")["value"] == answer
    row = {
        "prompt": "We have three boxes and add two. How many are there?",
        "corrected": True,
        "answer": answer,
        "approved": False,
        "code": "abcdef012345",
    }
    review = page.get_by_role("dialog", name="Local training examples")
    expect(review).to_be_visible()
    _reply(page, "review", previews=[row])
    expect(review.get_by_text(answer)).to_be_visible()
    expect(review.locator("b")).to_have_count(0)
    expect(review.get_by_role("button", name="Export approved JSONL")).to_be_disabled()
    assert review.evaluate("el => el.scrollWidth <= el.clientWidth")
    review.get_by_role("button", name="Approve for export").click()
    assert _reply(page, "approve")["value"] == row["code"]
    page.wait_for_function(
        "() => window.sentEvents.filter(e => e.action === 'review').length === 2"
    )
    _reply(page, "review", previews=[{**row, "approved": True}], approved_count=1)
    expect(review.get_by_role("button", name="Revoke approval")).to_be_visible()
    review.get_by_role("button", name="Export approved JSONL").click()
    _reply(page, "export", message="Wrote one example on this computer.")
    expect(review.get_by_role("status")).to_contain_text("Wrote one example")
    page.keyboard.press("Escape")
    expect(review).not_to_be_visible()
    expect(page.locator("#training-answer")).to_have_value("")
    assert not sent(page, "user.message")
    expect(page.locator("#message-stream")).not_to_contain_text(answer)


@pytest.mark.parametrize("action", ["revoke", "correct"])
def test_export_removal_notice_survives_automatic_review(dashboard, action):
    page = dashboard
    _connected_turn(page)
    dialog = page.locator("#training-dialog")
    status = dialog.get_by_role("status")
    kept = {
        "prompt": "How many days in a week?",
        "answer": "Seven.",
        "approved": True,
        "code": "abcd1234abcd",
    }
    if action == "revoke":
        page.get_by_role("button", name="Review training examples").click()
        other = {
            **kept,
            "prompt": "Two plus two?",
            "answer": "Four.",
            "code": "1234abcd1234",
        }
        _reply(page, "review", previews=[other, kept], approved_count=2)
        dialog.get_by_role("button", name="Revoke approval").first.click()
    else:
        page.get_by_role("button", name="Write correction").click()
        dialog.get_by_label("Corrected answer").fill("Four boxes.")
        dialog.get_by_role("button", name="Save for review").click()

    notice = "The old export was removed. Export remaining approvals again."
    _reply(page, action, message=notice)
    assert notice in status.inner_text()
    _reply(
        page,
        "review",
        message="Check both messages.",
        previews=[kept],
        approved_count=1,
    )
    expect(status).to_contain_text(notice)
    expect(status).to_contain_text("Check both messages.")
    dialog.get_by_role("button", name="Export approved JSONL").click()
    _reply(page, "export", message="Wrote one example.")
    expect(status).to_have_text("Wrote one example.")


def test_switching_context_dismisses_unsubmitted_correction(dashboard):
    page = dashboard
    _connected_turn(page)
    page.get_by_role("button", name="Write correction").click()
    page.get_by_label("Corrected answer").fill("Unsaved draft")
    emit(page, "session.cleared", {})
    expect(page.locator("#training-dialog")).not_to_be_visible()
    expect(page.locator("#training-answer")).to_have_value("")
    assert not sent(page, "engagement.training")
    assert not sent(page, "user.message")
