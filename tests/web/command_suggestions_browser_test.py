"""The composer's slash-command menu filters, navigates, and never over-sends."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .agent_panel_browser_test import emit

COMMANDS = [
    {"name": "/help", "scope": "client", "summary": "List the commands.", "args": []},
    {
        "name": "/clear",
        "scope": "server",
        "summary": "Clear conversation history.",
        "args": [],
    },
    {
        "name": "/mode",
        "scope": "server",
        "summary": "Show or switch the mode.",
        "args": [
            {"value": "red", "summary": "Offensive operations."},
            {"value": "purple", "summary": "Full methodology."},
            {"value": "blue", "summary": "Defensive operations."},
        ],
    },
]


@pytest.fixture
def console(dashboard: Page) -> Page:
    emit(dashboard, "session.ready", {"provider_ready": True, "commands": COMMANDS})
    return dashboard


def message(page: Page) -> Any:
    return page.get_by_label("Message", exact=True)


def menu(page: Page):
    return page.locator("#command-suggestions")


def options(page: Page):
    return page.locator(".command-suggestion")


def sent_messages(page: Page) -> list[dict[str, Any]]:
    return page.evaluate(
        "() => window.sentEvents.filter(event => event.type === 'user.message')"
    )


def test_menu_opens_on_slash_and_filters_by_prefix(console: Page) -> None:
    page = console
    expect(menu(page)).to_be_hidden()
    message(page).fill("/")
    expect(menu(page)).to_be_visible()
    expect(options(page)).to_have_count(3)
    message(page).fill("/mo")
    expect(options(page)).to_have_count(1)
    expect(options(page).first).to_contain_text("/mode")
    message(page).fill("/zzz")
    expect(menu(page)).to_be_hidden()


def test_arrow_keys_move_the_active_option(console: Page) -> None:
    page = console
    message(page).fill("/")
    message(page).focus()
    first = options(page).nth(0)
    expect(first).to_have_attribute("aria-selected", "true")
    message(page).press("ArrowDown")
    expect(options(page).nth(1)).to_have_attribute("aria-selected", "true")
    expect(first).to_have_attribute("aria-selected", "false")
    message(page).press("ArrowUp")
    expect(first).to_have_attribute("aria-selected", "true")


def test_tab_completes_a_command_with_args_then_offers_them(console: Page) -> None:
    page = console
    message(page).fill("/mo")
    message(page).focus()
    message(page).press("Tab")
    expect(message(page)).to_have_value("/mode ")
    expect(options(page)).to_have_count(3)
    message(page).press("Tab")
    expect(message(page)).to_have_value("/mode red")
    assert sent_messages(page) == []


def test_argument_menu_starts_at_first_option_after_choosing_a_command(
    console: Page,
) -> None:
    field = message(console)
    field.fill("/")
    field.press("ArrowUp")
    field.press("Tab")
    expect(field).to_have_value("/mode ")
    expect(options(console).first).to_have_attribute("aria-selected", "true")
    expect(field).to_have_attribute("aria-activedescendant", "command-suggestion-0")
    field.press("ArrowDown")
    field.press("Tab")
    expect(field).to_have_value("/mode purple")
    assert sent_messages(console) == []


def test_an_edit_does_not_apply_the_previous_highlight_to_new_matches(
    console: Page,
) -> None:
    field = message(console)
    field.fill("/mode ")
    field.press("ArrowDown")
    field.fill("/")
    field.press("Tab")
    expect(field).to_have_value("/help")
    assert sent_messages(console) == []


def test_enter_completes_a_partial_command_before_sending(console: Page) -> None:
    page = console
    message(page).fill("/cl")
    message(page).focus()
    message(page).press("Enter")
    # First Enter fills /clear; it must not send, because /clear wipes the chat.
    expect(message(page)).to_have_value("/clear")
    assert sent_messages(page) == []
    message(page).press("Enter")
    sent = sent_messages(page)
    assert len(sent) == 1
    assert sent[0]["message"] == "/clear"


def test_typing_a_full_command_sends_on_one_enter(console: Page) -> None:
    page = console
    message(page).fill("/mode blue")
    message(page).focus()
    message(page).press("Enter")
    sent = sent_messages(page)
    assert len(sent) == 1
    assert sent[0]["message"] == "/mode blue"
    expect(menu(page)).to_be_hidden()


def test_help_runs_in_the_browser_without_sending(console: Page) -> None:
    page = console
    message(page).fill("/help")
    message(page).focus()
    message(page).press("Enter")
    assert sent_messages(page) == []
    expect(message(page)).to_have_value("")
    reply = page.locator(".command-reply")
    expect(reply.locator(".command-reply-title")).to_have_text("Commands")
    expect(reply.locator("dt").filter(has_text="/mode blue")).to_have_count(1)
    expect(page.locator(".message.user")).to_have_text("You/help")
    expect(page.locator(".message.assistant")).to_have_count(0)


def expanded(page: Page) -> bool:
    return page.evaluate("() => document.body.classList.contains('console-expanded')")


def test_escape_closes_the_menu_without_exiting_fullscreen(console: Page) -> None:
    page = console
    page.locator("#expand-toggle").click()
    assert expanded(page)
    message(page).fill("/mo")
    message(page).focus()
    message(page).press("Escape")
    expect(menu(page)).to_be_hidden()
    # The menu claimed the key, so fullscreen must survive the same Escape.
    assert expanded(page)
    # A second Escape, with the menu closed, now exits fullscreen as before.
    message(page).press("Escape")
    assert not expanded(page)


def test_escape_keeps_suggestions_closed_on_refocus(console: Page) -> None:
    field = message(console)
    field.fill("/mo")
    expect(menu(console)).to_be_visible()
    field.press("Escape")
    console.locator("#provider-picker").focus()
    field.focus()
    expect(menu(console)).to_be_hidden()
    expect(field).to_have_attribute("aria-expanded", "false")
    field.press("Enter")
    assert [event["message"] for event in sent_messages(console)] == ["/mo"]


def test_dismissed_suggestions_wait_for_the_next_edit(console: Page) -> None:
    field = message(console)
    field.fill("/mo")
    field.press("Escape")
    emit(console, "session.ready", {"provider_ready": True, "commands": COMMANDS})
    expect(menu(console)).to_be_hidden()
    field.press("d")
    expect(menu(console)).to_be_visible()
    expect(options(console).first).to_contain_text("/mode")


def test_clicking_an_option_completes_and_keeps_focus(console: Page) -> None:
    page = console
    message(page).fill("/mode ")
    options(page).filter(has_text="blue").click()
    expect(message(page)).to_have_value("/mode blue")
    expect(message(page)).to_be_focused()
    assert sent_messages(page) == []


def assert_help_ran_locally(page: Page) -> None:
    expect(page.locator(".command-reply-title")).to_have_text("Commands")
    expect(message(page)).to_have_value("")
    assert sent_messages(page) == []


@pytest.mark.parametrize("action", ["enter", "send", "escape"])
def test_mixed_case_help_stays_local(console: Page, action: str) -> None:
    field = message(console)
    field.fill("/HeLp")
    if action == "send":
        console.get_by_role("button", name="Send message").click()
    else:
        if action == "escape":
            field.press("Escape")
        field.press("Enter")

    assert_help_ran_locally(console)


def test_mixed_case_command_does_not_choose_an_argument(console: Page) -> None:
    field = message(console)
    field.fill("/MoDe ")
    expect(options(console)).to_have_count(3)
    field.press("Enter")
    assert [event["message"] for event in sent_messages(console)] == ["/MoDe"]


def test_send_button_runs_help_in_the_browser(console: Page) -> None:
    page = console
    message(page).fill("/help")
    page.get_by_role("button", name="Send message").click()
    assert_help_ran_locally(page)


def test_enter_after_dismissing_the_menu_still_runs_help_locally(
    console: Page,
) -> None:
    page = console
    message(page).fill("/help")
    message(page).focus()
    message(page).press("Escape")
    expect(menu(page)).to_be_hidden()
    message(page).press("Enter")
    assert_help_ran_locally(page)


def test_enter_submits_a_bare_command_whose_args_are_optional(console: Page) -> None:
    page = console
    message(page).fill("/mode")
    message(page).focus()
    message(page).press("Enter")
    sent = sent_messages(page)
    assert [event["message"] for event in sent] == ["/mode"]


def test_enter_after_tab_reports_the_mode_rather_than_switching(
    console: Page,
) -> None:
    page = console
    message(page).fill("/mo")
    message(page).focus()
    message(page).press("Tab")
    expect(message(page)).to_have_value("/mode ")
    expect(options(page)).to_have_count(3)
    # The first option is only highlighted by default, not chosen.
    message(page).press("Enter")
    sent = sent_messages(page)
    assert [event["message"] for event in sent] == ["/mode"]


def test_enter_completes_an_argument_the_user_chose(console: Page) -> None:
    page = console
    message(page).fill("/mode ")
    message(page).focus()
    message(page).press("ArrowDown")
    message(page).press("Enter")
    expect(message(page)).to_have_value("/mode purple")
    message(page).fill("/mode re")
    message(page).press("Enter")
    expect(message(page)).to_have_value("/mode red")
    assert sent_messages(page) == []


def test_menu_aligns_to_composer_and_dismisses_on_blur(console: Page) -> None:
    page = console
    page.set_viewport_size({"width": 390, "height": 844})
    message(page).fill("/mo")
    expect(menu(page)).to_be_in_viewport(ratio=0.99)
    field = page.locator(".composer-field").bounding_box()
    popup = menu(page).bounding_box()
    assert field and popup
    assert abs(field["x"] - popup["x"]) < 1
    assert abs(field["width"] - popup["width"]) < 1
    assert popup["y"] + popup["height"] <= field["y"]

    page.locator("#provider-picker").focus()
    expect(menu(page)).to_be_hidden()
    expect(message(page)).to_have_attribute("aria-expanded", "false")
    message(page).focus()
    expect(menu(page)).to_be_visible()
    expect(message(page)).to_have_value("/mo")
    assert sent_messages(page) == []
