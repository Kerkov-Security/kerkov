"""Control investigation, stale-response isolation and report downloads."""

import json
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from kerkov.core.compliance.review import ControlQuery, browse_controls
from tests.core.compliance.review_test import (
    _create_mock_large_record,
    _create_mock_verified_changes,
)
from tests.web.browser_support import emit, last_request, sent
from tests.web.host_compliance_browser_test import (
    connect,
    open_compliance,
    saved_preview,
)


def test_blue_assessment_opens_results_without_a_summary_request(
    connecting_dashboard: Page,
) -> None:
    page = connecting_dashboard
    emit(page, "session.ready", {"provider_ready": True, "mode": "blue"})
    open_compliance(page, configure=True)
    preference = page.get_by_label("Automatically summarize new assessments")
    expect(preference).to_have_count(0)
    connect(page)
    record = saved_preview(page)
    record["request"]["action"] = "assess"
    record.update(
        status="attention",
        detail="One check failed.",
        before={"counts": {"passed": 0, "failed": 1}},
    )
    page.locator('[data-compliance-action="assess"]').click()
    message_id = last_request(page, "compliance.run")["message_id"]
    expect(preference).to_have_count(0)
    emit(
        page,
        "compliance.updated",
        {"context_id": "context-1", "message_id": message_id, "run": record},
    )
    emit(page, "user.message.complete", {"message_id": message_id})
    card = page.get_by_role("article", name="Compliance assessment")
    expect(card).to_contain_text("One check failed.")
    card.get_by_role("button", name="View assessment results").click()
    expect(page.locator("#compliance-controls")).to_contain_text("Protect account file")
    expect(page.locator("#compliance-export-html")).to_be_enabled()
    expect(page.get_by_role("button", name="Generate summary")).to_have_count(0)
    assert not sent(page, "compliance.summary")
    assert not sent(page, "user.message")


def _show_record(page):
    open_compliance(page, configure=True)
    connect(page)
    record = saved_preview(page)
    record["controls"].extend(
        {
            "profile": "accounts",
            "control_id": f"control-{status}",
            "title": f"Check {status}",
            "impact": 0.5,
            "before": status,
            "after": "unassessed",
        }
        for status in ("passed", "error", "skipped", "waived", "no_tests")
    )
    emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]})
    return record


def _reply_control(page, request, **updates):
    emit(
        page,
        "compliance.control",
        {
            **request,
            "control": {
                "notice": "Local evidence may contain sensitive configuration.",
                "remediation": "Set /etc/passwd to root:root and mode 0644.",
                "before": {
                    "status": "failed",
                    "description": "Protect account files",
                    "rationale": "Account files must remain protected.",
                    "tests": [
                        {
                            "status": "failed",
                            "code_desc": "File /etc/passwd mode is expected to eq 0644",
                            "message": '<img src=x onerror="window.evidenceExecuted=true"> observed 0666',
                        }
                    ],
                    "test_count": 1,
                    "report_artifact": "/workspace/artifacts/compliance/scan/source.json",
                    "report_sha256": "a" * 64,
                },
                "after": {"status": "unassessed", "tests": []},
            },
            **updates,
        },
    )


@pytest.mark.parametrize("width,theme", [(1440, "dark"), (390, "light")])
def test_control_drawer_shows_evidence_safely_and_restores_keyboard_focus(
    dashboard: Page, tmp_path, width, theme
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1000})
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    _show_record(page)
    button = page.get_by_role("button", name="Protect account file", exact=True)
    button.click()
    request = last_request(page, "compliance.control")
    assert request["profile"] == "accounts"
    _reply_control(page, request)
    drawer = page.locator("#compliance-control-drawer")
    expect(drawer).to_be_visible()
    expect(drawer).to_contain_text("expected to eq 0644")
    expect(drawer).to_contain_text("observed 0666")
    expect(drawer).to_contain_text("Rationale: Account files must remain protected.")
    expect(drawer).to_contain_text("After: unassessed")
    expect(drawer).to_contain_text("Set /etc/passwd to root:root")
    assert drawer.locator("img").count() == 0
    assert page.evaluate("window.evidenceExecuted") is None
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert drawer.evaluate("node => node.scrollWidth <= node.clientWidth")
    page.screenshot(path=str(tmp_path / f"compliance-control-{width}.png"))
    page.keyboard.press("Escape")
    expect(drawer).not_to_be_visible()
    expect(button).to_be_focused()
    assert page.locator("#compliance-control-detail").text_content() == ""


