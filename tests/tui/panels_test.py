"""Panels, copy commands, the theme picker and click actions."""

import asyncio
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

from textual.widgets import Input, OptionList, Static

from kerkov.core.knowledge_base.models import LedgerEntry, LedgerSection
from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.tools.base_tool import ToolResult
from kerkov.tui.app import KerkovTui
from kerkov.tui.clipboard import copy_text
from kerkov.tui.dialogs import SelectDialog
from kerkov.tui.runtime.output import TuiOutputSink
from kerkov.tui.runtime.store import ToolRow, ToolState
from kerkov.tui.status import StatusState
from kerkov.tui.themes import THEME_SETTING
from kerkov.tui.widgets.panels import LedgerBrowser, entry_detail, entry_title
from kerkov.tui.widgets.tools.group import ToolGroupHeader
from tests.tui.host_test import (
    _create_mock_host,
    _echo_turn,
    _isolated,
    _run_then_close_kb,
    _wait_idle,
)


def _create_mock_app(**kwargs: Any) -> KerkovTui:
    kwargs.setdefault("save_setting", MagicMock())
    return KerkovTui(StatusState(), show_launch_notice=False, **kwargs)


def _run_app(app: KerkovTui, body, size=(150, 40)) -> None:
    async def scenario() -> None:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await body(app, pilot)

    asyncio.run(scenario())


def _run_host(responses, body) -> None:
    with TemporaryDirectory() as tmp, _isolated(Path(tmp), kb=True):
        host = _create_mock_host(Path(tmp), responses)
        host.approval_mode_manager.set(ApprovalMode.PERMISSIVE)

        async def scenario() -> None:
            app = KerkovTui(
                host=host, save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(150, 40)) as pilot:
                await pilot.pause()
                await body(app, host, pilot)

        _run_then_close_kb(host, scenario())


class LedgerEntryTextTest(unittest.TestCase):
    def test_titles_prefer_identifying_fields(self):
        host = LedgerEntry(
            id=1,
            engagement_id="e",
            section=LedgerSection.SERVICES,
            entry={"host": "10.0.0.5", "port": 8080},
        )
        self.assertEqual(entry_title(host), "10.0.0.5:8080")
        finding = LedgerEntry(
            id=2,
            engagement_id="e",
            section=LedgerSection.FINDINGS,
            entry={"title": "Jenkins exposed", "severity": "high"},
        )
        self.assertEqual(entry_title(finding), "[high] Jenkins exposed")
        detail = entry_detail(finding)
        self.assertIn("#2 · findings · from e", detail)
        self.assertIn('"severity": "high"', detail)


def _open_clipboard_for_test(user32) -> bool:
    for _ in range(50):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


