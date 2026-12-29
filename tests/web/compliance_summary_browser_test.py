"""Blue compliance summaries for saved assessments."""

from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Locator, Page, expect  # noqa: E402

from tests.web.browser_support import emit, last_request, sent  # noqa: E402
from tests.web.host_compliance_browser_test import (  # noqa: E402
    connect,
    open_compliance,
)

CONTEXT = "context-1"
RUN_ID = "a" * 32


def _report() -> dict[str, Any]:
    counts = {"passed": 3, "failed": 1, "error": 0, "skipped": 2}
    return {
        "id": RUN_ID,
        "status": "attention",
        "stage": "finished",
        "label": "Account protection",
        "created_at": "2026-11-01T20:00:00Z",
        "updated_at": "2026-11-01T20:01:00Z",
        "request": {
            "action": "assess",
            "resource_id": 1,
            "scan": {"host": "example.com"},
        },
        "detail": "Assessment completed with unresolved controls.",
        "before": {"counts": counts},
        "controls": [],
    }


def _open_blue(page: Page, *, configure: bool = False) -> None:
    emit(page, "session.ready", {"provider_ready": True, "mode": "blue"})
    open_compliance(page, configure=configure)


def _load_saved(page: Page) -> None:
    payload = {"context_id": CONTEXT, "runs": [_report()]}
    emit(page, "compliance.snapshot", payload)


def _open_saved(page: Page) -> Locator:
    _open_blue(page)
    _load_saved(page)
    panel = page.locator("#compliance-summary")
    expect(panel).to_be_visible()
    return panel


def _record_assessment(page: Page) -> str:
    connect(page)
    page.locator('[data-compliance-action="assess"]').click()
    message_id = last_request(page, "compliance.run")["message_id"]
    emit(
        page,
        "compliance.updated",
        {"context_id": CONTEXT, "message_id": message_id, "run": _report()},
    )
    assert not sent(page, "compliance.summary")
    return message_id


def _reply(page: Page, request: dict[str, Any], phase: str, text: str) -> None:
    emit(page, "compliance.summary", {**request, "phase": phase, "text": text})


