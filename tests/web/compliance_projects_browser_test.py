"""Catalog and URL preparation stay separate from target assessments."""

import re
import sys

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from kerkov.core.compliance.recommendation import BENCHMARKS, recommend_profile
from kerkov.core.compliance.scap_catalog import scap_preset
from tests.web.host_compliance_browser_test import (
    _create_mock_access,
    connect,
    emit,
    emit_access,
    open_compliance,
    saved_preview,
    show_failed_assessment,
)
from tests.web.resource_profile_browser_test import emit as emit_socket
from tests.web.resource_profile_browser_test import last_request, sent, snapshot

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX compliance fixtures"
)
URL = "https://github.com/dev-sec/linux-baseline"
COMMIT = "a" * 40


def _bind_mock_release(record):
    request = record["request"]
    preset = scap_preset(request["scap_preset_id"])
    record["plan"]["scap_source"] = preset.source()
    if preset.latest:
        assert "openscap" not in request["scan"]
        request["scan"]["openscap"] = {**preset.settings(), "sha256": "9" * 64}
        record["plan"]["scap_source"].update(
            release="0.1.83",
            datastream_sha256="9" * 64,
            archive_sha256="8" * 64,
            playbook_sha256="7" * 64,
        )


@pytest.mark.parametrize("width", [320, 390, 1024, 1440])
def test_benchmark_picker_starts_visible_and_filters_only_matching_profiles(
    dashboard: Page, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    goal = page.get_by_label("Benchmark", exact=True)
    expect(goal).to_be_visible()
    expect(goal).to_have_value("all")
    expect(goal.locator("option")).to_have_text(
        [
            "All profiles",
            *BENCHMARKS.values(),
            "Other profiles",
            "General Linux hardening",
        ]
    )
    assert page.locator(".compliance-profile-toolbar").evaluate(
        "el => el.scrollWidth <= el.clientWidth"
    )
    page.get_by_label("Search profiles").fill("no match")
    page.get_by_label("Profile source").select_option("local")
    for key, label in [("cis", "CIS"), ("stig", "STIG"), ("pci", "PCI DSS")]:
        goal.select_option(key)
        _expect_setup_action(page, "Find matching profile")
        expect(page.get_by_label("Search profiles")).to_have_value("")
        expect(page.get_by_label("Profile source")).to_have_value("all")
        names = page.locator(
            ".compliance-profile-library button.compliance-baseline:visible strong"
        ).all_text_contents()
        assert names and all(label in name for name in names)
        assert any(name.endswith("RHEL 10") for name in names)
        assert any("Ubuntu 24.04" in name for name in names)
        if key == "pci":
            assert "PCI DSS mapped (partial) · Ubuntu 24.04 LTS" in names
        assert not sent(page, "compliance.run")
    page.get_by_label("Sort profiles").select_option("os")
    page.get_by_label("Search profiles").fill("rhel 10")
    target = page.locator("#compliance-projects button:visible")
    expect(target).to_have_count(1)
    target.click()
    expect(goal).to_have_value("pci")
    _expect_setup_action(page, "Scan host")
    goal.select_option("stig")
    _expect_setup_action(page, "Find matching profile")
    expect(page.locator("#compliance-projects [aria-pressed=true]")).to_have_count(0)
    goal.select_option("other")
    expect(page.locator("#compliance-baselines button:visible").first).to_be_visible()
    expect(
        page.locator(".compliance-profile-library button[data-goal=stig]:visible")
    ).to_have_count(0)
    goal.select_option("cis")
    snapshot(page, [], context_id="next-engagement")
    expect(goal).to_have_value("all")
    assert not sent(page, "compliance.run")


@pytest.mark.parametrize("width", [390, 1024, 1440])
def test_sort_profiles_by_os_keeps_filters_and_numeric_release_order(
    dashboard: Page, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    open_compliance(page)
    filters = page.locator(".compliance-profile-filters")
    assert filters.evaluate("el => el.scrollWidth <= el.clientWidth")
    profiles = page.locator("#compliance-projects button:visible")
    names = profiles.locator("strong")
    default = names.all_text_contents()
    page.get_by_label("Sort profiles", exact=True).select_option("os")
    sorted_names = names.all_text_contents()
    assert sorted_names[0].endswith("AlmaLinux 9")
    assert sorted_names.index("CIS Level 1 Server · RHEL 9") < sorted_names.index(
        "CIS Level 1 Server · RHEL 10"
    )
    page.get_by_label("Search profiles", exact=True).fill("Debian")
    assert names.all_text_contents() == [
        "ANSSI BP-028 Intermediary · Debian 12",
        "CIS Level 1 Server · Debian 12",
        "CIS Level 2 Server · Debian 12",
        "PCI DSS mapped (partial) · Debian 12",
        "STIG mapped (partial) · Debian 12",
        "ANSSI BP-028 Intermediary · Debian 13",
        "CIS Level 1 Server · Debian 13",
        "CIS Level 2 Server · Debian 13",
        "PCI DSS mapped (partial) · Debian 13",
        "STIG mapped (partial) · Debian 13",
    ]
    profiles.last.click()
    page.get_by_label("Sort profiles", exact=True).select_option("name")
    expect(profiles.last).to_have_attribute("aria-pressed", "true")
    page.get_by_label("Search profiles", exact=True).clear()
    page.get_by_label("Sort profiles", exact=True).select_option("default")
    assert names.all_text_contents() == default
    assert not sent(page, "compliance.run")
    snapshot(page, [], context_id="next-engagement")
    expect(page.locator("#compliance-profile-name")).to_have_text(
        "Linux account protection"
    )
    expect(page.locator("#compliance-projects [aria-pressed=true]")).to_have_count(0)


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize(
    "scenario",
    [
        "run",
        "saved",
        "no eligible",
        "manual only",
        "no automatic candidates",
        "followup",
        "failed apply",
        "stop",
        "denied",
        "persistence",
        "different endpoint",
        "source",
        "extra rule",
        "unavailable",
    ],
)
def test_automatic_scap_continues_only_the_requested_preview(
    dashboard: Page, width, scenario
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    record = saved_preview(page)
    _recommend_linux(page, "cis", 10)
    page.get_by_role("button", name="Scan with recommended profile").click()

    def finish(result, stopped=False):
        message_id = last_request(page, "compliance.run")["message_id"]
        emit_socket(
            page,
            "compliance.updated",
            {"context_id": "context-1", "message_id": message_id, "run": result},
        )
        emit_socket(
            page,
            "user.message.complete",
            {"message_id": message_id, "stopped": stopped},
        )

    record.update(
        status="attention",
        request=last_request(page, "compliance.run")["workflow_request"],
        before={
            "counts": {"passed": 1, "failed": 2, "skipped": 749},
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "d" * 64,
            "xccdf_counts": {"fail": 2, "notapplicable": 58, "notselected": 691},
        },
    )
    _bind_mock_release(record)
    record["plan"]["scap_offline"] = scenario == "saved"
    if scenario == "no automatic candidates":
        record["before"]["has_automatic_candidates"] = False
    finish(record)
    card = page.get_by_role("article", name="Compliance assessment").last
    expect(card).to_contain_text("ComplianceAsCode · SCAP Security Guide 0.1.83")
    if scenario == "saved":
        expect(card).to_contain_text("verified cache, update unavailable")
    else:
        expect(card).not_to_contain_text("update unavailable")
    counts = page.locator(".compliance-chat-counts").last
    expect(counts).to_contain_text("58 not applicable")
    expect(counts).to_contain_text("691 outside this profile")
    expect(counts).not_to_contain_text("749 skipped")
    if scenario == "no automatic candidates":
        expect(
            page.get_by_role("button", name="Automatic fixes", exact=True)
        ).to_have_count(0)
        review = page.get_by_role("button", name="Review checks")
        expect(review).to_have_class(re.compile("inventory-primary"))
        expect(
            page.get_by_role("button", name="Choose individual fixes")
        ).to_be_visible()
        review.click()
        expect(page.locator("#compliance-result-automatic")).to_be_hidden()
        expect(page.locator("#compliance-result-preview")).to_be_visible()
        assert len(sent(page, "compliance.run")) == 2
        return
    if scenario == "saved":
        page.get_by_role("button", name="Review checks").click()
        expect(page.locator("#compliance-result-automatic")).to_be_visible()
        assert len(sent(page, "compliance.run")) == 2
    automatic = page.get_by_role("button", name="Automatic fixes", exact=True)
    expect(automatic).to_have_class(re.compile("inventory-primary"))
    expect(automatic).to_have_accessible_description(re.compile("Tool approvals"))
    assert automatic.evaluate(
        "el => el.getBoundingClientRect().left >= 0 && el.getBoundingClientRect().right <= innerWidth"
    )
    automatic.click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "preview" and request["scap_selection"] == "automatic"
    assert request["scap_fixes_of"] == record["id"] and not request["scap_rule_ids"]
    selected = [] if scenario in {"no eligible", "manual only"} else ["first"]
    if scenario == "extra rule":
        selected.append("other")
    preview = {
        **record,
        "id": "b" * 32,
        "status": "previewed",
        "request": {
            **request,
            "scap_selection": None,
            "scap_rule_ids": selected or None,
        },
        "plan": {
            "scap_source": record["plan"]["scap_source"],
            "files": {"playbook": "a" * 64, "inventory": "b" * 64},
            "remediation": {"check": True} if selected else None,
            "scap_fixes": {
                "selected": selected,
                "automatic": True,
                "source_sha256": "d" * 64,
                "available": [
                    {
                        "id": "first",
                        "title": "Install AIDE",
                        "automatic": bool(selected),
                        "tasks": ["Install AIDE"],
                    },
                    {
                        "id": "other",
                        "title": "Site login policy",
                        "automatic": False,
                        "tasks": ["Set policy"],
                    },
                ],
                "task_count": len(selected),
                "manual": [],
            },
        },
    }
    if scenario == "manual only":
        preview["plan"]["scap_fixes"]["available"] = []
    elif scenario == "stop":
        message_id = last_request(page, "compliance.run")["message_id"]
        emit_socket(
            page, "user.message.accepted", {"message_id": message_id, "stoppable": True}
        )
        page.locator("#stop-button").click()
        assert last_request(page, "user.message.stop")["message_id"] == message_id
    elif scenario == "denied":
        preview["status"] = "blocked"
    elif scenario == "persistence":
        preview["persistence_error"] = "Storage failed"
    elif scenario == "different endpoint":
        preview["request"]["scan"]["port"] += 1
    elif scenario == "source":
        preview["plan"]["scap_fixes"]["source_sha256"] = "e" * 64
    elif scenario == "unavailable":
        snapshot(page, [])
    finish(preview, stopped=scenario == "stop")
    if scenario in {"manual only", "no eligible"}:
        expect(page.get_by_text("All available fixes are included.")).to_have_count(0)
    if scenario not in ("run", "saved", "followup", "failed apply"):
        assert len(sent(page, "compliance.run")) == 3
        return
    assert len(sent(page, "compliance.run")) == 4
    apply = last_request(page, "compliance.run")["workflow_request"]
    assert apply["action"] == "apply" and apply["preview_id"] == preview["id"]
    assert apply["scap_rule_ids"] == ["first"] and not apply["scap_selection"]
    assert apply["scan"] == record["request"]["scan"]
    expect(page.get_by_role("button", name="Apply fixes", exact=True)).to_have_count(0)
    finish(
        {
            **preview,
            "id": "c" * 32,
            "request": apply,
            "status": "failed" if scenario == "failed apply" else "attention",
            "remediation": {
                "success": scenario != "failed apply",
                "log_artifact": "/workspace/artifacts/ansible.log",
            },
            "after": {
                **record["before"],
                "report_sha256": "f" * 64,
                "counts": {"passed": 2, "failed": 1, "error": 0},
            },
            "scap_followup": ["watch", "audit"] if scenario == "followup" else [],
        }
    )
    expect(page.get_by_role("button", name="View remediation results")).to_be_visible()
    assert len(sent(page, "compliance.run")) == 4
    if scenario == "failed apply":
        card = page.get_by_role("article", name="Compliance remediation").last
        expect(card.locator("button.inventory-primary:visible")).to_have_text(
            "View Ansible log"
        )
        expect(card).to_contain_text("Some changes may have taken effect")
        expect(card).to_contain_text("Follow-up assessment found 2 passed")
        card.get_by_role("button", name="View remediation results").click()
        metrics = page.locator("#compliance-metrics")
        expect(metrics).to_be_visible()
        expect(metrics.locator(".compliance-metric-passed strong")).to_have_text("2")
        expect(metrics.locator(".compliance-metric-failed strong")).to_have_text("1")
        assert len(sent(page, "compliance.run")) == 4
        return
    followup = page.get_by_role("button", name="Fix 2 newly applicable checks")
    if scenario != "followup":
        expect(followup).to_have_count(0)
        return
    expect(followup).to_have_class(re.compile("inventory-primary"))
    expect(followup).to_have_accessible_description(re.compile("Tool approvals"))
    followup.click()
    again = last_request(page, "compliance.run")["workflow_request"]
    assert again["action"] == "preview" and again["scap_selection"] == "automatic"
    assert again["scap_fixes_of"] == "c" * 32
    assert not again["scap_rule_ids"] and not again["preview_id"]
    assert again["scan"] == record["request"]["scan"]


def _ready(**updates):
    return {
        "url": URL,
        "commit": COMMIT,
        "name": "linux-baseline",
        "version": "2.11.0",
        "profile": "/cache/version-one/profile",
        "prepared_at": "2026-11-08T00:00:00Z",
        "dependencies": [],
        **updates,
    }


def _reply(page, type, **payload):
    request = last_request(page, type)
    emit_socket(
        page,
        type,
        {"context_id": "context-1", "request_id": request["request_id"], **payload},
    )


def _open(page, cached=False, configure=True):
    open_compliance(page, configure=configure)
    if configure:
        connect(page)
    else:
        emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[_ready()] if cached else [])
    page.locator('[data-compliance-project="devsec-linux"]').click()


def _expect_setup_action(page: Page, label: str) -> None:
    expect(
        page.locator("#compliance-setup button.inventory-primary:visible")
    ).to_have_text(label)


def _review_and_prepare(page: Page, url: str = URL):
    scan = page.get_by_role("button", name="Scan host", exact=True)
    prepare = page.get_by_role("button", name="Download & prepare", exact=True)
    expect(scan).to_be_hidden()
    expect(page.get_by_role("button", name="Checking profile…")).to_be_disabled()
    assert last_request(page, "compliance.project.validate")["url"] == url
    assert sent(page, "compliance.project.prepare") == []
    _reply(page, "compliance.project.validate", validated=_ready(url=url, ref="main"))
    expect(page.locator("#compliance-advanced")).to_be_hidden()
    detail = page.locator("#compliance-project-detail")
    expect(detail).to_be_visible()
    expect(detail).to_contain_text(url)
    expect(detail).to_contain_text(COMMIT)
    expect(scan).to_be_hidden()
    _expect_setup_action(page, "Download & prepare")
    assert sent(page, "compliance.project.prepare") == []
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    prepare.click()
    return last_request(page, "compliance.project.prepare")


def _preparation_result(page, request, *, success=True, error=None, stopped=False):
    emit_socket(
        page,
        "compliance.event",
        {
            "message_id": request["message_id"],
            "event_type": "tool.result",
            "payload": {
                "name": "compliance_profile",
                "success": success,
                "error": error,
            },
        },
    )
    emit(
        page,
        "user.message.complete",
        {"message_id": request["message_id"], "stopped": stopped},
    )


@pytest.mark.parametrize("width", [390, 1440])
def test_catalog_first_use_requires_explicit_preparation_before_assessment(
    dashboard: Page, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1000})
    _open(page, configure=False)
    expect(page.locator('[data-compliance-project="devsec-linux"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator("#compliance-profile-name")).to_have_text("Linux hardening")
    expect(page.locator("#compliance-customize")).to_have_attribute(
        "aria-expanded", "false"
    )
    request = _review_and_prepare(page)
    expect(page.locator("#compliance-project-status")).to_contain_text(
        "Downloading and preparing the project"
    )
    expect(page.locator("#compliance-project-detail")).to_contain_text(COMMIT)
    assert sent(page, "compliance.run") == []
    assert request["project_request"] == {
        "url": URL,
        "refresh": False,
        "commit": COMMIT,
    }
    assert "message" not in request
    emit(
        page,
        "approval.request",
        {
            "approval_id": "prepare",
            "tool": "compliance_profile",
            "params": {
                "action": "prepare",
                "url": URL,
                "refresh": False,
                "expected_commit": COMMIT,
            },
        },
    )
    expect(
        page.locator('[data-approval-id="prepare"] .activity-detail')
    ).to_contain_text(COMMIT)
    expect(
        page.locator('[data-approval-id="prepare"] .activity-detail')
    ).to_contain_text(URL)
    emit(
        page,
        "approval.resolved",
        {"approval_id": "prepare", "decision": "approve_once"},
    )
    _preparation_result(page, request)
    assert sent(page, "compliance.run") == []
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_hidden()
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    expect(page.locator("#compliance-project-status")).to_contain_text("reused until")
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    _expect_setup_action(page, "Automatic fixes")
    expect(page.locator('[data-compliance-action="preview"]')).to_be_disabled()
    expect(page.get_by_role("button", name="Apply fixes", exact=True)).to_be_hidden()
    expect(page.locator("#compliance-local-profile")).to_be_hidden()
    expect(page.locator('[name="bootstrap_python"]')).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert sent(page, "compliance.run") == []
    page.get_by_role("button", name="Scan host", exact=True).click()
    workflow = last_request(page, "compliance.run")["workflow_request"]
    assert workflow["action"] == "assess"
    assert workflow["scan"]["profile"] == _ready()["profile"]
    assert workflow["remediation"] is None
    assert workflow["bootstrap_python"] is False


@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize(
    "query, title, url",
    [
        (
            "24.04 ubuntu",
            "Ubuntu 24.04 STIG",
            "https://github.com/mitre/canonical-ubuntu-24.04-lts-stig-baseline",
        ),
        (
            "red hat 9 stig",
            "RHEL 9 STIG",
            "https://github.com/mitre/redhat-enterprise-linux-9-stig-baseline",
        ),
    ],
)
def test_search_finds_the_platform_and_prepares_the_selected_benchmark(
    dashboard: Page, width, query, title, url
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1000})
    open_compliance(page)
    for baseline in ("linux-accounts", "ssh-essentials"):
        button = page.locator(f'[data-compliance-baseline="{baseline}"]')
        expect(button.get_by_text("Debian / Ubuntu")).to_be_visible()
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[])
    page.get_by_role("searchbox", name="Search profiles").fill(query)
    match = page.locator("#compliance-projects button:visible")
    if title == "Ubuntu 24.04 STIG":
        expect(match).to_have_count(5)
        expect(
            match.filter(has_text="CIS Level 2 Server · Ubuntu 24.04 LTS")
        ).to_be_visible()
        expect(
            match.filter(has_text="PCI DSS mapped (partial) · Ubuntu 24.04 LTS")
        ).to_be_visible()
        expect(
            match.filter(has_text="CIS Level 1 Server · Ubuntu 24.04 LTS")
        ).to_be_visible()
        expect(match.filter(has_text="DISA STIG · Ubuntu 24.04 LTS")).to_be_visible()
    else:
        expect(match).to_have_count(2)
        expect(match.filter(has_text="DISA STIG · RHEL 9")).to_contain_text(
            "automatic fixes"
        )
        expect(match.filter(has_text="RHEL 9 STIG")).to_contain_text("Ansible-Lockdown")
    page.get_by_role("searchbox", name="Search profiles").fill(f"{query} mitre")
    expect(match).to_have_count(1)
    expect(match).to_contain_text(title)
    match.click()
    expect(page.locator("#compliance-profile-name")).to_have_text(title)
    expect(page.locator("#compliance-advanced")).to_be_hidden()
    request = _review_and_prepare(page, url)
    assert sent(page, "compliance.run") == []
    assert request["project_request"] == {
        "url": url,
        "commit": COMMIT,
        "refresh": False,
    }


@pytest.mark.parametrize(
    "width, major, query, title, profile",
    [
        (390, 9, "pci dss", "PCI DSS v4.0.1", "pci-dss"),
        (1440, 10, "pci dss", "PCI DSS v4.0.1", "pci-dss"),
        (390, 9, "cis level 1", "CIS Level 1 Server", "cis_server_l1"),
        (1440, 10, "cis level 1", "CIS Level 1 Server", "cis_server_l1"),
        (390, 10, "cis level 2", "CIS Level 2 Server", "cis"),
        (390, 9, "stig openscap", "DISA STIG", "stig"),
        (1440, 9, "stig openscap", "DISA STIG", "stig"),
        (390, 10, "stig", "DISA STIG", "stig"),
    ],
)
def test_catalog_profile_launches_openscap_without_manual_datastream_fields(
    dashboard: Page, width, major, query, title, profile
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 1000})
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    page.get_by_role("searchbox", name="Search profiles").fill(f"{query} rhel {major}")
    match = page.locator("#compliance-projects button:visible")
    expect(match).to_have_count(1)
    expect(match).to_contain_text(f"{title} · RHEL {major}")
    match.click()
    expect(page.locator("#compliance-project-status")).to_contain_text(
        "latest stable release"
    )
    expect(page.locator("#compliance-openscap")).to_be_hidden()
    expect(page.locator("#compliance-advanced")).to_be_hidden()
    page.get_by_role("button", name="Scan host", exact=True).click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "assess"
    assert (
        request["scap_preset_id"]
        == f"{profile.replace('_', '-')}-rhel{major}-ssg-latest"
    )
    assert request["scan"]["profile"] == f"ssg-rhel{major}-ds.xml"
    assert "openscap" not in request["scan"]
    assert request["remediation"] is None
    assert sent(page, "compliance.project.prepare") == []
    expect(page.get_by_role("article", name="Compliance assessment")).to_contain_text(
        f"{title} · RHEL {major}"
    )


