"""A typed `/skill` answers with a reply card; background results do not."""

from __future__ import annotations

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect

from .agent_panel_browser_test import emit
from .stop_controls_browser_test import submit


def test_a_skill_reply_is_shown_as_plain_text(dashboard: Page) -> None:
    page = dashboard
    message_id = submit(page, "/skill reload", stoppable=False)
    detail = "Added: pdf\nProblem: <b>broken</b>"
    emit(
        page,
        "skill.result",
        {"title": "Skills reloaded", "detail": detail, "reply_to": message_id},
    )
    card = page.locator(".command-reply")
    expect(card).to_contain_text("Problem: <b>broken</b>")

    emit(page, "skill.result", {"title": "Skills", "reply_to": "older-message"})
    expect(card).to_have_count(1)
