"""Pinned whole-role remediation stays tied to the user's live request."""

import json
import re

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from tests.web.compliance_projects_browser_test import (
    COMMIT,
    URL,
    _open,
    _opt_in_to_recommended_role,
    _preparation_result,
    _ready,
    _recommend_linux,
    _reply,
)
from tests.web.host_compliance_browser_test import (
    _create_mock_access,
    emit_access,
    open_compliance,
    saved_preview,
)
from tests.web.resource_profile_browser_test import emit, last_request, sent


def _finish(page, request, record, *, stopped=False):
    message = {"message_id": request["message_id"]}
    emit(
        page,
        "compliance.updated",
        {**message, "context_id": "context-1", "run": record},
    )
    emit(page, "user.message.complete", {**message, "stopped": stopped})


def _create_mock_failed_assessment(page, url=URL):
    catalog = json.loads(page.locator("#compliance-fix-catalog").text_content())
    role = next(item for item in catalog if item.get("profile_url") == url)
    record = saved_preview(page)
    record.update(
        label="linux-baseline",
        status="attention",
        detail="One check failed.",
        before={"counts": {"passed": 3, "failed": 1}},
    )
    record["request"].update(action="assess", remediation=None)
    record["plan"]["profile_bundle"] = {
        "name": "linux-baseline",
        "version": "2.11.0",
        "dependencies": [],
        "source": {"url": url, "commit": COMMIT, "verification": "cache-verified"},
    }
    return record, role


def _assessment(page, *, automatic=False, saved=False):
    _open(page, cached=True, configure=False)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    record, role = _create_mock_failed_assessment(page)
    expect(page.get_by_role("checkbox", name="Automatic fixes")).to_have_count(0)
    if saved:
        emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]})
    else:
        name = "Automatic fixes" if automatic else "Scan host"
        page.get_by_role("button", name=name, exact=True).click()
        request = last_request(page, "compliance.run")
        record["request"] = request["workflow_request"]
        _finish(page, request, record)
    return record, role


def _import(page, role, **extra):
    request = last_request(page, "compliance.project.prepare")
    assert request["project_request"] == {"fix_id": role["id"]}
    emit(
        page,
        "compliance.fix.import",
        {
            "context_id": "context-1",
            "request_id": request["message_id"],
            "fix": role,
            "available": [role["id"]],
            **extra,
        },
    )
    emit(page, "user.message.complete", {"message_id": request["message_id"]})


def _preview(page, record, role):
    _import(page, role)
    request = last_request(page, "compliance.run")
    preview = _preview_record(record, role)
    assert request["workflow_request"] == preview["request"]
    return request, preview


def _preview_record(record, role):
    return {
        **record,
        "id": "b" * 32,
        "status": "previewed",
        "request": {
            "action": "preview",
            "resource_id": 1,
            "scan": record["request"]["scan"],
            "community_fixes_of": record["id"],
            "community_fix_id": role["id"],
        },
        "detail": "Role preview ready.",
        "plan": {
            **record["plan"],
            "community_fix": {**role, "playbook_sha256": "a" * 64},
        },
        "remediation": {
            "success": True,
            "check": True,
            "playbook_sha256": "a" * 64,
            "totals": {"changed": 1},
            "changed_tasks": [{"task": "Review file settings"}],
        },
    }


