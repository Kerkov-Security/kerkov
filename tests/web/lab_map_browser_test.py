"""Project local lab power states onto existing inventory hosts."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .browser_support import last_request, sent
from .lab_controls_browser_test import CONTAINERS, VM, _reply, _status
from .network_map_browser_test import (
    access_fixture,
    load_network,
    network_fixture,
    node,
    snapshot,
)


def _tag_lab(entries: list[dict], graph: dict, entry_id: int, tag: str) -> str:
    lab = next(item["entry"] for item in entries if item["id"] == entry_id)
    lab["tags"] = [tag]
    for host in graph["nodes"]:
        for record in host["records"]:
            if record["entry_id"] == entry_id:
                record["tags"] = [tag]
    return lab["name"]


def _link(entry_id: int, state: str = "running", *, vm: bool = False) -> dict:
    return {
        "entry_id": entry_id,
        "provider": "virtualbox" if vm else "docker",
        "ids": VM if vm else CONTAINERS,
        "names": ["Training VM"] if vm else ["Portal web", "Portal cache"],
        "state": state,
        "detail": "",
    }


@pytest.mark.parametrize(
    "vm,detail",
    [
        (
            True,
            "Only VirtualBox internal networking is connected. The host has no direct access.",
        ),
        (
            False,
            "Docker Desktop keeps this internal bridge inside its VM. No ports are published.",
        ),
    ],
)
def test_runner_access_is_separate_from_power_and_recorded_routes(
    dashboard: Page, vm: bool, detail: str
) -> None:
    page = dashboard
    entries, graph = access_fixture()
    _tag_lab(entries, graph, 2, "vulnhub" if vm else "vulhub")
    load_network(page, entries, graph)
    link = {
        **_link(2, vm=vm),
        "network": "isolated",
        "reachability": "unreachable",
        "network_detail": detail,
    }
    _status(page, link)
    portal = node(page, "host:portal.example.com")
    portal.press("Enter")
    details = page.locator("#network-details")
    expect(portal.locator(".network-node-kind")).to_have_text("LAB RUNNING")
    expect(portal.locator(".network-node-status")).to_have_text(
        "2 recorded incoming routes"
    )
    expect(details.locator(".lab-network-state")).to_have_text("Isolated")
    expect(details).to_contain_text("Direct runner access")
    expect(details.locator(".lab-runner-access")).to_have_text("Unreachable")
    expect(details.locator(".lab-network-detail")).to_have_text(detail)
    page.locator("#proving-ground-tab").click()
    _status(page, link)
    labs = page.locator("#vh-machines")
    expect(labs.locator(".lab-state-label")).to_contain_text("Running")
    expect(labs.locator(".lab-network-state")).to_have_text("Isolated")
    expect(labs.locator(".lab-runner-access")).to_have_text("Unreachable")
    expect(labs.locator(".lab-network-detail")).to_have_text(detail)
    expect(labs.locator("[data-lab=map]")).to_be_enabled()
    page.locator("#lab-refresh").click()
    connected = {**_link(2, vm=vm), "network": "connected"}
    _status(page, connected)
    expect(labs.locator(".lab-network-state")).to_have_text("Connected")
    expect(labs.locator(".lab-runner-access")).to_have_text("Unverified")
    expect(labs.locator(".lab-network-detail")).to_contain_text("not been verified")
    page.locator("#lab-refresh").click()
    _status(page, {**connected, "reachability": "verified"})
    expect(labs.locator(".lab-runner-access")).to_have_text("Verified")
    page.locator("#network-tab").click()
    _status(page, _link(2, "saved" if vm else "stopped", vm=vm))
    expect(portal.locator(".network-node-kind")).to_have_text("HOST")
    expect(details).to_contain_text("Saved" if vm else "Stopped")
    expect(details.locator(".lab-network-state")).to_have_text("Unknown")
    expect(details.locator(".lab-runner-access")).to_have_text("Unverified")
    assert not sent(page, "lab.start") and not sent(page, "lab.stop")
    assert not sent(page, "user.message") and not sent(page, "inventory.save")


@pytest.mark.parametrize("entry_id", [2, 4])
def test_lab_uses_exact_url_or_domain_record_and_preserves_host_routes(
    dashboard: Page, entry_id: int
) -> None:
    page = dashboard
    entries, graph = access_fixture()
    name = _tag_lab(entries, graph, entry_id, "vulhub")
    load_network(page, entries, graph)
    _status(page, _link(entry_id))
    portal = node(page, "host:portal.example.com")
    expect(page.locator(".network-node")).to_have_count(6)
    expect(page.locator(".network-edge")).to_have_count(3)
    expect(portal.locator(".network-node-kind")).to_contain_text("LAB RUNNING")
    expect(portal.locator(".network-node-value")).to_contain_text(name)
    route = portal.locator(".network-node-status")
    expect(route).to_have_text("2 recorded incoming routes")
    portal.press("Enter")
    details = page.locator("#network-details")
    for label in ("Docker", "Portal web", "Portal cache"):
        expect(details).to_contain_text(label)
    for state, label in (("mixed", "LAB PARTIAL"), ("stopped", "HOST")):
        previous = last_request(page, "lab.status")
        page.locator("#network-refresh").click()
        assert last_request(page, "lab.status")["request_id"] != previous["request_id"]
        _status(page, _link(entry_id, state))
        expect(portal.locator(".network-node-kind")).to_have_text(label)
        expect(route).to_have_text("2 recorded incoming routes")
    expect(details).to_contain_text(name)
    expect(portal).to_have_attribute("aria-pressed", "true")


def test_map_shortcut_reveals_a_running_dns_only_ip_despite_filters(
    dashboard: Page,
) -> None:
    page = dashboard
    entries, graph = network_fixture()
    _tag_lab(entries, graph, 5, "vulnhub")
    load_network(page, entries, graph)
    _status(page, _link(5, "stopped", vm=True))
    ip = node(page, "host:192.0.2.14")
    expect(ip).to_have_count(0)
    page.locator("#network-search").fill("missing host")
    page.locator("#network-role").select_option("asset")
    expect(page.locator("#network-empty")).to_be_visible()
    page.locator("#proving-ground-tab").click()
    _status(page, _link(5, vm=True))
    offset = page.evaluate("window.testSocket.sent.length")
    page.locator("[data-lab=map]").click()
    expect(page.locator("#network-view")).to_be_visible()
    _status(page, _link(5, vm=True))
    expect(ip).to_have_attribute("aria-pressed", "true")
    expect(ip.locator(".network-node-kind")).to_contain_text("LAB RUNNING")
    expect(ip.locator(".network-node-value")).to_contain_text("Gateway address")
    expect(ip.locator(".network-node-status")).to_have_text("No recorded route")
    expect(node(page, "host:portal.example.com")).not_to_contain_text("LAB RUNNING")
    expect(page.locator("#network-details")).to_contain_text("VirtualBox")
    expect(page.locator("#network-details")).to_contain_text("Training VM")
    expect(page.locator(".network-edge")).to_have_count(0)
    events = page.evaluate(
        "n => window.testSocket.sent.slice(n).map(e => e.type)", offset
    )
    assert set(events) <= {"inventory.list", "lab.status"}


def test_retired_lab_status_never_marks_a_reused_entry_id(dashboard: Page) -> None:
    page = dashboard
    entries, graph = network_fixture()
    _tag_lab(entries, graph, 2, "vulhub")
    load_network(page, entries, graph)
    _status(page, _link(2))
    portal = node(page, "host:portal.example.com")
    expect(portal).to_contain_text("LAB RUNNING")
    page.locator("#network-refresh").click()
    pending = last_request(page, "lab.status")
    snapshot(page, entries, graph, context_id="other")
    expect(portal).not_to_contain_text("LAB RUNNING")
    _reply(page, pending, "status", enabled=True, links=[_link(2)])
    expect(portal).not_to_contain_text("LAB RUNNING")
    assert sent(page, "lab.status")[-1]["context_id"] == "other"
    _status(page)
    expect(portal.locator(".network-node-kind")).to_have_text("HOST")


def test_auto_sync_refreshes_inventory_and_power_only_in_relevant_views(
    dashboard: Page,
):
    page = dashboard
    page.clock.install()
    entries, graph = network_fixture()
    _tag_lab(entries, graph, 2, "vulhub")
    load_network(page, entries, graph)
    _status(page, _link(2, "stopped"))

    def finish_list():
        page.clock.fast_forward(150)
        request = last_request(page, "inventory.list")
        snapshot(page, entries, graph, request_id=request["request_id"])

    finish_list()
    switch = page.locator("#network-view .inventory-sync input")
    expect(switch).not_to_be_checked()
    page.clock.fast_forward(16000)
    assert len(sent(page, "lab.status")) == 1
    before = len(sent(page, "inventory.list"))
    switch.check()
    page.clock.fast_forward(15000)
    finish_list()
    assert len(sent(page, "inventory.list")) == before + 1
    assert len(sent(page, "lab.status")) == 2
    _status(page, _link(2))
    expect(node(page, "host:portal.example.com")).to_contain_text("LAB RUNNING")
    page.locator("#conversation-tab").click()
    page.clock.fast_forward(30000)
    assert len(sent(page, "inventory.list")) == before + 1
    assert len(sent(page, "lab.status")) == 2
    page.locator("#proving-ground-tab").click()
    finish_list()
    _status(page, _link(2))
    toggle = page.locator("#vh-saved .inventory-sync input")
    expect(toggle).to_be_checked()
    toggle.uncheck()
    expect(switch).not_to_be_checked()
    before = len(sent(page, "inventory.list"))
    page.clock.fast_forward(30000)
    assert len(sent(page, "inventory.list")) == before
    assert len(sent(page, "lab.status")) == 3
    assert not sent(page, "lab.start") and not sent(page, "lab.stop")
    assert not sent(page, "inventory.save")


def test_auto_sync_pauses_while_editing_inventory(dashboard: Page):
    page = dashboard
    page.clock.install()
    entries, graph = network_fixture()
    snapshot(
        page,
        entries,
        graph,
        request_id=last_request(page, "inventory.list")["request_id"],
    )
    page.locator("#inventory-tab").click()
    page.clock.fast_forward(150)
    snapshot(
        page,
        entries,
        graph,
        request_id=last_request(page, "inventory.list")["request_id"],
    )
    page.locator("#inventory-view .inventory-sync input").check()
    page.locator("#inventory-add").click()
    page.locator("#inventory-name").fill("Unsaved lab")
    count = len(sent(page, "inventory.list"))
    page.clock.fast_forward(30000)
    expect(page.locator("#inventory-name")).to_have_value("Unsaved lab")
    assert len(sent(page, "inventory.list")) == count
    page.locator("#inventory-cancel").click()
    page.clock.fast_forward(15000)
    page.clock.fast_forward(150)
    assert len(sent(page, "inventory.list")) == count + 1
