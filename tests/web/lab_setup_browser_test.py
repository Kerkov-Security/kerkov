"""Exercise setup and removal without downloading artifacts or starting runtimes."""

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect

from kerkov.core.knowledge_base.connections import project_resource_graph
from kerkov.core.knowledge_base.models import LedgerEntry

from .inventory_panel_browser_test import last_request, resource, sent, snapshot
from .lab_controls_browser_test import CONTAINERS, VM, _reply, _status
from .network_map_browser_test import snapshot as graph_snapshot
from .vulhub_browser_test import LAB, results
from .vulnhub_browser_test import PATH, show_machine


@pytest.mark.parametrize("width,vm", [(320, False), (1118, True), (1440, False)])
def test_setup_from_detail_and_remove_only_after_shutdown(dashboard: Page, width, vm):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 920})
    snapshot(page, [])
    if vm:
        show_machine(page)
    else:
        page.locator("#proving-ground-tab").click()
        page.locator("#vl-open").click()
        results(page)
        page.locator("#vl-results button").click()
    launch = page.locator("#vh-setup" if vm else "#vl-setup")
    expect(launch).to_have_text("Set up & Start")
    expect(launch).to_be_enabled()
    help_text = page.locator("#vh-setup-help" if vm else "#vl-setup-help")
    expect(help_text).to_contain_text("WinGet")
    expect(help_text).to_contain_text("VirtualBox" if vm else "Docker Desktop")
    assert launch.evaluate(
        "e => e.parentElement.scrollWidth <= e.parentElement.clientWidth"
    )
    assert not sent(page, "lab.setup")
    launch.click()
    request = last_request(page, "lab.setup")
    source = "vulnhub" if vm else "vulhub"
    assert request == {
        "request_id": request["request_id"],
        "type": "lab.setup",
        "context_id": "context-1",
        "source": source,
        "path": PATH if vm else LAB["path"],
    }
    expect(page.locator("#inventory-form")).not_to_be_visible()
    expect(page.locator("#vh-setup" if vm else "#vl-setup")).to_be_disabled()
    _reply(page, request, "progress", detail="Starting lab…")
    expect(page.locator("#lab-operation")).to_contain_text("Starting lab…")
    _reply(page, request, "done", action="setup", entry_id=8, address="10.60.2.3")
    expect(page.locator("#lab-operation")).to_contain_text("10.60.2.3")
    item = resource(
        8,
        entry={
            "kind": "ip",
            "value": "10.60.2.3",
            "name": "Lab",
            "tags": [
                source,
                "vulnhub:123" if vm else "vulhub:example/lab",
                "ctf:in-progress",
            ],
        },
    )
    graph = project_resource_graph(
        [LedgerEntry(engagement_id="engagement-1", **item)], include_host_facts=True
    )
    graph_snapshot(page, [item], graph)
    link = {
        "entry_id": 8,
        "provider": "virtualbox" if vm else "docker",
        "managed": True,
        "ids": VM if vm else CONTAINERS[:1],
        "names": ["example"],
        "state": "running",
    }
    _status(page, link)
    expect(page.locator("#vh-machines")).to_contain_text("10.60.2.3")
    expect(page.get_by_role("button", name="View in My Labs")).to_be_visible()
    expect(page.locator("[data-lab=map]")).to_be_visible()
    page.locator("[data-lab=map]").click()
    _status(page, link)
    expect(page.locator(".network-node-kind")).to_have_text("LAB RUNNING")
    expect(page.locator(".network-node")).to_contain_text("10.60.2.3")
    page.locator("#proving-ground-tab").click()
    _status(page, link)
    expect(page.locator("[data-lab=remove]")).to_be_hidden()
    expect(page.locator("[data-lab=unlink]")).to_be_hidden()
    page.locator("[data-lab=stop]").click()
    expect(page.locator("#lab-operation")).to_be_hidden()
    _reply(page, last_request(page, "lab.stop"), "done", entry_id=8, action="stop")
    _status(page, {**link, "state": "stopped"})
    expect(launch).to_have_text("Start")
    launch.click()
    restart = last_request(page, "lab.start")
    assert restart["ids"] == link["ids"] and restart["entry_id"] == 8
    assert len(sent(page, "lab.setup")) == 1
    _reply(page, restart, "done", entry_id=8, action="start")
    _status(page, link)
    expect(launch).to_have_text("View in My Labs")
    page.locator("[data-lab=stop]").click()
    _reply(page, last_request(page, "lab.stop"), "done", entry_id=8, action="stop")
    _status(page, {**link, "state": "stopped"})
    remove = page.locator("[data-lab=remove]")
    remove.click()
    expect(page.locator("#lab-remove-dialog")).to_contain_text(
        "Changes inside the lab will be lost"
    )
    page.locator("#lab-remove-cancel").click()
    assert not sent(page, "lab.remove")
    remove.click()
    page.locator("#lab-remove-confirm").click()
    removal = last_request(page, "lab.remove")
    assert removal["ids"] == link["ids"] and removal["entry_id"] == 8
    checks = len(sent(page, "lab.status"))
    _reply(page, removal, "error", detail="Check the network and retry removal.")
    assert len(sent(page, "lab.status")) == checks + 1
    expect(page.locator("#lab-operation")).to_contain_text("Check the network")
    missing = {**link, "state": "unavailable", "names": []}
    if vm:
        _status(page, missing)
        expect(remove).to_be_hidden()
        page.locator("#lab-refresh").click()
    _status(page, {**missing, "removal_pending": vm})
    expect(page.locator("[data-lab=start]")).to_be_hidden()
    expect(remove).to_have_text("Retry removal")
    remove.click()
    page.locator("#lab-remove-confirm").click()
    retry = last_request(page, "lab.remove")
    assert retry["request_id"] != removal["request_id"]
    assert retry["ids"] == removal["ids"]
    _reply(page, retry, "done", entry_id=8, action="remove")
    snapshot(page, [])
    expect(page.locator("#vh-saved")).to_be_hidden()
    expect(launch).to_be_enabled()
    expect(page.locator("#lab-operation")).to_contain_text("Lab removed")
    assert not sent(page, "inventory.save") and not sent(page, "user.message")


