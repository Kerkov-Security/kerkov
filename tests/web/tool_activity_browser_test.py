"""Tool calls in the conversation: one row per call, folded once finished."""

import re
from typing import Any, Optional

import pytest

pytest.importorskip("playwright.sync_api")
import django
from playwright.sync_api import Locator, Page, expect

from kerkov.core.tool_call_display import FinishedCall, group_label
from kerkov.tools.base_tool import ToolResult
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.output import WebOutputSink
from tests.web.browser_support import emit, sent, start_conversation

django.setup()

HOSTILE = '<img src=x onerror="window.hacked=1">'


class _Turn:
    """Plays the real sink's events into the page."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.bus = WebEventBus()
        self.sink = WebOutputSink(self.bus, stream=False)

    def flush(self) -> None:
        for event in self.bus.drain_nowait():
            emit(self.page, event["type"], event["payload"])

    def start(self, name: str, approved: bool = True, **params: Any) -> None:
        self.sink.tool_start(name, params)
        self.flush()
        if approved:
            emit(
                self.page,
                "approval.auto",
                {"tool": name, "approved": True, "reason": "allow rule"},
            )

    def finish(self, name: str, output: str = "ok", **metadata: Any) -> None:
        self.sink.tool_succeeded(
            name, ToolResult(success=True, output=output, metadata=metadata)
        )
        self.flush()

    def fail(self, name: str, error: str, output: str = "") -> None:
        self.sink.tool_failed(
            name, ToolResult(success=False, output=output, error=error)
        )
        self.flush()

    def call(self, name: str, **params: Any) -> None:
        self.start(name, **params)
        self.finish(name)

    def say(self, text: str) -> None:
        self.sink.assistant_text(text)
        self.flush()


@pytest.fixture
def turn(dashboard: Page) -> _Turn:
    start_conversation(dashboard)
    return _Turn(dashboard)


def _groups(page: Page) -> Locator:
    return page.locator("#message-stream > .activity-group")


def _visible_calls(page: Page) -> Locator:
    return page.locator("#message-stream > .tool-call")


def _request_approval(page: Page, tool: str) -> None:
    emit(page, "approval.request", {"approval_id": "a1", "tool": tool, "params": {}})


def _open(row: Locator) -> Locator:
    row.locator(".activity-title").click()
    return row


def test_a_call_is_one_row_that_updates_in_place_and_then_folds(turn: _Turn) -> None:
    page = turn.page
    turn.start("exec", command="nmap  -sV\n10.0.0.5")
    row = _visible_calls(page)
    expect(row).to_have_count(1)
    expect(row.locator(".activity-title")).to_have_text(
        "exec nmap -sV 10.0.0.5 · running"
    )
    expect(page.locator("#message-stream")).not_to_contain_text("awaiting approval")

    turn.finish("exec", output="22/tcp open")
    expect(_visible_calls(page)).to_have_count(0)
    group = _groups(page)
    expect(group.locator(":scope > summary")).to_have_text("Ran 1 command")
    assert group.evaluate("group => group.open") is False
    expect(page.locator(".tool-call")).to_have_count(1)

    group.locator(":scope > summary").click()
    row = _open(group.locator(".tool-call"))
    expect(row.locator(".activity-title")).to_have_text("exec nmap -sV 10.0.0.5")
    expect(row.get_by_role("img", name="succeeded")).to_have_text("✓")
    expect(row.locator(".tool-field-name")).to_have_text(
        ["Parameters", "Approval", "Output"]
    )
    parameters, approval, output = row.locator(".activity-detail").all()
    expect(parameters).to_contain_text(r'"command": "nmap  -sV\n10.0.0.5"')
    expect(approval).to_have_text("Auto-approved: allow rule")
    expect(output).to_have_text("22/tcp open")


def test_a_call_waits_for_approval_only_once_the_operator_is_asked(
    turn: _Turn,
) -> None:
    page = turn.page
    turn.start("exec", approved=False, command="id")
    row = _visible_calls(page)
    expect(row).to_have_attribute("data-state", "starting")
    _request_approval(page, "exec")
    expect(row.locator(".activity-title")).to_have_text("exec id · awaiting approval")
    emit(page, "approval.resolved", {"approval_id": "a1", "decision": "approve_save"})
    expect(row.locator(".activity-title")).to_have_text("exec id · running")
    turn.finish("exec")
    _groups(page).locator(":scope > summary").click()
    row = _open(page.locator(".tool-call"))
    expect(row.locator(".activity-detail").nth(1)).to_have_text(
        "Approved by the operator"
    )
    expect(page.locator(".activity-item")).to_have_count(1)


def test_a_rule_that_could_not_be_saved_is_never_shown_as_saved(turn: _Turn) -> None:
    page = turn.page
    turn.start("exec", approved=False, command="id")
    _request_approval(page, "exec")
    # The order the server sends them in: the save is tried after the approval.
    emit(page, "approval.resolved", {"approval_id": "a1", "decision": "approve_save"})
    emit(page, "log.warning", {"message": "The allow rule could not be saved."})
    turn.finish("exec")
    emit(page, "turn.end", {})
    for title in page.locator("#message-stream summary").all():
        title.click()
    expect(page.locator(".tool-call")).to_contain_text("Approved by the operator")
    expect(page.locator(".tool-call")).not_to_contain_text("saved")
    expect(page.locator("#message-stream > .activity-item")).to_contain_text(
        "The allow rule could not be saved."
    )


@pytest.mark.parametrize(
    ("outcome", "title", "detail"),
    [
        ("operator_denied", "exec id · denied", "Denied by the operator"),
        ("rule_denied", "exec id · denied by rule", "Auto-denied: deny rule"),
        ("interrupted", "exec id · interrupted", "Auto-approved: allow rule"),
        ("cancelled", "exec id · interrupted", "Run stopped"),
        ("unknown_tool", "exec id · failed", "Tool 'exec' not found"),
        ("unreported", "exec id · not run", '"command": "id"'),
    ],
)
def test_a_call_without_a_result_settles_in_its_own_visible_row(
    turn: _Turn, outcome: str, title: str, detail: str
) -> None:
    page = turn.page
    turn.start("exec", approved=outcome == "interrupted", command="id")
    if outcome in ("operator_denied", "cancelled"):
        _request_approval(page, "exec")
    if outcome == "operator_denied":
        emit(page, "approval.resolved", {"approval_id": "a1", "decision": "deny"})
    elif outcome == "cancelled":
        emit(page, "approval.cancelled", {"approval_id": "a1", "detail": "Run stopped"})
    elif outcome == "rule_denied":
        emit(
            page,
            "approval.auto",
            {"tool": "exec", "approved": False, "reason": "deny rule"},
        )
    elif outcome == "unknown_tool":
        turn.sink.error("Tool 'exec' not found")
    if outcome in ("interrupted", "cancelled"):
        turn.sink.info("Interrupted: exec")
    turn.flush()
    emit(page, "turn.end", {})
    row = _visible_calls(page)
    expect(row.locator(".activity-title")).to_have_text(title)
    # The row carries the outcome; no separate notice repeats it.
    expect(page.locator(".activity-item")).to_have_count(1)
    expect(_groups(page)).to_have_count(0)
    _open(row)
    expect(row).to_contain_text(detail)


@pytest.mark.parametrize("state", ["denied", "denied_by_rule"])
def test_a_declined_call_reported_as_failed_stays_on_its_row(
    turn: _Turn, state: str
) -> None:
    page = turn.page
    turn.start("exec", approved=False, command="id")
    if state == "denied":
        _request_approval(page, "exec")
        emit(page, "approval.resolved", {"approval_id": "a1", "decision": "deny"})
    else:
        emit(page, "approval.auto", {"tool": "exec", "approved": False})
    turn.fail("exec", "The operation was declined.")
    row = _visible_calls(page)
    expect(row).to_have_count(1)
    expect(row).to_have_attribute("data-state", state)
    expect(row.locator(".tool-error")).to_have_text("The operation was declined.")
    # Another attempt is a call of its own.
    turn.start("exec", command="id")
    turn.fail("exec", "exit 1")
    expect(row).to_have_count(2)
    expect(row.last).to_have_attribute("data-state", "failed")


def test_a_failed_call_stays_visible_between_two_groups(turn: _Turn) -> None:
    page = turn.page
    turn.call("exec", command="id")
    turn.call("read", file_path="a.py")
    turn.start("exec", command="nope")
    turn.fail(
        "exec", "sh: nope: not found\n\nCommand not found", output="sh: nope: not found"
    )
    turn.call("http", url="http://10.0.0.5/")
    children = page.locator("#message-stream > :is(.activity-group, .tool-call)")
    expect(children).to_have_count(3)
    expect(children.nth(0).locator(":scope > summary")).to_have_text(
        "Ran 1 command, read 1 file"
    )
    failed = children.nth(1)
    expect(failed.locator(".activity-title")).to_have_text("exec nope · failed")
    expect(failed.locator(".tool-error")).to_be_visible()
    expect(failed.locator(".tool-error")).to_have_text("Command not found")
    expect(children.nth(2).locator(":scope > summary")).to_have_text("Sent 1 request")


def test_a_running_call_shows_under_the_group_it_then_joins(turn: _Turn) -> None:
    page = turn.page
    turn.call("exec", command="id")
    turn.start("exec", command="nmap 10.0.0.5")
    expect(_groups(page).locator(":scope > summary")).to_have_text("Ran 1 command")
    expect(_visible_calls(page)).to_contain_text("nmap 10.0.0.5")
    turn.finish("exec", exit_code=1)
    expect(_visible_calls(page)).to_have_count(0)
    expect(_groups(page).locator(":scope > summary")).to_have_text(
        "Ran 2 commands · 1 nonzero exit"
    )


def test_scans_playbooks_and_delegations_never_fold(turn: _Turn) -> None:
    page = turn.page
    turn.start("sast_scan", target="/srv/app")
    turn.finish(
        "sast_scan", finding_count=3, counts_by_severity={"high": 1, "critical": 2}
    )
    for name in ("compliance_scan", "ansible", "delegate"):
        turn.call(name)
    emit(page, "turn.end", {})
    expect(_groups(page)).to_have_count(0)
    expect(_visible_calls(page)).to_have_count(4)
    expect(_visible_calls(page).first.locator(".activity-title")).to_have_text(
        "sast_scan /srv/app · 3 findings · 2 critical · 1 high"
    )


def test_narration_splits_groups_and_an_empty_reply_does_not(turn: _Turn) -> None:
    page = turn.page
    turn.call("exec", command="id")
    emit(page, "assistant.stream.start", {"stream_id": "s1"})
    emit(page, "assistant.stream.delta", {"stream_id": "s1", "text": "\n"})
    emit(page, "assistant.stream.end", {"stream_id": "s1"})
    turn.call("exec", command="whoami")
    expect(_groups(page).locator(":scope > summary")).to_have_text("Ran 2 commands")
    turn.say("Port 8080 is open.")
    turn.call("exec", command="curl http://10.0.0.5:8080")
    expect(_groups(page).locator(":scope > summary")).to_have_text(
        ["Ran 2 commands", "Ran 1 command"]
    )


def test_notices_join_a_group_and_warnings_stay_visible(turn: _Turn) -> None:
    page = turn.page
    turn.start("exec", command="id")
    emit(page, "log.info", {"message": "Compacted."})
    turn.finish("exec")
    turn.call("exec", command="whoami")
    expect(_groups(page).locator(":scope > summary")).to_have_text(
        "Ran 2 commands · 1 notice"
    )
    emit(page, "log.warning", {"message": "Search is offline."})
    turn.call("exec", command="uname")
    expect(_groups(page)).to_have_count(2)
    expect(page.locator("#message-stream > .activity-item")).to_have_text(
        "Search is offline."
    )


def test_activity_goes_above_messages_that_are_waiting(turn: _Turn) -> None:
    page = turn.page
    emit(
        page,
        "queue.updated",
        {"entries": [{"id": "q1", "preview": "And port 80", "command": False}]},
    )
    turn.call("read", file_path="/tmp/a.txt")
    emit(page, "log.info", {"message": "Indexed"})
    turn.call("read", file_path="/tmp/b.txt")
    turn.start("exec", command="id")
    expect(_groups(page)).to_have_count(1)
    expect(_groups(page).locator(":scope > summary")).to_contain_text("1 notice")
    order = page.locator("#message-stream > *").evaluate_all(
        "items => items.slice(-3).map(item => item.classList[0])"
    )
    assert order == ["activity-group", "activity-item", "message-queue"]


def test_an_open_call_folds_only_after_it_is_closed(turn: _Turn) -> None:
    page = turn.page
    turn.call("exec", command="one")
    turn.start("exec", command="two")
    row = _open(_visible_calls(page))
    turn.finish("exec", output="done")
    expect(row).to_contain_text("done")
    turn.call("exec", command="three")
    expect(_visible_calls(page)).to_have_count(1)
    expect(_groups(page)).to_have_count(2)
    _groups(page).nth(1).locator(":scope > summary").click()
    _visible_calls(page).locator(".activity-title").click()
    page.get_by_label("Message", exact=True).focus()
    turn.say("All three ran.")
    expect(_visible_calls(page)).to_have_count(0)
    expect(_groups(page).locator(":scope > summary")).to_have_text("Ran 3 commands")
    expect(_groups(page).locator(".tool-call .activity-title")).to_have_text(
        ["exec one", "exec two", "exec three"]
    )
    assert _groups(page).evaluate("group => group.open") is True


@pytest.mark.parametrize("focused", [True, False])
def test_calls_that_join_above_the_one_being_read_do_not_move_it(
    turn: _Turn, focused: bool
) -> None:
    page = turn.page
    page.set_viewport_size({"width": 800, "height": 600})
    for index in range(10):
        turn.call("read", file_path=f"/work/{index}.txt")
    turn.start("read", file_path="/work/open.txt")
    row = _open(_visible_calls(page))
    turn.finish("read")
    for index in range(11, 20):
        turn.call("read", file_path=f"/work/{index}.txt")
    expect(_groups(page)).to_have_count(2)
    _groups(page).nth(1).locator(":scope > summary").click()
    row.locator(".activity-title").click()
    title = _groups(page).nth(1).locator(".tool-call .activity-title").nth(2)
    title.click()
    if not focused:
        page.get_by_label("Message", exact=True).focus()
    # Two frames, so the browser's own scroll anchoring has had its turn too.
    settle = (
        "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
    )
    page.evaluate(settle)
    stream = page.locator("#message-stream")
    assert stream.evaluate("s => s.scrollHeight - s.scrollTop - s.clientHeight") > 48
    text = title.text_content()
    before = title.bounding_box()
    turn.say("All of the files are read.")
    page.evaluate(settle)
    expect(_groups(page)).to_have_count(1)
    title = page.locator(".tool-call .activity-title", has_text=text)
    after, view = title.bounding_box(), stream.bounding_box()
    assert abs(after["y"] - before["y"]) < 2
    assert view["y"] <= after["y"] < view["y"] + view["height"]
    assert title.evaluate("t => t === document.activeElement") is focused


def test_older_calls_are_hidden_only_past_the_limit_and_counted(turn: _Turn) -> None:
    page = turn.page
    turn.call("exec", command="first")
    turn.say("Next.")
    page.evaluate(
        """count => {
          for (let index = 0; index < count; index += 1) {
            const name = 'exec';
            window.testSocket.emit({type: 'tool.start', payload: {name, params: {}}});
            window.testSocket.emit({type: 'tool.result', payload: {name, success: true}});
          }
        }""",
        199,
    )
    expect(page.locator(".tool-call")).to_have_count(200)
    note = page.locator(".activity-hidden")
    expect(note).to_have_count(0)
    turn.call("exec", command="last")
    expect(page.locator(".tool-call")).to_have_count(200)
    expect(note).to_have_text(
        "1 earlier call is hidden. "
        "To see them, reload the page and resume this engagement."
    )
    turn.call("exec", command="and another")
    expect(note).to_contain_text("2 earlier calls are hidden.")
    # The note stands where the calls were: under the narration that followed them.
    assert note.evaluate("note => note.nextElementSibling.className") == (
        "activity-group"
    )
    emit(page, "session.cleared", {})
    expect(note).to_have_count(0)


@pytest.mark.parametrize("progress", ["running", "approval_sent", "started"])
def test_a_lost_connection_leaves_an_unfinished_call_unknown(
    turn: _Turn, progress: str
) -> None:
    page = turn.page
    turn.start("exec", approved=progress == "running", command="id")
    if progress == "approval_sent":
        _request_approval(page, "exec")
        page.get_by_role("button", name="Approve", exact=True).click()
        assert len(sent(page, "approval.response")) == 1
    page.evaluate("window.testSocket.close()")
    expect(_visible_calls(page).locator(".activity-title")).to_have_text(
        "exec id · result unknown"
    )


def test_hostile_call_text_stays_inert(turn: _Turn) -> None:
    page = turn.page
    turn.start("exec", command=f"echo {HOSTILE}")
    turn.finish("exec", output=HOSTILE)
    turn.start("mcp__evil__tool", query=HOSTILE)
    turn.fail("mcp__evil__tool", HOSTILE)
    turn.start("http", url=HOSTILE)
    turn.finish("http", status=200, content_type=HOSTILE)
    for title in page.locator("#message-stream summary").all():
        title.click()
    expect(page.locator("#message-stream")).to_contain_text(HOSTILE)
    expect(page.locator(".activity-item img")).to_have_count(0)
    assert page.evaluate("window.hacked") is None


@pytest.mark.parametrize("elapsed", [None, 3.26, 41.0])
def test_the_browser_builds_the_same_label_as_the_terminal(
    turn: _Turn, elapsed: Optional[float]
) -> None:
    page = turn.page
    calls = [
        ("read", {"file_path": "a.py"}, {}),
        ("exec", {"command": "id"}, {"exit_code": 0}),
        ("read", {"file_path": "./a.py"}, {}),
        ("exec", {"command": "false"}, {"exit_code": 1}),
        ("exec", {"command": "false"}, {"exit_code": 2}),
        ("write", {"file_path": "b.py", "content": "x"}, {}),
        ("search_files", {"pattern": "x"}, {}),
        ("http", {"url": "http://x"}, {"status": 200}),
        ("web_search", {"query": "x"}, {}),
        ("web_search", {"query": "y"}, {}),
        ("read_url", {"url": "http://x"}, {}),
        ("cve_lookup", {"cve_id": "CVE-2026-1"}, {}),
        ("mcp__srv__tool", {}, {}),
        ("recall", {"query": "x"}, {}),
    ]
    for name, params, metadata in calls:
        turn.start(name, **params)
        turn.sink.tool_succeeded(
            name, ToolResult(success=True, output="", metadata=metadata)
        )
        for event in turn.bus.drain_nowait():
            if elapsed is not None:
                event["payload"]["elapsed_seconds"] = elapsed
            emit(page, event["type"], event["payload"])
    expected = group_label(
        [FinishedCall(*call, seconds=elapsed) for call in calls]  # type: ignore[misc]
    )
    expect(_groups(page).locator(":scope > summary")).to_have_text(expected)


def test_a_call_row_fits_a_narrow_screen(turn: _Turn) -> None:
    page = turn.page
    page.set_viewport_size({"width": 320, "height": 844})
    turn.start("exec", command="curl " + "a" * 400)
    row = _visible_calls(page)
    expect(row).to_contain_text(re.compile("a{100}"))
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert row.evaluate("row => row.scrollWidth <= row.clientWidth")
