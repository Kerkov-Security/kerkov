"""Exercise setup and removal without downloading artifacts or starting runtimes."""

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect

from kerkov.core.knowledge_base.connections import project_resource_graph
from kerkov.core.knowledge_base.models import LedgerEntry

from .inventory_panel_browser_test import emit, last_request, resource, sent, snapshot
from .lab_controls_browser_test import CONTAINERS, VM, _reply, _status
from .network_map_browser_test import snapshot as graph_snapshot
from .vulhub_browser_test import LAB, results
from .vulnhub_browser_test import PATH, show_machine


def _vm_info(page: Page, request: dict | None = None, **changes: object) -> None:
    request = request or last_request(page, "lab.vm_info")
    payload = {
        "path": request.get("path"),
        "enabled": True,
        "count": 0,
        "bytes": 0,
        "cached_bytes": 0,
        "candidates": [],
        "detail": "",
        **changes,
    }
    _reply(page, request, "vm_info", **payload)


def test_vm_cache_is_lazy_global_and_cleared_only_after_confirmation(dashboard: Page):
    page = dashboard
    snapshot(page, [])
    assert not sent(page, "lab.vm_info")
    page.locator("#proving-ground-tab").click()
    summary = last_request(page, "lab.vm_info")
    assert summary == {
        "type": "lab.vm_info",
        "request_id": summary["request_id"],
        "context_id": "context-1",
    }
    _vm_info(page, count=2, bytes=3 << 30)
    usage = page.locator("#lab-cache-usage")
    expect(usage).to_have_text("2 archives · 3 GiB")
    clear = page.locator("#lab-cache-clear")
    clear.click()
    dialog = page.locator("#lab-cache-dialog")
    expect(dialog).to_contain_text("every engagement")
    expect(dialog).to_contain_text("stay intact")
    page.locator("#lab-cache-cancel").click()
    assert not sent(page, "lab.cache_clear")
    clear.click()
    page.locator("#lab-cache-confirm").click()
    first = last_request(page, "lab.cache_clear")
    assert first == {
        "type": "lab.cache_clear",
        "request_id": first["request_id"],
        "context_id": "context-1",
        "confirmed": True,
    }
    expect(clear).to_be_disabled()
    _reply(page, first, "error", detail="An archive is in use.")
    expect(page.locator("#lab-cache-feedback")).to_contain_text("in use")
    expect(usage).to_have_text("2 archives · 3 GiB")
    clear.click()
    page.locator("#lab-cache-confirm").click()
    _reply(page, last_request(page, "lab.cache_clear"), "done", action="cache_clear")
    assert last_request(page, "lab.vm_info") != summary
    _vm_info(page)
    expect(usage).to_have_text("0 archives · 0 B")
    expect(clear).to_be_disabled()
    assert not sent(page, "lab.remove") and not sent(page, "inventory.save")


@pytest.mark.parametrize("width,state", [(320, "stopped"), (1440, "saved")])
def test_reuse_chooses_a_verified_vm_without_taking_ownership(
    dashboard: Page, width: int, state: str
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 920})
    snapshot(page, [])
    show_machine(page)
    summary, lookup = sent(page, "lab.vm_info")
    assert lookup["path"] == PATH
    setup = page.locator("#vh-setup")
    expect(setup).to_be_disabled()
    _vm_info(page, summary, count=9)
    _vm_info(page, lookup, path="/entry/other,4/")
    expect(setup).to_be_disabled()
    candidates = [
        {"id": "other", "address": "192.0.2.1", "state": "running"},
        {"id": VM[0], "address": "192.0.2.2", "state": state},
    ]
    _vm_info(page, count=1, bytes=1 << 29, cached_bytes=1 << 29, candidates=candidates)
    expect(page.locator("#vh-archive")).to_contain_text("512 MiB")
    expect(setup).to_have_text("Create fresh copy")
    expect(page.locator("#vh-reuse-help")).to_contain_text("share its disk")
    choices = page.locator("#vh-candidates")
    expect(choices.locator("option")).to_have_text(
        ["192.0.2.1 · Running", "192.0.2.2 · " + state.capitalize()]
    )
    choices.select_option(value=VM[0])
    assert page.locator("#vh-browser").evaluate("e => e.scrollWidth <= e.clientWidth")
    reuse = page.locator("#vh-reuse")
    reuse.click()
    expect(reuse).to_be_disabled()
    expect(setup).to_be_disabled()
    request = last_request(page, "lab.reuse")
    assert request == {
        "type": "lab.reuse",
        "request_id": request["request_id"],
        "context_id": "context-1",
        "id": VM[0],
        "path": PATH,
    }
    _reply(page, request, "done", action="reuse", entry_id=7, address="192.0.2.2")
    expect(page.locator("#lab-operation")).to_contain_text("Power state unchanged")
    _vm_info(page, candidates=candidates)
    expect(reuse).to_be_hidden()
    expect(setup).to_be_disabled()
    item = resource(
        7,
        entry={"kind": "ip", "value": "192.0.2.2", "tags": ["vulnhub", "vulnhub:123"]},
    )
    snapshot(page, [item])
    link = {
        "entry_id": 7,
        "provider": "virtualbox",
        "ids": VM,
        "names": ["Lab"],
        "managed": False,
        "state": state,
    }
    _status(page, link)
    expect(reuse).to_be_hidden()
    expect(setup).to_have_text("Resume" if state == "saved" else "Start")
    expect(page.locator("[data-lab=unlink]")).to_be_visible()
    expect(page.locator("[data-lab=remove]")).to_be_hidden()
    assert not sent(page, "lab.start") and not sent(page, "lab.setup")
    setup.click()
    assert last_request(page, "lab.start")["ids"] == VM
    _reply(page, last_request(page, "lab.start"), "done", action="start", entry_id=7)
    _status(page, {**link, "state": "running"})
    expect(setup).to_have_text("View in My Labs")


