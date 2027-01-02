"""Exercise the consumer's wire format against the dashboard."""

import json

import pytest

pytest.importorskip("playwright.sync_api")
pytest.importorskip("channels")
from playwright.sync_api import Page, expect

from kerkov.web.console.consumers import _event_frames
from kerkov.web.runtime.events import build_event
from tests.web.browser_support import emit
from tests.web.host_compliance_browser_test import (
    connect,
    open_compliance,
    saved_preview,
)


def test_large_history_is_rendered_once_before_the_next_event(dashboard: Page) -> None:
    page = dashboard
    open_compliance(page, configure=True)
    connect(page)
    run = saved_preview(page)
    run["controls"] *= 500
    runs = [dict(run, id=f"{i:032x}", label=f"Run {i}") for i in range(16)]
    runs[-1]["label"] = "STIG • Ω"
    event = build_event(
        "compliance.snapshot", {"context_id": "context-1", "runs": runs}
    )
    frames = list(_event_frames(event))
    assert len(frames) > 1
    history = page.locator("#compliance-history button").filter(has_text="STIG • Ω")
    for frame in frames[:-1]:
        page.evaluate("message => window.testSocket.emit(message)", json.loads(frame))
    expect(history).to_have_count(0)
    page.evaluate("message => window.testSocket.emit(message)", json.loads(frames[-1]))
    expect(history).to_have_count(1)
    emit(
        page,
        "token.usage",
        {"context_tokens": 874, "session_tokens": 874, "complete": True},
    )
    expect(page.locator("#token-state")).to_have_text("874")


@pytest.mark.parametrize("interruption", ["different-id", "missing-part", "ordinary"])
def test_interrupted_event_is_discarded(dashboard: Page, interruption: str) -> None:
    page = dashboard
    event = json.dumps(build_event("token.usage", {"context_tokens": 45}))
    part = {"id": "a", "index": 0, "count": 2, "data": event[:10]}
    emit(page, "transport.chunk", part)
    if interruption == "ordinary":
        emit(page, "token.usage", {"context_tokens": 123})
    if interruption == "different-id":
        part["id"] = "b"
    part.update(index=2 if interruption == "missing-part" else 1, data=event[10:])
    emit(page, "transport.chunk", part)
    expect(page.locator("#token-state")).not_to_have_text("45")
    emit(page, "token.usage", {"context_tokens": 437})
    expect(page.locator("#token-state")).to_have_text("437")
