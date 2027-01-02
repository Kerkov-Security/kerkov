"""Search and resume saved sessions using the actual dashboard and a fake socket."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from kerkov.core.conversation_engine import format_tool_result
from kerkov.providers.replay import ReplayToolCall
from kerkov.tools.base_tool import ToolResult
from kerkov.web.runtime.markdown_html import render_markdown
from kerkov.web.runtime.tool_calls import saved_call_row
from tests.web.inventory_panel_browser_test import emit, last_request, sent


@pytest.fixture
def dashboard(dashboard):
    dashboard.get_by_role("tab", name="Engagements", exact=True).click()
    return dashboard


def row(ident="saved-one", **fields):
    return {
        "id": ident,
        "summary": "Local API assessment",
        "mode": "Purple",
        "model": "saved-model",
        "approval_mode": "normal",
        "message_count": 12,
        "updated_at": "2026-10-05T12:00:00Z",
        "in_use": False,
        **fields,
    }


def listing(page, rows=None, **fields):
    req = last_request(page, "engagement.list")
    emit(
        page,
        "engagement.list",
        {
            "request_id": req["request_id"],
            "query": req["query"],
            "offset": req["offset"],
            "context_id": "context-old",
            "active_id": None,
            "next_offset": None,
            "engagements": [row()] if rows is None else rows,
            **fields,
        },
    )


def select(page):
    listing(page)
    page.locator(".engagement-item").click()


def resumed(page, **fields):
    req = last_request(page, "engagement.resume")
    emit(
        page,
        "engagement.resumed",
        {
            "request_id": req["request_id"],
            "context_id": "context-new",
            "engagement_id": "saved-one",
            "mode": "purple",
            "mode_name": "Purple",
            "approval_mode": "strict",
            "saved_model": "old-model",
            "before": None,
            "messages": [
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old answer"},
            ],
            **fields,
        },
    )


def test_resume_replaces_transcript_restores_mode_and_keeps_provider(dashboard):
    page = dashboard
    emit(page, "assistant.message", {"message": "current conversation"})
    page.locator("#provider-state").evaluate("el => el.textContent = 'current-model'")
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    expect(page.locator("#message-input")).to_be_disabled()
    resumed(
        page,
        mode="blue",
        mode_name="Blue",
        token_usage={"context_tokens": 167, "session_tokens": 5012, "complete": True},
    )
    expect(page.locator("#token-state")).to_have_text("167")
    expect(page.locator("#session-total-state")).to_have_text("5,012")
    expect(page.locator("#cache-state")).to_have_text("—")
    expect(page.locator("#message-stream")).not_to_contain_text("current conversation")
    expect(page.locator("#message-stream")).to_contain_text("old answer")
    expect(page.locator("#message-input")).to_be_enabled()
    expect(page.locator("#approval-state")).to_have_text("strict")
    expect(page.locator("#workspace-title")).to_have_text("Blue Workspace")
    expect(page.locator("html")).to_have_attribute("data-workspace-mode", "blue")
    expect(page.locator("#mode-name")).to_have_text("Blue")
    expect(page.locator("#mode-select")).to_have_value("blue")
    expect(page.locator("#provider-state")).to_have_text("current-model")


def test_resume_reveals_conversation_in_scrolled_sidebar(dashboard: Page) -> None:
    page = dashboard
    page.set_viewport_size({"width": 1000, "height": 588})
    page.locator("#engagement-tab").press("End")
    page.keyboard.press("ArrowUp")
    conversation = page.locator("#conversation-tab")
    expect(conversation).not_to_be_in_viewport()
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(page)
    expect(conversation).to_be_in_viewport(ratio=0.99)
    expect(page.locator("#message-input")).to_be_focused()


def test_search_discards_stale_results_and_empty_search_state(dashboard):
    page = dashboard
    old = last_request(page, "engagement.list")
    page.get_by_role("searchbox", name="Search saved engagements").fill("missing")
    page.wait_for_function(
        "window.testSocket.sent.some(x => x.type === 'engagement.list' && x.query === 'missing')"
    )
    listing(page, [])
    emit(
        page,
        "engagement.list",
        {
            "request_id": old["request_id"],
            "query": "",
            "offset": 0,
            "context_id": "old",
            "engagements": [row()],
            "next_offset": None,
        },
    )
    expect(page.locator("#engagement-list")).to_be_empty()
    expect(page.locator("#engagement-status")).to_have_text("No matching engagements.")


def test_search_clears_previous_query_pagination_before_results_arrive(dashboard):
    page = dashboard
    listing(page, next_offset=20)
    expect(page.locator("#engagement-more")).to_be_visible()

    page.get_by_role("searchbox", name="Search saved engagements").fill("new target")
    expect(page.locator("#engagement-more")).to_be_hidden()
    expect(page.locator("#engagement-list")).to_be_empty()
    page.wait_for_function(
        "window.testSocket.sent.some(x => x.type === 'engagement.list' && x.query === 'new target')"
    )
    assert last_request(page, "engagement.list")["offset"] == 0
    listing(page, [row("matching-session")], next_offset=20)
    expect(page.locator("#engagement-more")).to_be_visible()
    page.locator("#engagement-more").click()
    assert last_request(page, "engagement.list")["offset"] == 20


def _reject(page: Page, operation: str, detail: str) -> None:
    request = last_request(page, f"engagement.{operation}")
    emit(
        page,
        "engagement.error",
        {
            "operation": operation,
            "request_id": request["request_id"],
            "detail": detail,
        },
    )


@pytest.mark.parametrize("search_sent", [False, True])
def test_failed_new_restores_interrupted_search(
    dashboard: Page, search_sent: bool
) -> None:
    page = dashboard
    listing(page)
    page.clock.install()
    page.clock.pause_at(page.evaluate("new Date(Date.now() + 1500).toISOString()"))
    search = page.locator("#engagement-search")
    search.fill("notes")
    if search_sent:
        page.clock.fast_forward(250)
        assert last_request(page, "engagement.list")["query"] == "notes"
    page.locator("#engagement-new").press("Enter")
    page.clock.fast_forward(250)
    if search_sent:
        listing(page, [row("stale")])
    expect(page.locator("#engagement-list")).to_be_empty()
    before = len(sent(page, "engagement.list"))
    reason = "Wait for the current message to finish."
    _reject(page, "new", reason)
    page.clock.fast_forward(250)
    assert len(sent(page, "engagement.list")) == before + 1
    request = last_request(page, "engagement.list")
    assert (request["query"], request["offset"]) == ("notes", 0)
    listing(page, [row("matching", summary="Meeting notes")])
    expect(search).to_have_value("notes")
    expect(page.locator(".engagement-item")).to_have_attribute(
        "data-engagement-id", "matching"
    )
    expect(page.locator("#engagement-status")).to_contain_text(reason)
    assert len(sent(page, "engagement.new")) == 1


def test_failed_resume_recovers_load_more_without_losing_selection(
    dashboard: Page,
) -> None:
    page = dashboard
    listing(page, [row("first")], next_offset=1)
    page.locator(".engagement-item").click()
    page.locator("#engagement-more").click()
    stale = last_request(page, "engagement.list")
    page.locator("#engagement-resume").click()
    _reject(page, "resume", "Saved file is missing.")
    request = last_request(page, "engagement.list")
    assert request["request_id"] != stale["request_id"]
    assert request["offset"] == 1
    listing(page, [row("second")], previous_id="first")
    listing(page, [row("old")], previous_id="first", request_id=stale["request_id"])
    expect(page.locator('[data-engagement-id="first"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator(".engagement-item").last).to_have_attribute(
        "data-engagement-id", "second"
    )
    expect(page.locator("#engagement-status")).to_contain_text("Saved file is missing.")
    assert len(sent(page, "engagement.resume")) == 1


def test_failed_search_retry_shows_both_errors_without_repeating(
    dashboard: Page,
) -> None:
    page = dashboard
    listing(page)
    page.locator("#engagement-refresh").click()
    page.locator("#engagement-new").click()
    _reject(page, "new", "Session busy.")
    _reject(page, "list", "Refresh failed.")
    expect(page.locator("#engagement-status")).to_have_text(
        "Session busy. Refresh failed."
    )
    assert len(sent(page, "engagement.list")) == 3
    page.locator("#engagement-refresh").click()
    listing(page)
    expect(page.locator("#engagement-status")).to_have_text("1 saved engagement")


def test_load_more_reloads_changed_pages_without_duplicate_sessions(dashboard):
    page = dashboard
    rows = [row(f"chat-{i}") for i in range(22, 0, -1)]
    listing(page, rows[:20], next_offset=20)
    page.locator("#engagement-more").click()
    # The oldest conversation moved to the front while the first page was visible.
    rows.insert(0, rows.pop())
    listing(page, rows[20:], previous_id=rows[19]["id"])
    assert last_request(page, "engagement.list")["offset"] == 0
    listing(page, rows[:20], next_offset=20)
    assert last_request(page, "engagement.list")["offset"] == 20
    listing(page, rows[20:], previous_id=rows[19]["id"])
    items = page.locator(".engagement-item")
    assert items.evaluate_all("items => items.map(i => i.dataset.engagementId)") == [
        r["id"] for r in rows
    ]
    items.nth(20).click()
    expect(
        page.get_by_role("button", name="Resume engagement", exact=True)
    ).to_have_count(1)
    expect(page.locator("#engagement-more")).to_be_hidden()


def test_reloading_pages_keeps_a_selection_on_a_later_page(dashboard):
    page = dashboard
    more = page.locator("#engagement-more")
    listing(page, [row("a"), row("b")], next_offset=2)
    more.click()
    listing(page, [row("c"), row("d")], previous_id="b", next_offset=4)
    selected = page.locator('[data-engagement-id="c"]')
    selected.click()
    more.click()
    listing(page, [row("d")], previous_id="c")
    listing(page, [row("e"), row("a")], next_offset=2)
    listing(page, [row("b"), row("c")], previous_id="a", next_offset=4)
    listing(page, [row("d")], previous_id="c")
    expect(selected).to_have_attribute("aria-pressed", "true")
    page.locator("#engagement-resume").click()
    assert last_request(page, "engagement.resume")["engagement_id"] == "c"


def test_load_more_keeps_keyboard_focus_and_ignores_repeated_enter(dashboard):
    page = dashboard
    listing(page, [row("a")], next_offset=1)
    more = page.locator("#engagement-more")
    more.focus()
    page.keyboard.press("Enter")
    expect(more).to_be_focused()
    expect(more).to_have_css("cursor", "not-allowed")
    expect(more).to_have_css("opacity", "0.55")
    page.keyboard.press("Enter")
    assert [req["offset"] for req in sent(page, "engagement.list")].count(1) == 1
    listing(page, [row("b")], previous_id="a", next_offset=2)
    expect(more).to_be_focused()
    expect(more).to_have_css("cursor", "pointer")
    expect(more).to_have_css("opacity", "1")
    page.keyboard.press("Enter")
    listing(page, [row("c")], previous_id="b")
    expect(page.locator('[data-engagement-id="c"]')).to_be_focused()


@pytest.mark.parametrize("focus_resume", [False, True])
def test_background_refresh_preserves_scroll_away_from_the_focused_row(
    dashboard: Page, focus_resume: bool
) -> None:
    page = dashboard
    rows = [row(f"chat-{index}") for index in range(20)]
    listing(page, rows)
    first = page.locator(".engagement-item").first
    first.press("Enter")
    target = page.locator("#engagement-resume") if focus_resume else first
    target.focus()
    results = page.locator("#engagement-view")
    results.evaluate("list => list.scrollTop = list.scrollHeight")
    position = results.evaluate("list => list.scrollTop")
    assert position > 0
    emit(page, "user.message.complete", {"message_id": "done"})
    listing(page, rows)
    expect(target).to_be_focused()
    assert results.evaluate("list => list.scrollTop") == position


@pytest.mark.parametrize("focus_resume", [False, True])
def test_background_refresh_keeps_focus_when_a_later_page_disappears(
    dashboard: Page, focus_resume: bool
) -> None:
    page = dashboard
    listing(page, [row("first")], next_offset=1)
    more = page.locator("#engagement-more")
    more.press("Enter")
    listing(page, [row("second")], previous_id="first")
    page.locator(".engagement-item").last.press("Enter")
    if focus_resume:
        page.locator("#engagement-resume").focus()
    emit(page, "user.message.complete", {"message_id": "done"})
    listing(page, [row("first")], next_offset=1)
    expect(more).to_be_focused()
    page.keyboard.press("Enter")
    assert last_request(page, "engagement.list")["offset"] == 1
    assert not sent(page, "engagement.resume")


def test_background_refresh_moves_focus_to_the_row_when_resume_becomes_unavailable(
    dashboard: Page,
) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").focus()
    emit(page, "user.message.complete", {"message_id": "done"})
    listing(page, [row(in_use=True)])
    expect(page.locator("#engagement-resume")).to_be_disabled()
    expect(page.locator(".engagement-item")).to_be_focused()


@pytest.mark.parametrize("empty", [False, True])
def test_background_refresh_has_a_fallback_only_for_focus_in_the_list(
    dashboard: Page, empty: bool
) -> None:
    page = dashboard
    select(page)
    emit(page, "user.message.complete", {"message_id": "done"})
    listing(page, [] if empty else [row("other")])
    target = "#engagement-refresh" if empty else ".engagement-item"
    expect(page.locator(target)).to_be_focused()
    page.locator("#engagement-search").focus()
    emit(page, "user.message.complete", {"message_id": "another"})
    listing(page)
    expect(page.locator("#engagement-search")).to_be_focused()


def test_repeated_page_changes_stop_at_the_first_page(dashboard):
    page = dashboard
    more = page.locator("#engagement-more")
    listing(page, [row("first")], next_offset=1)
    more.click()
    expect(more).to_be_disabled()
    listing(page, [row("third")], previous_id="second")
    listing(page, [row("second")], next_offset=1)
    listing(page, [row("fourth")], previous_id="third")
    listing(page, [row("third")], next_offset=1)
    assert [req["offset"] for req in sent(page, "engagement.list")][-5:] == [
        0,
        1,
        0,
        1,
        0,
    ]
    expect(more).to_be_enabled()
    expect(page.locator(".engagement-item")).to_have_count(1)
    expect(page.locator(".engagement-item")).to_have_attribute(
        "data-engagement-id", "third"
    )


def test_draft_and_failed_resume_preserve_conversation(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("tab", name="Conversation").click()
    page.locator("#message-input").fill("unsent draft")
    page.get_by_role("tab", name="Engagements", exact=True).click()
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    assert not sent(page, "engagement.resume")
    expect(page.locator("#message-input")).to_have_value("unsent draft")
    expect(page.locator("#engagement-status")).to_contain_text("draft")
    page.get_by_role("tab", name="Conversation").click()
    page.locator("#message-input").fill("")
    page.get_by_role("tab", name="Engagements", exact=True).click()
    emit(page, "assistant.message", {"message": "Keep me"})
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    req = last_request(page, "engagement.resume")
    emit(
        page,
        "engagement.error",
        {
            "request_id": req["request_id"],
            "operation": "resume",
            "detail": "Saved file is missing.",
        },
    )
    expect(page.locator("#message-stream")).to_contain_text("Keep me")
    expect(page.locator("#message-input")).to_be_enabled()
    expect(page.locator("#engagement-status")).to_have_text("Saved file is missing.")


@pytest.mark.parametrize("operation", ["new", "resume"])
def test_failed_switch_keeps_keyboard_retry_available(
    dashboard: Page, operation: str
) -> None:
    page = dashboard
    select(page)
    button = page.locator(f"#engagement-{operation}")
    event = f"engagement.{operation}"

    def fail_switch() -> None:
        emit(
            page,
            "engagement.error",
            {
                "request_id": last_request(page, event)["request_id"],
                "operation": operation,
                "detail": "Could not open this conversation.",
            },
        )

    button.focus()
    page.keyboard.press("Enter")
    expect(button).to_be_disabled()
    expect(button).to_be_focused()
    page.keyboard.press("Enter")
    assert len(sent(page, event)) == 1
    fail_switch()
    expect(button).to_be_enabled()
    expect(button).to_be_focused()
    page.keyboard.press("Enter")
    assert len(sent(page, event)) == 2

    row_button = page.locator(".engagement-item")
    row_button.focus()
    fail_switch()
    expect(row_button).to_be_focused()


def _earlier_page(page: Page, before: int | None) -> None:
    emit(
        page,
        "engagement.history",
        {
            "request_id": last_request(page, "engagement.history")["request_id"],
            "context_id": "context-new",
            "before": before,
            "messages": [{"role": "user", "content": "An earlier question"}],
        },
    )


@pytest.mark.parametrize("width", [390, 1400])
def test_history_arriving_in_another_view_keeps_the_reading_position(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 800})
    select(page)
    page.locator("#engagement-resume").click()
    messages = [{"role": "user", "content": f"Saved {i}"} for i in range(20)]
    resumed(page, before=4, messages=messages)
    page.locator("#message-stream").evaluate("""s => new Promise(resolve => {
      if (!s.scrollTop) return resolve();
      s.addEventListener("scroll", resolve, { once: true });
      s.scrollTop = 0;
    })""")
    page.locator(".history-earlier").click()
    first = page.get_by_text("Saved 0", exact=True)
    expect(first).to_be_in_viewport()
    position = first.evaluate("row => row.getBoundingClientRect().top")
    page.locator("#engagement-tab").click()
    _earlier_page(page, before=2)
    page.locator("#conversation-tab").click()
    expect(page.locator("#conversation-tab")).to_be_focused()
    expect(page.get_by_text("An earlier question", exact=True)).to_have_count(1)
    assert first.evaluate("row => row.getBoundingClientRect().top") == pytest.approx(
        position, abs=1
    )
    page.locator(".history-earlier").click()
    assert last_request(page, "engagement.history")["before"] == 2


def test_clearing_discards_hidden_history(dashboard: Page) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=4)
    page.locator(".history-earlier").click()
    page.locator("#engagement-tab").click()
    _earlier_page(page, before=2)
    emit(page, "session.cleared", {})
    page.locator("#conversation-tab").click()
    expect(page.locator("#message-stream")).to_contain_text("Conversation cleared")
    expect(page.locator("#message-stream")).not_to_contain_text("An earlier question")
    expect(page.locator(".history-earlier")).to_have_count(0)


def test_hidden_history_is_discarded_when_resuming_another_conversation(
    dashboard: Page,
) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=4)
    page.locator(".history-earlier").click()
    page.locator("#engagement-tab").click()
    _earlier_page(page, before=2)
    listing(page, [row("second")], context_id="context-new")
    page.locator(".engagement-item").click()
    page.locator("#engagement-resume").click()
    resumed(
        page,
        context_id="second-context",
        engagement_id="second",
        messages=[{"role": "user", "content": "Second conversation"}],
    )
    expect(page.locator("#message-stream")).to_contain_text("Second conversation")
    expect(page.locator("#message-stream")).not_to_contain_text("An earlier question")
    expect(page.locator(".history-earlier")).to_have_count(0)


def test_earlier_messages_keep_keyboard_focus_through_retry_and_last_page(
    dashboard: Page,
) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=4)
    expect(page.locator("#message-input")).to_be_focused()
    earlier = page.locator(".history-earlier")
    earlier.focus()
    page.keyboard.press("Enter")
    expect(earlier).to_be_focused()
    expect(earlier).to_have_attribute("aria-disabled", "true")
    page.keyboard.press("Enter")
    assert len(sent(page, "engagement.history")) == 1
    emit(
        page,
        "engagement.error",
        {
            "operation": "history",
            "request_id": last_request(page, "engagement.history")["request_id"],
            "detail": "Retry",
        },
    )
    expect(earlier).to_be_focused()
    page.keyboard.press("Enter")
    _earlier_page(page, before=2)
    expect(earlier).to_be_focused()
    page.keyboard.press("Enter")
    _earlier_page(page, before=None)
    expect(page.locator("#message-stream")).to_be_focused()
    assert [req["before"] for req in sent(page, "engagement.history")] == [4, 4, 2]


def test_earlier_messages_reflect_busy_and_disconnected_states(dashboard: Page) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=4)
    earlier = page.locator(".history-earlier")
    field = page.locator("#message-input")
    field.fill("A follow-up question")
    field.press("Enter")
    message_id = last_request(page, "user.message")["message_id"]
    expect(earlier).to_be_disabled()
    earlier.focus()
    page.keyboard.press("Enter")
    assert sent(page, "engagement.history") == []
    emit(page, "user.message.complete", {"message_id": message_id})
    expect(earlier).to_be_enabled()
    earlier.click()
    assert len(sent(page, "engagement.history")) == 1
    page.evaluate("window.testSocket.close()")
    expect(earlier).to_be_disabled()


def test_earlier_messages_do_not_unlock_while_another_page_is_loading(
    dashboard: Page,
) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=4)
    earlier = page.locator(".history-earlier")
    earlier.click()
    field = page.locator("#message-input")
    field.fill("A follow-up question")
    field.press("Enter")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.complete", {"message_id": message_id})
    expect(earlier).to_be_disabled()
    _earlier_page(page, before=2)
    expect(earlier).to_be_enabled()


def test_earlier_messages_do_not_move_focus_from_a_new_draft(dashboard: Page) -> None:
    page = dashboard
    select(page)
    page.locator("#engagement-resume").click()
    resumed(page, before=2)
    page.locator(".history-earlier").click()
    field = page.locator("#message-input")
    field.fill("Follow-up")
    _earlier_page(page, before=None)
    expect(field).to_be_focused()
    expect(field).to_have_value("Follow-up")


def test_history_prepends_and_untrusted_content_is_inert(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(page, before=2)
    page.get_by_role("button", name="Load earlier messages").click()
    req = last_request(page, "engagement.history")
    emit(
        page,
        "engagement.history",
        {
            "request_id": req["request_id"],
            "context_id": "context-new",
            "before": None,
            "messages": [
                {
                    "role": "assistant",
                    "content": '<img src=x onerror="window.hacked=1">Earlier',
                }
            ],
        },
    )
    assert (
        page.locator("#message-stream .message p")
        .first.text_content()
        .endswith("Earlier")
    )
    assert page.locator("#message-stream img").count() == 0
    assert page.evaluate("window.hacked") is None
    expect(page.get_by_role("button", name="Load earlier messages")).to_have_count(0)


def test_new_session_and_disconnect(dashboard):
    page = dashboard
    listing(page)
    page.locator("#engagement-refresh").click()
    old = last_request(page, "engagement.list")
    page.get_by_role("button", name="+ New engagement", exact=True).click()
    req = last_request(page, "engagement.new")
    emit(
        page,
        "engagement.started",
        {
            "request_id": "stale-request",
            "context_id": "stale-context",
            "engagement_id": None,
        },
    )
    expect(page.locator("#engagement-view")).to_be_visible()
    expect(page.locator("#message-input")).to_be_hidden()
    emit(page, "session.cleared", {})
    emit(
        page,
        "engagement.started",
        {
            "request_id": req["request_id"],
            "context_id": "new-context",
            "engagement_id": None,
        },
    )
    expect(page.locator(".command-reply-title")).to_have_text("Conversation cleared")
    expect(page.locator("#message-input")).to_be_enabled()
    expect(page.get_by_role("tab", name="Conversation")).to_have_attribute(
        "aria-selected", "true"
    )
    expect(page.locator("#engagement-view")).to_be_hidden()
    expect(page.locator("#message-input")).to_be_visible()
    expect(page.locator("#message-input")).to_be_focused()
    page.get_by_role("tab", name="Engagements", exact=True).click()
    assert last_request(page, "engagement.list")["context_id"] == "new-context"
    assert len(sent(page, "engagement.list")) == 3
    listing(page, context_id="new-context")
    listing(page, [], request_id=old["request_id"])
    page.evaluate("window.testSocket.close()")
    expect(page.locator("#engagement-new")).to_be_disabled()
    expect(page.locator("#engagement-list")).to_contain_text("Local API assessment")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_engagement_tab_keyboard_and_mobile_layout(dashboard, theme):
    page = dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    page.get_by_role("tab", name="Network map").click()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Compliance", exact=True)).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="CTF", exact=True)).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Proving Ground", exact=True)).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Scripts", exact=True)).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Browser", exact=True)).to_be_focused()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_role("tab", name="Engagements", exact=True)).to_be_focused()
    expect(page.locator("#engagement-view")).to_be_visible()
    expect(page.locator("#conversation-view")).to_be_hidden()
    expect(page.locator("#network-view")).to_be_hidden()
    page.keyboard.press("Home")
    expect(page.get_by_role("tab", name="Conversation")).to_be_focused()
    expect(page.locator("#conversation-view")).to_be_visible()
    page.keyboard.press("End")
    expect(page.get_by_role("tab", name="Settings", exact=True)).to_be_focused()
    page.keyboard.press("ArrowUp")
    expect(page.get_by_role("tab", name="Engagements", exact=True)).to_be_focused()
    listing(page, [row(summary="A" * 800)])
    page.locator(".engagement-item").focus()
    page.keyboard.press("Enter")
    expect(page.locator("#engagement-selection")).to_be_visible()
    page.keyboard.press("Tab")
    expect(page.locator("#engagement-resume")).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_resumed_history_renders_markdown_with_plain_notes(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(
        page,
        messages=[
            {"role": "user", "content": "**scan** it"},
            {
                "role": "assistant",
                "content": "## Findings",
                "html": render_markdown("## Findings"),
                "truncated": True,
                "partial": True,
            },
        ],
    )
    answer = page.locator(".message.assistant")
    expect(answer).to_have_accessible_name("Kerkov")
    expect(answer.locator(".message-label")).to_have_count(0)
    expect(answer.locator(".markdown h2")).to_have_text("Findings")
    expect(answer.locator(".message-note")).to_have_text(
        "[Preview clipped. The full message remains in the saved engagement.]\n"
        "[Incomplete response]"
    )
    expect(page.locator(".message.user .message-label")).to_have_text("You")
    expect(page.locator(".message.user .message-body")).to_have_text("**scan** it")


def test_engagement_row_title_pluralizes_message_count(dashboard):
    page = dashboard
    listing(page, [row(message_count=1), row("saved-two", message_count=2)])
    items = page.locator(".engagement-item")
    expect(items.nth(0)).to_have_attribute("title", "saved-one · 1 message")
    expect(items.nth(1)).to_have_attribute("title", "saved-two · 2 messages")


def test_start_hint_hides_once_conversation_has_messages(dashboard):
    page = dashboard
    hint = page.locator("#composer-start-hint")
    page.get_by_role("tab", name="Conversation").click()
    expect(hint).to_be_visible()
    expect(hint).to_have_text("Give your target and scope to get started.")
    page.get_by_role("tab", name="Engagements", exact=True).click()
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(page)
    expect(hint).to_be_hidden()
    expect(page.locator("#composer-hint")).to_contain_text("Shift + Enter")
    emit(page, "session.cleared", {})
    expect(hint).to_be_visible()


def test_start_hint_stays_hidden_when_resumed_page_has_no_user_message(dashboard):
    page = dashboard
    hint = page.locator("#composer-start-hint")
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    # The newest page of a long tool sequence: the user's turn is further back.
    resumed(page, before=40, messages=[{"role": "tool", "content": "port 22 open"}])
    expect(page.locator(".message.user")).to_have_count(0)
    expect(hint).to_be_hidden()
    emit(page, "session.cleared", {})
    expect(hint).to_be_visible()


def test_start_hint_shows_after_resuming_an_empty_history(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(page, messages=[])
    expect(page.locator("#composer-start-hint")).to_be_visible()


def saved_call(content, call=None, **fields):
    return {
        "role": "tool",
        "content": content,
        "truncated": False,
        **saved_call_row(content, call),
        **fields,
    }


def exec_call(command, **metadata):
    result = ToolResult(success=True, output=f"ran {command}", metadata=metadata)
    return saved_call(
        format_tool_result("exec", result),
        ReplayToolCall("c1", "exec", {"command": command}),
    )


def test_resumed_tool_results_render_as_collapsed_text_activity(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    hostile = '<img src=x onerror="window.hacked=1">uid=0'
    resumed(
        page,
        messages=[
            {"role": "user", "content": "who am I?"},
            {**exec_call(hostile, exit_code=1), "truncated": True},
            exec_call("whoami"),
            saved_call(
                format_tool_result(
                    "http", ToolResult(success=False, output="", error="refused")
                ),
                ReplayToolCall("c2", "http", {"url": "http://10.0.0.5"}),
            ),
            saved_call("Skipped due to prior tool denial."),
            {"role": "assistant", "content": "You are root."},
            saved_call(
                "Tool 'ansible' has no recorded result.",
                ReplayToolCall("c3", "ansible", {}),
                status="unknown",
            ),
        ],
    )
    stream = page.locator("#message-stream")
    expect(stream.locator(".message")).to_have_count(2)
    finished = stream.locator(":scope > .activity-group.saved-activity")
    expect(finished.locator(":scope > summary")).to_have_text(
        "Ran 2 commands · 1 nonzero exit"
    )
    assert finished.evaluate("group => group.open") is False
    expect(finished.locator(".activity-title")).to_have_text(
        [f"exec {hostile} · exit 1", "exec whoami"]
    )
    expect(finished.locator(".activity-detail").first).to_contain_text(
        '"command": "<img src=x'
    )
    expect(finished.locator(".activity-detail").nth(1)).to_contain_text(
        f"Output:\nran {hostile}\n"
        "[Preview clipped. The full result remains in the saved engagement.]"
    )
    assert page.locator("#message-stream img").count() == 0
    assert page.evaluate("window.hacked") is None

    visible = stream.locator(":scope > .tool-call")
    expect(visible.locator(".activity-title")).to_have_text(
        [
            "http GET http://10.0.0.5 · failed",
            "tool · skipped",
            "ansible · result unknown",
        ]
    )
    expect(visible.first.locator(".tool-error")).to_have_text("refused")

    for index in range(201):
        name = f"live-{index}"
        emit(page, "tool.start", {"name": name, "params": {}})
        emit(page, "tool.result", {"name": name, "success": True})
    expect(stream.locator(".tool-call.saved-activity")).to_have_count(5)
    expect(stream.locator(".tool-call:not(.saved-activity)")).to_have_count(200)


def test_a_group_cut_by_a_page_of_history_is_joined_again(dashboard):
    page = dashboard
    select(page)
    page.get_by_role("button", name="Resume engagement", exact=True).click()
    resumed(page, before=9, messages=[exec_call("three"), exec_call("four")])
    groups = page.locator("#message-stream > .activity-group.saved-activity")
    expect(groups.locator(":scope > summary")).to_have_text("Ran 2 commands")
    page.get_by_role("button", name="Load earlier messages").click()
    request = last_request(page, "engagement.history")
    emit(
        page,
        "engagement.history",
        {
            "request_id": request["request_id"],
            "context_id": "context-new",
            "messages": [
                {"role": "assistant", "content": "Checking."},
                exec_call("one"),
                exec_call("two"),
            ],
            "before": None,
        },
    )
    expect(groups.locator(":scope > summary")).to_have_text("Ran 4 commands")
    expect(groups.locator(".activity-title")).to_have_text(
        ["exec one", "exec two", "exec three", "exec four"]
    )
