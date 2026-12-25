"""Workspace navigation preserves the shared engagement and setup flows."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .browser_support import change_role, start_conversation
from .inventory_panel_browser_test import emit, last_request, sent


def test_docs_opens_the_console_guide_in_a_separate_tab(dashboard: Page) -> None:
    link = dashboard.get_by_role("link", name="Docs (opens in a new tab)", exact=True)
    expect(link).to_be_visible()
    expect(link).to_have_attribute(
        "href", "https://kerkov-security.github.io/kerkov/guides/web-console/"
    )
    expect(link).to_have_attribute("target", "_blank")
    assert {"noopener", "noreferrer"} <= set((link.get_attribute("rel") or "").split())


def test_welcome_cards_suggest_roles_without_switching_or_starting_runs(
    dashboard: Page,
) -> None:
    page = dashboard
    expect(page.locator(".welcome-description")).to_contain_text("Purple mode")
    page.locator("#message-input").fill("Keep my draft")
    for card, view, roles in (
        ("compliance-welcome", "compliance", "Blue or Purple"),
        ("welcome-ctf", "ctf", "Red"),
    ):
        button = page.locator(f"#{card}")
        expect(button.locator("small")).to_have_text(f"For {roles}")
        button.click()
        expect(page.locator(f"#{view}-view")).to_be_visible()
        page.locator("#conversation-tab").click()
        expect(page.locator("#mode-name")).to_have_text("Purple")
        expect(page.locator("#message-input")).to_have_value("Keep my draft")
    assert sent(page, "user.message") == []
    assert sent(page, "compliance.run") == []


def test_workflows_preserve_draft_and_do_not_start_runs(dashboard):
    page = dashboard
    page.locator("#welcome-proving-ground").click()
    expect(page.locator("#vulnhub")).to_be_visible()
    expect(page.locator("#ctf-start")).to_be_hidden()
    expect(page.locator("#htb-open")).to_be_hidden()
    assert sent(page, "vulnhub.search") == []
    page.locator("#conversation-tab").click()
    page.locator("#message-input").fill("Review the authorized target")
    page.locator("#ctf-tab").click()
    expect(page.locator("#ctf-view")).to_be_visible()
    expect(page.locator("#ctf-view .htb-connection-state")).to_have_text(
        "Open setup to check the saved connection."
    )
    expect(page.locator(".site-header #htb-open")).to_have_count(0)
    expect(page.locator("#vulnhub")).to_be_hidden()
    page.locator("#ctf-targets").click()
    expect(page.locator("#inventory-view")).to_be_visible()
    page.locator("#settings-tab").click()
    expect(page.locator("#settings-view")).to_be_visible()
    page.locator("#conversation-tab").click()
    expect(page.locator("#message-input")).to_have_value("Review the authorized target")
    assert sent(page, "user.message") == []
    assert sent(page, "compliance.run") == []
    page.get_by_role("button", name="Engagements", exact=True).click()
    expect(page.locator("#engagement-view")).to_be_visible()


def test_vertical_navigation_keyboard_order(dashboard):
    page = dashboard
    tab = page.locator("#conversation-tab")
    tab.focus()
    tab.press("ArrowDown")
    expect(page.locator("#inventory-tab")).to_be_focused()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    expect(page.locator("#compliance-tab")).to_be_focused()
    page.keyboard.press("ArrowDown")
    expect(page.locator("#ctf-tab")).to_be_focused()
    expect(page.locator("#ctf-view")).to_be_visible()
    page.keyboard.press("ArrowDown")
    expect(page.locator("#proving-ground-tab")).to_be_focused()
    expect(page.locator("#proving-ground-view")).to_be_visible()
    page.keyboard.press("End")
    expect(page.locator("#settings-tab")).to_be_focused()
    page.keyboard.press("Home")
    expect(page.locator("#conversation-tab")).to_be_focused()
    expect(page.locator('.workspace-tab[tabindex="0"]')).to_have_count(1)


def test_settings_and_ctf_share_htb_setup_and_status(dashboard):
    page = dashboard
    page.locator("#settings-tab").click()
    page.locator("#htb-settings-open").click()
    request = last_request(page, "htb.status")
    emit(page, "htb.status", {"request_id": request["request_id"], "configured": True})
    expect(page.locator("#htb-settings-open")).to_have_text("Manage HTB")
    page.locator("#htb-close").click()
    page.locator("#ctf-tab").click()
    expect(page.locator("#htb-open")).to_have_text("Manage HTB")
    expect(page.locator("#ctf-view .htb-connection-state")).to_contain_text(
        "App Token configured"
    )
    page.locator("#htb-open").click()
    expect(page.locator("#htb-dialog")).to_be_visible()
    assert sent(page, "htb.configure") == []
    assert sent(page, "user.message") == []


@pytest.mark.parametrize("width", [320, 390, 768, 1024, 1440])
def test_navigation_and_workflows_fit_viewport(dashboard, width):
    page = dashboard
    page.set_viewport_size({"width": width, "height": 900})
    for view in ["conversation", "ctf", "proving-ground", "settings", "compliance"]:
        page.locator(f"#{view}-tab").click()
        expect(page.locator(f"#{view}-view")).to_be_visible()
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        ), view


def test_session_context_can_collapse_without_changing_settings(dashboard):
    page = dashboard
    page.locator(".session-details > summary").click()
    expect(page.locator("#approval-picker")).to_be_hidden()
    page.locator(".session-details > summary").click()
    expect(page.locator("#approval-picker")).to_be_visible()
    assert sent(page, "settings.approval") == []


def test_compact_tabs_scroll_without_switching_and_follow_keyboard_focus(
    dashboard: Page,
) -> None:
    page = dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    tabs = page.get_by_role("tablist", name="Workspace views")
    expect(tabs).to_have_attribute("aria-orientation", "horizontal")
    expect(page.locator("#inventory-tab")).to_be_in_viewport(ratio=0.99)
    page.get_by_role("button", name="Scroll tabs right").click()
    expect(page.locator("#network-tab")).to_be_in_viewport(ratio=0.99)
    expect(page.locator("#conversation-view")).to_be_visible()
    page.get_by_role("button", name="Scroll tabs left").click()
    expect(page.locator("#conversation-tab")).to_be_in_viewport(ratio=0.99)

    page.locator("#conversation-tab").press("End")
    expect(page.locator("#settings-tab")).to_be_focused()
    expect(page.locator("#settings-tab")).to_be_in_viewport(ratio=0.99)
    page.set_viewport_size({"width": 1280, "height": 800})
    expect(tabs).to_have_attribute("aria-orientation", "vertical")
    expect(page.locator("#settings-view")).to_be_visible()
    assert sent(page, "user.message") == []


def test_compact_scroll_buttons_keep_focus_at_the_ends(dashboard: Page) -> None:
    page = dashboard
    page.set_viewport_size({"width": 390, "height": 844})
    left = page.get_by_role("button", name="Scroll tabs left")
    right = page.get_by_role("button", name="Scroll tabs right")
    right.press("Enter")
    expect(left).to_be_enabled()
    left.press("Enter")
    expect(left).to_be_disabled()
    expect(left).to_be_focused()
    page.keyboard.press("Tab")
    expect(page.locator("#conversation-tab")).to_be_focused()

    page.keyboard.press("End")
    expect(right).to_be_disabled()
    left.press("Enter")
    expect(right).to_be_enabled()
    right.press("Enter")
    expect(right).to_be_disabled()
    expect(right).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(page.locator("#settings-tab")).to_be_focused()
    expect(page.locator("#settings-view")).to_be_visible()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_mode_picker_recolors_the_workspace_after_confirmation(
    dashboard: Page, theme: str
) -> None:
    page = dashboard
    page.emulate_media(reduced_motion="reduce")
    root = page.locator("html")
    if root.get_attribute("data-theme") != theme:
        page.locator("#theme-toggle").click()
    logo = page.locator(".welcome-art img:visible")
    expected_logo = f"/static/console/brand/kerkov-{theme}.png"
    expect(logo).to_have_attribute("src", expected_logo)

    def palette() -> list[str]:
        return page.evaluate("""() => [
          getComputedStyle(document.querySelector('#send-button')).backgroundColor,
          getComputedStyle(document.querySelector('#conversation-tab')).color,
          getComputedStyle(document.querySelector('.workspace-navigation')).backgroundColor
        ]""")

    colors = {"purple": palette()}
    current = "purple"
    for mode in ("red", "blue", "purple"):
        change_role(page, mode)
        expect(page.locator("#mode-dialog")).to_be_hidden()
        expect(page.locator("#mode-picker")).to_be_disabled()
        expect(page.locator("#mode-name")).to_have_text(current.title())
        request = last_request(page, "user.message")
        assert request["message"] == f"/mode {mode}"
        message_id = request["message_id"]
        emit(
            page,
            "user.message.accepted",
            {"message_id": message_id, "stoppable": False},
        )
        assert palette() == colors[current]
        emit(page, "mode.changed", {"from": current, "to": mode, "name": mode.title()})
        emit(page, "user.message.complete", {"message_id": message_id})
        expect(root).to_have_attribute("data-theme", theme)
        expect(root).to_have_attribute("data-workspace-mode", mode)
        expect(page.locator("#mode-name")).to_have_text(mode.title())
        expect(page.locator("#mode-picker")).to_be_focused()
        expect(logo).to_have_attribute("src", expected_logo)
        expect(page.locator("#welcome-assets")).to_be_visible()
        if mode in colors:
            assert palette() == colors[mode]
        colors[mode] = palette()
        current = mode
    for component in zip(*colors.values()):
        assert len(set(component)) == 3


def test_role_picker_cancel_preserves_the_draft_and_current_role(
    dashboard: Page,
) -> None:
    page = dashboard
    page.set_viewport_size({"width": 320, "height": 568})
    draft = page.locator("#message-input")
    draft.fill("Keep my draft")
    picker = page.get_by_role("button", name="Role Purple", exact=True)
    picker.press("Enter")
    dialog = page.get_by_role("dialog", name="Change team role")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("conversation and workspace stay open")
    expect(dialog).to_contain_text("stops running agents and clears approvals")
    expect(page.locator("#mode-objective-warning")).to_be_hidden()
    assert dialog.evaluate("element => element.scrollWidth <= element.clientWidth")
    role = page.get_by_label("Team role", exact=True)
    expect(role).to_be_focused()
    expect(role).to_have_value("purple")
    expect(page.locator("#mode-apply")).to_be_disabled()
    role.select_option("blue")
    expect(page.locator("#mode-apply")).to_be_enabled()
    role.select_option("purple")
    expect(page.locator("#mode-apply")).to_be_disabled()
    role.select_option("blue")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(picker).to_be_focused()
    picker.click()
    expect(role).to_have_value("purple")
    page.locator("#mode-cancel").click()
    expect(dialog).to_be_hidden()
    expect(draft).to_have_value("Keep my draft")
    assert sent(page, "user.message") == []


def test_role_picker_closes_on_disconnect(dashboard: Page) -> None:
    page = dashboard
    page.locator("#mode-picker").click()
    page.locator("#mode-select").select_option("blue")
    page.evaluate("window.testSocket.close()")
    expect(page.locator("#mode-dialog")).to_be_hidden()
    expect(page.locator("#mode-picker")).to_be_disabled()
    assert sent(page, "user.message") == []


def test_role_change_warns_before_ending_an_active_objective(dashboard: Page) -> None:
    page = dashboard
    emit(page, "mode.changed", {"to": "red", "name": "Red", "workflow": "ctf"})
    page.locator("#mode-picker").click()
    expect(page.locator("#mode-objective-warning")).to_be_visible()
    emit(page, "mode.changed", {"to": "blue", "name": "Blue", "workflow": None})
    expect(page.locator("#mode-dialog")).to_be_hidden()
    page.locator("#mode-picker").click()
    expect(page.locator("#mode-objective-warning")).to_be_hidden()
    expect(page.locator("#mode-select")).to_have_value("blue")
    assert sent(page, "user.message") == []


def test_welcome_mode_switch_keeps_background_notices_and_shortcuts(
    dashboard: Page,
) -> None:
    page = dashboard
    emit(page, "log.warning", {"message": "Provider not ready"})
    change_role(page, "blue")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.accepted", {"message_id": message_id, "stoppable": False})
    emit(page, "log.warning", {"message": "Connection interrupted"})
    emit(page, "mode.changed", {"from": "purple", "to": "blue", "name": "Blue"})
    emit(page, "user.message.complete", {"message_id": message_id})

    expect(page.locator("#welcome-assets")).to_be_visible()
    expect(page.locator(".welcome-description")).to_contain_text("Blue mode")
    notices = page.locator("#welcome-notices")
    expect(notices).to_have_text("2 warnings waiting · Show")
    notices.click()
    expect(page.locator(".activity-item")).to_have_text(
        ["Provider not ready", "Connection interrupted"]
    )


def test_rejected_welcome_mode_switch_keeps_draft_and_current_mode(
    dashboard: Page,
) -> None:
    page = dashboard
    message = page.locator("#message-input")
    message.fill("Unsent draft")
    change_role(page, "blue")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.rejected", {"message_id": message_id, "detail": "Busy"})
    expect(page.locator("html")).to_have_attribute("data-workspace-mode", "purple")
    expect(page.locator("#welcome-assets")).to_be_visible()
    expect(message).to_have_value("Unsent draft")
    page.locator("#welcome-notices").click()
    expect(page.locator(".activity-item")).to_contain_text("Busy")


def test_mode_picker_keeps_an_existing_conversation(
    dashboard: Page,
) -> None:
    page = dashboard
    start_conversation(page, "Previous question")
    change_role(page, "blue")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.rejected", {"message_id": message_id, "detail": "Busy"})
    expect(page.locator("html")).to_have_attribute("data-workspace-mode", "purple")
    expect(page.locator("#message-stream")).to_contain_text("Previous question")

    change_role(page, "blue")
    message_id = last_request(page, "user.message")["message_id"]
    emit(page, "user.message.accepted", {"message_id": message_id, "stoppable": False})
    emit(page, "mode.changed", {"from": "purple", "to": "blue", "name": "Blue"})
    emit(page, "user.message.complete", {"message_id": message_id})
    expect(page.locator("html")).to_have_attribute("data-workspace-mode", "blue")
    expect(page.locator("#message-stream")).to_contain_text("Previous question")
    expect(page.locator(".command-reply-title")).to_have_text("Mode switched to Blue")