def test_build_save_and_scan_custom_profile(dashboard: Page):
    page = dashboard
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[], custom_profiles=[])
    page.get_by_role("button", name="New profile").click()
    dialog = page.get_by_role("dialog", name="New profile")
    dialog.get_by_label("Profile name").fill("Web host checks")
    dialog.get_by_label("Check type", exact=True).select_option("file_mode")
    dialog.get_by_label("File path").fill("/etc/passwd")
    dialog.get_by_label("Octal mode").fill("0644")
    dialog.get_by_role("button", name="Add check").click()
    dialog.get_by_label("Check type", exact=True).nth(1).select_option(
        "package_installed"
    )
    dialog.get_by_label("Package name").fill("auditd")
    dialog.get_by_role("button", name="Save profile").click()
    draft = last_request(page, "compliance.custom.save")["draft"]
    assert draft == {
        "reference": None,
        "profile": {
            "name": "Web host checks",
            "checks": [
                {"kind": "file_mode", "target": "/etc/passwd", "expected": "0644"},
                {"kind": "package_installed", "target": "auditd", "expected": ""},
            ],
        },
    }
    entry = {**draft["profile"], "id": "c" * 32, "revision": "d" * 64}
    _reply(page, "compliance.custom.save", profile=entry)
    expect(page.get_by_role("group", name="My profiles")).to_be_visible()
    card = page.get_by_role("button", name="Web host checks 2 Linux checks")
    expect(card).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Edit Web host checks").click()
    expect(
        page.get_by_role("dialog", name="Edit profile").get_by_label("File path")
    ).to_have_value("/etc/passwd")
    page.get_by_role("button", name="Cancel", exact=True).click()
    page.get_by_role("button", name="Scan host", exact=True).click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "assess"
    assert request["custom_profile"] == {
        "id": entry["id"],
        "revision": entry["revision"],
    }
    assert request["scan"]["profile"] == entry["id"]
    assert request["remediation"] is None


