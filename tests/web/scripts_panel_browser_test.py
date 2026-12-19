"""The Scripts tab against the real dashboard and a fake socket."""

import os

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "kerkov.web.project.settings")

django = pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("playwright.sync_api")

from playwright.sync_api import Page, expect  # noqa: E402

django.setup()

from tests.web.browser_support import emit, last_request, sent  # noqa: E402


def open_script(page: Page, path: str, **content) -> None:
    page.locator("#scripts-tab").click()
    request = last_request(page, "scripts.list")
    emit(
        page,
        "scripts.snapshot",
        {
            "request_id": request["request_id"],
            "context_id": "context-1",
            "engagement_id": "engagement-1",
            "available": True,
            "detail": "",
            "truncated": False,
            "files": [
                {"path": "probe.py", "name": "probe.py", "size": 20},
                {"path": "blob.bin", "name": "blob.bin", "size": 17},
            ],
        },
    )
    page.locator(".scripts-item", has_text=path).click()
    request = last_request(page, "scripts.read")
    assert request["path"] == path
    emit(
        page,
        "scripts.content",
        {
            "request_id": request["request_id"],
            "context_id": "context-1",
            "path": path,
            "size": 17,
            "language": None,
            "truncated": False,
            **content,
        },
    )


def test_binary_script_offers_no_copy_and_text_script_restores_it(dashboard: Page):
    page = dashboard
    open_script(page, "blob.bin", binary=True, content="")
    expect(page.locator("#scripts-doc-notice")).to_have_text(
        "This file is binary and cannot be displayed."
    )
    expect(page.locator("#scripts-copy")).to_be_hidden()
    page.locator(".scripts-item", has_text="probe.py").click()
    request = last_request(page, "scripts.read")
    emit(
        page,
        "scripts.content",
        {
            "request_id": request["request_id"],
            "context_id": "context-1",
            "path": "probe.py",
            "size": 20,
            "language": "python",
            "binary": False,
            "truncated": False,
            "content": "print('probe')\n",
        },
    )
    expect(page.locator("#scripts-copy")).to_be_visible()
    expect(page.locator("#scripts-copy")).to_be_enabled()


def _refresh(page: Page, files: list[dict]) -> None:
    page.locator("#scripts-refresh").click()
    request = last_request(page, "scripts.list")
    emit(
        page,
        "scripts.snapshot",
        {
            "request_id": request["request_id"],
            "context_id": "context-1",
            "engagement_id": "engagement-1",
            "available": True,
            "detail": "",
            "truncated": False,
            "files": files,
        },
    )


def _mock_clipboard(page: Page) -> None:
    page.evaluate("""() => {
      window.copiedText = [];
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { writeText: async (text) => { window.copiedText.push(text); } },
      });
    }""")


def test_refresh_reloads_a_selected_script_that_changed(dashboard: Page):
    page = dashboard
    _mock_clipboard(page)
    open_script(page, "probe.py", binary=False, content="print('old')\n")
    stale_read = last_request(page, "scripts.read")
    expect(page.locator("#scripts-copy")).to_be_enabled()

    _refresh(page, [{"path": "probe.py", "name": "probe.py", "size": 44}])

    reads = sent(page, "scripts.read")
    assert len(reads) == 2
    assert reads[-1]["path"] == "probe.py"
    expect(page.locator("#scripts-doc-size")).to_have_text("Loading…")
    expect(page.locator("#scripts-copy")).to_be_disabled()
    expect(page.locator("#scripts-code")).not_to_contain_text("old")

    emit(
        page,
        "scripts.content",
        {
            "request_id": stale_read["request_id"],
            "context_id": "context-1",
            "path": "probe.py",
            "size": 17,
            "language": "python",
            "binary": False,
            "truncated": False,
            "content": "print('old')\n",
        },
    )
    expect(page.locator("#scripts-copy")).to_be_disabled()
    emit(
        page,
        "scripts.content",
        {
            "request_id": reads[-1]["request_id"],
            "context_id": "context-1",
            "path": "probe.py",
            "size": 44,
            "language": "python",
            "binary": False,
            "truncated": False,
            "content": "print('a longer replacement for the old one')\n",
        },
    )
    expect(page.locator("#scripts-doc-size")).to_have_text("44 B")
    page.locator("#scripts-copy").click()
    expect(page.locator("#scripts-copy-label")).to_have_text("Copied")
    assert page.evaluate("() => window.copiedText") == [
        "print('a longer replacement for the old one')\n"
    ]