@pytest.mark.parametrize("status", ["failed", "blocked", "interrupted", "incomplete"])
def test_stopped_assessment_has_no_empty_check_filters(
    dashboard: Page, status: str
) -> None:
    page = dashboard
    open_compliance(page, configure=True)
    connect(page)
    record = saved_preview(page)
    record["request"].update(action="assess", remediation=None)
    controls = record.pop("controls")
    record.update(
        status=status, before=None, after=None, detail="Stopped during setup."
    )

    def show() -> None:
        emit(page, "compliance.updated", {"context_id": "context-1", "run": record})

    show()
    expect(page.locator("#compliance-result")).to_contain_text("Stopped during setup.")
    expect(page.get_by_role("button", name="Restart assessment")).to_be_enabled()
    expect(page.locator("#compliance-run-review")).to_be_hidden()
    page.locator("#compliance-run-details > summary").click()
    expect(page.locator("#compliance-readiness-context")).to_contain_text(
        "No assessment results"
    )
    assert not sent(page, "compliance.run")

    record["controls"] = controls
    show()
    expect(page.locator("#compliance-control-search")).to_be_visible()
    expect(page.locator("#compliance-controls")).to_contain_text("Protect account file")
    record.update(controls=[], before={"report_artifact": "prior.json"})
    show()
    expect(page.locator("#compliance-control-search")).to_be_visible()


def test_filters_use_latest_assessed_outcome_and_search_profile_title_or_id(dashboard):
    page = dashboard
    record = _show_record(page)
    filter = page.locator("#compliance-control-filter")
    filter.select_option("unresolved")
    expect(page.locator("#compliance-controls tr")).to_have_count(5)
    filter.select_option("error")
    expect(page.locator("#compliance-controls")).to_contain_text("Check error")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    filter.select_option("all")
    page.locator("#compliance-control-search").fill("protect account")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    page.locator("#compliance-control-search").fill("missing")
    expect(page.locator("#compliance-filter-notice")).to_have_text(
        "No loaded controls match these filters."
    )
    record["request"]["action"] = "apply"
    record["after"] = {"counts": {"passed": 1}}
    record["controls"][0]["after"] = "passed"
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    page.locator("#compliance-control-search").fill("")
    filter.select_option("unresolved")
    expect(page.locator("#compliance-controls tr")).to_have_count(5)
    expect(page.get_by_role("button", name="Check passed", exact=True)).to_be_visible()


def test_result_counts_filter_checks_and_clear_restores_all_loaded_controls(dashboard):
    page = dashboard
    record = _show_record(page)
    record["before"] = {"counts": {"passed": 1, "failed": 1, "error": 1, "skipped": 1}}
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    page.locator("#compliance-control-search").fill("no match")
    page.get_by_role("button", name="Show passed checks", exact=True).click()
    expect(page.locator("#compliance-control-search")).to_have_value("")
    expect(page.locator("#compliance-control-filter")).to_have_value("passed")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    expect(page.get_by_role("button", name="Show passed checks")).to_have_attribute(
        "aria-pressed", "true"
    )
    page.get_by_role("button", name="Show errored checks", exact=True).click()
    expect(page.locator("#compliance-controls")).to_contain_text("Check error")
    page.locator("#compliance-controls-clear").click()
    expect(page.locator("#compliance-controls tr")).to_have_count(6)
    expect(page.locator("#compliance-controls-clear")).to_be_hidden()
    expect(page.locator("#compliance-control-search")).to_be_focused()
    assert not page.locator('#compliance-metrics [aria-pressed="true"]').count()


def test_late_control_reply_cannot_reopen_closed_drawer_or_cross_runs(dashboard):
    page = dashboard
    record = _show_record(page)
    page.get_by_role("button", name="Protect account file", exact=True).click()
    first = last_request(page, "compliance.control")
    page.keyboard.press("Escape")
    _reply_control(page, first)
    expect(page.locator("#compliance-control-drawer")).not_to_be_visible()
    page.get_by_role("button", name="Protect account file", exact=True).click()
    second = last_request(page, "compliance.control")
    record["id"] = "b" * 32
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    _reply_control(page, second)
    expect(page.locator("#compliance-control-drawer")).not_to_be_visible()
    assert page.locator("#compliance-control-detail").text_content() == ""