def test_auto_recommends_a_verified_platform_and_waits_for_review(dashboard: Page):
    page = dashboard
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[])
    page.get_by_role("button", name="Recommend a profile", exact=True).click()
    page.get_by_label("Benchmark", exact=True).select_option("stig")
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Find matching profile", exact=True).click()
    detection = last_request(page, "compliance.run")
    assert detection["workflow_request"]["action"] == "recommend"
    assert detection["workflow_request"]["goal"] == "stig"
    assert detection["workflow_request"]["scan"]["port"] == 2222
    settings_status = page.locator("#compliance-settings-status")
    expect(settings_status).to_have_text("Reading the host Linux release…")
    emit_socket(
        page,
        "compliance.event",
        {
            "message_id": detection["message_id"],
            "event_type": "compliance.recommended",
            "payload": {
                "id": "mitre-ubuntu-2404-stig",
                "platform": "Ubuntu 24.04",
                "reason": "Verified Ubuntu 24.04 over SSH.",
            },
        },
    )
    emit(page, "user.message.complete", {"message_id": detection["message_id"]})
    recommendation = page.get_by_role("article", name="Compliance assessment")
    expect(recommendation).to_contain_text("Recommended profile · Ubuntu 24.04 STIG")
    expect(page.locator("#compliance-status")).to_have_text(
        "Recommended profile · Ubuntu 24.04 STIG"
    )
    expect(settings_status).not_to_contain_text("Reading the host Linux release")
    assert not sent(page, "compliance.project.validate")
    recommendation.get_by_role("button", name="Review recommended profile").click()
    expect(page.locator("#compliance-view")).to_be_visible()
    target = "https://github.com/mitre/canonical-ubuntu-24.04-lts-stig-baseline"
    prepare = _review_and_prepare(page, target)
    _preparation_result(page, prepare)
    _reply(page, "compliance.project.cached", url=target, project=_ready(url=target))
    assert len(sent(page, "compliance.run")) == 1
    page.get_by_role("button", name="Scan host", exact=True).click()
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "assess"
    assert request["scan"]["port"] == 2222
    assert request["remediation"] is None