def test_vm_lookup_failure_and_replaced_selection_never_reuse_stale_vm(dashboard: Page):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    lookup = last_request(page, "lab.vm_info")
    _reply(page, lookup, "error", detail="Local VM lookup failed.")
    expect(page.locator("#vh-lookup")).to_have_text("Local VM lookup failed.")
    expect(page.locator("#vh-setup")).to_be_enabled()
    page.locator("#vh-recheck").click()
    candidates = [{"id": VM[0], "address": "192.0.2.1", "state": "running"}]
    _vm_info(page, lookup, candidates=candidates)
    expect(page.locator("#vh-reuse")).to_be_hidden()
    _vm_info(page, candidates=candidates)
    page.locator("#vh-setup").click()
    setup = last_request(page, "lab.setup")
    assert setup["source"] == "vulnhub" and setup["path"] == PATH
    assert not sent(page, "lab.reuse")
    _reply(page, setup, "error", detail="No disk space.")
    _vm_info(page)
    expect(page.locator("#lab-retry")).to_be_visible()
    page.locator("#vh-query").fill("new release")
    page.locator("#vh-query").press("Enter")
    emit(
        page,
        "vulnhub.results",
        {
            "request_id": last_request(page, "vulnhub.search")["request_id"],
            "entries": [],
        },
    )
    expect(page.locator("#lab-retry")).to_be_hidden()
    expect(page.locator("#lab-retry-hint")).to_be_visible()


def test_retired_vm_lookup_and_disabled_execution_gate_cache_and_reuse(dashboard: Page):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    stale = last_request(page, "lab.vm_info")
    snapshot(page, [], context_id="second")
    assert last_request(page, "lab.vm_info")["context_id"] == "second"
    _vm_info(page, stale, count=1, bytes=1024)
    expect(page.locator("#lab-cache-clear")).to_be_disabled()
    _vm_info(page, enabled=False, count=1, bytes=1024)
    expect(page.locator("#lab-cache-clear")).to_be_disabled()
    expect(page.locator("#vh-setup")).to_be_disabled()
    expect(page.locator("#vh-register")).to_be_enabled()
    assert not sent(page, "lab.cache_clear") and not sent(page, "lab.reuse")


def test_vm_discovery_timeout_keeps_setup_and_lookup_retry_available(dashboard: Page):
    page = dashboard
    page.clock.install()
    snapshot(page, [])
    show_machine(page)
    setup = page.locator("#vh-setup")
    expect(setup).to_be_disabled()
    page.clock.fast_forward(12500)
    expect(setup).to_be_enabled()
    expect(page.locator("#vh-lookup")).to_contain_text("timed out")
    retry = page.locator("#vh-recheck")
    retry.click()
    _vm_info(page, detail="Could not check existing VMs. Retry the lookup.")
    expect(retry).to_be_enabled()
    expect(setup).to_be_enabled()
    expect(page.locator("#vh-reuse")).to_be_hidden()
    assert not sent(page, "lab.setup") and not sent(page, "lab.reuse")


def _select_container(page: Page) -> dict:
    page.locator("#proving-ground-tab").click()
    page.locator("#vl-open").click()
    results(page)
    page.locator("#vl-results button").click()
    request = last_request(page, "vulhub.check")
    assert request == {
        "type": "vulhub.check",
        "path": LAB["path"],
        "request_id": request["request_id"],
    }
    return request


def _compatibility(
    page: Page, request: dict, state: str = "ready", detail: str = "Docker is ready."
) -> None:
    emit(
        page,
        "vulhub.compatibility",
        {
            "request_id": request["request_id"],
            "path": request["path"],
            "state": state,
            "detail": detail,
        },
    )