@pytest.mark.parametrize(
    "format,mime", [("json", "application/json"), ("html", "text/html")]
)
def test_report_downloads_use_server_content_and_show_errors(dashboard, format, mime):
    page = dashboard
    record = _show_record(page)
    if format == "json":
        page.locator("#compliance-run-details > summary").click()
    page.get_by_role("button", name=f"Download {format.upper()} report").click()
    request = last_request(page, "compliance.export")
    assert request["format"] == format
    assert request["chunked"] is True
    expect(page.locator("#compliance-export-html")).to_be_disabled()
    body = (
        json.dumps({"controls": [], "status": "attention"})
        if format == "json"
        else "<!doctype html><h1>Assessment</h1>"
    )
    with page.expect_download() as downloaded:
        emit(
            page,
            "compliance.export",
            {
                **request,
                "body": body,
                "mime": mime,
                "filename": f"kerkov-compliance-{record['id']}.{format}",
            },
        )
    download = downloaded.value
    assert download.suggested_filename.endswith(f".{format}")
    assert download.path().read_text() == body
    expect(page.locator("#compliance-export-html")).to_be_enabled()
    page.locator(f"#compliance-export-{format}").click()
    request = last_request(page, "compliance.export")
    emit(
        page,
        "compliance.export",
        {**request, "detail": "Evidence no longer matches its saved SHA-256"},
    )
    expect(page.locator("#compliance-export-status")).to_have_text(
        "Evidence no longer matches its saved SHA-256"
    )


def test_multipart_export_assembles_once_and_ignores_stale_chunks(dashboard):
    page = dashboard
    _show_record(page)
    page.locator("#compliance-run-details > summary").click()
    button = page.locator("#compliance-export-json")
    button.click()
    request = last_request(page, "compliance.export")
    chunks = ['{"controls":["', "RHEL \U0001f680", '"]}']
    for key in ("context_id", "request_id", "run_id"):
        emit(
            page,
            "compliance.export.chunk",
            {**request, key: "stale", "index": 0, "body": "discard"},
        )
    for index, body in enumerate(chunks):
        emit(page, "compliance.export.chunk", {**request, "index": index, "body": body})
        expect(button).to_be_disabled()
    final = {
        **request,
        "chunk_count": 3,
        "mime": "application/json",
        "filename": "report.json",
    }
    downloads = []
    page.on("download", lambda item: downloads.append(item))
    with page.expect_download() as downloaded:
        emit(page, "compliance.export", final)
    emit(page, "compliance.export", final)
    assert downloaded.value.path().read_bytes() == "".join(chunks).encode()
    assert len(downloads) == 1
    expect(button).to_be_enabled()
    expect(
        page.locator("#compliance-run-details #compliance-export-status")
    ).to_contain_text("Report downloaded")


@pytest.mark.parametrize("extra_byte", [False, True])
def test_report_limit_counts_utf8_bytes(dashboard: Page, extra_byte: bool) -> None:
    page = dashboard
    _show_record(page)
    button = page.locator("#compliance-export-html")
    button.click()
    request = last_request(page, "compliance.export")
    page.evaluate(
        """([request, extra]) => {
          const body = "a".repeat(65536);
          for (let index = 0; index < 256; index++) {
            window.testSocket.emit({
              type: "compliance.export.chunk",
              payload: {...request, index,
                body: extra && index === 255 ? body.slice(1) + "é" : body}
            });
          }
        }""",
        [request, extra_byte],
    )
    if extra_byte:
        expect(page.locator("#compliance-export-status")).to_contain_text(
            "Retry the download"
        )
    else:
        with page.expect_download() as downloaded:
            emit(
                page,
                "compliance.export",
                {
                    **request,
                    "chunk_count": 256,
                    "mime": "text/html",
                    "filename": "large.html",
                },
            )
        assert downloaded.value.path().stat().st_size == 16 * 1024 * 1024
    expect(button).to_be_enabled()