def test_automatic_fixes_shows_profile_guidance_before_running(dashboard: Page):
    page = dashboard
    url = "https://github.com/mitre/redhat-enterprise-linux-9-stig-baseline"
    profile = _ready(url=url, name="RHEL 9 STIG")
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[profile])
    page.locator('[data-compliance-project="mitre-rhel-9-stig"]').click()
    _reply(page, "compliance.project.cached", url=url, project=profile)
    expect(
        page.locator("#compliance-setup button.inventory-primary:visible")
    ).to_have_text("Automatic fixes")
    notice = page.locator("#compliance-role-option")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("Compare the benchmark release")
    expect(notice).to_contain_text("check mode")
    assert not sent(page, "compliance.run")


def _opt_in_to_recommended_role(page: Page, cached: bool):
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[_ready()] if cached else [])
    page.get_by_role("button", name="Recommend a profile", exact=True).click()
    page.get_by_role("button", name="Find matching profile").click()
    request = last_request(page, "compliance.run")
    emit_socket(
        page,
        "compliance.event",
        {
            "message_id": request["message_id"],
            "event_type": "compliance.recommended",
            "payload": {
                "id": "devsec-linux",
                "platform": "RHEL 9",
                "reason": "Linux hardening matches this goal.",
            },
        },
    )
    emit(page, "user.message.complete", {"message_id": request["message_id"]})
    card = page.get_by_role("article", name="Compliance assessment")
    automatic = card.get_by_role("button", name="Automatic fixes", exact=True)
    review = card.get_by_role("button", name="Review recommended profile")
    expect(card.get_by_role("checkbox")).to_have_count(0)
    expect(card.locator("button.inventory-primary:visible")).to_have_text(
        "Automatic fixes"
    )
    expect(automatic).to_have_accessible_description(re.compile("interrupt access"))
    assert abs(automatic.bounding_box()["y"] - review.bounding_box()["y"]) < 2
    assert len(sent(page, "compliance.run")) == 1
    automatic.click()
    expect(page.locator("#conversation-view")).to_be_visible()
    return card


@pytest.mark.parametrize("cached", [True, False])
def test_auto_recommendation_stays_in_conversation_for_community_fixes(
    dashboard: Page, cached: bool
):
    page = dashboard
    card = _opt_in_to_recommended_role(page, cached)
    if not cached:
        _reply(page, "compliance.project.validate", validated=_ready(ref="main"))
        expect(card).to_contain_text(COMMIT)
        assert not sent(page, "compliance.project.prepare")
        card.get_by_role("button", name="Download, scan & fix automatically").click()
        prepare = last_request(page, "compliance.project.prepare")
        assert prepare["project_request"]["commit"] == COMMIT
        _preparation_result(page, prepare)
    assert len(sent(page, "compliance.run")) == 1
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    expect(page.locator("#conversation-view")).to_be_visible()
    expect(card).to_contain_text("Automatic fixes enabled")
    request = last_request(page, "compliance.run")["workflow_request"]
    assert request["action"] == "assess"
    assert request["scan"]["profile"] == _ready()["profile"]
    assert request["scan"]["port"] == 2222


def test_auto_does_not_scan_a_replaced_cached_revision(dashboard: Page):
    page = dashboard
    card = _opt_in_to_recommended_role(page, True)
    _reply(page, "compliance.project.cached", url=URL, project=_ready(commit="b" * 40))
    expect(card).to_contain_text("profile revision changed")
    assert len(sent(page, "compliance.run")) == 1


def test_stopped_profile_preparation_does_not_resume_auto(dashboard: Page):
    page = dashboard
    card = _opt_in_to_recommended_role(page, False)
    _reply(page, "compliance.project.validate", validated=_ready(ref="main"))
    card.get_by_role("button", name="Download, scan & fix automatically").click()
    prepare = last_request(page, "compliance.project.prepare")
    _preparation_result(page, prepare, stopped=True)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    expect(card).to_contain_text("Preparation stopped")
    assert len(sent(page, "compliance.run")) == 1


def _mock_pci_playbook():
    return {
        "id": "pci-dss-rhel9",
        "name": "PCI DSS v4.0.1 · RHEL 9",
        "publisher": "ComplianceAsCode",
        "platform": "RHEL 9",
        "scope": "Whole profile",
        "version": "0.1.82",
        "revision": "b" * 64,
        "url": "https://github.com/ComplianceAsCode/content/releases/tag/v0.1.82",
        "note": "Review the profile wide playbook.",
        "playbook": "/cache/rhel9-playbook-pci-dss.yml",
        "playbook_sha256": "c" * 64,
        "preview": "hosts: all",
        "preview_truncated": True,
    }


def _fix_import_reply(page, **payload):
    request = last_request(page, "compliance.project.prepare")
    assert request["project_request"] == {"fix_id": "pci-dss-rhel9"}
    emit_socket(
        page,
        "compliance.fix.import",
        {"context_id": "context-1", "request_id": request["message_id"], **payload},
    )
    emit(page, "user.message.complete", {"message_id": request["message_id"]})


def test_community_fix_library_import_opens_verified_review(dashboard: Page):
    page = dashboard
    page.set_viewport_size({"width": 390, "height": 1000})
    open_compliance(page)
    page.get_by_role("button", name="Community fixes", exact=True).click()
    dialog = page.get_by_role("dialog", name="Community fixes")
    _reply(page, "compliance.fixes", available=[])
    primary = dialog.locator("button.inventory-primary:visible")
    expect(primary).to_have_count(0)
    dialog.get_by_label("Benchmark family").select_option("PCI DSS")
    dialog.get_by_label("Search fixes").fill("rhel 9")
    fix = dialog.get_by_role("article", name="PCI DSS v4.0.1 · RHEL 9")
    expect(fix).to_contain_text("Whole profile")
    expect(dialog.get_by_role("article")).to_have_count(1)
    expect(primary).to_have_text("Import")
    fix.get_by_role("button", name="Import", exact=True).click()
    expect(dialog).to_be_hidden()
    _fix_import_reply(page, available=["pci-dss-rhel9"], fix=_mock_pci_playbook())
    expect(dialog.get_by_label("Playbook source")).to_have_text("hosts: all")
    expect(dialog.get_by_text("Playbook SHA-256")).to_be_visible()
    expect(primary).to_have_text("Back to fixes")
    assert sent(page, "compliance.fix.review") == []
    assert sent(page, "compliance.run") == []
    assert sent(page, "user.message") == []

    dialog.get_by_role("button", name="Back to fixes").click()
    dialog.get_by_label("Show").select_option("imported")
    expect(primary).to_have_text("Review playbook")
    fix.get_by_role("button", name="Review playbook").click()
    _reply(
        page,
        "compliance.fix.review",
        detail="The saved playbook changed. Import the source again.",
    )
    expect(dialog.get_by_label("Show")).to_have_value("all")
    expect(fix.get_by_role("button", name="Import", exact=True)).to_be_enabled()
    expect(primary).to_have_text("Import")