def test_saved_report_waits_for_manual_request_and_collapses_progress(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    page.set_viewport_size({"width": 390, "height": 1000})
    panel = _open_saved(page)
    expect(page.locator("#compliance-summary-auto")).to_be_checked()
    assert not sent(page, "compliance.summary")
    page.clock.install()
    panel.get_by_role("button", name="Generate summary").press("Enter")
    request = last_request(page, "compliance.summary")
    assert request["request_id"]
    assert request == {
        "type": "compliance.summary",
        "request_id": request["request_id"],
        "context_id": CONTEXT,
        "run_id": RUN_ID,
    }
    assert not sent(page, "compliance.run")
    assert not sent(page, "user.message")
    indicator = panel.locator("details > summary")
    expect(panel.get_by_role("button", name="Stop")).to_be_focused()
    expect(indicator).to_be_visible()
    expect(indicator).to_contain_text("Thinking")
    timer = panel.locator(".compliance-summary-time")
    initial_time = timer.inner_text()
    page.clock.fast_forward(2000)
    expect(timer).not_to_have_text(initial_time)
    _reply(page, request, "task", "Summarize recorded outcomes.")
    _reply(page, request, "progress", "Reviewing counts.")
    task = panel.locator(".compliance-summary-task")
    progress = panel.locator(".compliance-summary-progress")
    expect(task).to_contain_text("Summarize recorded outcomes.")
    expect(task).to_be_visible()
    expect(progress).to_contain_text("Reviewing counts.")
    expect(progress).to_be_visible()

    result = "Three passed, one failed, two skipped. <strong>Review.</strong>"
    _reply(page, request, "complete", result)
    expect(panel.locator(".compliance-summary-result")).to_be_visible()
    expect(panel.locator(".compliance-summary-result")).to_have_text(result)
    expect(indicator).to_contain_text("Worked for")
    expect(indicator).to_be_focused()
    expect(task).to_be_hidden()
    expect(progress).to_be_hidden()
    page.keyboard.press("Enter")
    expect(task).to_be_visible()
    expect(progress).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_auto_summary_runs_once_after_completion_and_is_shared_with_report(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    _open_blue(page, configure=True)
    message_id = _record_assessment(page)
    emit(page, "user.message.complete", {"message_id": message_id})
    request = last_request(page, "compliance.summary")
    assert request["run_id"] == RUN_ID
    _load_saved(page)
    card = page.get_by_role("article", name="Compliance assessment")
    summary = card.locator(".compliance-chat-summary")
    expect(summary).to_contain_text("Thinking")
    result = "One check failed."
    _reply(page, request, "complete", result)
    expect(summary.locator(".compliance-summary-result")).to_have_text(result)
    card.get_by_role("button", name="View assessment results").click()
    panel = page.locator("#compliance-summary")
    expect(panel.locator(".compliance-summary-result")).to_have_text(result)
    assert sent(page, "compliance.summary") == [request]


def test_opt_out_survives_reload_and_allows_manual_requests(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    _open_blue(page)
    preference = page.locator("#compliance-summary-auto")
    preference.uncheck()
    page.reload()
    _open_blue(page, configure=True)
    expect(preference).not_to_be_checked()
    message_id = _record_assessment(page)
    emit(page, "user.message.complete", {"message_id": message_id})
    page.get_by_role("button", name="View assessment results").click()
    assert not sent(page, "compliance.summary")
    page.locator("#compliance-summary .compliance-summary-generate").click()
    assert last_request(page, "compliance.summary")["run_id"] == RUN_ID


def test_opt_out_during_assessment_updates_both_views(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    _open_blue(page, configure=True)
    message_id = _record_assessment(page)
    card = page.get_by_role("article", name="Compliance assessment")
    preference = card.get_by_role(
        "checkbox", name="Automatically summarize new assessments"
    )
    expect(preference).to_be_checked()
    preference.uncheck()
    emit(page, "user.message.complete", {"message_id": message_id})
    card.get_by_role("button", name="View assessment results").click()
    expect(page.locator("#compliance-summary-auto")).not_to_be_checked()
    assert not sent(page, "compliance.summary")


def test_summary_requires_blue_without_an_active_objective(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    panel = _open_saved(page)
    for mode, workflow in (("purple", None), ("red", None), ("blue", "ctf")):
        emit(
            page,
            "mode.changed",
            {"to": mode, "name": mode.title(), "workflow": workflow},
        )
        expect(page.locator("#compliance-summary-auto")).to_be_hidden()
        expect(panel).to_be_hidden()
        emit(page, "mode.changed", {"to": "blue", "name": "Blue"})
        expect(panel).to_be_visible()
    assert not sent(page, "compliance.summary")


def test_summary_requires_a_completed_assessment_with_counts(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    _open_blue(page)
    panel = page.locator("#compliance-summary")
    for changes in (
        {"status": "failed"},
        {"before": None},
        {"request": {**_report()["request"], "action": "preview"}},
    ):
        payload = {"context_id": CONTEXT, "run": {**_report(), **changes}}
        emit(page, "compliance.updated", payload)
        expect(page.locator("#compliance-run-review")).to_be_visible()
        expect(panel).to_be_hidden()
    _load_saved(page)
    expect(panel).to_be_visible()
    assert not sent(page, "compliance.summary")


def test_summary_retry_ignores_stale_replies(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    panel = _open_saved(page)
    generate = panel.locator(".compliance-summary-generate")
    generate.click()
    first = last_request(page, "compliance.summary")
    _reply(page, first, "error", "Summary unavailable.")
    expect(panel.locator(".compliance-summary-status")).to_contain_text(
        "Summary unavailable."
    )
    generate.click()
    second = last_request(page, "compliance.summary")
    assert second["request_id"] != first["request_id"]
    for stale in (
        first,
        {**second, "context_id": "old"},
        {**second, "run_id": "b" * 32},
    ):
        _reply(page, stale, "complete", "Stale response.")
    expect(panel).not_to_contain_text("Stale response.")
    _reply(page, second, "complete", "One check failed.")
    expect(panel.locator(".compliance-summary-result")).to_have_text(
        "One check failed."
    )


@pytest.mark.parametrize("cancel", ["stop", "opt_out", "mode"])
def test_cancel_summary_discards_late_responses(
    connecting_dashboard: Page, cancel: str
) -> None:
    page = connecting_dashboard
    panel = _open_saved(page)
    generate = panel.locator(".compliance-summary-generate")
    generate.click()
    request = last_request(page, "compliance.summary")
    if cancel == "stop":
        panel.get_by_role("button", name="Stop").click()
    elif cancel == "opt_out":
        page.locator("#compliance-summary-auto").uncheck()
    else:
        emit(page, "mode.changed", {"to": "purple", "name": "Purple"})
        expect(panel).to_be_hidden()
        emit(page, "mode.changed", {"to": "blue", "name": "Blue"})
    assert last_request(page, "compliance.summary.cancel") == {
        **request,
        "type": "compliance.summary.cancel",
    }
    _reply(page, request, "cancelled", "Summary stopped.")
    _reply(page, request, "complete", "Late response.")
    expect(panel).not_to_contain_text("Late response.")
    expect(generate).to_be_visible()
    expect(generate).to_be_enabled()
    assert not sent(page, "user.message.stop")


def test_disconnect_retires_pending_summary(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    panel = _open_saved(page)
    generate = panel.locator(".compliance-summary-generate")
    generate.click()
    request = last_request(page, "compliance.summary")
    page.evaluate("window.testSocket.close()")
    _reply(page, request, "complete", "Late response.")
    expect(panel).not_to_contain_text("Late response.")
    expect(panel).to_contain_text("Disconnected")
    expect(generate).to_be_disabled()


def test_stopped_assessment_does_not_auto_summarize(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    _open_blue(page, configure=True)
    message_id = _record_assessment(page)
    payload = {"message_id": message_id, "stopped": True}
    emit(page, "user.message.complete", payload)
    assert not sent(page, "compliance.summary")