@pytest.mark.parametrize("failure", ["missing", "duplicate", "out_of_order", "timeout"])
def test_incomplete_export_never_downloads_partial_evidence(dashboard, failure):
    page = dashboard
    page.clock.install()
    _show_record(page)
    button = page.locator("#compliance-export-html")
    button.click()
    request = last_request(page, "compliance.export")
    chunks = "compliance.export.chunk"
    part = {**request, "index": 0, "body": "partial report"}
    downloads = []
    page.on("download", lambda item: downloads.append(item))
    emit(page, chunks, part)
    if failure == "duplicate":
        emit(page, chunks, part)
    elif failure == "out_of_order":
        emit(page, chunks, {**part, "index": 2})
    elif failure == "timeout":
        page.clock.fast_forward(31_000)
    emit(
        page,
        "compliance.export",
        {**request, "chunk_count": 2, "mime": "text/html", "filename": "report.html"},
    )
    expect(page.locator("#compliance-export-status")).to_contain_text(
        "Retry the download"
    )
    expect(button).to_be_enabled()
    assert not downloads
    button.click()
    retry = last_request(page, "compliance.export")
    emit(page, chunks, {**part, "index": 1})
    with page.expect_download() as downloaded:
        emit(
            page,
            "compliance.export",
            {
                **retry,
                "body": "complete",
                "mime": "text/html",
                "filename": "report.html",
            },
        )
    assert downloaded.value.path().read_text() == "complete"


@pytest.mark.parametrize("transition", ["disconnect", "switch_run"])
def test_pending_download_is_discarded_when_leaving_a_run(dashboard, transition):
    page = dashboard
    record = _show_record(page)
    page.locator("#compliance-run-details > summary").click()
    page.locator("#compliance-export-json").click()
    request = last_request(page, "compliance.export")
    emit(page, "compliance.export.chunk", {**request, "index": 0, "body": "partial"})
    if transition == "disconnect":
        page.evaluate("window.testSocket.close()")
    else:
        record["id"] = "b" * 32
        emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    downloads = []
    page.on("download", lambda download: downloads.append(download))
    emit(page, "compliance.export.chunk", {**request, "index": 1, "body": "late"})
    emit(
        page,
        "compliance.export",
        {
            **request,
            "chunk_count": 2,
            "mime": "application/json",
            "filename": "stale.json",
        },
    )
    if transition == "disconnect":
        expect(page.locator("#compliance-export-json")).to_be_disabled()
    else:
        expect(page.locator("#compliance-export-html")).to_be_enabled()
        expect(page.locator("#compliance-export-status")).to_be_empty()
    assert downloads == []


