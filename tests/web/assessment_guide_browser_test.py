"""Guided starts and retries from the main conversation."""

import sys

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from kerkov.core.compliance.recommendation import BENCHMARKS
from kerkov.core.compliance.scap_catalog import scap_preset
from tests.web.compliance_projects_browser_test import URL, _open, _ready, _reply
from tests.web.host_compliance_browser_test import (
    _create_mock_access,
    emit_access,
    saved_preview,
)
from tests.web.resource_profile_browser_test import (
    emit,
    last_request,
    profile_fixture,
    sent,
    snapshot,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX compliance fixtures"
)


def _setup(page: Page):
    entries, _ = profile_fixture()
    snapshot(page, entries)
    emit_access(page, [_create_mock_access()])
    return entries


def _send(page: Page, text: str) -> None:
    composer = page.get_by_label("Message", exact=True)
    composer.fill(text)
    composer.press("Enter")


def _guide(
    page: Page,
    text="Start compliance",
    *,
    restart=False,
    prefix=None,
    loading=False,
    action="assess",
    host=None,
):
    _send(page, text)
    mid = last_request(page, "user.message")["message_id"]
    emit(
        page,
        "user.message.accepted",
        {"message_id": mid, "stoppable": False, "typed_command": True},
    )
    payload = {
        "context_id": "context-1",
        "reply_to": mid,
        "action": "restart" if restart else action,
        "host": host,
        "run_prefix": prefix,
    }
    articles = page.get_by_role("article", name="Compliance assessment")
    count = articles.count()
    emit(page, "compliance.guide", {**payload, "reply_to": "older"})
    if not loading:
        emit(page, "compliance.guide", {**payload, "context_id": "older"})
    expect(articles).to_have_count(count)
    emit(page, "compliance.guide", payload)
    expect(articles).to_have_count(count + 1)
    emit(page, "user.message.complete", {"message_id": mid, "stopped": False})
    return articles.last


def _create_mock_assessment(page, run_id="a" * 32, status="failed"):
    record = saved_preview(page)
    record.update(id=run_id, status=status, detail="Assessment ended.", controls=[])
    record["request"].update(action="assess", remediation=None, bootstrap_python=False)
    return record


def _history(page, *runs):
    emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": list(runs)})


@pytest.mark.parametrize("width", [340, 1280])
def test_start_from_chat_waits_for_a_click_on_the_shown_setup(dashboard: Page, width):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 870})
    _setup(page)
    card = _guide(page, "Can we start a compliance assessment?")
    expect(page.get_by_role("article", name="Compliance assessment")).to_have_count(1)
    expect(card).to_contain_text("example.com:2222")
    expect(card).to_contain_text("Linux account protection")
    expect(card.locator("button.inventory-primary")).to_have_text("Start assessment")
    expect(card).not_to_contain_text("/keys/")
    assert not sent(page, "compliance.run")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    draft = page.get_by_label("Message", exact=True)
    draft.fill("Tell me what happens next")
    card.get_by_role("button", name="Start assessment").click()
    requests = sent(page, "compliance.run")
    assert len(requests) == 1
    request = requests[0]["workflow_request"]
    assert request["action"] == "assess" and request["baseline_id"] == "linux-accounts"
    assert request["scan"]["host"] == "example.com" and request["scan"]["port"] == 2222
    assert request["remediation"] is None
    expect(draft).to_have_value("Tell me what happens next")
    expect(page.get_by_role("article", name="Compliance assessment")).to_have_count(1)


