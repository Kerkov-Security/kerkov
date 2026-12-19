"""The request-for-input card: inert server text, masking, replies and expiry."""

from __future__ import annotations

import os
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kerkov.web.project.settings")

django = pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect  # noqa: E402

django.setup()

from tests.web.browser_support import emit, sent  # noqa: E402


def _field(name: str, kind: str = "string", **changes: Any) -> dict[str, Any]:
    field = {
        "name": name,
        "kind": kind,
        "label": name,
        "description": "",
        "required": True,
        "secret": False,
        "default": None,
        "choices": [],
    }
    field.update(changes)
    return field


def _form(page: Page) -> None:
    emit(
        page,
        "elicitation.request",
        {
            "elicitation_id": "e1",
            "server": "demo",
            "mode": "form",
            "message": "<img src=x onerror=alert(1)>",
            "fields": [
                _field("host"),
                _field("api_key", secret=True),
                _field("confirm", "boolean"),
                _field(
                    "checks",
                    "choices",
                    choices=[{"value": "tls", "label": "TLS"}],
                ),
            ],
        },
    )


def test_a_form_is_answered_with_masked_secrets(dashboard: Page) -> None:
    page = dashboard
    _form(page)
    card = page.locator(".elicitation")
    expect(card).to_contain_text("<img src=x onerror=alert(1)>")
    expect(card.locator("img")).to_have_count(0)
    expect(card.get_by_label("api_key")).to_have_attribute("type", "password")

    card.get_by_label("host").fill("10.0.0.5")
    card.get_by_label("api_key").fill("hunter2")
    card.get_by_label("confirm").select_option("yes")
    card.get_by_label("TLS").check()
    card.get_by_role("button", name="Send answer").click()

    assert sent(page, "elicitation.response") == [
        {
            "type": "elicitation.response",
            "elicitation_id": "e1",
            "action": "accept",
            "answers": {
                "host": "10.0.0.5",
                "api_key": "hunter2",
                "confirm": "yes",
                "checks": ["tls"],
            },
        }
    ]
    emit(
        page,
        "elicitation.invalid",
        {"elicitation_id": "e1", "errors": {"host": "fails 'minLength'"}},
    )
    expect(card).to_contain_text("fails 'minLength'")
    expect(card.get_by_role("button", name="Send answer")).to_be_enabled()

    emit(page, "elicitation.resolved", {"elicitation_id": "e1", "action": "accept"})
    expect(card).to_have_count(0)
    expect(page.locator("#approval-tray")).to_be_hidden()


def test_unticking_a_default_sends_an_empty_list(dashboard: Page) -> None:
    emit(
        dashboard,
        "elicitation.request",
        {
            "elicitation_id": "e1",
            "server": "demo",
            "mode": "form",
            "message": "Which checks?",
            "fields": [
                _field(
                    "checks",
                    "choices",
                    default=["tls"],
                    choices=[{"value": "tls", "label": "TLS"}],
                )
            ],
        },
    )
    card = dashboard.locator(".elicitation")
    expect(card.get_by_label("TLS")).to_be_checked()

    card.get_by_label("TLS").uncheck()
    card.get_by_role("button", name="Send answer").click()

    (reply,) = sent(dashboard, "elicitation.response")
    assert reply["answers"] == {"checks": []}


@pytest.mark.parametrize(
    "button, action", [("Decline", "decline"), ("Cancel", "cancel")]
)
def test_a_request_can_be_declined_or_cancelled(
    dashboard: Page, button: str, action: str
) -> None:
    _form(dashboard)

    dashboard.locator(".elicitation").get_by_role("button", name=button).click()

    (reply,) = sent(dashboard, "elicitation.response")
    assert reply["action"] == action and "answers" not in reply


def test_a_page_opens_only_on_consent(dashboard: Page) -> None:
    page = dashboard
    page.evaluate(
        "() => { window.opened = []; window.open = (url) => window.opened.push(url); }"
    )
    url = "https://portal.example.com/approve?id=1"
    emit(
        page,
        "elicitation.request",
        {
            "elicitation_id": "e2",
            "server": "demo",
            "mode": "url",
            "message": "Approve.",
            "url": url,
            "origin": "https://portal.example.com",
            "openable": True,
        },
    )
    card = page.locator(".elicitation")
    expect(card).to_contain_text("Page: https://portal.example.com")
    expect(card).to_contain_text(url)
    assert page.evaluate("window.opened") == []

    card.get_by_role("button", name="Open page").click()

    assert page.evaluate("window.opened") == [url]
    assert sent(page, "elicitation.response")[0]["action"] == "accept"


def test_a_cancelled_request_leaves_the_tray(dashboard: Page) -> None:
    _form(dashboard)

    emit(
        dashboard,
        "elicitation.cancelled",
        {"elicitation_id": "e1", "detail": "Run stopped."},
    )

    expect(dashboard.locator(".elicitation")).to_have_count(0)
    expect(dashboard.locator("#approval-tray")).to_be_hidden()