@pytest.mark.parametrize("related", [False, True])
def test_failed_community_scan_opens_evidence_review_directly(dashboard: Page, related):
    page = dashboard
    open_compliance(page, configure=True)
    connect(page)
    record = show_failed_assessment(page)
    record["label"] = "PCI DSS" if related else "CIS Linux"
    record["request"]["baseline_id"] = None
    record["request"]["scap_preset_id"] = (
        "pci-dss-rhel9-ssg-0.1.82" if related else None
    )
    record["request"]["scan"]["profile"] = "local-profile"
    if related:
        preset = scap_preset(record["request"]["scap_preset_id"])
        record["request"]["scan"]["sudo"] = False
        record["request"]["scan"]["profile"] = preset.filename
        record["request"]["scan"]["openscap"] = preset.settings()
    emit_socket(
        page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]}
    )
    page.get_by_role("button", name="View fix guidance", exact=True).click()
    card = page.get_by_role("article", name="Compliance fix review")
    expect(card).to_contain_text("example.com:2222")
    expect(page.locator("#conversation-view")).to_be_visible()
    request = last_request(page, "compliance.fix.plan")
    assert request["run_id"] == record["id"]
    _reply(
        page,
        "compliance.fix.plan",
        run_id=record["id"],
        failed=86,
        errors=24,
        checks=[
            {
                "title": "Protect a file",
                "control_id": "rule-1",
                "impact": None if related else 0.8,
                "severity": "high" if related else None,
                "guidance": "Use the publisher’s guidance.",
                "publisher_fix": True,
            }
        ],
    )
    expect(card).to_contain_text("86 failed checks · 24 assessment errors")
    expect(card).to_contain_text("Protect a file")
    expect(card).to_contain_text("high severity" if related else "high impact")
    card.get_by_text("Publisher remediation guidance").click()
    expect(card.get_by_text("Use the publisher’s guidance.")).to_be_visible()
    import_button = card.get_by_role("button", name="Import playbook for review")
    assert sent(page, "compliance.project.prepare") == []
    if related:
        expect(card).to_contain_text(
            "Scan with root or noninteractive sudo to use automatic or individual fixes."
        )
        expect(import_button).to_be_visible()
        import_button.click()
        expect(import_button).to_be_hidden()
        primary = card.locator("button.inventory-primary:visible")
        expect(primary).to_have_count(0)
        prepare = last_request(page, "compliance.project.prepare")
        emit_socket(
            page,
            "compliance.event",
            {
                "message_id": prepare["message_id"],
                "event_type": "tool.start",
                "payload": {"name": "compliance_profile"},
            },
        )
        expect(page.locator("#compliance-status")).not_to_have_text("Working…")
        _fix_import_reply(page, detail="The download failed. Try again.")
        expect(import_button).to_be_visible()
        expect(primary).to_have_text("Import playbook for review")
        import_button.click()
        assert len(sent(page, "compliance.project.prepare")) == 2
        _fix_import_reply(page, available=["pci-dss-rhel9"], fix=_mock_pci_playbook())
        expect(card.get_by_text("Playbook source")).to_be_visible()
        expect(primary).to_have_text("View failed checks")
        expect(page.get_by_role("dialog", name="Community fixes")).to_be_hidden()
    else:
        expect(import_button).to_have_count(0)
        assert sent(page, "compliance.fix.import") == []
        expect(card).to_contain_text("This profile has no paired playbook")
    assert sent(page, "compliance.run") == []
    assert sent(page, "user.message") == []
    expect(card.get_by_role("button", name="Apply fixes")).to_have_count(0)


def _recommend_linux(page, goal, major, *, distro="rhel", projects=None, scanner=True):
    _reply(page, "compliance.projects", projects=projects or [])
    page.get_by_label("Benchmark", exact=True).select_option(goal)
    _expect_setup_action(page, "Find matching profile")
    page.get_by_role("button", name="Find matching profile", exact=True).click()
    detection = last_request(page, "compliance.run")
    assert detection["workflow_request"]["goal"] == goal
    version = f"{major}.04" if distro == "ubuntu" else f"{major}.1"
    ready = "KERKOV_OSCAP_READY=1\n" if scanner else ""
    recommendation = recommend_profile(
        f"KERKOV_OS_RELEASE=Linux\n{ready}ID={distro}\nVERSION_ID={version}",
        goal,
    )
    emit_socket(
        page,
        "compliance.event",
        {
            "message_id": detection["message_id"],
            "event_type": "compliance.recommended",
            "payload": recommendation,
        },
    )
    emit(page, "user.message.complete", {"message_id": detection["message_id"]})
    return recommendation["id"]


def test_unmatched_recommendation_highlights_goal_and_clears_stale_status(
    dashboard: Page,
):
    page = dashboard
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[])
    page.get_by_role("button", name="Recommend a profile", exact=True).click()
    goal = page.get_by_label("Benchmark", exact=True)
    goal.select_option("pci")
    page.get_by_role("button", name="Find matching profile").click()
    request = last_request(page, "compliance.run")
    detail = "No PCI DSS v4.0.1 profile in the catalog matches Ubuntu 22.04."
    emit_socket(
        page,
        "compliance.event",
        {
            "message_id": request["message_id"],
            "event_type": "error",
            "payload": {"detail": detail, "code": "no_matching_profile"},
        },
    )
    emit(page, "user.message.complete", {"message_id": request["message_id"]})
    card = page.get_by_role("article", name="Compliance assessment")
    expect(card).to_contain_text(detail)
    review = card.locator("button.inventory-primary")
    expect(review).to_have_text("Review assessment setup")
    review.click()
    expect(goal).to_be_focused()
    expect(page.locator("#compliance-auto-goal.inventory-primary")).to_be_visible()
    expect(page.locator("#compliance-status")).to_have_text(detail)
    goal.select_option("stig")
    expect(page.locator("#compliance-status")).to_be_empty()
    _expect_setup_action(page, "Find matching profile")
    assert len(sent(page, "compliance.run")) == 1
    page.get_by_role("button", name="Find matching profile").click()
    retry = last_request(page, "compliance.run")["workflow_request"]
    assert retry["goal"] == "stig"
    assert retry["scan"] == request["workflow_request"]["scan"]


@pytest.mark.parametrize("outcome", ["ssh_error", "stopped", "rejected"])
def test_detection_failure_offers_retry_without_redirecting_to_goal(
    dashboard: Page, outcome: str
):
    page = dashboard
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _reply(page, "compliance.projects", projects=[])
    page.get_by_role("button", name="Recommend a profile", exact=True).click()
    retry = page.get_by_role("button", name="Find matching profile")
    retry.click()
    message_id = last_request(page, "compliance.run")["message_id"]
    if outcome == "ssh_error":
        emit_socket(
            page,
            "compliance.event",
            {
                "message_id": message_id,
                "event_type": "error",
                "payload": {"detail": "Could not read the host platform over SSH."},
            },
        )
    if outcome == "rejected":
        emit(
            page, "user.message.rejected", {"message_id": message_id, "detail": "Busy"}
        )
    else:
        emit(
            page,
            "user.message.complete",
            {"message_id": message_id, "stopped": outcome == "stopped"},
        )
    page.get_by_role("button", name="Review assessment setup").click()
    _expect_setup_action(page, "Find matching profile")
    expect(retry).to_be_focused()
    assert len(sent(page, "compliance.run")) == 1


def test_recommendation_cannot_scan_after_the_goal_changes(dashboard: Page):
    page = dashboard
    open_compliance(page)
    emit_access(page, [_create_mock_access()])
    _recommend_linux(page, "cis", 10)
    page.locator("#compliance-tab").click()
    page.get_by_label("Benchmark", exact=True).select_option("stig")
    page.locator("#conversation-tab").click()
    card = page.get_by_role("article", name="Compliance assessment")
    card.get_by_role("button", name="Scan with recommended profile").click()
    expect(card).to_contain_text("The benchmark changed")
    card.get_by_role("button", name="Review assessment setup").click()
    expect(page.get_by_label("Benchmark", exact=True)).to_have_value("stig")
    _expect_setup_action(page, "Find matching profile")
    assert len(sent(page, "compliance.run")) == 1