def test_stale_read_error_leaves_the_new_selection_loading(dashboard: Page):
    page = dashboard
    open_script(page, "probe.py", binary=False, content="print('old')\n")
    _refresh(
        page,
        [
            {"path": "probe.py", "name": "probe.py", "size": 44},
            {"path": "blob.bin", "name": "blob.bin", "size": 17},
        ],
    )
    stale_read = last_request(page, "scripts.read")
    assert stale_read["path"] == "probe.py"

    page.locator(".scripts-item", has_text="blob.bin").click()
    current_read = last_request(page, "scripts.read")
    assert current_read["path"] == "blob.bin"
    emit(
        page,
        "scripts.error",
        {
            "request_id": stale_read["request_id"],
            "context_id": "context-1",
            "operation": "read",
            "detail": "probe.py could not be read.",
        },
    )
    expect(page.locator("#scripts-doc-size")).to_have_text("Loading…")

    emit(
        page,
        "scripts.content",
        {
            "request_id": current_read["request_id"],
            "context_id": "context-1",
            "path": "blob.bin",
            "size": 5,
            "language": None,
            "binary": False,
            "truncated": False,
            "content": "blob\n",
        },
    )
    expect(page.locator("#scripts-doc-size")).to_have_text("5 B")
    expect(page.locator("#scripts-code")).to_contain_text("blob")
    expect(page.locator("#scripts-copy")).to_be_enabled()


def test_read_error_for_the_current_selection_is_shown(dashboard: Page):
    page = dashboard
    page.locator("#scripts-tab").click()
    emit(
        page,
        "scripts.snapshot",
        {
            "request_id": last_request(page, "scripts.list")["request_id"],
            "context_id": "context-1",
            "engagement_id": "engagement-1",
            "available": True,
            "detail": "",
            "truncated": False,
            "files": [{"path": "probe.py", "name": "probe.py", "size": 20}],
        },
    )
    page.locator(".scripts-item", has_text="probe.py").click()
    emit(
        page,
        "scripts.error",
        {
            "request_id": last_request(page, "scripts.read")["request_id"],
            "context_id": "context-1",
            "operation": "read",
            "detail": "probe.py could not be read.",
        },
    )
    expect(page.locator("#scripts-doc-size")).to_have_text(
        "probe.py could not be read."
    )


def test_refresh_keeps_an_unchanged_selected_script(dashboard: Page):
    page = dashboard
    open_script(page, "probe.py", binary=False, content="print('probe')\n")

    _refresh(
        page,
        [
            {"path": "probe.py", "name": "probe.py", "size": 20},
            {"path": "extra.sh", "name": "extra.sh", "size": 9},
        ],
    )

    expect(page.locator(".scripts-item")).to_have_count(2)
    assert len(sent(page, "scripts.read")) == 1
    expect(page.locator("#scripts-code")).to_contain_text("print('probe')")
    expect(page.locator("#scripts-copy")).to_be_enabled()


def test_refresh_reloads_a_same_size_script_with_a_new_modified_time(dashboard: Page):
    page = dashboard
    open_script(page, "probe.py", binary=False, content="print('probe')\n")
    unchanged = {"path": "probe.py", "name": "probe.py", "size": 20, "modified": 1.0}
    _refresh(page, [unchanged])
    _refresh(page, [unchanged])
    assert len(sent(page, "scripts.read")) == 2

    _refresh(page, [{**unchanged, "modified": 2.0}])

    assert len(sent(page, "scripts.read")) == 3
    expect(page.locator("#scripts-copy")).to_be_disabled()