@pytest.mark.parametrize("width", [390, 1440])
def test_completed_assessment_prioritizes_counts_and_failures_with_editable_setup(
    dashboard: Page, tmp_path, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1000})
    open_compliance(page, configure=True)
    connect(page)
    record = saved_preview(page)
    record.update(status="attention", label="xccdf_example_profile_standard")
    record["request"].update(action="assess", baseline_id=None)
    record["request"]["scan"].update(
        profile="/workspace/benchmark.xml",
        openscap={
            "distribution": "Ubuntu",
            "version": "22.04",
            "profile_id": "xccdf_example_profile_standard",
            "sha256": "a" * 64,
        },
    )
    record["after"] = {
        "counts": {
            "passed": 23,
            "failed": 17,
            "error": 0,
            "skipped": 599,
            "waived": 0,
            "no_tests": 0,
        },
        "xccdf_counts": {
            "pass": 23,
            "fail": 17,
            "notapplicable": 5,
            "notselected": 594,
        },
        "controls_truncated": True,
    }
    record["controls"][0].update(
        control_id="xccdf_example_rule_passwd_permissions", after="failed"
    )
    record["controls"].append(
        {
            "profile": "accounts",
            "control_id": "passed-check",
            "title": "A passing check",
            "before": "unassessed",
            "after": "passed",
        }
    )
    emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]})
    assert not page.locator("#compliance-setup").evaluate("node => node.open")
    assert not page.locator("#compliance-run-details").evaluate("node => node.open")
    assert not page.locator("#compliance-history-details").evaluate("node => node.open")
    expect(page.locator("#compliance-setup-profile")).to_contain_text(
        "Ubuntu 22.04 / Standard"
    )
    expect(page.get_by_role("button", name="View fix guidance")).to_be_visible()
    assert page.locator("#compliance-metrics strong").all_text_contents() == [
        "40",
        "23",
        "17",
        "0",
    ]
    expect(page.locator("#compliance-coverage-note")).to_have_text(
        "5 not applicable · 594 outside this profile"
    )
    expect(page.locator("#compliance-control-filter")).to_have_value("failed")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    assert page.locator(".compliance-controls th:visible").all_text_contents() == [
        "Check",
        "Severity",
        "Result",
    ]
    expect(page.locator("#compliance-controls")).not_to_contain_text("xccdf_example")
    button = page.get_by_role("button", name="Protect account file", exact=True)
    button.click()
    request = last_request(page, "compliance.control")
    assert request["control_id"] == "xccdf_example_rule_passwd_permissions"
    _reply_control(
        page,
        request,
        control={
            "notice": "Current assessment evidence",
            "before": {"status": "unassessed", "tests": []},
            "after": {"status": "failed", "tests": []},
        },
    )
    expect(page.locator("#compliance-control-drawer")).to_contain_text("Result: failed")
    expect(page.locator("#compliance-control-drawer")).not_to_contain_text(
        "After: unassessed"
    )
    expect(page.locator("#compliance-control-profile")).to_contain_text(
        request["control_id"]
    )
    page.keyboard.press("Escape")
    page.locator("#compliance-control-filter").select_option("all")
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    expect(page.locator("#compliance-control-filter")).to_have_value("all")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(
        path=str(tmp_path / f"compact-compliance-{width}.png"), full_page=True
    )
    page.locator("#compliance-setup > summary").click()
    expect(page.locator('[name="scap_datastream"]')).to_have_value(
        "/workspace/benchmark.xml"
    )
    settings = record["request"]["scan"]["openscap"]
    expect(page.get_by_label("Datastream SHA-256")).to_have_value(settings["sha256"])
    expect(page.get_by_label("XCCDF profile", exact=True)).to_have_value(
        settings["profile_id"]
    )
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_visible()
    expect(page.locator('[data-compliance-action="preview"]')).to_be_hidden()
    expect(page.get_by_role("button", name="Apply fixes", exact=True)).to_be_hidden()
    assert not page.evaluate(
        "window.testSocket.sent.some(message => message.type === 'compliance.run')"
    )


def test_reassessment_distinguishes_latest_result_from_a_previous_pass(dashboard):
    page = dashboard
    record = _show_record(page)
    record["status"] = "failed"
    record["request"].update(action="assess", assessment_of="b" * 32)
    record["before"] = {"counts": {"passed": 1, "failed": 0}}
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    expect(page.locator("#compliance-metrics")).to_be_hidden()
    filter_outcome = page.locator("#compliance-control-filter")
    filter_outcome.select_option("passed")
    expect(page.locator("#compliance-controls tr")).to_have_count(0)
    filter_outcome.select_option("unassessed")
    check = page.get_by_role("button", name="Check passed", exact=True)
    expect(check.locator("xpath=ancestor::tr")).to_contain_text("unassessed")
    check.click()
    request = last_request(page, "compliance.control")
    _reply_control(
        page,
        request,
        control={
            "notice": "Saved evidence",
            "before": {"status": "passed", "tests": []},
            "after": {"status": "unassessed", "tests": []},
        },
    )
    drawer = page.locator("#compliance-control-drawer")
    expect(drawer).to_contain_text("Result: unassessed")
    expect(drawer).to_contain_text("Previous: passed")


def test_saved_apply_uses_verification_outcomes_when_available(dashboard):
    page = dashboard
    record = _show_record(page)
    record["request"]["action"] = "apply"
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    outcome = page.locator("#compliance-control-filter")
    outcome.select_option("passed")
    check = page.get_by_role("button", name="Check passed", exact=True)
    expect(check).to_be_visible()

    record["after"] = {"counts": {"passed": 0, "failed": 0}}
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    outcome.select_option("passed")
    expect(check).to_have_count(0)
    outcome.select_option("unassessed")
    expect(check.locator("xpath=ancestor::tr")).to_contain_text("unassessed")


