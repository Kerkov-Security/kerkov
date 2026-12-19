"""TUI-native pickers and output dialogs for the shared slash commands."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

from kerkov.models.basic_models import LLMResponse
from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import SelectDialog
from kerkov.tui.dialogs.help import HelpDialog
from kerkov.tui.dialogs.info import InfoDialog, WaitDialog
from kerkov.tui.runtime.console import TuiConsole
from kerkov.tui.runtime.store import NoticeRow, TranscriptStore, UserRow
from tests.tui.host_test import _create_mock_host, _isolated, _wait_idle


async def _wait_for_screen(app: KerkovTui, pilot: Any, kind: type) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        if isinstance(app.screen, kind):
            return
    raise AssertionError(f"{kind.__name__} did not open")


def _record_engagement(tmp: Path) -> str:
    host = _create_mock_host(tmp, [LLMResponse(content="earlier answer", model="m")])

    async def scenario() -> None:
        app = KerkovTui(host=host, save_setting=MagicMock(), show_launch_notice=False)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause()
            await pilot.press(*"earlier question", "enter")
            await _wait_idle(app, pilot)

    asyncio.run(scenario())
    return host.engagement_store.engagement_id


def _run(body, *, record: bool = False) -> None:
    with TemporaryDirectory() as tmp, _isolated(Path(tmp)):
        engagement_id = _record_engagement(Path(tmp)) if record else None
        host = _create_mock_host(Path(tmp), [])

        async def scenario() -> None:
            app = KerkovTui(
                host=host, save_setting=MagicMock(), show_launch_notice=False
            )
            async with app.run_test(size=(140, 40)) as pilot:
                await pilot.pause()
                await body(app, host, pilot, engagement_id)

        asyncio.run(scenario())


class PickerTest(unittest.TestCase):
    def test_bare_resume_opens_a_picker_and_resumes_the_choice(self):
        async def body(app, host, pilot, engagement_id):
            await pilot.press(*"/resume", "enter")
            await _wait_for_screen(app, pilot, SelectDialog)
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            self.assertEqual(host.engagement_store.engagement_id, engagement_id)
            texts = [r.text for r in app.store.rows if isinstance(r, UserRow)]
            self.assertEqual(texts, ["earlier question"])

        _run(body, record=True)

    def test_leader_r_opens_the_same_picker_and_esc_changes_nothing(self):
        async def body(app, host, pilot, engagement_id):
            await pilot.press("ctrl+x", "r")
            await _wait_for_screen(app, pilot, SelectDialog)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            self.assertIsNone(host.engagement_store.engagement_id)

        _run(body, record=True)

    def test_engagements_lists_conversations(self):
        async def body(app, host, pilot, engagement_id):
            await pilot.press(*"/engagements", "enter")
            await _wait_for_screen(app, pilot, SelectDialog)
            self.assertEqual([o.value for o in app.screen._visible], [engagement_id])
            await pilot.press("escape")
            await _wait_idle(app, pilot)

        _run(body, record=True)

    def test_empty_store_notifies_instead_of_opening(self):
        async def body(app, host, pilot, engagement_id):
            await pilot.press(*"/resume", "enter")
            await _wait_idle(app, pilot)
            self.assertNotIsInstance(app.screen, SelectDialog)

        _run(body)


class OutputDialogTest(unittest.TestCase):
    def test_saved_turn_can_be_corrected_and_reviewed_without_sending_a_message(self):
        async def body(app, host, pilot, engagement_id):
            app.active_prompt.text = f"/resume {engagement_id}"
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            before = list(host.conversation_history)
            app.active_prompt.text = "/feedback correct Updated text"
            await pilot.press("enter")
            await _wait_idle(app, pilot)
            app.active_prompt.text = "/training review"
            await pilot.press("enter")
            await _wait_for_screen(app, pilot, InfoDialog)
            self.assertIn("Updated text", str(app.screen._body))
            self.assertEqual(host.conversation_history, before)
            await pilot.press("escape")
            await _wait_idle(app, pilot)

        _run(body, record=True)

    def test_usage_help_and_mcp_open_output_dialogs(self):
        async def body(app, host, pilot, engagement_id):
            for command, title in (
                ("/help", "Commands"),
                ("/usage", "Usage"),
                ("/training review", "Local training examples"),
                ("/mcp", "MCP servers"),
            ):
                before = len(app.store.rows)
                app.active_prompt.text = command
                await pilot.press("enter")
                await _wait_for_screen(app, pilot, InfoDialog)
                self.assertEqual(app.screen._title, title)
                self.assertTrue(app.screen._body)
                await pilot.press("escape")
                await _wait_idle(app, pilot)
                notices = [
                    r for r in app.store.rows[before:] if isinstance(r, NoticeRow)
                ]
                self.assertEqual(notices, [], command)

        _run(body)

    def test_capture_redirects_prints_away_from_the_transcript(self):
        store = TranscriptStore()
        console = TuiConsole(store)
        with console.capture() as captured:
            console.print("inside")
        console.print("outside")
        self.assertEqual(len(captured), 1)
        self.assertEqual([r.body.plain for r in store.rows], ["outside"])


class CodexSignInTest(unittest.TestCase):
    def test_a_wait_dialog_covers_browser_sign_in(self):
        release = asyncio.Event()

        async def body(app, host, pilot, engagement_id):
            seen: dict[str, bool] = {}

            def login(config):
                return True, "Signed in."

            async def sign_in():
                return await host.prompt_for_codex_login()

            with patch(
                "kerkov.cli.provider_setup_extension.run_codex_oauth_browser_login",
                side_effect=login,
            ):

                async def slow_to_thread(func, *args):
                    seen["dialog"] = isinstance(app.screen, WaitDialog)
                    await release.wait()
                    return func(*args)

                with patch(
                    "kerkov.cli.provider_setup_extension.asyncio.to_thread",
                    side_effect=slow_to_thread,
                ):
                    task = asyncio.create_task(sign_in())
                    await pilot.pause(0.1)
                    release.set()
                    result = await asyncio.wait_for(task, 5)
            await pilot.pause()
            self.assertTrue(seen["dialog"])
            self.assertTrue(result)
            self.assertNotIsInstance(app.screen, WaitDialog)

        _run(body)

    def test_sign_in_finishing_behind_help_retires_the_wait_dialog(self):
        release = asyncio.Event()

        async def body(app, host, pilot, engagement_id):
            def login(config):
                return True, "Signed in."

            async def slow_to_thread(func, *args):
                await release.wait()
                return func(*args)

            with (
                patch(
                    "kerkov.cli.provider_setup_extension.run_codex_oauth_browser_login",
                    side_effect=login,
                ),
                patch(
                    "kerkov.cli.provider_setup_extension.asyncio.to_thread",
                    side_effect=slow_to_thread,
                ),
            ):
                task = asyncio.create_task(host.prompt_for_codex_login())
                await pilot.pause(0.1)
                self.assertIsInstance(app.screen, WaitDialog)
                await pilot.press("f1")
                await pilot.pause()
                self.assertIsInstance(app.screen, HelpDialog)
                release.set()
                self.assertTrue(await asyncio.wait_for(task, 5))
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(
                any(isinstance(screen, WaitDialog) for screen in app.screen_stack)
            )

        _run(body)


if __name__ == "__main__":
    unittest.main()