@pytest.mark.parametrize("width,goal", [(340, "cis"), (760, "stig"), (1280, "pci")])
def test_chat_benchmark_picker_requires_an_explicit_matching_request(
    dashboard: Page, width, goal
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 820})
    _setup(page)
    card = _guide(page, "/assess")
    select = card.get_by_role("combobox", name="Benchmark")
    expect(select).to_be_enabled()
    expect(select.locator("option")).to_contain_text(
        [*BENCHMARKS.values(), "Other profiles"]
    )
    select.select_option(goal)
    expect(select).to_have_value(goal)
    expect(card).to_contain_text("example.com:2222")
    expect(card.locator("button.inventory-primary")).to_have_text(
        "Find matching profile"
    )
    expect(card.get_by_role("button", name="Start assessment")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not sent(page, "compliance.run")
    card.get_by_role("button", name="Find matching profile").click()
    expect(select).to_have_count(0)
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["goal"] == goal and request["action"] == "recommend"
    assert request["scan"]["host"] == "example.com" and request["scan"]["port"] == 2222


def test_chat_other_profiles_opens_the_library_without_starting(dashboard: Page):
    page = dashboard
    _setup(page)
    card = _guide(page, "/assess")
    card.get_by_role("combobox", name="Benchmark").select_option("other")
    expect(page.locator("#compliance-auto-goal")).to_have_value("other")
    expect(page.get_by_label("Search profiles")).to_be_focused()
    expect(page.locator("#compliance-baselines button:visible").first).to_be_visible()
    assert not sent(page, "compliance.run")


def test_a_declined_assessment_stays_on_one_row(dashboard: Page):
    page = dashboard
    _setup(page)
    _guide(page).get_by_role("button", name="Start assessment").click()
    mid = last_request(page, "compliance.run")["message_id"]
    emit(page, "user.message.accepted", {"message_id": mid, "stoppable": True})

    def report(event_type, **payload):
        event = {"message_id": mid, "event_type": event_type, "payload": payload}
        emit(page, "compliance.event", event)

    report("tool.start", name="compliance_scan", params={})
    emit(
        page,
        "approval.request",
        {"approval_id": "a1", "tool": "compliance_scan", "params": {}},
    )
    page.get_by_role("button", name="Deny", exact=True).click()
    emit(page, "approval.resolved", {"approval_id": "a1", "decision": "deny"})
    reason = "The requested operation was declined."
    report("tool.result", name="compliance_scan", success=False, error=reason)
    row = page.locator("#message-stream .tool-call")
    expect(row).to_have_count(1)
    expect(row).to_have_attribute("data-state", "denied")
    expect(row.locator(".tool-error")).to_have_text(reason)


def test_changed_setup_needs_another_click_and_can_be_cancelled(dashboard: Page):
    page = dashboard
    _setup(page)
    card = _guide(page)
    page.locator("#compliance-tab").click()
    page.locator("#compliance-customize").click()
    page.locator("#compliance-profile-options > summary").click()
    page.locator('[data-compliance-baseline="ssh-essentials"]').click()
    page.locator("#conversation-tab").click()
    card.get_by_role("button", name="Start assessment").click()
    expect(card).to_contain_text("setup changed")
    card.get_by_role("button", name="Cancel").click()
    expect(card).to_contain_text("Assessment cancelled")
    expect(card.get_by_role("button")).to_have_count(0)
    assert not sent(page, "compliance.run")


def test_new_host_can_be_chosen_in_chat(dashboard: Page):
    page = dashboard
    snapshot(page, [])
    card = _guide(page)
    expect(card.locator("button.inventory-primary")).to_have_text("Choose host")
    card.get_by_role("button", name="Choose host").click()
    field = card.get_by_label("Hostname or IP address")
    expect(field).to_be_focused()
    primary = card.locator("button.inventory-primary")
    expect(primary).to_have_text("Use host")
    field.fill("example.com")
    primary.click()
    expect(primary).to_have_count(0)
    request = last_request(page, "inventory.save")
    emit(
        page,
        "inventory.error",
        {"request_id": request["request_id"], "detail": "Could not save."},
    )
    expect(primary).to_have_text("Use host")
    expect(field).to_be_focused()
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("missing", ["profile", "ssh"])
def test_incomplete_settings_highlight_review_before_start(dashboard: Page, missing):
    page = dashboard
    _setup(page)
    page.locator("#compliance-tab").click()
    if missing == "profile":
        page.locator('[data-compliance-baseline="custom"]').click()
    else:
        page.locator("#compliance-customize").click()
        page.get_by_label("SSH user", exact=True).fill("")
    page.locator("#conversation-tab").click()
    card = _guide(page)
    expect(card.locator("button.inventory-primary")).to_have_text("Review setup")
    expect(card.get_by_role("button", name="Start assessment")).to_be_enabled()
    assert not sent(page, "compliance.run")


def test_guide_waits_for_inventory_and_closes_on_disconnect(dashboard: Page):
    page = dashboard
    card = _guide(page, loading=True)
    expect(card).to_contain_text("Connecting to inventory")
    expect(card.get_by_role("button", name="Start assessment")).to_have_count(0)
    snapshot(page, [])
    expect(card.get_by_role("button", name="Choose host")).to_be_enabled()
    page.evaluate("window.testSocket.close()")
    expect(card).to_contain_text("Connection lost")
    expect(card.get_by_role("button")).to_have_count(0)
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("automatic", [False, True])
def test_chat_keeps_assessment_separate_from_automatic_fixes(
    dashboard: Page, automatic
):
    page = dashboard
    _open(page, cached=True, configure=False)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    page.locator("#conversation-tab").click()
    card = _guide(page)
    expect(card.locator("button.inventory-primary:visible")).to_have_text(
        "Automatic fixes"
    )
    expect(card).to_contain_text("interrupt access")
    expect(card.get_by_role("checkbox")).to_have_count(0)
    assert not sent(page, "compliance.run")
    label = "Automatic fixes" if automatic else "Start assessment"
    card.get_by_role("button", name=label, exact=True).click()
    request = last_request(page, "compliance.run")
    assert request["workflow_request"]["action"] == "assess"
    if automatic:
        expect(card).to_contain_text("Automatic fixes enabled")
    else:
        expect(card).not_to_contain_text("Automatic fixes enabled")


def test_guide_reports_execution_blockers_without_starting(dashboard: Page):
    page = dashboard
    _setup(page)
    emit(
        page,
        "session.ready",
        {"provider_ready": True, "compliance": {"blockers": ["Execution disabled"]}},
    )
    card = _guide(page)
    expect(card).to_contain_text("Execution disabled")
    expect(card.get_by_role("button", name="Start assessment")).to_have_count(0)
    card.get_by_role("button", name="Review setup").click()
    expect(page.locator("#compliance-view")).to_be_visible()
    assert not sent(page, "compliance.run")


def test_history_can_arrive_after_request_without_selecting_a_new_run(dashboard: Page):
    page = dashboard
    _setup(page)
    card = _guide(page, "Restart compliance", restart=True)
    record = _create_mock_assessment(page)
    _history(page, record)
    expect(card).to_contain_text("example.com:2222")
    _history(page, _create_mock_assessment(page, "b" * 32))
    card.get_by_role("button", name="Restart assessment").click()
    expect(card).to_contain_text("unavailable")
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("action", ["review", "fix"])
def test_host_guide_opens_only_the_selected_endpoint_without_running_tools(
    dashboard: Page, action
):
    page = dashboard
    page.set_viewport_size({"width": 360, "height": 820})
    _setup(page)
    first = _create_mock_assessment(page, status="attention")
    second = _create_mock_assessment(page, "b" * 32, "attention")
    for item in (first, second):
        item["before"] = {"counts": {"failed": 3}}
    second["request"]["scan"]["port"] = 2226
    _history(page, first, second)
    card = _guide(page, f"/assess {action}", action=action)
    pick = card.get_by_label("Saved assessment")
    expect(pick.locator("option")).to_have_count(2)
    expect(pick).not_to_contain_text(first["id"][:8])
    pick.select_option(second["id"])
    expect(card.locator(".compliance-chat-target")).to_have_text(
        "example.com:2226 · Linux account protection"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card = _guide(
        page,
        f"/assess {action} EXAMPLE.COM:2226",
        action=action,
        host="EXAMPLE.COM:2226",
    )
    expect(card.get_by_label("Saved assessment")).to_have_count(0)
    expect(card).to_contain_text("example.com:2226")
    _history(page, first, second)
    button = card.locator("button.inventory-primary")
    expect(button).to_have_text("Review checks" if action == "review" else "View fixes")
    button.click()
    expect(page.locator("#compliance-view")).to_be_visible()
    expect(page.locator("#compliance-result")).to_contain_text("example.com:2226")
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("action", ["fix", "review"])
def test_reopening_same_saved_scan_returns_to_its_fixes_after_switching_benchmark(
    dashboard: Page, action
):
    page = dashboard
    _setup(page)
    record = _create_mock_assessment(page, status="attention")
    cis = scap_preset("cis-server-l1-rhel10-ssg-0.1.82")
    record["label"] = cis.name
    record["request"].update(baseline_id=None, scap_preset_id=cis.id)
    record["request"]["scan"].update(
        profile=cis.filename, openscap=cis.settings(), sudo=True
    )
    record["before"] = {
        "counts": {"failed": 1},
        "engine": "openscap",
        "evidence_status": "scanned",
        "report_sha256": "d" * 64,
        "xccdf_counts": {"fail": 1},
    }
    _history(page, record)
    card = _guide(page, "/assess fix", action="fix")
    card.get_by_role("button", name="View fixes").click()
    setup = page.locator("#compliance-setup")
    benchmark = page.locator("#compliance-auto-goal")
    page.locator("#compliance-setup-toggle").click()
    expect(benchmark).to_be_visible()
    benchmark.select_option("stig")
    expect(page.locator("#compliance-launch-heading")).to_have_text("Assessment · STIG")
    _history(page, record)
    expect(benchmark).to_have_value("stig")
    page.locator("#conversation-tab").click()
    card = _guide(page, f"/assess {action}", action=action)
    card.get_by_role(
        "button", name="View fixes" if action == "fix" else "Review checks"
    ).click()
    expect(setup).to_have_js_property("open", False)
    expect(page.locator("#compliance-setup-profile")).to_contain_text(cis.name)
    expect(page.locator("#compliance-view .inventory-primary:visible")).to_have_text(
        "Automatic fixes"
    )
    assert not sent(page, "compliance.run")
    if action == "fix":
        page.locator("#compliance-result-automatic").click()
        request = last_request(page, "compliance.run")["workflow_request"]
        assert request["action"] == "preview"
        assert request["scap_selection"] == "automatic"
        assert request["scap_fixes_of"] == record["id"]
        assert request["scap_preset_id"] == cis.id
        return
    page.locator("#compliance-setup-toggle").click()
    expect(benchmark).to_have_value("cis")
    expect(page.locator("#compliance-profile-name")).to_have_text(cis.name)
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("goal", ["stig", "other"])
def test_chat_benchmark_survives_opening_setup_over_a_saved_result(
    dashboard: Page, goal
):
    page = dashboard
    _setup(page)
    record = _create_mock_assessment(page, status="attention")
    record["before"] = {"counts": {"failed": 1}}
    _history(page, record)
    card = _guide(page, "/assess review", action="review")
    card.get_by_role("button", name="Review checks").click()
    page.locator("#conversation-tab").click()
    card = _guide(page, "/assess")
    card.get_by_role("combobox", name="Benchmark").select_option(goal)
    if goal != "other":
        card.get_by_role("button", name="Review setup").click()
        expect(page.locator("#compliance-launch-heading")).to_have_text(
            "Assessment · STIG"
        )
    expect(page.locator("#compliance-auto-goal")).to_have_value(goal)
    expect(page.locator("#compliance-advanced")).to_have_js_property("open", False)
    assert not sent(page, "compliance.run")


def test_host_guide_never_redirects_to_a_changed_assessment(dashboard: Page):
    page = dashboard
    _setup(page)
    record = _create_mock_assessment(page, status="attention")
    _history(page, record)
    card = _guide(page, "/assess review", action="review")
    record["request"]["scan"]["port"] = 2244
    _history(page, record)
    card.get_by_role("button", name="Review checks").click()
    expect(card).to_contain_text("Saved results changed")
    expect(page.locator("#compliance-view")).not_to_be_visible()
    assert not sent(page, "compliance.run")


def test_restart_shows_only_saved_assessments_and_respects_the_selection(
    dashboard: Page,
):
    page = dashboard
    page.set_viewport_size({"width": 340, "height": 820})
    _setup(page)
    first = _create_mock_assessment(page)
    second = _create_mock_assessment(page, "b" * 32, "passed")
    second["request"]["scan"]["port"] = 2226
    _history(
        page,
        first,
        second,
        {**saved_preview(page), "id": "c" * 32},
        _create_mock_assessment(page, "d" * 32, "running"),
    )
    card = _guide(page, "/assess restart", restart=True)
    pick = card.get_by_label("Saved assessment")
    expect(pick.locator("option")).to_have_count(2)
    pick.select_option(second["id"])
    expect(card.locator(".compliance-chat-target")).to_have_text(
        "example.com:2226 · Linux account protection"
    )
    assert not sent(page, "compliance.run")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card.get_by_role("button", name="Restart assessment").click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "assess" and request["assessment_of"] == second["id"]
    assert request["scan"]["port"] == 2226 and request["remediation"] is None
    assert request["bootstrap_python"] is False


def test_restart_never_guesses_on_an_ambiguous_prefix_or_missing_host(dashboard: Page):
    page = dashboard
    _setup(page)
    one = _create_mock_assessment(page)
    two = _create_mock_assessment(page, "a" * 6 + "b" * 26)
    _history(page, one, two)
    card = _guide(page, "/assess restart aaaaaa", restart=True, prefix="aaaaaa")
    expect(card).to_contain_text("More than one")
    expect(card.get_by_role("button", name="Restart assessment")).to_have_count(0)
    card = _guide(page, "/assess restart aaaaaab", restart=True, prefix="aaaaaab")
    snapshot(page, [])
    card.get_by_role("button", name="Restart assessment").click()
    expect(card).to_contain_text("unavailable")
    expect(card.locator("button.inventory-primary")).to_have_text("View result")
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("restart", [True, False])
def test_guide_actions_wait_for_an_active_turn_and_still_work_afterwards(
    dashboard: Page, restart: bool
):
    page = dashboard
    _setup(page)
    _history(page, _create_mock_assessment(page))
    card = _guide(
        page, "Restart compliance" if restart else "Start compliance", restart=restart
    )
    label = "Restart assessment" if restart else "Start assessment"
    button = card.get_by_role("button", name=label)
    primary = card.locator("button.inventory-primary")
    expect(button).to_be_enabled()
    expect(primary).to_have_text(label)
    _send(page, "Explain the previous result first.")
    mid = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.accepted", {"message_id": mid, "stoppable": True})
    expect(button).to_be_disabled()
    expect(primary).to_have_text("View result" if restart else "Review setup")
    # Simulate a late click even though the browser disables the control.
    button.dispatch_event("click")
    expect(button).to_be_disabled()
    assert not sent(page, "compliance.run")
    emit(page, "user.message.complete", {"message_id": mid, "stopped": False})
    expect(button).to_be_enabled()
    expect(primary).to_have_text(label)
    button.click()
    assert len(sent(page, "compliance.run")) == 1
    expect(page.get_by_role("article", name="Compliance assessment")).to_have_count(1)


@pytest.mark.parametrize("later_turn", [True, False])
def test_bare_retry_is_local_only_immediately_after_a_failed_assessment(
    dashboard: Page, later_turn
):
    page = dashboard
    _setup(page)
    record = _create_mock_assessment(page)
    card = _guide(page)
    card.get_by_role("button", name="Start assessment").click()
    run = last_request(page, "compliance.run")
    record["request"] = run["workflow_request"]
    mid = run["message_id"]
    emit(page, "user.message.accepted", {"message_id": mid, "stoppable": True})
    emit(
        page,
        "compliance.updated",
        {"context_id": "context-1", "message_id": mid, "run": record},
    )
    emit(page, "user.message.complete", {"message_id": mid, "stopped": False})
    if later_turn:
        emit(page, "assistant.message", {"message": "An unrelated answer."})
    _send(page, "try again")
    assert len(sent(page, "compliance.run")) == 1
    if later_turn:
        assert last_request(page, "user.message")["message"] == "try again"
    else:
        assert len(sent(page, "user.message")) == 1
        expect(page.locator("#message-stream .message.user").last).to_contain_text(
            "try again"
        )
        card.get_by_role("button", name="Restart assessment").click()
        assert (
            last_request(page, "compliance.run")["workflow_request"]["assessment_of"]
            == record["id"]
        )