def _show_complete_record(page, tmp_path, *, verified_changes=False):
    open_compliance(page, configure=True)
    connect(page)
    record = (
        _create_mock_verified_changes(tmp_path)
        if verified_changes
        else _create_mock_large_record(tmp_path)
    )
    record["request"]["scan"]["host"] = "example.com"
    record["label"] = "Linux security assessment"
    record["controls"] = record["before"]["controls"]

    def respond(request):
        try:
            return {
                **request,
                **browse_controls(
                    tmp_path, record, ControlQuery.model_validate(request["query"])
                ),
            }
        except ValueError as exc:
            return {**request, "detail": str(exc)}

    page.expose_function("browseSavedControls", respond)
    page.evaluate("""() => {
      const send = window.testSocket.send.bind(window.testSocket);
      window.testSocket.send = data => {
        send(data);
        const request = JSON.parse(data);
        if (request.type === 'compliance.controls') window.browseSavedControls(request).then(payload =>
          window.testSocket.emit({type: 'compliance.controls', payload}));
      };
    }""")
    emit(page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]})
    return record


@pytest.mark.parametrize("width", [390, 1366])
def test_new_failures_shortcut_uses_both_verified_reports(dashboard, tmp_path, width):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    record = _show_complete_record(page, tmp_path, verified_changes=True)
    shortcut = page.get_by_role("button", name="Review 2 new failures")
    expect(shortcut).to_be_visible()
    page.locator("#compliance-control-search").fill("No such check")
    page.locator("#compliance-control-impact").select_option("low")
    expect(page.locator("#compliance-filter-notice")).to_contain_text("No checks match")
    shortcut.click()
    expect(page.locator("#compliance-control-filter")).to_have_value("new_failure")
    expect(page.locator("#compliance-control-impact")).to_have_value("all")
    expect(page.locator("#compliance-control-search")).to_have_value("")
    rows = page.locator("#compliance-controls tr")
    expect(rows).to_have_count(2)
    expect(rows.first).to_be_in_viewport()
    expect(rows.filter(has_text="control-268")).to_contain_text("passed")
    expect(rows.filter(has_text="control-274")).to_contain_text("skipped")
    if width == 390:
        cells = rows.first.locator("td")
        assert cells.first.bounding_box()["width"] >= 300
        assert cells.nth(2).bounding_box()["y"] > cells.first.bounding_box()["y"]
        expect(cells.nth(2)).to_have_attribute("data-label", "Before")
        expect(cells.nth(3)).to_have_attribute("data-label", "After")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not sent(page, "compliance.run")
    Path(record["before"]["report_artifact"]).write_text("changed")
    page.locator("#compliance-control-search").fill("control")
    expect(page.locator("#compliance-filter-notice")).to_contain_text("SHA-256")
    expect(shortcut).to_be_hidden()
    expect(rows).to_have_count(0)


@pytest.mark.parametrize(
    "width,theme", [(390, "light"), (390, "dark"), (1440, "light"), (1440, "dark")]
)
def test_complete_browser_pages_searches_and_filters_original_evidence(
    dashboard, tmp_path, width, theme
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1440 if width > 760 else 1100})
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    _show_complete_record(page, tmp_path)
    expect(page.locator("#compliance-page-summary")).to_contain_text("275 total")
    page.locator("#compliance-control-filter").select_option("all")
    page.locator("#compliance-page-size").select_option("25")
    page.locator("#compliance-control-sort").select_option("control_id")
    expect(page.locator("#compliance-page-summary")).to_have_text(
        "1–25 of 275 matching checks · 275 total"
    )
    page.locator("#compliance-page-next").click()
    expect(page.locator("#compliance-page-number")).to_have_text("Page 2 of 11")
    expect(page.locator("#compliance-controls")).to_contain_text("control-025")
    table = page.locator(".compliance-table-wrap")
    table.evaluate("node => node.scrollTop = node.scrollHeight")
    assert table.evaluate("node => node.scrollTop > 0")
    assert (
        abs(
            page.locator(".compliance-controls th").first.bounding_box()["y"]
            - table.bounding_box()["y"]
        )
        <= 2
    )
    page.locator("#compliance-control-search").fill("SSH")
    expect(page.locator("#compliance-page-summary")).to_have_text(
        "1–6 of 6 matching checks · 275 total"
    )
    expect(page.locator("#compliance-controls")).to_contain_text("control-274")
    expect(page.locator("#compliance-page-previous")).to_be_disabled()
    expect(page.locator("#compliance-page-next")).to_be_disabled()
    assert not page.evaluate(
        "window.testSocket.sent.some(message => message.type === 'compliance.run')"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#compliance-control-search").evaluate("node => node.blur()")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(
        path=str(tmp_path / f"compliance-full-browser-{width}-{theme}.png"),
        full_page=True,
    )
    page.locator("#compliance-control-impact").select_option("high")
    expect(page.locator("#compliance-controls tr")).to_have_count(3)
    page.locator("#compliance-control-filter").select_option("failed")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    page.locator("#compliance-controls-clear").click()
    expect(page.locator("#compliance-control-search")).to_have_value("")
    expect(page.locator("#compliance-control-impact")).to_have_value("all")
    expect(page.locator("#compliance-page-summary")).to_have_text(
        "1–25 of 275 matching checks · 275 total"
    )


