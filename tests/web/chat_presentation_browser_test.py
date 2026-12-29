"""Chat presentation stays independent of the selected color theme and model."""

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Page, expect  # noqa: E402

from tests.web.browser_support import emit, sent  # noqa: E402
from tests.web.stop_controls_browser_test import submit  # noqa: E402
from tests.web.streaming_browser_test import complete, delta, start  # noqa: E402


@pytest.mark.parametrize("mode", ["blue", "purple", "red"])
def test_wait_belongs_to_the_visual_layer_only(
    connecting_dashboard: Page, mode: str
) -> None:
    page = connecting_dashboard
    page.set_viewport_size({"width": 390, "height": 850})
    page.emulate_media(reduced_motion="reduce")
    emit(page, "session.ready", {"provider_ready": True, "mode": mode})
    submit(page, "Summarize this week's release notes.")
    stream = page.locator("#message-stream")
    page.clock.install()
    start(page)
    emit(page, "status.start", {"label": "Thinking... (Esc to interrupt)"})
    page.clock.fast_forward(2000)
    expect(stream).to_have_attribute("data-reply-wait", "Thinking…  ·  2s")
    assert stream.evaluate("""el => {
            const style = getComputedStyle(el, '::after');
            return style.content.includes('Thinking') && style.animationName === 'none'
                && el.scrollWidth <= el.clientWidth;
        }""")
    expect(stream).not_to_contain_text("Thinking")
    expect(stream.locator(".message.assistant")).to_have_count(0)
    delta(page, "  ")
    delta(page, "stale", "previous")
    assert stream.get_attribute("data-reply-wait")
    delta(page, "Two changes")
    assert stream.get_attribute("data-reply-wait") is None
    complete(page, "Two changes are ready.")
    page.clock.fast_forward(2000)
    assert stream.get_attribute("data-reply-wait") is None
    expect(stream.locator(".message.assistant")).to_have_count(1)
    assert not sent(page, "compliance.summary")
    assert len(sent(page, "user.message")) == 1


@pytest.mark.parametrize("ending", ["response", "stop", "disconnect", "clear", "end"])
def test_nonstreaming_wait_clears_on_exit(dashboard: Page, ending: str) -> None:
    page = dashboard
    submit(page, "Check the spelling of my draft.")
    stream = page.locator("#message-stream")
    emit(page, "status.start", {"label": "Thinking"})
    assert stream.get_attribute("data-reply-wait")
    if ending == "response":
        emit(page, "assistant.message", {"message": "Looks good.", "final": True})
    elif ending == "stop":
        page.get_by_role("button", name="Stop main run", exact=True).click()
    elif ending == "disconnect":
        page.evaluate("window.testSocket.close()")
    elif ending == "clear":
        emit(page, "session.cleared", {})
    else:
        emit(page, "status.end", {})
    assert stream.get_attribute("data-reply-wait") is None


def test_wait_keeps_disclosures_together_and_respects_scroll(dashboard: Page) -> None:
    page = dashboard
    stream = page.locator("#message-stream")
    emit(page, "assistant.message", {"message": "An earlier paragraph.\n" * 90})
    emit(page, "log.info", {"message": "Draft loaded"})
    stream.evaluate("el => el.scrollTop = 0")
    start(page)
    emit(page, "log.info", {"message": "Notes loaded"})
    assert stream.evaluate("el => el.scrollTop") == 0
    group = stream.locator(".activity-group")
    expect(group).to_have_count(1)
    expect(group.locator(".activity-item")).to_have_count(2)
    group.locator("summary").press("Enter")
    expect(group.locator(".activity-item").first).to_be_visible()
    complete(page, "The draft is ready.")
    expect(group).to_have_attribute("open", "")
