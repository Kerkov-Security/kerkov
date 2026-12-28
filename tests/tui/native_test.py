"""TUI-native pickers and output dialogs for the shared slash commands."""

import asyncio
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import MagicMock, patch

from textual.widgets import OptionList

from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import LLMResponse, Message
from kerkov.models.reasoning_effort import ReasoningEffort
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.tui.app import KerkovTui
from kerkov.tui.dialogs import SelectDialog, SelectOption, TextPromptDialog
from kerkov.tui.dialogs.engagements import EngagementDialog
from kerkov.tui.dialogs.help import HelpDialog
from kerkov.tui.dialogs.info import InfoDialog, WaitDialog
from kerkov.tui.runtime.console import TuiConsole
from kerkov.tui.runtime.host import TuiHost
from kerkov.tui.runtime.store import NoticeRow, TranscriptStore, UserRow
from tests.tui.host_test import _create_mock_host, _isolated, _notice_texts, _wait_idle


async def _wait_for_screen(app: KerkovTui, pilot: Any, kind: type) -> None:
    for _ in range(100):
        await pilot.pause(0.05)
        if isinstance(app.screen, kind):
            return
    raise AssertionError(f"{kind.__name__} did not open")


async def _wait_for_title(app: KerkovTui, pilot: Any, expected: str) -> None:
    title = ""
    for _ in range(100):
        await pilot.pause(0.05)
        title = str(app.screen.query_one(".dialog-title").render())
        if expected in title:
            return
    raise AssertionError(f"{expected!r} never appeared in {title!r}")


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
    def test_resume_keeps_the_visible_draft_but_drops_old_edits(self) -> None:
        async def body(
            app: KerkovTui, host: TuiHost, pilot: Any, engagement_id: str
        ) -> None:
            other = EngagementStore().start_engagement(
                "purple", "m", "standard", "normal"
            )
            self.assertIsNotNone(await host.restore_engagement(engagement_id))
            await pilot.press(*"earlier", "ctrl+c", *"draft", "shift+left")
            field = app.active_prompt.input
            selection = field.selection
            self.assertTrue(app.resume_engagement(other))
            await _wait_idle(app, pilot)
            self.assertEqual(host.engagement_store.engagement_id, other)
            self.assertEqual(field.selection, selection)
            self.assertEqual(field.text, "draft")
            await pilot.press("ctrl+z")
            self.assertEqual(field.text, "draft")
            await pilot.press("x", "ctrl+z")
            self.assertEqual(field.text, "draft")

        _run(body, record=True)

    def test_redo_cannot_bring_a_draft_into_another_conversation(self) -> None:
        async def body(
            app: KerkovTui, host: TuiHost, pilot: Any, engagement_id: str
        ) -> None:
            other = EngagementStore().start_engagement(
                "purple", "m", "standard", "normal"
            )
            self.assertIsNotNone(await host.restore_engagement(engagement_id))
            app.active_prompt.replace_draft("earlier")
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "")
            self.assertTrue(app.resume_engagement(other))
            await _wait_idle(app, pilot)
            self.assertEqual(host.engagement_store.engagement_id, other)
            await pilot.press("ctrl+y")
            self.assertEqual(app.active_prompt.text, "")

        _run(body, record=True)

    def test_unsuccessful_or_same_conversation_resume_keeps_edits(self) -> None:
        async def body(
            app: KerkovTui, host: TuiHost, pilot: Any, engagement_id: str
        ) -> None:
            self.assertIsNotNone(await host.restore_engagement(engagement_id))
            app.active_prompt.replace_draft("keep")
            app.active_prompt.clear()
            await pilot.press("ctrl+x", "r")
            await _wait_for_screen(app, pilot, SelectDialog)
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            self.assertIsNone(await host.restore_engagement("missing"))
            self.assertIsNotNone(await host.restore_engagement(engagement_id))
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "keep")

        _run(body, record=True)

    def test_new_conversation_discards_undo_even_on_home(self) -> None:
        async def body(
            app: KerkovTui, host: TuiHost, pilot: Any, engagement_id: None
        ) -> None:
            app.active_prompt.replace_draft("earlier")
            app.active_prompt.clear()
            await pilot.press("ctrl+x", "n")
            await _wait_idle(app, pilot)
            self.assertEqual(app.current_view, "home")
            await pilot.press("ctrl+z")
            self.assertEqual(app.active_prompt.text, "")

        _run(body)

    def test_effort_opens_a_picker_on_the_current_level(self) -> None:
        async def body(
            app: KerkovTui, host: TuiHost, pilot: Any, engagement_id: None
        ) -> None:
            await _wait_idle(app, pilot)
            efforts = host.reasoning_effort_manager
            efforts.set(ReasoningEffort.MEDIUM)
            for keys, level in (
                (("down", "enter"), ReasoningEffort.HIGH),
                (("up", "up", "escape"), ReasoningEffort.HIGH),
                (("up", "up", "enter"), ReasoningEffort.LOW),
            ):
                app.active_prompt.text = "/effort"
                await pilot.press("enter")
                await _wait_for_screen(app, pilot, SelectDialog)
                options = app.screen.query_one(OptionList)
                self.assertEqual(options.option_count, len(ReasoningEffort))
                await pilot.press(*keys)
                await _wait_idle(app, pilot)
                self.assertIs(efforts.current, level)
                self.assertEqual(app.status.reasoning_effort, level.value)
                titles = [t for t in _notice_texts(app) if "Reasoning effort:" in t]
                self.assertTrue(titles[-1].endswith(f"Reasoning effort: {level.value}"))

        with TemporaryDirectory() as tmp:
            settings = Path(tmp) / "settings.json"
            with patch.dict("os.environ", {USER_SETTINGS_FILE_ENV_VAR: str(settings)}):
                _run(body)
            self.assertIn('"low"', settings.read_text(encoding="utf-8"))

    async def _pick_only_match(
        self, app: KerkovTui, pilot: Any, command: str, query: str
    ) -> str:
        app.active_prompt.text = command
        await pilot.press("enter")
        await _wait_for_screen(app, pilot, SelectDialog)
        await _wait_for_title(app, pilot, " of ")
        await pilot.press(*query)
        options = app.screen.query_one(OptionList)
        self.assertEqual(options.option_count, 1)
        prompt = str(options.get_option_at_index(0).prompt)
        await pilot.press("enter")
        await _wait_idle(app, pilot)
        return prompt

    def test_resume_and_engagements_find_older_conversations_by_model_and_summary(self):
        async def body(app, host, pilot, engagement_id):
            store = EngagementStore()
            first = store.start_engagement("purple", "Quartz", "standard", "normal")
            second = store.start_engagement("purple", "m", "standard", "normal")
            store.update_summary("Orchard notes")
            for _ in range(50):
                store.start_engagement("purple", "m", "standard", "normal")

            await self._pick_only_match(app, pilot, "/resume", "quartz")
            self.assertEqual(host.engagement_store.engagement_id, first)
            await self._pick_only_match(app, pilot, "/engagements", "orchard")
            self.assertEqual(host.engagement_store.engagement_id, second)

        _run(body)

    def _open_before_listed(self, listing: Any, body: Any) -> None:
        """Run `body(app, host, pilot, finish)` with the picker open but unlisted."""
        ready = threading.Event()

        def listed(store: EngagementStore, agents: bool) -> list[SelectOption]:
            ready.wait(10)
            if isinstance(listing, Exception):
                raise listing
            return listing

        async def scenario(app, host, pilot, engagement_id) -> None:
            try:
                self.assertTrue(app.resume_engagement(None))
                await _wait_for_screen(app, pilot, EngagementDialog)
                await _wait_for_title(app, pilot, "Loading…")
                await body(app, host, pilot, ready.set)
            finally:
                ready.set()

        with patch("kerkov.tui.runtime.native._engagement_options", listed):
            _run(scenario)

    def test_a_slow_listing_fills_the_open_picker_under_the_typed_filter(self) -> None:
        async def body(app, host, pilot, finish) -> None:
            await pilot.press(*"beta", "enter")
            self.assertIsInstance(app.screen, EngagementDialog)
            finish()
            await _wait_for_title(app, pilot, "1–1 of 1")
            options = app.screen.query_one(OptionList)
            self.assertIn("beta", str(options.get_option_at_index(0).prompt))
            await pilot.press(*["backspace"] * 4)
            await _wait_for_title(app, pilot, "1–2 of 2")
            await pilot.press("escape")
            await _wait_idle(app, pilot)

        listing = [SelectOption("a", "alpha"), SelectOption("b", "beta")]
        self._open_before_listed(listing, body)

    def test_a_slow_empty_listing_closes_the_picker_with_the_usual_notice(self) -> None:
        for covered in (False, True):

            async def body(app, host, pilot, finish) -> None:
                if covered:
                    await pilot.press("f1")
                    await _wait_for_screen(app, pilot, HelpDialog)
                finish()
                if covered:
                    await pilot.pause(0.2)
                    self.assertIsInstance(app.screen, HelpDialog)
                    await pilot.press("escape")
                await _wait_idle(app, pilot)
                self.assertEqual(len(app.screen_stack), 1)
                messages = [notice.message for notice in app._notifications]
                self.assertIn("No saved engagements.", messages)

            with self.subTest(covered=covered):
                self._open_before_listed([], body)

    def test_a_listing_that_fails_after_opening_is_reported(self) -> None:
        async def body(app, host, pilot, finish) -> None:
            finish()
            await _wait_idle(app, pilot)
            self.assertEqual(len(app.screen_stack), 1)
            self.assertIn("Command failed (OSError)", " ".join(_notice_texts(app)))

        self._open_before_listed(OSError("disk"), body)

    def test_closing_the_picker_does_not_wait_for_the_listing(self) -> None:
        async def body(app, host, pilot, finish) -> None:
            await pilot.press("escape")
            await _wait_idle(app, pilot)
            self.assertEqual(len(app.screen_stack), 1)
            finish()
            await pilot.pause(0.1)
            self.assertEqual(_notice_texts(app), [])

        self._open_before_listed(OSError("disk"), body)

    def test_agent_search_opens_an_older_run_read_only_and_keeps_the_parent(self):
        async def body(app, host, pilot, engagement_id):
            store = EngagementStore()
            parent = store.start_engagement("purple", "m", "standard", "normal")
            store.update_summary("January notes")
            for index in range(51):
                store.start_engagement(
                    "agent",
                    "m",
                    "standard",
                    "normal",
                    kind="agent",
                    parent_engagement_id=parent,
                    task_instruction=(
                        "Review the outline and draft an introduction covering "
                        "the decisions and next steps from the meeting in January"
                        if index == 0
                        else "Later draft"
                    ),
                )
                if index == 0:
                    store.append_message(
                        Message(role="assistant", content="Early draft")
                    )

            await self._pick_only_match(app, pilot, "/resume", "january")
            self.assertEqual(host.engagement_store.engagement_id, parent)
            prompt = await self._pick_only_match(
                app, pilot, "/engagements agents", "january"
            )
            self.assertIn("Review the outline", prompt)
            self.assertLessEqual(len(prompt[prompt.index("Review") :]), 60)
            self.assertNotIn("January", prompt)
            self.assertEqual(host.engagement_store.engagement_id, parent)
            notices = " ".join(_notice_texts(app))
            self.assertIn("Early draft", notices)
            self.assertIn("Read-only", notices)

        _run(body)

    def test_custom_model_entry_can_be_cancelled_or_confirmed(self) -> None:
        async def body(app, host, pilot, engagement_id) -> None:
            provider = OpenAICompatibleProvider(
                "",
                "http://localhost:8000/v1",
                "first",
                provider_name="custom",
                context_tokens=8192,
                unverified_endpoint=True,
            )
            host.provder_manager.set_provider(provider)
            with (
                patch.object(provider, "list_models", return_value=["first"]),
                patch.object(OpenAICompatibleProvider, "check_model") as check,
            ):
                for cancel in (True, False):
                    await pilot.press(*"/model", "enter")
                    await _wait_for_screen(app, pilot, SelectDialog)
                    await pilot.press(*"type", "enter")
                    await _wait_for_screen(app, pilot, TextPromptDialog)
                    await pilot.press(*"second", "escape" if cancel else "enter")
                    await _wait_idle(app, pilot)
                    if cancel:
                        check.assert_not_called()
                        self.assertEqual(provider.model, "first")
                check.assert_called_once()
                self.assertEqual(
                    host.model_identity(), ("Custom (localhost:8000)", "second")
                )
                self.assertEqual(host.conversation_history, [])

        _run(body)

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
        with console.capture_dialog() as captured:
            console.print("inside")
        console.print("outside")
        self.assertEqual(len(captured), 1)
        self.assertEqual([r.body.plain for r in store.rows], ["outside"])

    def test_empty_inner_capture_restores_the_outer_dialog(self) -> None:
        store = TranscriptStore()
        console = TuiConsole(store)
        with console.capture_dialog() as outer:
            with console.capture_dialog() as inner:
                pass
            console.print("outer")
        self.assertEqual([item.plain for item in outer], ["outer"])
        self.assertEqual(inner, [])
        self.assertEqual(store.rows, [])

    def test_overlapping_dialogs_keep_background_notices_in_the_transcript(
        self,
    ) -> None:
        async def scenario() -> None:
            store = TranscriptStore()
            console = TuiConsole(store)
            entered = asyncio.Event()
            finish = asyncio.Event()

            async def notice() -> None:
                console.print("background")

            async def show_dialog() -> None:
                with console.capture_dialog() as first:
                    console.print("start")
                    entered.set()
                    await finish.wait()
                    console.print("end")
                self.assertEqual([item.plain for item in first], ["start", "end"])

            task = asyncio.create_task(show_dialog())
            await entered.wait()
            console.print("notice")
            with console.capture_dialog() as second:
                console.print("other")
                await asyncio.create_task(notice())
                finish.set()
                await task
            self.assertEqual([item.plain for item in second], ["other"])
            self.assertEqual(
                [row.body.plain for row in store.rows], ["notice", "background"]
            )

        asyncio.run(scenario())

    def test_cancelling_a_dialog_restores_the_transcript(self) -> None:
        async def scenario() -> None:
            store = TranscriptStore()
            console = TuiConsole(store)
            entered = asyncio.Event()

            async def command() -> None:
                try:
                    with console.capture_dialog():
                        entered.set()
                        await asyncio.Event().wait()
                finally:
                    console.print("cancelled")

            task = asyncio.create_task(command())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual([row.body.plain for row in store.rows], ["cancelled"])

        asyncio.run(scenario())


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