@pytest.mark.parametrize(
    "width,vm", [(320, False), (320, True), (1118, True), (1440, False)]
)
def test_setup_from_detail_and_remove_only_after_shutdown(dashboard: Page, width, vm):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 920})
    snapshot(page, [])
    if vm:
        show_machine(page)
        _vm_info(page)
        assert not sent(page, "vulhub.check")
    else:
        request = _select_container(page)
        expect(page.locator("#vl-setup")).to_be_hidden()
        _compatibility(page, request)
        expect(page.locator("#vl-compatibility")).to_have_text("Supported")
    launch = page.locator("#vh-setup" if vm else "#vl-setup")
    expect(launch).to_have_text("Set up & Start")
    expect(launch).to_be_enabled()
    help_text = page.locator("#vh-setup-help" if vm else "#vl-setup-help")
    if vm:
        expect(help_text).to_contain_text("WinGet")
    expect(help_text).to_contain_text("VirtualBox" if vm else "Docker")
    plan = page.locator("#vh-setup-plan" if vm else "#vl-setup-plan")
    expect(plan).to_be_visible()
    expect(plan).to_contain_text(
        "VirtualBox internal network" if vm else "Internal Docker bridge"
    )
    expect(plan).to_contain_text(
        "no direct access" if vm else "no published host ports"
    )
    expect(plan).to_contain_text("Local access")
    assert plan.get_attribute("id") in launch.get_attribute("aria-describedby").split()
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
    expect(page.locator("#lab-open-access")).to_be_hidden()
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
    expect(plan).to_be_hidden()
    assert launch.get_attribute("aria-describedby") == help_text.get_attribute("id")
    page.locator("#lab-open-access").click()
    expect(page.locator("#vh-machines .lab-local-access code")).to_have_text("example")
    assert len(sent(page, "lab.setup")) == 1 and not sent(page, "lab.start")
    assert not sent(page, "user.message")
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
    assert "discard_saved" not in removal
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
    if vm:
        _vm_info(page)
    expect(launch).to_be_enabled()
    expect(page.locator("#lab-operation")).to_contain_text("Lab removed")
    page.locator("#lab-dismiss").click()
    expect(page.locator("#vh-saved")).to_be_hidden()
    assert not sent(page, "inventory.save") and not sent(page, "user.message")


def test_managed_docker_startup_rechecks_for_an_early_exit(dashboard: Page):
    page = dashboard
    page.clock.install()
    snapshot(page, [])
    _compatibility(page, _select_container(page))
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


@pytest.mark.parametrize(
    "state, action",
    [
        ("stopped", "Start Docker & set up"),
        ("missing", "Install Docker & set up"),
        ("unsupported", None),
        ("unavailable", None),
        ("disabled", None),
    ],
)
def test_docker_checks_leave_manual_registration_available(dashboard, state, action):
    page = dashboard
    page.set_viewport_size({"width": 320, "height": 920})
    snapshot(page, [])
    check = _select_container(page)
    expect(page.locator("#vl-compatibility")).to_contain_text("Checking")
    _compatibility(page, check, state, "A <b>specific</b> reason.")
    expect(page.locator("#vl-setup-help")).to_have_text("A <b>specific</b> reason.")
    expect(page.locator("#vl-setup-help b")).to_have_count(0)
    expect(page.locator("#vl-register")).to_be_enabled()
    assert page.locator("#vl-browser").evaluate("e => e.scrollWidth <= e.clientWidth")
    assert not sent(page, "lab.setup") and not sent(page, "lab.start")
    launch = page.locator("#vl-setup")
    if action:
        expect(launch).to_have_text(action)
        expect(page.locator("#vl-setup-plan")).to_be_visible()
        launch.click()
        assert last_request(page, "lab.setup")["path"] == LAB["path"]
    else:
        expect(launch).to_be_hidden()
        expect(page.locator("#vl-setup-plan")).to_be_hidden()
        expect(launch).to_be_disabled()
        page.locator("#vl-register").click()
        expect(page.locator("#inventory-name")).to_have_value(LAB["name"])
        assert not sent(page, "lab.setup")


def test_compatibility_retries_ignore_late_checks_and_other_paths(dashboard):
    page = dashboard
    snapshot(page, [])
    previous = _select_container(page)
    page.locator("#vl-back").click()
    page.locator("#vl-results button").click()
    current = last_request(page, "vulhub.check")
    assert current != previous
    _compatibility(page, previous)
    _compatibility(page, {**current, "path": "another/lab"})
    expect(page.locator("#vl-setup")).to_be_hidden()
    emit(
        page, "vulhub.error", {"request_id": current["request_id"], "detail": "Offline"}
    )
    expect(page.locator("#vl-setup-help")).to_have_text("Offline")
    page.locator("#vl-recheck").click()
    retry = last_request(page, "vulhub.check")
    assert retry != current
    _compatibility(page, retry)
    expect(page.locator("#vl-setup")).to_be_enabled()
    assert not sent(page, "lab.setup")