def test_complete_browser_reports_changed_evidence_and_retries(dashboard, tmp_path):
    page = dashboard
    record = _show_complete_record(page, tmp_path)
    expect(page.locator("#compliance-page-summary")).to_contain_text("275 total")
    path = Path(record["before"]["report_artifact"])
    original = path.read_bytes()
    saved_check = record["controls"][0]
    page.locator("#compliance-control-filter").select_option("all")
    path.write_text("changed")
    page.locator("#compliance-control-search").fill(saved_check["control_id"])
    notice = page.locator("#compliance-filter-notice")
    expect(notice).to_contain_text("SHA-256")
    expect(notice).to_contain_text("from the saved summary")
    expect(page.locator("#compliance-controls tr")).to_have_count(1)
    expect(page.locator("#compliance-controls")).to_contain_text(saved_check["title"])
    expect(page.locator("#compliance-page-next")).to_be_disabled()
    path.write_bytes(original)
    page.locator("#compliance-controls-retry").click()
    expect(page.get_by_role("region", name="Control outcomes")).to_be_focused()
    expect(page.locator("#compliance-page-summary")).to_contain_text(
        "1 matching checks"
    )


def test_outcome_count_shortcut_clears_search_and_impact(dashboard, tmp_path):
    page = dashboard
    _show_complete_record(page, tmp_path)
    search = page.locator("#compliance-control-search")
    impact = page.locator("#compliance-control-impact")
    search.fill("SSH")
    impact.select_option("high")
    page.get_by_role("button", name="Show failed checks").click()
    expect(search).to_have_value("")
    expect(impact).to_have_value("all")
    expect(page.locator("#compliance-page-summary")).to_contain_text(
        "92 matching checks"
    )


def test_control_table_retries_while_verification_is_being_saved(dashboard):
    page = dashboard
    record = _show_record(page)
    record["request"]["action"] = "apply"
    record["before"] = {
        "report_artifact": "/workspace/before.json",
        "report_sha256": "a" * 64,
        "counts": {"failed": 2},
    }
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    before = last_request(page, "compliance.controls")
    assert before["report_hashes"] == ["a" * 64, None]

    record["after"] = {
        "report_artifact": "/workspace/after.json",
        "report_sha256": "b" * 64,
        "counts": {"failed": 1},
    }
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    emit(page, "compliance.controls", {**before, "controls": record["controls"]})
    page.wait_for_function(
        "window.testSocket.sent.filter(message => message.type === 'compliance.controls').length === 2"
    )
    first = last_request(page, "compliance.controls")
    assert first["report_hashes"] == ["a" * 64, "b" * 64]
    emit(
        page, "compliance.controls", {**first, "retry_after_ms": 10, "detail": "Saving"}
    )
    page.wait_for_function(
        "window.testSocket.sent.filter(message => message.type === 'compliance.controls').length === 3"
    )
    expect(page.locator("#compliance-controls tr")).to_have_count(0)
    retry = last_request(page, "compliance.controls")
    assert retry["request_id"] != first["request_id"]
    assert retry["report_hashes"] == first["report_hashes"]
    assert retry["query"] == first["query"]
    emit(
        page,
        "compliance.controls",
        {
            **retry,
            "controls": [{**record["controls"][0], "after": "failed"}],
            "total": 2,
            "matched": 1,
            "page": 1,
            "pages": 1,
            "page_size": 50,
        },
    )
    expect(page.locator("#compliance-page-summary")).to_contain_text(
        "1 matching checks"
    )
    expect(page.locator("#compliance-controls td:last-child")).to_have_text("failed")


