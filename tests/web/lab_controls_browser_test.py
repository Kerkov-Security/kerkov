"""Drive My Labs with a fake console socket, without starting local machines."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .inventory_panel_browser_test import emit, last_request, resource, sent, snapshot

CONTAINERS = ["a" * 64, "b" * 64]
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


@pytest.mark.parametrize("vm", [False, True])
def test_local_access_copies_exact_names_and_survives_auto_sync(
    dashboard: Page, vm: bool
):
    page = dashboard
    page.set_viewport_size({"width": 320, "height": 900})
    page.clock.install()
    page.evaluate("""() => {
      window.copied = [];
      Object.defineProperty(navigator, "clipboard", {
        value: {writeText: async text => window.copied.push(text)}
      });
    }""")
    tag = "vulnhub" if vm else "vulhub"
    lab = resource(7, entry={**LAB["entry"], "tags": [tag], "name": "Catalog title"})
    names = ["VM  <b>example</b>"] if vm else ["demo-web", "demo-" + "x" * 100]
    link = {
        "entry_id": lab["id"],
        "provider": "virtualbox" if vm else "docker",
        "ids": VM if vm else CONTAINERS,
        "names": names,
        "managed": vm,
        "state": "running",
        "detail": "Local machine",
    }
    snapshot(page, [lab])
    page.locator("#proving-ground-tab").click()
    _status(page, link)
    page.locator("#vh-saved .inventory-sync input").check()
    guide = page.locator("#vh-machines .lab-local-access")
    expect(guide.locator("code").first).to_be_hidden()
    offset = page.evaluate("window.testSocket.sent.length")
    guide.locator("summary").click()
    expect(guide).to_contain_text("computer running Kerkov")
    terms = (
        ("VirtualBox Manager", "Show")
        if vm
        else ("Docker Desktop", "Containers", "local daemon")
    )
    for term in terms:
        expect(guide).to_contain_text(term)
    assert guide.locator("code").all_text_contents() == names
    expect(guide.locator("b, a, [data-lab]")).to_have_count(0)
    buttons = guide.get_by_role("button", name="Copy name")
    expect(buttons).to_have_count(len(names))
    for index, button in enumerate(buttons.all()):
        button.click()
        feedback = guide.locator(".lab-actions").nth(index).get_by_role("status")
        expect(feedback).to_have_text("Copied")
        assert page.evaluate("window.copied") == names[: index + 1]
    events = page.evaluate(
        "n => window.testSocket.sent.slice(n).map(e => e.type)", offset
    )
    assert set(events) <= {"inventory.list"}
    assert page.locator("#vh-machines").evaluate("e => e.scrollWidth <= e.clientWidth")
    page.clock.fast_forward(15000)
    assert len(sent(page, "lab.status")) == 2
    snapshot(page, [lab])
    _status(page, {**link, "network_detail": "Updated network status"})
    expect(buttons.last).to_be_focused()
    page.clock.fast_forward(15000)
    _status(page, {**link, "state": "saved" if vm else "mixed"})
    expect(guide).to_have_count(0)


def test_local_access_drops_old_names_and_keeps_text_when_copy_fails(dashboard: Page):
    page = dashboard
    page.evaluate("""() => {
      Object.defineProperty(navigator, "clipboard", {
        value: {writeText: async () => { throw new Error("Denied"); }}
      });
    }""")
    snapshot(page, [LAB])
    page.locator("#proving-ground-tab").click()
    link = {
        "entry_id": LAB["id"],
        "provider": "docker",
        "ids": CONTAINERS[:1],
        "names": ["old-lab"],
        "state": "running",
    }
    _status(page, link)
    guide = page.locator("#vh-machines .lab-local-access")
    guide.locator("summary").click()
    guide.get_by_role("button", name="Copy name for old-lab").click()
    expect(guide.get_by_role("status")).to_contain_text("copy it manually")
    expect(guide.locator("code")).to_have_text("old-lab")
    page.locator("#lab-refresh").click()
    _status(page, {**link, "names": ["replacement"]})
    expect(guide.locator("code")).to_be_hidden()
    guide.locator("summary").click()
    expect(guide.locator("code")).to_have_text("replacement")
    expect(guide.get_by_role("button", name="Copy name for old-lab")).to_have_count(0)
    page.locator("#lab-refresh").click()
    _status(page, {**link, "names": []})
    expect(guide).to_have_count(0)
    page.locator("#lab-refresh").click()
    _status(page, link)
    expect(guide).to_be_visible()
    snapshot(page, [LAB], context_id="new")
    expect(guide).to_have_count(0)


@pytest.mark.parametrize(
    "tag,provider,ids,control,width",
    [
        ("vulhub", "docker", CONTAINERS, "checkbox", 320),
        ("vulnhub", "virtualbox", VM, "radio", 1440),
    ],
)
def test_link_start_stop_and_unlink(
    dashboard: Page, tag, provider, ids, control, width
):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    lab = resource(7, entry={**LAB["entry"], "tags": [tag, "ctf:completed"]})
    snapshot(page, [lab])
    assert not sent(page, "lab.status")
    page.locator("#proving-ground-tab").click()
    _status(page)
    page.locator("[data-lab=options]").click()
    request = last_request(page, "lab.options")
    assert request["entry_id"] == lab["id"]
    machines = [
        {"id": ident, "name": f"<b>Machine {n}</b>", "state": "stopped"}
        for n, ident in enumerate(ids)
    ]
    _reply(page, request, "options", provider=provider, machines=machines)
    picker = page.locator("#lab-picker")
    expect(picker).to_be_visible()
    expect(picker).to_contain_text("<b>Machine 0</b>")
    expect(picker).to_contain_text(
        "not running" if provider == "virtualbox" else "stopped"
    )
    expect(picker.locator("b")).to_have_count(0)
    assert picker.evaluate("e => e.scrollWidth <= e.clientWidth")
    expect(page.locator("#lab-link")).to_be_disabled()
    inputs = page.locator(f"#lab-options input[type={control}]")
    expect(inputs).to_have_count(len(ids))
    for item in inputs.all():
        item.check()
    page.locator("#lab-link").click()
    _done(page, "link", lab, ids)
    assert not sent(page, "lab.start")
    link = {
        "entry_id": lab["id"],
        "provider": provider,
        "ids": ids,
        "names": [machine["name"] for machine in machines],
        "detail": "",
    }
    _status(page, {**link, "state": "stopped"})
    expect(picker).to_be_hidden()
    expect(page.locator(".lab-state-label")).to_contain_text("Stopped")
    expect(page.locator(".lab-machine-names b")).to_have_count(0)
    assert page.locator("#vh-machines").evaluate("e => e.scrollWidth <= e.clientWidth")
    start = page.locator("[data-lab=start]")
    start.click()
    start.evaluate("button => button.click()")
    assert len(sent(page, "lab.start")) == 1
    _done(page, "start", lab, ids)
    _status(page, {**link, "state": "running"})
    expect(page.locator(".lab-state-label")).to_contain_text("Running")
    page.locator("[data-lab=stop]").click()
    _done(page, "stop", lab, ids)
    if provider == "virtualbox":
        _status(page, {**link, "state": "running"})
        expect(page.locator("#lab-power-status")).to_contain_text(
            "Waiting for shutdown"
        )
        expect(page.locator("[data-lab=stop]")).to_be_disabled()
        page.locator("#lab-refresh").click()
        assert len(sent(page, "lab.stop")) == 1
    _status(page, {**link, "state": "stopped"})
    expect(start).to_be_enabled()
    expect(page.locator("#vh-machines .lab-local-access")).to_have_count(0)
    page.locator("[data-lab=unlink]").click()
    _done(page, "unlink", lab, ids)
    _status(page)
    expect(page.locator("[data-lab=options]")).to_be_enabled()
    expect(page.locator(".lab-entry")).to_contain_text("Completed")
    assert not sent(page, "user.message") and not sent(page, "inventory.save")


def test_saved_vm_resumes_or_requires_explicit_discard_for_removal(dashboard: Page):
    page = dashboard
    page.set_viewport_size({"width": 320, "height": 900})
    vm = resource(8, entry={"kind": "ip", "value": "192.0.2.8", "tags": ["vulnhub"]})
    link = {
        "entry_id": vm["id"],
        "provider": "virtualbox",
        "managed": True,
        "ids": VM,
        "names": ["Training VM"],
        "state": "saved",
        "network": "disconnected",
        "reachability": "unreachable",
        "network_detail": "No VirtualBox adapter is connected.",
    }
    snapshot(page, [vm])
    page.locator("#proving-ground-tab").click()
    _status(page, link)
    expect(page.locator(".lab-state-label")).to_contain_text("Saved")
    expect(page.locator(".lab-network-state")).to_have_text("Disconnected")
    expect(page.locator(".lab-runner-access")).to_have_text("Unavailable")
    expect(page.locator("[data-lab=start]")).to_have_text("Resume")
    expect(page.locator("[data-lab=stop]")).to_be_hidden()
    expect(page.locator("[data-lab=map]")).to_be_hidden()
    assert page.locator("#vh-machines").evaluate("e => e.scrollWidth <= e.clientWidth")
    remove = page.locator("[data-lab=remove]")
    remove.click()
    dialog = page.locator("#lab-remove-dialog")
    expect(dialog).to_contain_text("saved memory state")
    expect(dialog).to_contain_text("permanently deletes its disk")
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    page.locator("#lab-remove-cancel").click()
    assert not sent(page, "lab.remove")
    remove.click()
    page.get_by_role("button", name="Discard saved state and remove VM").click()
    request = last_request(page, "lab.remove")
    assert request["ids"] == VM and request["discard_saved"] is True
    assert not sent(page, "lab.start") and not sent(page, "lab.stop")


def test_missing_link_can_be_removed_without_starting_another_machine(dashboard: Page):
    page = dashboard
    snapshot(page, [LAB])
    page.locator("#proving-ground-tab").click()
    _status(
        page,
        {
            "entry_id": LAB["id"],
            "provider": "docker",
            "ids": CONTAINERS,
            "state": "unavailable",
            "names": [],
            "detail": "Check Docker Desktop.",
        },
    )
    expect(page.locator(".lab-state")).to_contain_text("Check Docker Desktop")
    expect(page.locator("[data-lab=start]")).to_be_hidden()
    expect(page.locator("[data-lab=stop]")).to_be_hidden()
    page.locator("[data-lab=unlink]").click()
    _done(page, "unlink", LAB, CONTAINERS)
    _status(page)
    expect(page.locator("[data-lab=options]")).to_be_enabled()
    assert not sent(page, "lab.start") and not sent(page, "lab.stop")


def test_start_recovers_a_closed_desktop_without_losing_the_link(dashboard: Page):
    page = dashboard
    snapshot(page, [LAB])
    page.locator("#proving-ground-tab").click()
    link = {
        "entry_id": LAB["id"],
        "provider": "docker",
        "managed": True,
        "ids": CONTAINERS[:1],
        "state": "unavailable",
        "names": [],
        "detail": "Docker Desktop is stopped.",
        "recoverable": True,
    }
    _status(page, link)
    start = page.locator("[data-lab=start]")
    expect(start).to_be_enabled()
    expect(page.locator("[data-lab=remove]")).to_be_hidden()
    assert not sent(page, "lab.start")
    start.click()
    first = last_request(page, "lab.start")
    _reply(page, first, "progress", detail="Opening Docker Desktop…")
    expect(page.locator("#lab-operation")).to_contain_text("Opening Docker Desktop")
    expect(start).to_be_disabled()
    page.locator("#lab-setup-cancel").click()
    assert last_request(page, "lab.cancel")["request_id"] == first["request_id"]
    _reply(page, first, "error", detail="Setup canceled.")
    expect(start).to_be_enabled()
    start.click()
    retry = last_request(page, "lab.start")
    _reply(page, retry, "progress", detail="Checking the engine…")
    _done(page, "start", LAB, link["ids"])
    _status(page, {**link, "state": "running", "detail": "", "recoverable": False})
    expect(page.locator("#lab-operation")).to_be_hidden()
    expect(page.locator("[data-lab=map]")).to_be_visible()
    assert not sent(page, "lab.setup") and not sent(page, "lab.remove")


def test_opening_another_lab_preserves_pending_vm_shutdown(dashboard: Page):
    page = dashboard
    vm = resource(8, entry={"kind": "ip", "value": "192.0.2.8", "tags": ["vulnhub"]})
    link = {
        "entry_id": vm["id"],
        "provider": "virtualbox",
        "ids": VM,
        "names": ["Training VM"],
        "detail": "",
    }
    snapshot(page, [LAB, vm])
    page.locator("#proving-ground-tab").click()
    _status(page, {**link, "state": "running"})
    stop = page.get_by_role("button", name="Stop", exact=True)
    stop.click()
    _done(page, "stop", vm, VM)
    _status(page, {**link, "state": "running"})
    page.get_by_role("button", name="Link Docker").click()
    _reply(
        page,
        last_request(page, "lab.options"),
        "options",
        provider="docker",
        machines=[{"id": CONTAINERS[0], "name": "Demo", "state": "running"}],
    )
    page.locator("#lab-cancel").click()
    expect(stop).to_be_disabled()
    count = len(sent(page, "lab.status"))
    page.wait_for_function(
        "n => window.testSocket.sent.filter(e => e.type === 'lab.status').length > n",
        arg=count,
    )
    _status(page, {**link, "state": "stopped"})
    expect(page.get_by_role("button", name="Start", exact=True)).to_be_enabled()
    assert len(sent(page, "lab.stop")) == 1


def test_vm_shutdown_keeps_polling_while_the_guest_stops_services(dashboard: Page):
    page = dashboard
    page.clock.install()
    vm = resource(8, entry={"kind": "ip", "value": "192.0.2.8", "tags": ["vulnhub"]})
    link = {
        "entry_id": vm["id"],
        "provider": "virtualbox",
        "managed": True,
        "ids": VM,
        "names": ["Training VM"],
        "state": "running",
    }
    snapshot(page, [vm])
    page.locator("#proving-ground-tab").click()
    _status(page, link)
    page.locator("[data-lab=stop]").click()
    _done(page, "stop", vm, VM)
    for _ in range(10):
        _status(page, link)
        expect(page.locator("#lab-power-status")).to_contain_text(
            "Waiting for shutdown"
        )
        count = len(sent(page, "lab.status"))
        page.clock.fast_forward(10000)
        assert len(sent(page, "lab.status")) == count + 1
    _status(page, {**link, "state": "stopped"})
    expect(page.locator("[data-lab=start]")).to_be_enabled()
    expect(page.locator("[data-lab=remove]")).to_be_enabled()
    assert len(sent(page, "lab.stop")) == 1


def test_missing_dependency_leaves_lab_editable_and_setup_retryable(dashboard: Page):
    page = dashboard
    page.locator("#proving-ground-tab").click()
    snapshot(page, [LAB])
    _status(page)
    options = page.locator("[data-lab=options]")
    options.click()
    _reply(
        page, last_request(page, "lab.options"), "error", detail="Check Docker Desktop."
    )
    expect(page.locator("#lab-power-status")).to_contain_text("Check Docker Desktop")
    expect(options).to_be_enabled()
    expect(page.locator("#lab-picker")).to_be_hidden()
    page.locator(".lab-entry").click()
    expect(page.locator("#inventory-value")).to_have_value(LAB["entry"]["value"])
    assert not sent(page, "lab.start")


def test_old_machine_choices_cannot_follow_a_lab_across_engagements(dashboard: Page):
    page = dashboard
    snapshot(page, [LAB])
    page.locator("#proving-ground-tab").click()
    _status(page)
    page.locator("[data-lab=options]").click()
    old = last_request(page, "lab.options")
    snapshot(page, [LAB], context_id="next")
    current = last_request(page, "lab.status")
    assert current["context_id"] == "next"
    _reply(
        page,
        old,
        "options",
        provider="docker",
        machines=[{"id": CONTAINERS[0], "name": "Previous", "state": "running"}],
    )
    _status(page, enabled=False)
    expect(page.locator("#lab-picker")).to_be_hidden()
    expect(page.locator(".lab-entry")).to_be_enabled()
    expect(page.locator("#lab-power-status")).to_contain_text("EXECUTION_ENABLED")
    assert not sent(page, "lab.link")
