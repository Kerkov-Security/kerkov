"""ChatGPT plan controls in the dashboard follow OpenAI's interface guidelines."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .inventory_panel_browser_test import emit, last_request, sent, snapshot
from .provider_panel_browser_test import catalog, models
from .provider_settings_browser_test import PROVIDERS, settings

USAGE_URL = "https://chatgpt.com/settings/usage"
PLAN = {
    "provider": "codex",
    "model": "gpt-6.1-sol",
    "label": "Codex (ChatGPT plan)",
    "endpoint": "https://api.openai.com/v1",
    "chatgpt_plan": True,
}


def _codex(**values: Any) -> list[dict[str, Any]]:
    row = {"id": "codex", "label": "Codex", "auth_kind": "oauth", "configured": True}
    return [*PROVIDERS[:-1], {**row, **values}]


LABELS = {"browser": "Codex", "plan": PLAN["label"]}
BOTH_SIGN_INS = {
    "label": LABELS["plan"],
    "sign_in": "plan",
    "signed_in": ["browser", "plan"],
    "sign_in_labels": LABELS,
}


def _manage_codex(
    page: Page, *, default: dict[str, Any] | None = None, **values: Any
) -> None:
    catalog(page)
    page.locator("#provider-picker").click()
    models(page, ["claude-existing"], selected="claude-existing")
    page.locator("#provider-manage").click()
    settings(page, _codex(**values), default)
    page.locator("#provider-settings-select").select_option("codex")


def _use(page: Page, sign_in: str, **result: Any) -> dict[str, Any]:
    """Switch to a saved sign-in; returns the catalog request that follows."""
    page.locator(f"#codex-{sign_in}-use").click()
    request = last_request(page, "provider.configure")
    assert request["sign_in"] == sign_in
    payload = {"request_id": request["request_id"], "provider": "codex"}
    emit(page, "provider.configured", {**payload, "persisted": True, **result})
    expect(page.locator(f"#codex-{sign_in}-state")).to_contain_text("Used for Codex")
    return last_request(page, "provider.catalog")


def _reply_with_catalog(page: Page, request: dict[str, Any], sign_in: str) -> None:
    endpoint = PLAN["endpoint"] if sign_in == "plan" else None
    providers = _codex(label=LABELS[sign_in], endpoint=endpoint)
    emit(
        page,
        "provider.catalog",
        {"request_id": request["request_id"], "providers": providers, "active": PLAN},
    )


def test_first_plan_sign_in_is_confirmed_once(dashboard: Page) -> None:
    page = dashboard
    _manage_codex(page, configured=False, sign_in="browser", signed_in=[])
    button = page.locator("#codex-plan-login")
    expect(button).to_have_text("Continue with ChatGPT")
    expect(button.locator("svg")).to_be_visible()
    button.click()
    request = last_request(page, "provider.login")
    assert request["sign_in"] == "plan"
    expect(page.locator("#provider-login-cancel")).to_be_visible()
    emit(
        page,
        "provider.configured",
        {
            "request_id": request["request_id"],
            "provider": "codex",
            "persisted": True,
            "first_sign_in": True,
        },
    )
    welcome = page.locator("#chatgpt-plan-welcome")
    expect(welcome).to_contain_text("You're using your ChatGPT plan")
    expect(welcome.locator("a")).to_have_attribute("href", USAGE_URL)
    welcome.get_by_role("button", name="Got it").click()
    expect(welcome).to_be_hidden()
    expect(page.locator("#codex-plan-state")).to_have_text("Signed in · Used for Codex")

    button.click()
    request = last_request(page, "provider.login")
    emit(
        page,
        "provider.configured",
        {"request_id": request["request_id"], "provider": "codex", "persisted": True},
    )
    expect(page.locator("#provider-settings-status")).to_contain_text("Setup saved")
    expect(welcome).to_be_hidden()


def test_the_provider_label_follows_the_sign_in_both_ways(dashboard: Page) -> None:
    page = dashboard
    _manage_codex(page, **BOTH_SIGN_INS)
    selected = page.locator("#provider-settings-select option:checked")
    expect(selected).to_have_text("Codex (ChatGPT plan) · Configured")
    for sign_in in ("browser", "plan"):
        _use(page, sign_in)
        expect(selected).to_have_text(f"{LABELS[sign_in]} · Configured")


def test_a_delayed_catalog_cannot_label_the_wrong_sign_in(dashboard: Page) -> None:
    page = dashboard
    _manage_codex(page, **BOTH_SIGN_INS)
    delayed = _use(page, "browser")
    latest = _use(page, "plan")
    assert latest["request_id"] != delayed["request_id"]
    page.locator("#provider-settings-back").click()
    apply = page.locator("#provider-apply")

    _reply_with_catalog(page, delayed, "browser")
    expect(page.locator("#provider-status")).to_have_text("Loading providers…")
    expect(apply).to_be_disabled()

    _reply_with_catalog(page, latest, "plan")
    models(page, [PLAN["model"]], selected=PLAN["model"])
    expect(page.locator("#provider-select option:checked")).to_have_text(LABELS["plan"])
    expect(page.locator("#provider-selection")).to_have_text(
        f"{LABELS['plan']} / {PLAN['model']}"
    )
    # Shown only when the catalog's endpoint is the running plan's.
    expect(page.locator(".provider-model-active")).to_be_visible()
    expect(apply).to_be_enabled()


def test_a_session_only_switch_keeps_the_default_label(dashboard: Page) -> None:
    page = dashboard
    default = {"provider": "codex", "model": PLAN["model"], "label": "Codex"}
    rows = {**BOTH_SIGN_INS, "label": "Codex", "sign_in": "browser"}
    _manage_codex(page, default=default, **rows)
    selected = page.locator("#provider-settings-select option:checked")
    summary = page.locator("#provider-default-summary")

    request = _use(page, "plan", persisted=False, warning="This session only.")
    _reply_with_catalog(page, request, "plan")
    page.locator("#provider-settings-back").click()
    page.locator("#provider-manage").click()
    settings(page, _codex(**BOTH_SIGN_INS), default)
    page.locator("#provider-settings-select").select_option("codex")
    expect(selected).to_have_text(f"{LABELS['plan']} · Configured")
    expect(summary).to_have_text(f"Default: Codex / {PLAN['model']}")

    _use(page, "browser")
    _use(page, "plan")
    expect(summary).to_have_text(f"Default: {LABELS['plan']} / {PLAN['model']}")


def test_a_saved_sign_in_can_be_used_again_without_signing_in(dashboard: Page) -> None:
    page = dashboard
    _manage_codex(page, sign_in="plan", signed_in=["browser", "plan"])
    expect(page.locator("#codex-plan-use")).to_be_hidden()
    page.locator("#codex-browser-use").click()
    request = last_request(page, "provider.configure")
    assert request["sign_in"] == "browser"
    assert "persist" not in request
    emit(
        page,
        "provider.configured",
        {"request_id": request["request_id"], "provider": "codex", "persisted": True},
    )
    expect(page.locator("#codex-browser-state")).to_have_text(
        "Signed in · Used for Codex"
    )
    expect(page.locator("#codex-plan-use")).to_be_visible()
    assert sent(page, "provider.login") == []


def test_plan_use_and_its_limit_are_shown_by_the_composer(dashboard: Page) -> None:
    page = dashboard
    catalog(page)
    indicator = page.locator("#chatgpt-plan-indicator")
    expect(indicator).to_be_hidden()
    catalog(page, active=PLAN, providers=_codex())
    expect(indicator).to_contain_text("Using ChatGPT plan")
    expect(indicator.locator("a")).to_have_attribute("href", USAGE_URL)

    emit(page, "provider.error", {"detail": f"Usage limit. Manage usage: {USAGE_URL}"})
    expect(indicator).to_contain_text("Usage limit reached")
    emit(page, "provider.error", {"detail": "The provider is unavailable."})
    expect(indicator).to_contain_text("Using ChatGPT plan")


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_plan_controls_fit_a_phone_in_both_themes(dashboard: Page, theme: str) -> None:
    page = dashboard
    page.set_viewport_size({"width": 360, "height": 740})
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    _manage_codex(page, sign_in="plan", signed_in=["plan"])
    colors = page.locator("#codex-plan-login").evaluate(
        "el => [getComputedStyle(el).backgroundColor, getComputedStyle(el).color]"
    )
    black, white = "rgb(0, 0, 0)", "rgb(255, 255, 255)"
    assert colors == ([black, white] if theme == "light" else [white, black])
    dialog = page.locator("#provider-dialog")
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