@pytest.mark.parametrize("preview", [False, True])
def test_same_datastream_wrong_profile_cannot_offer_fixes(dashboard: Page, preview):
    page = dashboard
    open_compliance(page, configure=True)
    connect(page)
    record = show_failed_assessment(page)
    cis = scap_preset("cis-server-l1-rhel10-ssg-0.1.82")
    stig = scap_preset("stig-rhel10-ssg-0.1.82")
    record["request"].update(baseline_id=None, scap_preset_id=cis.id)
    record["request"]["scan"].update(
        profile=cis.filename, openscap=stig.settings(), sudo=True
    )
    if preview:
        record["status"] = "previewed"
        record["request"].update(
            action="preview", scap_fixes_of="b" * 32, scap_rule_ids=["rule-1"]
        )
        record["plan"]["scap_fixes"] = {
            "selected": ["rule-1"],
            "available": [{"id": "rule-1", "title": "File permissions", "tasks": []}],
            "manual": [],
            "task_count": 1,
        }
    emit_socket(
        page, "compliance.snapshot", {"context_id": "context-1", "runs": [record]}
    )
    if preview:
        page.get_by_role("button", name="Open saved preview", exact=True).click()
        card = page.get_by_role("article", name="Compliance preview")
        expect(card).to_contain_text("does not match a catalog profile")
        expect(card.get_by_role("button", name="Apply fixes")).to_have_count(0)
        expect(card.get_by_text("Choose fixes", exact=True)).to_have_count(0)
    else:
        page.get_by_role("button", name="View fix guidance", exact=True).click()
        _reply(
            page,
            "compliance.fix.plan",
            run_id=record["id"],
            failed=1,
            errors=0,
            checks=[],
        )
        card = page.get_by_role("article", name="Compliance fix review")
        expect(card).to_contain_text("This profile has no paired playbook")
        expect(
            card.get_by_role("button", name="Import playbook for review")
        ).to_have_count(0)
    assert not sent(page, "compliance.run")


def test_fix_library_separates_stig_aligned_from_disa(dashboard: Page):
    open_compliance(dashboard)
    dashboard.get_by_role("button", name="Community fixes", exact=True).click()
    dialog = dashboard.get_by_role("dialog", name="Community fixes")
    _reply(dashboard, "compliance.fixes", available=[])
    family = dialog.get_by_label("Benchmark family")
    family.select_option("STIG-aligned")
    expect(dialog.get_by_role("article")).to_have_count(4)
    for platform in ("AlmaLinux 9", "AlmaLinux 10", "Rocky Linux 9", "Rocky Linux 10"):
        expect(
            dialog.get_by_role("article", name=f"STIG-aligned · {platform}", exact=True)
        ).to_be_visible()
    family.select_option("DISA STIG")
    expect(dialog.get_by_role("article", name="DISA STIG · RHEL 10")).to_be_visible()
    expect(dialog.get_by_role("article").filter(has_text="STIG-aligned")).to_have_count(
        0
    )


def test_fix_library_filters_each_rhel10_benchmark(dashboard: Page):
    page = dashboard
    open_compliance(page)
    page.get_by_role("button", name="Community fixes", exact=True).click()
    dialog = page.get_by_role("dialog", name="Community fixes")
    _reply(page, "compliance.fixes", available=[])
    dialog.get_by_label("Search fixes").fill("rhel 10")
    for family, title in (
        ("CIS", "CIS Level 1 Server"),
        ("DISA STIG", "DISA STIG"),
        ("PCI DSS", "PCI DSS v4.0.1"),
    ):
        dialog.get_by_label("Benchmark family").select_option(family)
        expect(dialog.get_by_role("article")).to_have_count(2 if family == "CIS" else 1)
        expect(dialog.get_by_role("article", name=f"{title} · RHEL 10")).to_be_visible()
        if family == "CIS":
            expect(
                dialog.get_by_role("article", name="CIS Level 2 Server · RHEL 10")
            ).to_be_visible()


def test_fix_library_distinguishes_cis_levels_on_rhel10(dashboard: Page):
    open_compliance(dashboard)
    dashboard.get_by_role("button", name="Community fixes", exact=True).click()
    dialog = dashboard.get_by_role("dialog", name="Community fixes")
    _reply(dashboard, "compliance.fixes", available=[])
    dialog.get_by_label("Search fixes").fill("rhel 10 level  1")
    expect(dialog.get_by_role("article")).to_have_count(1)
    expect(dialog.get_by_role("article")).to_contain_text(
        "CIS Level 1 Server · RHEL 10"
    )


def test_fix_library_excludes_whole_playbooks_for_partial_profiles(dashboard: Page):
    open_compliance(dashboard)
    dashboard.get_by_role("button", name="Community fixes", exact=True).click()
    dialog = dashboard.get_by_role("dialog", name="Community fixes")
    _reply(dashboard, "compliance.fixes", available=[])
    expect(
        dialog.get_by_role("article", name="CIS Level 1 Server · Debian 12")
    ).to_be_visible()
    expect(
        dialog.get_by_role("article").filter(has_text="mapped (partial)")
    ).to_have_count(0)
    dialog.get_by_label("Benchmark family").select_option("PCI DSS")
    for platform in ("Debian", "Ubuntu"):
        dialog.get_by_label("Search fixes").fill(platform)
        expect(dialog.get_by_text("No fixes match these filters.")).to_be_visible()


