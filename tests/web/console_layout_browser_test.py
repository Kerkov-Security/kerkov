"""Exercise the expanded console layout in a real browser with a fake socket."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect

from tests.web.inventory_panel_browser_test import emit
from tests.web.network_map_browser_test import load_network, network_fixture, node
from tests.web.provider_panel_browser_test import catalog, open_picker
from tests.web.stop_controls_browser_test import requests, submit


def fill_stream(page: Page) -> None:
    for index in range(30):
        emit(page, "assistant.message", {"message": f"Finding {index}\n" * 3})


def tool_started(page: Page) -> None:
    emit(page, "tool.start", {"name": "exec", "params": {"command": "id"}})


def stream_gap_below(page: Page) -> float:
    return float(
        page.locator("#message-stream").evaluate(
            "s => s.scrollHeight - s.scrollTop - s.clientHeight"
        )
    )


def stream_height(page: Page) -> float:
    return float(page.locator("#message-stream").evaluate("s => s.clientHeight"))


def expand(page: Page) -> None:
    page.get_by_role("button", name="Expand console", exact=True).click()
    expect(page.locator(".site-header")).to_be_hidden()


def collapse(page: Page) -> None:
    page.get_by_role("button", name="Exit expanded console", exact=True).click()
    expect(page.locator(".site-header")).to_be_visible()


def test_expanded_console_fills_viewport_and_keeps_latest_output_in_view(
    dashboard: Page,
) -> None:
    page = dashboard
    fill_stream(page)
    assert stream_gap_below(page) < 2
    framed_height = stream_height(page)

    page.get_by_role("button", name="Expand console", exact=True).click()
    collapse_button = page.get_by_role(
        "button", name="Exit expanded console", exact=True
    )
    expect(collapse_button).to_be_focused()
    for chrome in (".site-header", ".topbar", ".workspace-footer"):
        expect(page.locator(chrome)).to_be_hidden()
    assert page.locator(".console-panel").bounding_box() == {
        "x": 0,
        "y": 0,
        **page.viewport_size,
    }
    assert stream_height(page) > framed_height
    assert stream_gap_below(page) < 2

    collapse_button.press("Escape")
    expand_button = page.get_by_role("button", name="Expand console", exact=True)
    expect(expand_button).to_be_focused()
    expect(page.locator(".site-header")).to_be_visible()
    assert stream_height(page) == framed_height
    assert stream_gap_below(page) < 2


@pytest.mark.parametrize("height", [600, 300])
def test_expanded_console_fits_short_windows_without_clipping_the_composer(
    dashboard: Page, height: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": 1200, "height": height})
    expand(page)
    layout = page.evaluate("""() => ({
      pageOverflow: document.documentElement.scrollHeight - innerHeight,
      composerBottom: document.querySelector("#composer").getBoundingClientRect().bottom,
      panelBottom: document.querySelector(".console-panel").getBoundingClientRect().bottom,
    })""")
    assert layout["composerBottom"] <= layout["panelBottom"]
    if height == 600:
        assert layout["pageOverflow"] == 0
        assert layout["panelBottom"] == height
    else:
        assert layout["pageOverflow"] > 0


def request_approval(page: Page, index: int) -> None:
    command = f"nmap -sV -p 1-1000 10.0.0.{index}"
    emit(
        page,
        "approval.request",
        {
            "approval_id": f"approval-{index}",
            "tool": "exec",
            "params": {"command": command, "timeout": 120},
            "call": f'exec(command="{command}", timeout=120)',
            "allow_rule_choices": [
                {
                    "decision": "approve_exact",
                    "label": "this exact call",
                    "rule": f'exec: command == "{command}"',
                }
            ],
        },
    )


def approval_layout(page: Page) -> dict[str, float]:
    return page.evaluate("""() => {
      const box = (selector) => document.querySelector(selector).getBoundingClientRect();
      const host = document.querySelector("#conversation-approval-host");
      const buttons = [...host.querySelectorAll("button")].map(b => b.getBoundingClientRect());
      return {
        hostOverflow: host.scrollHeight - host.clientHeight,
        hostTop: box("#conversation-approval-host").top,
        hostBottom: box("#conversation-approval-host").bottom,
        hostHeight: box("#conversation-approval-host").height,
        trayBottom: box("#approval-tray").bottom,
        buttonsBottom: Math.max(...buttons.map(b => b.bottom)),
        composerTop: box("#composer").top,
        composerBottom: box("#composer").bottom,
        conversationHeight: box(".conversation").height,
        conversationBottom: box(".conversation").bottom,
      };
    }""")


@pytest.mark.parametrize("viewport", [(1440, 900), (1280, 720)])
def test_single_approval_fits_without_scrolling_or_a_gap(
    dashboard: Page, viewport: tuple[int, int]
) -> None:
    page = dashboard
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    request_approval(page, 1)
    expect(page.locator("#approval-tray")).to_be_visible()

    layout = approval_layout(page)
    assert layout["hostOverflow"] <= 1
    assert layout["buttonsBottom"] <= layout["hostBottom"]
    assert layout["hostBottom"] - layout["trayBottom"] < 17
    assert layout["composerTop"] - layout["hostBottom"] < 1
    assert layout["composerBottom"] <= layout["conversationBottom"] + 1


def test_queued_approvals_scroll_within_a_capped_tray(dashboard: Page) -> None:
    page = dashboard
    page.set_viewport_size({"width": 1440, "height": 900})
    for index in range(5):
        request_approval(page, index)
    expect(page.locator("#approval-list > .approval")).to_have_count(5)

    layout = approval_layout(page)
    assert layout["hostOverflow"] > 0
    assert layout["hostHeight"] <= layout["conversationHeight"] * 0.65 + 1
    assert layout["composerBottom"] <= layout["conversationBottom"] + 1


def test_conversation_follows_latest_after_layout_changes_in_another_view(
    dashboard: Page,
) -> None:
    page = dashboard
    fill_stream(page)
    expand(page)
    page.locator("#inventory-tab").click()
    collapse(page)
    tool_started(page)
    page.locator("#conversation-tab").click()
    assert stream_gap_below(page) < 2

    tool_started(page)
    assert stream_gap_below(page) < 2


def test_reader_scrolled_back_keeps_their_place_across_views(
    dashboard: Page,
) -> None:
    page = dashboard
    fill_stream(page)
    expand(page)
    page.locator("#message-stream").evaluate("""s => new Promise(resolve => {
      s.addEventListener("scroll", resolve, { once: true });
      s.scrollTop = 0;
    })""")
    page.locator("#inventory-tab").click()
    collapse(page)
    tool_started(page)
    page.locator("#conversation-tab").click()
    assert page.locator("#message-stream").evaluate("s => s.scrollTop") == 0


def test_escape_closes_an_open_agent_report_before_leaving_expanded_view(
    dashboard: Page,
) -> None:
    page = dashboard
    emit(
        page,
        "agent.updated",
        {
            "agent": {
                "id": "agent-config",
                "name": "config-review",
                "task": "Review authentication configuration.",
                "profile": "research",
                "state": "done",
                "current_tool": None,
                "iteration": 4,
                "max_iterations": 12,
                "report": {"status": "completed", "findings": "No issues."},
            }
        },
    )
    expand(page)
    page.locator(".agent-toggle").click()
    open_report = page.get_by_role(
        "button", name="Open report from config-review", exact=True
    )
    open_report.click()
    report = page.locator("#agent-report")
    expect(report).to_be_visible()

    page.get_by_role("button", name="Close agent report").press("Escape")
    expect(report).to_be_hidden()
    expect(page.locator(".site-header")).to_be_hidden()

    open_report.press("Escape")
    expect(page.locator(".site-header")).to_be_visible()


def test_escape_closes_the_provider_dialog_before_leaving_expanded_view(
    dashboard: Page,
) -> None:
    page = dashboard
    catalog(page)
    expand(page)
    open_picker(page)

    page.locator("#provider-model-search").press("Escape")
    expect(page.locator("#provider-dialog")).to_be_hidden()
    expect(page.locator(".site-header")).to_be_hidden()


def test_escape_clears_a_network_selection_before_leaving_expanded_view(
    dashboard: Page,
) -> None:
    page = dashboard
    expand(page)
    load_network(page, *network_fixture())
    gateway = node(page, "host:portal.example.com")
    gateway.click()
    expect(gateway).to_have_attribute("aria-pressed", "true")

    gateway.press("Escape")
    expect(gateway).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".site-header")).to_be_hidden()

    gateway.press("Escape")
    expect(page.locator(".site-header")).to_be_visible()


@pytest.mark.parametrize("width", [320, 1280])
def test_stop_remains_reachable_when_the_header_is_hidden(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 844})
    message_id = submit(page)
    expand(page)
    page.locator("#inventory-tab").click()
    stop = page.get_by_role("button", name="Stop main run", exact=True)
    expect(stop).to_be_in_viewport(ratio=0.99)
    stop.click()
    assert requests(page, "user.message.stop") == [
        {"type": "user.message.stop", "message_id": message_id}
    ]
    expect(page.locator("#stop-button")).to_be_disabled()
    collapse(page)
    expect(page.locator(".site-header #stop-button")).to_be_in_viewport(ratio=0.99)


@pytest.mark.parametrize(
    "width,height", [(1280, 720), (768, 900), (390, 844), (320, 640)]
)
def test_welcome_actions_and_composer_fit_together(
    dashboard: Page, width: int, height: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": height})
    logo = page.locator(".welcome-art img:visible")
    expect(logo).to_be_in_viewport(ratio=0.99)
    assert logo.evaluate("""img => {
      const logo = img.getBoundingClientRect();
      const title = document.getElementById('welcome-title').getBoundingClientRect();
      return img.naturalWidth > 0 && logo.bottom < title.top &&
        Math.abs((logo.left + logo.right) - (title.left + title.right)) < 2;
    }""")
    for button in page.locator(
        ".welcome-actions button, #provider-picker, #send-button"
    ).all():
        expect(button).to_be_in_viewport(ratio=0.99)
    if width == 1280:
        for selector in ("#settings-tab", "#approval-picker", "#agents-heading"):
            expect(page.locator(selector)).to_be_in_viewport(ratio=0.99)
    assert page.locator(".composer-actions").evaluate("""row => {
      const [picker, send] = [...row.querySelectorAll('button')].map(b => b.getBoundingClientRect());
      return Math.abs((picker.top + picker.bottom) - (send.top + send.bottom)) < 2;
    }""")


@pytest.mark.parametrize("width", [320, 1024, 1440])
def test_filter_rows_keep_selects_aligned_and_in_bounds(
    dashboard: Page, width: int
) -> None:
    page = dashboard
    page.set_viewport_size({"width": width, "height": 850})
    for view, selectors in (
        (
            "network",
            "#network-search, #network-role, #network-kind, #network-origin, "
            "#network-add-resource, #network-refresh",
        ),
        ("compliance", "#compliance-profile-search, #compliance-profile-source"),
    ):
        page.locator(f"#{view}-tab").click()
        boxes = page.locator(selectors).evaluate_all("""fields => fields.map(field => {
          const {x, y, right, height} = field.getBoundingClientRect();
          return {x, y, right, height};
        })""")
        assert all(0 <= box["x"] < box["right"] <= width for box in boxes)
        assert all(abs(box["height"] - boxes[0]["height"]) <= 1 for box in boxes)
        if view == "network":
            assert boxes[1]["y"] == boxes[2]["y"]
            assert boxes[-1]["y"] == boxes[-2]["y"]
        if width == 1440:
            assert len({box["y"] for box in boxes}) == 1


def test_open_network_picker_tracks_its_field_and_consumes_escape(
    dashboard: Page,
) -> None:
    page = dashboard
    expand(page)
    page.locator("#network-tab").click()
    kind = page.locator("#network-kind")
    kind.click()
    # Only the customizable native picker exposes option geometry to the page.
    if kind.evaluate("field => getComputedStyle(field).appearance === 'base-select'"):
        expect(kind.locator("option").first).to_be_visible()
        assert kind.evaluate("""field => {
          const button = field.getBoundingClientRect();
          const options = [...field.options].map(option => option.getBoundingClientRect());
          return options.every(box =>
            box.left >= button.left && box.right <= button.right &&
            Math.abs(box.left - button.left - (button.right - box.right)) < 1 &&
            box.height === options[0].height
          );
        }""")
    page.keyboard.press("Escape")
    expect(page.locator(".site-header")).to_be_hidden()
    expect(kind).to_have_value("all")
    page.keyboard.press("Escape")
    expect(page.locator(".site-header")).to_be_visible()
