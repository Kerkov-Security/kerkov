"""Drive My Labs with a fake console socket, without starting local machines."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .inventory_panel_browser_test import emit, last_request, resource, sent, snapshot
from .vulhub_browser_test import LAB as CONTAINER
from .vulhub_browser_test import results
from .vulnhub_browser_test import PATH, show_machine

CONTAINERS = ["a" * 64]
VM = ["1d5f6eab-131e-403f-b178-a45afb126b7d"]
LAB = resource(
    7, entry={"kind": "ip", "value": "192.0.2.7", "tags": ["vulhub", "ctf:completed"]}
)


def _reply(page: Page, request: dict, event: str, **fields) -> None:
    emit(
        page,
        f"lab.{event}",
        {
            "request_id": request["request_id"],
            "context_id": request["context_id"],
            **fields,
        },
    )


def _status(page: Page, *links: dict, enabled: bool = True) -> None:
    request = last_request(page, "lab.status")
    _reply(page, request, "status", enabled=enabled, links=links)


def _done(page: Page, action: str, entry: dict, ids: list[str]) -> None:
    request = last_request(page, f"lab.{action}")
    assert request["ids"] == ids
    assert request["entry_id"] == entry["id"]
    assert request["expected_updated_at"] == entry["updated_at"]
    assert request["context_id"] == "context-1"
    count = len(sent(page, "lab.status"))
    _reply(page, request, "done", entry_id=entry["id"], action=action)
    page.wait_for_function(
        "n => window.testSocket.sent.filter(e => e.type === 'lab.status').length > n",
        arg=count,
        timeout=3000,
    )


def test_container_bridge_connects_declared_or_selected_ports_and_disconnects(
    dashboard: Page,
) -> None:
    page = dashboard
    page.set_viewport_size({"width": 320, "height": 900})
    page.evaluate("""() => {
      Object.defineProperty(navigator, "clipboard", {
        value: {writeText: async value => { window.copied = value; }}
      });
    }""")
    snapshot(page, [LAB])
    page.locator("#proving-ground-tab").click()
    link = {
        "entry_id": LAB["id"],
        "provider": "docker",
        "managed": True,
        "ids": CONTAINERS,
        "names": ["lab"],
        "state": "running",
        "network": "isolated",
        "bridge": {"kind": "disconnected", "detail": "Connect for local access."},
    }
    _status(page, link)
    form = page.locator(".lab-bridge-controls")
    port = form.get_by_label("Container TCP port")
    connect = form.get_by_role("button", name="Connect", exact=True)
    disconnect = form.get_by_role("button", name="Disconnect")
    expect(disconnect).to_be_hidden()
    for value in ("0", "65536", "3.5"):
        port.fill(value)
        connect.click()
    assert not sent(page, "lab.connect")
    port.fill("")
    connect.click()
    request = last_request(page, "lab.connect")
    assert "port" not in request and request["ids"] == link["ids"]
    expect(connect).to_be_disabled()
    expect(page.locator("[data-lab=stop]")).to_be_disabled()
    _reply(page, request, "error", detail="Missing <b>port</b>.")
    page.locator("#lab-refresh").click()
    _status(page, link)
    expect(page.locator("#lab-operation-detail")).to_have_text("Missing <b>port</b>.")
    expect(page.locator("#lab-operation b")).to_have_count(0)
    port.fill("8080")
    port.press("Enter")
    assert last_request(page, "lab.connect")["port"] == 8080
    _done(page, "connect", LAB, link["ids"])
    bridge = {
        "kind": "loopback",
        "address": "127.0.0.1",
        "ports": [{"target": 8080, "port": 49123}],
        "detail": "Forwards close with this session.",
    }
    _status(page, {**link, "bridge": bridge, "reachability": "configured"})
    expect(port).to_have_value("")
    expect(page.locator("#lab-operation")).to_be_hidden()
    endpoints = page.locator(".lab-endpoints")
    expect(endpoints).to_contain_text("Container TCP 8080")
    endpoints.get_by_role("button", name="Copy address").click()
    expect(endpoints.get_by_role("status")).to_have_text("Copied")
    assert page.evaluate("window.copied") == "127.0.0.1:49123"
    add = form.get_by_role("button", name="Add port")
    add.click()
    assert len(sent(page, "lab.connect")) == 2
    port.fill("8443")
    add.click()
    assert last_request(page, "lab.connect")["port"] == 8443
    _done(page, "connect", LAB, link["ids"])
    bridge["ports"].append({"target": 8443, "port": 49124})
    _status(page, {**link, "bridge": bridge, "reachability": "configured"})
    expect(endpoints.locator("code")).to_have_text(
        ["127.0.0.1:49123", "127.0.0.1:49124"]
    )
    assert page.locator("#vh-machines").evaluate("e => e.scrollWidth <= e.clientWidth")
    disconnect.click()
    assert "port" not in last_request(page, "lab.disconnect")
    _done(page, "disconnect", LAB, link["ids"])
    _status(page, link)
    expect(endpoints).to_be_empty()
    expect(connect).to_be_enabled()
    page.locator("#lab-refresh").click()
    _status(page, {**link, "managed": False})
    expect(form).to_be_hidden()
    page.locator("#lab-refresh").click()
    bridge = {
        "kind": "direct",
        "address": LAB["entry"]["value"],
        "ports": [{"target": 8080, "port": 8080}],
        "detail": "Use the internal Docker bridge.",
    }
    _status(page, {**link, "bridge": bridge, "reachability": "configured"})
    expect(endpoints.locator("code")).to_have_text("192.0.2.7:8080")
    expect(form).to_be_hidden()
    assert not sent(page, "lab.start") and not sent(page, "lab.stop")
    assert not sent(page, "user.message") and not sent(page, "inventory.save")


@pytest.mark.parametrize("vm", [False, True])
def test_setup_power_and_removal_use_the_saved_lab(dashboard: Page, vm: bool) -> None:
    page = dashboard
    page.set_viewport_size({"width": 320 if vm else 1440, "height": 900})
    snapshot(page, [])
    if vm:
        show_machine(page)
    else:
        page.locator("#proving-ground-tab").click()
        page.locator("#vl-open").click()
        results(page)
        page.locator("#vl-results button").click()
    prefix, source, path = (
        ("vh", "vulnhub", PATH) if vm else ("vl", "vulhub", CONTAINER["path"])
    )
    launch = page.locator(f"#{prefix}-setup")
    help_text = page.locator(f"#{prefix}-setup-help")
    expect(help_text).to_contain_text("host-only" if vm else "BusyBox")
    expect(help_text).to_contain_text("third-party")
    if vm:
        expect(help_text).to_contain_text("unavailable on macOS")
    assert not sent(page, "lab.setup")
    launch.click()
    request = last_request(page, "lab.setup")
    assert request == {
        "request_id": request["request_id"],
        "context_id": "context-1",
        "type": "lab.setup",
        "source": source,
        "path": path,
    }
    expect(launch).to_be_disabled()
    _reply(page, request, "progress", detail="Starting lab…")
    expect(page.locator("#lab-operation")).to_contain_text("Starting lab")
    _reply(page, request, "done", action="setup", entry_id=8, address="192.0.2.8")
    item = resource(
        8,
        entry={
            "kind": "ip",
            "value": "192.0.2.8",
            "tags": [source, "vulnhub:123" if vm else "vulhub:example/lab"],
        },
    )
    snapshot(page, [item])
    ids = VM if vm else CONTAINERS
    link = {
        "entry_id": 8,
        "provider": "virtualbox" if vm else "docker",
        "managed": True,
        "state": "running",
        "ids": ids,
        "bridge": {
            "kind": "direct",
            "address": "192.0.2.8",
            "ports": [],
            "detail": "Services may still be starting.",
        },
    }
    _status(page, link)
    expect(launch).to_have_text("View in My Labs")
    launch.click()
    expect(page.locator(".lab-entry")).to_be_focused()
    expect(page.locator(".lab-endpoints code")).to_have_text("192.0.2.8")
    expect(page.locator(".lab-state")).to_have_text("Running")
    remove = page.locator("[data-lab=remove]")
    expect(remove).to_be_hidden()
    if vm:
        page.clock.install()
    page.locator("[data-lab=stop]").click()
    _done(page, "stop", item, ids)
    if vm:
        _status(page, link)
        expect(page.locator("[data-lab=stop]")).to_be_disabled()
        before = len(sent(page, "lab.status"))
        page.clock.fast_forward(2600)
        assert len(sent(page, "lab.status")) == before + 1
    _status(page, {**link, "state": "stopped"})
    expect(page.locator(".lab-endpoints")).to_be_empty()
    page.locator("[data-lab=start]").click()
    _done(page, "start", item, ids)
    _status(page, {**link, "state": "saved" if vm else "stopped"})
    if vm:
        expect(page.locator("[data-lab=start]")).to_have_text("Resume")
    remove.click()
    page.locator("#lab-remove-cancel").click()
    assert not sent(page, "lab.remove")
    remove.click()
    page.locator("#lab-remove-confirm").click()
    removal = last_request(page, "lab.remove")
    assert removal["ids"] == ids and removal["entry_id"] == 8
    assert removal.get("discard_saved", False) is vm
    if vm:
        _reply(page, removal, "error", detail="Removal interrupted.")
        _status(page, {**link, "state": "unavailable", "removal_pending": True})
        expect(remove).to_have_text("Retry removal")
        remove.click()
        page.locator("#lab-remove-confirm").click()
        removal = last_request(page, "lab.remove")
        assert "discard_saved" not in removal
    _reply(page, removal, "done", action="remove", entry_id=8)
    snapshot(page, [])
    expect(launch).to_have_text("Set up & Start")
    expect(page.locator("#vh-saved")).to_be_hidden()
    assert len(sent(page, "lab.setup")) == 1
    assert not sent(page, "user.message") and not sent(page, "inventory.save")


def test_setup_cancellation_and_late_events_never_change_other_engagements(
    dashboard: Page,
):
    page = dashboard
    snapshot(page, [])
    show_machine(page)
    launch = page.locator("#vh-setup")
    launch.click()
    request = last_request(page, "lab.setup")
    page.locator("#lab-setup-cancel").click()
    assert last_request(page, "lab.cancel") == {
        "type": "lab.cancel",
        "context_id": "context-1",
        "request_id": request["request_id"],
    }
    _reply(page, request, "error", detail="Setup canceled.", canceled=True)
    expect(page.locator("#lab-operation")).to_contain_text("Setup canceled.")
    launch.click()
    pending = last_request(page, "lab.setup")
    snapshot(page, [], context_id="second")
    _reply(page, pending, "done", entry_id=1, action="setup", address="192.0.2.2")
    expect(page.locator("#lab-operation")).to_be_hidden()
    expect(launch).to_be_enabled()
