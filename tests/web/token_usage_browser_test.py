"""The session panel distinguishes context, cumulative usage, and cache reads."""

import os

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kerkov.web.project.settings")

django = pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect  # noqa: E402

django.setup()

from tests.web.browser_support import emit, start_conversation  # noqa: E402


def test_cached_tokens_show_count_and_share(dashboard: Page):
    page = dashboard
    expect(page.locator("#cache-state")).to_have_text("—")
    expect(page.locator(".status-list")).to_contain_text("Context")
    expect(page.locator(".status-list")).to_contain_text("Session total (main only)")

    emit(
        page,
        "token.usage",
        {
            "prompt_tokens": 10000,
            "completion_tokens": 200,
            "total_tokens": 10200,
            "context_tokens": 10200,
            "session_tokens": 14217,
            "complete": True,
            "cache_read_tokens": 9600,
            "cache_creation_tokens": 0,
            "cache_reported": True,
        },
    )

    expect(page.locator("#token-state")).to_have_text("10,200")
    expect(page.locator("#session-total-state")).to_have_text("14,217")
    expect(page.locator("#cache-state")).to_have_text("9,600 (96%)")

    emit(
        page,
        "token.usage",
        {"context_tokens": None, "session_tokens": 14300, "complete": False},
    )
    expect(page.locator("#token-state")).to_have_text("unknown")
    expect(page.locator("#session-total-state")).to_have_text("14,300 (partial)")
    expect(page.locator("#cache-state")).to_have_text("9,600 (96%)")

    emit(
        page,
        "token.usage",
        {
            "prompt_tokens": 0,
            "context_tokens": None,
            "session_tokens": 14307,
            "complete": False,
            "cache_reported": True,
            "cache_read_tokens": 4800,
        },
    )
    expect(page.locator("#cache-state")).to_have_text("4,800")

    emit(page, "token.usage", {"prompt_tokens": 200, "cache_reported": False})
    expect(page.locator("#cache-state")).to_have_text("Not reported")


def test_missing_usage_is_never_displayed_as_a_complete_count(dashboard: Page):
    page = dashboard
    emit(
        page,
        "token.usage",
        {"context_tokens": None, "session_tokens": 0, "complete": False},
    )
    expect(page.locator("#token-state")).to_have_text("unknown")
    expect(page.locator("#session-total-state")).to_have_text("unknown")
    expect(page.locator("#cache-state")).to_have_text("—")

    emit(
        page,
        "token.usage",
        {"context_tokens": 300, "session_tokens": 1200, "complete": False},
    )
    expect(page.locator("#token-state")).to_have_text("300")
    expect(page.locator("#session-total-state")).to_have_text("1,200 (partial)")


def test_provider_without_cache_reporting_says_so(dashboard: Page):
    page = dashboard

    emit(page, "token.usage", {"prompt_tokens": 500, "total_tokens": 543})

    expect(page.locator("#token-state")).to_have_text("543")
    expect(page.locator("#cache-state")).to_have_text("Not reported")


def test_clearing_the_session_resets_the_counts(dashboard: Page):
    page = dashboard
    emit(
        page,
        "token.usage",
        {
            "prompt_tokens": 100,
            "total_tokens": 100,
            "cache_reported": True,
            "context_tokens": 100,
            "session_tokens": 4200,
            "complete": True,
        },
    )

    emit(page, "session.cleared", {})

    expect(page.locator("#token-state")).to_have_text("0")
    expect(page.locator("#session-total-state")).to_have_text("0")
    expect(page.locator("#cache-state")).to_have_text("—")


def test_cache_miss_appears_in_the_activity_stream(dashboard: Page):
    page = dashboard
    start_conversation(page)

    emit(
        page,
        "token.cache_miss",
        {"dropped_tokens": 49000, "message": "Cache read dropped: 49000 fewer"},
    )

    expect(page.locator(".activity-item")).to_contain_text("Cache read dropped")


def test_cache_drop_during_a_compliance_run_appears_in_the_activity_stream(
    dashboard: Page,
):
    from tests.web.compliance_status_browser_test import _start_assessment

    page = dashboard
    message_id = _start_assessment(page)

    emit(
        page,
        "compliance.event",
        {
            "message_id": message_id,
            "event_type": "token.cache_miss",
            "payload": {
                "dropped_tokens": 49000,
                "message": "Cache read dropped: 49000 fewer",
            },
        },
    )

    expect(page.locator(".activity-item")).to_contain_text("Cache read dropped")