@pytest.mark.parametrize(
    "goal, distro, major, profile",
    [
        ("cis", "rhel", 9, "cis_server_l1"),
        ("cis", "rhel", 10, "cis_server_l1"),
        ("nist", "rhel", 10, "cui"),
        ("hipaa", "almalinux", 10, "hipaa"),
        ("cis_l2", "ubuntu", 24, "cis_level2_server"),
        ("e8", "rocky", 10, "e8"),
        ("bsi", "rhel", 9, "bsi"),
        ("anssi", "debian", 13, "anssi_bp28_intermediary"),
        ("iec", "rocky", 9, "iec_62443_sl2"),
        ("stig", "rhel", 9, "stig"),
        ("stig", "rhel", 10, "stig"),
        ("pci", "rhel", 9, "pci-dss"),
        ("pci", "rhel", 10, "pci-dss"),
        ("cis", "ubuntu", 24, "cis_level1_server"),
        ("stig", "ubuntu", 24, "stig"),
        ("cis", "debian", 12, "cis_level1_server"),
        ("cis", "debian", 13, "cis_level1_server"),
        ("cis", "almalinux", 9, "cis_server_l1"),
        ("pci", "almalinux", 9, "pci-dss"),
        ("stig", "almalinux", 9, "stig"),
        ("stig", "almalinux", 10, "stig"),
        ("pci", "almalinux", 10, "pci-dss"),
        ("stig", "rocky", 9, "stig"),
        ("pci", "rocky", 9, "pci-dss"),
        ("stig", "rocky", 10, "stig"),
        ("pci", "rocky", 10, "pci-dss"),
        ("stig", "debian", 12, "stig_mapped"),
        ("stig", "debian", 13, "stig_mapped"),
        ("pci", "debian", 12, "pci_dss_mapped"),
        ("pci", "debian", 13, "pci_dss_mapped"),
        ("pci", "ubuntu", 24, "pci_dss_mapped"),
    ],
)
def test_scap_individual_fixes_require_selection_to_apply(
    dashboard: Page, goal, distro, major, profile
):
    page = dashboard
    entries, _ = open_compliance(page)
    emit_access(page, [_create_mock_access()])
    assessment = saved_preview(page)
    preset_id = _recommend_linux(page, goal, major, distro=distro)
    preset = scap_preset(preset_id)
    publisher = "kerkov" if profile.endswith("_mapped") else "ssgproject.content"
    assert preset.profile_id == f"xccdf_org.{publisher}_profile_{profile}"
    assert preset.major == major
    assert preset.os_id == distro
    card = page.get_by_role("article", name="Compliance assessment").last
    expect(card).to_contain_text(preset.name)
    if preset.mapping:
        expect(card).to_contain_text("Partial coverage.")
        expect(card).to_contain_text(preset.description)
    action = card.locator("button.inventory-primary:visible")
    expect(action).to_have_text("Scan with recommended profile")
    action.click()
    if preset.mapping:
        expect(page.locator("#compliance-project-detail")).to_contain_text(
            preset.description
        )
    scan = last_request(page, "compliance.run")
    request = scan["workflow_request"]
    assert request["action"] == "assess"
    assert request["scap_preset_id"] == preset.id
    if preset.latest:
        assert "openscap" not in request["scan"]
    else:
        assert request["scan"]["openscap"] == preset.settings()
    assert request["scan"]["profile"] == preset.filename
    assessment.update(
        label=preset.name,
        status="attention",
        request=request,
        before={
            "counts": {"passed": 3, "failed": 2},
            "engine": "openscap",
            "evidence_status": "scanned",
            "report_sha256": "f" * 64,
            "xccdf_counts": {"fail": 2},
        },
    )

    _bind_mock_release(assessment)

    def complete(run, message_id):
        emit_socket(
            page,
            "compliance.updated",
            {
                "context_id": "context-1",
                "message_id": message_id,
                "run": run,
            },
        )
        emit_socket(page, "user.message.complete", {"message_id": message_id})

    complete(assessment, scan["message_id"])
    expect(action).to_have_text("Automatic fixes")
    expect(card.get_by_role("button", name="Review checks")).to_be_visible()
    card.get_by_role("button", name="Choose individual fixes").click()
    launch = last_request(page, "compliance.run")
    auto_request = launch["workflow_request"]
    assert not auto_request.get("scap_selection")
    assert auto_request["scap_fixes_of"] == assessment["id"]
    assert auto_request["scap_preset_id"] == preset.id
    assert auto_request["scan"] == request["scan"]
    assert auto_request["scap_rule_ids"] is None
    assert auto_request["scan"]["port"] == 2222
    auto = {
        **assessment,
        "id": "b" * 32,
        "status": "previewed",
        "request": auto_request,
        "plan": {
            "scap_source": assessment["plan"]["scap_source"],
            "scap_fixes": {
                "selected": ["rule-1", "rule-2"],
                "modules": {"ansible.posix.sysctl": {"version": "2.1.0"}},
                "available": [
                    {
                        "id": "rule-1",
                        "title": "Protect configuration file",
                        "tasks": ["Set file permissions"],
                    },
                    {
                        "id": "rule-2",
                        "title": "Set audit policy",
                        "tasks": ["Enable auditing"],
                    },
                ],
                "manual": [
                    {
                        "id": "rule-3",
                        "title": "Disable root SSH",
                        "reason": "SSH connection uses root",
                    }
                ],
                "task_count": 2,
            },
        },
    }

    complete(auto, launch["message_id"])
    card = page.get_by_role("article", name="Compliance preview").last
    expect(card).to_contain_text("Available fixes · 2 failed checks")
    card.get_by_text("Planned changes", exact=True).click()
    expect(
        card.get_by_text("Pinned Ansible modules · ansible.posix.sysctl 2.1.0")
    ).to_be_visible()
    expect(card.get_by_role("button", name="Apply fixes")).to_have_count(0)
    expect(card.get_by_text("Choose fixes", exact=True)).to_be_visible()
    picker = card.get_by_role("group", name="Select checks to fix")
    expect(card.locator(".inventory-primary")).to_contain_text("Select checks to fix")
    expect(card.get_by_role("button", name="Preview selected fixes")).to_have_count(0)
    card.get_by_text("Choose fixes", exact=True).click()
    card.get_by_role("button", name="View preview evidence").click()
    reopen = page.locator("#compliance-view .inventory-primary:visible")
    expect(reopen).to_have_text("Open saved preview")
    reopen.click()
    expect(picker).to_be_visible()
    assert len(sent(page, "compliance.run")) == 3
    checkbox = card.get_by_role("checkbox", name="Protect configuration file")
    search = picker.get_by_role("searchbox", name="Filter checks to fix")
    search.fill("RULE-1")
    expect(picker.get_by_role("checkbox")).to_have_count(1)
    checkbox.check()
    search.fill("audit policy")
    expect(checkbox).to_have_count(0)
    expect(picker).to_contain_text("1 of 2 shown · 1 selected (1 outside filter)")
    search.fill("no such check")
    expect(picker).to_contain_text("No matching checks · 1 selected (1 outside filter)")
    expect(card.locator(".inventory-primary")).to_have_text("Preview selected fixes")
    search.clear()
    expect(checkbox).to_be_checked()
    checkbox.uncheck()
    expect(card.locator(".inventory-primary")).to_contain_text("Select checks to fix")
    checkbox.check()
    preview_selected = card.get_by_role("button", name="Preview selected fixes")
    snapshot(page, [])
    preview_selected.click()
    expect(card).to_contain_text("The saved host is unavailable")
    assert len(sent(page, "compliance.run")) == 3
    snapshot(page, entries)
    preview_selected.click()
    launch = last_request(page, "compliance.run")
    assert launch["workflow_request"]["scap_rule_ids"] == ["rule-1"]
    assert launch["workflow_request"]["scap_fixes_of"] == assessment["id"]
    subset = {
        **auto,
        "id": "c" * 32,
        "request": launch["workflow_request"],
        "plan": {
            "scap_source": assessment["plan"]["scap_source"],
            "scap_fixes": {
                **auto["plan"]["scap_fixes"],
                "selected": ["rule-1"],
                "modules": {},
                "task_count": 1,
            },
        },
    }
    complete(subset, launch["message_id"])
    history = page.locator("#compliance-history")
    expect(history).to_contain_text(f"Choose fixes · {auto['id'][:8]}")
    expect(history).to_contain_text(f"1 selected · {subset['id'][:8]}")
    card = page.get_by_role("article", name="Compliance preview").last
    expect(card).to_contain_text("Selected fixes · 1 failed check")
    expect(card.locator("button.inventory-primary:visible")).to_have_text("Apply fixes")
    card.get_by_role("button", name="Apply fixes").click()
    apply = last_request(page, "compliance.run")["workflow_request"]
    assert apply["preview_id"] == subset["id"]
    assert apply["scap_fixes_of"] == assessment["id"]
    assert apply["scap_rule_ids"] == ["rule-1"]
    assert apply["scap_preset_id"] == preset.id
    assert apply["scan"] == request["scan"]
    assert apply["scan"]["port"] == 2222
    complete(
        {
            **subset,
            "id": "d" * 32,
            "request": apply,
            "status": "attention",
            "detail": "Review the remaining checks.",
            "after": {"counts": {"passed": 4, "failed": 2, "error": 0}},
            "scap_verification": [
                "Selected checks · 1 passed, 0 still failed, 0 unconfirmed.",
                "rule-1 · fail → pass",
                "New failures · 1",
                "socket_disabled · notapplicable → fail",
            ],
            "remediation": {"check": False, "totals": {"changed": 1}},
        },
        last_request(page, "compliance.run")["message_id"],
    )
    remediation = page.get_by_role("article", name="Compliance remediation")
    expect(remediation).to_contain_text(preset.name)
    expect(remediation).to_contain_text("Failed checks · 2 before, 2 after.")
    expect(remediation).to_contain_text("rule-1 · fail → pass")
    expect(remediation).to_contain_text("socket_disabled · notapplicable → fail")
    remediation.get_by_role("button", name="View remediation results").click()
    expect(page.locator("#compliance-run-detail")).to_contain_text("New failures · 1")


@pytest.mark.parametrize("outcome", ["denied", "stopped", "replaced"])
def test_community_scan_stops_when_approved_preparation_cannot_be_used(
    dashboard, outcome
):
    page = dashboard
    _open(page, configure=False)
    request = _review_and_prepare(page)
    _preparation_result(
        page,
        request,
        success=outcome == "replaced",
        error="Project preparation was denied." if outcome == "denied" else None,
        stopped=outcome == "stopped",
    )
    _reply(page, "compliance.project.cached", url=URL, project=_ready(commit="b" * 40))
    assert sent(page, "compliance.run") == []
    expected = {
        "denied": "denied",
        "stopped": "stopped",
        "replaced": "revision changed",
    }
    expect(page.locator("#compliance-project-status")).to_contain_text(
        expected[outcome]
    )
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_hidden()
    expect(page.get_by_role("button", name="Check profile again")).to_be_enabled()
    _expect_setup_action(page, "Check profile again")
    assert not page.locator('#compliance-form [name="profile"]').input_value()
    if outcome == "replaced":
        page.get_by_role("button", name="Check profile again").click()
        _reply(page, "compliance.project.validate", validated=_ready(ref="main"))
        expect(page.locator("#compliance-project-detail")).to_contain_text(COMMIT)
        assert sent(page, "compliance.project.prepare") == [request]
        _expect_setup_action(page, "Replace cached profile")
        page.get_by_role("button", name="Replace cached profile").click()
        replacement = last_request(page, "compliance.project.prepare")
        assert replacement["project_request"] == {
            "url": URL,
            "refresh": True,
            "commit": COMMIT,
        }
        _preparation_result(page, replacement)
        scan = page.get_by_role("button", name="Scan host", exact=True)
        expect(scan).to_be_hidden()
        _reply(page, "compliance.project.cached", url=URL, project=_ready())
        expect(scan).to_be_enabled()
        assert not sent(page, "compliance.run")