def test_managed_docker_startup_rechecks_for_an_early_exit(dashboard: Page):
    page = dashboard
    page.clock.install()
    snapshot(page, [])
    page.locator("#proving-ground-tab").click()
    page.locator("#vl-open").click()
    results(page)
    page.locator("#vl-results button").click()
    launch = page.locator("#vl-setup")
    launch.click()
    _reply(
        page,
        last_request(page, "lab.setup"),
        "done",
        action="setup",
        entry_id=8,
        address="10.60.2.3",
    )
    item = resource(
        8,
        entry={
            "kind": "ip",
            "value": "10.60.2.3",
            "tags": ["vulhub", "vulhub:example/lab"],
        },
    )
    snapshot(page, [item])
    link = {
        "entry_id": 8,
        "provider": "docker",
        "managed": True,
        "ids": CONTAINERS[:1],
        "names": ["example"],
        "state": "running",
    }
    _status(page, link)
    expect(page.locator("#lab-operation")).to_contain_text("Started")
    expect(page.locator("#vh-saved .inventory-sync input")).not_to_be_checked()
    count = len(sent(page, "lab.status"))
    page.clock.fast_forward(15500)
    assert len(sent(page, "lab.status")) == count + 1
    _status(
        page, {**link, "state": "stopped", "detail": "Container exited with code 1."}
    )
    expect(page.locator("#lab-operation")).to_be_hidden()
    expect(page.locator(".lab-state")).to_contain_text("Container exited with code 1.")
    expect(launch).to_have_text("Start")
    launch.click()
    _reply(page, last_request(page, "lab.start"), "done", entry_id=8, action="start")
    _status(page, link)
    count = len(sent(page, "lab.status"))
    page.clock.fast_forward(15500)
    assert len(sent(page, "lab.status")) == count + 1
    _status(page, link)
    page.clock.fast_forward(30000)
    assert len(sent(page, "lab.status")) == count + 1
    assert len(sent(page, "lab.setup")) == len(sent(page, "lab.start")) == 1


def test_setup_preserves_draft_reports_failure_and_allows_cancellation(dashboard):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    page.locator("#vh-register").click()
    page.locator("#inventory-notes").fill("Keep this unfinished draft")
    page.locator("#proving-ground-tab").click()
    expect(page.locator("#vh-register")).to_be_disabled()
    page.locator("#vh-setup").click()
    first = last_request(page, "lab.setup")
    snapshot(page, [])
    _reply(page, first, "error", detail="Install VirtualBox first.")
    expect(page.locator("#lab-operation")).to_contain_text("Install VirtualBox first.")
    page.locator("#vh-setup").click()
    second = last_request(page, "lab.setup")
    page.locator("#lab-setup-cancel").click()
    assert last_request(page, "lab.cancel") == {
        "type": "lab.cancel",
        "request_id": second["request_id"],
        "context_id": "context-1",
    }
    _reply(page, first, "done", action="setup", entry_id=3, address="192.0.2.3")
    _reply(page, second, "error", detail="Setup canceled.")
    expect(page.locator("#lab-operation")).to_contain_text("Setup canceled.")
    page.locator("#lab-resume-edit").click()
    expect(page.locator("#inventory-notes")).to_have_value("Keep this unfinished draft")
    assert not sent(page, "inventory.save")


def test_switching_engagement_ignores_late_setup_events(dashboard):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    page.locator("#vh-setup").click()
    request = last_request(page, "lab.setup")
    snapshot(page, [], context_id="second")
    _reply(page, request, "progress", detail="stale")
    _reply(page, request, "done", entry_id=4, address="192.0.2.4", action="setup")
    expect(page.locator("#lab-operation")).to_be_hidden()
    expect(page.locator("#vh-setup")).to_be_enabled()