def test_complete_browser_discards_old_search_and_run_responses(dashboard):
    page = dashboard
    record = _show_record(page)
    record["before"] = {
        "report_artifact": "/workspace/source.json",
        "report_sha256": "a" * 64,
    }
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    first = last_request(page, "compliance.controls")
    page.locator("#compliance-control-search").fill("new search")
    emit(
        page,
        "compliance.controls",
        {
            **first,
            "controls": [record["controls"][0]],
            "total": 275,
            "matched": 275,
            "page": 1,
            "pages": 6,
            "page_size": 50,
        },
    )
    page.wait_for_function(
        "window.testSocket.sent.filter(message => message.type === 'compliance.controls').length === 2"
    )
    expect(page.locator("#compliance-controls tr")).to_have_count(0)
    second = last_request(page, "compliance.controls")
    record["id"] = "b" * 32
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    emit(page, "compliance.controls", {**second, "detail": "stale failure"})
    expect(page.locator("#compliance-filter-notice")).not_to_contain_text(
        "stale failure"
    )


def test_complete_browser_disconnect_discards_pending_page(dashboard):
    page = dashboard
    record = _show_record(page)
    record["before"] = {
        "report_artifact": "/workspace/source.json",
        "report_sha256": "a" * 64,
    }
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    request = last_request(page, "compliance.controls")
    page.evaluate("window.testSocket.close()")
    emit(page, "compliance.controls", {**request, "detail": "stale failure"})
    expect(page.locator("#compliance-filter-notice")).to_contain_text("Connection lost")
    expect(page.locator("#compliance-page-next")).to_be_disabled()
    expect(page.locator("#compliance-run-review")).to_have_attribute(
        "aria-busy", "false"
    )


def test_results_keep_outcome_labels_distinct_and_show_impact_bands(dashboard):
    page = dashboard
    record = _show_record(page)
    record["controls"][1]["impact"] = 0.4
    record["controls"].extend(
        [
            {
                "profile": "accounts",
                "control_id": "zero-impact",
                "title": "Low impact check",
                "impact": 0,
                "before": "passed",
                "after": "unassessed",
            },
            {
                "profile": "accounts",
                "control_id": "unknown-impact",
                "title": "Unknown impact check",
                "impact": None,
                "before": "unassessed",
                "after": "unassessed",
            },
        ]
    )
    emit(page, "compliance.updated", {"context_id": "context-1", "run": record})
    for status in (
        "passed",
        "failed",
        "error",
        "skipped",
        "waived",
        "no_tests",
        "unassessed",
    ):
        badge = page.locator(
            f".compliance-outcome-{status} .compliance-status-badge"
        ).first
        expect(badge).to_have_text(status.replace("_", " "))
    expect(
        page.locator("#compliance-controls tr").first.locator(".compliance-impact")
    ).to_have_text("High · 0.7")
    expect(
        page.locator("#compliance-controls tr").nth(1).locator(".compliance-impact")
    ).to_have_text("Medium · 0.4")
    expect(
        page.locator("#compliance-controls tr").nth(6).locator(".compliance-impact")
    ).to_have_text("None · 0")
    expect(
        page.locator("#compliance-controls tr").nth(7).locator(".compliance-impact")
    ).to_have_text("Unknown")
    impact = page.locator("#compliance-control-impact")
    for band, count in (
        ("high", 1),
        ("medium", 5),
        ("low", 0),
        ("none", 1),
        ("unknown", 1),
    ):
        impact.select_option(band)
        cells = page.locator("#compliance-controls .compliance-impact")
        expect(cells).to_have_count(count)
        assert all(
            label.startswith(band.title()) for label in cells.all_text_contents()
        )


@pytest.mark.parametrize("width", [390, 1440])
def test_sticky_header_keeps_keyboard_focused_control_visible(
    dashboard, tmp_path, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1440})
    _show_complete_record(page, tmp_path)
    expect(page.locator("#compliance-page-summary")).to_contain_text("275 total")
    buttons = page.locator("#compliance-controls button")
    previous = buttons.nth(5)
    buttons.nth(6).focus()
    previous.evaluate("""node => {
      const table = node.closest('.compliance-table-wrap');
      table.scrollTop += node.getBoundingClientRect().top - table.getBoundingClientRect().top - 2;
    }""")
    page.keyboard.press("Shift+Tab")
    expect(previous).to_be_focused()
    header = page.locator(".compliance-controls th").first.bounding_box()
    focused = previous.bounding_box()
    assert focused["y"] >= header["y"] + header["height"]
