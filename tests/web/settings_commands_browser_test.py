"""The settings commands appear in the menu and update the console on change."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .agent_panel_browser_test import emit
from .browser_support import last_request, start_conversation

# Mirrors the real catalog shape for /autonomy /verbosity /approval.
COMMANDS = [
    {"name": "/help", "scope": "client", "summary": "List the commands.", "args": []},
    {"name": "/clear", "scope": "server", "summary": "Clear history.", "args": []},
    {
        "name": "/approval",
        "scope": "server",
        "summary": "Change tool-approval gating only (not narration).",
        "args": [
            {"value": "strict", "summary": "Approve everything."},
            {"value": "normal", "summary": "Default gating."},
            {"value": "permissive", "summary": "Fewer prompts."},
            {"value": "yolo", "summary": "Bypass approvals."},
        ],
    },
    {
        "name": "/verbosity",
        "scope": "server",
        "summary": "Change narration verbosity only (not approval gating).",
        "args": [{"value": "quiet", "summary": "No narration."}],
    },
]


@pytest.fixture
def console(dashboard: Page) -> Page:
    emit(dashboard, "session.ready", {"provider_ready": True, "commands": COMMANDS})
    return dashboard


@pytest.mark.parametrize(
    "text", ["/VerBosity quiet", "/verbosity QUIET", "/verbosity   quiet"]
)
def test_enter_submits_a_complete_setting_as_typed(console: Page, text: str) -> None:
    field = console.get_by_label("Message", exact=True)
    field.fill(text)
    expect(console.locator(".command-suggestion")).to_have_count(1)
    field.press("Enter")
    assert [
        event["message"]
        for event in sent_events(console)
        if event["type"] == "user.message"
    ] == [text]


def test_enter_only_completes_a_partial_setting(console: Page) -> None:
    field = console.get_by_label("Message", exact=True)
    field.fill("/VerBosity qui")
    field.press("Enter")
    expect(field).to_have_value("/verbosity quiet")
    assert not any(event["type"] == "user.message" for event in sent_events(console))


def test_menu_offers_the_settings_commands(console: Page) -> None:
    page = console
    page.get_by_label("Message", exact=True).fill("/a")
    options = page.locator(".command-suggestion")
    expect(options).to_have_count(1)
    expect(options.first).to_contain_text("/approval")
    # Typing the command and a space surfaces its enum options.
    page.get_by_label("Message", exact=True).fill("/approval ")
    expect(page.locator(".command-suggestion")).to_have_count(4)


def test_settings_changed_updates_activity_and_approval_chip(console: Page) -> None:
    page = console
    start_conversation(page)
    emit(
        page,
        "settings.changed",
        {
            "setting": "approval",
            "title": "Approval mode switched to strict",
            "detail": "Approve everything.",
            "approval_mode": "strict",
        },
    )
    expect(page.locator("#approval-state")).to_have_text("strict")
    expect(page.locator("#message-stream")).to_contain_text(
        "Approval mode switched to strict"
    )


def test_settings_info_reports_without_sending(console: Page) -> None:
    page = console
    start_conversation(page)
    emit(
        page,
        "settings.info",
        {
            "setting": "verbosity",
            "title": "Verbosity: standard",
            "detail": "Balanced narration.",
        },
    )
    expect(page.locator("#message-stream")).to_contain_text("Verbosity: standard")


def sent_events(page: Page) -> list[dict]:
    return page.evaluate("window.sentEvents || []")


def test_approval_picker_enables_yolo_by_default(console: Page) -> None:
    page = console
    expect(page.locator('[data-approval-mode="normal"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator('[data-approval-mode="yolo"]')).to_be_enabled()
    expect(page.locator('[data-approval-mode="strict"]')).to_be_enabled()


def test_approval_picker_follows_server_confirmation(console: Page) -> None:
    page = console
    page.locator('[data-approval-mode="strict"]').click()
    assert {"type": "settings.approval", "approval_mode": "strict"} in sent_events(page)
    # Nothing moves until the server confirms the change.
    expect(page.locator('[data-approval-mode="normal"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    emit(
        page,
        "settings.changed",
        {"setting": "approval", "title": "t", "approval_mode": "strict"},
    )
    expect(page.locator('[data-approval-mode="strict"]')).to_have_attribute(
        "aria-pressed", "true"
    )


def test_approval_picker_stays_enabled_during_a_run(console: Page) -> None:
    page = console
    page.get_by_label("Message", exact=True).fill("scan the target")
    page.get_by_label("Message", exact=True).press("Enter")
    expect(page.get_by_label("Message", exact=True)).to_be_disabled()
    expect(page.locator('[data-approval-mode="permissive"]')).to_be_enabled()


def test_yolo_switches_without_confirmation(console: Page) -> None:
    page = console
    dialogs = []

    def dismiss_dialog(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", dismiss_dialog)
    page.locator('[data-approval-mode="yolo"]').click()
    assert {"type": "settings.approval", "approval_mode": "yolo"} in sent_events(page)
    assert dialogs == []
    emit(
        page,
        "settings.changed",
        {"setting": "approval", "title": "t", "approval_mode": "yolo"},
    )
    expect(page.locator('[data-approval-mode="yolo"]')).to_have_attribute(
        "aria-pressed", "true"
    )


def approval_requests(page: Page) -> list[str]:
    return [
        event["approval_mode"]
        for event in sent_events(page)
        if event.get("type") == "settings.approval"
    ]


def test_reverting_a_pending_change_is_sent(console: Page) -> None:
    page = console
    page.locator('[data-approval-mode="permissive"]').click()
    page.locator('[data-approval-mode="normal"]').click()
    assert approval_requests(page) == ["permissive", "normal"]
    for mode in ("permissive", "normal"):
        emit(
            page,
            "settings.changed",
            {"setting": "approval", "title": "t", "approval_mode": mode},
        )
    expect(page.locator('[data-approval-mode="normal"]')).to_have_attribute(
        "aria-pressed", "true"
    )


def test_repeating_a_pending_change_is_not_resent(console: Page) -> None:
    page = console
    page.locator('[data-approval-mode="strict"]').click()
    page.locator('[data-approval-mode="strict"]').click()
    assert approval_requests(page) == ["strict"]


def test_refused_change_does_not_swallow_the_next_click(console: Page) -> None:
    page = console
    page.locator('[data-approval-mode="strict"]').click()
    emit(page, "error", {"detail": "Wait for the engagement to open."})
    page.locator('[data-approval-mode="strict"]').click()
    assert approval_requests(page) == ["strict", "strict"]


def test_unsupported_command_is_answered_in_the_conversation(console: Page) -> None:
    page = console
    detail = "Unknown command: /aproval. Did you mean /approval?"
    emit(page, "command.unsupported", {"detail": detail})
    expect(page.locator(".message.assistant").last).to_have_text(f"Kerkov{detail}")


def test_effort_selector_sends_the_command_and_follows_the_server(
    console: Page,
) -> None:
    page = console
    emit(page, "session.ready", {"provider_ready": True, "reasoning_effort": "low"})
    effort = page.get_by_label("Reasoning effort")
    expect(effort).to_have_value("low")
    page.get_by_label("Message", exact=True).fill("a draft")

    effort.select_option("high")
    request = last_request(page, "user.message")
    assert request["message"] == "/effort high"
    expect(effort).to_be_disabled()

    emit(
        page,
        "settings.changed",
        {"setting": "effort", "title": "t", "reasoning_effort": "high"},
    )
    emit(page, "user.message.complete", {"message_id": request["message_id"]})
    expect(effort).to_be_enabled()
    expect(effort).to_have_value("high")
    expect(page.get_by_label("Message", exact=True)).to_have_value("a draft")


def test_refused_effort_returns_to_the_confirmed_level(console: Page) -> None:
    page = console
    effort = page.get_by_label("Reasoning effort")
    effort.select_option("max")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.rejected", {"message_id": message_id, "detail": "Busy."})
    expect(effort).to_have_value("medium")


def test_typed_effort_command_updates_the_selector(console: Page) -> None:
    page = console
    emit(
        page,
        "settings.changed",
        {"setting": "effort", "title": "t", "reasoning_effort": "xhigh"},
    )
    expect(page.get_by_label("Reasoning effort")).to_have_value("xhigh")


@pytest.mark.parametrize("width", [1440, 390])
def test_effort_levels_stay_on_one_line_whichever_is_selected(
    console: Page, width: int
) -> None:
    page = console
    page.set_viewport_size({"width": width, "height": 900})
    effort = page.get_by_label("Reasoning effort")
    if not effort.evaluate("s => getComputedStyle(s).appearance === 'base-select'"):
        pytest.skip("Only the customizable picker exposes option geometry")
    levels = effort.locator("option").evaluate_all("all => all.map(o => o.value)")
    widths = set()
    for level in levels:
        emit(
            page,
            "settings.changed",
            {"setting": "effort", "title": "t", "reasoning_effort": level},
        )
        expect(effort).to_have_value(level)
        effort.click()
        expect(effort.locator("option").first).to_be_visible()
        wrapped = effort.locator("option").evaluate_all("""all => all.filter(option => {
          const text = document.createRange();
          text.selectNodeContents(option);
          return text.getClientRects().length > 1;
        }).map(option => option.value)""")
        assert wrapped == [], f"levels wrap while {level} is selected"
        widths.add(effort.evaluate("s => s.getBoundingClientRect().width"))
        page.keyboard.press("Escape")
        expect(effort.locator("option").first).to_be_hidden()
    assert len(widths) == 1, "the selector changes width with the level"