def test_failed_setup_stays_in_my_labs_until_retry_or_dismissal(dashboard):
    page = dashboard
    snapshot(page, [])
    _compatibility(page, _select_container(page))
    page.locator("#vl-setup").click()
    first = last_request(page, "lab.setup")
    operation = page.locator("#vh-saved #lab-operation")
    expect(operation).to_be_visible()
    expect(operation).to_contain_text(LAB["name"])
    _reply(page, first, "progress", detail="Pulling the lab image into Docker…")
    expect(operation).to_contain_text("Pulling")
    _reply(page, first, "error", detail="Could not confirm startup.")
    page.locator("#vl-back").click()
    page.locator("#network-tab").click()
    snapshot(page, [])
    page.locator("#proving-ground-tab").click()
    expect(operation).to_be_visible()
    expect(operation).to_contain_text("Failed")
    expect(operation).to_contain_text("Could not confirm startup.")
    expect(page.locator("#lab-refresh")).to_be_hidden()
    expect(page.locator("#vh-machines .lab-row")).to_have_count(0)
    page.locator("#lab-retry").click()
    retry = last_request(page, "lab.setup")
    assert retry["request_id"] != first["request_id"]
    assert retry == {**first, "request_id": retry["request_id"]}
    expect(page.locator("#lab-retry")).to_be_hidden()
    _reply(page, retry, "error", detail="Try later.")
    page.locator("#lab-dismiss").click()
    expect(page.locator("#vh-saved")).to_be_hidden()
    assert not sent(page, "inventory.save") and not sent(page, "user.message")


def test_retry_cannot_bypass_an_updated_check_or_expired_selection(dashboard):
    page = dashboard
    snapshot(page, [])
    _compatibility(page, _select_container(page))
    page.locator("#vl-setup").click()
    page.locator("#lab-setup-cancel").click()
    _reply(page, last_request(page, "lab.setup"), "error", detail="Setup timed out.")
    expect(page.locator("#lab-operation-state")).to_have_text("Failed")
    retry = page.locator("#lab-retry")
    expect(retry).to_be_enabled()
    page.locator("#vl-back").click()
    page.locator("#vl-results button").click()
    expect(retry).to_be_hidden()
    _compatibility(page, last_request(page, "vulhub.check"), "unsupported", "Mounts")
    expect(retry).to_be_hidden()
    page.locator("#vl-recheck").click()
    _compatibility(page, last_request(page, "vulhub.check"))
    expect(retry).to_be_visible()
    page.locator("#vl-query").fill("other")
    page.locator("#vl-query").press("Enter")
    results(page, path="example/other")
    expect(retry).to_be_hidden()
    expect(page.locator("#lab-retry-hint")).to_be_visible()
    expect(page.locator("#lab-operation")).to_contain_text("Setup timed out.")
    snapshot(page, [], context_id="another")
    expect(page.locator("#lab-operation")).to_be_hidden()
    assert len(sent(page, "lab.setup")) == 1


def test_setup_preserves_draft_reports_failure_and_allows_cancellation(dashboard):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    page.locator("#vh-register").click()
    page.locator("#inventory-notes").fill("Keep this unfinished draft")
    page.locator("#proving-ground-tab").click()
    _vm_info(page)
    expect(page.locator("#vh-register")).to_be_disabled()
    page.locator("#vh-setup").click()
    first = last_request(page, "lab.setup")
    snapshot(page, [])
    _reply(page, first, "error", detail="Install VirtualBox first.")
    _vm_info(page)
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
    _reply(page, second, "error", detail="Setup canceled.", canceled=True)
    expect(page.locator("#lab-operation-state")).to_have_text("Canceled")
    expect(page.locator("#lab-operation")).to_contain_text("Setup canceled.")
    page.locator("#lab-resume-edit").click()
    expect(page.locator("#inventory-notes")).to_have_value("Keep this unfinished draft")
    assert not sent(page, "inventory.save")


def test_switching_engagement_ignores_late_setup_events(dashboard):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    _vm_info(page)
    page.locator("#vh-setup").click()
    request = last_request(page, "lab.setup")
    snapshot(page, [], context_id="second")
    _vm_info(page)
    _reply(page, request, "progress", detail="stale")
    _reply(page, request, "done", entry_id=4, address="192.0.2.4", action="setup")
    expect(page.locator("#lab-operation")).to_be_hidden()
    expect(page.locator("#vh-setup")).to_be_enabled()