@pytest.mark.parametrize("width", [390, 1024, 1366])
def test_automatic_fixes_is_a_distinct_action_bound_to_the_displayed_endpoint(
    dashboard: Page, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 800})
    _open(page, cached=True, configure=False)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    actions = page.locator(".compliance-main-actions")
    option = actions.get_by_role("button", name="Automatic fixes", exact=True)
    selected = page.locator("#compliance-selection")
    expect(selected).to_contain_text("root@example.com:2222")
    expect(actions.locator("button.inventory-primary:visible")).to_have_text(
        "Automatic fixes"
    )
    expect(option).to_have_accessible_description(re.compile("interrupt access"))
    expect(page.locator("#compliance-launch-heading")).to_be_focused()
    expect(option).to_be_in_viewport(ratio=1)
    expect(actions.get_by_role("button", name="Scan host")).to_be_in_viewport(ratio=1)
    expect(option).not_to_have_css("box-shadow", "none")
    assert not sent(page, "compliance.run")
    expect(page.locator("#compliance-role-option")).to_contain_text("interrupt access")
    expect(page.locator("#compliance-role-option")).to_be_visible()
    expect(page.locator("#compliance-settings-status")).to_contain_text(
        "successful preview"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert actions.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    actions.get_by_role("button", name="Customize").click()
    port = page.locator('#compliance-connection input[name="port"]')
    if not port.is_visible():
        page.locator("#compliance-connection > summary").click()
    port.fill("2223")
    expect(selected).to_contain_text("root@example.com:2223")
    expect(option).to_be_visible()
    expect(actions.get_by_role("button", name="Scan host")).to_be_visible()
    expect(page.locator("#compliance-role-option")).to_be_visible()
    assert not sent(page, "compliance.run")


def test_recommended_role_continues_through_verification_in_conversation(
    dashboard: Page,
):
    page = dashboard
    _opt_in_to_recommended_role(page, True)
    record, role = _create_mock_failed_assessment(page)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    assessment = last_request(page, "compliance.run")
    record["request"] = assessment["workflow_request"]
    _finish(page, assessment, record)
    request, preview = _preview(page, record, role)
    _finish(page, request, preview)
    apply = last_request(page, "compliance.run")
    assert apply["workflow_request"]["preview_id"] == preview["id"]
    _finish(
        page,
        apply,
        {
            **preview,
            "id": "c" * 32,
            "request": apply["workflow_request"],
            "status": "verified",
            "detail": "Assessment passed.",
            "after": {"counts": {"passed": 4, "failed": 0, "error": 0}},
            "remediation": {"check": False, "totals": {"changed": 1}},
        },
    )
    expect(page.locator("#conversation-view")).to_be_visible()
    expect(page.get_by_role("article", name="Compliance remediation")).to_contain_text(
        "Follow-up assessment found 4 passed, 0 failed"
    )
    expect(page.get_by_role("article", name="Compliance remediation")).to_contain_text(
        "Failed checks · 1 before, 0 after."
    )
    assert [r["workflow_request"]["action"] for r in sent(page, "compliance.run")] == [
        "recommend",
        "assess",
        "preview",
        "apply",
    ]


def _queue_during_workflow(page: Page, request: dict) -> None:
    emit(
        page,
        "user.message.accepted",
        {"message_id": request["message_id"], "stoppable": True},
    )
    composer = page.get_by_label("Message", exact=True)
    composer.fill("Review first")
    composer.press("Enter")
    entry = last_request(page, "user.message")
    emit(
        page,
        "queue.updated",
        {"entries": [{"id": "next", "preview": entry["message"], "command": False}]},
    )
    emit(
        page,
        "user.message.queued",
        {"message_id": entry["message_id"], "entry_id": "next"},
    )
    expect(page.locator("#message-queue-effect")).to_contain_text(
        "Continue compliance manually"
    )


@pytest.mark.parametrize("stage", ["profile", "assessment", "import", "preview"])
def test_queued_message_takes_priority_at_automatic_step_boundaries(
    dashboard: Page, stage
):
    page = dashboard
    if stage == "profile":
        card = _opt_in_to_recommended_role(page, False)
        _reply(page, "compliance.project.validate", validated=_ready(ref="main"))
        card.get_by_role("button", name="Download, scan & fix automatically").click()
        prepare = last_request(page, "compliance.project.prepare")
        _queue_during_workflow(page, prepare)
        _preparation_result(page, prepare)
        _reply(page, "compliance.project.cached", url=URL, project=_ready())
    elif stage == "assessment":
        card = _opt_in_to_recommended_role(page, True)
        record, _ = _create_mock_failed_assessment(page)
        _reply(page, "compliance.project.cached", url=URL, project=_ready())
        request = last_request(page, "compliance.run")
        record["request"] = request["workflow_request"]
        _queue_during_workflow(page, request)
        _finish(page, request, record)
        assert not sent(page, "compliance.project.prepare")
    else:
        record, role = _assessment(page, automatic=True)
        if stage == "import":
            card = page.get_by_role("article", name="Compliance assessment")
            _queue_during_workflow(
                page, last_request(page, "compliance.project.prepare")
            )
            _import(page, role)
        else:
            request, preview = _preview(page, record, role)
            card = page.get_by_role("article", name="Compliance preview")
            _queue_during_workflow(page, request)
            _finish(page, request, preview)
    expected = 1 if stage in {"profile", "import"} else 2
    assert len(sent(page, "compliance.run")) == expected
    expect(card).to_contain_text("queued message")
    emit(page, "queue.updated", {"entries": []})
    emit(page, "queue.turn", {"message_id": "next", "message": "Review first"})
    emit(page, "user.message.complete", {"message_id": "next"})
    expect(page.locator(".message.user").last).to_contain_text("Review first")
    assert len(sent(page, "compliance.run")) == expected
    if stage == "preview":
        expect(
            card.get_by_role("button", name="Apply whole role & verify")
        ).to_be_enabled()
    elif stage == "import":
        card.get_by_role("button", name="Review source & failed checks").click()
        _reply(
            page,
            "compliance.fix.plan",
            run_id=record["id"],
            failed=1,
            errors=0,
            checks=[],
        )
        review = page.get_by_role("article", name="Compliance fix review")
        expect(review.get_by_role("button", name="Review playbook")).to_be_visible()
        assert len(sent(page, "compliance.project.prepare")) == 1


def test_removing_a_queued_message_before_preview_finishes_keeps_auto(dashboard: Page):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    _queue_during_workflow(page, request)
    emit(page, "queue.updated", {"entries": []})
    _finish(page, request, preview)
    assert [r["workflow_request"]["action"] for r in sent(page, "compliance.run")] == [
        "assess",
        "preview",
        "apply",
    ]


@pytest.mark.parametrize(
    ("origin", "failure", "guidance"),
    [
        (
            "conversation",
            {
                "detail": "Docker is installed, but its daemon is not running or is unreachable."
            },
            "Start Docker Desktop",
        ),
        (
            "saved",
            {
                "detail": "Could not run the Docker CLI. Install Docker and ensure `docker` is on PATH."
            },
            "Check that the Docker CLI is installed",
        ),
        (
            "conversation",
            {
                "readiness_blocker": "docker_timeout",
                "detail": "Docker is installed, but its daemon is not running or is unreachable.",
            },
            "Docker took too long",
        ),
        (
            "saved",
            {"readiness_blocker": "docker_permission", "detail": "Docker unavailable."},
            "Check Docker permissions",
        ),
    ],
)
def test_restart_after_docker_failure_reuses_the_scan_without_automatic_fixes(
    dashboard: Page, origin: str, failure: dict, guidance: str
):
    from kerkov.web.runtime.compliance import _console_result

    page = dashboard
    _open(page, cached=True, configure=False)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    record, _ = _create_mock_failed_assessment(page)
    result, _ = _create_mock_failed_assessment(page)
    page.get_by_role("button", name="Automatic fixes", exact=True).click()
    first = last_request(page, "compliance.run")
    record.update(
        request=first["workflow_request"],
        status="failed",
        before=None,
        controls=[],
        **failure,
    )
    _finish(page, first, _console_result(record))
    card = page.get_by_role("article", name="Compliance assessment")
    expect(card).to_contain_text("Docker")
    draft = page.get_by_label("Message", exact=True)
    draft.fill("My next question")
    if origin == "saved":
        card.get_by_role("button", name="View assessment results").click()
    expect(page.get_by_text(guidance, exact=False).filter(visible=True)).to_have_count(
        1
    )
    check = page.get_by_role("button", name="Check Docker", exact=True)
    restart = page.get_by_role("button", name="Restart assessment", exact=True)
    primary = re.compile(r"\binventory-primary\b")
    expect(check).to_have_class(primary)
    expect(restart).not_to_have_class(primary)
    expect(
        page.get_by_text("Assessment stopped before SSH.", exact=False).filter(
            visible=True
        )
    ).to_have_count(1)
    check.click()
    expect(check).to_be_disabled()
    request = last_request(page, "compliance.docker.check")
    assert (
        request["run_id"] == record["id"]
        and request["context_id"] == first["context_id"]
    )
    for key in ("context_id", "run_id", "request_id"):
        emit(
            page,
            "compliance.docker.check",
            {**request, key: "stale", "docker_available": True},
        )
    expect(check).to_be_disabled()
    expect(page.get_by_text("Checking Docker…").filter(visible=True)).to_have_count(1)
    emit(
        page,
        "compliance.docker.check",
        {**request, "detail": "Docker is still unavailable."},
    )
    expect(check).to_be_enabled()
    expect(check).to_have_class(primary)
    expect(
        page.get_by_text("Docker is still unavailable.").filter(visible=True)
    ).to_have_count(1)
    check.click()
    retry_check = last_request(page, "compliance.docker.check")
    assert request["request_id"] != retry_check["request_id"]
    emit(page, "compliance.docker.check", {**retry_check, "docker_available": True})
    expect(
        page.get_by_text("Docker is ready.", exact=False).filter(visible=True)
    ).to_have_count(1)
    expect(page.get_by_text(guidance, exact=False).filter(visible=True)).to_have_count(
        0
    )
    recheck = page.get_by_role("button", name="Check Docker again")
    expect(recheck).to_be_enabled()
    expect(recheck).not_to_have_class(primary)
    expect(restart).to_have_class(primary)
    if origin == "saved":
        setup = page.locator("#compliance-setup > summary")
        setup.click()
        expect(restart).to_be_hidden()
        expect(page.locator("#compliance-outcome-notice")).to_contain_text(
            "Close setup"
        )
        setup.click()
        expect(restart).to_be_visible()
        expect(page.locator("#compliance-outcome-notice")).to_contain_text(
            "Choose Restart"
        )
    assert len(sent(page, "compliance.run")) == 1
    restart.click()
    expect(card).to_have_count(2)
    expect(page.get_by_text("Docker is ready.", exact=False)).to_have_count(0)
    expect(card.first.get_by_role("button", name="Restart assessment")).to_be_disabled()
    expect(draft).to_have_value("My next question")
    original, retry = sent(page, "compliance.run")
    assert original["message_id"] != retry["message_id"]
    assert retry["context_id"] == first["context_id"]
    assert retry["workflow_request"] == {
        **first["workflow_request"],
        "assessment_of": record["id"],
    }
    result.update(id="b" * 32, request=retry["workflow_request"])
    result["after"] = result.pop("before")
    _finish(page, retry, result)
    expect(
        card.last.get_by_role("button", name="Review source & failed checks")
    ).to_be_visible()
    assert not sent(page, "compliance.project.prepare")
    assert len(sent(page, "compliance.run")) == 2


def test_saved_preview_never_resumes_auto_apply(dashboard: Page):
    page = dashboard
    record, role = _assessment(page, saved=True)
    preview = _preview_record(record, role)
    emit(page, "compliance.updated", {"context_id": "context-1", "run": preview})
    page.get_by_role("button", name="Open saved preview", exact=True).click()
    card = page.get_by_role("article", name="Compliance preview")
    expect(card.get_by_role("button", name="Apply whole role & verify")).to_be_visible()
    expect(card).to_contain_text("can change settings beyond failed checks")
    assert not sent(page, "compliance.run")
    assert not sent(page, "compliance.project.prepare")


def test_prerequisite_preview_limits_apply_and_offers_new_preview(dashboard: Page):
    page = dashboard
    record, role = _assessment(page)
    page.get_by_role("button", name="Preview whole role").click()
    request, preview = _preview(page, record, role)
    preview["plan"].update(
        prerequisites={"name": "RHEL 9 STIG packages", "only": False},
        files={"playbook": "c" * 64, "source_playbook": "a" * 64},
    )
    preview["remediation"].update(playbook_sha256="c" * 64, prerequisites_only=True)
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    expect(card.locator("button.inventory-primary:visible")).to_have_text(
        "Apply prerequisites & verify"
    )
    expect(card.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )
    card.get_by_role("button", name="Apply prerequisites & verify").click()
    request = last_request(page, "compliance.run")
    assert request["workflow_request"]["preview_id"] == preview["id"]
    applied = dict(
        preview,
        id="d" * 32,
        request=request["workflow_request"],
        status="attention",
        after=record["before"],
        remediation={"prerequisites_only": True, "success": True, "check": False},
    )
    _finish(page, request, applied)
    again = page.get_by_role("button", name="Preview fixes again")
    expect(again).to_have_class(re.compile("inventory-primary"))
    again.click()
    retry = last_request(page, "compliance.run")["workflow_request"]
    assert retry["action"] == "preview" and retry["preview_id"] is None
    assert retry["community_fixes_of"] == record["id"]


def test_manual_role_preview_from_conversation_waits_for_apply(dashboard: Page):
    page = dashboard
    record, role = _assessment(page)
    assessment = page.get_by_role("article", name="Compliance assessment")
    expect(assessment).to_contain_text("Even a preview can make changes")
    expect(assessment).to_contain_text("1 failed")
    expect(assessment).to_contain_text("3 passed")
    assert not sent(page, "compliance.project.prepare")
    assessment.get_by_role("button", name="Preview whole role").click()
    request, preview = _preview(page, record, role)
    preview["remediation"].update(
        changed_tasks=[{"task": f"Example task {i}"} for i in range(12)],
        changed_tasks_truncated=True,
        totals={"changed": 31},
    )
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    expect(card).to_contain_text(role["name"])
    expect(card).to_contain_text("31 task changes")
    expect(card.locator("button.inventory-primary:visible")).to_have_text(
        "Apply whole role & verify"
    )
    expect(card.get_by_text("Example task 11")).to_be_hidden()
    card.get_by_text("Task examples (12)").click()
    expect(card.get_by_text("Example task 11")).to_be_visible()
    assert len(sent(page, "compliance.run")) == 2
    card.get_by_role("button", name="Apply whole role & verify").click()
    applied = last_request(page, "compliance.run")["workflow_request"]
    assert applied["action"] == "apply"
    assert applied["preview_id"] == preview["id"]
    assert applied["community_fixes_of"] == record["id"]
    assert applied["community_fix_id"] == role["id"]


@pytest.mark.parametrize("saved", [False, True])
def test_auto_requires_explicit_choice_before_scan_or_in_fix_review(
    dashboard: Page, saved
):
    page = dashboard
    record, role = _assessment(page, automatic=not saved, saved=saved)
    if saved:
        page.get_by_role("button", name="Review community fixes").click()
        _reply(
            page,
            "compliance.fix.plan",
            run_id=record["id"],
            failed=1,
            errors=0,
            checks=[],
        )
        review = page.get_by_role("article", name="Compliance fix review")
        assert not sent(page, "compliance.project.prepare")
        review.get_by_role("button", name="Automatic fixes", exact=True).click()
    request, preview = _preview(page, record, role)
    _finish(page, request, preview)
    emit(page, "user.message.complete", {"message_id": request["message_id"]})
    applied = last_request(page, "compliance.run")["workflow_request"]
    assert applied["action"] == "apply"
    assert applied["preview_id"] == preview["id"]
    assert len(sent(page, "compliance.run")) == (2 if saved else 3)
    expect(page.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )


@pytest.mark.parametrize("automatic", [True, False])
def test_preview_warnings_remain_visible_when_apply_starts(dashboard: Page, automatic):
    page = dashboard
    record, role = _assessment(page, automatic=automatic)
    if not automatic:
        page.get_by_role("button", name="Preview whole role").click()
    request, preview = _preview(page, record, role)
    notice = "Review 24 role warnings in the Ansible log. Applying these changes may require a reboot."
    preview["detail"] += " " + notice
    preview["remediation"].update(
        role_warnings={"count": 24, "reboot_required": True, "notice": notice},
        log_artifact="ansible.log",
    )
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    if not automatic:
        card.get_by_role("button", name="Apply whole role & verify").click()
    expect(card).to_contain_text("Apply requested.")
    expect(card).to_contain_text(notice)
    expect(card.get_by_role("button", name="View Ansible log")).to_be_visible()
    assert len(sent(page, "compliance.run")) == 3


def test_long_preview_shows_elapsed_time_until_completion(dashboard: Page):
    page = dashboard
    page.clock.install()
    record, role = _assessment(page)
    page.get_by_role("button", name="Preview whole role").click()
    request, preview = _preview(page, record, role)
    card = page.get_by_role("article", name="Compliance preview")
    page.clock.fast_forward(65_000)
    expect(card.get_by_role("timer")).to_contain_text("Elapsed 1m")
    expect(page.get_by_role("timer")).to_have_count(1)
    _finish(page, request, preview)
    page.clock.fast_forward(2000)
    expect(page.get_by_role("timer")).to_have_count(0)
    expect(card.get_by_role("button", name="Apply whole role & verify")).to_be_visible()
    assert len(sent(page, "compliance.run")) == 2


@pytest.mark.parametrize("saved", [False, True])
def test_warning_review_returns_to_the_same_preview_without_applying(
    dashboard: Page, saved
):
    page = dashboard
    if saved:
        record, role = _assessment(page, saved=True)
        preview = _preview_record(record, role)
    else:
        page.set_viewport_size({"width": 390, "height": 844})
        record, role = _recommended_rhel9_stig_assessment(page)
        page.get_by_role("button", name="Preview whole role").click()
        request, preview = _preview(page, record, role)
    notice = "Review 26 role warnings in the Ansible log. Applying these changes may require a reboot."
    preview["detail"] += " " + notice
    preview["remediation"].update(
        role_warnings={"count": 26, "reboot_required": True, "notice": notice},
        log_artifact="ansible.log",
    )
    card = page.get_by_role("article", name="Compliance preview")
    primary = card.locator("button.inventory-primary:visible")
    if saved:
        emit(page, "compliance.updated", {"context_id": "context-1", "run": preview})
        page.locator("#compliance-outcome-notice").get_by_role("button").click()
    else:
        _finish(page, request, preview)
        expect(primary).to_have_text("View Ansible log")
        primary.click()
    runs = sent(page, "compliance.run")
    back = page.locator("#compliance-open-conversation")
    log = page.locator("#compliance-outcome-notice").get_by_role("button")
    evidence = last_request(page, "compliance.evidence")
    expect(back).to_have_text("Open conversation →")
    emit(
        page,
        "compliance.evidence",
        {**evidence, "success": False, "body": "Read failed."},
    )
    expect(log).to_have_class(re.compile("inventory-primary"))
    expect(back).to_have_text("Open conversation →")
    log.click()
    reply = {**evidence, "success": True, "body": "26 warnings\nPLAY RECAP"}
    emit(page, "compliance.evidence", reply)
    expect(back).to_have_text("Open conversation →")
    current = last_request(page, "compliance.evidence")
    emit(page, "compliance.evidence", {**reply, **current})
    expect(back).to_have_text("I’ve reviewed the warnings · Back to preview")
    expect(back).to_have_class(re.compile("inventory-primary"))
    expect(log).not_to_have_class(re.compile("inventory-primary"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    back.click()
    expect(card).to_have_count(1)
    expect(card).to_contain_text(notice)
    expect(card).to_contain_text("can change settings beyond failed checks")
    expect(primary).to_have_text("Apply whole role & verify")
    expect(card.get_by_role("button", name="View Ansible log")).to_be_visible()
    assert sent(page, "compliance.run") == runs
    primary.click()
    apply = last_request(page, "compliance.run")["workflow_request"]
    assert apply["action"] == "apply" and apply["preview_id"] == preview["id"]
    assert len(sent(page, "compliance.run")) == len(runs) + 1


def test_passing_reassessment_ends_auto_without_retry_or_apply(dashboard: Page):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    preview.update(
        status="passed",
        detail="All selected baseline checks passed.",
        before={"counts": {"passed": 4, "failed": 0}},
        remediation=None,
    )
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    expect(card).to_contain_text("The role did not run.")
    expect(page.get_by_role("button", name="Retry preview")).to_have_count(0)
    expect(page.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )
    assert len(sent(page, "compliance.run")) == 2


@pytest.mark.parametrize("action", ["preview", "apply"])
def test_inconclusive_recheck_stops_auto_without_suggesting_a_retry(
    dashboard: Page, action
):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    if action == "apply":
        _finish(page, request, preview)
        request = last_request(page, "compliance.run")
    result = {
        **preview,
        "id": "c" * 32 if action == "apply" else preview["id"],
        "request": request["workflow_request"],
        "status": "attention",
        "detail": "Results are inconclusive. The role did not run.",
        "before": {"counts": {"passed": 3, "skipped": 1, "failed": 0}},
        "remediation": None,
    }
    _finish(page, request, result)
    title = "Compliance preview" if action == "preview" else "Compliance remediation"
    card = page.get_by_role("article", name=title)
    expect(card).to_contain_text("The role did not run.")
    expect(card).to_contain_text("1 skipped")
    expect(page.get_by_role("button", name="Retry preview")).to_have_count(0)
    expect(page.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )
    assert len(sent(page, "compliance.run")) == (2 if action == "preview" else 3)


def test_failed_import_requires_manual_retry(dashboard: Page):
    page = dashboard
    _, role = _assessment(page, automatic=True)
    _import(page, role, detail="Approval denied.")
    card = page.get_by_role("article", name="Compliance assessment")
    expect(card).to_contain_text("Approval denied. Preview did not start.")
    expect(card.get_by_role("button", name="Retry preview")).to_be_visible()
    expect(card.get_by_role("button", name="Automatic fixes")).to_have_count(0)
    assert len(sent(page, "compliance.run")) == 1


@pytest.mark.parametrize("status", ["attention", "verified"])
def test_successful_role_with_warnings_links_to_both_results_and_log(
    dashboard: Page, status
):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    _finish(page, request, preview)
    apply = last_request(page, "compliance.run")
    failed = int(status == "attention")
    outcome = {
        **preview,
        "id": "c" * 32,
        "request": apply["workflow_request"],
        "status": status,
        "detail": "Review 3 role warnings in the Ansible log. The role deferred a required reboot.",
        "after": {"counts": {"passed": 4 - failed, "failed": failed, "error": 0}},
        "remediation": {
            "success": True,
            "check": False,
            "totals": {"changed": 2},
            "role_warnings": {"count": 3, "reboot_required": True},
            "log_artifact": "ansible.log",
        },
    }
    _finish(page, apply, outcome)
    card = page.get_by_role("article", name="Compliance remediation")
    expect(card).to_contain_text("deferred a required reboot")
    expect(card.get_by_role("button", name="View remediation results")).to_be_visible()
    card.get_by_role("button", name="View Ansible log").click()
    notice = page.locator("#compliance-outcome-notice")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("Review 3 role warnings")
    evidence = last_request(page, "compliance.evidence")
    assert evidence["run_id"] == outcome["id"] and evidence["phase"] == "remediation"
    assert len(sent(page, "compliance.run")) == 3


def test_failed_preview_shows_partial_estimate_and_opens_the_log(dashboard: Page):
    page = dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    preview.update(status="failed", detail="Ansible reported 1 failed task.")
    preview["remediation"].update(
        success=False,
        log_artifact="/workspace/artifacts/ansible.log",
        failed_tasks=[
            {"kind": "failed", "task": "Review <settings>"},
            {"kind": "unreachable", "task": "[no_log]"},
        ],
    )
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    expect(card).to_contain_text("Change estimates are partial")
    expect(card).to_contain_text("Failed task · Review <settings>")
    expect(card.locator("button.inventory-primary:visible")).to_have_text(
        "View Ansible log"
    )
    expect(card).to_contain_text("Task name hidden by the playbook")
    expect(card).not_to_contain_text("[no_log]")
    expect(card).not_to_contain_text("Ansible check mode predicts")
    expect(card.get_by_role("button", name="Retry preview")).to_be_visible()
    expect(card.get_by_role("button", name="Automatic fixes")).to_have_count(0)
    expect(page.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    card.get_by_role("button", name="View Ansible log").click()
    evidence = last_request(page, "compliance.evidence")
    assert evidence["run_id"] == preview["id"] and evidence["phase"] == "remediation"
    body = "earlier tasks\n" * 100 + "TASK FAILED\nPLAY RECAP"
    emit(page, "compliance.evidence", {**evidence, "phase": "before", "body": "stale"})
    emit(page, "compliance.evidence", {**evidence, "success": True, "body": body})
    log = page.locator("#compliance-evidence-preview")
    expect(page.locator("#compliance-open-conversation")).to_have_text(
        "Open conversation →"
    )
    expect(log).to_be_visible()
    expect(log).to_contain_text("PLAY RECAP")
    expect(log).to_be_in_viewport(ratio=1)
    assert log.evaluate(
        "el => el.scrollTop > 0 && el.scrollTop + el.clientHeight >= el.scrollHeight - 1"
    )
    assert len(sent(page, "compliance.run")) == 2


@pytest.mark.parametrize("width,status", [(390, "attention"), (1366, "failed")])
def test_saved_result_opens_its_log_without_restarting_the_role(
    dashboard: Page, width, status
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    page.clock.install()
    assessment, role = _assessment(page, saved=True)
    record = _preview_record(assessment, role)
    record["request"]["action"] = "apply"
    warning = status == "attention"
    record.update(
        status=status,
        detail="Review 3 role warnings." if warning else "Ansible failed.",
        after={"counts": {"passed": 2, "failed": 1, "error": 1}},
        remediation={
            "success": warning,
            "role_warnings": {"count": 3} if warning else None,
            "log_artifact": "ansible.log",
        },
    )
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    result = page.locator("#compliance-result")
    button = result.get_by_role("button", name="View Ansible log")
    expect(button).to_be_visible()
    if width == 390:
        assert button.bounding_box()["height"] >= 44
    expect(page.locator("#compliance-metrics [data-outcome=error] span")).to_have_text(
        "Error"
    )
    expect(page.locator("#compliance-run-details")).not_to_have_attribute("open", "")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    button.click()
    log = page.locator("#compliance-evidence-preview")
    expect(log).to_be_focused()
    request = last_request(page, "compliance.evidence")
    assert request["run_id"] == record["id"] and request["phase"] == "remediation"
    page.clock.fast_forward(31_000)
    expect(log).to_contain_text("Retry")
    emit(page, "compliance.evidence", {**request, "body": "late reply"})
    expect(log).not_to_contain_text("late reply")
    button.click()
    retry = last_request(page, "compliance.evidence")
    assert retry["request_id"] != request["request_id"]
    emit(page, "compliance.evidence", {**request, "body": "late reply"})
    expect(log).to_have_text("Loading saved evidence…")
    emit(page, "compliance.evidence", {**retry, "body": "PLAY RECAP"})
    page.clock.fast_forward(31_000)
    expect(log).to_have_text("PLAY RECAP")
    emit(page, "compliance.updated", {"context_id": "context-1", "run": assessment})
    expect(button).to_have_count(0)
    expect(log).to_be_hidden()
    assert not sent(page, "compliance.run")


def test_pending_log_on_disconnect_tells_the_operator_how_to_recover(dashboard: Page):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    preview.update(status="failed", detail="Ansible failed.")
    preview["remediation"].update(success=False, log_artifact="ansible.log")
    _finish(page, request, preview)
    card = page.get_by_role("article", name="Compliance preview")
    card.get_by_role("button", name="View Ansible log").click()
    page.evaluate("window.testSocket.close()")
    expect(page.locator("#compliance-evidence-preview")).to_contain_text("Reconnect")
    expect(
        page.locator("#compliance-result").get_by_role(
            "button", name="View Ansible log"
        )
    ).to_be_disabled()
    assert len(sent(page, "compliance.run")) == 2


@pytest.mark.parametrize("attempted", [False, True, None])
def test_manual_apply_recovery_requires_confirmed_no_attempt(
    dashboard: Page, attempted
):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    _finish(page, request, preview)
    apply = last_request(page, "compliance.run")
    failed = {
        **preview,
        "id": "c" * 32,
        "request": apply["workflow_request"],
        "status": "failed",
        "detail": "Docker is unavailable.",
        "remediation": None,
        "before": None,
    }
    if attempted is not None:
        failed["remediation_attempted"] = attempted
    _finish(page, apply, failed)
    review = page.get_by_role("button", name="Review preview again")
    retry = page.get_by_role("button", name="Apply whole role & verify")
    if attempted is False:
        expect(
            page.get_by_role("article", name="Compliance remediation")
        ).to_contain_text("Apply stopped before Ansible ran")
        review.click()
        expect(retry).to_be_visible()
    else:
        expect(review).to_have_count(0)
        expect(retry).to_have_count(0)
    assert len(sent(page, "compliance.run")) == 3


def _recommended_rhel9_stig_assessment(page: Page):
    url = "https://github.com/mitre/redhat-enterprise-linux-9-stig-baseline"
    project = _ready(url=url, name="RHEL 9 STIG")
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    record, role = _create_mock_failed_assessment(page, url)
    assert (
        _recommend_linux(page, "stig", 9, projects=[project], scanner=False)
        == "mitre-rhel-9-stig"
    )
    card = page.get_by_role("article", name="Compliance assessment")
    action = card.locator("button.inventory-primary:visible")
    expect(action).to_have_text("Automatic fixes")
    card.get_by_role("button", name="Review recommended profile").click()
    _reply(page, "compliance.project.cached", url=url, project=project)
    scan = page.locator("#compliance-setup button.inventory-primary:visible")
    expect(scan).to_have_text("Automatic fixes")
    page.get_by_role("button", name="Scan host", exact=True).click()
    launch = last_request(page, "compliance.run")
    record.update(label=project["name"], request=launch["workflow_request"])
    record["plan"]["profile_bundle"]["name"] = project["name"]
    assert record["request"]["scan"]["profile"] == project["profile"]
    assert "openscap" not in record["request"]["scan"]
    assert role["id"] == "rhel9-stig"
    _finish(page, launch, record)
    return record, role


@pytest.mark.parametrize("recommended", [False, True])
def test_role_review_reuses_preparation_and_keeps_manual_preview(
    dashboard: Page, recommended
):
    page = dashboard
    page.emulate_media(reduced_motion="reduce")
    page.set_viewport_size({"width": 390, "height": 844})
    record, role = (
        _recommended_rhel9_stig_assessment(page) if recommended else _assessment(page)
    )
    assessment = page.get_by_role("article", name="Compliance assessment").last
    primary = assessment.locator("button.inventory-primary:visible")
    expect(primary).to_have_text("Automatic fixes")
    assert (
        primary.evaluate("el => getComputedStyle(el, '::after').animationName")
        == "none"
    )
    secondary = assessment.get_by_role("button", name="View assessment results")
    secondary_color = secondary.evaluate("el => getComputedStyle(el).backgroundColor")
    expect(primary).not_to_have_css("background-color", secondary_color)
    page.get_by_role("button", name="Review source & failed checks").click()
    _reply(
        page, "compliance.fix.plan", run_id=record["id"], failed=1, errors=0, checks=[]
    )
    review = page.get_by_role("article", name="Compliance fix review")
    expect(primary).to_have_count(0)
    expect(review.locator("button.inventory-primary:visible")).to_have_text(
        "Import for source review"
    )
    expect(page.get_by_role("button", name="Preview whole role")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    review.get_by_role("button", name="Import for source review").click()
    _import(page, {**role, "preview": "Example role playbook"})
    expect(review.get_by_text("Playbook source")).to_be_visible()
    expect(review.locator("button.inventory-primary:visible")).to_have_text(
        "Automatic fixes"
    )
    assert len(sent(page, "compliance.run")) == (2 if recommended else 1)
    review.get_by_role("button", name="Preview whole role").click()
    assert len(sent(page, "compliance.project.prepare")) == 1
    launch = last_request(page, "compliance.run")
    preview = _preview_record(record, role)
    assert launch["workflow_request"] == preview["request"]
    _finish(page, launch, preview)
    card = page.get_by_role("article", name="Compliance preview")
    apply = card.locator("button.inventory-primary:visible")
    expect(apply).to_have_text("Apply whole role & verify")
    apply.click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["preview_id"] == preview["id"]
    assert request["community_fix_id"] == role["id"]


@pytest.mark.parametrize("reason", ["stop", "denied", "disconnect", "stale"])
def test_late_import_reply_cannot_restart_automatic_work(dashboard: Page, reason):
    page = dashboard
    _, role = _assessment(page, automatic=True)
    request = last_request(page, "compliance.project.prepare")
    message = {"message_id": request["message_id"]}
    emit(page, "user.message.accepted", {**message, "stoppable": True})
    if reason == "stop":
        page.locator("#stop-button").click()
        assert (
            last_request(page, "user.message.stop")["message_id"]
            == request["message_id"]
        )
    elif reason == "denied":
        approval = {"approval_id": "source-approval"}
        emit(
            page,
            "approval.request",
            {
                **approval,
                "tool": "compliance_profile",
                "params": {"fix_id": role["id"]},
            },
        )
        expect(
            page.locator("#conversation-approval-host #approval-tray")
        ).to_be_visible()
        emit(page, "approval.resolved", {**approval, "decision": "deny"})
    elif reason == "disconnect":
        page.evaluate("window.testSocket.close()")
    _import(
        page, role, **({"context_id": "stale-context"} if reason == "stale" else {})
    )
    assert len(sent(page, "compliance.run")) == 1


@pytest.mark.parametrize(
    "reason", ["unprivileged", "unverified", "different_profile", "passed"]
)
def test_ineligible_assessment_cannot_offer_whole_role(dashboard: Page, reason):
    page = dashboard
    record, _ = _assessment(page, saved=True)
    source = record["plan"]["profile_bundle"]["source"]
    if reason == "unprivileged":
        record["request"]["scan"].update(user="audit", sudo=False)
    elif reason == "unverified":
        source["verification"] = "local"
    elif reason == "different_profile":
        source["url"] = URL + "-unknown"
    else:
        record["before"]["counts"]["failed"] = 0
    emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]})
    expect(page.get_by_role("button", name="Review community fixes")).to_have_count(0)
    if reason != "passed":
        page.get_by_role("button", name="View fix guidance").click()
        _reply(
            page,
            "compliance.fix.plan",
            run_id=record["id"],
            failed=1,
            errors=0,
            checks=[],
        )
        review = page.get_by_role("article", name="Compliance fix review")
        expect(review.get_by_role("button", name="Preview whole role")).to_have_count(0)
        if reason == "unprivileged":
            expect(review).to_contain_text("root access or noninteractive sudo")
    assert not sent(page, "compliance.project.prepare")
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize(
    "reason", ["stopped", "changed", "failed", "unsaved", "mismatch", "not_checked"]
)
def test_no_auto_apply_after_interrupted_or_unverified_preview(dashboard: Page, reason):
    page = dashboard
    record, role = _assessment(page, automatic=True)
    request, preview = _preview(page, record, role)
    if reason == "changed":
        preview["request"]["community_fixes_of"] = "c" * 32
    elif reason == "failed":
        preview["status"] = "blocked"
    elif reason == "unsaved":
        preview["persistence_error"] = "Not saved"
    elif reason == "mismatch":
        preview["remediation"]["playbook_sha256"] = "b" * 64
    elif reason == "not_checked":
        preview["remediation"]["check"] = False
    _finish(page, request, preview, stopped=reason == "stopped")
    assert len(sent(page, "compliance.run")) == 2
    expect(page.get_by_role("button", name="Apply whole role & verify")).to_have_count(
        0
    )
    preview_card = page.get_by_role("article", name="Compliance preview")
    expect(preview_card.get_by_role("button", name="Retry preview")).to_be_visible()
    expect(preview_card.get_by_role("button", name="Automatic fixes")).to_have_count(0)