class PanelTest(unittest.TestCase):
    def test_output_panel_replaces_the_sidebar_and_esc_restores_it(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            view = app.session_view
            self.assertTrue(view.sidebar.display)
            await pilot.press("ctrl+x", "o")
            await pilot.pause()
            self.assertEqual(view.panel.current, "panel-output")
            self.assertFalse(view.sidebar.display)
            text = str(view.panel.query_one("#output-text").render())
            self.assertIn("echo:hi", text)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(view.panel.is_open)
            self.assertTrue(view.sidebar.display)

        _run_host(_echo_turn(), body)

    def test_panel_shares_a_narrow_terminal_with_a_readable_transcript(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            view = app.session_view
            await pilot.press("ctrl+x", "o")
            await pilot.pause()
            self.assertEqual(view.panel.outer_size.width, 64)
            await pilot.resize_terminal(70, 24)
            await pilot.pause()
            self.assertTrue(view.panel.is_open)
            self.assertGreaterEqual(view.transcript.size.width, 30)
            self.assertLessEqual(view.panel.outer_size.width, 35)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(view.panel.is_open)
            self.assertFalse(view.sidebar.display)
            self.assertEqual(view.transcript.outer_size.width, 70)

        _run_host(_echo_turn(), body)

    def test_ledger_panel_lists_and_filters_entries(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            ledger = host._findings_ledger
            await ledger.add(
                LedgerSection.HOSTS, {"address": "10.0.0.5"}, engagement_id="e"
            )
            await ledger.add(
                LedgerSection.FINDINGS,
                {"title": "Jenkins exposed", "severity": "high", "host": "10.0.0.5"},
                engagement_id="e",
            )
            await pilot.press("ctrl+x", "l")
            await app.workers.wait_for_complete()
            await pilot.pause()
            browser = app.session_view.panel.query_one("#panel-ledger")
            self.assertEqual(len(browser._visible), 2)
            await pilot.press(*"jenkins")
            await pilot.pause()
            self.assertEqual(len(browser._visible), 1)
            await pilot.press("ctrl+x", "l")
            await pilot.pause()
            self.assertFalse(app.session_view.panel.is_open)

        _run_host(_echo_turn(), body)

    def test_an_open_ledger_keeps_its_place_as_entries_arrive(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            ledger = host._findings_ledger
            for n in range(1, 61):
                await ledger.add(
                    LedgerSection.HOSTS, {"address": f"10.0.0.{n}"}, engagement_id="e"
                )
            panel = app.session_view.panel
            await app._open_ledger()
            await pilot.press(*"10.0", "enter")
            await pilot.pause()
            browser = panel.query_one(LedgerBrowser)
            options = browser.query_one("#ledger-entries", OptionList)
            options.highlighted = 4
            await pilot.pause()
            options.scroll_to(y=15, animate=False)
            await pilot.pause()
            selected = browser._visible[4].id

            # Findings sort before hosts, so this moves every row without a filter.
            for section, entry in (
                (LedgerSection.FINDINGS, {"title": "Jenkins exposed"}),
                (LedgerSection.HOSTS, {"address": "10.0.0.99"}),
            ):
                await ledger.add(section, entry, engagement_id="agent")
            for _ in range(100):
                await pilot.pause(0.05)
                if len(browser._entries) == 62:
                    break
            await pilot.pause()
            title = str(panel.query_one(".panel-title", Static).render())
            self.assertEqual(title, "Ledger · 62 entries")
            self.assertEqual(len(browser._visible), 61)
            self.assertEqual(browser.query_one(Input).value, "10.0")
            self.assertEqual(browser._visible[options.highlighted].id, selected)
            self.assertEqual(options.scroll_y, 15)
            self.assertIs(app.focused, options)

        _run_host(_echo_turn(), body)

    def test_the_ledger_follows_a_visible_selection_that_an_update_moves(self) -> None:
        async def body(app: KerkovTui, host: Any, pilot: Any) -> None:
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            ledger = host._findings_ledger
            for n in range(1, 61):
                await ledger.add(
                    LedgerSection.HOSTS, {"ip": f"10.0.0.{n}"}, engagement_id="e"
                )
            await app._open_ledger()
            await pilot.pause()
            browser = app.session_view.panel.query_one(LedgerBrowser)
            options = browser.query_one("#ledger-entries", OptionList)
            options.highlighted = 2
            await pilot.pause()
            self.assertEqual(options.scroll_y, 0)
            selected = browser._visible[2].id

            await ledger.add(
                LedgerSection.HOSTS,
                {"ip": "10.0.0.3", "notes": "Jenkins on 8080"},
                engagement_id="e",
            )
            for _ in range(100):
                await pilot.pause(0.05)
                if browser._visible[-1].id == selected:
                    break
            await pilot.pause()
            self.assertEqual(len(browser._visible), 60)
            self.assertEqual(options.highlighted, 59)
            self.assertEqual(browser._visible[59].id, selected)
            height = options.scrollable_content_region.height
            self.assertLess(height, 60)
            self.assertIn(
                59, range(int(options.scroll_y), int(options.scroll_y) + height)
            )

        _run_host(_echo_turn(), body)

    async def _submit(self, app, pilot, text):
        app.active_prompt.focus_input()
        app.active_prompt.text = text
        await pilot.press("enter")
        await _wait_idle(app, pilot)

    def _assert_closed_with_sidebar(self, app):
        self.assertFalse(app.session_view.panel.is_open)
        self.assertTrue(app.session_view.sidebar.display)

    def test_clear_closes_the_output_panel(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            await pilot.press("ctrl+x", "o")
            await pilot.pause()
            self.assertEqual(app.session_view.panel.current, "panel-output")
            await self._submit(app, pilot, "/clear")
            self.assertEqual(app.current_view, "home")
            self._assert_closed_with_sidebar(app)

        _run_host(_echo_turn(), body)

    def test_clear_closes_the_ledger_panel(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            await host._findings_ledger.add(
                LedgerSection.HOSTS, {"address": "10.0.0.5"}, engagement_id="e"
            )
            await pilot.press("ctrl+x", "l")
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.session_view.panel.current, "panel-ledger")
            await self._submit(app, pilot, "/clear")
            self._assert_closed_with_sidebar(app)

        _run_host(_echo_turn(), body)

    def test_resume_closes_the_output_panel(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            first = host.engagement_store.engagement_id
            await self._submit(app, pilot, "/clear")
            await pilot.press(*"echo again", "enter")
            await _wait_idle(app, pilot)
            self.assertNotEqual(host.engagement_store.engagement_id, first)
            await pilot.press("ctrl+x", "o")
            await pilot.pause()
            self.assertEqual(app.session_view.panel.current, "panel-output")
            await self._submit(app, pilot, f"/resume {first}")
            self.assertEqual(host.engagement_store.engagement_id, first)
            self.assertEqual(app.current_view, "session")
            self._assert_closed_with_sidebar(app)

        _run_host(_echo_turn() + _echo_turn("there"), body)

    def test_clear_forgets_the_panel_contents(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            await host._findings_ledger.add(
                LedgerSection.HOSTS, {"address": "10.0.0.5"}, engagement_id="e"
            )
            await pilot.press("ctrl+x", "o")
            await pilot.pause()
            await pilot.press("ctrl+x", "l")
            await app.workers.wait_for_complete()
            await pilot.pause()
            panel = app.session_view.panel
            self.assertEqual(len(panel.query_one(LedgerBrowser)._entries), 1)
            await self._submit(app, pilot, "/clear")
            self.assertEqual(panel.query_one(LedgerBrowser)._entries, [])
            output = panel.query_one("#output-text", Static)
            self.assertNotIn("echo:hi", str(output.render()))

        _run_host(_echo_turn(), body)

    def test_a_ledger_read_finishing_after_clear_is_discarded(self):
        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            ledger = host._findings_ledger
            gate = asyncio.Event()
            real_list = ledger.list

            async def slow_list(*args, **kwargs):
                entries = await real_list(*args, **kwargs)
                # Holding the status poll too would leave `_wait_idle` waiting.
                if asyncio.current_task() is read:
                    await gate.wait()
                return entries

            ledger.list = slow_list
            # Outside the panel group, so only the engagement check can stop it.
            read = asyncio.create_task(app._open_ledger())
            host.show_ledger_again()
            app._poll_ledger()
            await pilot.pause(0.1)
            await self._submit(app, pilot, "/clear")
            gate.set()
            await asyncio.wait_for(read, 5)
            await pilot.pause()
            self.assertFalse(app.session_view.panel.is_open)
            self.assertEqual(app.current_view, "home")

        _run_host(_echo_turn(), body)

    def test_ledger_without_a_knowledge_base_warns(self):
        app = _create_mock_app()

        async def body(app, pilot):
            app.notify = MagicMock()
            await pilot.press("ctrl+x", "l")
            await app.workers.wait_for_complete()
            self.assertFalse(app.session_view.panel.is_open)

        _run_app(app, body)


class CopyTest(unittest.TestCase):
    def test_copy_commands_take_the_last_response_and_tool_output(self):
        copied: list[str] = []

        async def body(app, host, pilot):
            await pilot.press(*"echo it", "enter")
            await _wait_idle(app, pilot)
            with patch(
                "kerkov.tui.app.copy_text", side_effect=lambda a, t: copied.append(t)
            ):
                await pilot.press("ctrl+x", "y")
                await pilot.press("ctrl+x", "c")
                await pilot.pause()
            self.assertEqual(copied, ["Done.", "echo:hi"])

        _run_host(_echo_turn(), body)

    def test_output_keys_on_a_folded_group_act_on_its_latest_call(self):
        copied: list[str] = []
        app = _create_mock_app()
        sink = TuiOutputSink(app.store)

        async def body(app, pilot):
            app.show_view("session")
            for command, narration in (("one", ""), ("two", "Next."), ("three", "")):
                sink.tool_start("exec", {"command": command})
                sink.tool_succeeded(
                    "exec", ToolResult(success=True, output=f"ran {command}")
                )
                if narration:
                    sink.assistant_text(narration)
            # Calls fold only after the layout that first shows the transcript.
            for _ in range(100):
                await pilot.pause(0.02)
                if app.query(ToolGroupHeader):
                    break
            group = app.query(ToolGroupHeader).first()
            with patch(
                "kerkov.tui.app.copy_text", side_effect=lambda a, t: copied.append(t)
            ):
                group.focus()
                await pilot.press("c")
                app.set_focus(None)
                await pilot.press("ctrl+x", "c")
                await pilot.pause()
            self.assertEqual(copied, ["ran two", "ran three"])
            panel = app.session_view.panel
            for keys, output in ((("o",), "ran two"), (("ctrl+x", "o"), "ran three")):
                with self.subTest(keys=keys):
                    if keys == ("o",):
                        group.focus()
                    else:
                        app.set_focus(None)
                    await pilot.press(*keys)
                    await pilot.pause()
                    shown = panel.query_one("#output-text", Static)
                    self.assertIn(output, str(shown.render()))

        _run_app(app, body)

    def test_copy_text_uses_the_terminal_clipboard(self):
        app = MagicMock()
        with patch("kerkov.tui.clipboard.sys.platform", "linux"):
            self.assertFalse(copy_text(app, "abc"))
        app.copy_to_clipboard.assert_called_once_with("abc")

    def test_copy_text_keeps_terminal_copy_when_windows_clipboard_fails(self) -> None:
        app = MagicMock()
        with (
            patch("kerkov.tui.clipboard.sys.platform", "win32"),
            patch("kerkov.tui.clipboard._windows_copy", side_effect=OSError) as native,
        ):
            self.assertFalse(copy_text(app, "abc"))
        app.copy_to_clipboard.assert_called_once_with("abc")
        native.assert_called_once_with("abc")

    @unittest.skipUnless(sys.platform == "win32", "Win32 clipboard")
    def test_windows_clipboard_round_trip(self):
        import ctypes

        app = MagicMock()
        user32 = ctypes.WinDLL("user32")
        if not _open_clipboard_for_test(user32):
            self.skipTest("clipboard unavailable in this session")
        user32.CloseClipboard()
        self.assertTrue(copy_text(app, "kerkov ✓ clip"))
        kernel32 = ctypes.WinDLL("kernel32")
        user32.GetClipboardData.restype = ctypes.c_void_p
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
        kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
        # Clipboard history and other listeners open it after every change.
        self.assertTrue(_open_clipboard_for_test(user32))
        try:
            handle = user32.GetClipboardData(13)
            pointer = kernel32.GlobalLock(handle)
            text = ctypes.wstring_at(pointer)
            kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
        self.assertEqual(text, "kerkov ✓ clip")

    @unittest.skipUnless(sys.platform == "win32", "Win32 clipboard")
    def test_windows_clipboard_is_opened_with_a_live_owner_window(self):
        from kerkov.tui import clipboard

        user32, kernel32 = clipboard._libraries()
        owners = []

        class _RecordingUser32:
            def __getattr__(self, name):
                return getattr(user32, name)

            def OpenClipboard(self, hwnd):
                owners.append(bool(hwnd) and bool(user32.IsWindow(hwnd)))
                return user32.OpenClipboard(hwnd)

        with patch.object(
            clipboard, "_libraries", return_value=(_RecordingUser32(), kernel32)
        ):
            copied = copy_text(MagicMock(), "owned copy")
        self.assertTrue(owners)
        self.assertTrue(all(owners), "clipboard opened without a live owner window")
        self.assertTrue(copied)


class EffortPickerTest(unittest.TestCase):
    def test_picker_starts_on_the_current_level_and_sends_the_command(self):
        submitted = []

        async def submit(text):
            submitted.append(text)

        async def body(app, pilot):
            app.status = app.status.with_changes(reasoning_effort="high")
            await pilot.press("ctrl+x", "e")
            for _ in range(50):
                await pilot.pause(0.05)
                if isinstance(app.screen, SelectDialog):
                    break
            await pilot.press("down", "enter")
            await pilot.pause()

        _run_app(_create_mock_app(submit_handler=submit), body)
        self.assertEqual(submitted, ["/effort xhigh"])


class ThemeTest(unittest.TestCase):
    def test_picker_switches_and_saves_the_theme(self):
        save = MagicMock()

        async def body(app, pilot):
            await pilot.press("ctrl+x", "t")
            for _ in range(50):
                await pilot.pause(0.05)
                if isinstance(app.screen, SelectDialog):
                    break
            await pilot.press(*"kerkov-light", "enter")
            await pilot.pause()
            self.assertEqual(app.theme, "kerkov-light")

        _run_app(_create_mock_app(save_setting=save), body)
        save.assert_called_once_with(THEME_SETTING, "kerkov-light")

    def test_failed_theme_save_warns_and_keeps_the_change_for_this_session(self):
        async def body(app, pilot):
            with (
                patch.object(app.dialogs, "open", return_value="kerkov-light"),
                patch.object(app, "notify") as notify,
            ):
                await app._pick_theme()
                self.assertEqual(app.theme, "kerkov-light")
                self.assertIn("theme", notify.call_args.args[0])
                self.assertIn("this session only", notify.call_args.args[0])
                self.assertEqual(notify.call_args.kwargs["severity"], "warning")

        save = MagicMock(side_effect=ValueError("invalid settings"))
        _run_app(_create_mock_app(save_setting=save), body)

    def test_saved_theme_applies_and_unknown_falls_back(self):
        self.assertEqual(_create_mock_app(theme="kerkov-light").theme, "kerkov-light")
        self.assertEqual(_create_mock_app(theme="nope").theme, "kerkov-dark")


class ClickTest(unittest.TestCase):
    def test_clicking_a_delegate_row_opens_its_agent(self):
        from kerkov.tui.widgets.tools.kerkov import DelegateLine

        row = ToolRow(
            1,
            name="delegate",
            state=ToolState.SUCCEEDED,
            metadata={"agents": [{"id": "a1", "name": "recon-web"}]},
        )
        line = DelegateLine(row)
        app = MagicMock()
        with patch.object(DelegateLine, "app", app):
            line.on_click()
        app.show_agent_view.assert_called_once_with("a1")

    def test_clicking_the_status_counts_opens_the_drawer(self):
        async def body(app, pilot):
            app.show_view("session")
            await pilot.pause()
            await pilot.click(".status-right")
            await pilot.pause()
            self.assertTrue(app.session_view.drawer.is_open)

        _run_app(_create_mock_app(), body)


if __name__ == "__main__":
    unittest.main()