def test_validation_error_can_be_retried_before_preparing(dashboard: Page):
    page = dashboard
    _open(page, configure=False)
    _reply(page, "compliance.project.validate", detail="Repository unavailable.")
    expect(page.locator("#compliance-project-status")).to_contain_text(
        "Repository unavailable."
    )
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Check profile again").click()
    assert len(sent(page, "compliance.project.validate")) == 2
    request = _review_and_prepare(page)
    assert request["project_request"]["commit"] == COMMIT
    assert not sent(page, "compliance.run")


def test_missing_cached_copy_offers_source_check_before_download(dashboard: Page):
    page = dashboard
    _open(page, cached=True, configure=False)
    _reply(page, "compliance.project.cached", url=URL, project=None)
    expect(page.locator("#compliance-project-status")).to_contain_text(
        "Check profile again"
    )
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    expect(page.get_by_role("button", name="Scan host", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Check profile again").click()
    _review_and_prepare(page)
    assert not sent(page, "compliance.run")


def test_community_scan_looks_up_missing_access_only_after_preparation(dashboard: Page):
    page = dashboard
    open_compliance(page)
    _reply(page, "compliance.projects", projects=[])
    page.locator('[data-compliance-project="devsec-linux"]').click()
    emit_access(page, [])
    preparation = _review_and_prepare(page)
    assert not sent(page, "compliance.run")
    _preparation_result(page, preparation)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    assert not sent(page, "compliance.run")
    page.get_by_role("button", name="Scan host", exact=True).click()
    discovery = last_request(page, "compliance.run")
    assert "workflow_request" not in discovery
    emit(page, "user.message.complete", {"message_id": discovery["message_id"]})
    emit_access(page, [_create_mock_access()])
    assert sent(page, "compliance.project.prepare") == [preparation]
    runs = sent(page, "compliance.run")
    assert len(runs) == 2
    scan = runs[-1]["workflow_request"]["scan"]
    assert scan["profile"] == _ready()["profile"]
    assert scan["user"] == "root"


def test_community_scan_uses_verified_cache_without_repreparing(dashboard):
    page = dashboard
    _open(page, cached=True, configure=False)
    scan_button = page.get_by_role("button", name="Scan host", exact=True)
    expect(scan_button).to_be_hidden()
    expect(page.get_by_role("button", name="Checking profile…")).to_be_disabled()
    assert sent(page, "compliance.run") == []
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    assert sent(page, "compliance.run") == []
    scan_button.click()
    scan = last_request(page, "compliance.run")["workflow_request"]["scan"]
    assert scan["profile"] == _ready()["profile"]
    assert not sent(page, "compliance.project.validate")
    assert not sent(page, "compliance.project.prepare")


def test_prepared_community_profile_survives_an_ssh_endpoint_change(dashboard):
    page = dashboard
    _open(page, cached=True)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    emit_access(page, [_create_mock_access(), _create_mock_access(2233, 41)])
    picker = page.get_by_label("SSH endpoint")
    picker.select_option("40")
    picker.select_option("41")

    page.get_by_role("button", name="Scan host", exact=True).click()

    scan = last_request(page, "compliance.run")["workflow_request"]["scan"]
    assert scan["port"] == 2233
    assert scan["profile"] == _ready()["profile"]
    assert not sent(page, "compliance.project.prepare")


def test_cached_catalog_selection_checks_local_copy_without_url_validation(
    dashboard: Page,
):
    page = dashboard
    _open(page, cached=True)
    assert sent(page, "compliance.project.validate") == []
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    expect(page.locator("#compliance-project-refresh")).to_be_enabled()
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    expect(page.locator("#compliance-project-prepare")).to_be_disabled()
    assert sent(page, "compliance.project.prepare") == []
    page.locator("#compliance-project-refresh").click()
    _reply(page, "compliance.project.validate", validated=_ready(ref="main"))
    expect(page.locator("#compliance-project-status")).to_contain_text(
        "Up to date with main (aaaaaaa)"
    )
    expect(page.locator("#compliance-project-update")).to_be_hidden()


def test_invalid_custom_url_and_stale_validation_cannot_enable_preparation(
    dashboard: Page,
):
    page = dashboard
    _open(page)
    old = last_request(page, "compliance.project.validate")
    page.locator("#compliance-project-url").fill("https://example.com/profile")
    _expect_setup_action(page, "Validate URL")
    emit_socket(
        page,
        "compliance.project.validate",
        {
            "context_id": "context-1",
            "request_id": old["request_id"],
            "validated": {"url": URL, "name": "stale", "version": "1"},
        },
    )
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    expect(page.locator("#compliance-project-prepare")).to_be_disabled()
    page.locator("#compliance-project-validate").click()
    _reply(
        page,
        "compliance.project.validate",
        detail="Use an https://github.com repository URL",
    )
    expect(page.locator("#compliance-project-status")).to_contain_text("github.com")
    _expect_setup_action(page, "Check profile again")
    expect(page.locator("#compliance-project-prepare")).to_be_hidden()
    expect(page.locator("#compliance-project-prepare")).to_be_disabled()
    assert sent(page, "compliance.project.prepare") == []


@pytest.mark.parametrize("success", [True, False])
def test_refresh_requires_review_and_rechecks_the_available_copy_before_scanning(
    dashboard: Page,
    success: bool,
):
    page = dashboard
    _open(page, cached=True)
    _reply(page, "compliance.project.cached", url=URL, project=_ready())
    refresh = page.locator("#compliance-project-refresh")
    refresh.click()
    assert sent(page, "compliance.project.prepare") == []
    _reply(
        page,
        "compliance.project.validate",
        validated={
            "url": URL,
            "name": "linux-baseline",
            "version": "2.12.0",
            "commit": "c" * 40,
            "dependencies": [
                {
                    "name": "shared",
                    "git": "https://github.com/example/shared",
                    "ref": "b" * 40,
                    "dependencies": [],
                }
            ],
        },
    )
    expect(page.locator("#compliance-project-detail")).to_contain_text(
        "https://github.com/example/shared @ " + "b" * 40
    )
    expect(page.locator("#compliance-project-detail")).to_contain_text(
        "Installed · v2.11.0 · aaaaaaa"
    )
    update = page.get_by_role("button", name="Update to ccccccc")
    expect(update).to_be_visible()
    expect(refresh).to_be_hidden()
    _expect_setup_action(page, "Update to ccccccc")
    page.locator("#compliance-customize-done").click()
    _expect_setup_action(page, "Automatic fixes")
    page.locator("#compliance-customize").click()
    _expect_setup_action(page, "Update to ccccccc")
    update.click()
    request = last_request(page, "compliance.project.prepare")
    assert request["project_request"] == {
        "url": URL,
        "refresh": True,
        "commit": "c" * 40,
    }
    _preparation_result(
        page, request, success=success, error=None if success else "Preparation failed."
    )
    scan = page.get_by_role("button", name="Scan host", exact=True)
    profile = page.locator('#compliance-form [name="profile"]')
    expect(scan).to_be_hidden()
    expect(profile).to_have_value("")
    verified = _ready(commit="c" * 40, profile="/cache/new") if success else _ready()
    _reply(page, "compliance.project.cached", url=URL, project=verified)
    if not success:
        expect(page.locator("#compliance-project-status")).to_contain_text(
            "Preparation failed. The ready copy shown below is available."
        )
    expect(scan).to_be_enabled()
    expect(profile).to_have_value(verified["profile"])
    assert not sent(page, "compliance.run")


def test_project_responses_are_discarded_after_engagement_change(dashboard: Page):
    page = dashboard
    _open(page)
    old = last_request(page, "compliance.project.validate")
    snapshot(page, [], context_id="new-engagement")
    emit_socket(
        page,
        "compliance.project.validate",
        {
            "context_id": "context-1",
            "request_id": old["request_id"],
            "validated": {"url": URL, "name": "old-project", "version": "1"},
        },
    )
    expect(page.locator("#compliance-project-detail")).not_to_contain_text(
        "old-project"
    )
    expect(page.locator("#compliance-project-prepare")).to_be_disabled()
